"""Issue #2759: storage capacity gate, pressure reclaim and checkout ENOSPC.

Narrowed scope: statvfs capacity gate before claims, pressure branch in
`reclaim_released_worktrees`, ENOSPC/EDQUOT checkout outcome that re-queues
the Issue with one incident comment, and stderr tails that keep the fatal line.
"""
from __future__ import annotations

import errno
import logging
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from orbi import config as config_domain
from orbi import failure, failure_report, gitops, progress, runner
from orbi import storage_capacity, storage_recovery
from seam import seam
from tests.fakes.github import install_absent_repo_policy
from tests.fakes.storage_capacity_fakes import (
    checkout_failure,
    closed_issue_view,
    existing_branch_run_command,
    fail_checkout_run_command,
    forbid_claim,
    patch_current_run_id,
    patch_max_reclaim,
    patch_measure_capacity,
    fail_permission_denied_run_command,
    patch_recovery_io,
    patch_statvfs,
    record_removals,
    stateful_gh,
)

NOW = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _absent_repo_policy(monkeypatch):
    install_absent_repo_policy(monkeypatch)


class _Stat:
    """A minimal os.statvfs result for the capacity tests."""

    f_bsize = 4096
    f_frsize = 4096

    def __init__(self, *, free_bytes: int, free_inodes: int | None = 100000,
                 total_inodes: int = 200000):
        self.f_bavail = free_bytes // self.f_frsize
        self.f_files = total_inodes
        self.f_ffree = free_inodes if free_inodes is not None else 0
        self.f_favail = free_inodes if free_inodes is not None else 0


def _capacity(*, free_bytes: int, free_inodes: int | None = 100000,
              floor_mb: float = 1) -> storage_capacity.Capacity:
    return storage_capacity.Capacity(
        free_bytes=free_bytes,
        free_inodes=free_inodes,
        floor_bytes=int(floor_mb * 1024 * 1024),
        min_free_inodes=storage_capacity.WORKTREE_MIN_FREE_INODES,
    )


# --- Configuration -----------------------------------------------------------

def test_load_config_defaults_worktree_free_floor_mb(tmp_path):
    path = tmp_path / "orbi.toml"
    path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    config = config_domain.load_config(path)
    assert config.worktree_free_floor_mb == 2048.0


def test_load_config_reads_explicit_worktree_free_floor_mb(tmp_path):
    path = tmp_path / "orbi.toml"
    path.write_text(
        'source_repos = ["owner/repo"]\nworktree_free_floor_mb = 512\n',
        encoding="utf-8",
    )
    assert config_domain.load_config(path).worktree_free_floor_mb == 512.0


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("true", "not a boolean"),
        ("-1", "non-negative"),
        ("nan", "finite"),
        ("inf", "finite"),
        ('"512"', "number"),
    ],
)
def test_load_config_rejects_invalid_worktree_free_floor_mb(
    tmp_path, value, reason,
):
    path = tmp_path / "orbi.toml"
    path.write_text(
        'source_repos = ["owner/repo"]\n'
        f"worktree_free_floor_mb = {value}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as excinfo:
        config_domain.load_config(path)
    assert "worktree_free_floor_mb" in str(excinfo.value)
    assert reason in str(excinfo.value)


def test_worktree_free_floor_mb_is_host_only():
    from orbi.repo_config import HOST_ONLY_KEYS

    assert "worktree_free_floor_mb" in HOST_ONLY_KEYS


# --- Capacity measurement ----------------------------------------------------

def test_measure_capacity_reads_free_bytes_and_inodes(tmp_path, monkeypatch):
    patch_statvfs(
        monkeypatch,
        lambda path: _Stat(free_bytes=300 * 1024 * 1024, free_inodes=5000),
    )
    snapshot = storage_capacity.measure_capacity(tmp_path, floor_mb=2048)
    assert snapshot is not None
    assert snapshot.free_bytes == 300 * 1024 * 1024
    assert snapshot.free_inodes == 5000
    assert snapshot.below_floor is True


def test_capacity_below_floor_checks_bytes_then_inodes():
    assert _capacity(free_bytes=1024).below_floor is True
    assert _capacity(free_bytes=1024 * 1024 * 1024).below_floor is False
    assert _capacity(
        free_bytes=1024 * 1024 * 1024, free_inodes=999,
    ).below_floor is True


def test_zero_floor_disables_the_capacity_policy():
    assert _capacity(
        free_bytes=0, free_inodes=0, floor_mb=0,
    ).below_floor is False


def test_unmeasurable_filesystem_fails_open(tmp_path, monkeypatch):
    def fail(path):
        raise OSError(errno.ENOENT, "missing")

    patch_statvfs(monkeypatch, fail)
    assert storage_capacity.measure_capacity(tmp_path, floor_mb=2048) is None
    config = config_domain.RunnerConfig(
        repo_dir=tmp_path, source_repos=("owner/repo",),
        worktree_free_floor_mb=2048,
    )
    assert storage_capacity.under_pressure(config) is False


# --- Capacity gate at claim --------------------------------------------------

def test_main_claim_gate_pauses_queue_below_floor(
    monkeypatch, tmp_path, caplog,
):
    forbid_claim(monkeypatch)
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    for name in ("prompt.md", "prompt_review.md"):
        (prompts / name).write_text("prompt", encoding="utf-8")
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\n'
        "worktree_free_floor_mb = 1000000000\n",
        encoding="utf-8",
    )
    with caplog.at_level(logging.INFO):
        assert runner.main(["--config", str(config_path)]) == 0
    assert "storage_capacity_hold" in caplog.text
    assert "floor_bytes=" in caplog.text


# --- Storage exhaustion classification at the source ------------------------

@pytest.mark.parametrize(
    "error",
    [
        subprocess.CalledProcessError(
            128, ["git", "worktree", "add"],
            stderr="fatal: cannot create directory at 'x': "
                   "No space left on device",
        ),
        OSError(errno.ENOSPC, "No space left on device"),
        OSError(errno.EDQUOT, "Disk quota exceeded"),
    ],
)
def test_storage_exhaustion_is_recognized_and_classified(error):
    assert storage_capacity.is_storage_exhaustion(error) is True
    record = failure.classify(failure.failure_detail(error), error=error)
    assert record.reason_code == "storage_exhausted"
    assert record.action_code == "requeue"
    assert record.retry_safe is True


def test_permission_denied_is_not_storage_exhaustion():
    error = subprocess.CalledProcessError(
        128, ["git", "worktree", "add"],
        stderr="fatal: cannot create directory at 'x': Permission denied",
    )
    assert storage_capacity.is_storage_exhaustion(error) is False
    record = failure.classify(failure.failure_detail(error), error=error)
    assert record.reason_code == "unclassified"
    assert record.action_code == "fix_ticket"


def test_storage_exhaustion_takes_the_original_fatal_line():
    error = subprocess.CalledProcessError(
        128, ["git", "worktree", "add"],
        stderr=("error: unable to write file a\n" * 100)
        + "fatal: cannot create directory at 'opensource/repos': "
          "No space left on device\n",
    )
    raised = storage_capacity.StorageExhaustedError.from_exception(error)
    assert raised.fatal_line == (
        "fatal: cannot create directory at 'opensource/repos': "
        "No space left on device"
    )
    record = failure.classify(failure.failure_detail(raised), error=raised)
    assert record.reason_code == "storage_exhausted"


# --- Checkout failure: incident comment, no ticket blame, requeue -----------

@pytest.mark.parametrize(
    "error",
    [
        subprocess.CalledProcessError(
            128, ["git", "worktree", "add"],
            stderr="error: unable to write file a\n"
                   "fatal: cannot create directory at '/home/alice/repo': "
                   "No space left on device\n",
        ),
        OSError(errno.ENOSPC, "No space left on device"),
        OSError(errno.EDQUOT, "Disk quota exceeded"),
    ],
    ids=["git-enospc", "os-enospc", "os-edquot"],
)
def test_checkout_storage_failure_requeues_without_blaming_ticket(
    monkeypatch, tmp_path, error,
):
    labels = ["ai-ready"]
    comments: list[str] = []
    final_sets = stateful_gh(monkeypatch, labels=labels, comments=comments)
    checkout_failure(monkeypatch, error)
    config = config_domain.RunnerConfig(
        repo_dir=tmp_path, prompt=tmp_path / "prompt.md",
        base_branch="main",
    )
    result = runner.process_issue(
        {"number": 9, "title": "A valid ticket",
         "labels": [{"name": "ai-ready"}]},
        config, "owner/repo",
    )
    assert result.kind == "requeued"
    # The claim happened, then the Issue went back to the queue: no
    # ai-blocked and no ai-fix-needed label anywhere.
    assert final_sets == [["ai-in-progress"], ["ai-ready"]]
    assert not any(
        label in ("ai-blocked", "ai-fix-needed")
        for seen in final_sets for label in seen
    )
    assert len(comments) == 1
    body = comments[0]
    assert "<!-- orbi:run=a1b2c3d4 -->" in body
    record = failure.parse(body)
    assert record is not None
    assert record.reason_code == "storage_exhausted"
    assert record.action_code == "requeue"
    assert record.retry_safe is True
    assert record.outcome == "fix_needed"
    assert "No space left on device" in body or "Disk quota exceeded" in body
    assert "/home/alice" not in body
    if isinstance(error, subprocess.CalledProcessError):
        assert "local runner path" in body
    assert "fix_ticket" not in body
    assert "ai-blocked" not in body


def test_checkout_permission_denied_still_fails_terminal(monkeypatch, tmp_path):
    labels = ["ai-ready"]
    comments: list[str] = []
    final_sets = stateful_gh(monkeypatch, labels=labels, comments=comments)
    checkout_failure(
        monkeypatch,
        subprocess.CalledProcessError(
            128, ["git", "worktree", "add"],
            stderr="fatal: cannot create directory at 'x': Permission denied",
        ),
    )
    config = config_domain.RunnerConfig(
        repo_dir=tmp_path, prompt=tmp_path / "prompt.md",
        base_branch="main",
    )
    result = runner.process_issue(
        {"number": 9, "title": "A valid ticket",
         "labels": [{"name": "ai-ready"}]},
        config, "owner/repo",
    )
    assert result.kind == "failed"
    assert final_sets == [["ai-in-progress"], ["ai-blocked"]]
    assert comments
    record = failure.parse(comments[0])
    assert record is not None
    assert record.reason_code == "unclassified"
    assert record.action_code == "fix_ticket"


# --- Partial worktree cleanup at checkout failure ---------------------------

def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(path)],
        check=True, capture_output=True,
    )
    (path / "README.md").write_text("repo", encoding="utf-8")
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
    subprocess.run(
        ["git", *identity, "add", "README.md"],
        cwd=path, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", *identity, "commit", "-q", "-m", "init"],
        cwd=path, check=True, capture_output=True,
    )
    return path


def test_checkout_storage_failure_removes_the_partial_worktree(
    tmp_path, monkeypatch,
):
    repo = _git_repo(tmp_path / "repo")
    partial = repo / ".worktrees" / "orbi-owner-repo-issue-9-a1b2c3d4"
    partial.mkdir(parents=True)
    (partial / "partial.txt").write_text("half written", encoding="utf-8")
    fail_checkout_run_command(monkeypatch)
    with pytest.raises(storage_capacity.StorageExhaustedError):
        storage_capacity.run_worktree_command(
            repo, partial,
            ["git", "worktree", "add", "-b", "b", str(partial), "base"],
            cleanup=gitops.remove_worktree,
        )
    assert not partial.exists()


# --- Pressure reclaim --------------------------------------------------------

def _register(repo: Path, name: str) -> Path:
    worktrees = repo / ".worktrees"
    worktrees.mkdir(exist_ok=True)
    target = worktrees / name
    subprocess.run(
        ["git", "worktree", "add", "--detach", "-q", str(target)],
        cwd=repo, check=True, capture_output=True,
    )
    (target / "data.txt").write_text("x", encoding="utf-8")
    return target


def _closed(number: int, hours_ago: float) -> dict:
    return {
        "number": number,
        "state": "CLOSED",
        "closedAt": (NOW - timedelta(hours=hours_ago)).strftime(
            "%Y-%m-%dT%H:%M:%SZ",
        ),
        "labels": [],
    }


def _pressure_config(repo: Path, floor_mb: float) -> config_domain.RunnerConfig:
    return config_domain.RunnerConfig(
        repo_dir=repo, source_repos=("owner/repo",),
        worktree_retain_hours=168, worktree_free_floor_mb=floor_mb,
    )


def test_pressure_reclaim_removes_young_closed_worktrees_oldest_first_until_floor(
    tmp_path, monkeypatch, caplog,
):
    repo = _git_repo(tmp_path / "repo")
    # Issue 7 closed oldest, issue 1 newest; all inside the 168h gate.
    paths = {
        number: _register(repo, f"orbi-owner-repo-issue-{number}-abcd000{number}")
        for number in range(1, 8)
    }
    closed_issue_view(monkeypatch, *(
        _closed(number, hours_ago=number) for number in range(1, 8)
    ))
    removed = record_removals(monkeypatch)
    floor_bytes = 30 * 1024 * 1024

    def fake_measure(repo_dir, *, floor_mb):
        return storage_capacity.Capacity(
            free_bytes=len(removed) * 10 * 1024 * 1024,
            free_inodes=100000,
            floor_bytes=floor_bytes,
            min_free_inodes=storage_capacity.WORKTREE_MIN_FREE_INODES,
        )

    patch_measure_capacity(monkeypatch, fake_measure)
    with caplog.at_level(logging.INFO, logger="orbi.bootstrap"):
        runner.reclaim_released_worktrees(_pressure_config(repo, 30), now=NOW)
    # Batch of 5: after the first batch free reached 50MB >= 30MB floor.
    assert len(removed) == 5
    assert [path.name.split("-")[4] for path in removed] == [
        "7", "6", "5", "4", "3",
    ]
    assert paths[1].exists() and paths[2].exists()
    assert "worktree_reclaimed" in caplog.text


def test_pressure_reclaim_respects_the_per_tick_cap(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "repo")
    for number in range(1, 5):
        _register(repo, f"orbi-owner-repo-issue-{number}-abcd000{number}")
    closed_issue_view(monkeypatch, *(
        _closed(number, hours_ago=number) for number in range(1, 5)
    ))
    patch_max_reclaim(monkeypatch, 2)
    patch_measure_capacity(
        monkeypatch,
        lambda repo_dir, *, floor_mb: _capacity(free_bytes=0, floor_mb=30),
    )
    removed = record_removals(monkeypatch)
    runner.reclaim_released_worktrees(_pressure_config(repo, 30), now=NOW)
    assert len(removed) == 2
    assert [path.name.split("-")[4] for path in removed] == ["4", "3"]


def test_pressure_reclaim_never_removes_open_or_active_worktrees(
    tmp_path, monkeypatch,
):
    repo = _git_repo(tmp_path / "repo")
    young = _register(repo, "orbi-owner-repo-issue-3-abcd0003")
    open_tree = _register(repo, "orbi-owner-repo-issue-2-abcd0002")
    active = _register(repo, "orbi-owner-repo-issue-1-abcd0001")
    closed_issue_view(monkeypatch, _closed(3, hours_ago=1))
    patch_current_run_id(monkeypatch, "abcd0001")
    patch_measure_capacity(
        monkeypatch,
        lambda repo_dir, *, floor_mb: _capacity(free_bytes=0, floor_mb=30),
    )
    runner.reclaim_released_worktrees(_pressure_config(repo, 30), now=NOW)
    assert not young.exists()
    assert open_tree.exists() and active.exists()


def test_above_floor_reclaim_keeps_young_closed_worktree(tmp_path, monkeypatch):
    repo = _git_repo(tmp_path / "repo")
    young = _register(repo, "orbi-owner-repo-issue-3-abcd0003")
    closed_issue_view(monkeypatch, _closed(3, hours_ago=1))
    patch_measure_capacity(
        monkeypatch,
        lambda repo_dir, *, floor_mb: _capacity(
            free_bytes=1024 * 1024 * 1024, floor_mb=30,
        ),
    )
    runner.reclaim_released_worktrees(_pressure_config(repo, 30), now=NOW)
    assert young.exists()


# --- Evidence tail -----------------------------------------------------------

def test_fenced_tail_keeps_the_final_line_and_omission_note():
    noise = ("first-noise-line\n"
             + "error: unable to write file migration\n" * 200)
    fatal = "fatal: cannot create directory at 'x': No space left on device"
    block = progress.fenced(noise + fatal, tail=True)
    assert fatal in block
    assert "error: unable to write file migration" in block
    assert "first-noise-line" not in block
    assert "_[truncated," in block and "chars omitted]_" in block


def test_failure_evidence_keeps_the_stderr_fatal_line():
    noise = "error: unable to write file migration\n" * 200
    fatal = "fatal: cannot create directory at 'opensource/repos': " \
            "No space left on device"
    error = subprocess.CalledProcessError(
        128, ["git", "worktree", "add"], output="", stderr=noise + fatal,
    )
    evidence = failure_report._failure_evidence(
        None, error, language_code="en",
    )
    assert fatal in evidence
    assert "_[truncated," in evidence

# --- Coverage of the branch paths of the narrowed core ----------------------

def test_filesystem_root_walks_up_to_an_existing_ancestor(tmp_path, monkeypatch):
    seen: list[Path] = []
    patch_statvfs(
        monkeypatch,
        lambda path: seen.append(path) or _Stat(free_bytes=1024),
    )
    missing = tmp_path / "does-not-exist" / "deeper"
    snapshot = storage_capacity.measure_capacity(missing, floor_mb=1)
    assert snapshot is not None
    assert seen == [tmp_path]


def test_capacity_without_inode_count_uses_the_byte_floor(tmp_path, monkeypatch):
    patch_statvfs(
        monkeypatch,
        lambda path: _Stat(free_bytes=2 * 1024 * 1024, total_inodes=0),
    )
    snapshot = storage_capacity.measure_capacity(tmp_path, floor_mb=1)
    assert snapshot is not None
    assert snapshot.free_inodes is None
    assert snapshot.below_floor is False
    assert _capacity(
        free_bytes=2 * 1024 * 1024, free_inodes=None, floor_mb=1,
    ).below_floor is False


def test_capacity_uses_block_size_when_frsize_is_zero(tmp_path, monkeypatch):
    class _NoFrsize:
        f_frsize = 0
        f_bsize = 4096
        f_bavail = 256
        f_files = 0
        f_ffree = 0
        f_favail = 0

    patch_statvfs(monkeypatch, lambda path: _NoFrsize())
    snapshot = storage_capacity.measure_capacity(tmp_path, floor_mb=0)
    assert snapshot is not None
    assert snapshot.free_bytes == 256 * 4096


def test_storage_text_handles_bytes_output_and_plain_errors():
    with_bytes = subprocess.CalledProcessError(
        1, ["git"], stderr=b"fatal: No space left on device\n",
    )
    raised = storage_capacity.StorageExhaustedError.from_exception(with_bytes)
    assert raised.fatal_line == "fatal: No space left on device"
    assert storage_capacity.is_storage_exhaustion(with_bytes) is True

    with_output = subprocess.CalledProcessError(
        1, ["git"], output="Disk quota exceeded",
    )
    assert storage_capacity.is_storage_exhaustion(with_output) is True
    assert storage_capacity.StorageExhaustedError.from_exception(
        with_output,
    ).fatal_line == "Disk quota exceeded"

    empty = subprocess.CalledProcessError(1, ["git"], output=None)
    assert storage_capacity.StorageExhaustedError.from_exception(
        empty,
    ).fatal_line

    plain = RuntimeError("boom")
    assert storage_capacity.is_storage_exhaustion(plain) is False
    assert storage_capacity.StorageExhaustedError.from_exception(
        plain,
    ).fatal_line == "boom"


def test_storage_exhaustion_follows_the_cause_chain():
    wrapper = RuntimeError("outer")
    wrapper.__cause__ = OSError(errno.ENOSPC, "No space left on device")
    assert storage_capacity.is_storage_exhaustion(wrapper) is True

    permission_wrapper = RuntimeError("outer")
    permission_wrapper.__cause__ = OSError(errno.EACCES, "Permission denied")
    assert storage_capacity.is_storage_exhaustion(permission_wrapper) is False
    assert storage_capacity.is_storage_exhaustion(None) is False


def test_run_worktree_command_without_cleanup_still_raises(
    tmp_path, monkeypatch,
):
    fail_checkout_run_command(monkeypatch)
    with pytest.raises(storage_capacity.StorageExhaustedError):
        storage_capacity.run_worktree_command(
            tmp_path, tmp_path / "partial",
            ["git", "worktree", "add", "-b", "b", "path", "base"],
        )


def test_run_worktree_command_cleanup_failure_is_logged(
    tmp_path, monkeypatch, caplog,
):
    fail_checkout_run_command(monkeypatch)

    def failing_cleanup(repo_dir, path):
        raise RuntimeError("cannot remove")

    with caplog.at_level(logging.WARNING, logger="orbi.bootstrap"):
        with pytest.raises(storage_capacity.StorageExhaustedError):
            storage_capacity.run_worktree_command(
                tmp_path, tmp_path / "partial",
                ["git", "worktree", "add", "-b", "b", "path", "base"],
                failing_cleanup,
            )
    assert "worktree_partial_cleanup_failed" in caplog.text


def test_run_worktree_command_reraises_permission_denied(tmp_path, monkeypatch):
    fail_permission_denied_run_command(monkeypatch)
    with pytest.raises(subprocess.CalledProcessError):
        storage_capacity.run_worktree_command(
            tmp_path, tmp_path / "partial",
            ["git", "worktree", "add", "-b", "b", "path", "base"],
        )


def test_checkout_typed_storage_error_also_requeues(monkeypatch, tmp_path):
    labels = ["ai-ready"]
    comments: list[str] = []
    final_sets = stateful_gh(monkeypatch, labels=labels, comments=comments)
    checkout_failure(
        monkeypatch,
        storage_capacity.StorageExhaustedError(
            "fatal: cannot create directory at 'x': No space left on device",
        ),
    )
    config = config_domain.RunnerConfig(
        repo_dir=tmp_path, prompt=tmp_path / "prompt.md",
        base_branch="main",
    )
    result = runner.process_issue(
        {"number": 9, "title": "A valid ticket",
         "labels": [{"name": "ai-ready"}]},
        config, "owner/repo",
    )
    assert result.kind == "requeued"
    assert final_sets == [["ai-in-progress"], ["ai-ready"]]
    assert len(comments) == 1
    assert "No space left on device" in comments[0]


def test_create_worktree_existing_branch_reuses_the_local_branch(
    monkeypatch, tmp_path,
):
    existing_branch_run_command(monkeypatch)
    path = gitops.create_worktree(
        tmp_path, "owner/repo", 4, "a1b2c3d4", "base123",
        existing_branch=True,
    )
    assert path == tmp_path / ".worktrees" / "orbi-owner-repo-issue-4-a1b2c3d4"


@pytest.mark.parametrize(
    ("label_error", "comment_error", "logged"),
    [
        (RuntimeError("label write failed"), None, "storage requeue label failed"),
        (None, RuntimeError("comment write failed"), "storage incident comment failed"),
        (RuntimeError("label write failed"), RuntimeError("comment write failed"),
         "storage incident comment failed"),
    ],
)
def test_storage_recovery_survives_reporting_failures(
    monkeypatch, tmp_path, caplog, label_error, comment_error, logged,
):
    patch_recovery_io(
        monkeypatch, label_error=label_error, comment_error=comment_error,
    )
    attempt = SimpleNamespace(
        issue={"number": 5, "title": "T"},
        config=config_domain.RunnerConfig(
            repo_dir=tmp_path, source_repos=("owner/repo",),
        ),
        source_repo="owner/repo", run_id="abcd0001",
        worktree=None, ctx=None,
        facts=SimpleNamespace(dispatch_label="ai-ready"),
    )
    with caplog.at_level(logging.ERROR, logger="orbi.bootstrap"):
        storage_recovery.handle_storage_failure(
            attempt, OSError(errno.ENOSPC, "No space left on device"),
        )
    assert logged in caplog.text

