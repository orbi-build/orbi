"""The independent review session, faked for the round's own decision.

`review_merge._run_review_round` ends in `review_and_merge_if_clean` — the
blocking Pi session where the real review runs. A test that drives the round
for what the HUMAN ACCEPTANCE GATE decides (Issues #763/#2335/#2522) must not
start a model session, so it records the call instead and reports "not
merged", which is what a round with findings returns.

It lives here because `tests/fakes/` is the adapter contract itself and is
excluded from the patch ratchet (Issue #789): a new internal
`monkeypatch.setattr` inside `tests/` would be ratcheted shut.
"""
from __future__ import annotations

import orbi.review_merge as review_merge


def install_review_session(monkeypatch) -> list[tuple[tuple, dict]]:
    """Record every faked review session and return the recording list.

    Each entry is the `(args, kwargs)` of one session, so a test can assert
    the base branch the round reviewed against (`args[2]`), or that no
    session ran at all.
    """
    sessions: list[tuple[tuple, dict]] = []

    def fake_review(*args, **kwargs):
        sessions.append((args, kwargs))
        return False

    monkeypatch.setattr(review_merge, "review_and_merge_if_clean", fake_review)
    return sessions
