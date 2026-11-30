"""The human acceptance gate's wait, decided before a tick is spent (Issue #2335).

Issue #763's gate stops a delivery whose acceptance checklist column 2 is
non-empty (an item only a person can close) before any review session: the
wait clears the in-flight and queue labels, adds nothing, keeps the
opened-PR anchor and returns. Until Issue #2335 that decision was reached
only at DISPATCH — after `claim.pick_next_delivery` had already returned the
delivery — so with one slot a single unconfirmed wait took the tick on every
scan iteration: the in-flight restart and fresh-claim scans never ran, and
another person's approved PR was never reviewed.

`holds` is the ONE decision, asked by both layers: the opened-PR scan skips
a KNOWN wait (`skip`, so the tick reaches the other scans) and the review
round still enforces it at execution (`orbi.review_merge`). Being skipped
is never a confirmation — only the human-only `ai-human-review` label is —
and the decision is re-read from the CURRENT evidence on every scan, so a
delivery whose column 2 emptied when its checks passed (a green docs-only
change, for example) is eligible again immediately.

Imports: this module reaches `orbi.merge_exec` for the checklist build and
its one writer (the gate's own evidence, reconciled on every wait — Issue
#2336) and `orbi.review_wait` for the shared PR head + rollup read.
Nothing imports this module back (CONSTITUTION Article 3.3), and the scan
asks `skip` before its own CI-pending skip, so a candidate that is not a
known wait costs one extra `gh pr view` only while the gate is on.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from orbi import merge_exec, review_wait
from orbi.delivery_labels import HUMAN_REVIEW_LABEL, label_name_set
from orbi.gitops import worktree_path
from orbi.journal import event

if TYPE_CHECKING:
    # Annotation-only: the host configuration the gate is read from.
    from orbi.config import RunnerConfig


def holds(
    config: "RunnerConfig | None", source_repo: str, number: int,
    run_id: str, labels, *, pr_url: str, title: str | None,
    rollup: list | None,
) -> bool:
    """Whether the human acceptance gate holds this delivery (ONE decision).

    The gate is on, the delivery carries no `ai-human-review` label (a
    person has not confirmed) and its checklist column 2 is non-empty. An
    empty column 2, or a worktree this deployment does not hold (the
    checklist cannot be read at all), is NOT a wait: the delivery's review
    or its worktree recovery keeps its turn, and the dispatch layer decides
    again. `rollup` is the PR head's own check rollup (Issue #1613: only
    the head's checks are evidence), so a missing or pending result lands
    in column 2 exactly as it does at dispatch (Issue #2339: column 1
    reports the checks the rollup names, never a test layer).

    A wait also RECONCILES the artifact it is waiting on (Issue #2336): the
    PR-open write is a bypass, and a transient failure there would leave a
    person asked to confirm a checklist the Issue never received. The one
    checklist writer (`merge_exec.publish_human_review_checklist`) posts it
    when a complete read shows it absent and appends nothing otherwise, so
    every layer that reaches this decision repairs the same wait.
    """
    if config is None or not config.human_review_gate:
        return False
    if HUMAN_REVIEW_LABEL in labels:
        return False
    worktree = worktree_path(config.repo_dir, source_repo, number, run_id)
    if not worktree.is_dir():
        return False
    return merge_exec.publish_human_review_checklist(
        worktree, config, run_id=run_id, pr_url=pr_url, repo=source_repo,
        issue=number, title=title, rollup=rollup,
    )


def skip(
    config: "RunnerConfig | None", source_repo: str, issue: dict, found,
) -> bool:
    """Whether the opened-PR scan must skip this candidate as a known wait.

    Issue #2335: the scan asks this BEFORE its CI-pending skip, so a
    delivery waiting for a person is neither returned to the dispatch (which
    would spend the whole tick on it) nor reported as a delivery waiting for
    its checks (#2305 would then hold the last free slot for a merge only a
    person can release). An unreadable PR is not a known wait: the candidate
    proceeds and the dispatch gate decides, so a failed read never confirms
    a delivery and never hides it.
    """
    if config is None or not config.human_review_gate:
        return False
    number = int(issue["number"])
    try:
        pr_state, _head, rollup = review_wait.pr_delivery_head_rollup(
            found.parsed.pr_url, source_repo,
        )
    except Exception:
        return False
    if pr_state != "OPEN":
        return False
    if not holds(
        config, source_repo, number, found.parsed.run_id,
        label_name_set(issue), pr_url=found.parsed.pr_url,
        title=issue.get("title"), rollup=rollup,
    ):
        return False
    event("claim_yield", issue=number, reason="scene_human_review_wait")
    return True
