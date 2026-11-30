"""Decide when the review tick absorbs the base into a delivery branch
(Issues #877, #1626, #2423, #2401, #2480).

A delivery branch sits behind `origin/<base>` whenever the base moved after
its head was pushed. The merge itself, its rollback and the push are ONE
path — `orbi.delivery_push` (Issue #2401) — because every caller that
absorbs a base must classify a rejected push and journal a conflict the same
way. What lives here is only the review tick's DECISION: which red or
check-less head may be absorbed BEFORE its session runs
(`absorb_red_behind_head`, Issues #2423 and #2480).

A red check cannot pass review, and a check-less head whose review keeps
reporting a base-only failure has no other absorb either, so nothing else
would ever pick the base fix up — the delivery repeated the same result on
the same old head until it stopped.

This module imports no `orbi.review_merge` and no `orbi.merge_exec`
(Article 3.3); it imports no `runner` (CONSTITUTION Article 3.3) and calls
no `subprocess` directly (Article 3.4).
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from orbi import delivery_push, run_state
from orbi.checks import classify_checks
from orbi.github import pr_view
from orbi.gitops import fetch_base_ref
from orbi.journal import event, run_command


@dataclass(frozen=True)
class Absorbed:
    """What the review tick's ONE PR read decided (Issues #2423, #2442).

    `head` is the absorbed head when this tick merged and pushed the base;
    `conflicting` is GitHub's CONFLICTING mergeability, the flag the
    review round arms its in-session absorb on (Issue #877). `failed` and
    `base_tip` are the PR's failing check names and the fetched base tip
    the head CONTAINS — both stay empty unless the read established a base
    commit the head actually carries, which is what the base-branch-red
    decision compares (Issue #2442).
    """

    head: str | None = None
    conflicting: bool = False
    failed: tuple[str, ...] = ()
    base_tip: str | None = None


def absorb_red_behind_head(
    worktree: Path, pr: dict, base_branch: str, *, repo_dir: Path,
    review_round: int,
) -> Absorbed:
    """Absorb the base into a red or check-less, behind-only, conflict-free
    PR head.

    Issue #2423: ONE condition set — the PR is OPEN on the frozen head,
    GitHub reports it MERGEABLE (never CONFLICTING), its rollup holds at
    least one failure, and the head does not contain `origin/<base>`. Such
    a head can never pass review, so the review tick merges and pushes the
    base BEFORE any session runs and the next tick reviews the new head.
    Nothing here counts a round, posts a comment or writes a label.

    Issue #2480: a rollup with NO entry at all joins that arm from the
    SECOND round on (`review_round > 1`). In a repository with no CI nothing
    is ever reported, so the stale head's only "red" evidence is the review
    session's own run of the repository gate: from round two a session has
    already reported that failure on this exact head, may not merge the base
    for a conflict-free head, and the merge gate never runs because the
    verdict is not a pass. An empty rollup holds no check result the absorb
    could invalidate, so the behind-only head is absorbed and reviewed on
    the new head. The FIRST round still reviews the head: no session has run
    on it yet, and a pass reaches the merge gate's own absorb. A rollup that
    holds ANY entry — pending or concluded — keeps the #2423 rule: a CI
    result exists, so only a failure redirects the tick.

    The ONE PR read (state, mergeability, head, rollup) also answers the
    review tick's CONFLICTING arm, so the tick keeps a single read; an
    unreadable answer authorizes no absorb, exactly as before. Every other
    case — a moved head, a rollup with no failed check, a fresh head —
    returns a record with no absorbed head, and the caller decides from the
    answer: with a base tip the head contains, the failing names are the
    base-branch-red comparison's input (Issue #2442); without one it reviews
    as it always did. `delivery_push.BaseMergeConflict` propagates: the
    merge was rolled back and nothing was pushed.
    """
    try:
        state = pr_view(
            pr["number"], "state,mergeable,headRefOid,statusCheckRollup",
            cwd=worktree,
        )
    except (subprocess.CalledProcessError, ValueError, TypeError):
        return Absorbed()
    conflicting = state.get("mergeable") == "CONFLICTING"
    if (conflicting or state.get("state") != "OPEN"
            or state.get("headRefOid") != pr["head_oid"]):
        return Absorbed(conflicting=conflicting)
    rollup = state.get("statusCheckRollup") or []
    _pending, failed, _passed = classify_checks(rollup)
    if not failed and (rollup or review_round <= 1):
        # A CI result exists and none failed, or no session has reviewed
        # this check-less head yet (Issue #2480): nothing to redirect here.
        return Absorbed()
    fetch_base_ref(repo_dir, base_branch, cwd=worktree)
    failed_names = tuple(entry["name"] for entry in failed)
    if run_state.assess_base_freshness(
        worktree, base_branch, head=pr["head_oid"],
    ) is not run_state.BaseFreshness.ABSORBABLE:
        # FRESH (a CONFLICTING head was refused above): the head already
        # contains the fetched base tip, so that tip is the base commit
        # this red PR is compared with (Issue #2442).
        return Absorbed(failed=failed_names, base_tip=run_command(
            ["git", "rev-parse", f"origin/{base_branch}"], cwd=worktree,
        ))
    head, base_sha = delivery_push.absorb_origin_base(
        worktree, base_branch, pr["head_ref"],
        repo_dir=repo_dir, pr=pr["number"], head=pr["head_oid"],
    )
    # This tick's own push joins the engine push history (Issue #833), so
    # the merge record never counts the base merge as an outside commit.
    run_state.record_pushed_head(worktree, head)
    event(
        "review_base_absorbed", pr=pr["number"], base_branch=base_branch,
        head=head, failed=", ".join(failed_names) or "none",
    )
    return Absorbed(
        head=head, failed=failed_names, base_tip=base_sha,
    )
