"""The versioned record blocks a comment may carry (Issue #1659).

Deciding whether a comment is Orbi's own output and which official kind it
is moved to the leaf `orbi.comment_own` (Issue #2409), where every caller
reads the same anchored-prefix decision. The kind names and marker helpers
are re-exported here so the readers that already import them from this
module keep one spelling.

Every versioned record block (`orbi:failure:v1`, `orbi:scene:v1`,
`orbi:base-ci-red:v1`) rides one envelope: at most one block per comment
body, a JSON object payload, no unknown field and no missing required
field. `parse_versioned_block` owns those rules here, and each domain keeps
its own exception type, field types and validators.

The module is pure (the `scene` model): every function is a deterministic
function of its input string, with no I/O, so the writer and every reader
share one definition.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from typing import Any

from orbi.comment_own import (
    COMMENT_KIND_FAILURE,
    COMMENT_KIND_MERGED,
    COMMENT_KIND_REQUEUED,
    COMMENT_KIND_REVIEW_ROUND,
    COMMENT_KIND_STARTED,
    COMMENT_KIND_TEMPLATE,
    COMMENT_KINDS,
    comment_kind,
    comment_kind_marker,
)


def versioned_block_pattern(marker: str) -> re.Pattern[str]:
    """The one hidden block pattern for a versioned comment marker.

    The capture is non-greedy to the first `-->`, so a truncated or
    mangled payload still matches the marker and fails as corrupted
    instead of being silently ignored.
    """
    return re.compile(
        r"<!--\s*" + re.escape(marker) + r"\s+(.*?)-->", re.DOTALL,
    )


def parse_versioned_block(
    body: object,
    marker: str,
    fields: Sequence[str],
    error: Callable[[str], Exception],
    *,
    required: Sequence[str] | None = None,
) -> dict[str, Any] | None:
    """Decode the one versioned block of `marker` from a comment body.

    `fields` is the record's complete field set and `required` the
    subset a block must carry (default: all of them). `error` builds the
    caller's own exception, so every record keeps its exception type and
    the messages stay identical across them.

    Returns the decoded object, or `None` when the body carries no block
    at all (an old or other-kind comment). Raises through `error` when a
    block is present but corrupted: more than one block, invalid JSON, a
    non-object payload, an unknown field or a missing required one.
    """
    if not isinstance(body, str):
        return None
    blocks = versioned_block_pattern(marker).findall(body)
    if len(blocks) > 1:
        raise error(f"multiple {marker} blocks in one comment body")
    if not blocks:
        return None
    try:
        data = json.loads(blocks[0])
    except json.JSONDecodeError as exc:
        raise error(f"{marker} block is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise error(f"{marker} block payload must be a JSON object")
    unknown = sorted(set(data) - set(fields))
    if unknown:
        raise error(f"{marker} block has unknown fields: {unknown}")
    expected = fields if required is None else required
    missing = sorted(name for name in expected if name not in data)
    if missing:
        raise error(f"{marker} block is missing fields: {missing}")
    return data
