"""One timestamp helper (Issue #2398).

Every timestamp Orbi parses, compares or writes goes through
`orbi.timestamps`: GitHub's `createdAt`/`closedAt`, the session clock,
the journal deadlines and the progress report's `reported_at`. The
contract pinned here:

- every offset spelling (`Z`, `+00:00`, `+08:00`, a negative offset) is
  the SAME instant, so a decision taken on parsed times can never depend
  on how the producer spelled its timestamp;
- a naive value carries no offset and is read as UTC, except where a
  caller requires an anchor (`require_offset`: the worktree reclamation
  never guesses a retention window);
- every timestamp Orbi writes has ONE form: UTC, seconds precision, `Z`
  (the `reported_at` contract of docs/public-contracts.mdx);
- no module but the helper parses or formats these timestamps
  (AGENTS.md "One operation, one entry point").
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from orbi import progress_summary, run_state, ticket_command, timestamps
from orbi.delivery_scene import RunContext

THE_INSTANT = datetime(2026, 1, 1, tzinfo=timezone.utc)
THE_INSTANT_EPOCH = THE_INSTANT.timestamp()
ONE_FORM = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
SRC_DIR = Path(__file__).resolve().parent.parent / "src" / "orbi"

# What only the helper may contain: the ISO-8601 parse call and the written
# form's strftime literal. Another module doing either is a second
# implementation of this operation.
HELPER_ONLY = ("fromisoformat", "strptime", '"%Y-%m-%dT%H:%M:%SZ"')


@pytest.mark.parametrize("written", [
    "2026-01-01T00:00:00Z",
    "2026-01-01T00:00:00+00:00",
    "2026-01-01T08:00:00+08:00",
    "2025-12-31T19:00:00-05:00",
])
def test_every_offset_spelling_is_the_same_instant(written):
    assert timestamps.parse(written) == THE_INSTANT
    assert timestamps.parse_epoch(written) == THE_INSTANT_EPOCH


def test_a_naive_timestamp_is_utc():
    assert timestamps.parse("2026-01-01T00:00:00") == THE_INSTANT
    assert timestamps.parse_epoch("2026-01-01T00:00:00") == THE_INSTANT_EPOCH


def test_an_unanchored_timestamp_is_refused_where_a_caller_requires_the_offset():
    """The reclamation's window anchor never guesses (Issue #760)."""
    assert timestamps.parse(
        "2026-01-01T00:00:00", require_offset=True,
    ) is None
    assert timestamps.parse(
        "2026-01-01T00:00:00Z", require_offset=True,
    ) == THE_INSTANT


@pytest.mark.parametrize("bad", [None, "", "not a timestamp", 12])
def test_a_value_that_is_no_timestamp_parses_to_none(bad):
    assert timestamps.parse(bad) is None
    assert timestamps.parse_epoch(bad) is None


def test_every_written_timestamp_has_the_one_form():
    local = datetime(2026, 1, 1, 8, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    assert timestamps.format(local) == "2026-01-01T00:00:00Z"
    assert timestamps.format(datetime(2026, 1, 1)) == "2026-01-01T00:00:00Z"
    assert timestamps.format_epoch(THE_INSTANT_EPOCH) == "2026-01-01T00:00:00Z"
    assert ONE_FORM.fullmatch(timestamps.now())


def test_every_writer_writes_the_one_form(tmp_path):
    """The run state, the ticket occurrence and the progress report."""
    run_state.write_run_state(
        RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"),
    )
    state = json.loads(
        (tmp_path / ".orbi" / "run-state.json").read_text(encoding="utf-8"),
    )
    assert ONE_FORM.fullmatch(state["created_at"])

    local = datetime(2026, 1, 1, 8, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    caller = ticket_command.cli_caller("alice", now=local)
    assert caller["id"] == "cli@2026-01-01T00:00:00Z"

    assert ONE_FORM.fullmatch(progress_summary.utc_now_iso())
    # A reported session stamp is normalized to the same instant and form.
    assert progress_summary.utc_timestamp(
        "2026-01-01T08:00:00+08:00",
    ) == "2026-01-01T00:00:00Z"
    assert progress_summary.utc_timestamp(None) is None


def test_only_the_timestamp_helper_parses_or_formats_these_timestamps():
    offenders = [
        f"{path.name}: {needle}"
        for path in sorted(SRC_DIR.glob("*.py"))
        if path.stem != "timestamps"
        for needle in HELPER_ONLY
        if needle in path.read_text(encoding="utf-8")
    ]
    assert offenders == []
