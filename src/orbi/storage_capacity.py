"""Worktree filesystem capacity: claim gate, pressure reclaim, ENOSPC (Issue #2759).

One statvfs measurement on the worktree filesystem answers two questions:

- before claiming work each tick, is free space or the free-inode count below
  the configured floor? Below it the Runner claims nothing and the queue waits;
  the check re-evaluates every tick and writes no state, so it survives
  restarts and concurrent deployments for free;
- inside the tick-start worktree reclamation, is the filesystem under
  pressure? Then the retention age gate on CLOSED Issues is skipped and the
  oldest closed scenes are removed in bounded batches until the floor is met.

The same module owns the source classification of a checkout that still runs
out of space (ENOSPC/EDQUOT): it becomes a typed storage-infrastructure error.
The incident reporting/re-queue lives in storage_recovery (this module is a
low-level leaf: stdlib + journal only).
"""
from __future__ import annotations

import dataclasses
import errno
import logging
import math
import os
import re
import subprocess
from pathlib import Path

from orbi.journal import event, run_command

# Conservative default: 2 GiB free on the worktree filesystem before a
# delivery claim (and the pressure-reclaim stop line). Zero disables the
# gate AND pressure reclamation.
WORKTREE_FREE_FLOOR_MB = 2048
# A filesystem can have plenty of bytes but no inodes left; the floor check
# fails just as closed on the inode count. Fixed conservative constant so the
# host keeps ONE configurable floor setting.
WORKTREE_MIN_FREE_INODES = 1000

_STORAGE_ERROR_RE = re.compile(
    r"no space left on device|disk quota exceeded", re.IGNORECASE,
)
_EDQUOT = getattr(errno, "EDQUOT", None)
_STORAGE_ERRNOS = frozenset(
    value for value in (errno.ENOSPC, _EDQUOT) if value is not None
)


def load_worktree_free_floor_mb(data: dict) -> float:
    """Load and validate the optional host-only worktree_free_floor_mb.

    Omitted -> WORKTREE_FREE_FLOOR_MB (2048 MiB). Present -> must be a
    finite non-negative number (int or float; booleans rejected). Zero
    disables both the claim gate and pressure reclamation.
    """
    value = data.get("worktree_free_floor_mb", WORKTREE_FREE_FLOOR_MB)
    if isinstance(value, bool):
        raise ValueError(
            "worktree_free_floor_mb must be a number, not a boolean "
            f"(got {value!r})"
        )
    if not isinstance(value, (int, float)):
        raise ValueError(
            "worktree_free_floor_mb must be a number "
            f"(got {type(value).__name__} {value!r})"
        )
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(
            "worktree_free_floor_mb must be a finite number of megabytes "
            f"(got {value!r})"
        )
    if number < 0:
        raise ValueError(
            "worktree_free_floor_mb must be a non-negative number of "
            f"megabytes (got {value!r})"
        )
    return number


@dataclasses.dataclass(frozen=True)
class Capacity:
    """One filesystem measurement against the configured floor."""

    free_bytes: int
    free_inodes: int | None
    floor_bytes: int
    min_free_inodes: int

    @property
    def below_floor(self) -> bool:
        """True when the filesystem cannot safely start another checkout.

        A zero floor (floor_bytes <= 0) disables the policy.
        """
        if self.floor_bytes <= 0:
            return False
        if self.free_bytes < self.floor_bytes:
            return True
        return (
            self.free_inodes is not None
            and self.free_inodes < self.min_free_inodes
        )


def _filesystem_root(repo_dir: Path) -> Path:
    root = Path(repo_dir) / ".worktrees"
    if not root.is_dir():
        root = Path(repo_dir)
    while not root.exists() and root != root.parent:
        root = root.parent
    return root


def measure_capacity(repo_dir: Path, *, floor_mb: float) -> Capacity | None:
    """Measure free bytes and inodes on the worktree filesystem.

    Returns None when the filesystem cannot be measured (missing path or
    statvfs failure): the check is fail-open, never a new way to block the
    queue.
    """
    try:
        stats = os.statvfs(_filesystem_root(repo_dir))
    except OSError:
        return None
    block_size = stats.f_frsize or stats.f_bsize
    free_inodes = None
    if stats.f_files:
        free_inodes = getattr(stats, "f_favail", stats.f_ffree)
    return Capacity(
        free_bytes=stats.f_bavail * block_size,
        free_inodes=free_inodes,
        floor_bytes=int(float(floor_mb) * 1024 * 1024),
        min_free_inodes=WORKTREE_MIN_FREE_INODES,
    )


def _floor_mb(config) -> float:
    return getattr(config, "worktree_free_floor_mb", WORKTREE_FREE_FLOOR_MB)


def capacity_hold(config) -> Capacity | None:
    """The snapshot when this tick must claim nothing, else None."""
    snapshot = measure_capacity(
        Path(config.repo_dir), floor_mb=_floor_mb(config),
    )
    return snapshot if snapshot is not None and snapshot.below_floor else None


def under_pressure(config) -> bool:
    """True when the worktree filesystem is below its free-space floor."""
    return capacity_hold(config) is not None


class CapacityHold(RuntimeError):
    """The tick start measured the worktree filesystem below its floor.

    The Runner ends the tick cleanly without claiming a ticket: the queue
    waits and the next tick re-evaluates the same statvfs measurement.
    """

    def __init__(self, capacity: Capacity):
        super().__init__("worktree filesystem below its free-space floor")
        self.capacity = capacity


def _decode(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return value if isinstance(value, str) else ""


def _storage_text(error: BaseException) -> str:
    if isinstance(error, subprocess.CalledProcessError):
        stderr = _decode(error.stderr).strip()
        if stderr:
            return stderr
        return _decode(error.output).strip()
    if isinstance(error, OSError):
        return error.strerror or str(error)
    return str(error)


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


class StorageExhaustedError(RuntimeError):
    """A checkout failed because its filesystem ran out of space or quota.

    Decided at the source (the checkout command's own error), so no consumer
    has to guess from a generic write failure. Carries the fatal line for the
    incident comment.
    """

    def __init__(self, detail: str, *, stderr: str | None = None):
        super().__init__(f"worktree checkout storage exhausted: {detail}")
        self.stderr = stderr if stderr is not None else detail
        self._fatal_line = detail

    @property
    def fatal_line(self) -> str:
        return self._fatal_line

    @classmethod
    def from_exception(cls, error: BaseException) -> "StorageExhaustedError":
        raw = _storage_text(error)
        line = _last_line(raw) or str(error).strip() or "ENOSPC"
        return cls(line, stderr=raw or line)


def is_storage_exhaustion(error: BaseException | None) -> bool:
    """True only for ENOSPC/EDQUOT errors, never a generic write error.

    Type-based: OSError errno, a subprocess's own stderr carrying the exact
    OS wording, or the carried cause chain. A permission-denied or other
    write failure stays false and keeps today's classification.
    """
    if error is None:
        return False
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, StorageExhaustedError):
            return True
        if isinstance(current, OSError) and current.errno in _STORAGE_ERRNOS:
            return True
        if isinstance(current, subprocess.CalledProcessError):
            text = (
                _decode(current.stderr) + "\n" + _decode(current.output)
            )
            if _STORAGE_ERROR_RE.search(text):
                return True
        cause = current.__cause__ or current.__context__
        current = cause if isinstance(cause, BaseException) else None
    return False


def _cleanup_partial(cleanup, repo_dir: Path, path: Path) -> None:
    if cleanup is None:
        return
    try:
        cleanup(repo_dir, path)
    except Exception as exc:
        event(
            "worktree_partial_cleanup_failed", level=logging.WARNING,
            path=path, reason=exc,
        )


def run_worktree_command(repo_dir: Path, path: Path, command: list[str],
                         cleanup=None) -> str:
    """Run one checkout command built by gitops, classifying exhaustion.

    The command itself is assembled and owned by gitops (the one module
    that runs git worktree commands); on ENOSPC/EDQUOT the partial worktree
    is removed best-effort through the caller's cleanup and the typed
    StorageExhaustedError is raised; every other failure re-raises the
    original command error unchanged.
    """
    try:
        return run_command(command, cwd=repo_dir)
    except (subprocess.CalledProcessError, OSError) as error:
        if not is_storage_exhaustion(error):
            raise
        _cleanup_partial(cleanup, Path(repo_dir), Path(path))
        raise StorageExhaustedError.from_exception(error) from error
