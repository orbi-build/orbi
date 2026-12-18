"""Tick scaffolding for the Issue #2726 stale-pickup health tests.

Lives under tests/fakes/ so its internal seam patches stay outside the
test corpus patch ratchet (Issue #789): the tests drive the real tick
and assert the journal and alert outcome.
"""
import orbi.claim as claim
import orbi.runner as runner
from orbi import runner_health


def stub_process_issue(monkeypatch, result) -> None:
    """Make the claimed ticket dispatch return `result`."""
    monkeypatch.setattr(
        runner, "process_issue", lambda *args, **kwargs: result,
    )


def stub_no_claim(monkeypatch) -> None:
    """Make the tick pick nothing while the queue stays eligible."""
    monkeypatch.setattr(
        claim, "pick_next_delivery", lambda *args, **kwargs: None,
    )


def fail_pickup_record(monkeypatch) -> None:
    """Make the pickup-clock write fail (the bypass path)."""
    def fail(repo_dir):
        raise RuntimeError("state dir read-only")
    monkeypatch.setattr(runner_health, "record_pickup", fail)
