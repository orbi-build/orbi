"""Git data operations: delivery naming, worktrees, fetch, ancestor checks.

One leaf for the git data operations the Runner and the extracted modules
share: the stable delivery naming (`task_branch`,
`worktree_path`, `latest_run_id`), the task worktree lifecycle (the one
listing/parser, creation, removal), the base fetch that freezes
`origin/<base>`, the ancestor checks of the delivery gates, and the
base-sync lock every fetch that updates the shared remote-tracking ref
must hold.

`git worktree add` / `remove` / `list` run HERE and nowhere else (Issue
#2397): listing, creation and removal of a task worktree are one
operation each, so every caller agrees about which worktrees exist.
Removal never runs a GLOBAL `git worktree prune` — the prune rewrites the
`worktrees/` registry every worktree of the repository shares and can
drop the fresh entry of a worktree another process is registering at that
moment — and `git worktree remove` already cleans the registration it
removes.

The only seam is `orbi.journal.run_command` (Article 3.4); besides
`journal` this module imports only the pure `failure` leaf, whose
`BaseBranchMissingError` carries the reason the base fetch decides.
"""
from __future__ import annotations

import fcntl
import logging
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from orbi import storage_capacity
from orbi.failure import BaseBranchMissingError
from orbi.journal import (
    GIT_NETWORK_TIMEOUT_SECONDS,
    LOGGER,
    event,
    run_command,
    run_git_network_command,
)
from orbi.worktree_registration import restore_missing_git_file

LOGGER = logging.getLogger("orbi.gitops")

BASE_SYNC_LOCK_NAME = "base-sync.lock"


class BaseSyncLockError(RuntimeError):
    """The base-sync flock could not be taken within the timeout.

    The lock orders every writer of the shared remote-tracking ref
    ``refs/remotes/origin/<base>`` and of the deployment tool env;
    a timeout means another Runner instance or the
    ExecStartPre preflight is syncing right now — fail fast, no retry.
    """

    def __init__(self, lock_path: Path, lock_timeout_seconds: float):
        super().__init__(
            f"could not take the base-sync lock {lock_path} "
            f"within {lock_timeout_seconds}s (another Runner "
            "instance or the ExecStartPre preflight is syncing "
            "the deployment checkout)"
        )


def delivery_branch_prefix(source_repo: str) -> str:
    """The prefix every delivery branch of ``source_repo`` carries.

    The one place the delivery naming is spelled (Issue #1776): the branch
    ``task_branch`` creates and the ownership check that reads a head
    branch both derive from it, so a self-hosted user's own ``orbi/manual``
    branch is never mistaken for an Orbi delivery.
    """
    return f"orbi/{source_repo.replace('/', '-')}-issue-"


def task_branch(source_repo: str, number: int, run_id: str | None = None) -> str:
    """Return the stable remote delivery identity for one Issue.

    ``run_id`` remains accepted for callers and compatibility, but is not
    part of the branch identity: retries must converge on one GitHub branch
    and therefore one open PR.
    """
    return f"{delivery_branch_prefix(source_repo)}{number}"


def is_delivery_branch(source_repo: str, head_branch: str) -> bool:
    """True when ``head_branch`` is ``source_repo``'s delivery branch.

    The single "did Orbi open this PR?" decision (Issue #1776): the
    CI-failure triage's external-contribution routing and the merged-PR
    notification both call it, so they can never disagree. Only
    ``orbi/<owner>-<repo>-issue-<n>` counts — an ``orbi/`` prefix alone
    (a head a self-hosted user named) or another repository's delivery
    branch does not.
    """
    prefix = delivery_branch_prefix(source_repo)
    if not isinstance(head_branch, str) or not head_branch.startswith(prefix):
        return False
    return head_branch[len(prefix):].isdigit()


def worktree_path(repo_dir: Path, source_repo: str, number: int,
                  run_id: str) -> Path:
    """Task worktrees live in the configured repo's .worktrees/ directory."""
    slug = source_repo.replace("/", "-")
    return (
        repo_dir / ".worktrees"
        / f"orbi-{slug}-issue-{number}-{run_id}"
    )


def latest_run_id(repo_dir: Path, source_repo: str, number: int) -> str | None:
    """Return the run id of the newest task worktree for the issue.

    The worktree directory name carries the run id — the state the
    release state machine reuses to resume the same run
    after a restart. Development runs use the stricter state-file
    discovery (`worktree_resume_scene`) instead.
    """
    slug = source_repo.replace("/", "-")
    pattern = f".worktrees/orbi-{slug}-issue-{number}-*"
    candidates = [
        path for path in repo_dir.glob(pattern) if path.is_dir()
    ]
    if not candidates:
        return None
    newest = max(candidates, key=lambda path: path.stat().st_mtime)
    return newest.name.rsplit("-", 1)[-1]


@dataclass(frozen=True)
class WorktreeEntry:
    """One registered worktree, as `git worktree list --porcelain` reports it.

    ``branch`` is the checked-out branch's short name, ``None`` for a
    detached (or prunable) entry.
    """

    path: Path
    branch: str | None


def parse_worktree_list(output: str) -> list[WorktreeEntry]:
    """Parse `git worktree list --porcelain` into its worktree entries.

    The ONE reading of that output (Issue #2397): one blank-line separated
    block per worktree, opened by ``worktree <path>`` and carrying
    ``branch <ref>`` for its checked-out branch. Creation, reclamation and
    removal decide from this set, so a second parser can never make them
    disagree about which worktrees exist.
    """
    entries: list[WorktreeEntry] = []
    for block in output.split("\n\n"):
        lines = block.splitlines()
        if not lines or not lines[0].startswith("worktree "):
            continue
        branch = None
        for line in lines[1:]:
            if line.startswith("branch "):
                branch = line.removeprefix("branch ").removeprefix(
                    "refs/heads/",
                )
        entries.append(WorktreeEntry(
            path=Path(lines[0].removeprefix("worktree ")), branch=branch,
        ))
    return entries


def list_worktrees(repo_dir: Path) -> list[WorktreeEntry]:
    """The registered worktrees of `repo_dir`, from the one parser."""
    return parse_worktree_list(run_command(
        ["git", "worktree", "list", "--porcelain"], cwd=repo_dir,
    ))


def is_ancestor(commit: str, base: str, *, cwd: Path) -> bool:
    """Return whether *commit* is reachable from *base*.

    Git uses exit code 1 for the normal negative answer. Any other failure
    means the check itself could not be performed and must be surfaced.
    """
    try:
        run_command(
            ["git", "merge-base", "--is-ancestor", commit, base], cwd=cwd,
        )
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        return False
    return True


def stable_branch_exists(repo_dir: Path, branch: str) -> bool:
    """Return whether the stable delivery branch exists on origin."""
    raw = run_command(
        ["git", "ls-remote", "--heads", "origin", f"refs/heads/{branch}"],
        cwd=repo_dir, timeout=GIT_NETWORK_TIMEOUT_SECONDS,
    )
    return bool(raw.strip())


def remote_branch_head(branch: str, *, cwd: Path) -> str | None:
    """Return the remote ``refs/heads/<branch>`` head, or None when absent.

    ``git rev-parse origin/<branch>`` only resolves when the configured
    fetch refspec maps that branch into ``refs/remotes/origin/``: a
    ``git clone --single-branch`` checkout maps only the base branch, so
    a freshly pushed delivery branch has no local remote-tracking ref and
    the rev-parse exits 128 after a successful push (Issue #898).
    ``git ls-remote`` asks the remote directly and is independent of the
    refspec; it writes no ref, so no base-sync lock is needed. The exact
    ref pattern matches at most one ref: exit 0 with empty output means
    the remote has no such branch (None); any non-zero exit is a real
    failure (network/auth) and propagates.
    """
    raw = run_command(
        ["git", "ls-remote", "--heads", "origin", f"refs/heads/{branch}"],
        cwd=cwd, timeout=GIT_NETWORK_TIMEOUT_SECONDS,
    )
    return raw.split()[0] if raw.strip() else None


def create_worktree(repo_dir: Path, source_repo: str, number: int,
                    run_id: str, base_sha: str,
                    existing: Path | None = None,
                    existing_branch: bool = False,
                    branch: str | None = None,
                    pr_number: int | None = None) -> Path:
    """Create the task worktree from the frozen base SHA, never HEAD.

    An existing path is reused: only a resumed run (same run id after a
    process restart) reaches that state, and its worktree is the scene
    the run continues in. `existing` is the VERIFIED resume
    scene: after a repo rename the scene's path carries
    the OLD slug, so the derived path would miss it and a second
    worktree would be created — the verified scene is returned as-is.

    `branch` overrides the stable delivery branch name: an EXTERNAL
    takeover checks out the contributor's own head branch,
    the identity the takeover PR is frozen on. `pr_number` makes an
    external takeover fetch the base repository's pull ref, which also
    works when the head branch exists only in a fork. With
    `existing_branch` the named branch is fetched and reused (behind the
    remote it is fast-forwarded, ahead of or diverged from it REUSED as-is —
    those are the delivery's own commits and the closeout absorbs the pushed
    ones, Issue #2273; a missing branch is created from `origin/<branch>`
    with `--force` so the stale missing-but-registered entry a deleted
    worktree leaves behind cannot block the rebuild); without it the branch
    is created from the frozen base.

    A local branch that already exists only in the orphan scene (no remote
    counterpart) is reused as-is rather than re-created with `-b`, which
    git exits 255 on; only a leftover worktree still holding it is
    reclaimed and the branch re-created from the base (Issue #2441).
    """
    if existing is not None and existing.is_dir():
        return existing
    path = worktree_path(repo_dir, source_repo, number, run_id)
    if path.exists():
        return path
    branch = branch or task_branch(source_repo, number, run_id)
    if existing_branch:
        # The branch is the delivery identity.  Fetch it, then create the
        # run-isolated worktree from its remote HEAD rather than the base.
        # The fetch always names its destination explicitly: a bare
        # `git fetch origin <branch>` leaves FETCH_HEAD only — it does not
        # create `refs/remotes/origin/<branch>` when the clone's fetch
        # refspec does not cover that branch (a `--single-branch` clone),
        # and every read below is `origin/<branch>` (Issue #898).
        fetch_ref = (
            f"+pull/{pr_number}/head:refs/remotes/origin/{branch}"
            if pr_number is not None
            else f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
        )
        run_git_network_command(
            ["git", "fetch", "origin", fetch_ref], cwd=repo_dir,
        )
        local = run_command(
            ["git", "branch", "--list", branch], cwd=repo_dir,
        )
        if local.strip():
            local_head = run_command(
                ["git", "rev-parse", branch], cwd=repo_dir,
            )
            remote_head = run_command(
                ["git", "rev-parse", f"origin/{branch}"], cwd=repo_dir,
            )
            if local_head != remote_head:
                if is_ancestor(local_head, remote_head, cwd=repo_dir):
                    # Behind: fast-forward onto the pushed head.
                    run_command([
                        "git", "branch", "--force", branch,
                        f"origin/{branch}",
                    ], cwd=repo_dir)
                # Ahead or diverged: a rejected push's own commits (Issue
                # #2273) are reused as-is; the closeout absorbs the pushed
                # ones. Raising here blocked every later run of the Issue.
            storage_capacity.run_worktree_command(repo_dir, path, [
                "git", "worktree", "add", "--force", str(path), branch,
            ], cleanup=remove_worktree)
        else:
            storage_capacity.run_worktree_command(repo_dir, path, [
                "git", "worktree", "add", "--force", "-b", branch,
                str(path), f"origin/{branch}",
            ], cleanup=remove_worktree)
    else:
        # A SIGKILLed run can leave the
        # stable branch behind with no worktree and no remote counterpart
        # (a pure orphan).  `worktree add -b` cannot re-create it — git
        # exits 255 (`fatal: a branch named ... already exists`) and the
        # claim used to be burned into terminal `ai-blocked`.  The branch
        # is the delivery identity, so a local one is reused as-is; only
        # a missing branch is created from the frozen base SHA.
        local = run_command(
            ["git", "branch", "--list", branch], cwd=repo_dir,
        )
        # A leftover worktree holding the branch (a re-queued Issue, never
        # pushed, Issue #2441) is removed: the fresh claim starts at base.
        if not local.strip() or reclaim_leftover_worktree(repo_dir, branch):
            storage_capacity.run_worktree_command(repo_dir, path, [
                "git", "worktree", "add", "-b", branch, str(path), base_sha,
            ], cleanup=remove_worktree)
        else:
            storage_capacity.run_worktree_command(repo_dir, path, [
                "git", "worktree", "add", str(path), branch], remove_worktree)
    return path


def reclaim_leftover_worktree(repo_dir: Path, branch: str) -> bool:
    """Remove every leftover worktree still holding *branch* (Issue #2441).

    A re-queued Issue whose previous run left its task worktree behind
    (the stable branch checked out, never pushed, no PR) is a FRESH
    claim: the delivery must start on a worktree from the current base,
    while `git worktree add` refuses a branch checked out elsewhere. Every
    stale scene is removed — a continuation on the branch registers a
    second one with `--force` — and then its unpushed local branch, so the
    caller can create the branch from the frozen base. Returns True when a
    leftover was removed, False when the branch is not checked out.

    The open-PR/remote-branch scene never reaches this helper (the caller
    continues on that branch); a failure removing a leftover raises, so
    the claim fails with the real command error.
    """
    leftovers = [
        entry.path for entry in list_worktrees(repo_dir)
        if entry.branch == branch
    ]
    for leftover in leftovers:
        remove_worktree(repo_dir, leftover)
        event(
            "leftover_worktree_reclaimed", branch=branch,
            worktree=str(leftover),
        )
    if not leftovers:
        return False
    # Only once every holder is gone can git delete the branch.
    run_command(["git", "branch", "-D", branch], cwd=repo_dir)
    return True


def add_detached_worktree(repo_dir: Path, path: Path, commit: str) -> Path:
    """Add a detached worktree of `commit` — a draft's repository view.

    `--detach` keeps the view off every branch, so a draft can neither
    move the checkout nor a delivery's worktree, and only the caller's
    fetch writes shared state. `--force` re-creates over the `prunable`
    entry a killed draft left at the same path: that local re-creation is
    the alternative to a GLOBAL `git worktree prune`, which would touch
    the registry a delivery running at the same time is writing to.
    """
    path = Path(path)
    run_command(
        ["git", "worktree", "add", "--detach", "--force", str(path), commit],
        cwd=repo_dir,
    )
    return path


def remove_worktree(repo_dir: Path, path: Path) -> None:
    """Remove one task worktree — its own registration, never a prune.

    `git worktree remove --force` deletes the working tree AND its entry in
    the shared ``worktrees/`` registry, touching only THIS worktree; a
    GLOBAL `git worktree prune` would rewrite the registry another
    process's fresh worktree is being written into (`draft` never prunes).

    A missing worktree `.git` pointer is repaired first (Issue #2541).

    A path git does not know (its registration is already gone) is only
    directories; a path neither registered nor present is nothing to
    remove, so a cleanup a previous pass already did stays a no-op.
    """
    path = Path(path)
    registered = any(
        os.path.realpath(entry.path) == os.path.realpath(path)
        for entry in list_worktrees(repo_dir)
    )
    if registered:
        restore_missing_git_file(repo_dir, path)
        run_command(
            ["git", "worktree", "remove", "--force", str(path)],
            cwd=repo_dir,
        )
    elif path.is_dir():
        shutil.rmtree(path)


def create_release_worktree(repo_dir: Path, source_repo: str, number: int,
                            run_id: str, release_commit: str) -> Path:
    """Prepare the release worktree at this attempt's verified commit.

    Release worktrees have no resumable session semantics.  A failed release
    may leave the stable branch checked out in an older, run-specific
    worktree, so reusing ``create_worktree(..., existing_branch=True)`` would
    incorrectly preserve that old position.  Find that worktree when it is
    registered, otherwise create one from the local stable branch (or the
    release commit), then hard-reset it to the commit whose gates just passed.
    """
    branch = task_branch(source_repo, number, run_id)
    current_path = next(
        (entry.path for entry in list_worktrees(repo_dir)
         if entry.branch == branch),
        None,
    )
    if current_path is None:
        local = run_command(
            ["git", "branch", "--list", branch], cwd=repo_dir,
        )
        if local.strip():
            current_path = worktree_path(
                repo_dir, source_repo, number, run_id,
            )
            run_command([
                "git", "worktree", "add", "--force", str(current_path),
                branch,
            ], cwd=repo_dir)
        else:
            current_path = create_worktree(
                repo_dir, source_repo, number, run_id, release_commit,
            )
    run_command(["git", "reset", "--hard", release_commit], cwd=current_path)
    return current_path


def base_sync_lock_path(repo_dir: Path) -> Path:
    """The lock file serializing ALL writers of the deployment base
    checkout and its tool env.

    Two timer instances may start in the same tick, so the service
    template's `ExecStartPre` wraps the fetch + fast-forward in a
    short-lived `flock` on this SAME file, and the Python-side
    checkout sync and the CLI install refresh take the same lock: the
    main worktree and the tool env are never written concurrently.
    The lock lives in the shared state dir (next to the slot files),
    never in a per-process temp dir.

    The same lock covers EVERY fetch that updates the
    shared remote-tracking ref ``refs/remotes/origin/<base>``: task
    worktrees share the deployment checkout's common dir, so an
    unlocked concurrent fetch (Runner verify/gate/confirm, the Pi
    prompt-side fetch) races on that one ref and fails with
    ``cannot lock ref ... is at <X> but expected <Y>``.
    """
    return Path(repo_dir) / ".orbi" / BASE_SYNC_LOCK_NAME


def acquire_base_sync_lock(
    repo_dir: Path, lock_timeout_seconds: float,
) -> int:
    """Take the base-sync flock; fail fast when it is still held after
    the timeout. The kernel releases an flock when its holder exits,
    so a dead holder can never wedge the lock."""
    lock_path = base_sync_lock_path(repo_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    deadline = time.monotonic() + lock_timeout_seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except (BlockingIOError, InterruptedError, PermissionError):
            if time.monotonic() >= deadline:
                os.close(fd)
                event(
                    "base_sync_lock_timeout", level=logging.ERROR,
                    repo_dir=repo_dir, lock=lock_path,
                    timeout_seconds=lock_timeout_seconds,
                )
                raise BaseSyncLockError(lock_path, lock_timeout_seconds) from None
            time.sleep(0.1)


def _remote_branch_missing(base_branch: str, *, cwd: Path,
                           command_runner: Callable[..., str]) -> bool:
    """True only when the remote itself says it has no such branch.

    `git ls-remote --heads` is the remote's answer, independent of any
    localized error message: exit 0 with empty output means the ref does
    not exist. Any failure of the probe (network, auth, timeout) is no
    answer at all and is reported as "not missing", so the original fetch
    error keeps its existing classification (Issue #1756).
    """
    try:
        raw = command_runner(
            ["git", "ls-remote", "--heads", "origin",
             f"refs/heads/{base_branch}"],
            cwd=cwd, timeout=GIT_NETWORK_TIMEOUT_SECONDS,
        )
    except subprocess.SubprocessError:
        return False
    return not raw.strip()


def fetch_base_ref(repo_dir: Path, base_branch: str,
                   *, cwd: Path | None = None,
                   lock_timeout_seconds: float = 300.0,
                   command_runner: Callable[[list[str]], str] | None = None,
                   ) -> None:
    """Fetch ``origin/<base>`` under the base-sync lock.

    Every command that updates the shared remote-tracking ref
    ``refs/remotes/origin/<base>`` must run under the SAME lock in the
    deployment checkout's shared state dir (the one the ExecStartPre
    flock and ``sync_base_checkout`` use): worktrees share the common
    dir, so an unlocked concurrent fetch races on the ref and fails
    the session. ``repo_dir`` is the deployment checkout (the lock
    location); ``cwd`` is where the fetch runs (the task worktree for
    the Runner verify/gate/confirm paths, the checkout itself by
    default). ``command_runner`` overrides the command executor (the
    setup entry injects its own); by default the module's
    ``run_command`` is used. A lock timeout or a fetch error fails
    fast — no retry, no lock bypass. A fetch failure is confirmed
    against the remote (``git ls-remote --heads``); only an empty
    answer raises ``BaseBranchMissingError``, which already carries the
    failure record and the configured branch (Issue #1756).
    """
    if command_runner is None:
        command_runner = run_command
    fetch_cwd = cwd if cwd is not None else repo_dir
    fd = acquire_base_sync_lock(repo_dir, lock_timeout_seconds)
    try:
        try:
            run_git_network_command(
                ["git", "fetch", "origin", base_branch],
                cwd=fetch_cwd,
                command_runner=command_runner,
            )
        except subprocess.CalledProcessError as exc:
            # The reason is decided HERE, at the source, not later from
            # the error text: Git localizes this message (`LANG` /
            # `LC_MESSAGES`), so a text match classifies the same
            # failure differently on a non-English host (Issue #1756).
            if _remote_branch_missing(
                    base_branch, cwd=fetch_cwd,
                    command_runner=command_runner):
                # The failed fetch's own output travels with the failure
                # as evidence for the run details; it never decides the
                # reason (Issues #1749, #1753).
                raise BaseBranchMissingError(
                    base_branch, stderr=exc.stderr,
                ) from exc
            raise
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def freeze_base(repo_dir: Path, base_branch: str) -> str:
    """Fetch the remote and freeze the exact SHA of origin/<base_branch>.

    The fetch runs under the base-sync lock: it updates
    the shared remote-tracking ref, so it must not race the other
    Runner/Pi fetches on that ref.
    """
    fetch_base_ref(repo_dir, base_branch)
    return run_command(
        ["git", "rev-parse", f"origin/{base_branch}"], cwd=repo_dir,
    )


def pin_git_exclude(repo_dir: Path, pattern: str, *,
                    run_command) -> Path | None:
    """Idempotently pin `pattern` in the checkout's local git exclude.

    The exclude file is ``<git-path> info/exclude`` (repository-local
    metadata, never a tracked file). Returns that path when the pattern
    was handled, or ``None`` when `pattern` is already ignored (by this
    file, the repository ``.gitignore`` or the global excludes); the
    pattern is written at most once.
    """
    try:
        # Exit 1 is the "not ignored yet" branch handled below, not a
        # failure: the generic `command_failed` line must not reach the
        # setup output at ERROR for an expected non-zero probe
        # (`failure_log_level`, the #341/#730/#1085 contract).
        run_command(["git", "check-ignore", "--quiet", "--", pattern],
                    cwd=repo_dir, failure_log_level=logging.DEBUG)
        return None
    except subprocess.CalledProcessError:
        pass
    exclude = Path(run_command(
        ["git", "rev-parse", "--git-path", "info/exclude"], cwd=repo_dir))
    if not exclude.is_absolute():
        exclude = Path(repo_dir) / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if pattern not in existing.splitlines():
        exclude.write_text(
            existing + ("\n" if existing and not existing.endswith("\n") else "")
            + pattern + "\n", encoding="utf-8",
        )
    return exclude
