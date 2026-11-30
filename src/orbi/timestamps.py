"""One timestamp helper (Issue #2398).

Every timestamp Orbi parses, compares or writes goes through this module:
GitHub's `createdAt`/`closedAt`, the Pi session record stamps, the journal
deadlines and the progress report's `reported_at`.

The reason is a decision, not tidiness. A timestamp names an INSTANT, and
`…Z`, `…+00:00` and `…+08:00` spell the same instant with different
digits. Compared as strings, one instant got two answers: a correction
posted after a session started sorted before the session's start second
and was ignored, while its other spelling was taken as new.

Parsing: `parse` / `parse_epoch` read every offset spelling as the instant
it names. A naive value carries no offset and is read as UTC; the one
caller that must not guess — the worktree reclamation's retention window
(Issue #760) — asks for `require_offset=True` and gets None instead.

Formatting: `format` / `format_epoch` / `now` write the ONE form Orbi
writes — UTC, seconds precision, `Z` — the `reported_at` contract of
docs/public-contracts.mdx. No caller builds an ISO-8601 timestamp of its
own; `tests/test_timestamps.py` pins that.

Not here: the local wall-clock label the steering text shows the model
(`'%Y-%m-%d %H:%M:%S' local time`) renders a moment for a reader, it is
not an instant Orbi compares or publishes.
"""
from __future__ import annotations

from datetime import datetime, timezone

# The one written form: UTC, seconds precision, `Z`.
UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def parse(value: object, *, require_offset: bool = False) -> datetime | None:
    """The UTC instant `value` names; None when it names no usable instant.

    `Z`, `+00:00`, `+08:00` and `-05:00` spell the same instant the same
    way. A naive value is read as UTC unless `require_offset` is asked for:
    an anchor that must not guess (the reclamation window) never does.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        if require_offset:
            return None
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_epoch(value: object) -> float | None:
    """`parse` as a Unix epoch; None when it names no usable instant."""
    moment = parse(value)
    return None if moment is None else moment.timestamp()


def format(moment: datetime) -> str:
    """One instant in the form Orbi writes (a naive value means UTC)."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime(UTC_FORMAT)


def format_epoch(epoch: float) -> str:
    """A Unix epoch in the form Orbi writes."""
    return format(datetime.fromtimestamp(epoch, timezone.utc))


def now() -> str:
    """The current instant in the form Orbi writes."""
    return format(datetime.now(timezone.utc))
