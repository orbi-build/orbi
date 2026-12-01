"""The boundary fakes the one comment-decision tests need (Issue #2409).

The decision itself is pure. The two READERS asserted beside it ask GitHub
two questions — the answer gate trusts an author, and the clarification stop
locator names this runner's own account — so these helpers pin those
answers here, where the test corpus keeps its adapter coupling.
"""
from __future__ import annotations


def trust_the_answer(monkeypatch) -> None:
    """The answer gate reads the person's answer without a GitHub read."""
    import orbi.answer as answer

    monkeypatch.setattr(answer, "comment_is_trusted", lambda *a, **k: True)
    monkeypatch.setattr(answer, "runner_receipt", lambda *a, **k: False)


def runner_login(monkeypatch, login: str) -> None:
    """Pin the account this runner posts with (the stop locator reads it)."""
    import orbi.clarify_stop as clarify_stop

    monkeypatch.setattr(
        clarify_stop, "authenticated_github_login", lambda: login,
    )
