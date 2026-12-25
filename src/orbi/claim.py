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
from collections.abc import Iterator, Sequence
from itertools import chain
from pathlib import Path

from orbi import base_ci_fix, check_permission, gh_rate_limit, gitops, open_issue_read, stopped_scans
from orbi import milestone as milestone_bookkeeping
from orbi import claim_decision
from orbi.claim_decision import is_epic, is_release
from orbi.config import RunnerConfig
from orbi import delivery_labels
from orbi.epic_reconciliation import (
    epic_audit, epic_audit_posted, epic_close_reason, epic_closed_evidence,
    verify_epic_complete,
)
from orbi.comment_write import comment_issue
from orbi.github import (
    close_issue,
    filter_same_repository_prs, issue_comments,
    issue_view, list_pull_requests, pr_comments,
)
from orbi.open_issue_read import SCAN_CEILING, SCAN_WINDOW, _scan_windows
from orbi.journal import LOGGER, current_run_id, event, new_run_id, set_run_id
from orbi.pilot_slots import slot_held_deliveries
from orbi.restart_scan import pick_in_progress_issue
from orbi.resume_scan import (
    ResumeHooks, pick_awaiting_merge_delivery, pick_resumable_delivery,
    unchanged_human_review_waits,
)
from orbi import language, review_wait, user_summary
from orbi.progress import run_marker
from orbi.effective_config import resolve_repo_context
from orbi.repo_config import merged_repo_language


# Ready pickup order: P0 urgent Issues are claimed before bugs, bugs before
# new features — if the delivery loop is broken, claiming enhancements only
# piles up unreviewed PRs, and a production outage (P0) must not wait behind
# ordinary work. The five pickup partitions (p0, bug, plain, release
# fallback, external takeover) are ALL built in memory from the tick's one
# open-Issue read (`orbi.open_issue_read`, Issue #2743), in this exact order.
# The shared delivery-state exclusions, Milestone scope and creation order
# live in that one reader, so no partition can drift out of the contract.

# The one windowed open-Issue read lives in `orbi.open_issue_read`
# (Issue #2743); the open-PR sweep keeps the same windowed read here.


def open_pr_scan_windows(
    repo: str, *, json_fields: str, timeout: int,
) -> Iterator[list[dict]]:
    """The ONE windowed read behind the tick's open-PR sweep (Issue #2488)."""
    return _scan_windows(lambda limit: list_pull_requests(
        repo, state="open", json_fields=json_fields, limit=limit,
        timeout=timeout,
    ))


def reconcile_open_epics(
    repo: str, run_id: str, language_code: str,
    dispatch_label: str | None = None,
) -> list[str]:
    """Sweep open Epics once per tick; ordinary pickup must not depend on it."""
    epics = open_issue_read.open_issues(
        repo, dispatch_label=dispatch_label,
    ).epics()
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
    skipped_wait_issues: set[int] | None = None,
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
        if skipped_wait_issues and issue_number in skipped_wait_issues:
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


def _pick_from_candidates(
    repo: str, issues: list[dict], *,
    raise_on_read_failure: bool, allow_release: bool = False,
    active_milestone: str | None = None, ready_label: str | None = None,
    external_only: bool = False, held: frozenset = frozenset(),
) -> dict | None:
    """Claim from ONE in-memory partition of the tick's open-Issue read."""
    return claim_decision.pick_from_scan(
        issues, repo, allow_release=allow_release,
        active_milestone=active_milestone, ready_label=ready_label,
        external_only=external_only, held=held,
        raise_on_read_failure=raise_on_read_failure,
        read_failed=_read_failed,
    )


def pick_issue(repo: str, active_milestone: str | None = None,
               dispatch_label: str | None = None,
               held: frozenset = frozenset(),
               timeout: int | None = None,
               raise_on_read_failure: bool = False) -> dict | None:
    """The fresh claim: the five scans behind ONE fail-open read contract.

    `_scan_searches` partitions the tick's ONE open-Issue read in pickup
    order (p0, bug, plain, release fallback, external takeover; Issue
    #2743). A failed read of ANY window lands here exactly once (`_read_failed`,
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
    `milestone:"<title>"` scope; a failed read still fails open, never a
    silent claim of the wrong version. `held`
    carries the deliveries live co-runners work on RIGHT NOW, so a second
    runner re-scanning in the same tick yields instead of claiming the same
    Issue (#1319), and `timeout` is the CALLER's read bound (the status
    view's #1668), because the ready decision is one function for both
    readers (Issue #1773). The release fallback (a release is a closing
    action, never ahead of an ordinary delivery) and the Issue #842
    external-takeover scan (FIFTH and last: the one scan without the
    Milestone qualifier, restricted by the code-layer marker guard) follow.
    """
    reader = open_issue_read.open_issues(
        repo, dispatch_label=dispatch_label, timeout=timeout,
    )
    for tier_label in (delivery_labels.P0_LABEL, delivery_labels.BUG_LABEL, None):
        picked = _pick_from_candidates(
            repo, reader.ready_candidates(
                active_milestone, tier_label=tier_label,
            ),
            raise_on_read_failure=raise_on_read_failure, held=held,
            ready_label=dispatch_label,
        )
        if picked is not None:
            return picked
    # Release fallback: only when no ordinary delivery (p0/bug/plain) is
    # claimable. The release candidate also passes the Milestone completeness
    # gate inside `claim_decision.pick_from_scan`.
    picked = _pick_from_candidates(
        repo, reader.release_candidates(active_milestone),
        raise_on_read_failure=raise_on_read_failure, held=held,
        allow_release=True, active_milestone=active_milestone,
        ready_label=dispatch_label,
    )
    if picked is not None:
        return picked
    # External takeover fallback (Issue #842, decision D1): the FIFTH and last
    # scan — the one partition without a Milestone scope; the code layer keeps
    # the scope with `external_only`.
    return _pick_from_candidates(
        repo, reader.external_candidates(),
        raise_on_read_failure=raise_on_read_failure, held=held,
        external_only=True, ready_label=dispatch_label,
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
    comment_cache: dict[int, list[dict]] | None = None,
    skipped_wait_issues: set[int] | None = None,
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
        reconcile_open_epics(
            repo, tick_run_id, repo_language, dispatch_label=dispatch_label,
        )
    except gh_rate_limit.GitHubRateLimited:
        raise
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
        except gh_rate_limit.GitHubRateLimited:
            raise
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
            skipped_wait_issues=skipped_wait_issues,
        )
    except gh_rate_limit.GitHubRateLimited:
        raise
    except Exception:
        LOGGER.exception("orphan_pr_reconcile_failed repo=%s", repo)
    # The two automatic-recovery scans run BEFORE the resume scan: an
    # `ai-blocked` Issue is terminal for every claim scan, and a
    # recovered precondition must put it back on the resumable path in
    # THIS tick — the missing check-read permission (Issue #1918), then
    # the base-branch-red scan (Issue #1825). Bypasses like the sweeps
    # above: a failed scan never prevents the ordinary delivery scans.
    try:
        check_permission.recover(repo, dispatch_label=dispatch_label)
    except gh_rate_limit.GitHubRateLimited:
        raise
    except Exception:
        LOGGER.exception("check_permission_scan_failed repo=%s", repo)
    try:
        base_ci_fix.recover(
            repo, language_code=repo_language, milestone=milestone,
            dispatch_label=dispatch_label,
        )
    except gh_rate_limit.GitHubRateLimited:
        raise
    except Exception:
        LOGGER.exception("base_ci_red_scan_failed repo=%s", repo)
    # The stopped-ticket scans: `ai-needs-detail` carries the typed
    # in-ticket commands (`/orbi split`, Issue #1927) and the three
    # delivery stops carry the stop answer (Issue #2221). A bypass like
    # the two recovery scans above.
    try:
        stopped_scans.run(
            repo, dispatch_label=dispatch_label,
            language_code=repo_language, comment_cache=comment_cache,
            skip_issues=skipped_wait_issues,
        )
    except gh_rate_limit.GitHubRateLimited:
        raise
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
        milestone, dispatch_label, _policy = resolve_repo_context(
            config, repo, active_milestone,
        )
        comment_cache: dict[int, list[dict]] = {}
        skipped_wait_issues = unchanged_human_review_waits(
            config, repo, dispatch_label,
        )
        _run_preclaim_sweeps(
            repo, tick_run_id=tick_run_id, repo_language=repo_language,
            milestone=milestone, dispatch_label=dispatch_label,
            slot_dir=slot_dir, config=config, hooks=hooks,
            comment_cache=comment_cache,
            skipped_wait_issues=skipped_wait_issues,
        )
        selected = pick_resumable_delivery(
            repo, slot_dir, max_concurrency,
            repo_dir=config.repo_dir if config is not None else None,
            hooks=hooks, language_code=repo_language,
            ready_label=dispatch_label,
            status_url=config.status_url if config is not None else None,
            review_waiting=review_waiting, config=config,
            comment_cache=comment_cache,
            skipped_wait_issues=skipped_wait_issues,
        )
        if selected is not None:
            issue, scene = selected
            return repo, issue, scene
    # The restart scan keys on ai-in-progress alone (Issue #2309: the claim
    # removes the dispatch label), so it needs no repository policy read.
    for repo in repos:
        _, dispatch_label, _ = resolve_repo_context(
            config, repo, active_milestone,
        )
        issue = pick_in_progress_issue(
            repo, slot_dir, max_concurrency,
            repo_dir=config.repo_dir if config is not None else None,
            dispatch_label=dispatch_label,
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
        _, dispatch_label, _policy = resolve_repo_context(
            config, repo, active_milestone,
        )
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


def observe_ready_issue(
    repo: str, active_milestone: str | None = None,
    config: RunnerConfig | None = None, *, timeout: int | None = None,
    raise_on_read_failure: bool = False, held: frozenset | None = None,
) -> dict | None:
    """The ready decision as an OBSERVER reads it: no claim log lines.

    `pick_ready_issue` is the one decision, and the claim loop itself calls
    it (`pick_next_delivery`), so its scan lines are the CLAIM's: the
    `picked` line means "an Issue was claimed for this run". A reader that
    asks the same question WITHOUT claiming — `orbi status` and the
    stale-pickup health check — must not journal that claim, so the scan's
    INFO lines are silenced here and only a failure (`WARNING` and above,
    e.g. `blocked_by_check_failed`) reaches the journal (Issues #1773,
    #2663). Both observers call THIS function, so the policy cannot drift
    between them.
    """
    level = LOGGER.level
    LOGGER.setLevel(max(level, logging.WARNING))
    try:
        return pick_ready_issue(
            repo, active_milestone, config, held, timeout=timeout,
            raise_on_read_failure=raise_on_read_failure,
        )
    finally:
        LOGGER.setLevel(level)


def pick_ready_issue(
    repo: str, active_milestone: str | None = None,
    config: RunnerConfig | None = None,
    held: frozenset | None = None,
    *, timeout: int | None = None, raise_on_read_failure: bool = False,
) -> dict | None:
    """The Issue the next fresh claim would pick: THE ready decision.

    Every reader of "which Issue is ready" asks THIS function, so the
    answer cannot drift into a second query (Issue #1773): the claim
    loop (`pick_next_delivery`) and the observers — `orbi status`
    (`cli.ready_issue`) and the stale-pickup health check, both through
    `observe_ready_issue` — arrive here. It carries the claim's own
    partitions and delivery-state exclusions (see `orbi.open_issue_read`), the
    repository policy's scan keys, the Epic/blockedBy/scene guards and
    the release + external-takeover fallbacks.

    `dispatch_label` and `active_milestone` are resolved from the
    repository policy before the scan (see
    `orbi.effective_config.resolve_repo_context`), `held`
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
    milestone, dispatch_label, _policy = resolve_repo_context(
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
