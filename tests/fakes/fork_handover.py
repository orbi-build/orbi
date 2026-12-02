"""Fakes for the fork handover tests (Issue #2536).

The patch sites live here, in the sanctioned fakes home, so the test file
adds no internal coupling the patch ratchet counts (Issue #789).
"""
from __future__ import annotations

from orbi import run_state


def install_write_failure(monkeypatch) -> None:
    """Make the run-state write fail, as a full disk or a read-only home."""
    def fail(worktree, state):
        raise OSError("disk full")

    monkeypatch.setattr(run_state, "write_run_state_file", fail)
