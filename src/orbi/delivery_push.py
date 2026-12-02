#!/usr/bin/env python3
"""Absorb the base branch into the delivery branch, then push it (Issues
#186, #2273, #2401).

ONE path for both halves of the closeout's last step: the ONE base merge
(`git merge origin/<base>`) and the ONE delivery push
(`git push origin HEAD:<branch>`). Two things outside the worktree can
make that push a non-fast-forward, and both are absorbed HERE:

- the BASE advanced while the agent worked — a plain merge of
  `origin/<base>` (the pre-#186 agent contract, now the Runner's),
- the DELIVERY BRANCH itself already carries pushed commits the worktree does
  not hold (Issue #2273): a steering correction restarts the running session
  in the same run, a branch was advanced on GitHub (the PR page's "Update
  branch"), an earlier run of the same Issue pushed. Without the absorb that
  push was rejected —

      ! [rejected] HEAD -> orbi/<owner>-<repo>-issue-<n> (fetch first)

  — and the delivery ended `ai-blocked` with nothing but Git's "Note about
  fast-forwards" hint on the Issue.

`absorb_pushed_commits` fast-forwards onto those commits (or merges them when
the two sides diverged, keeping both). A file conflict rolls the merge back
and stops with `DeliveryBranchChangedError`; the failure report renders that
failure's plain cause and next step (`orbi.failure_report`), so the reader
never has to read Git's hint to know what happened.

Every caller reaches those two commands through here (Issue #2401): the
closeout (`absorb_advanced_base` + `push_delivery_branch`), the merge gate
and the review tick (`absorb_origin_base`), and the base-branch move
(`orbi.base_branch_change`). A rejection is classified once, so the merge
gate no longer stops on an unclassified Git error.

A push rejected because the branch moved in the seconds between the fetch
and the push is recovered by ONE bounded fetch-merge-push: the branch is
fetched, its new commits are merged into the worktree and the push is
repeated (Issue #2530). Only a real merge conflict keeps the existing
conflict path; a branch that moves again during that one retry defers to the
next tick instead of asking a person to decide.

This module imports no `runner` (CONSTITUTION Article 3.3) and calls no
`subprocess` directly (Article 3.4): every git command goes through the one
seam in `orbi.journal`.
"""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from orbi import gitops, run_state
from orbi.gitops import fetch_base_ref
from orbi.journal import event, run_command, run_git_network_command
from orbi.pi_process import RecoverablePiFailure
from orbi.pr_head_sync import DeliveryBranchChangedError, fetch_delivery_branch

# Markers Git prints when a push is rejected because the remote ref moved
# (`! [rejected] ... (fetch first)`, `non-fast-forward`). They only tell that
# rejection apart from every other push failure; the reader-facing cause never
# repeats Git's hint text (Issue #2273).
_PUSH_REJECTED_MARKERS = (
    "[rejected]", "fetch first", "non-fast-forward", "updates were rejected",
)


class DeliveryBranchPushDeferred(RecoverablePiFailure):
    """The branch moved again during the one fetch-merge-push retry.

    The retry is bounded: a branch that keeps moving within the same
    attempt is the next tick's work, never a person's decision (Issue
    #2530). It rides the existing recoverable delivery path (the closeout
    keeps the run resumable, the review path goes `ai-fix-needed`); no
    `DeliveryBranchChangedError` record (a human decision) is attached.
    """


class BaseMergeConflict(RuntimeError):
    """The base merge conflicted; it was aborted and the head is unchanged.

    The rollback and the `base_merge_conflict` journal line already
    happened. The branch and base SHA travel on the exception so the
    caller's message can name them without a second guess.
    """

    def __init__(self, base_branch: str, base_sha: str) -> None:
        super().__init__(
            f"cannot absorb origin/{base_branch} ({base_sha}); "
            "resolve the merge conflict and retry"
        )
        self.base_branch = base_branch
        self.base_sha = base_sha


def merge_base_ref(
        worktree: Path, ref: str, *, base_branch: str,
        base_sha: str | None = None, **fields,
) -> str:
    """Plain-merge one ref into the worktree head; return that head.

    The ONE merge-into-the-delivery-branch primitive: the closeout's and
    the merge gate's `origin/<base>` absorb (Issue #2401), and the fork
    handover's fetched parent head (Issue #2536) call it, so a conflict is
    rolled back, journaled and raised in exactly one place. `fields` ride
    the journal line (`pr`, `head`, `branch`, `fork_parent`), so the common
    fields are identical for every caller and only that context differs.
    A conflict rolls the worktree back to the exact commit it had with
    `git merge --abort`, logs `base_merge_conflict` and raises
    `BaseMergeConflict`; no conflict is ever resolved here.
    """
    try:
        run_command(["git", "merge", ref], cwd=worktree)
    except subprocess.CalledProcessError as exc:
        run_command(["git", "merge", "--abort"], cwd=worktree)
        conflict_sha = base_sha or run_command(
            ["git", "rev-parse", f"origin/{base_branch}"], cwd=worktree,
        )
        event(
            "base_merge_conflict", level=logging.ERROR,
            base_branch=base_branch, base_sha=conflict_sha,
            returncode=exc.returncode,
            output=((exc.stderr or "") + (exc.stdout or "")).strip(),
            **fields,
        )
        raise BaseMergeConflict(base_branch, conflict_sha) from None
    return run_command(["git", "rev-parse", "HEAD"], cwd=worktree)


def merge_origin_base(worktree: Path, base_branch: str, *,
                      base_sha: str | None = None, **fields) -> str:
    """Plain-merge `origin/<base>` into the worktree head; return that head.

    The base-branch spelling of the ONE merge primitive `merge_base_ref`
    (Issue #2401): every path that absorbs the base branch uses it, and
    the fork handover reaches the same rollback/journal through the same
    primitive for the parent head (Issue #2536).
    """
    return merge_base_ref(
        worktree, f"origin/{base_branch}", base_branch=base_branch,
        base_sha=base_sha, **fields,
    )


def absorb_origin_base(worktree: Path, base_branch: str, head_ref: str, *,
                       repo_dir: Path, pr: int,
                       head: str) -> tuple[str, str]:
    """Merge the latest base into the head and push it.

    Returns `(absorbed head, base SHA)`. The push is `push_delivery_branch`
    — the closeout's own leaf — so a non-fast-forward rejection here is
    recovered the same way (fetch, merge, push once more; Issue #2530), and
    the remote head is read back against the head that actually landed, so a
    push that did not land is a loud failure instead of a silent defer.
    """
    base_sha = run_command(
        ["git", "rev-parse", f"origin/{base_branch}"], cwd=worktree,
    )
    merged = merge_origin_base(
        worktree, base_branch, base_sha=base_sha, pr=pr, head=head,
    )
    # The push may have absorbed a delivery branch that moved after the
    # base merge (Issue #2530); the returned head is what actually landed.
    merged = push_delivery_branch(worktree, head_ref, repo_dir=repo_dir)
    remote_head = gitops.remote_branch_head(head_ref, cwd=worktree)
    if remote_head != merged:
        raise RuntimeError(
            f"remote head {remote_head} does not match absorbed head "
            f"{merged} after push origin {head_ref}"
        )
    event(
        "base_absorbed", base_branch=base_branch, base_sha=base_sha,
        pr=pr, old_head=head, head=merged,
    )
    return merged, base_sha


def absorb_advanced_base(worktree: Path, base_branch: str, branch: str,
                         *, repo_dir: Path) -> None:
    """Absorb an advanced base into the task branch before the push.

    The fetch updates the shared remote-tracking ref, so it runs under the
    base-sync lock with the deployment checkout as the lock location. A
    lock timeout or a fetch error fails fast — no retry, no lock bypass.

    The base advanced while the agent worked: absorb it with a plain merge
    (the same base update the old agent prompt required). A conflict is
    rolled back: the worktree returns to the agent's exact commit boundary,
    the PR opens on the agent's head, and the existing review loop
    (ai-fix-needed -> the review session absorbs the base in-session)
    handles the rest — the state machine is unchanged.
    """
    fetch_base_ref(repo_dir, base_branch, cwd=worktree)
    freshness = run_state.assess_base_freshness(
        worktree, base_branch, head="HEAD",
    )
    if freshness is run_state.BaseFreshness.FRESH:
        return
    try:
        # The ONE base merge: a conflict is rolled back and journaled there,
        # and the PR opens on the agent's head.
        merge_origin_base(
            worktree, base_branch, branch=branch,
        )
    except BaseMergeConflict:
        return
    event("base_absorbed", base_branch=base_branch, branch=branch)


def absorb_pushed_commits(worktree: Path, branch: str, *,
                          repo_dir: Path) -> bool:
    """Make the local delivery branch carry what `origin/<branch>` has.

    Called by the closeout before its plain push and by the push leaf's one
    retry after a rejection (Issue #2530). `repo_dir` is the deployment
    checkout that owns the shared base-sync lock the fetch needs. Returns
    whether a remote commit was actually brought in: an unpushed branch (the
    first delivery's push), a local head that already contains the remote
    head (the PR's own earlier push, a killed session's unpushed commit) and
    a branch that did not move return False, so the caller can tell "this
    rejection is not a moved branch" apart without reading Git's text.
    """
    remote = gitops.remote_branch_head(branch, cwd=worktree)
    if remote is None or remote == run_command(
            ["git", "rev-parse", "HEAD"], cwd=worktree):
        # Never pushed yet, or the local head IS the pushed head.
        return False
    fetch_delivery_branch(repo_dir, branch, cwd=worktree)
    # Read the FETCHED head, so a branch that moved during the fetch is
    # merged too instead of being mistaken for an unchanged branch.
    remote = run_command(
        ["git", "rev-parse", f"refs/remotes/origin/{branch}"], cwd=worktree,
    )
    if gitops.is_ancestor(remote, "HEAD", cwd=worktree):
        # The local head already contains the pushed commits: a killed
        # session's unpushed commit is the ahead side, which the push
        # below carries as usual.
        return False
    local_head = run_command(["git", "rev-parse", "HEAD"], cwd=worktree)
    try:
        # A plain merge: a fast-forward when the local branch is behind,
        # a merge commit (both sides kept) when it diverged. Never
        # `--force`, never a reset.
        run_command(["git", "merge", f"origin/{branch}"], cwd=worktree)
    except subprocess.CalledProcessError as exc:
        run_command(["git", "merge", "--abort"], cwd=worktree)
        event(
            "delivery_branch_merge_conflict", level=logging.ERROR,
            branch=branch, local_head=local_head, remote_head=remote,
            # Git reports a merge conflict on stdout and a push rejection
            # on stderr: the event carries whichever spoke.
            output=((exc.stderr or "") + (exc.stdout or "")).strip(),
        )
        raise DeliveryBranchChangedError(
            f"the delivery branch {branch} changed on GitHub and its "
            f"changes conflict with this session's work; the merge was "
            f"rolled back and the local head {local_head} is unchanged",
            branch=branch, stderr=exc.stderr,
        ) from exc
    event(
        "delivery_branch_synced", branch=branch, previous_head=local_head,
        remote_head=remote,
    )
    return True


def push_delivery_branch(worktree: Path, branch: str, *,
                         repo_dir: Path) -> str:
    """Push the task branch, absorbing a branch that moved under the push.

    The ONE delivery push (never a force push): the closeout's push, the
    merge gate's and the review tick's base-absorb push and the base-branch
    move all go through here, so a non-fast-forward rejection is classified
    in exactly one place (Issues #2273, #2401).

    When the remote branch carries a commit this worktree lacks (someone
    pressed "Update branch", or the branch was advanced again between the
    fetch and the push), the branch is fetched, those commits are merged in
    and the push is repeated ONCE (Issue #2530). `repo_dir` is the
    deployment checkout that owns the base-sync lock the fetch needs.

    A merge conflict keeps the existing `DeliveryBranchChangedError` path
    (rolled back, human decision). A rejection with nothing to absorb (a
    repository rule or protected-branch refusal, an absent branch) keeps
    today's classified failure. A second rejection in the same attempt is
    `DeliveryBranchPushDeferred`: bounded, the next tick resumes — never a
    person's decision. Returns the final local head, which the caller must
    verify against the remote (the retry's merge advances HEAD).
    """
    try:
        _push(worktree, branch)
    except subprocess.CalledProcessError as exc:
        if not _push_was_rejected(exc):
            raise
        event(
            "delivery_branch_push_rejected", level=logging.ERROR,
            branch=branch, returncode=exc.returncode,
            output=((exc.stderr or "") + (exc.stdout or "")).strip(),
        )
        if not absorb_pushed_commits(worktree, branch, repo_dir=repo_dir):
            # Nothing the remote carries is missing here: this is not a
            # moved branch (a repository rule refused the push), so its
            # reason keeps today's classified failure.
            raise DeliveryBranchChangedError(
                f"the delivery branch {branch} changed on GitHub while this "
                "session ran, so the plain push was rejected: the branch "
                "carries a commit this worktree does not",
                branch=branch, stderr=exc.stderr,
            ) from exc
        try:
            _push(worktree, branch)
        except subprocess.CalledProcessError as retry_exc:
            if not _push_was_rejected(retry_exc):
                raise
            event(
                "delivery_branch_push_rejected", level=logging.WARNING,
                branch=branch, retry="exhausted",
                returncode=retry_exc.returncode,
                output=((retry_exc.stderr or "")
                        + (retry_exc.stdout or "")).strip(),
            )
            raise DeliveryBranchPushDeferred(
                f"the delivery branch {branch} moved again while this "
                "session absorbed it; the one retry did not land and the "
                "next tick resumes this delivery"
            ) from retry_exc
    return run_command(["git", "rev-parse", "HEAD"], cwd=worktree)


def _push(worktree: Path, branch: str) -> None:
    """The plain push command (never a force push)."""
    run_git_network_command(
        ["git", "push", "origin", f"HEAD:{branch}"], cwd=worktree,
    )


def _push_was_rejected(exc: subprocess.CalledProcessError) -> bool:
    """Whether a `git push` was rejected by an advanced remote ref."""
    stderr = (exc.stderr or "").lower()
    return any(marker in stderr for marker in _PUSH_REJECTED_MARKERS)
