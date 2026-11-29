"""The primary-rate-limit scenes (Issue #2482).

The rate-limit outcome needs internal patches — the review freeze, the
merge gate, the runner preflight, the implementation claim step. The patch
ratchet (Issue #789) keeps test files from adding those sites; this
directory is the sanctioned home for that coupling.
"""
from __future__ import annotations

from orbi import (
    claim,
    gh_rate_limit,
    implementation_delivery,
    merge_exec,
    pi_session,
    review_merge,
    runner,
)
from seam import seam

DEFAULT_RESET = 1900000000


def fail_on_sleep(monkeypatch) -> None:
    """Make a retry backoff fail loudly instead of sleeping."""
    import time

    monkeypatch.setattr(
        time, "sleep",
        lambda _: (_ for _ in ()).throw(AssertionError("slept")),
    )


def github_rate_limited(reset: int | None = DEFAULT_RESET):
    """The dedicated failure a primary rate-limited `gh` read raises."""
    return gh_rate_limit.GitHubRateLimited(
        1, ["gh", "pr", "list"], status=403,
        ratelimit_remaining=0, reset=reset,
    )


def bind_rate_limited_refreeze(
    monkeypatch, *, pr: dict, pass_output: str, body_sha: str,
) -> dict:
    """A clean review session, then a rate-limited re-freeze PR read.

    Returns the state the test asserts: the freeze count and the review
    sessions that really ran (exactly one).
    """
    state = {"freezes": 0, "sessions": []}
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])

    def freeze(*args, **kwargs):
        state["freezes"] += 1
        if state["freezes"] == 2:  # the preflight freeze, then the re-freeze
            raise github_rate_limited()
        return pr

    monkeypatch.setattr(review_merge, "freeze_pr", freeze)

    def review(*args, **kwargs):
        state["sessions"].append(1)
        return pi_session.ReviewSessionResult(
            output=pass_output, issue_body_sha256=body_sha,
        )

    monkeypatch.setattr(pi_session, "run_review", review)
    return state


def bind_merge_only_tick(monkeypatch, *, pr: dict) -> dict:
    """The next tick merges the recorded pass and starts no session."""
    state = {"gates": []}
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: pr)
    monkeypatch.setattr(
        pi_session, "run_review",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("no session for a recorded pass")),
    )

    def gate(*args, **kwargs):
        state["gates"].append(1)
        return {**pr, "merged": True}

    monkeypatch.setattr(merge_exec, "merge_gate", gate)
    monkeypatch.setattr(
        merge_exec, "confirm_merged",
        lambda *a, **k: {"state": "MERGED", "merge_commit": "m1"},
    )
    monkeypatch.setattr(merge_exec, "sync_base_checkout", lambda *a, **k: None)
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    monkeypatch.setattr(seam, "comment_issue", lambda *a, **k: None)
    return state


def bind_implementation_rate_limit(
    monkeypatch, *, reset: int | None = DEFAULT_RESET,
) -> None:
    """The implement tick's claim step hits the limit; no work is discarded."""
    monkeypatch.setattr(
        implementation_delivery, "_claim_and_open",
        lambda attempt: (_ for _ in ()).throw(github_rate_limited(reset)),
    )


def bind_tick_rate_limit(monkeypatch, *, phase: str) -> None:
    """Make the runner tick hit the limit in `preflight` or its claim scan."""
    if phase == "preflight":
        monkeypatch.setattr(
            runner, "_preflight",
            lambda config: (_ for _ in ()).throw(github_rate_limited()),
        )
        monkeypatch.setattr(
            claim, "pick_next_delivery",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("must not claim")),
        )
        return
    monkeypatch.setattr(
        claim, "pick_next_delivery",
        lambda *a, **k: (_ for _ in ()).throw(github_rate_limited()),
    )
