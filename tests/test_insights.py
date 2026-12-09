"""`orbi insights`: delivery discovery, judging, cache and output (Issue #2603).

The rework decision is a real git-repository test in
`test_insights_diff.py`. These tests exercise the command layer with the
two recorded real answers (2026-12-06) as tool-call fixtures.
"""
from __future__ import annotations

import json
import subprocess
from datetime import timedelta

from fakes.insights import (
    BASE_TIME, REPO, clone, commit_file, delivery_pr, git, init_repo,
    install_gh, install_judgment, remote_path,
)
from orbi import config as config_domain
from orbi import insights, insights_cache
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
        "spec_gap": 2, "delivery_defect": 0, "requirement_change": 0,
        "evolution": 4, "unclear": 0,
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
        pr_views={11: {"closingIssuesReferences": [{"number": 12}]}},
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
