"""The release gate's CI judgement of the release commit (Issue #2636).

Gate 2 of the release gates. Every check run the repository's OWN
workflows produced on the release commit must be `completed` with a
`success`/`neutral`/`skipped` conclusion (a failing, cancelled or error
check fails the gate; no check runs at all is recorded as such, not
invented — EXCEPT when the caller passes ``repo_has_ci=True``, the frozen
base already showed checks, so this repository runs CI and an empty list
on a freshly pushed commit means the checks have not REGISTERED yet
(GitHub creates CheckRuns seconds after the push): the gate then polls
within the same budget until the first check appears and never passes an
empty list as "nothing to gate"). A PENDING check (queued/in_progress —
the release commit is born from the last delivery merge, so its CI is
almost always still running) is not a conclusion: the gate polls until
every check completes (one `release_waiting_ci` journal line per poll, the
wait reflected through `on_wait`), then decides on the final conclusions.
Waiting past `ci_wait_seconds` fails with its own timeout reason,
explicitly distinct from a CI failure. The classifier is
`checks.classify_checks` (Issue #1889), shared with the merge gate.

A real `gh` failure (auth, rate limit, API error) propagates unchanged — a
gate that cannot be checked is a failed gate. The one exception is
GitHub's HTTP 403 **with quota left** for the check-runs query (read from
the response status, never from the output text): it is reported as a
missing Checks:read credential permission so the blocked release is
actionable. A rate-limited 403 (no quota left) is a transient GitHub
failure and propagates unchanged, so it requeues instead of asking for a
credential repair (Issue #1768). A wait budget that runs out raises
`failure.ReleaseGateWaitTimeout`, which the blocked comment reports as a
human decision rather than a transient failure (Issue #1760).

Why a check run is attributed to its workflow at all (the v0.7.86 scene,
2026-12-09): GitHub's Dependabot dependency-graph submission (`Graph
Update: pip in /.`, check `update-pip-graph`, event `dynamic`, path
`dynamic/dependabot/update-graph`) failed on GitHub's own HTTP 500 on the
release commit while both repository workflows passed. The repository can
neither fix nor rerun it (`gh run rerun 48225360533 --failed` → "This
workflow run cannot be retried"), and a requeued release re-reads the same
commit, so the ticket stayed `ai-blocked` until an unrelated commit landed
on main. Only GitHub's own runs are dropped: a red repository check such
as `tests` still fails the release with the same message as before.

The rest of the gate (the in-flight delivery wait) stays in
`orbi.release`; this module holds the CI half so each module keeps its own
ceiling (the same extraction `release_git` / `release_closeout` made,
Issue #1859).
"""
from __future__ import annotations

import subprocess
import time
from collections.abc import Callable

from orbi import checks, failure, gh_response
from orbi.config import RELEASE_CI_WAIT_SECONDS
from orbi.github import commit_check_runs, commit_workflow_runs
from orbi.journal import event

# Poll cadence while waiting: one `release_waiting_ci` journal line plus
# one progress-comment PATCH per poll — the same 30s GitHub cadence as the
# live progress heartbeat (PI_HEARTBEAT_SECONDS).
RELEASE_CI_POLL_INTERVAL = 30.0

# The path prefix the repository's OWN workflows live under. A run outside
# it was started by GitHub itself: the Dependabot dependency-graph
# submission arrives as event `dynamic`, path
# `dynamic/dependabot/update-graph`.
REPOSITORY_WORKFLOW_PATH_PREFIX = ".github/workflows/"


def _github_started_run(run: dict) -> bool:
    """True for a workflow run GitHub started on its own (Issue #2636)."""
    path = run.get("path")
    if not isinstance(path, str) or not path:
        # No readable path: judge its checks, exactly as before this filter
        # — a check run the gate cannot attribute is never dropped.
        return False
    return not path.startswith(REPOSITORY_WORKFLOW_PATH_PREFIX)


def repository_check_runs(check_runs: list, workflow_runs: list) -> list:
    """Keep only the check runs the repository's own workflows produced.

    A check run does not say which workflow produced it (its app is
    `github-actions` for the repository's CI and for GitHub's own runs
    alike); `check_suite.id` — the workflow run's `check_suite_id` — is
    the one stable link. A check run no workflow run claims (a third-party
    app such as Mintlify) is kept and judged exactly as before, the same CI
    the merge gate judges a PR by.
    """
    github_suites: set = set()
    for run in workflow_runs:
        suite = run.get("check_suite_id")
        if _github_started_run(run) and suite is not None:
            github_suites.add(suite)
    return [
        run for run in check_runs
        if (run.get("check_suite") or {}).get("id") not in github_suites
    ]


def fetch_check_runs(repo: str, commit: str) -> list[dict]:
    """The commit's check runs minus GitHub's own runs (Issue #2636)."""
    try:
        check_runs = commit_check_runs(repo, commit)
    except subprocess.CalledProcessError as error:
        # The response status — not the output text — tells a missing
        # Checks:read permission from every other read failure
        # (Issue #1760). A rate-limited 403 is GitHub's own limit, not a
        # permission: it propagates unchanged and classifies as the
        # transient failure that requeues (Issue #1768).
        if (gh_response.status_of(error) == 403
                and not gh_response.transient(error)):
            # Its own type: the status meaning travels on the type while
            # the reader-facing sentence names the missing scope, so
            # classification never reads the words (Issue #1760).
            raise failure.GitHubPermissionDenied(
                "CI gate could not be evaluated: the credential lacks "
                "Checks:read permission (GitHub returned HTTP 403 while "
                "listing check runs)"
            ) from error
        raise
    # Judge the repository's own CI only: GitHub starts runs on the commit
    # by itself, and the repository can neither fix nor rerun them, so
    # such a check must never block a release.
    return repository_check_runs(
        check_runs, commit_workflow_runs(repo, commit),
    )


def wait_for_final_check_runs(
        repo: str, release_commit: str, release_number: int, *,
        repo_has_ci: bool, ci_wait_seconds: float,
        on_wait: Callable[[str], None] | None,
        ) -> tuple[list[dict], float]:
    """Poll until every repository check run on the commit concluded.

    One `release_waiting_ci` journal line and one `on_wait` call per poll;
    a spent budget raises `failure.ReleaseGateWaitTimeout` with the wait
    reason, never a CI failure (Issue #1760).
    """
    check_runs = fetch_check_runs(repo, release_commit)
    waited = 0.0
    while True:
        # One pending/failed/passed rule for both GitHub shapes
        # (Issue #1889), shared with the merge gate.
        pending, _failed, _passed = checks.classify_checks(check_runs)
        if repo_has_ci and not check_runs:
            # An empty list on a just-pushed commit in a CI repository is
            # "not registered yet", not "nothing to gate" — wait for the
            # first check within the same budget; a timeout below fails
            # with the wait-timeout reason.
            detail = (
                "the first check run to register on the just-pushed "
                f"commit {release_commit} (GitHub creates CheckRuns "
                "seconds after the push)"
            )
        elif pending:
            detail = ", ".join(
                f"check '{check['name']}' is {check['status']}/"
                f"{check['conclusion']}" for check in pending
            )
        else:
            return check_runs, waited
        event(
            "release_waiting_ci", issue=release_number, commit=release_commit,
            pending=detail, waited=f"{int(waited)}s",
            limit=f"{int(ci_wait_seconds)}s",
        )
        if on_wait is not None:
            on_wait(
                f"{detail}; waited {int(waited)}s / "
                f"{int(ci_wait_seconds)}s"
            )
        if waited >= ci_wait_seconds:
            raise failure.ReleaseGateWaitTimeout(
                f"release gate: waiting for CI on the release commit "
                f"{release_commit} timed out after "
                f"{int(ci_wait_seconds)}s (still pending: {detail}) "
                "— wait timeout, not a CI failure"
            )
        step = min(RELEASE_CI_POLL_INTERVAL, ci_wait_seconds - waited)
        time.sleep(step)
        waited += step
        check_runs = fetch_check_runs(repo, release_commit)


def check_release_commit_ci(
        repo: str, release_commit: str, release_number: int, *,
        repo_has_ci: bool = False,
        ci_wait_seconds: float = RELEASE_CI_WAIT_SECONDS,
        on_wait: Callable[[str], None] | None = None,
        ) -> tuple[list[str], bool]:
    """Gate 2: judge the release commit by the repository's own CI.

    Returns ``(evidence, repo_has_ci)`` — the second element is whether
    any repository check run was observed on the gated commit, so the
    release flow can feed gate 1's observation (on the frozen base) into
    gate 2 (on the just-pushed version commit). The whole rule (final
    conclusions, the pending wait, the empty-list registration wait, the
    permission split, GitHub's own runs excluded) is the module docstring.
    """
    check_runs, waited = wait_for_final_check_runs(
        repo, release_commit, release_number,
        repo_has_ci=repo_has_ci, ci_wait_seconds=ci_wait_seconds,
        on_wait=on_wait,
    )
    _pending, failed, _passed = checks.classify_checks(check_runs)
    if failed:
        check = failed[0]
        raise RuntimeError(
            f"release gate: CI check '{check['name']}' is "
            f"{check['status']}/{check['conclusion']} "
            f"on the release commit {release_commit}"
        )
    if check_runs:
        return [
            f"CI on the release commit: {len(check_runs)} check(s) all "
            "success/neutral/skipped"
            + (f" (waited {int(waited)}s for pending checks)" if waited
               else "")
        ], True
    return [
        f"CI on the release commit: no check runs on "
        f"{release_commit} (nothing to gate)"
    ], False
