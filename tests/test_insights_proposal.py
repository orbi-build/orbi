"""The insights proposals and the week's report Epic (Issue #2608).

The judging path is `tests/test_insights*.py` (#2603). Here the command
runs to its filing end: stubbed verdicts, a stubbed grouping answer and
the `orbi draft` sessions of `tests/fakes/draft.py`, over a real git
repository and the in-memory GitHub (`tests/fakes/github.py`).
"""
from __future__ import annotations

import dataclasses
import json
import logging
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from fakes.draft import (
    install_sessions, judge_failing, judge_passing, judge_sequence,
    judge_unavailable, stop_repo_view,
)
from fakes.github import FakeGh
from fakes.insights import (
    BASE_TIME, REPO, commit_file, freeze_clock, init_repo, install_github,
    install_judgment,
)
from orbi import config as config_domain
from orbi import delivery_labels, draft_marker, insights, insights_proposal
from orbi.insights_grouping import GroupingSessionError

NOW = BASE_TIME + timedelta(days=20)
WEEK = "2026w04"
LAST_WEEK = "2026w03"


def config_for(repo, tmp_path):
    return config_domain.RunnerConfig(
        repo_dir=repo, deploy_home=tmp_path, base_branch="main",
        source_repos=(REPO,), workspace_root=tmp_path,
        context_files=(), skills=(),
    )


def build_repository(tmp_path, deliveries=4):
    """One git repository and its in-memory GitHub state.

    Delivery `i` is PR `i01` closing Issue `i00`, merged `i` days after the
    base and reworked `4 + i` days after it by PR `i11`, which the judge
    answers as one `spec_gap` verdict.
    """
    repo = init_repo(tmp_path / "repo")
    commit_file(repo, "readme.txt", "base\n", "base", BASE_TIME)
    gh = FakeGh(REPO)
    verdicts: dict[int, dict] = {}
    for index in range(1, deliveries + 1):
        name = f"file{index}.txt"
        commit_file(repo, name, "v1\n", f"base {index}", BASE_TIME)
        merged_at = BASE_TIME + timedelta(days=index)
        delivery = commit_file(
            repo, name, f"d{index}-one\nd{index}-two\n",
            f"delivery {index}", merged_at,
        )
        rework = commit_file(
            repo, name, f"fixed-{index}\nd{index}-two\n", f"fix {index}",
            BASE_TIME + timedelta(days=4 + index),
        )
        issue = index * 100
        gh.add_pr(
            index * 100 + 1,
            head=f"orbi/{REPO.replace('/', '-')}-issue-{issue}",
            state="MERGED",
            url=f"https://github.com/{REPO}/pull/{index * 100 + 1}",
            merged_at=merged_at.isoformat(), merge_commit=delivery,
            closing_issues=(issue,), commits=(delivery,),
            title=f"Delivery {index}", body=f"Delivery body {index}",
        )
        gh.add_commit_pull_request(
            rework, index * 100 + 11, title=f"Fix {index}",
            body=f"Fix body {index}",
        )
        gh.add_issue(
            issue, title=f"Ticket {index}", body=f"Ticket body {index}",
        )
        verdicts[issue] = {"verdicts": [{
            "change": str(index * 100 + 11), "category": "spec_gap",
            "reason": f"Cause {index} recurred.",
            "root_cause": "edge_case",
            "ticket_quote": f"Ticket body {index}",
            "rule_suggestion": f"State the rule of {index}.",
        }]}
    return repo, gh, verdicts


def marked_issue(gh, number, key, *, state="open",
                 title="Earlier proposal", body="Earlier text"):
    """One Issue THIS runner created, recognised by its marker."""
    gh.add_issue(
        number, title=title,
        body=draft_marker.with_marker(body, key=key, position=1),
        author=f"app/{gh.login}", state=state,
    )
    return number


def issues_with(gh, prefix):
    """Every Issue whose marker key starts with `prefix`, in number order."""
    found = []
    for _, issue in sorted(gh.issues.items()):
        mark = draft_marker.parse_draft_marker(issue["body"])
        if mark is not None and mark.key.startswith(prefix):
            found.append(issue)
    return found


def proposals(gh, week=WEEK):
    return issues_with(gh, f"insights-proposal-{week}-")


def the_report(gh):
    found = issues_with(gh, "insights-report-")
    return found[0] if found else None


# The "gh issue" verbs that change GitHub state.
WRITE_VERBS = frozenset({"create", "edit", "reopen", "close", "comment"})


def record_writes(gh):
    """The gh argv that change GitHub state, in call order."""
    return [c for c in gh.commands if c[:2] == ["gh", "issue"] and c[2] in WRITE_VERBS]


@pytest.fixture
def world(monkeypatch, tmp_path):
    repo, gh, verdicts = build_repository(tmp_path)
    install_github(monkeypatch, gh)
    stop_repo_view(monkeypatch)
    sessions = install_sessions(monkeypatch)
    judge_passing(monkeypatch)
    grouping: dict = {"groups": []}
    install_judgment(monkeypatch, verdicts, grouping=grouping)
    return SimpleNamespace(
        repo=repo, gh=gh, verdicts=verdicts, sessions=sessions,
        grouping=grouping, config=config_for(repo, tmp_path),
        tmp_path=tmp_path,
    )


def run(world, **kwargs):
    return insights.run_insights(world.config, repo=REPO, now=NOW, **kwargs)


# --- the week key and the markers ---------------------------------------

def test_the_week_key_uses_the_iso_year():
    assert insights_proposal.week_key(
        datetime(2027, 1, 1, tzinfo=timezone.utc),
    ) == "2026w53"
    assert insights_proposal.week_key(NOW) == WEEK
    assert insights_proposal.previous_week_key(NOW) == LAST_WEEK
    assert insights_proposal.recent_weeks(NOW) == (
        "2026w04", "2026w03", "2026w02", "2026w01",
    )


def test_a_proposal_key_is_the_same_for_the_same_cause():
    first = insights_proposal.proposal_key(WEEK, ["101:111", "201:211"])
    second = insights_proposal.proposal_key(WEEK, ["201:211", "101:111"])
    assert first == second
    assert first.startswith(f"insights-proposal-{WEEK}-")
    assert first != insights_proposal.proposal_key(WEEK, ["101:111"])


# --- the verdicts, the grouping and the decisions -----------------------

def test_only_the_two_proposal_categories_become_grouping_input():
    reports_in = [{
        "pr": 5, "url": "https://github.com/o/r/pull/5", "changes": [
            {"change": "6", "url": "https://github.com/o/r/pull/6",
             "category": "spec_gap", "reason": "r", "root_cause": "c",
             "ticket_quote": "q", "rule_suggestion": "s"},
            {"change": "7", "url": "https://github.com/o/r/commit/7",
             "category": "evolution", "reason": "r", "root_cause": None,
             "ticket_quote": None, "rule_suggestion": None},
        ],
    }]
    verdicts = insights_proposal.proposal_verdicts(reports_in)
    assert [item["id"] for item in verdicts] == ["5:6"]
    assert verdicts[0]["url"] == "https://github.com/o/r/pull/6"


def test_a_group_counts_only_across_two_different_deliveries():
    verdicts = [
        {"id": "1:1", "pr": 1, "category": "spec_gap"},
        {"id": "1:2", "pr": 1, "category": "spec_gap"},
        {"id": "2:3", "pr": 2, "category": "delivery_defect"},
        {"id": "3:4", "pr": 3, "category": "spec_gap"},
        {"id": "4:5", "pr": 4, "category": "spec_gap"},
    ]
    groups = [
        {"cause": "a", "category": "spec_gap", "why": "w",
         "verdicts": ["1:1", "1:2"], "covered_by": None},
        {"cause": "b", "category": "spec_gap", "why": "w",
         "verdicts": ["2:3", "3:4"], "covered_by": None},
        {"cause": "c", "category": "spec_gap", "why": "w",
         "verdicts": ["3:4"], "covered_by": 9},
    ]
    decisions = insights_proposal.classify(groups[:2], verdicts)
    by_cause = {item["cause"]: item for item in decisions}
    # Two verdicts of ONE delivery are a single occurrence.
    assert by_cause["a"]["status"] == insights_proposal.STATUS_SINGLE
    assert by_cause["a"]["deliveries"] == [1]
    assert by_cause["b"]["status"] == insights_proposal.STATUS_COUNTED
    assert by_cause["b"]["deliveries"] == [2, 3]
    # A verdict no group named is a single occurrence too.
    unnamed = [item for item in decisions if item["cause"] is None]
    assert [item["verdicts"][0]["id"] for item in unnamed] == ["4:5"]
    # A covered cause never becomes a proposal, whatever it spans.
    covered = insights_proposal.classify([groups[2] | {"verdicts": ["2:3", "3:4"]}], verdicts)
    assert covered[0]["status"] == insights_proposal.STATUS_COVERED


def test_counted_sorts_the_most_deliveries_first():
    decisions = [
        {"cause": "two", "deliveries": [1, 2], "status": "counted"},
        {"cause": "three", "deliveries": [1, 2, 3], "status": "counted"},
        {"cause": "a-two", "deliveries": [3, 4], "status": "counted"},
        {"cause": "single", "deliveries": [9], "status": "single"},
    ]
    assert [item["cause"] for item in
            insights_proposal.counted(decisions)] == [
        "three", "a-two", "two",
    ]


def test_the_request_names_the_section_the_rules_and_the_links():
    decision = {
        "category": "delivery_defect", "why": "One cause.",
        "deliveries": [1, 2],
        "verdicts": [
            {"delivery": "https://github.com/o/r/pull/1",
             "url": "https://github.com/o/r/pull/11", "reason": "first",
             "rule_suggestion": "Rule one."},
            {"delivery": "https://github.com/o/r/pull/2",
             "url": "https://github.com/o/r/pull/22", "reason": "second",
             "rule_suggestion": "Rule one."},
        ],
    }
    request = insights_proposal.proposal_request(decision, language_code="en")
    assert "## Delivery rules" in request
    assert request.count("Rule one.") == 1
    assert "https://github.com/o/r/pull/11" in request
    assert "English" in request
    spec = dict(decision, category="spec_gap")
    request = insights_proposal.proposal_request(spec, language_code="zh")
    assert "## Writing requirements" in request
    assert "Simplified Chinese" in request


# --- the report body ----------------------------------------------------

def _verdict(pr, change):
    return {
        "id": f"{pr}:{change}", "pr": pr,
        "delivery": f"https://github.com/o/r/pull/{pr}",
        "change": str(change), "url": f"https://github.com/o/r/pull/{change}",
        "category": "spec_gap", "reason": f"reason {change}",
        "root_cause": None, "ticket_quote": None, "rule_suggestion": "r",
    }


def _decision(status, *, cause, verdicts, deliveries, issue=None,
              covered_by=None, reason=None, why="Filed cause."):
    return {
        "cause": cause, "category": "spec_gap", "why": why,
        "verdicts": verdicts, "deliveries": deliveries, "status": status,
        "issue": issue, "covered_by": covered_by, "reason": reason,
    }


def test_the_report_body_lists_the_counts_the_causes_and_last_week():
    decisions = [
        _decision(insights_proposal.STATUS_FILED, cause="filed",
                  verdicts=[_verdict(1, 11), _verdict(2, 22)],
                  deliveries=[1, 2], issue=41),
        _decision(insights_proposal.STATUS_GIVEN_UP, cause="given",
                  verdicts=[_verdict(3, 33)], deliveries=[3, 4],
                  reason="check_not_passed", why="Given up."),
        _decision(insights_proposal.STATUS_COVERED, cause="covered",
                  verdicts=[_verdict(5, 55)], deliveries=[5, 6],
                  covered_by=9, why="Covered."),
        _decision(insights_proposal.STATUS_SINGLE, cause=None,
                  verdicts=[_verdict(7, 77)], deliveries=[7], why=None),
    ]
    body = insights_proposal.report_body(
        WEEK, counts={"spec_gap": 3, "unclear": 0}, decisions=decisions,
        proposals=[{"number": 41, "title": "Proposal"}],
        last_week=[{"number": 40, "title": "Older", "state": "CLOSED"}],
        language_code="en",
    )
    assert WEEK in body
    assert "spec_gap=3 unclear=0" in body
    assert "- #41 Proposal" in body
    assert "Filed cause." in body
    assert "no proposal: check_not_passed" in body
    assert "Covered." in body and "#9" in body
    assert "reason 77" in body
    assert "- #40 Older: CLOSED" in body
    assert "https://github.com/o/r/pull/11" in body


def test_an_empty_report_states_none_in_every_section():
    body = insights_proposal.report_body(
        WEEK, counts={"spec_gap": 0}, decisions=[], proposals=[],
        last_week=[], language_code="zh",
    )
    assert body.count("- 无") == 3


# --- one drafting round -------------------------------------------------

def _group():
    return {
        "key": f"insights-proposal-{WEEK}-abc",
        "category": "spec_gap", "why": "One cause.", "deliveries": [1, 2],
        "verdicts": [_verdict(1, 11), _verdict(2, 22)],
        "status": insights_proposal.STATUS_COUNTED, "issue": None,
        "covered_by": None, "reason": None,
    }


def draft_one(world):
    return insights_proposal.draft_proposal(
        world.config, REPO, _group(), language_code="en",
        session_root=world.tmp_path / "sessions", run_id="ab12cd34",
    )


def test_a_question_gives_the_group_up(world):
    world.sessions.queue_questions("Which?")
    assert draft_one(world) == (None, "asked_a_question")


def test_more_than_one_issue_gives_the_group_up(world):
    world.sessions.queue_draft({"title": "A", "body": "a"},
                               {"title": "B", "body": "b"})
    assert draft_one(world) == (None, "drafted_2_issues")


def test_a_reply_only_round_gives_the_group_up(world):
    world.sessions.queue({"kind": "reply", "reply": "Nothing to change."})
    assert draft_one(world) == (None, "drafted_0_issues")


def test_a_failed_session_gives_the_group_up(world):
    world.sessions.queue((None, subprocess.TimeoutExpired("pi", 900)))
    drafted, reason = draft_one(world)
    assert drafted is None
    assert reason == "draft_failed:timeout"


def test_the_check_must_explicitly_pass(world, monkeypatch):
    drafted = SimpleNamespace(title="T", body="B")
    judge_unavailable(monkeypatch)
    assert insights_proposal.check_passed(
        world.config, REPO, drafted, run_id="ab12cd34",
    ) is False
    judge_failing(monkeypatch, "single_outcome")
    assert insights_proposal.check_passed(
        world.config, REPO, drafted, run_id="ab12cd34",
    ) is False
    judge_passing(monkeypatch)
    assert insights_proposal.check_passed(
        world.config, REPO, drafted, run_id="ab12cd34",
    ) is True


# --- the end-to-end filing ----------------------------------------------

def counted_group(cause, *verdict_ids, category="spec_gap", why=None,
                  covered_by=None):
    return {
        "cause": cause, "category": category,
        "verdicts": list(verdict_ids),
        "why": why or f"The cause {cause} reworked two deliveries.",
        "covered_by": covered_by,
    }


def test_a_shared_cause_files_one_proposal_under_the_week_report(world):
    marked_issue(world.gh, 900, insights_proposal.proposal_key(LAST_WEEK, ["x"]))
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
        counted_group("single", "301:311"),
        counted_group("covered", "401:411", covered_by=900),
    ]
    world.sessions.queue_draft(
        {"title": "State the rule",
         "body": "## What to change\n\nWrite the rule into AGENTS.md."},
    )

    result = run(world)

    filed = proposals(world.gh)
    assert len(filed) == 1
    proposal = filed[0]
    report = the_report(world.gh)
    assert report is not None
    assert delivery_labels.EPIC_LABEL in report["labels"]
    assert report["milestone"] is None
    assert proposal["labels"] == []
    assert proposal["milestone"] is None
    assert proposal["parent"] == report["number"]
    first_line = proposal["body"].splitlines()[0]
    assert f"#{report['number']}" in first_line
    assert delivery_labels.READY_LABEL in first_line
    mark = draft_marker.parse_draft_marker(proposal["body"])
    assert mark.key.startswith(f"insights-proposal-{WEEK}-")
    assert mark.fingerprint == draft_marker.draft_fingerprint(proposal["body"])
    # The report lists the filed proposal, the evidence of every cause, the
    # single occurrence and the covered cause, and last week's proposal.
    body = report["body"]
    assert f"#{proposal['number']}" in body
    assert "The cause alpha reworked two deliveries." in body
    assert f"https://github.com/{REPO}/pull/111" in body
    assert f"https://github.com/{REPO}/pull/311" in body
    assert "#900" in body
    assert f"- #900 Earlier proposal: OPEN" in body
    assert "spec_gap=" in body
    # The result carries the documented fields.
    assert result["week"] == WEEK
    assert result["report"] == report["number"]
    assert result["proposals"] == [{
        "issue": proposal["number"], "title": "State the rule",
        "why": "The cause alpha reworked two deliveries.",
    }]
    assert result["counts"]["spec_gap"] == 4
    assert any(path.endswith("/grouping") for path in result["session_dirs"])
    assert any("/pr-100" in path for path in result["session_dirs"])
    assert any("insights-proposal-" in path
               for path in result["session_dirs"])
    statuses = {group["cause"]: group["status"] for group in result["groups"]}
    assert statuses["alpha"] == insights_proposal.STATUS_FILED
    assert statuses["single"] == insights_proposal.STATUS_SINGLE
    assert statuses["covered"] == insights_proposal.STATUS_COVERED


def test_a_failed_check_lists_the_cause_and_files_nothing(world, monkeypatch):
    marked_issue(world.gh, 900, insights_proposal.report_key(WEEK),
                 title="Orbi insights report 2026w04")
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
    ]
    world.sessions.queue_draft({"title": "T", "body": "B"})
    judge_failing(monkeypatch, "single_outcome")

    result = run(world)

    assert result["proposals"] == []
    assert result["groups"][0]["status"] == insights_proposal.STATUS_GIVEN_UP
    assert result["groups"][0]["reason"] == "check_not_passed"
    assert proposals(world.gh) == []
    body = world.gh.issues[900]["body"]
    assert "no proposal: check_not_passed" in body
    assert "The cause alpha reworked two deliveries." in body


def test_an_unrunnable_check_files_nothing(world, monkeypatch):
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
    ]
    world.sessions.queue_draft({"title": "T", "body": "B"})
    judge_unavailable(monkeypatch)

    result = run(world)

    assert proposals(world.gh) == []
    assert result["groups"][0]["reason"] == "check_not_passed"
    assert result["report"] is None


def test_a_round_whose_own_check_failed_files_nothing(world, monkeypatch):
    """The round judged the draft and it did not pass: never re-judged up."""
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
    ]
    # The check fails, the round's ONE rewrite fails it again, and only
    # the strict reading afterwards would pass it.
    judge_sequence(monkeypatch, [
        (False, ("single_outcome",)), (False, ("single_outcome",)),
        (True, ()),
    ])
    world.sessions.queue_draft({"title": "First", "body": "a"})
    world.sessions.queue_draft({"title": "Rewritten", "body": "b"})

    result = run(world)

    assert proposals(world.gh) == []
    assert result["groups"][0]["status"] == insights_proposal.STATUS_GIVEN_UP
    assert result["groups"][0]["reason"] == "check_not_passed"


def test_a_question_and_a_two_issue_draft_file_nothing(world):
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
    ]
    world.sessions.queue_questions("Which store?")
    assert run(world)["groups"][0]["reason"] == "asked_a_question"
    assert proposals(world.gh) == []
    world.sessions.queue_draft({"title": "A", "body": "a"},
                               {"title": "B", "body": "b"})
    assert run(world)["groups"][0]["reason"] == "drafted_2_issues"
    assert proposals(world.gh) == []


def test_the_weekly_cap_stops_at_three_proposals(world):
    for index in range(3):
        marked_issue(
            world.gh, 900 + index,
            insights_proposal.proposal_key(WEEK, [f"earlier:{index}"]),
        )
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
    ]

    result = run(world)

    assert result["groups"][0]["status"] == insights_proposal.STATUS_GIVEN_UP
    assert result["groups"][0]["reason"] == "weekly_limit"
    assert len(proposals(world.gh)) == 3
    assert world.sessions.calls == []
    assert result["report"] is None


def test_a_second_run_attaches_to_the_same_report_and_reopens_it(world):
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
    ]
    world.sessions.queue_draft({"title": "First", "body": "first body"})
    first = run(world)
    report = the_report(world.gh)
    assert first["report"] == report["number"]
    assert len(proposals(world.gh)) == 1

    # Epic reconciliation closed the report; a new cause of the same week
    # reopens it and attaches under it.
    world.gh.issues[report["number"]]["state"] = "closed"
    world.grouping["groups"] = [
        counted_group("beta", "301:311", "401:411"),
    ]
    world.sessions.queue_draft({"title": "Second", "body": "second body"})

    second = run(world)

    assert second["report"] == report["number"]
    assert world.gh.issues[report["number"]]["state"] == "open"
    filed = proposals(world.gh)
    assert [item["title"] for item in filed] == ["First", "Second"]
    assert all(item["parent"] == report["number"] for item in filed)
    body = world.gh.issues[report["number"]]["body"]
    assert f"#{filed[0]['number']}" in body and f"#{filed[1]['number']}" in body
    assert len(issues_with(world.gh, "insights-report-")) == 1


def test_a_second_run_does_not_file_the_same_cause_twice(world):
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
    ]
    world.sessions.queue_draft({"title": "First", "body": "first body"})
    first = run(world)
    filed = proposals(world.gh)
    assert len(filed) == 1
    assert first["proposals"][0]["issue"] == filed[0]["number"]
    drafted = len(world.sessions.calls)

    # The same cause, regrouped from the same (cached) verdicts: its marker
    # key already names the proposal of this week. A draft is queued to
    # prove no drafting round is started at all.
    world.sessions.queue_draft({"title": "Second", "body": "second body"})
    second = run(world)

    assert len(proposals(world.gh)) == 1
    assert len(world.sessions.calls) == drafted
    assert second["proposals"] == []
    assert second["groups"][0]["status"] == insights_proposal.STATUS_COVERED
    assert second["groups"][0]["covered_by"] == filed[0]["number"]
    assert f"#{filed[0]['number']}" in world.gh.issues[
        first["report"]]["body"]


def filed_first_line(world, *, language_code=None, milestone=None):
    """File one proposal and return its first line plus the week's report."""
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
    ]
    world.sessions.queue_draft({"title": "T", "body": "B"})
    if language_code is not None:
        world.gh.set_repo_config(f'message_language = "{language_code}"\n')
    config = world.config
    if milestone is not None:
        config = dataclasses.replace(config, active_milestone=milestone)
    insights.run_insights(config, repo=REPO, now=NOW)
    report = the_report(world.gh)
    return proposals(world.gh)[0]["body"].splitlines()[0], report


def test_the_hand_over_line_links_the_report_and_says_to_queue_or_close_it(
    world,
):
    """zh: the report by its product name, the label, or simply close it."""
    line, report = filed_first_line(world, language_code="zh")

    assert line == (
        f"> 来自 [Orbi 交付复盘 #{report['number']}]"
        f"(https://github.com/{REPO}/issues/{report['number']})。"
        f"加上 `{delivery_labels.READY_LABEL}`（这个仓库的开工标签）"
        "就交给 Orbi；不需要就关掉这张票。"
    )


def test_the_hand_over_line_is_english_first(world):
    """en (the default): the same sentence, with the English product name."""
    line, report = filed_first_line(world)

    assert line == (
        f"> From [Orbi delivery review #{report['number']}]"
        f"(https://github.com/{REPO}/issues/{report['number']}). "
        f"Add `{delivery_labels.READY_LABEL}` "
        "(this repository's dispatch label) to hand it to Orbi; "
        "close it if you don't need it."
    )


def test_the_hand_over_line_names_the_active_milestone(world):
    """With an active milestone the line says to set it when queueing."""
    line, report = filed_first_line(
        world, language_code="zh", milestone="v1.2",
    )

    assert line == (
        f"> 来自 [Orbi 交付复盘 #{report['number']}]"
        f"(https://github.com/{REPO}/issues/{report['number']})。"
        f"加上 `{delivery_labels.READY_LABEL}`（这个仓库的开工标签）"
        "并把 Milestone 设成 `v1.2`，就交给 Orbi；不需要就关掉这张票。"
    )


def test_the_english_hand_over_line_names_the_active_milestone(world):
    line, report = filed_first_line(
        world, language_code="en", milestone="v1.2",
    )

    assert line == (
        f"> From [Orbi delivery review #{report['number']}]"
        f"(https://github.com/{REPO}/issues/{report['number']}). "
        f"Add `{delivery_labels.READY_LABEL}` "
        "(this repository's dispatch label) and set milestone `v1.2` "
        "to hand it to Orbi; close it if you don't need it."
    )


def test_the_hand_over_line_names_the_repositorys_dispatch_label(world):
    """A repository that renames its queue label hands over with THAT one."""
    world.gh.set_repo_config('dispatch_label = "merge-me"\n')
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
    ]
    world.sessions.queue_draft({"title": "T", "body": "B"})

    run(world)

    first_line = proposals(world.gh)[0]["body"].splitlines()[0]
    assert "`merge-me`" in first_line


def test_a_dry_run_records_no_github_write(world):
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
    ]
    result = run(world, dry_run=True)

    assert record_writes(world.gh) == []
    assert result["report"] is None
    assert result["proposals"] == []
    assert result["groups"] == []
    assert result["week"] == WEEK
    assert result["counts"]["spec_gap"] == 4
    assert all("/pr-" in path for path in result["session_dirs"])
    assert world.sessions.calls == []


def test_only_the_runners_own_marked_issues_are_tracked(world):
    marked_issue(world.gh, 900, insights_proposal.proposal_key(WEEK, ["a"]))
    marked_issue(world.gh, 901, insights_proposal.report_key(WEEK))
    # A copied marker on a person's Issue and a body that merely names the
    # marker are never one of this runner's records.
    marked_issue(world.gh, 902, insights_proposal.proposal_key(WEEK, ["b"]))
    world.gh.issues[902]["author"] = {"login": "maintainer"}
    world.gh.add_issue(
        903, title="No marker", body="insights-proposal-2026w04 but no marker",
        author=f"app/{world.gh.login}",
    )

    rows = insights_proposal.tracked_issues(REPO)

    assert [(row["kind"], row["number"]) for row in rows] == [
        ("report", 901), ("proposal", 900),
    ]


def test_an_open_report_of_the_week_is_reused(world):
    marked_issue(world.gh, 900, insights_proposal.report_key(WEEK),
                 title="Orbi insights report 2026w04")
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
    ]
    world.sessions.queue_draft({"title": "T", "body": "B"})

    result = run(world)

    proposal = proposals(world.gh)[0]
    assert proposal["parent"] == 900
    assert result["report"] == 900
    assert [item["number"] for item in issues_with(
        world.gh, "insights-report-")] == [900]


def test_two_causes_of_the_week_file_two_proposals_in_one_run(world):
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
        counted_group("beta", "301:311", "401:411"),
    ]
    world.sessions.queue_draft({"title": "First", "body": "a"})
    world.sessions.queue_draft({"title": "Second", "body": "b"})

    result = run(world)

    filed = proposals(world.gh)
    assert [item["title"] for item in filed] == ["First", "Second"]
    assert len({item["parent"] for item in filed}) == 1
    assert result["report"] == filed[0]["parent"]
    assert len(issues_with(world.gh, "insights-report-")) == 1


def test_the_cli_prints_the_filed_proposal_as_json(world, monkeypatch, capsys):
    import types

    from orbi import cli_commands

    freeze_clock(monkeypatch, NOW)
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
    ]
    world.sessions.queue_draft({"title": "State the rule", "body": "body"})
    args = types.SimpleNamespace(repo=REPO, json=True, dry_run=False)

    assert cli_commands.command_insights(world.config, args, None) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["week"] == WEEK
    assert payload["report"] == proposals(world.gh)[0]["parent"]
    assert payload["proposals"][0]["title"] == "State the rule"
    assert set(payload) >= {
        "week", "report", "proposals", "counts", "deliveries", "session_dirs",
    }


def test_a_failed_grouping_files_nothing_and_records_it(world, monkeypatch,
                                                       caplog):
    install_judgment(
        monkeypatch, world.verdicts,
        grouping_error=GroupingSessionError("no answer"),
    )
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
    ]

    with caplog.at_level(logging.WARNING, logger="orbi.bootstrap"):
        result = run(world)

    assert result["report"] is None
    assert result["proposals"] == []
    assert result["groups"] == []
    assert proposals(world.gh) == []
    assert any(
        "insights_grouping_failed" in record.message
        for record in caplog.records
    )
