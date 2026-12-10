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
from pathlib import Path
from types import SimpleNamespace

import pytest

from fakes.draft import (
    install_sessions, judge_failing, judge_passing, judge_sequence,
    judge_unavailable, stop_repo_view,
)
from fakes.github import FakeGh
from fakes.insights import (
    BASE_TIME, REPO, commit_file, freeze_clock, git, init_repo,
    install_github, install_judgment, stamp,
)
from orbi import config as config_domain
from orbi import delivery_labels, draft_marker, insights, insights_proposal
from orbi.insights_grouping import GroupingSessionError

NOW = BASE_TIME + timedelta(days=20)
WEEK = "2026w04"
LAST_WEEK = "2026w03"


def config_for(repo, tmp_path, language="en"):
    return config_domain.RunnerConfig(
        repo_dir=repo, deploy_home=tmp_path, base_branch="main",
        source_repos=(REPO,), workspace_root=tmp_path,
        context_files=(), skills=(), message_language=language,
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


# The one later change that reworks every delivery of the fixture below.
SHARED_CHANGE = 611


def build_shared_change_repository(tmp_path, deliveries=3):
    """Deliveries reworked by the SAME later change (one PR, one event).

    Delivery `i` is PR `i01` closing Issue `i00`, and ONE later change
    (PR 611) reworks every delivery's file. The judge answers each delivery
    once for that change, so the grouping session sees one verdict per
    delivery and all of them name change 611 (Issue #2646).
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
        gh.add_issue(
            issue, title=f"Ticket {index}", body=f"Ticket body {index}",
        )
        verdicts[issue] = {"verdicts": [{
            "change": str(SHARED_CHANGE), "category": "spec_gap",
            "reason": f"Delivery {index} was reworked by change 611.",
            "root_cause": "edge_case",
            "ticket_quote": f"Ticket body {index}",
            "rule_suggestion": "State the rule of the class.",
        }]}
    # ONE commit touching every delivery's file, closed by ONE PR.
    for index in range(1, deliveries + 1):
        (repo / f"file{index}.txt").write_text(
            f"fixed-{index}\nd{index}-two\n", encoding="utf-8",
        )
    git(repo, "add", ".")
    git(repo, "commit", "-m", "shared fix",
        env=stamp(BASE_TIME + timedelta(days=6)))
    git(repo, "push", "--quiet", "origin", "main")
    gh.add_commit_pull_request(
        git(repo, "rev-parse", "HEAD"), SHARED_CHANGE,
        title="Cross-cutting fix", body="One fix for every delivery.",
    )
    # The change's own PR is not a delivery: its branch is no delivery
    # branch, so only the later-change reads see it.
    gh.add_pr(
        SHARED_CHANGE, head="labels/fix", state="MERGED",
        merged_at=(BASE_TIME + timedelta(days=6)).isoformat(),
        title="Cross-cutting fix", body="One fix for every delivery.",
    )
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
def one_change_world(monkeypatch, tmp_path):
    """The fixture where ONE later change reworked three deliveries."""
    repo, gh, verdicts = build_shared_change_repository(tmp_path)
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


def test_the_report_title_states_the_iso_week_as_dates():
    """Issue #2619: the design's dated title, no markdown, no week key."""
    assert insights_proposal.report_title("2026w50", "zh") == (
        "Orbi 交付复盘：12-07 至 12-13"
    )
    assert insights_proposal.report_title("2026w50", "en") == (
        "Orbi delivery review: Dec 7 – Dec 13"
    )


def test_the_report_title_keeps_a_year_crossing_week_as_its_own_dates():
    """2026w53 is Monday 2026-12-28 to Sunday 2027-01-03."""
    assert insights_proposal.week_key(
        datetime(2027, 1, 1, tzinfo=timezone.utc),
    ) == "2026w53"
    assert insights_proposal.report_title("2026w53", "zh") == (
        "Orbi 交付复盘：12-28 至 01-03"
    )
    assert insights_proposal.report_title("2026w53", "en") == (
        "Orbi delivery review: Dec 28 – Jan 3"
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
        {"id": "1:1", "pr": 1, "change": "1", "category": "spec_gap"},
        {"id": "1:2", "pr": 1, "change": "2", "category": "spec_gap"},
        {"id": "2:3", "pr": 2, "change": "3", "category": "delivery_defect"},
        {"id": "3:4", "pr": 3, "change": "4", "category": "spec_gap"},
        {"id": "4:5", "pr": 4, "change": "5", "category": "spec_gap"},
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


def _change_verdict(pr, change):
    """One proposal verdict of delivery `pr` reworked by later change `change`."""
    return {"id": f"{pr}:{change}", "pr": pr, "change": str(change),
            "category": "spec_gap"}


def _one_group(cause, *verdict_ids, covered_by=None):
    return {"cause": cause, "category": "spec_gap", "why": "w",
            "verdicts": list(verdict_ids), "covered_by": covered_by}


def test_a_group_of_one_change_across_deliveries_stays_a_single_occurrence():
    """Issue #2646 acceptance 1: one later change is ONE event.

    PR #2428 (#2608's dry run) was judged once per delivery it touched, so
    three verdicts of that ONE change looked like three deliveries and
    became a proposal. The engine counts the changes from the evidence
    too: one change is one occurrence, however many deliveries it spans.
    """
    verdicts = [
        _change_verdict(2202, 2428),
        _change_verdict(2292, 2428),
        _change_verdict(2390, 2428),
    ]
    decisions = insights_proposal.classify(
        [_one_group("labels", "2202:2428", "2292:2428", "2390:2428")],
        verdicts,
    )
    decision, = decisions
    assert decision["deliveries"] == [2202, 2292, 2390]
    assert decision["status"] == insights_proposal.STATUS_SINGLE
    assert insights_proposal.counted(decisions) == []


def test_a_group_counts_across_two_different_changes_of_two_deliveries():
    """Issue #2646 acceptance 2: two changes across two deliveries count."""
    verdicts = [
        _change_verdict(1, 9),
        _change_verdict(2, 8),
        _change_verdict(3, 9),
    ]
    decisions = insights_proposal.classify(
        [_one_group("c", "1:9", "2:8", "3:9")], verdicts,
    )
    decision, = decisions
    assert decision["status"] == insights_proposal.STATUS_COUNTED
    assert insights_proposal.counted(decisions) == [decision]


def test_two_changes_of_one_delivery_stay_a_single_occurrence():
    """Issue #2646 acceptance 3: two changes of ONE delivery is one event."""
    verdicts = [_change_verdict(1, 8), _change_verdict(1, 9)]
    decision, = insights_proposal.classify(
        [_one_group("c", "1:8", "1:9")], verdicts,
    )
    assert decision["deliveries"] == [1]
    assert decision["status"] == insights_proposal.STATUS_SINGLE


def test_a_covered_group_stays_covered_whatever_its_changes():
    """Issue #2646 acceptance 4: covered wins over the counting rule."""
    verdicts = [
        _change_verdict(1, 9), _change_verdict(2, 9), _change_verdict(3, 9),
    ]
    decision, = insights_proposal.classify(
        [_one_group("c", "1:9", "2:9", "3:9", covered_by=900)], verdicts,
    )
    assert decision["status"] == insights_proposal.STATUS_COVERED
    assert decision["covered_by"] == 900
    assert insights_proposal.counted([decision]) == []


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
    assert "## 写需求" in request


def test_the_section_is_named_in_the_repository_language():
    """Issue #2621: the section follows the repository's message language."""
    decision = {
        "category": "spec_gap", "why": "一张工单。", "deliveries": [1],
        "verdicts": [{
            "delivery": "https://github.com/o/r/pull/1",
            "url": "https://github.com/o/r/pull/11", "reason": "first",
            "rule_suggestion": "Rule one.",
        }],
    }
    for category, zh_section, en_section in (
        ("spec_gap", "## 写需求", "## Writing requirements"),
        ("delivery_defect", "## 交付规则", "## Delivery rules"),
    ):
        item = dict(decision, category=category)
        zh = insights_proposal.proposal_request(item, language_code="zh")
        assert zh.count(zh_section) == 2
        assert en_section not in zh
        en = insights_proposal.proposal_request(item, language_code="en")
        assert en.count(en_section) == 2
        assert zh_section not in en


def test_the_request_asks_for_the_rule_of_the_cause_not_of_one_option():
    """Issue #2621: the rule covers the next ticket of the same kind.

    The #422/#448 evidence names one option (`--days`) in every suggestion;
    the request must ask for the rule at the level of the recurring cause,
    with the concrete names kept in the evidence section of the Issue.
    """
    decision = {
        "category": "spec_gap",
        "why": "两张工单都只写了 --days 的正常行为。",
        "deliveries": [422, 448],
        "verdicts": [
            {"delivery": "https://github.com/o/r/pull/422",
             "url": "https://github.com/o/r/pull/423",
             "reason": "窗口为空时没有报错。",
             "rule_suggestion": "工单必须写明 --days 的非法取值。"},
            {"delivery": "https://github.com/o/r/pull/448",
             "url": "https://github.com/o/r/pull/454",
             "reason": "非整数 N 没有校验。",
             "rule_suggestion": "工单必须写明 --days 的非法取值。"},
        ],
    }
    request = insights_proposal.proposal_request(decision, language_code="zh")
    assert (
        "rule at the level of the recurring cause, not of one occurrence"
        in request
    )
    assert 'class of input or situation this cause belongs to' in request
    assert "No single option, file or command name" in request
    assert "evidence section" in request
    # The per-delivery suggestions are still handed over, as each delivery's
    # own occurrence, not as the rule to write.
    assert request.count("工单必须写明 --days 的非法取值。") == 1
    assert "for its own occurrence" in request


# --- the recorded draft of one real cause (Issue #2621) -----------------

RECORDED_DRAFT = (
    Path(__file__).resolve().parent / "fixtures" / "insights"
    / "proposal-422-448.zh.json"
)
# The concrete names of the #422/#448 evidence: they belong in that Issue's
# evidence section, never in the rule it proposes.
SPECIFIC_NAMES = ("--days", "--until", "--since", "--top")


def recorded_draft() -> dict:
    """The real model answer recorded for the #422/#448 cause.

    ONE Pi run of the request `proposal_request` builds for that cause
    (message language `zh`, deepseek-flash, 2026-12-08), so the fixture is
    the raw drafting answer, not a hand-written title: the two deliveries
    (#422 -> Issue #390, #448 -> Issue #442) are real, and so are their
    reworking commits.
    """
    return json.loads(RECORDED_DRAFT.read_text(encoding="utf-8"))


def test_the_recorded_draft_proposes_the_rule_of_the_class():
    """Issue #2621 acceptance 1: no single option name in the rule.

    The request names `--days` only in the per-delivery suggestions and the
    evidence, and the model's own draft keeps it there: the title and the
    statement of the rule talk about a class of input, so the next ticket
    about `--top` or `--since` is covered by the same rule.
    """
    draft_in = recorded_draft()
    issue, = draft_in["issues"]
    assert not any(name in issue["title"] for name in SPECIFIC_NAMES)
    assert "一类输入" in issue["title"]
    statement = issue["body"].split("## 验收条件")[0]
    # The rule states the class of input: invalid values and contradictory
    # combinations, for any option, file or command.
    assert "按**类别**表述的规则" in statement
    assert "非法取值" in statement and "互相矛盾的取值组合" in statement
    assert not any(name in statement for name in SPECIFIC_NAMES)
    evidence = issue["body"].split("## 具体证据")[1]
    for delivery in ("pull/422", "pull/448"):
        assert f"https://github.com/xqliu/orbi-e2e-2609260042/{delivery}" in \
            evidence


def test_the_recorded_draft_files_a_proposal_titled_by_the_general_rule(world):
    """Issue #2621 acceptance 2: the filing path keeps that title.

    The recorded answer goes through the real filing path -- the week's
    report, the drafting round, the check and `file_proposal` -- and the
    Issue it files is the rule of the class, with both deliveries in its
    evidence section and the repository's own `## 写需求` section name.
    """
    draft_in = recorded_draft()
    world.grouping["groups"] = [
        counted_group("days", "101:111", "201:211", why=
                      "两张工单都只描述 --days 的正常行为。"),
    ]
    world.sessions.queue(draft_in)

    insights.run_insights(
        config_for(world.repo, world.tmp_path, language="zh"),
        repo=REPO, now=NOW,
    )

    filed = proposals(world.gh)
    assert len(filed) == 1
    proposal = filed[0]
    assert proposal["title"] == draft_in["issues"][0]["title"]
    assert not any(name in proposal["title"] for name in SPECIFIC_NAMES)
    body = proposal["body"]
    assert "## 写需求" in body
    evidence = body.split("## 具体证据")[1]
    for delivery in ("pull/422", "pull/448"):
        assert f"https://github.com/xqliu/orbi-e2e-2609260042/{delivery}" in \
            evidence
    report = the_report(world.gh)
    assert f"→ #{proposal['number']}" in report["body"]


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


# What the report must never show: the judge's raw category keys, the
# internal week key, the pre-#2619 vocabulary and markdown emphasis.
RAW_KEYS = (
    "spec_gap", "delivery_defect", "evolution", "| unclear |",
    # The name #2655 merged into `evolution`; a reader never sees it.
    "requirement_change",
    "2026w50", "派发标签", "Milestone", "**",
    # The pre-#2626 category wording, superseded by the words the Cloud
    # insights card and the weekly email use (#4225, #4229 in orbi-cloud).
    "票面漏写或写错", "交付本身做错", "需求变了或正常演进", "证据不足",
)


def fixture_report(language_code):
    """The design's fixture: 2026w50, one recurring cause, one occurrence."""
    why = ("票面没有写清内容的边界。" if language_code == "zh"
           else "The ticket did not state the content boundary.")
    return insights_proposal.report_body(
        deliveries=12, reworked=4,
        counts={"spec_gap": 3, "delivery_defect": 0,
                "evolution": 51, "unclear": 0},
        decisions=[
            _decision(insights_proposal.STATUS_FILED, cause="spec_gap",
                      verdicts=[_verdict(422, 511), _verdict(448, 533)],
                      deliveries=[422, 448], issue=571, why=why),
            _decision(insights_proposal.STATUS_SINGLE, cause=None,
                      verdicts=[_verdict(333, 344)], deliveries=[333],
                      why=None),
        ],
        last_week=[], label="ai-ready", language_code=language_code,
    )


def test_the_report_body_reads_like_the_design_in_zh():
    body = fixture_report("zh")
    intro = body.split("\n\n")[0]
    assert "ai-ready" in intro
    assert "12 个交付" in intro and "4 个在之后" in intro
    assert "反复出现且已有提案的原因：1 个" in intro
    assert "| 原因类别 | 次数 |" in body
    assert "| 需求没写清 | 3 |" in body
    assert "| Orbi 没做对 | 0 |" in body
    assert "| 正常调整（需求变了或顺手重构） | 51 |" in body
    assert "| 看不出原因 | 0 |" in body
    assert "## 反复出现的原因" in body
    assert "### 1. 票面没有写清内容的边界。（2 次）→ #571" in body
    assert "https://github.com/o/r/pull/422" in body
    assert "## 只出现一次的" in body
    assert "<details>" in body and "</details>" in body
    assert "reason 344" in body
    for raw in RAW_KEYS:
        assert raw not in body


def test_the_report_body_reads_like_the_design_in_en():
    body = fixture_report("en")
    intro = body.split("\n\n")[0]
    assert "ai-ready" in intro
    assert "12 deliveries" in intro and "4 of them" in intro
    assert "Causes that recurred and already have a proposal: 1" in intro
    assert "| Cause category | Count |" in body
    assert "| The requirement was not clear enough | 3 |" in body
    assert "| Orbi did not do it right | 0 |" in body
    assert (
        "| Normal adjustment (the requirement changed, or the code was "
        "tidied up along the way) | 51 |"
    ) in body
    assert "| The cause is unclear | 0 |" in body
    assert "## Recurring causes" in body
    assert (
        "### 1. The ticket did not state the content boundary. "
        "(2×) → #571"
    ) in body
    assert "## Single occurrences" in body
    assert "<details>" in body and "</details>" in body
    for raw in RAW_KEYS:
        assert raw not in body


def test_a_covered_cause_links_the_proposal_it_is_covered_by():
    body = insights_proposal.report_body(
        deliveries=3, reworked=2, counts={"spec_gap": 1},
        decisions=[_decision(insights_proposal.STATUS_COVERED, cause="c",
                             verdicts=[_verdict(5, 55)], deliveries=[5, 6],
                             covered_by=9, why="Covered cause.")],
        last_week=[{"number": 40, "title": "Older", "state": "CLOSED"}],
        label="ai-ready", language_code="en",
    )
    assert "### 1. Covered cause. (1×) → #9" in body
    assert "reason 55" in body
    assert "- #40 Older: CLOSED" in body


def test_a_cause_covered_by_an_earlier_weeks_proposal_names_no_location():
    """The intro counts the causes and links them, never places them.

    A grouping answer may cover a cause with a proposal filed under an
    EARLIER week's report (it is chosen from the 4-week window), so the
    first paragraph must not say the proposals sit under this Issue.
    """
    decisions = [
        _decision(insights_proposal.STATUS_COVERED, cause="c",
                  verdicts=[_verdict(5, 55), _verdict(6, 66)],
                  deliveries=[5, 6], covered_by=900, why="Covered cause."),
    ]
    for language_code in ("en", "zh"):
        body = insights_proposal.report_body(
            deliveries=3, reworked=2, counts={"spec_gap": 1},
            decisions=decisions, last_week=[], label="ai-ready",
            language_code=language_code,
        )
        assert "under this Issue" not in body
        assert "本 Issue 之下" not in body
        assert "→ #900" in body
    intro = insights_proposal.report_body(
        deliveries=3, reworked=2, counts={"spec_gap": 1},
        decisions=decisions, last_week=[], label="ai-ready",
        language_code="en",
    ).split("\n\n")[0]
    assert "Causes that recurred and already have a proposal:" in intro


def test_a_given_up_cause_states_the_reason_in_words():
    body = insights_proposal.report_body(
        deliveries=3, reworked=2, counts={"spec_gap": 1},
        decisions=[_decision(insights_proposal.STATUS_GIVEN_UP, cause="c",
                             verdicts=[_verdict(5, 55), _verdict(6, 66)],
                             deliveries=[5, 6],
                             reason="check_not_passed", why="Gave up.")],
        last_week=[], label="ai-ready", language_code="en",
    )
    assert "### 1. Gave up. (2×)" in body
    assert "check_not_passed" not in body
    assert "did not pass its check" in body
    weekly = insights_proposal.report_body(
        deliveries=3, reworked=2, counts={"spec_gap": 1},
        decisions=[_decision(insights_proposal.STATUS_GIVEN_UP, cause="c",
                             verdicts=[_verdict(5, 55)], deliveries=[5, 6],
                             reason="weekly_limit", why="Gave up.")],
        last_week=[], label="ai-ready", language_code="en",
    )
    assert "weekly_limit" not in weekly
    assert "weekly proposal limit is reached" in weekly
    session = insights_proposal.report_body(
        deliveries=3, reworked=2, counts={"spec_gap": 1},
        decisions=[_decision(insights_proposal.STATUS_GIVEN_UP, cause="c",
                             verdicts=[_verdict(5, 55)], deliveries=[5, 6],
                             reason="drafted_2_issues", why="Gave up.")],
        last_week=[], label="ai-ready", language_code="en",
    )
    assert "drafted_2_issues" not in session
    assert "the drafting session produced no usable proposal" in session


def test_an_empty_report_states_none_in_every_section():
    body = insights_proposal.report_body(
        deliveries=0, reworked=0, counts={"spec_gap": 0}, decisions=[],
        last_week=[], label="ai-ready", language_code="zh",
    )
    assert body.count("- 无") == 3
    assert "<details>" not in body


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
    # The design's shape (#2619): the cause heading links its proposal, the
    # categories are words, and no raw key reaches the reader.
    assert "- #900 Earlier proposal: OPEN" in body
    assert f"→ #{proposal['number']}" in body
    assert "→ #900" in body
    assert "| The requirement was not clear enough |" in body
    assert "spec_gap" not in body
    assert "ai-ready" in body.split("\n\n")[0]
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


def test_one_change_across_three_deliveries_is_a_single_occurrence(
    one_change_world,
):
    """Issue #2646 acceptance 1, end to end: no proposal for one event.

    PR 611 is ONE cross-cutting change; the judge answered each of the
    three deliveries it touched, so the grouping session receives three
    verdicts that all name change 611. Counting deliveries alone files a
    proposal here. The report a maintainer opens lists the group as a
    single occurrence instead, with its three delivery -> change lines.
    """
    world = one_change_world
    marked_issue(world.gh, 900, insights_proposal.report_key(WEEK),
                 title="Orbi insights report for the week")
    world.grouping["groups"] = [
        counted_group("labels", "101:611", "201:611", "301:611"),
    ]

    result = insights.run_insights(world.config, repo=REPO, now=NOW)

    assert proposals(world.gh) == []
    assert result["proposals"] == []
    # No drafting round was started for the single occurrence.
    assert world.sessions.calls == []
    decision, = result["groups"]
    assert decision["deliveries"] == [101, 201, 301]
    assert decision["status"] == insights_proposal.STATUS_SINGLE
    body = world.gh.issues[900]["body"]
    recurring, singles = body.split("## Single occurrences")
    # The recurring section states, in the existing words, that there is
    # none -- the report wording for a single occurrence is unchanged.
    assert "- none" in recurring
    assert "→ #" not in recurring
    for delivery in (101, 201, 301):
        assert f"https://github.com/{REPO}/pull/{delivery}" in singles
    assert f"https://github.com/{REPO}/pull/{SHARED_CHANGE}" in singles
    assert result["counts"]["spec_gap"] == 3


def test_the_filed_report_issue_reads_like_the_design(world):
    """Issue #2619, the real path: the report a maintainer opens.

    The weekly timer runs `orbi insights`; the report Issue it files must
    carry the design's dated title and a body with no internal vocabulary.
    """
    world.grouping["groups"] = [
        counted_group("alpha", "101:111", "201:211"),
    ]
    world.sessions.queue_draft({"title": "State the rule", "body": "B"})

    insights.run_insights(
        config_for(world.repo, world.tmp_path, language="zh"),
        repo=REPO, now=NOW,
    )

    report = the_report(world.gh)
    assert report["title"] == "Orbi 交付复盘：01-19 至 01-25"
    body = report["body"]
    intro = body.split("\n\n")[0]
    assert "ai-ready" in intro
    assert "| 原因类别 | 次数 |" in body
    assert f"→ #{proposals(world.gh)[0]['number']}" in body
    # The drafting marker is the ONE machine line (it is how the report is
    # recognised); the prose around it carries no internal vocabulary.
    prose = "\n".join(
        line for line in body.splitlines() if not line.startswith("<!--")
    )
    for raw in RAW_KEYS + ("2026w04", "unclear"):
        assert raw not in prose
    mark = draft_marker.parse_draft_marker(body)
    assert mark.key == insights_proposal.report_key(WEEK)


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
    assert "no proposal: the drafted proposal did not pass its check" in body
    assert "check_not_passed" not in body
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
    # The body is the week's report for THIS run's causes: the cause filed
    # now is linked from its heading, and every earlier proposal stays a
    # native sub-issue of the report (where GitHub lists the children).
    body = world.gh.issues[report["number"]]["body"]
    assert f"→ #{filed[1]['number']}" in body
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
    # The report's first paragraph names the same label, so a maintainer
    # reading it adds the one that actually queues the proposal (#2619).
    report_body = world.gh.issues[the_report(world.gh)["number"]]["body"]
    assert "`merge-me`" in report_body.split("\n\n")[0]
    assert "ai-ready" not in report_body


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
