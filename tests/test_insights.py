"""`orbi insights`: delivery discovery, judging, cache and output (Issue #2603).

The rework decision is a real git-repository test in
`test_insights_diff.py`. These tests exercise the command layer with the
two recorded real answers (2026-12-06) as tool-call fixtures.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from datetime import timedelta

from fakes.github import FakeGh, command_is
from fakes.insights import (
    BASE_TIME, REPO, clone, closing_reference, commit_file, delivery_pr,
    freeze_clock, git, init_repo, install_gh, install_github,
    install_judgment, remote_path,
)
from orbi import config as config_domain
from orbi import insights, insights_cache, insights_proposal
from orbi.runner import run_command

NOW = BASE_TIME + timedelta(days=20)

ISSUE_1671 = {
    "number": 1660, "title": "Keep the first N entries after validation",
    "body": (
        "After the existing validation, keep the first N entries and "
        "report the rest."
    ),
    "url": f"https://github.com/{REPO}/issues/1660",
}
ISSUE_2423 = {
    "number": 2422, "title": "Absorb the base before re-review",
    "body": (
        "Absorb the base when GitHub checks are red, then re-review the "
        "same head."
    ),
    "url": f"https://github.com/{REPO}/issues/2422",
}


def fixture_repo(tmp_path):
    """Two Orbi deliveries with the recorded later changes on main."""
    repo = init_repo(tmp_path / "repo")
    commit_file(repo, "one.txt", "v1\n", "base", BASE_TIME)
    commit_file(repo, "two.txt", "v1\n", "base two", BASE_TIME)
    d1671 = commit_file(
        repo, "one.txt", "delivery-a\ndelivery-b\n", "delivery 1671",
        BASE_TIME + timedelta(days=1),
    )
    c1862 = commit_file(
        repo, "one.txt", "refactor-a\ndelivery-b\n", "refactor",
        BASE_TIME + timedelta(days=2),
    )
    c1688 = commit_file(
        repo, "one.txt", "refactor-a\nfix-b\n", "fix",
        BASE_TIME + timedelta(days=3),
    )
    d2423 = commit_file(
        repo, "two.txt", "delivery-a\ndelivery-b\ndelivery-c\ndelivery-d\n",
        "delivery 2423", BASE_TIME + timedelta(days=4),
    )
    c2401 = commit_file(
        repo, "two.txt",
        "consolidated\ndelivery-b\ndelivery-c\ndelivery-d\n",
        "consolidate", BASE_TIME + timedelta(days=5),
    )
    c2480 = commit_file(
        repo, "two.txt",
        "consolidated\nno-ci base\ndelivery-c\ndelivery-d\n",
        "base without ci", BASE_TIME + timedelta(days=6),
    )
    c2442 = commit_file(
        repo, "two.txt",
        "consolidated\nno-ci base\nrefactor 2442\ndelivery-d\n",
        "refactor", BASE_TIME + timedelta(days=7),
    )
    c2426 = commit_file(
        repo, "two.txt",
        "consolidated\nno-ci base\nrefactor 2442\nrefactor 2426\n",
        "refactor", BASE_TIME + timedelta(days=8),
    )
    pull_requests = [
        delivery_pr(1671, 1660, d1671, BASE_TIME + timedelta(days=1)),
        delivery_pr(2423, 2422, d2423, BASE_TIME + timedelta(days=4)),
    ]
    commit_prs = {}
    for sha, number, title in (
        (c1862, 1862, "Move the code"),
        (c1688, 1688, "Keep the first entries"),
        (c2401, 2401, "Consolidate the review path"),
        (c2480, 2480, "Re-review without CI"),
        (c2442, 2442, "Refactor the gate"),
        (c2426, 2426, "Refactor the review loop"),
    ):
        commit_prs[sha] = [{
            "number": number, "title": title,
            "body": f"Pull request body for #{number}",
            "merged_at": NOW.isoformat(),
        }]
    return repo, pull_requests, commit_prs


def config_for(repo, tmp_path):
    return config_domain.RunnerConfig(
        repo_dir=repo, deploy_home=tmp_path, base_branch="main",
        source_repos=(REPO,), workspace_root=tmp_path,
        context_files=(), skills=(),
    )


FIXTURE_ANSWERS = {
    1660: {"verdicts": [
        {
            "change": "1862", "category": "evolution",
            "reason": "A pure refactor moved the code.",
        },
        {
            "change": "1688", "category": "spec_gap",
            "reason": "One invalid surplus entry failed the whole run.",
            "root_cause": "ticket_wrong",
            "ticket_quote": (
                "After the existing validation, keep the first N entries."
            ),
            "rule_suggestion": (
                "State the order of the filter/truncation step and the "
                "validation step, and add an acceptance case where a "
                "dropped entry is invalid."
            ),
        },
    ]},
    2422: {"verdicts": [
        {
            "change": "2401", "category": "evolution",
            "reason": "A consolidation of the review path.",
        },
        {
            "change": "2480", "category": "spec_gap",
            "reason": "A repository without CI kept re-reviewing the same head.",
            "root_cause": "edge_case",
            "ticket_quote": (
                "Absorb the base when GitHub checks are red."
            ),
            "rule_suggestion": (
                "State what happens when the external trigger signal is "
                "absent and give that case its own acceptance item."
            ),
        },
        {
            "change": "2442", "category": "evolution",
            "reason": "An ordinary improvement.",
        },
        {
            "change": "2426", "category": "evolution",
            "reason": "An ordinary improvement.",
        },
    ]},
}


def install_fixture(monkeypatch, tmp_path, *, answers=None, calls=None,
                    error=None):
    repo, pull_requests, commit_prs = fixture_repo(tmp_path)
    fake = install_gh(
        monkeypatch, pull_requests=pull_requests,
        issues={1660: ISSUE_1671, 2422: ISSUE_2423},
        commit_prs=commit_prs,
    )
    install_judgment(
        monkeypatch, answers if answers is not None else FIXTURE_ANSWERS,
        calls=calls, error=error,
    )
    return repo, fake, config_for(repo, tmp_path)


def test_delivery_age_window():
    def pr(number, merged_at):
        return delivery_pr(number, number, "a" * 40, merged_at)

    now = BASE_TIME + timedelta(days=30)
    deliveries = insights.select_deliveries([
        pr(1, now - timedelta(days=13, hours=23)),
        pr(2, now - timedelta(days=14)),
        pr(3, now - timedelta(days=28)),
        pr(4, now - timedelta(days=28, seconds=1)),
    ], REPO, now)
    assert [item.number for item in deliveries] == [3, 2]


def test_the_recorded_answers_reach_the_output_and_counts_add_up(
        monkeypatch, tmp_path):
    repo, fake, config = install_fixture(monkeypatch, tmp_path)
    calls = []
    # Reinstall the judgment with a call log; keeping the same source return
    # means the fake gh and git are still in place.
    install_judgment(monkeypatch, FIXTURE_ANSWERS, calls=calls)

    result = insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)

    by_pr = {item["pr"]: item for item in result["deliveries"]}
    assert by_pr[1671]["reworked"] is True
    assert by_pr[2423]["reworked"] is True
    changes = {change["change"]: change for change in by_pr[1671]["changes"]}
    assert changes["1862"]["category"] == "evolution"
    assert changes["1688"]["category"] == "spec_gap"
    assert "keep the first N entries" in changes["1688"]["ticket_quote"]
    assert changes["1688"]["rule_suggestion"]
    changes = {change["change"]: change for change in by_pr[2423]["changes"]}
    assert changes["2480"]["category"] == "spec_gap"
    assert changes["2401"]["category"] == "evolution"
    assert changes["2442"]["category"] == "evolution"
    assert changes["2426"]["category"] == "evolution"
    assert result["counts"] == {
        "spec_gap": 2, "delivery_defect": 0, "evolution": 4, "unclear": 0,
    }
    assert sum(result["counts"].values()) == 6
    assert len(calls) == 2


def test_the_evidence_carries_the_issue_and_the_rework_diff(
        monkeypatch, tmp_path):
    calls = []
    repo, fake, config = install_fixture(monkeypatch, tmp_path)
    install_judgment(monkeypatch, FIXTURE_ANSWERS, calls=calls)

    insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)

    evidence = calls[0][3]["context"]
    assert "Keep the first N entries after validation" in evidence
    assert "# Later change 1862" in evidence or "# Later change 1688" in evidence
    assert "one.txt" in evidence
    assert "-delivery" in evidence or "+fix" in evidence
    # The session is the review role's, keeps its directory, and loads only
    # the shipped tool.
    assert calls[0][3]["role"] == "review"
    assert calls[0][3]["session_dir"].is_dir()
    assert calls[0][3]["extension"].name == "insights_verdict.ts"


def test_the_evidence_carries_the_issue_the_later_change_was_made_for(
        monkeypatch, tmp_path):
    """Acceptance of Issue #2649: PR text AND the later change's Issue."""
    repo, pr, commit_prs, config = _small_repo(tmp_path)
    install_gh(
        monkeypatch, pull_requests=[pr], issues={
            10: {
                "number": 10, "title": "Ticket", "body": "Do the thing.",
                "url": f"https://github.com/{REPO}/issues/10",
            },
            12: {
                "number": 12, "title": "Write every label once",
                "body": "One entry point writes every delivery label.",
            },
        },
        commit_prs=commit_prs,
        pr_views={11: {"closingIssuesReferences": [closing_reference(12)]}},
    )
    calls = []
    install_judgment(monkeypatch, {10: {"verdicts": [{
        "change": "11", "category": "evolution",
        "reason": "An ordinary improvement.",
    }]}}, calls=calls)

    result = insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)

    assert result["deliveries"][0]["judgment"] == "judged"
    evidence = calls[0][3]["context"]
    assert "# Later change 11" in evidence
    assert "Pull request #11: Later change" in evidence
    assert "Issue #12: Write every label once" in evidence
    assert "One entry point writes every delivery label." in evidence


def test_an_unreadable_later_change_issue_still_judges_the_delivery(
        monkeypatch, tmp_path):
    repo, pr, commit_prs, config = _small_repo(tmp_path)
    install_gh(
        monkeypatch, pull_requests=[pr],
        issues={10: {
            "number": 10, "title": "Ticket", "body": "Do the thing.",
            "url": f"https://github.com/{REPO}/issues/10",
        }},
        commit_prs=commit_prs,
        # The later change PR read fails: no pr_views answer.
    )
    calls = []
    install_judgment(monkeypatch, {10: {"verdicts": [{
        "change": "11", "category": "evolution",
        "reason": "An ordinary improvement.",
    }]}}, calls=calls)

    result = insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)

    assert result["deliveries"][0]["judgment"] == "judged"
    evidence = calls[0][3]["context"]
    assert "Pull request #11: Later change" in evidence


def test_a_foreign_closing_reference_keeps_the_pr_evidence(
        monkeypatch, tmp_path, capsys, caplog):
    """Issue #2697: a foreign closing reference never pulls a colliding
    local Issue into the judge evidence."""
    import types
    from orbi import cli_commands

    repo, pr, commit_prs, config = _repo_with_distinct_delivery_issue(tmp_path)
    later = next(iter(commit_prs))
    commit_prs[later] = [{
        "number": 42, "title": "Import textures",
        "body": "Fixes demo/ideas#7 ... Built by Orbi from Issue #42",
    }]
    fake = install_gh(
        monkeypatch, pull_requests=[pr],
        issues={
            7: {"number": 7,
                "title": "Create separate debug info files by default",
                "body": "Debugger files."},
            13: {"number": 13, "title": "Delivery ticket",
                 "body": "The original requirement.",
                 "url": f"https://github.com/{REPO}/issues/13"},
        },
        commit_prs=commit_prs,
        pr_views={42: {"closingIssuesReferences": [
            closing_reference(7, "demo/ideas"),
        ]}},
    )
    freeze_clock(monkeypatch, NOW)
    calls = []
    install_judgment(monkeypatch, {13: {"verdicts": [{
        "change": "42", "category": "evolution",
        "reason": "An ordinary improvement.",
    }]}}, calls=calls)
    args = types.SimpleNamespace(repo=REPO, json=True, dry_run=True)

    with caplog.at_level(logging.WARNING, logger="orbi.bootstrap"):
        assert cli_commands.command_insights(config, args, None) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["deliveries"][0]["changes"][0]["change"] == "42"
    evidence = calls[0][3]["context"]
    assert "Issue #13: Delivery ticket" in evidence
    assert "Pull request #42: Import textures" in evidence
    assert "Fixes demo/ideas#7 ... Built by Orbi from Issue #42" in evidence
    assert "-delivery" in evidence and "+changed" in evidence
    assert "Create separate debug info files by default" not in evidence
    assert "Debugger files." not in evidence
    assert any(
        command_is(command, "gh", "issue", "view", "13")
        for command in fake.commands
    )
    assert not [
        command for command in fake.commands
        if command_is(command, "gh", "issue", "view", "7")
    ]
    assert not any(
        "insights_change_issue_unreadable" in record.message
        for record in caplog.records
    )


def test_a_foreign_reference_before_a_local_one_keeps_both_local_issues(
        monkeypatch, tmp_path, capsys):
    """Issue #2697: the shared selection checks the original delivery and
    the later change, and a leading foreign reference hides neither."""
    import types
    from orbi import cli_commands

    repo, pr, commit_prs, config = _repo_with_distinct_delivery_issue(tmp_path)
    foreign = closing_reference(7, "demo/ideas")
    pr["closingIssuesReferences"] = [foreign, closing_reference(13)]
    later = next(iter(commit_prs))
    commit_prs[later] = [{
        "number": 11, "title": "Later change", "body": "Fixes #14",
    }]
    fake = install_gh(
        monkeypatch, pull_requests=[pr],
        issues={
            7: {"number": 7, "title": "Colliding local item",
                "body": "Wrong item."},
            13: {"number": 13, "title": "Original delivery ticket",
                 "body": "The original requirement.",
                 "url": f"https://github.com/{REPO}/issues/13"},
            14: {"number": 14, "title": "Local motivating issue",
                 "body": "The local reason."},
        },
        commit_prs=commit_prs,
        pr_views={11: {"closingIssuesReferences": [
            foreign, closing_reference(14),
        ]}},
    )
    freeze_clock(monkeypatch, NOW)
    calls = []
    install_judgment(monkeypatch, {13: {"verdicts": [{
        "change": "11", "category": "evolution",
        "reason": "An ordinary improvement.",
    }]}}, calls=calls)
    args = types.SimpleNamespace(repo=REPO, json=True, dry_run=True)

    assert cli_commands.command_insights(config, args, None) == 0
    capsys.readouterr()

    assert insights.delivery_from_pr(pr, REPO).issue_number == 13
    assert insights._closing_issue({
        "number": 11,
        "closingIssuesReferences": [foreign, closing_reference(14)],
    }, REPO) == 14
    evidence = calls[0][3]["context"]
    assert "Issue #13: Original delivery ticket" in evidence
    assert "The original requirement." in evidence
    assert "Issue #14: Local motivating issue" in evidence
    assert "The local reason." in evidence
    assert "Colliding local item" not in evidence
    assert "Wrong item." not in evidence
    assert any(
        command_is(command, "gh", "issue", "view", "13")
        for command in fake.commands
    )
    assert any(
        command_is(command, "gh", "issue", "view", "14")
        for command in fake.commands
    )
    assert not [
        command for command in fake.commands
        if command_is(command, "gh", "issue", "view", "7")
    ]


def test_a_failed_local_later_change_issue_read_keeps_the_pr_evidence(
        monkeypatch, tmp_path, capsys, caplog):
    """Issue #2697: a verified local Issue read failure is a warning, and
    the PR description and diff still reach the judge."""
    import types
    from orbi import cli_commands

    repo, pr, commit_prs, config = _repo_with_distinct_delivery_issue(tmp_path)
    later = next(iter(commit_prs))
    commit_prs[later] = [{
        "number": 11, "title": "Later change",
        "body": "Pull request body for #11",
    }]
    fake = install_gh(
        monkeypatch, pull_requests=[pr],
        issues={13: {
            "number": 13, "title": "Delivery ticket",
            "body": "The original requirement.",
            "url": f"https://github.com/{REPO}/issues/13",
        }},
        commit_prs=commit_prs,
        pr_views={11: {"closingIssuesReferences": [closing_reference(12)]}},
    )
    freeze_clock(monkeypatch, NOW)
    calls = []
    install_judgment(monkeypatch, {13: {"verdicts": [{
        "change": "11", "category": "evolution",
        "reason": "An ordinary improvement.",
    }]}}, calls=calls)
    args = types.SimpleNamespace(repo=REPO, json=True, dry_run=True)

    with caplog.at_level(logging.WARNING, logger="orbi.bootstrap"):
        assert cli_commands.command_insights(config, args, None) == 0
    capsys.readouterr()

    evidence = calls[0][3]["context"]
    assert "Pull request #11: Later change" in evidence
    assert "Pull request body for #11" in evidence
    assert "-delivery" in evidence and "+changed" in evidence
    assert "Issue #12" not in evidence
    assert any(
        command_is(command, "gh", "issue", "view", "12")
        for command in fake.commands
    )
    warnings = [
        record.getMessage() for record in caplog.records
        if "insights_change_issue_unreadable" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert f"repo={REPO}" in warnings[0]
    assert "pr=11" in warnings[0]


def test_a_second_run_does_not_start_a_session(monkeypatch, tmp_path):
    calls = []
    repo, fake, config = install_fixture(monkeypatch, tmp_path)
    install_judgment(monkeypatch, FIXTURE_ANSWERS, calls=calls)

    insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)
    assert len(calls) == 2
    insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)
    assert len(calls) == 2


def _small_repo(tmp_path):
    repo = init_repo(tmp_path / "small")
    commit_file(repo, "a.txt", "v1\n", "base", BASE_TIME)
    delivery = commit_file(
        repo, "a.txt", "delivery\n", "delivery",
        BASE_TIME + timedelta(days=1),
    )
    later = commit_file(
        repo, "a.txt", "changed\n", "later",
        BASE_TIME + timedelta(days=2),
    )
    pr = delivery_pr(10, 10, delivery, BASE_TIME + timedelta(days=1))
    return repo, pr, {later: [{
        "number": 11, "title": "Later change", "body": "body",
    }]}, config_for(repo, tmp_path)


def _repo_with_distinct_delivery_issue(tmp_path):
    """A delivery PR whose Issue number differs from its PR number.

    `delivery_issue` answers a PR from its own text only when the closing
    Issue number equals the PR number, so a distinct number makes the
    local Issue read observable.
    """
    repo, pr, commit_prs, config = _small_repo(tmp_path)
    delivery = pr["mergeCommit"]["oid"]
    pr = delivery_pr(10, 13, delivery, BASE_TIME + timedelta(days=1))
    return repo, pr, commit_prs, config


def test_failures_are_retried_then_recorded_as_unclear(monkeypatch, tmp_path):
    repo, pr, commit_prs, config = _small_repo(tmp_path)
    install_gh(
        monkeypatch, pull_requests=[pr], issues={10: {
            "number": 10, "title": "Ticket", "body": "Do the thing.",
            "url": f"https://github.com/{REPO}/issues/10",
        }}, commit_prs=commit_prs,
    )
    calls = []
    install_judgment(monkeypatch, {}, calls=calls)

    first = insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)
    assert calls and len(calls) == 1
    assert first["deliveries"][0]["judgment"] == "failed"
    assert first["deliveries"][0]["changes"][0]["category"] is None
    cached = insights_cache.load(
        insights_cache.cache_path(config.deploy_home, REPO),
    )
    assert cached["deliveries"]["10"]["failures"] == 1

    insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)
    assert len(calls) == 2
    third = insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)
    assert len(calls) == 3
    cached = insights_cache.load(
        insights_cache.cache_path(config.deploy_home, REPO),
    )
    assert cached["deliveries"]["10"]["status"] == "unclear"
    assert cached["deliveries"]["10"]["failures"] == 3
    assert third["deliveries"][0]["changes"][0]["category"] == "unclear"
    assert third["counts"]["unclear"] == 1

    insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)
    assert len(calls) == 3


def test_a_verdict_cached_before_2655_is_normal_adjustment(
        monkeypatch, tmp_path):
    """Issue #2655 acceptance: the old `requirement_change` still counts."""
    repo, pr, commit_prs, config = _small_repo(tmp_path)
    install_gh(
        monkeypatch, pull_requests=[pr], issues={10: {
            "number": 10, "title": "Ticket", "body": "Do the thing.",
            "url": f"https://github.com/{REPO}/issues/10",
        }}, commit_prs=commit_prs,
    )
    calls = []
    install_judgment(monkeypatch, {}, calls=calls)
    insights_cache.save(
        insights_cache.cache_path(config.deploy_home, REPO),
        {"version": 1, "deliveries": {"10": {
            "status": "judged", "failures": 0, "verdicts": [{
                "change": "11", "category": "requirement_change",
                "reason": "The requirement changed after the delivery.",
                "root_cause": None, "ticket_quote": None,
                "rule_suggestion": None,
            }],
        }}},
    )

    result = insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)

    # The cached verdict is read, so no session starts, and it counts as
    # the merged category the card renders as normal adjustment.
    assert calls == []
    assert result["counts"] == {
        "spec_gap": 0, "delivery_defect": 0, "evolution": 1, "unclear": 0,
    }
    body = insights_proposal.report_body(
        deliveries=1, reworked=1, counts=result["counts"], decisions=[],
        last_week=[], label="ai-ready", language_code="en",
    )
    assert (
        "| Normal adjustment (the requirement changed, or the code was "
        "tidied up along the way) | 1 |"
    ) in body


def test_a_timed_out_session_records_one_failure(monkeypatch, tmp_path):
    repo, pr, commit_prs, config = _small_repo(tmp_path)
    install_gh(
        monkeypatch, pull_requests=[pr], issues={10: {
            "number": 10, "title": "Ticket", "body": "Do the thing.",
            "url": f"https://github.com/{REPO}/issues/10",
        }}, commit_prs=commit_prs,
    )
    install_judgment(
        monkeypatch, {},
        error=subprocess.TimeoutExpired("pi", 600),
    )

    result = insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)

    cached = insights_cache.load(
        insights_cache.cache_path(config.deploy_home, REPO),
    )
    assert cached["deliveries"]["10"]["failures"] == 1
    assert result["deliveries"][0]["judgment"] == "failed"


def test_oversized_evidence_keeps_the_touched_hunks_first():
    delivery_patch = "diff --git a/a.txt b/a.txt\n" + ("D" * 4000)
    changes = [{
        "change_id": "11", "text": "Pull request #11: later",
        "diff": "diff --git a/a.txt b/a.txt\n" + ("X" * 4000),
        "touched_diff": "TOUCHED-HUNK\n",
    }]
    evidence = insights.build_evidence(
        "Delivery Issue text", delivery_patch, changes, max_chars=260,
    )
    assert "Delivery Issue text" in evidence
    assert "TOUCHED-HUNK" in evidence
    assert "XXXXXXXX" not in evidence


def test_small_evidence_carries_the_full_diffs():
    changes = [{
        "change_id": "11", "text": "Pull request #11: later",
        "diff": "FULL-CHANGE-DIFF", "touched_diff": "TOUCHED",
    }]
    evidence = insights.build_evidence(
        "Delivery Issue text", "FULL-DELIVERY-DIFF", changes,
    )
    assert "FULL-DELIVERY-DIFF" in evidence
    assert "FULL-CHANGE-DIFF" in evidence


def _oversized_delivery_repo(tmp_path):
    """One delivery with 25 later changes, each carrying a long PR body.

    The full evidence is several times `MAX_EVIDENCE_CHARS`, so the
    delivery only fits a judgment split across sessions (Issue #2645).
    """
    count = 25
    repo = init_repo(tmp_path / "oversized")
    commit_file(repo, "big.txt", "base\n", "base", BASE_TIME)
    delivery = commit_file(
        repo, "big.txt",
        "".join(f"delivery-{index:02d}\n" for index in range(count)),
        "delivery", BASE_TIME + timedelta(days=1),
    )
    lines = [f"delivery-{index:02d}" for index in range(count)]
    commit_prs = {}
    change_ids = []
    for index in range(count):
        lines[index] = f"changed-{index:02d}"
        later = commit_file(
            repo, "big.txt", "".join(f"{line}\n" for line in lines),
            f"later {index}",
            BASE_TIME + timedelta(days=1, minutes=30 * (index + 1)),
        )
        number = 200 + index
        commit_prs[later] = [{
            "number": number, "title": f"Later change {index}",
            "body": f"long-body-{index:02d} " + ("L" * 8000),
        }]
        change_ids.append(str(number))
    pr = delivery_pr(100, 100, delivery, BASE_TIME + timedelta(days=1))
    return repo, pr, commit_prs, change_ids


def _answer_every_change_shown(issue, context):
    """A judge stub that answers exactly the changes in one session."""
    return {"verdicts": [{
        "change": change_id, "category": "evolution",
        "reason": "An ordinary improvement.",
    } for change_id in re.findall(
        r"^# Later change (\S+)$", context, re.MULTILINE,
    )]}


def _install_oversized(monkeypatch, tmp_path):
    repo, pr, commit_prs, change_ids = _oversized_delivery_repo(tmp_path)
    install_gh(
        monkeypatch, pull_requests=[pr],
        issues={100: {
            "number": 100, "title": "Ticket", "body": "Do the thing.",
            "url": f"https://github.com/{REPO}/issues/100",
        }},
        commit_prs=commit_prs,
    )
    calls = []
    install_judgment(
        monkeypatch, {}, calls=calls, verdicts_for=_answer_every_change_shown,
    )
    return config_for(repo, tmp_path), calls, change_ids


def test_every_later_change_reaches_a_session_within_the_budget(
        monkeypatch, tmp_path):
    """Acceptance of Issue #2645: split, never drop a change."""
    config, calls, change_ids = _install_oversized(monkeypatch, tmp_path)

    insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)

    contexts = [call[3]["context"] for call in calls]
    assert len(contexts) > 1
    assert all(
        len(context) <= insights.MAX_EVIDENCE_CHARS for context in contexts
    )
    evidence = "\n\n".join(contexts)
    for index, change_id in enumerate(change_ids):
        assert f"# Later change {change_id}" in evidence
        # The touched hunk: the delivery line this change rewrote.
        assert f"-delivery-{index:02d}" in evidence
    # Each change is answered by the session that saw it, so no change id
    # is shown twice across sessions.
    shown = re.findall(r"^# Later change (\S+)$", evidence, re.MULTILINE)
    assert shown == change_ids


def test_an_oversized_delivery_is_judged_with_one_verdict_per_change(
        monkeypatch, tmp_path):
    """Acceptance of Issue #2645: several sessions, one ordered judgment."""
    config, calls, change_ids = _install_oversized(monkeypatch, tmp_path)

    result = insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)

    report = result["deliveries"][0]
    assert report["judgment"] == "judged"
    assert [change["change"] for change in report["changes"]] == change_ids
    assert all(
        change["category"] == "evolution" for change in report["changes"]
    )
    assert len(calls) > 1


def _one_huge_hunk_repo(tmp_path):
    """One later change whose touched hunk alone exceeds a small budget."""
    repo = init_repo(tmp_path / "hunk")
    commit_file(repo, "big.txt", "base\n", "base", BASE_TIME)
    delivery = commit_file(
        repo, "big.txt",
        "".join(f"delivery-{index:03d}\n" for index in range(200)),
        "delivery", BASE_TIME + timedelta(days=1),
    )
    later = commit_file(
        repo, "big.txt",
        "".join(f"changed-{index:03d}\n" for index in range(200)),
        "rewrite every line", BASE_TIME + timedelta(days=2),
    )
    pr = delivery_pr(100, 100, delivery, BASE_TIME + timedelta(days=1))
    commit_prs = {later: [{
        "number": 200, "title": "Rewrite every line",
        "body": "long-body-marker " + ("L" * 5000),
    }]}
    return repo, pr, commit_prs


def test_a_change_larger_than_the_budget_keeps_its_id_and_hunk(
        monkeypatch, tmp_path):
    """Its PR text is cut before its hunk; its id is never dropped."""
    repo, pr, commit_prs = _one_huge_hunk_repo(tmp_path)
    install_gh(
        monkeypatch, pull_requests=[pr],
        issues={100: {
            "number": 100, "title": "Ticket", "body": "Do the thing.",
            "url": f"https://github.com/{REPO}/issues/100",
        }},
        commit_prs=commit_prs,
    )
    calls = []
    install_judgment(
        monkeypatch, {}, calls=calls, verdicts_for=_answer_every_change_shown,
    )

    result = insights.run_insights(
        config_for(repo, tmp_path), repo=REPO, now=NOW,
        max_evidence_chars=1000, dry_run=True,
    )

    assert result["deliveries"][0]["judgment"] == "judged"
    context = calls[0][3]["context"]
    assert "# Later change 200" in context
    assert "-delivery-000" in context
    assert "long-body-marker" not in context
    assert len(context) <= 1000


def test_evidence_batches_without_changes_start_no_session():
    assert insights.evidence_batches("issue", "D", []) == []


def test_dry_run_records_no_github_write_command(monkeypatch, tmp_path):
    repo, fake, config = install_fixture(monkeypatch, tmp_path)
    install_judgment(monkeypatch, FIXTURE_ANSWERS)

    insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)

    for command in fake.commands:
        assert command[0] == "gh"
        assert command[1] in ("pr", "issue", "api")
        assert command[1:3] != ["issue", "create"]
        assert command[1:3] != ["issue", "edit"]
        assert "-X" not in command and "--method" not in command


def test_text_output_names_the_categories_and_counts(monkeypatch, tmp_path):
    repo, fake, config = install_fixture(monkeypatch, tmp_path)
    install_judgment(monkeypatch, FIXTURE_ANSWERS)
    result = insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)

    text = insights.render_text(result)

    assert "spec_gap=2" in text
    assert "evolution=4" in text
    assert "PR #1671" in text
    assert json.loads(insights.render_json(result))["counts"] == \
        result["counts"]


def test_the_cli_handler_prints_json_and_fails_fast(
        monkeypatch, tmp_path, capsys):
    import types
    from orbi import cli_commands

    repo = init_repo(tmp_path / "repo")
    commit_file(repo, "a.txt", "v1\n", "base", BASE_TIME)
    config = config_for(repo, tmp_path)
    install_gh(monkeypatch, pull_requests=[])
    install_judgment(monkeypatch, {})
    args = types.SimpleNamespace(repo=REPO, json=True, dry_run=True)

    assert cli_commands.command_insights(config, args, None) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["deliveries"] == []

    missing = config_domain.RunnerConfig(
        repo_dir=tmp_path / "missing", deploy_home=tmp_path,
        base_branch="main", source_repos=(REPO,),
    )
    assert cli_commands.command_insights(missing, args, None) == 1
    assert "insights_failed reason=" in capsys.readouterr().err


def test_the_cli_handler_prints_text_without_json(
        monkeypatch, tmp_path, capsys):
    import types
    from orbi import cli_commands

    repo = init_repo(tmp_path / "repo")
    commit_file(repo, "a.txt", "v1\n", "base", BASE_TIME)
    config = config_for(repo, tmp_path)
    install_gh(monkeypatch, pull_requests=[])
    args = types.SimpleNamespace(repo=REPO, json=False, dry_run=True)

    assert cli_commands.command_insights(config, args, None) == 0
    out = capsys.readouterr().out
    assert f"repo={REPO}" in out
    assert "deliveries=0" in out


def test_a_model_unclear_answer_is_recorded_and_not_retried(
        monkeypatch, tmp_path):
    repo, pr, commit_prs, config = _small_repo(tmp_path)
    install_gh(
        monkeypatch, pull_requests=[pr], issues={10: {
            "number": 10, "title": "Ticket", "body": "Do the thing.",
            "url": f"https://github.com/{REPO}/issues/10",
        }}, commit_prs=commit_prs,
    )
    calls = []
    install_judgment(monkeypatch, {10: {"verdicts": [{
        "change": "11", "category": "unclear",
        "reason": "The evidence does not support another category.",
    }]}}, calls=calls)

    first = insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)
    second = insights.run_insights(config, repo=REPO, now=NOW, dry_run=True)

    assert len(calls) == 1
    assert first["deliveries"][0]["changes"][0]["category"] == "unclear"
    assert second["deliveries"][0]["changes"][0]["category"] == "unclear"
    assert second["counts"]["unclear"] == 1


# --- the base branch is read as GitHub has it now (Issue #2616) -----------

def _stale_checkout(tmp_path):
    """A checkout whose origin/main misses a rework pushed to the remote.

    The bare remote carries the rework (a second working copy pushed it);
    the deployment checkout has not fetched since the delivery merged, so
    its local `origin/main` still stops at the delivery.
    """
    repo = init_repo(tmp_path / "repo")
    commit_file(repo, "a.txt", "base\n", "base", BASE_TIME)
    delivery = commit_file(
        repo, "a.txt", "delivery-one\ndelivery-two\n", "delivery",
        BASE_TIME + timedelta(days=1),
    )
    assert git(repo, "rev-parse", "origin/main") == delivery
    developer = clone(remote_path(repo), tmp_path / "developer")
    rework = commit_file(
        developer, "a.txt", "delivery-one\nchanged-two\n", "rework",
        BASE_TIME + timedelta(days=2),
    )
    assert git(repo, "rev-parse", "origin/main") == delivery
    pr = delivery_pr(10, 10, delivery, BASE_TIME + timedelta(days=1))
    return repo, pr, rework


def test_a_change_pushed_after_the_last_fetch_is_found_and_judged(
        monkeypatch, tmp_path):
    repo, pr, rework = _stale_checkout(tmp_path)
    install_gh(monkeypatch, pull_requests=[pr], commit_prs={rework: [{
        "number": 11, "title": "Rework the delivery", "body": "body",
    }]})
    calls = []
    install_judgment(monkeypatch, {10: {"verdicts": [{
        "change": "11", "category": "delivery_defect",
        "reason": "The delivery accepted a value it should reject.",
        "root_cause": "edge_case",
        "ticket_quote": "Reject a value the base branch never carries.",
        "rule_suggestion": "Add the rejection to the acceptance list.",
    }]}}, calls=calls)

    result = insights.run_insights(
        config_for(repo, tmp_path), repo=REPO, now=NOW, dry_run=True,
    )

    assert len(calls) == 1
    report = result["deliveries"][0]
    assert [change["change"] for change in report["changes"]] == ["11"]
    assert report["changes"][0]["category"] == "delivery_defect"
    assert report["judgment"] == "judged"
    assert git(repo, "rev-parse", "origin/main") == rework


def test_an_unreachable_remote_fails_the_run_before_any_judgment(
        monkeypatch, tmp_path, capsys):
    import types
    from orbi import cli_commands

    repo, pr, rework = _stale_checkout(tmp_path)
    git(repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    install_gh(monkeypatch, pull_requests=[pr], commit_prs={rework: [{
        "number": 11, "title": "Rework the delivery", "body": "body",
    }]})
    calls = []
    install_judgment(monkeypatch, {}, calls=calls)
    args = types.SimpleNamespace(repo=REPO, json=True, dry_run=True)

    assert cli_commands.command_insights(
        config_for(repo, tmp_path), args, None,
    ) == 1

    err = capsys.readouterr().err
    assert "insights_failed reason=" in err
    # The reason names what failed: the base-branch fetch, not a judgment.
    assert "fetch" in err and "main" in err
    assert calls == []


def test_a_dry_run_fetches_the_base_branch_too(monkeypatch, tmp_path):
    """Fetching is a read; the no-write half is
    `test_dry_run_records_no_github_write_command`."""
    repo, _, rework = _stale_checkout(tmp_path)
    install_gh(monkeypatch, pull_requests=[])

    result = insights.run_insights(
        config_for(repo, tmp_path), repo=REPO, now=NOW, dry_run=True,
    )

    assert git(repo, "rev-parse", "origin/main") == rework
    assert result["deliveries"] == []


# --- a primary rate limit ends the run at that read (Issue #2757) --------

def _two_delivery_rate_limit_world(tmp_path):
    """Two reworked deliveries over the in-memory GitHub adapter."""
    repo = init_repo(tmp_path / "repo")
    commit_file(repo, "readme.txt", "base\n", "base", BASE_TIME)
    gh = FakeGh(REPO)
    for index in (1, 2):
        name = f"file{index}.txt"
        commit_file(repo, name, "v1\n", f"base {index}", BASE_TIME)
        merged_at = BASE_TIME + timedelta(days=index)
        delivery = commit_file(
            repo, name, f"delivery-{index}-a\ndelivery-{index}-b\n",
            f"delivery {index}", merged_at,
        )
        rework = commit_file(
            repo, name, f"rework-{index}-a\ndelivery-{index}-b\n",
            f"rework {index}", BASE_TIME + timedelta(days=4 + index),
        )
        issue = index * 10
        change_pr = issue + 1
        change_issue = issue + 2
        gh.add_pr(
            issue, head=f"orbi/{REPO.replace('/', '-')}-issue-{issue}",
            state="MERGED", merged_at=merged_at.isoformat(),
            merge_commit=delivery, closing_issues=(issue,),
            commits=(delivery,), title=f"Delivery {index}",
            body=f"Delivery body {index}",
        )
        gh.add_issue(
            issue, title=f"Ticket {index}", body=f"Ticket body {index}",
        )
        gh.add_pr(
            change_pr, head=f"later/change-{index}", state="MERGED",
            merged_at=(BASE_TIME + timedelta(days=4 + index)).isoformat(),
            merge_commit=rework, closing_issues=(change_issue,),
            title=f"Rework {index}", body=f"Rework body {index}",
        )
        gh.add_commit_pull_request(
            rework, change_pr, title=f"Rework {index}",
            body=f"Rework body {index}",
        )
        gh.add_issue(
            change_issue, title=f"Later issue {change_issue}",
            body=f"Later reason {change_issue}",
        )
    return repo, gh


def test_a_primary_rate_limit_ends_the_insights_run_at_that_read(
        monkeypatch, tmp_path, capsys, caplog):
    """A refused evidence read is not missing evidence (Issue #2757).

    Read 5 is delivery 10's later-change `gh pr view 11 --json
    closingIssuesReferences` (after the policy read, the merged list, the
    delivery's PR commit list and the commit's `pulls` read). The run must
    stop there: one `github_rate_limited` line with the reset, no further
    read, no judge session, no cache write, and `insights_failed` naming
    the refused command.
    """
    import types
    from orbi import cli_commands

    repo, gh = _two_delivery_rate_limit_world(tmp_path)
    config = config_for(repo, tmp_path)
    cache_file = insights_cache.cache_path(config.deploy_home, REPO)
    insights_cache.save(cache_file, {"version": 1, "deliveries": {}})
    before = cache_file.read_text(encoding="utf-8")
    install_github(monkeypatch, gh)
    freeze_clock(monkeypatch, NOW)
    calls = []
    install_judgment(monkeypatch, {
        10: {"verdicts": [{
            "change": "11", "category": "evolution",
            "reason": "An ordinary improvement.",
        }]},
        20: {"verdicts": [{
            "change": "21", "category": "evolution",
            "reason": "An ordinary improvement.",
        }]},
    }, calls=calls)
    gh.refuse_nth_read_with_primary_limit(5, reset=1900000000)
    args = types.SimpleNamespace(repo=REPO, json=True, dry_run=True)

    with caplog.at_level(logging.WARNING, logger="orbi.bootstrap"):
        exit_code = cli_commands.command_insights(config, args, None)
    err = capsys.readouterr().err

    assert exit_code == 1
    assert calls == []
    assert cache_file.read_text(encoding="utf-8") == before
    refused = next(
        index for index, command in enumerate(gh.commands)
        if command_is(command, "gh", "pr", "view", "11")
    )
    assert gh.commands[refused + 1:] == [["gh", "api", "rate_limit"]]
    rate_lines = [
        record.getMessage() for record in caplog.records
        if "github_rate_limited" in record.getMessage()
    ]
    assert len(rate_lines) == 1
    assert "reset=1900000000" in rate_lines[0]
    assert not any(
        "insights_change_issue_unreadable" in record.getMessage()
        for record in caplog.records
    )
    assert "insights_failed reason=" in err
    assert "'gh', 'pr', 'view', '11'" in err
    assert "closingIssuesReferences" in err
