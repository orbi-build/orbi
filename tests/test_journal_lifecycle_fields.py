"""Delivery lifecycle journal event field contract (Issue #2684).

The docs table in `docs/operations.mdx` is the public field contract for
`picked`, `resuming_run`, `run_start`, `heartbeat`, `run_failed` and
`run_end`. Each event is emitted through the production code that emits it
and the line is checked against the fields and prefix rule the docs list:
removing or renaming a field fails here until the docs change with it.
"""
import logging
import re
import subprocess
import types
from pathlib import Path

import pytest

import orbi.claim_decision as claim_decision
import orbi.implementation_delivery as implementation_delivery
import orbi.journal as journal
import orbi.pi_session as pi_session
from orbi import delivery_labels
from orbi.delivery_scene import DeliveryFacts, RunContext
from orbi.pi_activity import parse_scene
from orbi.pi_process import PiWatchOptions
from tests.fakes.bootstrap_pi import fake_session_records, make_fake_pi
from tests.fakes.journal_lifecycle import (
    patch_claim_blockers,
    process_delivery,
    process_ops_delivery,
    process_release,
    process_ticket_only,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
EN_PAGE = REPO_ROOT / "docs" / "operations.mdx"
ZH_PAGE = REPO_ROOT / "docs" / "zh" / "operations.mdx"
LIFECYCLE_EVENTS = (
    "picked", "resuming_run", "run_start", "heartbeat", "run_failed",
    "run_end",
)
RUN_END_SHAPES = ("delivery", "ticket-only", "release")


def _event_rows(page: Path) -> dict[str, str]:
    lines = page.read_text(encoding="utf-8").splitlines()
    heading = "### Event reference" if page == EN_PAGE else "### 事件参考"
    index = lines.index(heading)
    while not lines[index].startswith("| Event |") and not lines[index].startswith("| 事件 |"):
        index += 1
    rows: dict[str, str] = {}
    block = re.match(
        r"((?:\|.*\n)+)", "\n".join(lines[index + 2:]) + "\n",
    )
    assert block is not None
    for line in block.group(1).splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        event = cells[0].strip("`")
        if event in LIFECYCLE_EVENTS:
            assert len(cells) == 3, line
            rows[event] = cells[2]
    assert set(rows) == set(LIFECYCLE_EVENTS)
    return rows


def _fields_from_docs(event: str, cell: str) -> dict[str | None, tuple[str, ...]]:
    if event != "run_end":
        fields_part = next(
            segment for segment in re.split(r"<br\s*/?>", cell)
            if segment.startswith("fields: ") or segment.startswith("字段：")
        )
        fields_part = fields_part.split(": ", 1)[-1].split("：", 1)[-1]
        return {None: _field_names(fields_part)}
    shapes: dict[str | None, tuple[str, ...]] = {}
    for segment in re.split(r"<br\s*/?>", cell):
        shape = re.split(r"[:：]", segment, maxsplit=1)[0].strip()
        assert shape in RUN_END_SHAPES, segment
        fields_part = segment.split("fields: ", 1)[-1].split("字段：", 1)[-1]
        shapes[shape] = _field_names(fields_part)
    assert set(shapes) == set(RUN_END_SHAPES)
    return shapes


def _field_names(fields_part: str) -> tuple[str, ...]:
    return tuple(re.findall(r"`([a-z][a-z0-9_]*)`\s*[\(（]", fields_part))


def _docs_contract() -> dict[str, dict[str | None, tuple[str, ...]]]:
    return {
        event: _fields_from_docs(event, cell)
        for event, cell in _event_rows(EN_PAGE).items()
    }


def test_zh_lifecycle_field_table_lists_the_same_fields():
    en_rows = _event_rows(EN_PAGE)
    zh_rows = _event_rows(ZH_PAGE)
    for event in LIFECYCLE_EVENTS:
        assert _fields_from_docs(event, zh_rows[event]) == _fields_from_docs(
            event, en_rows[event],
        ), event


def test_docs_mark_worktree_session_file_and_action_host_local():
    rows = _event_rows(EN_PAGE)
    for event in ("run_start", "run_failed"):
        cell = rows[event]
        for field in ("worktree", "session_file", "action"):
            assert re.search(rf"`{field}`[^,]*host-local", cell), (
                event, field, cell,
            )


def _line(message: str) -> tuple[str, str, dict[str, str | None]]:
    assert message.startswith("["), message
    end = message.index("] ")
    prefix = message[1:end]
    rest = message[end + 2:]
    kind, _, scene = rest.partition(" ")
    return prefix, kind, parse_scene(scene)


def _lines(caplog, kind: str) -> list[tuple[str, dict[str, str | None]]]:
    found = []
    for record in caplog.records:
        if record.levelno < logging.INFO:
            continue
        message = record.getMessage()
        if not message.startswith("["):
            continue
        prefix, message_kind, fields = _line(message)
        if message_kind == kind:
            found.append((prefix, fields))
    return found


def _assert_fields(
    kind: str, prefix: str, fields: dict[str, str | None],
    documented: tuple[str, ...], expected_prefix: str,
):
    assert prefix == expected_prefix, (kind, prefix)
    assert set(fields) == set(documented), (
        kind, sorted(set(fields) ^ set(documented)),
    )
    assert all(name in fields for name in documented)


def _assert_run_end(
    caplog, shape: str, *, expected_prefix: str, expected_fields: dict[str, str],
):
    documented = _docs_contract()["run_end"][shape]
    lines = _lines(caplog, "run_end")
    assert len(lines) == 1, lines
    prefix, fields = lines[0]
    _assert_fields("run_end", prefix, fields, documented, expected_prefix)
    for key, value in expected_fields.items():
        assert fields[key] == value, (shape, key, fields[key])
    if shape == "release":
        assert "run" not in fields
    else:
        assert fields["run"] == expected_prefix


def test_lines_ignores_low_and_unprefixed_records():
    records = [
        logging.LogRecord(
            "orbi.bootstrap", logging.DEBUG, __file__, 1, "ignored", (), None,
        ),
        logging.LogRecord(
            "orbi.bootstrap", logging.INFO, __file__, 1,
            "[aa11bb22] activity issue=o/r#1", (), None,
        ),
        logging.LogRecord(
            "orbi.bootstrap", logging.INFO, __file__, 1, "plain message",
            (), None,
        ),
    ]
    assert _lines(types.SimpleNamespace(records=records), "activity") == [
        ("aa11bb22", {"issue": "o/r#1"}),
    ]


def test_picked_and_following_run_start_prefix_rule(monkeypatch, tmp_path, caplog):
    tick_id, delivery_id = "aa11bb22", "cc33dd44"
    patch_claim_blockers(monkeypatch)
    issue = {
        "number": 7, "title": "Doc", "body": "b",
        "labels": [{"name": "ai-ready"}],
    }
    journal.set_run_id(tick_id)
    with caplog.at_level(logging.INFO, logger="orbi.bootstrap"):
        picked = claim_decision.pick_from_scan(
            [issue], "o/r",
            read_failed=lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("unexpected read failure"),
            ),
        )
    assert picked is issue

    command = make_fake_pi(tmp_path, session_records=[], stdout="ok")
    journal.set_run_id(delivery_id)
    ctx = RunContext(
        run_id=delivery_id, issue=7, branch="orbi/o-r-issue-7",
        worktree=tmp_path, source_repo="o/r",
    )
    with caplog.at_level(logging.INFO, logger="orbi.bootstrap"):
        pi_session.stream_pi(
            command, ctx=ctx, watch=PiWatchOptions(poll_interval=0.1),
            cwd=tmp_path,
        )

    picked_doc = _docs_contract()["picked"][None]
    picked_lines = _lines(caplog, "picked")
    assert len(picked_lines) == 1
    picked_prefix, picked_fields = picked_lines[0]
    _assert_fields("picked", picked_prefix, picked_fields, picked_doc, tick_id)
    assert picked_fields == {
        "issue": "7", "repo": "o/r", "priority": "normal",
    }

    start_doc = _docs_contract()["run_start"][None]
    starts = _lines(caplog, "run_start")
    assert len(starts) == 1
    start_prefix, start_fields = starts[0]
    _assert_fields("run_start", start_prefix, start_fields, start_doc, delivery_id)
    assert start_fields["run"] == delivery_id
    assert picked_prefix != start_prefix
    assert start_prefix == delivery_id


def test_resuming_run_documented_fields(caplog):
    resumed_id, fresh_id = "a1b2c3d4", "ffffeeee"
    journal.set_run_id(fresh_id)
    facts = DeliveryFacts(
        labels=frozenset({delivery_labels.IN_PROGRESS_LABEL}),
        claim_labels=frozenset({delivery_labels.IN_PROGRESS_LABEL}),
        in_progress=True,
        resume_scene=(resumed_id, Path("/wt")),
    )
    with caplog.at_level(logging.INFO, logger="orbi.bootstrap"):
        yielded, run_id = implementation_delivery._resume_in_flight_run(
            {"number": 7}, "o/r", facts, run_id=fresh_id, hooks=None,
        )
    assert yielded is None and run_id == resumed_id
    documented = _docs_contract()["resuming_run"][None]
    lines = _lines(caplog, "resuming_run")
    assert len(lines) == 1
    prefix, fields = lines[0]
    _assert_fields("resuming_run", prefix, fields, documented, resumed_id)
    assert fields == {"issue": "7", "run_id": resumed_id}


def test_run_start_documented_fields(tmp_path, caplog):
    run_id = "deadbeef"
    journal.set_run_id(run_id)
    command = make_fake_pi(
        tmp_path, session_records=fake_session_records(), stdout="ok",
    )
    ctx = RunContext(
        run_id=run_id, issue=24, branch="orbi/o-r-issue-24",
        worktree=tmp_path, source_repo="o/r",
    )
    with caplog.at_level(logging.INFO, logger="orbi.bootstrap"):
        pi_session.stream_pi(
            command, ctx=ctx, watch=PiWatchOptions(poll_interval=0.1),
            cwd=tmp_path,
        )
    documented = _docs_contract()["run_start"][None]
    lines = _lines(caplog, "run_start")
    assert len(lines) == 1
    prefix, fields = lines[0]
    _assert_fields("run_start", prefix, fields, documented, run_id)
    assert fields["run"] == run_id
    assert fields["worktree"] == str(tmp_path)


def test_heartbeat_documented_fields(tmp_path, caplog):
    run_id = "deadbeef"
    journal.set_run_id(run_id)
    command = make_fake_pi(
        tmp_path, session_records=fake_session_records(), sleep=0.6,
    )
    ctx = RunContext(
        run_id=run_id, issue=24, branch="b", worktree=tmp_path,
        source_repo="o/r",
    )
    with caplog.at_level(logging.INFO, logger="orbi.bootstrap"):
        pi_session.stream_pi(
            command, ctx=ctx, watch=PiWatchOptions(poll_interval=0.1),
            cwd=tmp_path,
        )
    documented = _docs_contract()["heartbeat"][None]
    lines = _lines(caplog, "heartbeat")
    assert lines, caplog.text
    for prefix, fields in lines:
        _assert_fields("heartbeat", prefix, fields, documented, run_id)
        assert "run" not in fields
        assert re.fullmatch(r"\d+h\d+m|\d+m|\d+s|\d+\.\ds", fields["elapsed"])
        assert re.fullmatch(r"\d+h\d+m|\d+m|\d+s|\d+\.\ds", fields["idle"])


def test_run_failed_documented_fields(tmp_path, caplog):
    run_id = "deadbeef"
    journal.set_run_id(run_id)
    command = make_fake_pi(
        tmp_path, session_records=fake_session_records(),
        stderr="boom", exit_code=3,
    )
    ctx = RunContext(
        run_id=run_id, issue=24, branch="b", worktree=tmp_path,
        source_repo="o/r",
    )
    with caplog.at_level(logging.INFO, logger="orbi.bootstrap"):
        with pytest.raises(subprocess.CalledProcessError):
            pi_session.stream_pi(
                command, ctx=ctx, watch=PiWatchOptions(poll_interval=0.1),
                cwd=tmp_path,
            )
    documented = _docs_contract()["run_failed"][None]
    lines = _lines(caplog, "run_failed")
    assert len(lines) == 1
    prefix, fields = lines[0]
    _assert_fields("run_failed", prefix, fields, documented, run_id)
    assert fields["run"] == run_id
    assert fields["reason"] == "pi_exit_3"


@pytest.mark.parametrize(
    ("pr_url", "expected_result"),
    [
        ("https://github.com/o/r/pull/4", "pr_opened"),
        (None, "issue_closed"),
    ],
)
def test_run_end_delivery_documented_fields(
    monkeypatch, tmp_path, caplog, pr_url, expected_result,
):
    with caplog.at_level(logging.INFO, logger="orbi.bootstrap"):
        process_delivery(monkeypatch, tmp_path, pr_url=pr_url)
    expected = {
        "run": "a1b2c3d4",
        "issue": "owner.invalid/repo-backlog#4",
        "role": "implement",
        "result": expected_result,
    }
    if pr_url is not None:
        expected["pr"] = pr_url
    else:
        expected["pr"] = "-"
    _assert_run_end(
        caplog, "delivery", expected_prefix="a1b2c3d4",
        expected_fields=expected,
    )


def test_run_end_ops_delivery_documented_fields(monkeypatch, tmp_path, caplog):
    with caplog.at_level(logging.INFO, logger="orbi.bootstrap"):
        result = process_ops_delivery(monkeypatch, tmp_path)
    assert result.kind == "ops"
    _assert_run_end(
        caplog, "delivery", expected_prefix="a1b2c3d4",
        expected_fields={
            "run": "a1b2c3d4",
            "issue": "o/r#99",
            "role": "implement",
            "result": "ops_delivered",
            "pr": "-",
            "commit": "abc123",
        },
    )


def test_run_end_ticket_only_documented_fields(monkeypatch, caplog):
    with caplog.at_level(logging.INFO, logger="orbi.bootstrap"):
        process_ticket_only(monkeypatch)
    _assert_run_end(
        caplog, "ticket-only", expected_prefix="a1b2c3d4",
        expected_fields={
            "run": "a1b2c3d4",
            "issue": "o/r#99",
            "role": "ticket",
            "result": "ticket_only",
        },
    )
    assert not _lines(caplog, "run_end")[0][1].get("pr")


def test_run_end_release_documented_fields(monkeypatch, caplog):
    with caplog.at_level(logging.INFO, logger="orbi.bootstrap"):
        _state, url = process_release(monkeypatch)
    assert url == "https://github.com/o/r/releases/tag/v0.3.0"
    _assert_run_end(
        caplog, "release", expected_prefix="a1b2c3d4",
        expected_fields={
            "issue": "99",
            "result": "release_success",
            "tag": "v0.3.0",
            "url": url,
        },
    )
    elapsed = _lines(caplog, "run_end")[0][1]["elapsed"]
    assert re.fullmatch(r"\d+\.\ds", elapsed)
