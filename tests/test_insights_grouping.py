"""The grouping session of the delivery insights (Issue #2608)."""
from __future__ import annotations

import json
import re

import pytest

from fakes.insights import install_judgment
from orbi import config as config_domain
from orbi.insights_grouping import (
    INSIGHTS_GROUPS_ENV, GroupingSessionError, group_verdicts,
    grouping_evidence, parse_groups, render_system_prompt,
)

VERDICTS = ["1:11", "2:22", "3:33"]


def _group(**extra):
    item = {
        "cause": "base-absorb-without-ci", "category": "spec_gap",
        "verdicts": ["1:11"], "why": "One shared cause.",
    }
    item.update(extra)
    return item


def test_parse_groups_reads_one_answer_per_cause():
    groups = parse_groups(
        {"groups": [
            _group(verdicts=["1:11", "2:22"], covered_by=7),
            _group(cause="second-cause", verdicts=["3:33"]),
        ]},
        VERDICTS, (7,),
    )
    assert groups is not None
    assert groups[0]["verdicts"] == ["1:11", "2:22"]
    assert groups[0]["covered_by"] == 7
    assert groups[1]["covered_by"] is None


def test_parse_groups_accepts_an_empty_answer():
    assert parse_groups({"groups": []}, VERDICTS, ()) == []


@pytest.mark.parametrize("payload", [
    None,
    {},
    {"groups": None},
    {"groups": ["not-an-object"]},
    {"groups": [_group(cause="Not A Slug")]},
    {"groups": [_group(cause="")]},
    {"groups": [_group(category="evolution")]},
    {"groups": [_group(why="  ")]},
    {"groups": [_group(verdicts=[])]},
    {"groups": [_group(verdicts="1:11")]},
    {"groups": [_group(verdicts=["9:99"])]},
    {"groups": [_group(verdicts=["1:11", "1:11"])]},
    {"groups": [_group(), _group(cause="other", verdicts=["1:11"])]},
    {"groups": [_group(covered_by=True)]},
    {"groups": [_group(covered_by="7")]},
    {"groups": [_group(covered_by=8)]},
])
def test_parse_groups_rejects_an_answer_the_engine_cannot_act_on(payload):
    assert parse_groups(payload, VERDICTS, (7,)) is None


def test_render_system_prompt_names_the_output_language():
    assert "Simplified Chinese" in render_system_prompt("zh")
    assert "English" in render_system_prompt("en")


def test_group_verdicts_runs_the_review_session(monkeypatch, tmp_path):
    calls = []
    install_judgment(
        monkeypatch, {}, grouping_calls=calls,
        grouping={"groups": [_group(verdicts=VERDICTS)]},
    )

    groups = group_verdicts(
        "evidence", VERDICTS, (), language_code="en",
        config=config_domain.RunnerConfig(), repo="owner/repo",
        session_root=tmp_path,
    )

    assert groups[0]["cause"] == "base-absorb-without-ci"
    session = calls[0][3]
    assert session["role"] == "review"
    assert session["session_dir"] == tmp_path / "grouping"
    assert session["timeout"] == 600
    assert re.fullmatch(r"[0-9a-f]{8}", session["run_id"])
    assert session["extension"].name == "insights_groups.ts"
    assert session["env"][INSIGHTS_GROUPS_ENV].endswith("groups.json")
    assert session["context"] == "evidence"


def test_a_session_without_a_tool_call_is_a_failure(monkeypatch, tmp_path):
    install_judgment(monkeypatch, {}, write_grouping=False)
    with pytest.raises(GroupingSessionError, match="without calling"):
        group_verdicts(
            "evidence", VERDICTS, (), language_code="en",
            config=config_domain.RunnerConfig(), repo="owner/repo",
            session_root=tmp_path,
        )
    install_judgment(monkeypatch, {}, raw_grouping="")
    with pytest.raises(GroupingSessionError, match="unreadable"):
        group_verdicts(
            "evidence", VERDICTS, (), language_code="en",
            config=config_domain.RunnerConfig(), repo="owner/repo",
            session_root=tmp_path,
        )


def test_an_unreadable_or_unusable_answer_is_a_failure(monkeypatch, tmp_path):
    install_judgment(monkeypatch, {}, raw_grouping="{not json")
    with pytest.raises(GroupingSessionError, match="unreadable"):
        group_verdicts(
            "evidence", VERDICTS, (), language_code="en",
            config=config_domain.RunnerConfig(), repo="owner/repo",
            session_root=tmp_path,
        )
    install_judgment(monkeypatch, {}, grouping={"groups": [{"cause": "x"}]})
    with pytest.raises(GroupingSessionError, match="does not answer"):
        group_verdicts(
            "evidence", VERDICTS, (), language_code="en",
            config=config_domain.RunnerConfig(), repo="owner/repo",
            session_root=tmp_path,
        )


def test_a_stale_answer_is_removed_before_the_session(monkeypatch, tmp_path):
    directory = tmp_path / "grouping"
    directory.mkdir()
    (directory / "groups.json").write_text(
        json.dumps({"groups": [_group(verdicts=VERDICTS)]}),
        encoding="utf-8",
    )
    install_judgment(monkeypatch, {}, raw_grouping="")
    with pytest.raises(GroupingSessionError):
        group_verdicts(
            "evidence", VERDICTS, (), language_code="en",
            config=config_domain.RunnerConfig(), repo="owner/repo",
            session_root=tmp_path,
        )


def _verdict(pr, change):
    return {
        "id": f"{pr}:{change}", "pr": pr,
        "delivery": f"https://github.com/o/r/pull/{pr}",
        "change": str(change), "url": f"https://github.com/o/r/pull/{change}",
        "category": "spec_gap", "reason": "reason", "root_cause": None,
        "ticket_quote": None, "rule_suggestion": None,
    }


def test_the_evidence_carries_the_links_and_the_existing_proposals():
    evidence = grouping_evidence(
        [_verdict(1, 11)],
        [{"number": 4, "title": "Earlier", "state": "OPEN",
          "body": "Earlier body"}],
    )
    assert "id=1:11" in evidence
    assert "https://github.com/o/r/pull/11" in evidence
    assert "number=4 title=Earlier state=OPEN" in evidence
    assert "Earlier body" in evidence


def test_the_evidence_states_that_no_proposal_exists_yet():
    evidence = grouping_evidence([_verdict(1, 11)], [])
    assert "- none" in evidence


def test_a_long_proposal_body_is_truncated():
    evidence = grouping_evidence(
        [_verdict(1, 11)],
        [{"number": 4, "title": "Earlier", "state": "OPEN",
          "body": "x" * 5000}],
    )
    assert "[truncated]" in evidence
