"""The structured judgment of one reworked delivery (Issue #2603)."""
from __future__ import annotations

import json
import re

import pytest

from fakes.insights import install_judgment
from orbi import config as config_domain
from orbi.insights_judge import (
    INSIGHTS_SESSION_ERRORS, InsightsSessionError, judge_delivery,
    parse_verdicts, render_system_prompt,
)

ISSUE = {"number": 7, "title": "Ticket", "body": "Body"}


def _verdict(change="1", category="evolution", **extra):
    item = {"change": change, "category": category, "reason": "Reason."}
    item.update(extra)
    return item


def test_parse_verdicts_orders_by_the_evidence_and_fills_ticket_fields():
    payload = {"verdicts": [
        _verdict("2", "spec_gap", root_cause="edge_case",
                 ticket_quote="quote", rule_suggestion="rule"),
        _verdict("1", "evolution"),
    ]}
    verdicts = parse_verdicts(payload, ["1", "2"])
    assert [item["change"] for item in verdicts] == ["1", "2"]
    assert verdicts[0]["category"] == "evolution"
    assert verdicts[0]["root_cause"] is None
    assert verdicts[1]["root_cause"] == "edge_case"


@pytest.mark.parametrize("payload,changes", [
    (None, ["1"]),
    ({}, ["1"]),
    ({"verdicts": []}, ["1"]),
    ({"verdicts": [_verdict("1"), _verdict("1")]}, ["1"]),
    ({"verdicts": [_verdict("1"), _verdict("2")]}, ["1"]),
    ({"verdicts": [_verdict("1", "unknown")]}, ["1"]),
    # Issue #2655: the category a requirement change became is `evolution`;
    # the removed name is rejected like any other unknown category.
    ({"verdicts": [_verdict("1", "requirement_change")]}, ["1"]),
    ({"verdicts": [{"change": "1", "category": "evolution"}]}, ["1"]),
    ({"verdicts": [_verdict("1", "spec_gap")]}, ["1"]),
])
def test_parse_verdicts_rejects_unusable_answers(payload, changes):
    assert parse_verdicts(payload, changes) is None


def test_the_prompt_offers_the_four_categories():
    """Issue #2655: a requirement change after delivery is `evolution`."""
    prompt = render_system_prompt("en")
    section = prompt.split("Categories:", 1)[1].split("\n\n", 1)[0]
    bullets = [
        line.split(":")[0].removeprefix("- ")
        for line in section.splitlines() if line.startswith("- ")
    ]
    assert bullets == ["spec_gap", "delivery_defect", "evolution", "unclear"]
    assert "requirement_change" not in prompt
    assert ("a requirement that changed after the delivery"
            in " ".join(prompt.split()))


def test_render_system_prompt_names_the_output_language():
    assert "Simplified Chinese" in render_system_prompt("zh")
    assert "English" in render_system_prompt("en")


def test_judge_delivery_runs_the_review_session_and_reads_its_file(
        monkeypatch, tmp_path):
    calls = []
    install_judgment(
        monkeypatch, {7: {"verdicts": [_verdict("1", "evolution")]}},
        calls=calls,
    )
    verdicts = judge_delivery(
        ISSUE, ["1"], "evidence", language_code="en",
        config=config_domain.RunnerConfig(), repo="owner/repo",
        session_root=tmp_path,
    )
    assert verdicts[0]["category"] == "evolution"
    assert calls[0][3]["role"] == "review"
    # A model session is a run-scoped attempt: it mints and binds its own
    # run id, exactly like `orbi suggest` (the journal lines carry it).
    assert re.fullmatch(r"[0-9a-f]{8}", calls[0][3]["run_id"])
    assert calls[0][3]["session_dir"] == tmp_path / "pr-7"
    assert calls[0][3]["timeout"] == 600
    assert calls[0][3]["env"]["ORBI_INSIGHTS_OUT"].endswith("verdict.json")


def test_a_session_without_a_tool_call_is_one_failure(monkeypatch, tmp_path):
    install_judgment(monkeypatch, {})
    with pytest.raises(InsightsSessionError):
        judge_delivery(
            ISSUE, ["1"], "evidence", language_code="en",
            config=config_domain.RunnerConfig(), repo="owner/repo",
            session_root=tmp_path,
        )


def test_a_stale_answer_is_removed_before_the_session(monkeypatch, tmp_path):
    session = tmp_path / "pr-7"
    session.mkdir()
    (session / "verdict.json").write_text(json.dumps({"verdicts": [
        _verdict("1"),
    ]}), encoding="utf-8")
    install_judgment(monkeypatch, {})
    with pytest.raises(InsightsSessionError):
        judge_delivery(
            ISSUE, ["1"], "evidence", language_code="en",
            config=config_domain.RunnerConfig(), repo="owner/repo",
            session_root=tmp_path,
        )


def test_an_unreadable_or_incomplete_answer_is_one_failure(
        monkeypatch, tmp_path):
    install_judgment(
        monkeypatch, {}, raw_by_issue={7: "{not json"},
    )
    with pytest.raises(InsightsSessionError):
        judge_delivery(
            ISSUE, ["1"], "evidence", language_code="en",
            config=config_domain.RunnerConfig(), repo="owner/repo",
            session_root=tmp_path,
        )
    install_judgment(
        monkeypatch, {7: {"verdicts": [_verdict("1")]}},
    )
    with pytest.raises(InsightsSessionError):
        judge_delivery(
            ISSUE, ["1", "2"], "evidence", language_code="en",
            config=config_domain.RunnerConfig(), repo="owner/repo",
            session_root=tmp_path,
        )


def test_the_session_error_tuple_covers_timeouts_and_start_failures():
    import subprocess
    assert issubclass(subprocess.TimeoutExpired, INSIGHTS_SESSION_ERRORS)
    assert issubclass(OSError, INSIGHTS_SESSION_ERRORS)
