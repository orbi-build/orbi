"""The Issue-body hash one review session records (Issue #1626).

`review_merge` records the hash of the body the review session actually
got, so a later merge-only tick can compare it with the body it would
render. Both hashes live here — the session's and the merge-only tick's —
because they must share one rule: a custom prompt without
`{{ISSUE_BODY}}` renders an empty body, and the two sides have to agree on
that before skipping a second review session.
"""
from __future__ import annotations

import hashlib
from pathlib import Path


def issue_body_sha256(issue_body: str) -> str:
    """The SHA-256 of one review prompt's rendered Issue body."""
    return hashlib.sha256(issue_body.encode("utf-8")).hexdigest()


def rendered_issue_body_sha256(prompt_review: Path, issue_body: str) -> str:
    """The hash of the Issue body a review prompt will render.

    A hand-built config carries the `Path(".")` placeholder instead of a
    template (Issue #2333); the stock prompt is assumed there, so the body
    is the reviewed input. Any other path that is not a template still
    fails fast on the read.
    """
    if prompt_review == Path("."):
        return issue_body_sha256(issue_body)
    template = prompt_review.read_text(encoding="utf-8")
    if "{{ISSUE_BODY}}" not in template:
        return issue_body_sha256("")
    return issue_body_sha256(issue_body)
