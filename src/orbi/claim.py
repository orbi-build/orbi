"""The claim domain: turning one ready Issue into this tick's delivery.

Extracted from `orbi.runner` (Issue #1259, Article 3.2): the five claim scans
(P0, bug, plain, release fallback, external takeover), the classifiers and
reconcilers they share, and the resumable-PR / in-flight / fresh-claim
selection order. The module never imports `orbi.runner` (Article 3.3): the
delivery-side helpers arrive as `ResumeHooks`. The opened-PR candidate scan
itself lives in `orbi.resume_scan` (Article 3.5 split, Issue #1229).
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator, Sequence
from itertools import chain
from pathlib import Path

from orbi import base_ci_fix, check_permission, gitops, stopped_scans
from orbi import milestone as milestone_bookkeeping
from orbi.config import RunnerConfig
from orbi.delivery_labels import label_name_set
from orbi import delivery_labels
from orbi.delivery_scene import (
    EXTERNAL_PR_MARKER, body_markers, classify,
)
from orbi.epic_reconciliation import (
    epic_audit, epic_audit_posted, epic_close_reason, epic_closed_evidence,
    verify_epic_complete,
)
from orbi.github import (
    close_issue,
    comment_issue, filter_same_repository_prs, issue_comments,
    issue_priority, issue_view, list_issues, list_pull_requests,
    milestone_open_issue_count, open_blocker_numbers, pr_comments,
)
from orbi.journal import LOGGER, current_run_id, event, new_run_id, set_run_id
from orbi.pilot_slots import slot_held_deliveries
from orbi.restart_scan import (
    SCAN_CLAIMABLE_SCENES, pick_in_progress_issue,
)
from orbi.resume_scan import (
    ResumeHooks, pick_awaiting_merge_delivery, pick_resumable_delivery,
)
from orbi import language, review_wait, user_summary
from orbi.progress import run_marker
from orbi.release import release_target_milestone
from orbi.repo_config import (
    RepoConfigError, RepoPolicy, load_repo_policy, merged_repo_language,
)


# Ready scans: P0 urgent Issues are claimed before
# bugs, bugs before new features — if the delivery loop is broken,
# claiming enhancements only piles up unreviewed PRs, and a production
# outage (P0) must not wait behind ordinary work. The P0 scan runs
# first, then the bug scan, then the plain ready scan — each with the
# exact same exclusions. No priority numbers, no separate queue, no
# new state machine: three `gh issue list` searches with the same
# blockedBy semantics. `p0` is a plain label, not a
# delivery state: it only orders the pickup.
#
# Every ready-queue scan (these three plus the release and
# external-takeover fallbacks) reads its candidates through THIS one
# qualifier string, so none of them can drift out of the shared
# contract: the five delivery-state exclusions AND the creation order.
# `sort:created-asc` (Issue #1914) is GitHub's documented
# advanced-search order qualifier — `gh issue list --help` ships it,
# the opened-PR scans already use it (#1734, #1792). A search without
# it returns the NEWEST-created Issue first, and `_pick_from_scan`
# claims the first claimable one: newer tickets then overtook Issues
# that had waited hours in a busy queue.
def ready_scan_qualifiers() -> str:
    """The one shared qualifier string: the delivery-state exclusions."""
    return (
        f"-label:{delivery_labels.IN_PROGRESS_LABEL} "
        f"-label:{delivery_labels.PR_OPENED_LABEL} "
        f"-label:{delivery_labels.FIX_NEEDED_LABEL} "
        f"-label:{delivery_labels.MERGED_LABEL} "
        f"-label:{delivery_labels.BLOCKED_LABEL} sort:created-asc"
    )


def ready_searches(active_milestone: str | None = None,
                   dispatch_label: str | None = None) -> tuple[str, str, str]:
    """Return the three ready scans (p0, bug, plain) in pickup order.

    With a configured `active_milestone` every scan
    carries the `milestone:"<title>"` qualifier — the quoted form is
    the contract because milestone titles may contain spaces or
    special characters (verified against the live API). The scope is
    part of the QUERY, so an Issue of another Milestone (or of no
    Milestone) never enters the result set, and a `v0.2.0` Issue
    without `ai-ready` never does either: the `label:ai-ready`
    qualifier stays. The Milestone is a version scope, not a
    replacement for the `ai-ready` execution switch. P0 does NOT
    cross milestones: the active Milestone is
    the claim scope of EVERY fresh claim, and `p0` only orders the
    pickup inside it — one uniform rule, no special case. Without a
    configured Milestone the scans carry no `milestone:` scope at all
    (the pre-#139 queries, plus the Issue #1914 order qualifier).

    Every scan reads its candidates oldest-created first
    (`sort:created-asc`, Issue #1914): inside one scan the Issue that
    has waited longest is claimed first, so a busy queue drains in the
    order the maintainer queued it. The order BETWEEN the scans is
    unchanged (p0, then bug, then plain).
    """
    dispatch_label = delivery_labels.queue_label(dispatch_label)
    scope = (
        f' milestone:"{active_milestone}"' if active_milestone else ""
    )
    # The queue label is a delivery-policy key; every other role comes
    # from labels.toml (Issue #2347).
    label = delivery_labels.queue_label(dispatch_label)
    return (
        f"label:{label} label:{delivery_labels.P0_LABEL}{scope} {ready_scan_qualifiers()}",
        f"label:{label} label:{delivery_labels.BUG_LABEL}{scope} "
        f"{ready_scan_qualifiers()}",
        f"label:{label}{scope} {ready_scan_qualifiers()}",
    )


def release_fallback_search(active_milestone: str | None = None,
                            dispatch_label: str | None = None) -> str:
    """Return the release fallback scan query.

    A Release task is a closing action and must never compete with an
    ordinary delivery for the slot: it is claimed only after the three
    ordinary ready scans (p0/bug/plain) found nothing claimable. The
    query keeps `label:ai-ready` (the human execution switch — a release
    Issue without it stays waiting, as before) plus `label:ai-release`
    and the same five delivery-state exclusions and oldest-created
    order as the ordinary scans (`READY_SCAN_QUALIFIERS`, Issue
    #1914). With a configured `active_milestone` it
    carries the same `milestone:"<title>"` scope (the quoted form is the
    contract, same as `ready_searches`). `ai-epic` is excluded by the
    code-layer Epic guard in `_pick_from_scan`, not the query.
    """
    dispatch_label = delivery_labels.queue_label(dispatch_label)
    scope = (
        f' milestone:"{active_milestone}"' if active_milestone else ""
    )
    label = delivery_labels.queue_label(dispatch_label)
    return (
        f"label:{label} label:{delivery_labels.RELEASE_LABEL}{scope} "
        f"{ready_scan_qualifiers()}"
    )


def external_takeover_search(dispatch_label: str | None = None) -> str:
    """Return the external-takeover scan query (Issue #842, decision D1).

    The FIFTH and last ready scan: it runs only after the three
    ordinary ready scans and the release fallback found nothing
    claimable — an external review is supplementary capacity and never
    competes with this version's deliveries for the slot. It is the
    repository's FIRST scan WITHOUT the `milestone:"<title>"`
    qualifier, and it takes no `active_milestone` argument at all: an
    external contribution is not part of any version's delivery scope,
    and scoping it into the active Milestone would let an external PR
    block the release gate forever. The candidate set is the ready
    queue whose body mentions the triage workflow's external-PR marker
    (a body-text term — GitHub's search tokenizes the marker loosely,
    verified against the live API, so the term is a candidate PREFILTER
    only); the exact `EXTERNAL_PR_RE` marker check is the code-layer
    guard in `_pick_from_scan` (`external_only=True`). `ai-epic` and
    `ai-release` stay excluded by the same code-layer guards as every
    other scan. The candidate order is the ready queue's own: oldest
    Issue first (`READY_SCAN_QUALIFIERS`, Issue #1914).
    """
    dispatch_label = delivery_labels.queue_label(dispatch_label)
    label = delivery_labels.queue_label(dispatch_label)
    return (
        f'label:{label} "orbi:external-pr" in:body '
        f"{ready_scan_qualifiers()}"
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


# Every per-tick candidate scan reads past its first window (Issue #2488).
# ONE window is the historical single list read — `--limit 200` — so a
# repository with fewer candidates makes exactly the reads it always made.
# A FULL window means there may be more, and the next window is the same
# query with a doubled `--limit`: the first page stays the fast path, and the
# candidates behind it are read only when the answer needs them (the pickup
# asks for the next window when the current one held nothing claimable; the
# Epic and open-PR sweeps iterate until the windows end). The ceiling is
# GitHub's own: one search query serves at most 1000 results (verified with a
# live call — `gh issue list --search ... --limit 1500` still returned 1000),
# so a wider window would read nothing new.
SCAN_WINDOW = 200
SCAN_CEILING = 1000


def _scan_windows(fetch: Callable[[int], list[dict]]) -> Iterator[list[dict]]:
    """Yield one list query's candidates, one window at a time.

    A window carries only the candidates no earlier window returned
    (matched by `number`, a malformed item by itself), so a caller
    processing candidates as they arrive never handles one twice — not even
    when a wider window re-reads the same query in a different order, or
    after the caller closed one of them.
    """
    limit = SCAN_WINDOW
    seen: set = set()
    while True:
        items = fetch(limit)
        keys = [item.get("number") if isinstance(item, dict) else item
                for item in items]
        yield [item for item, key in zip(items, keys) if key not in seen]
        seen.update(keys)
        if len(items) < limit or limit >= SCAN_CEILING:
            return
        limit = min(limit * 2, SCAN_CEILING)


def issue_scan_windows(
    repo: str, *, search: str, json_fields: str, timeout: int | None = None,
) -> Iterator[list[dict]]:
    """The ONE windowed read behind every per-tick Issue scan (Issue #2488).

    The ready pickup, the open-Epic sweep and the release/external fallbacks
    all ask this, so none of them can keep a cut-off of its own.
    """
    return _scan_windows(lambda limit: list_issues(
        repo, state="open", search=search, json_fields=json_fields,
        limit=limit, timeout=timeout,
    ))


def open_pr_scan_windows(
    repo: str, *, json_fields: str, timeout: int,
) -> Iterator[list[dict]]:
    """The ONE windowed read behind the tick's open-PR sweep (Issue #2488)."""
    return _scan_windows(lambda limit: list_pull_requests(
        repo, state="open", json_fields=json_fields, limit=limit,
        timeout=timeout,
    ))


def reconcile_open_epics(repo: str, run_id: str, language_code: str) -> list[str]:
    """Sweep open Epics once per tick; ordinary pickup must not depend on it."""
    epics = chain.from_iterable(issue_scan_windows(
        repo, search=f"label:{delivery_labels.EPIC_LABEL}",
        json_fields="number,body,labels",
    ))
    evidence: list[str] = []
    for listed_epic in epics:
        number = listed_epic.get("number")
        try:
            children = verify_epic_complete(repo, listed_epic)
        except (ValueError, json.JSONDecodeError) as exc:
            reason = str(exc)
            event("epic_kept_open", issue=number, repo=repo, reason=reason)
            evidence.append(f"Epic #{number} kept open: {reason}")
            continue
        audit = epic_audit(children, None, language_code)
        comments = issue_comments(int(number), repo=repo)
        if not epic_audit_posted(comments, children):
            comment_issue(int(number), repo=repo,
                         body=f"{run_marker(run_id)}\n{audit}\nrun_id={run_id}")
        close_issue(int(number), repo=repo, reason=epic_close_reason(children))
        event("epic_closed", issue=number, repo=repo)
        evidence.append(epic_closed_evidence(number, children))
    return evidence


# The hidden marker of the orphan-PR report — the sweep's
# idempotency key (one report per PR, never one per tick).
ORPHAN_PR_MARK = "<!-- orbi:orphan-pr -->"


def orphan_pr_branch_issue(repo: str, head_ref: object) -> int | None:
    """The source Issue number of THIS repo's delivery branch, or None.

    The ownership decision is `gitops.is_delivery_branch` and the number
    comes from the same naming source (`gitops.delivery_branch_prefix`,
    Issue #1788): only `orbi/<this source repo>-issue-<N>` names an Issue
    here, so another repository's `orbi/x-y-issue-3` — or a human's own
    `orbi/manual` — is never the Runner's business.
    """
    if not isinstance(head_ref, str) or not gitops.is_delivery_branch(
        repo, head_ref,
    ):
        return None
    return int(head_ref.removeprefix(gitops.delivery_branch_prefix(repo)))


def reconcile_orphan_prs(
    repo: str, run_id: str, *, hooks: ResumeHooks, language_code: str,
    status_url: str | None = None,
) -> list[str]:
    """Report open delivery PRs whose source Issue is closed.

    A human may close an Issue while its delivery is in flight, and the
    close can land before OR after the PR is opened — every resumable
    scan reads `state=open` Issues only, so without this sweep nothing
    would ever look at the resulting PR again. Tick-level and fail-open
    like the Epic/Milestone reconciliations: each orphan PR gets ONE
    idempotent report comment (the `ORPHAN_PR_MARK` marker); the
    merge/close decision stays with the human — the Runner never
    auto-merges and never auto-closes across a human's close decision.

    The list is the github module's one open-PR query, and a fork PR that
    reuses a delivery branch name is never this repository's (Issue #2394).
    """
    prs = filter_same_repository_prs(list(chain.from_iterable(
        open_pr_scan_windows(
            repo, json_fields="number,headRefName,isCrossRepository", timeout=30,
        ),
    )))
    evidence: list[str] = []
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        pr_number = pr.get("number")
        issue_number = orphan_pr_branch_issue(
            repo, pr.get("headRefName"),
        )
        if not isinstance(pr_number, int) or issue_number is None:
            continue
        details = issue_view(issue_number, "state", repo=repo, timeout=30)
        state = details.get("state") if isinstance(details, dict) else None
        if state == "OPEN":
            continue
        if state != "CLOSED":
            raise ValueError("issue view state must be OPEN or CLOSED")
        if any(
            isinstance(comment, dict)
            and ORPHAN_PR_MARK in str(comment.get("body", ""))
            for comment in pr_comments(pr_number, repo=repo)
        ):
            continue
        hooks.comment_pr(
            pr_number, repo=repo,
            body=(
                f"{ORPHAN_PR_MARK}\n{run_marker(run_id)}\n"
                + user_summary.append_summary(
                    language.text(
                        language_code, "claim.orphan_pr",
                        issue_number=issue_number, run_id=run_id,
                    ),
                    status_url=status_url, issue=issue_number,
                    language_code=language_code,
                )
            ),
        )
        event(
            "orphan_pr_reported", pr=pr_number, issue=issue_number,
            repo=repo,
        )
        evidence.append(
            f"PR #{pr_number} reported: source Issue #{issue_number} is closed"
        )
    return evidence


def _pick_from_scan(
    issues: list[dict], repo: str, allow_release: bool = False,
    active_milestone: str | None = None, ready_label: str | None = None,
    external_only: bool = False, held: frozenset = frozenset(),
    raise_on_read_failure: bool = False,
    windows: Iterator[list[dict]] | None = None,
) -> dict | None:
    """Return the first claimable Issue of one scan result, else None.

    The per-Issue guards, shared by the three ordinary ready scans and
    the release fallback scan. An Epic Issue is never claimed — no label
    change, no worktree, no run, no slot — with the structured
    `epic_not_claimed` line (the check precedes the blockedBy check: "it
    is an Epic" is the more fundamental reason). An Issue with open native
    blockers is skipped with the structured `blocked_by` line. Otherwise
    the Issue is picked and the pickup log carries the explicit priority
    field: `p0` for urgent Issues, `normal` otherwise.

    `allow_release` controls the release skip: the three
    ordinary scans skip an `ai-release` Issue (`release_not_claimed`) so
    a release never competes with an ordinary delivery for the slot; the
    release fallback scan passes `allow_release=True` and claims it.

    `external_only` (the Issue #842 takeover scan) requires the exact
    `<!-- orbi:external-pr:N -->` body marker before any other guard: the scan
    is the one milestone-free query, so a candidate the loose body-text
    prefilter matched but that carries no marker is skipped with
    `claim_yield reason=no_external_marker` — claiming it there would let a
    plain milestone-less Issue bypass the active Milestone's claim scope. Every
    skip is a structured event; the scan never returns silently for a ticket a
    human might expect to be claimable.

    A release candidate additionally passes the Milestone completeness gate:
    while the Milestone still counts any other open Issue (`open_issues > 1`),
    the release is skipped with the structured `release_milestone_incomplete`
    line and the Issue stays `ai-ready` for the next tick — a recoverable
    wait, never `ai-blocked`. A Milestone query that cannot be evaluated
    skips the release too (`release_milestone_check_failed`): a bad release
    is irreversible, so the check fails safe and the next tick retries.

    The last guard is the delivery-scene classification itself (Issue
    #787): the ready scans claim only the fresh-claim family, decided
    by the same pure `classify` the dispatch layer runs, so a stale
    index handing over a ticket that no longer carries the queue label
    is skipped, never claimed into a scene it is no longer in.

    `held` names the deliveries a live co-runner works on: such an Issue is
    skipped (`claim_yield reason=held_by_live_runner`), the loop's FIRST guard.

    `windows` is the scan's further candidate windows (`issue_scan_windows`,
    Issue #2488): the next one is read only when the candidates in hand held
    nothing claimable, so an answer in the first window costs one read.

    `raise_on_read_failure` decides what a failed Milestone read of the
    release gate MEANS to the caller — `_read_failed`'s single decision: the
    claim fails safe and skips the release this tick, an OBSERVER of the
    decision (`orbi status`) re-raises so the failed read is named instead of
    rendering as an empty queue (Issue #1782).
    """
    ready_label = delivery_labels.queue_label(ready_label)
    for issue in chain(issues, chain.from_iterable(windows or ())):
        if (repo, int(issue["number"])) in held:
            event("claim_yield", issue=issue.get("number"), reason="held_by_live_runner")
            continue
        if external_only and EXTERNAL_PR_MARKER not in body_markers(
                issue.get("body")):
            event("claim_yield", issue=issue.get("number"), reason="no_external_marker")
            continue
        if is_epic(issue):
            event("epic_not_claimed", issue=issue.get("number"), repo=repo)
            continue
        if not allow_release and is_release(issue):
            event("release_not_claimed", issue=issue.get("number"), repo=repo)
            continue
        if allow_release and is_release(issue):
            target_milestone = release_target_milestone(
                issue, active_milestone,
            )
            if target_milestone is not None:
                try:
                    open_issues = milestone_open_issue_count(
                        repo, target_milestone,
                    )
                except Exception as exc:
                    _read_failed(
                        "release_milestone_check_failed", exc,
                        raise_on_read_failure,
                        issue=issue.get("number"), repo=repo,
                        milestone=target_milestone,
                    )
                    return None
                if open_issues > 1:
                    event("release_milestone_incomplete", issue=issue.get("number"),
                          repo=repo, milestone=target_milestone,
                          open_issues=open_issues)
                    continue
        blockers = open_blocker_numbers(issue)
        if blockers:
            event("blocked_by", issue=issue.get("number"), repo=repo,
                  blockers=",".join(str(number) for number in blockers))
            continue
        current_labels = label_name_set(issue)
        if current_labels:
            scene_value = classify(
                labels=current_labels, scene=None, pr_state=None,
                body_markers=body_markers(issue.get("body")),
                ready_label=ready_label,
            )
            if scene_value not in SCAN_CLAIMABLE_SCENES:
                event(
                    "claim_yield", issue=issue.get("number"),
                    reason=f"scene_{scene_value.value}",
                )
                continue
        event("picked", issue=issue.get("number"), repo=repo,
              priority=issue_priority(issue))
        return issue
    return None


def _read_failed(
    read: str, exc: Exception, raise_on_read_failure: bool, **fields: object,
) -> None:
    """Journal one failed read, then fail open OR re-raise.

    THE one place `raise_on_read_failure` is decided (Issue #1794):
    every failing read in this module calls it with its OWN journal event
    name and fields (`release_milestone_check_failed`,
    `blocked_by_check_failed`), so each site keeps its line while the
    meaning of a failed read cannot drift between sites.
    The claim fails open: a broken query must never deadlock the queue,
    so this tick claims nothing and the next one retries. An OBSERVER of
    the same decision (`orbi status`) must not read a failed read as an
    empty queue — it asks for the failure instead (#1668, #1782).
    """
    event(read, level=logging.ERROR, **fields, error=exc)
    if raise_on_read_failure:
        raise


def _pick_from_search(
    repo: str, *, search: str, json_fields: str, timeout: int | None,
    raise_on_read_failure: bool, allow_release: bool = False,
    active_milestone: str | None = None, ready_label: str | None = None,
    external_only: bool = False, held: frozenset = frozenset(),
) -> dict | None:
    """Claim from ONE scan query, reading a further window only when needed.

    The first window is the single `--limit 200` read this scan always made;
    `_pick_from_scan` asks for the next one only after a window held nothing
    claimable (Issue #2488), so a queue its first window answers costs exactly
    the one read it always cost. A failed read of ANY window raises to
    `pick_issue`'s single fail-open, never a silent empty scan.
    """
    windows = issue_scan_windows(
        repo, search=search, json_fields=json_fields, timeout=timeout,
    )
    return _pick_from_scan(
        next(windows), repo, allow_release=allow_release,
        active_milestone=active_milestone, ready_label=ready_label,
        external_only=external_only, held=held,
        raise_on_read_failure=raise_on_read_failure, windows=windows,
    )


def pick_issue(repo: str, active_milestone: str | None = None,
               dispatch_label: str | None = None,
               held: frozenset = frozenset(),
               timeout: int | None = None,
               raise_on_read_failure: bool = False) -> dict | None:
    """The fresh claim: the five scans behind ONE fail-open read contract.

    `_scan_searches` runs them in pickup order (p0, bug, plain, release
    fallback, external takeover) and each reads its first window and a
    further one only when the answer needs it (Issue #2488). A failed read
    of ANY window lands here exactly once (`_read_failed`,
    `blocked_by_check_failed`): the claim fails open — this tick claims
    nothing from this repo and the next tick retries the query — while an
    OBSERVER (`orbi status` with `raise_on_read_failure`) is given the
    failure instead of an empty queue (Issues #1668, #1782).
    """
    dispatch_label = delivery_labels.queue_label(dispatch_label)
    try:
        return _scan_searches(
            repo, active_milestone, dispatch_label, held, timeout,
            raise_on_read_failure,
        )
    except Exception as exc:
        _read_failed(
            "blocked_by_check_failed", exc, raise_on_read_failure, repo=repo,
        )
        return None


def _scan_searches(
    repo: str, active_milestone: str | None, dispatch_label: str,
    held: frozenset, timeout: int | None, raise_on_read_failure: bool,
) -> dict | None:
    """The five claim scans in pickup order; the reads are `pick_issue`'s.

    A merged delivery keeps the merged label on the (still open) Issue, so
    the ready scan excludes it. The scan reads the whole ready queue (not
    just the first Issue) and checks the native dependency per Issue: an
    Issue with open blockers is skipped — no claim, no label change, no
    worktree — and the next ready Issue is considered. An `ai-epic` Issue is
    skipped too (`epic_not_claimed`, before the blockedBy check), as the
    three ordinary scans skip an `ai-release` one (`release_not_claimed`).
    The P0 scan runs first, then the bug scan, then the plain one, each with
    the same exclusions and, with a configured `active_milestone`, the same
    `milestone:"<title>"` scope in the query (see `ready_searches`); a failed
    scan still fails open, never a silent claim of the wrong version. `held`
    carries the deliveries live co-runners work on RIGHT NOW, so a second
    runner re-scanning in the same tick yields instead of claiming the same
    Issue (#1319), and `timeout` is the CALLER's read bound (the status
    view's #1668), because the ready decision is one function for both
    readers (Issue #1773). The release fallback (a release is a closing
    action, never ahead of an ordinary delivery) and the Issue #842
    external-takeover scan (FIFTH and last: the one scan without the
    Milestone qualifier, restricted by the code-layer marker guard) follow.
    """
    for search in ready_searches(active_milestone, dispatch_label):
        picked = _pick_from_search(
            repo, search=search,
            json_fields="number,title,body,labels,blockedBy,author",
            timeout=timeout, held=held, ready_label=dispatch_label,
            raise_on_read_failure=raise_on_read_failure,
        )
        if picked is not None:
            return picked
    # Release fallback: only when no ordinary delivery
    # (p0/bug/plain) is claimable. The query keeps `label:ai-ready` +
    # `label:ai-release` and the same delivery-state exclusions; the Epic
    # and blockedBy guards still apply via `_pick_from_scan`. Issue
    # #663: the release candidate also passes the Milestone completeness
    # gate inside `_pick_from_scan`, so the query fetches `milestone`.
    picked = _pick_from_search(
        repo,
        search=release_fallback_search(active_milestone, dispatch_label),
        json_fields="number,title,body,labels,blockedBy,milestone",
        timeout=timeout, held=held, allow_release=True,
        active_milestone=active_milestone, ready_label=dispatch_label,
        raise_on_read_failure=raise_on_read_failure,
    )
    if picked is not None:
        return picked
    # External takeover fallback (Issue #842, decision D1): the FIFTH
    # and last scan — after every ordinary delivery and the release
    # fallback. It is the one scan WITHOUT the `milestone:"<title>"`
    # qualifier (an external contribution belongs to no version's
    # delivery scope, and the release gate must stay immune to external
    # PRs), so the code layer keeps the scope: only a ticket whose body
    # carries the exact triage marker is claimable here
    # (`external_only`).
    return _pick_from_search(
        repo, search=external_takeover_search(dispatch_label),
        json_fields="number,title,body,labels,blockedBy",
        timeout=timeout, held=held, external_only=True,
        ready_label=dispatch_label,
        raise_on_read_failure=raise_on_read_failure,
    )


def pick_next_issue(
    repos: list[str], active_milestone: str | None = None,
) -> tuple[str, dict] | None:
    """Scan sources in order; return the first ready issue and its source.

    Only the fresh ready scan lives here; the opened-PR resume, the
    in-flight restart and the deferred `ai-awaiting-merge` re-check are
    `pick_next_delivery`'s scans (Issue #1745: a delivery waiting for a
    maintainer never competes with them).
    """
    for repo in repos:
        issue = pick_issue(repo, active_milestone)
        if issue is not None:
            return repo, issue
    return None


def _run_preclaim_sweeps(
    repo: str, *, tick_run_id: str, repo_language: str,
    milestone: str | None, dispatch_label: str, slot_dir: Path,
    config: RunnerConfig | None, hooks: ResumeHooks,
) -> None:
    """The per-tick sweeps that run before the claim scans (bypasses).

    Epic and Milestone reconciliation, the orphan-PR sweep and the three
    automatic-recovery/stopped-ticket scans. Each is a pure bypass: a
    broken GitHub query is journaled and never prevents the ordinary
    delivery scans. Extracted from `pick_next_delivery` unchanged,
    because the size ratchet (`tools/size_ratchet.py`) keeps that
    function within its recorded ceiling (`claim.py::pick_next_delivery`).
    """
    # Epic reconciliation is a per-tick bypass: a broken GitHub query or
    # mutation must never prevent the ordinary delivery scans.
    try:
        reconcile_open_epics(repo, tick_run_id, repo_language)
    except Exception:
        LOGGER.exception("epic_reconcile_failed repo=%s", repo)
    # Milestone reconciliation intentionally follows the Epic sweep so a
    # just-closed final Epic can make its Milestone eligible this tick.
    # A classified 401/404 leaves a cross-process retry marker: systemd
    # starts a fresh Runner for every timer tick, so process-local
    # suppression would still issue and log the same failure every time.
    milestone_state_dir = slot_dir.parent
    if milestone_bookkeeping.milestone_reconcile_due(
        milestone_state_dir, repo,
    ):
        try:
            milestone_bookkeeping.reconcile_release_milestones(
                repo, tick_run_id,
            )
            milestone_bookkeeping.clear_milestone_reconcile_failure(
                milestone_state_dir, repo,
            )
        except milestone_bookkeeping.MilestoneReconcileError as exc:
            milestone_bookkeeping.record_milestone_reconcile_failure(
                milestone_state_dir, repo, exc,
            )
        except Exception:
            LOGGER.exception("milestone_reconcile_failed repo=%s", repo)
    # Orphan-PR reconciliation follows the same bypass
    # pattern: a broken GitHub query must never prevent the ordinary
    # delivery scans.
    try:
        reconcile_orphan_prs(
            repo, tick_run_id, hooks=hooks,
            language_code=repo_language,
            status_url=config.status_url if config is not None else None,
        )
    except Exception:
        LOGGER.exception("orphan_pr_reconcile_failed repo=%s", repo)
    # The two automatic-recovery scans run BEFORE the resume scan: an
    # `ai-blocked` Issue is terminal for every claim scan, and a
    # recovered precondition must put it back on the resumable path in
    # THIS tick — the missing check-read permission (Issue #1918), then
    # the base-branch-red scan (Issue #1825). Bypasses like the sweeps
    # above: a failed scan never prevents the ordinary delivery scans.
    try:
        check_permission.recover(repo)
    except Exception:
        LOGGER.exception("check_permission_scan_failed repo=%s", repo)
    try:
        base_ci_fix.recover(
            repo, language_code=repo_language, milestone=milestone,
            dispatch_label=dispatch_label,
        )
    except Exception:
        LOGGER.exception("base_ci_red_scan_failed repo=%s", repo)
    # The stopped-ticket scans: `ai-needs-detail` carries the typed
    # in-ticket commands (`/orbi split`, Issue #1927) and the three
    # delivery stops carry the stop answer (Issue #2221). A bypass like
    # the two recovery scans above.
    try:
        stopped_scans.run(
            repo, dispatch_label=dispatch_label,
            language_code=repo_language,
        )
    except Exception:
        LOGGER.exception("ticket_command_scan_failed repo=%s", repo)


def pick_next_delivery(
    repos: Sequence[str], slot_dir: Path, max_concurrency: int,
    active_milestone: str | None = None, config: RunnerConfig | None = None,
    *, hooks: ResumeHooks,
) -> tuple[str, dict, dict | None] | None:
    """Scan sources in order: resumable PRs, in-flight restarts, ready.

    Returns `(source_repo, issue, scene)` where `scene` is None for a
    fresh claim or a restart resume. Resuming an open PR keeps the
    single concurrency slot occupied by the same run (implement →
    review → fix → merge), so a second Pi is never started for a run
    that already has a PR. An in-flight Issue (a killed runner left
    `ai-in-progress` behind) is recovered before the ready
    scan: `process_issue`'s resume block reuses the newest worktree's
    run id, so the same progress comment is kept instead of a second
    run being started on an Issue that is already in flight.

    Issue #1745: an `ai-awaiting-merge` delivery waits for a maintainer,
    so it is NOT part of the opened-PR scan. It is re-checked
    (`pick_awaiting_merge_delivery`, the existing merge-only path) only
    after all three scans above found nothing for this tick. A
    maintainer-blocked PR therefore no longer starves the review, the
    restart and the fresh-claim scans; the cost is that after the
    maintainer acts the merge happens on the first otherwise-idle tick,
    not on the very next one.

    `active_milestone` scopes only the FRESH claim
    (`pick_issue`) — the resumable-PR and in-flight restart scans are
    resume states, and running an in-flight or opened-PR delivery to
    completion is never gated by a Milestone change.
    """
    # Issue #2305: the deliveries this tick's opened-PR scan found waiting
    # only for their own checks (an out-parameter of that scan, no second
    # query). They are the bounded reason to hold the fresh claim below.
    review_waiting: list[dict] = []
    # The sweep runs before a delivery is selected, so a fresh tick has no
    # task attempt yet.  Give its auditable comments one tick-scoped marker;
    # a selected delivery will replace this binding with its own attempt id.
    tick_run_id = current_run_id()
    if tick_run_id is None:
        tick_run_id = new_run_id()
        set_run_id(tick_run_id)
    for repo in repos:
        repo_language = (language.DEFAULT_LANGUAGE if config is None
                         else merged_repo_language(config, repo))
        milestone, dispatch_label = _repo_scan_keys(
            config, repo, active_milestone,
        )
        _run_preclaim_sweeps(
            repo, tick_run_id=tick_run_id, repo_language=repo_language,
            milestone=milestone, dispatch_label=dispatch_label,
            slot_dir=slot_dir, config=config, hooks=hooks,
        )
        selected = pick_resumable_delivery(
            repo, slot_dir, max_concurrency,
            repo_dir=config.repo_dir if config is not None else None,
            hooks=hooks, language_code=repo_language,
            ready_label=dispatch_label,
            status_url=config.status_url if config is not None else None,
            review_waiting=review_waiting, config=config,
        )
        if selected is not None:
            issue, scene = selected
            return repo, issue, scene
    # The restart scan keys on ai-in-progress alone (Issue #2309: the claim
    # removes the dispatch label), so it needs no repository policy read.
    for repo in repos:
        issue = pick_in_progress_issue(
            repo, slot_dir, max_concurrency,
            repo_dir=config.repo_dir if config is not None else None,
        )
        if issue is not None:
            return repo, issue, None
    # Issue #2305: the bounded exception to Issue #1473 — a delivery that
    # passed review and only waits for its checks keeps the last free slot.
    # ONLY the fresh claim is held: the restart resume above and the
    # awaiting-merge re-check below move as they always did, so an idle
    # tick still merges a delivery a maintainer already answered.
    if not review_wait.hold_fresh_claim(
            review_waiting, slot_dir, max_concurrency):
        for repo in repos:
            held = slot_held_deliveries(slot_dir, max_concurrency)
            issue = pick_ready_issue(repo, active_milestone, config, held)
            if issue is not None:
                return repo, issue, None
    # Issue #1745: a delivery waiting for a maintainer is re-checked LAST —
    # only on a tick where nothing above could move. Everything it needs
    # (the merge gate, the de-duplicated #1422 handoff) already exists; it
    # just never takes the tick away from reviewable, resumable or fresh
    # work.
    for repo in repos:
        repo_language = (language.DEFAULT_LANGUAGE if config is None
                         else merged_repo_language(config, repo))
        _, dispatch_label = _repo_scan_keys(config, repo, active_milestone)
        selected = pick_awaiting_merge_delivery(
            repo, slot_dir, max_concurrency,
            repo_dir=config.repo_dir if config is not None else None,
            hooks=hooks, language_code=repo_language,
            ready_label=dispatch_label,
            status_url=config.status_url if config is not None else None,
        )
        if selected is not None:
            issue, scene = selected
            return repo, issue, scene
    return None


def _repo_scan_keys(
    config: RunnerConfig | None, repo: str, active_milestone: str | None,
) -> tuple[str | None, str]:
    """Resolve one source repo's scan keys from its policy.

    Returns `(active_milestone, dispatch_label)`. The read is fail-open and
    a malformed repository file is ignored here (host keys keep the scan
    alive): the claim blocks the Issue with the readable reason instead of
    silently claiming nothing.
    """
    milestone, dispatch_label, _policy = _repo_scan_context(
        config, repo, active_milestone,
    )
    return milestone, dispatch_label


def _repo_scan_context(
    config: RunnerConfig | None, repo: str, active_milestone: str | None,
) -> tuple[str | None, str, RepoPolicy | None]:
    """Resolve one source repo's scan keys AND the policy they came from.

    The idle path needs the policy itself to know whether `active_milestone`
    is landed in the repository file or in the host config, so both are
    returned from the same read instead of reading the file twice.
    """
    if config is None:
        return active_milestone, delivery_labels.queue_label(), None
    try:
        policy = load_repo_policy(config, repo)
    except RepoConfigError as exc:
        event(
            "repo_config_invalid", level=logging.ERROR,
            repo=repo, reason=exc,
        )
        policy = None
    if policy is None:
        return active_milestone, delivery_labels.queue_label(), None
    return (
        policy.active_milestone
        if policy.active_milestone is not None
        else active_milestone,
        delivery_labels.queue_label(policy.dispatch_label or getattr(config, 'dispatch_label', None)),
        policy,
    )


def _live_held_deliveries(
    config: RunnerConfig | None,
) -> frozenset[tuple[str, int]]:
    """The deliveries live co-runners hold RIGHT NOW, from the host config.

    The claim path reads its slots through `slot_held_deliveries`
    (`pick_next_delivery`); this is the same read for a reader that has
    only the configuration — a host without a readable `slot_dir`
    contributes nothing (fail open: skip only what is provably held).
    """
    if config is None or config.slot_dir is None:
        return frozenset()
    return frozenset(
        slot_held_deliveries(config.slot_dir, config.max_concurrency)
    )


def pick_ready_issue(
    repo: str, active_milestone: str | None = None,
    config: RunnerConfig | None = None,
    held: frozenset | None = None,
    *, timeout: int | None = None, raise_on_read_failure: bool = False,
) -> dict | None:
    """The Issue the next fresh claim would pick: THE ready decision.

    Every reader of "which Issue is ready" asks THIS function, so the
    answer cannot drift into a second query (Issue #1773): the claim
    loop (`pick_next_delivery`) and `orbi status` (`cli.ready_issue`, with
    its own read bound) both arrive here. It carries the claim's own
    searches and delivery-state exclusions (see `ready_searches`), the
    repository policy's scan keys, the Epic/blockedBy/scene guards and
    the release + external-takeover fallbacks.

    `dispatch_label` and `active_milestone` are resolved from the
    repository policy before the scan (see `_repo_scan_keys`), `held`
    (the deliveries live co-runners work on) is passed through, and
    `timeout` bounds every scan's read and `raise_on_read_failure`
    decides what a failed read means to the caller: the claim fails open,
    while `orbi status` re-raises so a broken read is named as a failure
    and never rendered as an empty queue (`_read_failed`).

    An unset `held` reads the SAME live slots the claim reads, from the
    configuration's own `slot_dir`/`max_concurrency`
    (`_live_held_deliveries`): the status reader must not name a delivery
    a live co-runner already holds during the seconds between that
    runner's slot-identity write and its `ai-in-progress` label (Issue
    #1782). Both readers decide on the same held set, and no held logic
    lives in the CLI's `cli_status`.
    """
    if held is None:
        held = _live_held_deliveries(config)
    milestone, dispatch_label = _repo_scan_keys(
        config, repo, active_milestone,
    )
    if dispatch_label == delivery_labels.queue_label():
        return pick_issue(
            repo, milestone, held=held, timeout=timeout,
            raise_on_read_failure=raise_on_read_failure,
        )
    return pick_issue(
        repo, milestone, dispatch_label=dispatch_label, held=held,
        timeout=timeout, raise_on_read_failure=raise_on_read_failure,
    )
