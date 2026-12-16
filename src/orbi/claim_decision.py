"""The per-Issue claim decision shared by the scan and `orbi explain`.

The ready scans' query-level exclusions and their per-Issue guards live
here once, so the claim loop and the explanation cannot drift into two
copies of the same rules (Issue #2672). `orbi.claim` re-exports the
predicates and calls :func:`pick_from_scan`; its `_read_failed` stays the
single raise-or-skip decision for a failed read (Issue #1794), passed in
by the claim so this module never duplicates it.
"""
from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterator
from itertools import chain

from orbi import delivery_labels, delivery_scene, github, journal, release
from orbi.delivery_labels import label_name_set
from orbi.restart_scan import SCAN_CLAIMABLE_SCENES


def delivery_state_exclusions() -> tuple[str, ...]:
    """The five delivery-state labels the ready queries exclude.

    The one source of that set: the ready search qualifiers and the
    explanation's `in_delivery` reason both read it.
    """
    return (
        delivery_labels.IN_PROGRESS_LABEL,
        delivery_labels.PR_OPENED_LABEL,
        delivery_labels.FIX_NEEDED_LABEL,
        delivery_labels.MERGED_LABEL,
        delivery_labels.BLOCKED_LABEL,
    )


def is_epic(issue: dict) -> bool:
    """Return True when one issue carries the `ai-epic` label.

    A pure function of the issue's `labels` (the scans fetch `labels`,
    so no extra gh call), the same style as `issue_priority`. A
    missing or malformed `labels` field fails open to "not an epic":
    the scan always requests `labels`, so a shape change only loses
    the Epic guard for one run — it must never deadlock the queue.
    """
    return delivery_labels.EPIC_LABEL in label_name_set(issue)


def is_release(issue: dict) -> bool:
    """Return True when one issue carries the `ai-release` label (#98).

    A pure function of the issue's `labels` (the scans fetch `labels`,
    so no extra gh call), the same style as `is_epic` and
    `issue_priority`. A missing or malformed `labels` field fails open
    to "not a release task": the scan always requests `labels`, so a
    shape change only loses the release routing for one run — it must
    never deadlock the queue.
    """
    return delivery_labels.RELEASE_LABEL in label_name_set(issue)


def delivery_label_present(issue: dict) -> str | None:
    """The first delivery-state label on the Issue, or None.

    The five query-excluded states plus `ai-awaiting-merge` (the ready
    queries keep it, and the scene classification rejects it): every
    state in which a fresh claim cannot take the Issue (Issue #2672).
    """
    labels = label_name_set(issue)
    for label in (
        *delivery_state_exclusions(),
        delivery_labels.AWAITING_MERGE_LABEL,
    ):
        if label in labels:
            return label
    return None


def external_takeover_candidate(issue: dict) -> bool:
    """True for the exact external-PR marker on a non-release Issue.

    The fifth scan is milestone-free; this is the condition under which
    that scan can take an Issue outside the active Milestone.
    """
    return (
        delivery_scene.EXTERNAL_PR_MARKER in delivery_scene.body_markers(
            issue.get("body"),
        )
        and not is_release(issue)
    )


@dataclasses.dataclass(frozen=True)
class ReleaseMilestoneState:
    """The release completeness facts of one release Issue."""

    milestone: str
    open_issues: int

    @property
    def incomplete(self) -> bool:
        return self.open_issues > 1


def read_release_milestone(
    issue: dict, repo: str, active_milestone: str | None,
) -> ReleaseMilestoneState | None:
    """Read GitHub's open-Issue count for the release's target Milestone.

    Returns None when the Issue has no target Milestone (the pre-#663
    no-gate behavior). A failed read propagates to the caller: the claim
    hands it to `_read_failed`, the explanation fails the answer.
    """
    target = release.release_target_milestone(issue, active_milestone)
    if target is None:
        return None
    count = github.milestone_open_issue_count(repo, target)
    return ReleaseMilestoneState(milestone=target, open_issues=count)


def pick_from_scan(
    issues: list[dict], repo: str, *,
    allow_release: bool = False,
    active_milestone: str | None = None,
    ready_label: str | None = None,
    external_only: bool = False,
    held: frozenset = frozenset(),
    raise_on_read_failure: bool = False,
    windows: Iterator[list[dict]] | None = None,
    read_failed: Callable[..., None],
) -> dict | None:
    """Return the first claimable Issue of one scan result, else None.

    The per-Issue guards, shared by the three ordinary ready scans and
    the release fallback scan. Every skip is the claim's structured
    journal event; `read_failed` is the claim's ONE failed-read decision.
    """
    ready_label = delivery_labels.queue_label(ready_label)
    for issue in chain(issues, chain.from_iterable(windows or ())):
        if (repo, int(issue["number"])) in held:
            journal.event(
                "claim_yield", issue=issue.get("number"),
                reason="held_by_live_runner",
            )
            continue
        if external_only and (
            delivery_scene.EXTERNAL_PR_MARKER
            not in delivery_scene.body_markers(issue.get("body"))
        ):
            journal.event(
                "claim_yield", issue=issue.get("number"),
                reason="no_external_marker",
            )
            continue
        if is_epic(issue):
            journal.event(
                "epic_not_claimed", issue=issue.get("number"), repo=repo,
            )
            continue
        if not allow_release and is_release(issue):
            journal.event(
                "release_not_claimed", issue=issue.get("number"), repo=repo,
            )
            continue
        if allow_release and is_release(issue):
            try:
                gate = read_release_milestone(
                    issue, repo, active_milestone,
                )
            except Exception as exc:
                read_failed(
                    "release_milestone_check_failed", exc,
                    raise_on_read_failure,
                    issue=issue.get("number"), repo=repo,
                    milestone=release.release_target_milestone(
                        issue, active_milestone,
                    ),
                )
                return None
            if gate is not None and gate.incomplete:
                journal.event(
                    "release_milestone_incomplete", issue=issue.get("number"),
                    repo=repo, milestone=gate.milestone,
                    open_issues=gate.open_issues,
                )
                continue
        blockers = github.open_blocker_numbers(issue)
        if blockers:
            journal.event(
                "blocked_by", issue=issue.get("number"), repo=repo,
                blockers=",".join(str(number) for number in blockers),
            )
            continue
        current_labels = label_name_set(issue)
        if current_labels:
            scene_value = delivery_scene.classify(
                labels=current_labels, scene=None, pr_state=None,
                body_markers=delivery_scene.body_markers(issue.get("body")),
                ready_label=ready_label,
            )
            if scene_value not in SCAN_CLAIMABLE_SCENES:
                journal.event(
                    "claim_yield", issue=issue.get("number"),
                    reason=f"scene_{scene_value.value}",
                )
                continue
        journal.event(
            "picked", issue=issue.get("number"), repo=repo,
            priority=github.issue_priority(issue),
        )
        return issue
    return None
