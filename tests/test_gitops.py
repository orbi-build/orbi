"""Unit tests for the `orbi.gitops` leaf (Issue #785).

fetch / push-ordering / worktree / ancestor checks at the single
`run_command` seam: fakes patch the module seam or inject a
`command_runner`, and the git argv is asserted where the argv is the
contract. No test patches `runner` internals.
"""
import fcntl
import os
import subprocess
import time
from pathlib import Path

import pytest

from orbi import failure, gitops
from seam import seam


def test_module_is_a_leaf_and_never_imports_runner_release_pi_process():
    with open(gitops.__file__, encoding="utf-8") as handle:
        source = handle.read()
    for forbidden in ("from orbi.runner", "from orbi import runner",
                      "import orbi.runner", "from orbi.release",
                      "from orbi import release", "from orbi.pi_process",
                      "from orbi import pi_process"):
        assert forbidden not in source, forbidden


def test_task_branch_is_the_stable_delivery_identity():
    assert gitops.task_branch("orbi-build/orbi", 785) == \
        "orbi/orbi-build-orbi-issue-785"
    # The run id is accepted for compatibility but never part of the name:
    # retries must converge on one branch and one PR.
    assert gitops.task_branch("o/r", 4, "a1b2c3d4") == "orbi/o-r-issue-4"


def test_delivery_branch_prefix_is_what_task_branch_builds_on():
    """Issue #1776: the naming and the ownership check are one source."""
    prefix = gitops.delivery_branch_prefix("orbi-build/orbi")
    assert prefix == "orbi/orbi-build-orbi-issue-"
    assert gitops.task_branch("orbi-build/orbi", 12) == prefix + "12"


def test_is_delivery_branch_accepts_only_this_repos_stable_naming():
    """Issue #1776 acceptance 1: an `orbi/` prefix is not ownership — only
    `orbi/<owner>-<repo>-issue-<n>` for the configured source repo is."""
    repo = "orbi-build/orbi"
    assert gitops.is_delivery_branch(repo, gitops.task_branch(repo, 12)) is True
    for head in (
        "orbi/manual",
        "orbi/orbi-build-orbi-issue-",
        "orbi/orbi-build-orbi-issue-12x",
        "orbi/other-owner-other-repo-issue-3",
        "fix/bug",
        "",
    ):
        assert gitops.is_delivery_branch(repo, head) is False, head
    # The merged-PR read is a GraphQL node: a malformed one has no head.
    assert gitops.is_delivery_branch(repo, None) is False


def test_worktree_path_names_the_run_isolated_worktree(tmp_path):
    path = gitops.worktree_path(tmp_path, "orbi-build/orbi", 785, "a1b2c3d4")
    assert path == (
        tmp_path / ".worktrees" / "orbi-orbi-build-orbi-issue-785-a1b2c3d4"
    )


def test_latest_run_id_reads_the_newest_worktree(tmp_path):
    base = tmp_path / ".worktrees"
    (base / "orbi-o-r-issue-4-aaaaaaaa").mkdir(parents=True)
    older = base / "orbi-o-r-issue-4-aaaaaaaa"
    newer = base / "orbi-o-r-issue-4-bbbbbbbb"
    newer.mkdir()
    os.utime(older, (1, 1))
    assert gitops.latest_run_id(tmp_path, "o/r", 4) == "bbbbbbbb"

    empty = tmp_path / ".worktrees-empty"
    empty.mkdir()
    assert gitops.latest_run_id(empty.parent, "o/r", 99) is None


def test_is_ancestor_maps_exit_1_to_false(monkeypatch):
    commands = []

    def ok(command, **kwargs):
        commands.append(command)
        return ""

    def negative(command, **kwargs):
        commands.append(command)
        raise subprocess.CalledProcessError(1, command)

    def broken(command, **kwargs):
        raise subprocess.CalledProcessError(128, command)

    # exit 0 -> True
    monkeypatch.setattr(seam, "run_command", ok)
    assert gitops.is_ancestor("c1", "c2", cwd="/w") is True
    assert commands[-1] == ["git", "merge-base", "--is-ancestor", "c1", "c2"]

    monkeypatch.setattr(seam, "run_command", negative)
    assert gitops.is_ancestor("c1", "c2", cwd="/w") is False

    monkeypatch.setattr(seam, "run_command", broken)
    with pytest.raises(subprocess.CalledProcessError):
        gitops.is_ancestor("c1", "c2", cwd="/w")


def test_stable_branch_exists_probes_the_remote_head(monkeypatch):
    commands = []

    def run(command, **kwargs):
        commands.append((command, kwargs))
        return "ref\toid\n"

    monkeypatch.setattr(seam, "run_command", run)
    assert gitops.stable_branch_exists("/repo", "orbi/o-r-issue-4") is True
    command, kwargs = commands[-1]
    assert command == [
        "git", "ls-remote", "--heads", "origin",
        "refs/heads/orbi/o-r-issue-4",
    ]
    assert kwargs["cwd"] == "/repo"
    assert kwargs["timeout"] == gitops.GIT_NETWORK_TIMEOUT_SECONDS

    monkeypatch.setattr(seam, "run_command", lambda c, **k: "")
    assert gitops.stable_branch_exists("/repo", "branch") is False


def test_remote_branch_head_resolves_the_remote_sha(monkeypatch):
    """Issue #898: the pushed head is read from the remote itself, not
    from a local remote-tracking ref the fetch refspec may not cover."""
    commands = []

    def run(command, **kwargs):
        commands.append((command, kwargs))
        return "abc123\trefs/heads/orbi/o-r-issue-4\n"

    monkeypatch.setattr(seam, "run_command", run)
    assert gitops.remote_branch_head(
        "orbi/o-r-issue-4", cwd=Path("/work"),
    ) == "abc123"
    command, kwargs = commands[-1]
    assert command == [
        "git", "ls-remote", "--heads", "origin",
        "refs/heads/orbi/o-r-issue-4",
    ]
    assert kwargs["cwd"] == Path("/work")
    assert kwargs["timeout"] == gitops.GIT_NETWORK_TIMEOUT_SECONDS

    # Exit 0 with empty output: the remote has no such branch.
    monkeypatch.setattr(seam, "run_command", lambda c, **k: "")
    assert gitops.remote_branch_head(
        "orbi/o-r-issue-4", cwd=Path("/work"),
    ) is None


def test_create_worktree_from_the_frozen_base_sha(monkeypatch, tmp_path):
    commands = []
    monkeypatch.setattr(seam, "run_command", lambda c, **k: (
        commands.append(c), "")[1])

    path = gitops.create_worktree(
        tmp_path, "o/r", 4, "a1b2c3d4", "base123",
    )
    assert path == tmp_path / ".worktrees" / "orbi-o-r-issue-4-a1b2c3d4"
    assert commands == [
        ["git", "branch", "--list", "orbi/o-r-issue-4"],
        ["git", "worktree", "add", "-b", "orbi/o-r-issue-4", str(path),
         "base123"],
    ]


def test_create_worktree_reuses_a_local_orphan_branch(monkeypatch, tmp_path):
    commands = []
    monkeypatch.setattr(seam, "run_command", lambda c, **k: (
        commands.append(c), "orbi/o-r-issue-4")[1])

    path = gitops.create_worktree(
        tmp_path, "o/r", 4, "a1b2c3d4", "base123",
    )
    assert commands == [
        ["git", "branch", "--list", "orbi/o-r-issue-4"],
        # Issue #2441: the local branch is checked for a leftover worktree
        # still holding it before it is reused.
        ["git", "worktree", "list", "--porcelain"],
        ["git", "worktree", "add", str(path), "orbi/o-r-issue-4"],
    ]


def test_create_worktree_fetches_an_existing_remote_branch(
    monkeypatch, tmp_path,
):
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return ""

    monkeypatch.setattr(seam, "run_command", run)
    path = gitops.create_worktree(
        tmp_path, "o/r", 4, "a1b2c3d4", "base123",
        existing_branch=True,
    )
    # Issue #807: `--force` lets the rebuild clear a stale
    # missing-but-registered entry a deleted worktree leaves behind.
    # Issue #898: the fetch names the remote-tracking destination
    # explicitly — a bare branch name writes FETCH_HEAD only in a
    # `--single-branch` clone, and the reads below are `origin/<branch>`.
    assert commands == [
        ["git", "fetch", "origin",
         "+refs/heads/orbi/o-r-issue-4:refs/remotes/origin/orbi/o-r-issue-4"],
        ["git", "branch", "--list", "orbi/o-r-issue-4"],
        ["git", "worktree", "add", "--force", "-b", "orbi/o-r-issue-4",
         str(path), "origin/orbi/o-r-issue-4"],
    ]


def test_create_worktree_returns_the_existing_path(monkeypatch, tmp_path):
    commands = []
    monkeypatch.setattr(seam, "run_command", lambda c, **k: (
        commands.append(c), "")[1])
    existing = tmp_path / ".worktrees" / "orbi-o-r-issue-4-a1b2c3d4"
    existing.mkdir(parents=True)
    assert gitops.create_worktree(
        tmp_path, "o/r", 4, "a1b2c3d4", "base123", existing=existing,
    ) == existing
    assert commands == []


def test_create_release_worktree_reuses_the_registered_worktree(
    monkeypatch, tmp_path,
):
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        if command[:3] == ["git", "worktree", "list"]:
            return (
                f"worktree {tmp_path / '.worktrees' / 'orbi-o-r-issue-4-deadbeef'}\n"
                "HEAD abc\nbranch refs/heads/orbi/o-r-issue-4\n\n"
            )
        return ""

    monkeypatch.setattr(seam, "run_command", run)
    path = gitops.create_release_worktree(
        tmp_path, "o/r", 4, "deadbeef", "release123",
    )
    assert path == tmp_path / ".worktrees" / "orbi-o-r-issue-4-deadbeef"
    assert commands[-1] == ["git", "reset", "--hard", "release123"]


def test_freeze_base_fetches_under_the_lock_then_reads_the_sha(
    monkeypatch, tmp_path,
):
    commands = []
    monkeypatch.setattr(seam, "run_command", lambda c, **k: (
        commands.append(c), "abc1234")[1])

    sha = gitops.freeze_base(tmp_path, "main")
    assert sha == "abc1234"
    assert commands == [
        ["git", "fetch", "origin", "main"],
        ["git", "rev-parse", "origin/main"],
    ]
    assert (tmp_path / ".orbi" / "base-sync.lock").is_file()


def test_base_sync_lock_is_released_after_the_fetch(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "run_command", lambda c, **k: "")
    gitops.fetch_base_ref(tmp_path, "main", lock_timeout_seconds=1.0)
    # The lock is exclusive while held; after the call another flock must
    # succeed immediately.
    probe = os.open(
        str(gitops.base_sync_lock_path(tmp_path)),
        os.O_RDWR | os.O_CREAT, 0o644,
    )
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        fcntl.flock(probe, fcntl.LOCK_UN)
        os.close(probe)


def test_acquire_base_sync_lock_times_out_fail_fast(tmp_path):
    lock_path = gitops.base_sync_lock_path(tmp_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(gitops.BaseSyncLockError, match="base-sync.lock"):
            gitops.acquire_base_sync_lock(tmp_path, 0.2)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_fetch_base_ref_raises_the_remote_decided_missing_branch(
    monkeypatch, tmp_path,
):
    """Issue #1756: a missing base branch is decided by the remote's own
    answer (`git ls-remote --heads`), never by matching Git's error text
    — Git localizes that text, so the host locale would decide the reason."""
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command == ["git", "fetch", "origin", "develop"]:
            raise subprocess.CalledProcessError(
                128, command,
                stderr="致命错误：无法找到远程引用 refs/heads/develop",
            )
        return ""  # the branch probe: no such ref

    monkeypatch.setattr(seam, "run_command", run)
    with pytest.raises(failure.BaseBranchMissingError) as excinfo:
        gitops.fetch_base_ref(tmp_path, "develop", lock_timeout_seconds=1.0)

    error = excinfo.value
    assert error.base_branch == "develop"
    assert error.failure_record == failure.Failure(
        reason_code="base_branch_missing", action_code="fix_ticket",
        retry_safe=False,
    )
    assert calls == [
        ["git", "fetch", "origin", "develop"],
        ["git", "ls-remote", "--heads", "origin", "refs/heads/develop"],
    ]


def test_fetch_base_ref_keeps_the_fetch_error_when_the_remote_lists_the_branch(
    monkeypatch, tmp_path,
):
    """The remote lists the branch, so the fetch failure is something
    else: the original error (and its existing classification) stands."""
    fetch_error = subprocess.CalledProcessError(
        128, ["git", "fetch", "origin", "develop"],
        stderr="fatal: cannot lock ref 'refs/remotes/origin/develop'",
    )

    def run(command, **kwargs):
        if command[1] == "fetch":
            raise fetch_error
        return f"{'a' * 40}\trefs/heads/develop\n"

    monkeypatch.setattr(seam, "run_command", run)
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        gitops.fetch_base_ref(tmp_path, "develop", lock_timeout_seconds=1.0)
    assert excinfo.value is fetch_error


def test_fetch_base_ref_keeps_the_fetch_error_when_the_probe_fails(
    monkeypatch, tmp_path,
):
    """No answer from the remote (`ls-remote` itself fails) is never a
    missing branch: the original error propagates."""
    fetch_error = subprocess.CalledProcessError(
        128, ["git", "fetch", "origin", "develop"],
        stderr="fatal: cannot lock ref 'refs/remotes/origin/develop'",
    )
    probe_error = subprocess.CalledProcessError(
        128, ["git", "ls-remote", "--heads", "origin", "refs/heads/develop"],
        stderr="fatal: could not read from remote repository",
    )

    def run(command, **kwargs):
        if command[1] == "fetch":
            raise fetch_error
        raise probe_error

    monkeypatch.setattr(seam, "run_command", run)
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        gitops.fetch_base_ref(tmp_path, "develop", lock_timeout_seconds=1.0)
    assert excinfo.value is fetch_error


def test_fetch_base_ref_runs_the_fetch_in_the_requested_cwd(
    monkeypatch, tmp_path,
):
    commands = []
    monkeypatch.setattr(seam, "run_command", lambda c, **k: (
        commands.append((c, k)), "")[1])
    worktree = tmp_path / "wt"
    worktree.mkdir()
    gitops.fetch_base_ref(tmp_path, "main", cwd=worktree)
    assert commands[-1][0] == ["git", "fetch", "origin", "main"]
    assert commands[-1][1]["cwd"] == worktree


# --- Issue #2397: one module lists, creates and removes task worktrees ------
#
# `git worktree list --porcelain` was parsed in `gitops`, in the tick-start
# reclamation and again at claim time, and worktrees were removed with `rmtree`
# + a GLOBAL `git worktree prune` in `worktree_retention`. Prune rewrites the
# one `worktrees/` registry every worktree of the repository shares, so it can
# drop the entry of a worktree another process is creating at that moment. The
# parser and the removal now live here, once.

PORCELAIN = (
    "worktree /repo\n"
    "HEAD aaaa\n"
    "branch refs/heads/main\n"
    "\n"
    "worktree /repo/.worktrees/orbi-o-r-issue-4-deadbeef\n"
    "HEAD bbbb\n"
    "branch refs/heads/orbi/o-r-issue-4\n"
    "\n"
    "worktree /repo/.orbi/draft-view/a1b2c3d4\n"
    "HEAD cccc\n"
    "detached\n"
    "\n"
    "worktree /repo/.worktrees/gone\n"
    "HEAD dddd\n"
    "detached\n"
    "prunable gitdir file points to non-existent location\n"
)


def test_parse_worktree_list_reads_every_entry_path_and_branch():
    """The one parser: path plus checked-out branch (None when detached).

    The SHAPE is asserted against real git output (verified on git 2.43:
    one blank-line separated block per worktree, `worktree <path>` opening
    it, `branch refs/heads/<name>` for a checked-out branch, `detached`
    otherwise, `prunable <reason>` for a registration whose directory is
    gone — the last two carry no `branch` line).
    """
    entries = gitops.parse_worktree_list(PORCELAIN)
    assert [entry.path for entry in entries] == [
        Path("/repo"),
        Path("/repo/.worktrees/orbi-o-r-issue-4-deadbeef"),
        Path("/repo/.orbi/draft-view/a1b2c3d4"),
        Path("/repo/.worktrees/gone"),
    ]
    assert [entry.branch for entry in entries] == [
        "main", "orbi/o-r-issue-4", None, None,
    ]
    # A repository with no registered worktree prints nothing.
    assert gitops.parse_worktree_list("") == []
    assert gitops.parse_worktree_list("\n") == []


def _command_fake(monkeypatch, answer=lambda command: ""):
    """Record the git argv at the one seam and answer through `answer`."""
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return answer(command)

    monkeypatch.setattr(seam, "run_command", run)
    return calls


def test_list_worktrees_asks_git_once_and_parses_the_porcelain(monkeypatch):
    calls = _command_fake(monkeypatch, lambda command: PORCELAIN)
    entries = gitops.list_worktrees(Path("/repo"))
    assert calls == [
        (["git", "worktree", "list", "--porcelain"], {"cwd": Path("/repo")}),
    ]
    assert [entry.path for entry in entries] == [
        entry.path for entry in gitops.parse_worktree_list(PORCELAIN)
    ]


def test_remove_worktree_removes_one_registered_worktree_and_never_prunes(
    monkeypatch, tmp_path,
):
    """`git worktree remove --force` cleans THIS registration; no prune."""
    path = tmp_path / "w"
    calls = _command_fake(monkeypatch, lambda command: (
        f"worktree {path}\nHEAD abc\nbranch refs/heads/x\n"
        if command == ["git", "worktree", "list", "--porcelain"] else ""
    ))
    gitops.remove_worktree(tmp_path, path)
    assert [command for command, _kwargs in calls] == [
        ["git", "worktree", "list", "--porcelain"],
        ["git", "worktree", "remove", "--force", str(path)],
    ]
    assert not any("prune" in command for command, _kwargs in calls)


def test_remove_worktree_removes_the_directory_git_does_not_know(
    monkeypatch, tmp_path,
):
    """A scene whose registration is already gone is only directories."""
    scene = tmp_path / "scene"
    (scene / "candidate.py").parent.mkdir(parents=True)
    (scene / "candidate.py").write_text("wip\n", encoding="utf-8")
    calls = _command_fake(monkeypatch)
    gitops.remove_worktree(tmp_path, scene)
    assert not scene.exists()
    # Only the registration read ran: no git removal for an unknown path.
    assert [command for command, _kwargs in calls] == [
        ["git", "worktree", "list", "--porcelain"],
    ]


def test_remove_worktree_is_a_noop_for_a_scene_that_is_gone(
    monkeypatch, tmp_path,
):
    """Neither registered nor present: nothing to remove, no error."""
    calls = _command_fake(monkeypatch)
    gitops.remove_worktree(tmp_path, tmp_path / "never-existed")
    assert [command for command, _kwargs in calls] == [
        ["git", "worktree", "list", "--porcelain"],
    ]


def test_add_detached_worktree_is_the_draft_views_one_add(monkeypatch,
                                                         tmp_path):
    calls = _command_fake(monkeypatch)
    path = tmp_path / ".orbi" / "draft-view" / "a1b2c3d4"
    assert gitops.add_detached_worktree(tmp_path, path, "origin/main") == path
    assert calls == [(
        ["git", "worktree", "add", "--detach", "--force", str(path),
         "origin/main"],
        {"cwd": tmp_path},
    )]


def test_worktree_commands_live_only_in_gitops_and_never_prune():
    """Acceptance 3: `git worktree add/remove/list` run only in `gitops`.

    No module of the engine runs `git worktree prune`: the global prune
    rewrites the shared registry of every worktree of the repository (the
    `draft` path documents the damage), so the delivery path must never
    issue it. Sibling modules still *describe* the rule in prose.
    """
    source_dir = Path(gitops.__file__).parent
    command_owners = sorted(
        path.name for path in source_dir.glob("*.py")
        if '"git", "worktree"' in path.read_text(encoding="utf-8")
    )
    assert command_owners == ["gitops.py"]
    for path in sorted(source_dir.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert '"worktree", "prune"' not in text, path.name
