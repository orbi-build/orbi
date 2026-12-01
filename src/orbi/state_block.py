"""Rewriting one versioned state block inside a comment body (Issue #2410).

A state block (`orbi:base-ci-red:v1`, `orbi:check-permission:v1`, ...) is
found by its MARKER, never by the exact text a renderer produces: a comment
outlives the writer, and a block written with another JSON spacing or key
order is still the same record. The one implementation lives here, so every
recovery scan rewrites such a block the same way and a differently formatted
block can never stay `waiting`.

The module is pure (the `comment_kind` model): a deterministic function of
its input strings with no I/O and no business dependency. The envelope
pattern stays in `comment_kind`; a record's fields, renderer and validators
stay with its domain module.
"""
from __future__ import annotations

from orbi.comment_kind import versioned_block_pattern


def rewrite(body: str, marker: str, replacement: str) -> str:
    """Replace the ONE block of `marker` in `body` with `replacement`.

    The lambda inserts `replacement` literally, so a JSON payload's
    backslash escapes (`\\u003c`) survive the substitution. A body without
    the block is returned unchanged: every caller parses the block first, so
    a missing block is the caller's own fail-fast, not something to guess at
    here.
    """
    return versioned_block_pattern(marker).sub(
        lambda _match: replacement, body, count=1,
    )
