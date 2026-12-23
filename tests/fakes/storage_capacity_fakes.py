"""Fakes for the storage-capacity tests (Issue #2759)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

from orbi import claim, runner, storage_capacity, worktree_retention
from seam import seam


def stateful_gh(monkeypatch, *, labels: list[str], comments: list[str]):
    """Fake gh transport that keeps the Issue's labels and comments."""
    final_sets: list[list[str]] = []

    def fake_run(command, **kwargs):
        if command[:2] == ["gh", "issue"] and command[2] == "view":
            return json.dumps({"labels": [{"name": name} for name in labels]})
        if command[:3] == ["gh", "api", "--method"] and "PUT" in command:
            values = [
                command[index + 1].split("=", 1)[1]
                for index, item in enumerate(command) if item == "-f"
            ]
            labels[:] = [value.removeprefix("labels[]=") for value in values]
            final_sets.append(list(labels))
            return ""
        if command[:2] == ["gh", "issue"] and command[2] == "comment":
            comments.append(command[command.index("--body") + 1])
            return "https://github.com/owner/repo/issues/9#issuecomment-1"
        return json.dumps([])

    monkeypatch.setattr(seam, "run_command", fake_run)
    return final_sets


def checkout_failure(monkeypatch, error, *, run_id: str = "a1b2c3d4",
                     base_sha: str = "abc123def456") -> None:
    monkeypatch.setattr(seam, "freeze_base", lambda *a, **k: base_sha)
    monkeypatch.setattr(seam, "new_run_id", lambda: run_id)
    monkeypatch.setattr(seam, "create_worktree", Mock(side_effect=error))


def fail_checkout_run_command(monkeypatch) -> None:
    """A run_command fake whose git worktree add hits ENOSPC."""
    def fake_run(command, **kwargs):
        if command[:3] == ["git", "worktree", "add"]:
            raise subprocess.CalledProcessError(
                128, command,
                stderr="fatal: cannot create directory at 'x': "
                       "No space left on device",
            )
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run)


def closed_issue_view(monkeypatch, *issues: dict) -> None:
    """Stub the per-candidate Issue read; unlisted numbers read OPEN."""
    by_number = {int(issue["number"]): issue for issue in issues}

    def fake_issue_view(number, fields, *, repo=None, **kwargs):
        issue = by_number.get(int(number))
        return issue if issue is not None else {
            "number": int(number), "state": "OPEN",
            "closedAt": None, "labels": [],
        }

    monkeypatch.setattr(seam, "issue_view", fake_issue_view)


def record_removals(monkeypatch) -> list[Path]:
    """Wrap the real removal to record which worktrees were removed."""
    removed: list[Path] = []
    real_remove = worktree_retention.remove_worktree

    def fake_remove(repo_dir, path):
        real_remove(repo_dir, path)
        removed.append(Path(path))

    monkeypatch.setattr(worktree_retention, "remove_worktree", fake_remove)
    return removed


def patch_measure_capacity(monkeypatch, callback) -> None:
    monkeypatch.setattr(storage_capacity, "measure_capacity", callback)


def patch_statvfs(monkeypatch, callback) -> None:
    monkeypatch.setattr(storage_capacity.os, "statvfs", callback)


def patch_recovery_io(monkeypatch, *, label_error=None,
                      comment_error=None) -> None:
    """Patch the incident comment and label writes in storage_recovery."""
    from orbi import storage_recovery

    def label_patch(*args, **kwargs):
        if label_error is not None:
            raise label_error

    def comment(*args, **kwargs):
        if comment_error is not None:
            raise comment_error

    monkeypatch.setattr(storage_recovery, "apply_label_patch", label_patch)
    monkeypatch.setattr(storage_recovery, "comment_issue", comment)


def fail_permission_denied_run_command(monkeypatch) -> None:
    def fake_run(command, **kwargs):
        raise subprocess.CalledProcessError(
            128, command,
            stderr="fatal: cannot create directory at 'x': Permission denied",
        )

    monkeypatch.setattr(seam, "run_command", fake_run)


def patch_max_reclaim(monkeypatch, limit: int) -> None:
    monkeypatch.setattr(runner, "WORKTREE_RECLAIM_MAX_PER_TICK", limit)


def patch_current_run_id(monkeypatch, run_id: str) -> None:
    monkeypatch.setattr(runner, "current_run_id", lambda: run_id)


def forbid_claim(monkeypatch) -> None:
    monkeypatch.setattr(
        claim, "pick_next_delivery",
        Mock(side_effect=AssertionError(
            "claim must not run below the storage floor")),
    )


def existing_branch_run_command(monkeypatch) -> None:
    """A run_command fake for an existing branch with a local copy."""
    def fake_run(command, **kwargs):
        if command[:2] == ["git", "branch"] and "--list" in command:
            return "orbi/owner-repo-issue-4"
        return "abc123"

    monkeypatch.setattr(seam, "run_command", fake_run)
