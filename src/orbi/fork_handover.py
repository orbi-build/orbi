#!/usr/bin/env python3
"""Bring a fork delivery up to date with its parent before the handover.

Orbi delivers in a fork under orbi-build and a person opens the upstream
pull request. The fork's default branch is a snapshot, so a branch tested
against it can be handed upstream after the parent moved (brig-sh/brig#402,
irahardianto/pi-mcp-extension#379, and the four September takeovers).

At the closeout, when GitHub reports a `parent` for the task repository,
the delivery branch absorbs the parent's CURRENT default-branch head with a
plain merge (never a rewrite, never a force push) and the same GitHub check
runs the delivery already uses are read again on the updated head. The
parent commit and the test result are recorded in the run state and rendered
in the Issue's progress comment by the caller.

A parent merge conflict, a failing check, or a check that never concludes
stops the delivery with a structured question instead of reporting a branch
that no longer applies to the upstream. A repository that is not a fork (or
whose parent cannot be read) is left exactly as it was.

This module imports no `runner` (CONSTITUTION Article 3.3) and calls no
`subprocess` directly (Article 3.4): every command goes through the seam in
`orbi.journal`.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import subprocess
import time
from pathlib import Path

from orbi import checks, delivery_push, failure, gitops, question, run_state
from orbi.failure_report import UnrecoverableDeliveryError
from orbi.github import commit_check_runs, run_gh_read_command
from orbi.git_transport import https_url_for, ssh_url_for
from orbi.journal import LOGGER, event, run_command, run_git_network_command

#: The run-state field carrying the handover evidence (parent commit + CI).
RECORD_KEY = "fork_handover"
#: The base-sync lock timeout used by every other fetch.
LOCK_TIMEOUT_SECONDS = 300.0
#: GitHub creates CheckRuns seconds after a push; an empty list on a
#: just-pushed commit is "not registered yet", not "nothing to test".
REGISTRATION_WAIT_SECONDS = 120.0
#: A check that never concludes is a bounded wait, like the release gate.
CI_WAIT_SECONDS = 1800.0
CI_POLL_INTERVAL_SECONDS = 30.0


class ForkHandoverStopped(UnrecoverableDeliveryError):
    """The parent update needs a person: conflict, failing or pending CI."""

    def __init__(self, message: str, *, stop_question=None) -> None:
        super().__init__(message)
        self.question = stop_question
        self.failure_record = failure.Failure(
            "human_decision_required",
            *failure.DISPOSITIONS["human_decision_required"],
        )


def parent_repository(repo: str) -> dict | None:
    """The task repository's parent, or None for a non-fork/unreadable one.

    The read is the repository resource's own `fork`/`parent` fields
    (docs.github.com/en/rest/repos/repos). The handover is an addition to
    the normal closeout, so an unreadable parent skips it instead of
    failing an otherwise healthy delivery; a GitHub rate limit still
    propagates and ends the tick.
    """
    try:
        raw = run_gh_read_command(
            ["gh", "api", f"repos/{repo}"], timeout=30,
            failure_log_level=logging.WARNING,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        LOGGER.warning(
            "fork_parent_unreadable (%s): %s", repo, exc,
        )
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        LOGGER.warning("fork_parent_unreadable (%s): invalid json", repo)
        return None
    if not isinstance(data, dict) or data.get("fork") is not True:
        return None
    parent = data.get("parent")
    if not isinstance(parent, dict):
        return None
    full_name = parent.get("full_name")
    default_branch = parent.get("default_branch")
    if not isinstance(full_name, str) or not full_name.strip():
        return None
    if not isinstance(default_branch, str) or not default_branch.strip():
        return None
    return {
        "full_name": full_name.strip(),
        "default_branch": default_branch.strip(),
    }


def bring_up_to_date(worktree: Path, *, repo: str, repo_dir: Path,
                     issue: int, parent: dict | None = None,
                     transport: str = "ssh") -> dict | None:
    """Merge the parent's current default-branch head into the worktree.

    Called by the closeout BEFORE the delivery push, so the pushed branch
    is the one that contains the parent commit. `transport` is the
    deployment's configured git transport (ssh/https), so the parent fetch
    uses the same channel as every other git data operation of the
    checkout. Returns the record to keep in the run state, or None when the
    repository is not a fork or the parent head is already an ancestor.
    """
    parent = parent or parent_repository(repo)
    if parent is None:
        return None
    parent_ref = _parent_ref(parent)
    # The fetch writes a ref in the shared repository, so it holds the one
    # base-sync lock every other fetch takes (the lock itself is
    # orbi.gitops.acquire_base_sync_lock); the finally releases it even
    # when the fetch fails.
    fd = gitops.acquire_base_sync_lock(repo_dir, LOCK_TIMEOUT_SECONDS)
    try:
        run_git_network_command(
            ["git", "fetch", _parent_url(parent, transport),
             f"+refs/heads/{parent['default_branch']}:{parent_ref}"],
            cwd=worktree,
        )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    parent_commit = run_command(
        ["git", "rev-parse", parent_ref], cwd=worktree,
    )
    if gitops.is_ancestor(parent_commit, "HEAD", cwd=worktree):
        LOGGER.info(
            "fork_parent_current (%s %s at %s)",
            repo, parent["full_name"], parent_commit,
        )
        # A resumed closeout keeps the record and re-tests the new head;
        # a fresh delivery that is already current has nothing to record.
        return read_record(worktree)
    try:
        # The ONE merge-into-the-branch primitive (orbi.delivery_push):
        # a parent conflict is rolled back and journaled there.
        head = delivery_push.merge_base_ref(
            worktree, parent_commit,
            base_branch=parent["default_branch"], base_sha=parent_commit,
            fork_parent=parent["full_name"],
        )
    except delivery_push.BaseMergeConflict:
        raise _conflict_stop(
            repo=repo, issue=issue, parent=parent, parent_commit=parent_commit,
        ) from None
    record = {
        "parent_repo": parent["full_name"],
        "parent_branch": parent["default_branch"],
        "parent_commit": parent_commit,
        "head": head,
        "tests": "pending",
        "checks": [],
    }
    _write_record(worktree, record)
    event(
        "base_absorbed", base_branch=parent["default_branch"],
        base_sha=parent_commit, fork_parent=parent["full_name"], head=head,
    )
    return record


def verify_updated_head(
        worktree: Path, *, repo: str, head: str, issue: int,
        record: dict | None = None,
        fetch_checks=commit_check_runs,
        sleep=time.sleep,
        wait_seconds: float = CI_WAIT_SECONDS,
        registration_seconds: float = REGISTRATION_WAIT_SECONDS,
        poll_interval: float = CI_POLL_INTERVAL_SECONDS) -> None:
    """Read the delivery's own CI on the updated head and record it.

    The check-run list is the same CI data the merge gate reads (issue
    #1889), so the fork handover adds no test policy. A failing check, or a
    pending one that outlasts the bounded wait, stops with a question.
    """
    record = record or read_record(worktree)
    if record is None:
        return
    runs = fetch_checks(repo, head)
    waited = 0.0
    while not runs and waited < registration_seconds:
        step = min(poll_interval, registration_seconds - waited)
        sleep(step)
        waited += step
        runs = fetch_checks(repo, head)
    if not runs:
        _record_result(worktree, head=head, runs=[])
        event("delivery_ci", commit=head, state="-", waited=f"{int(waited)}s")
        return
    while True:
        pending, failed, _passed = checks.classify_checks(runs)
        state = checks.test_status(runs)
        if failed:
            _record_result(worktree, head=head, runs=runs)
            event("delivery_ci", level=logging.ERROR, commit=head, state=state)
            raise _failed_stop(
                repo=repo, issue=issue, record=record, head=head,
                failed=[entry["name"] for entry in failed],
            )
        if not pending:
            _record_result(worktree, head=head, runs=runs)
            event(
                "delivery_ci", commit=head, state=state,
                waited=f"{int(waited)}s",
            )
            return
        event(
            "delivery_ci", level=logging.INFO, commit=head, state=state,
            waited=f"{int(waited)}s",
        )
        if waited >= wait_seconds:
            _record_result(worktree, head=head, runs=runs)
            event("delivery_ci", level=logging.ERROR, commit=head, state=state)
            raise _pending_stop(repo=repo, issue=issue, record=record, head=head)
        step = min(poll_interval, wait_seconds - waited)
        sleep(step)
        waited += step
        runs = fetch_checks(repo, head)


def read_record(worktree: Path) -> dict | None:
    """The handover evidence recorded for this delivery, or None."""
    try:
        state = run_state.read_run_state(worktree)
    except ValueError:
        return None
    record = state.get(RECORD_KEY) if isinstance(state, dict) else None
    return dict(record) if isinstance(record, dict) else None


def _write_record(worktree: Path, record: dict) -> None:
    """Store the evidence in the run state (observability, never the push)."""
    try:
        state = run_state.read_run_state(worktree)
    except ValueError:
        state = None
    if not isinstance(state, dict):
        LOGGER.warning("fork_handover_unrecorded (%s)", worktree)
        return
    state[RECORD_KEY] = record
    try:
        run_state.write_run_state_file(worktree, state)
    except OSError as exc:
        LOGGER.warning("fork_handover_unrecorded (%s): %s", worktree, exc)


def _record_result(worktree: Path, *, head: str, runs: list) -> None:
    record = read_record(worktree)
    if record is None:
        return
    _write_record(worktree, {
        **record, "head": head, "tests": checks.test_status(runs),
        "checks": runs,
    })


def _parent_url(parent: dict, transport: str) -> str:
    """The parent's git URL in the deployment's configured transport.

    The one repo-name-to-URL derivation (orbi.git_transport), so the
    parent fetch uses the same channel as every other git data operation
    of the checkout: the machine SSH key in ssh mode, the gh credential
    helper in https mode.
    """
    if transport == "https":
        return https_url_for(parent["full_name"])
    return ssh_url_for(parent["full_name"])


def _parent_ref(parent: dict) -> str:
    return f"refs/orbi/fork-parent/{parent['full_name'].replace('/', '-')}"


def _stop(*, message: str, summary: str, text: str, repo: str,
          issue: int) -> ForkHandoverStopped:
    stop = question.StopQuestion(
        question.DECISION_AUTHORITY,
        question.Question(
            id=question.next_id(question.question_history(issue, repo)),
            kind=question.KIND_TEXT, summary=summary, text=text,
        ),
    )
    return ForkHandoverStopped(message, stop_question=stop)


def _conflict_stop(*, repo: str, issue: int, parent: dict,
                   parent_commit: str) -> ForkHandoverStopped:
    where = f"{parent['full_name']} {parent['default_branch']} ({parent_commit})"
    return _stop(
        repo=repo, issue=issue,
        message=(
            f"the parent {where} conflicts with this delivery; the merge "
            "was rolled back and the branch is unchanged"
        ),
        summary=f"the parent {parent['full_name']} conflicts with this delivery",
        text=(
            f"Resolve the conflict between this branch and {where}, then "
            "re-queue the Issue so Orbi updates and re-tests the branch again."
        ),
    )


def _failed_stop(*, repo: str, issue: int, record: dict, head: str,
                 failed: list[str]) -> ForkHandoverStopped:
    where = f"{record['parent_repo']} {record['parent_branch']} ({record['parent_commit']})"
    names = ", ".join(failed)
    return _stop(
        repo=repo, issue=issue,
        message=(
            f"CI check(s) {names} failed on {head} after the branch was "
            f"updated to the parent {where}"
        ),
        summary=f"tests fail on {head} after updating to the parent",
        text=(
            f"Fix the failing check(s) {names} on {head} (parent {where}), "
            "then re-queue the Issue so Orbi re-runs the handover."
        ),
    )


def _pending_stop(*, repo: str, issue: int, record: dict,
                  head: str) -> ForkHandoverStopped:
    where = f"{record['parent_repo']} {record['parent_branch']} ({record['parent_commit']})"
    return _stop(
        repo=repo, issue=issue,
        message=(
            f"CI did not conclude on {head} after the branch was updated to "
            f"the parent {where}"
        ),
        summary=f"CI did not conclude on {head} after updating to the parent",
        text=(
            f"Wait for the checks on {head} to conclude (or inspect them), "
            "then re-queue the Issue so Orbi records the handover result."
        ),
    )
