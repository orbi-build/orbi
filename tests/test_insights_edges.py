"""Edge and contract cases for the insights leaves (Issue #2603)."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fakes.insights import (
    BASE_TIME, REPO, closing_reference, commit_file, delivery_pr, git,
    install_gh, install_judgment, init_repo,
)
from orbi import insights, insights_cache
from orbi.insights_diff import (
    Hunk, blame_commits, delivery_base, find_rework, parse_diff,
    render_diff,
)
from orbi.insights_judge import parse_verdicts

PR = delivery_pr(5, 6, "a" * 40, BASE_TIME)


def test_json_items_reads_pages_and_scalars():
    assert insights._json_items('[1]\n[2]') == [1, 2]
    assert insights._json_items("  \n") == []
    assert insights._json_items('{"a": 1}') == [{"a": 1}]


def test_time_rejects_missing_and_malformed_values():
    with pytest.raises(ValueError, match="missing"):
        insights._time(None, "mergedAt")
    with pytest.raises(ValueError, match="malformed"):
        insights._time("not-a-time", "mergedAt")
    assert insights._time("2026-01-01T00:00:00", "mergedAt").tzinfo


def test_delivery_from_pr_validates_its_evidence():
    assert insights.delivery_from_pr(PR, REPO).issue_number == 6
    no_reference = dict(PR, closingIssuesReferences=None)
    assert insights.delivery_from_pr(no_reference, REPO).issue_number == 5
    empty_references = dict(PR, closingIssuesReferences=[])
    assert insights.delivery_from_pr(empty_references, REPO).issue_number == 5
    for broken in (
        dict(PR, number="5"),
        dict(PR, mergeCommit=None),
        dict(PR, closingIssuesReferences="bad"),
    ):
        with pytest.raises(ValueError):
            insights.delivery_from_pr(broken, REPO)


def test_the_merged_list_read_never_asks_for_commits():
    """The commit connection alone exceeds GitHub's 500,000-node budget.

    `gh pr list --limit 50 --json commits` fails on orbi-build/orbi with
    "requesting up to 505,050 possible nodes"; the delivery's commits are
    read per delivery instead (`delivery_shas`).
    """
    assert "commits" not in insights.DELIVERY_PR_FIELDS.split(",")


def test_select_deliveries_skips_a_non_orbi_head():
    assert insights.select_deliveries(
        [dict(PR, headRefName="feature/x")], REPO, BASE_TIME + timedelta(days=20),
    ) == []


def test_list_pull_requests_rejects_a_non_object_page(monkeypatch):
    fake = install_gh(monkeypatch, pull_requests=[1])
    with pytest.raises(ValueError, match="JSON objects"):
        insights.list_pull_requests(REPO)
    assert fake.commands


def test_base_reference_fails_when_no_branch_exists(tmp_path):
    repo = init_repo(tmp_path / "empty")
    with pytest.raises(ValueError, match="base branch not found"):
        insights.base_reference(repo, "main")


def _delivery(number, merge_commit):
    return insights.Delivery(
        number=number, issue_number=number, title="", body="", url="",
        merged_at=BASE_TIME, merge_commit=merge_commit,
    )


def test_a_merge_merge_takes_its_commits_from_git_alone(monkeypatch, tmp_path):
    """Every SHA the branch contributes is reachable only through the merge."""
    repo = init_repo(tmp_path / "repo")
    commit_file(repo, "a.txt", "base\n", "base", BASE_TIME)
    git(repo, "checkout", "-b", "delivery")
    first = commit_file(repo, "a.txt", "one\n", "one", BASE_TIME)
    second = commit_file(repo, "a.txt", "two\n", "two", BASE_TIME)
    git(repo, "checkout", "main")
    commit_file(repo, "b.txt", "main\n", "main", BASE_TIME)
    git(repo, "merge", "--no-ff", "-m", "merge delivery", "delivery")
    merged = git(repo, "rev-parse", "HEAD")

    fake = install_gh(monkeypatch, pull_requests=[])

    assert insights.delivery_shas(repo, REPO, _delivery(5, merged)) == \
        frozenset({merged, first, second})
    assert fake.commands == []


def test_a_squash_or_rebase_merge_reads_the_pr_commit_list(
        monkeypatch, tmp_path):
    """A single-parent delivery can only be named by the PR's own commits."""
    repo = init_repo(tmp_path / "repo")
    commit_file(repo, "a.txt", "base\n", "base", BASE_TIME)
    squashed = commit_file(repo, "a.txt", "one\n", "one", BASE_TIME)
    install_gh(monkeypatch, pull_requests=[delivery_pr(
        5, 5, squashed, BASE_TIME, commits=(squashed,),
    )])

    assert insights.delivery_shas(repo, REPO, _delivery(5, squashed)) == \
        frozenset({squashed})


def test_a_delivery_read_without_a_commit_list_fails_fast(monkeypatch, tmp_path):
    repo = init_repo(tmp_path / "repo")
    squashed = commit_file(repo, "a.txt", "one\n", "one", BASE_TIME)
    pr = delivery_pr(5, 5, squashed, BASE_TIME)
    install_gh(monkeypatch, pull_requests=[dict(pr, commits=None)])
    with pytest.raises(ValueError, match="commit list"):
        insights.delivery_shas(repo, REPO, _delivery(5, squashed))
    install_gh(monkeypatch, pull_requests=[dict(pr, commits=[{}])])
    with pytest.raises(ValueError, match="malformed"):
        insights.delivery_shas(repo, REPO, _delivery(5, squashed))


def test_a_delivery_read_that_is_not_an_object_fails_fast(
        monkeypatch, tmp_path):
    """`github.pr_view` owns the shape check; the read fails fast there."""
    repo = init_repo(tmp_path / "repo")
    squashed = commit_file(repo, "a.txt", "one\n", "one", BASE_TIME)
    install_gh(monkeypatch, pull_requests=[], pr_view_payload=["not a PR"])
    with pytest.raises(ValueError, match="JSON object"):
        insights.delivery_shas(repo, REPO, _delivery(5, squashed))


def test_delivery_issue_falls_back_to_the_pr_and_rejects_bad_evidence(
        monkeypatch, tmp_path):
    repo = init_repo(tmp_path / "repo")
    delivery = insights.Delivery(
        number=5, issue_number=5, title="Title", body="Body", url="url",
        merged_at=BASE_TIME, merge_commit="a" * 40,
    )
    assert insights.delivery_issue(delivery, REPO)["title"] == "Title"

    install_gh(monkeypatch, issues={6: {"number": 7}})
    other = insights.Delivery(
        number=5, issue_number=6, title="", body="", url="",
        merged_at=BASE_TIME, merge_commit="a" * 40,
    )
    with pytest.raises(ValueError, match="malformed"):
        insights.delivery_issue(other, REPO)


def test_change_text_reads_a_pr_without_body_and_a_direct_push(
        monkeypatch, tmp_path):
    repo = init_repo(tmp_path / "repo")
    sha = commit_file(repo, "a.txt", "a\n", "direct push message", BASE_TIME)
    item = {"commit": sha, "diff": "", "touched_diff": ""}
    install_gh(monkeypatch, commit_prs={sha: [{
        "number": 9, "title": "PR title", "body": None,
    }]})
    change = insights._change_text(repo, REPO, item)
    assert change["change_id"] == "9"
    assert "PR title" in change["text"]
    assert change["text"].endswith("PR title")

    install_gh(monkeypatch, commit_prs={sha: []})
    change = insights._change_text(repo, REPO, item)
    assert change["change_id"] == sha[:8]
    assert "direct push message" in change["text"]


def test_a_later_change_reaches_the_judge_with_its_own_issue(
        monkeypatch, tmp_path):
    """The judge saw only one Orbi line and labelled the change a gap.

    An Orbi-opened PR description is "Fixes #N ... Built by Orbi from
    Issue #N", so the Issue the later change was made for is the only
    place its reason is written (Issue #2649).
    """
    repo = init_repo(tmp_path / "repo")
    sha = commit_file(repo, "a.txt", "a\n", "later change", BASE_TIME)
    item = {"commit": sha, "diff": "", "touched_diff": ""}
    install_gh(
        monkeypatch,
        commit_prs={sha: [{
            "number": 2428,
            "title": "Label repair survives a GitHub error",
            "body": "Fixes #2426 ... Built by Orbi from Issue #2426",
        }]},
        pr_views={2428: {
            "closingIssuesReferences": [closing_reference(2426)],
        }},
        issues={2426: {
            "number": 2426,
            "title": "Write every delivery label once",
            "body": "Every delivery label write goes through one patch.",
        }},
    )

    change = insights._change_text(repo, REPO, item)

    assert change["change_id"] == "2428"
    assert "Pull request #2428: Label repair survives a GitHub error" \
        in change["text"]
    assert "Built by Orbi from Issue #2426" in change["text"]
    assert "Issue #2426: Write every delivery label once" in change["text"]
    assert "Every delivery label write goes through one patch." \
        in change["text"]


def test_a_later_change_that_closes_no_issue_keeps_the_pr_text(
        monkeypatch, tmp_path):
    repo = init_repo(tmp_path / "repo")
    sha = commit_file(repo, "a.txt", "a\n", "later change", BASE_TIME)
    item = {"commit": sha, "diff": "", "touched_diff": ""}
    install_gh(
        monkeypatch,
        commit_prs={sha: [{
            "number": 9, "title": "PR title", "body": "PR body",
        }]},
        pr_views={9: {"closingIssuesReferences": []}},
    )

    change = insights._change_text(repo, REPO, item)

    assert change["text"] == "Pull request #9: PR title\n\nPR body"
    assert "Issue #" not in change["text"]


def test_an_unreadable_later_change_issue_keeps_the_pr_text(
        monkeypatch, tmp_path):
    """A failed read is no evidence, never a failed judgment."""
    repo = init_repo(tmp_path / "repo")
    sha = commit_file(repo, "a.txt", "a\n", "later change", BASE_TIME)
    item = {"commit": sha, "diff": "", "touched_diff": ""}
    install_gh(
        monkeypatch,
        commit_prs={sha: [{"number": 9, "title": "PR title"}]},
        pr_views={9: {
            "closingIssuesReferences": [closing_reference(12)],
        }},
        # The Issue read fails: gh answers no Issue #12.
        issues={},
    )

    change = insights._change_text(repo, REPO, item)

    assert change["text"] == "Pull request #9: PR title"


def test_a_foreign_later_change_issue_is_not_read_locally(
        monkeypatch, tmp_path):
    """Issue #2696: another repository's Issue number never resolves to a
    colliding local item, and no local Issue read is issued."""
    repo = init_repo(tmp_path / "repo")
    sha = commit_file(repo, "a.txt", "a\n", "later change", BASE_TIME)
    item = {"commit": sha, "diff": "", "touched_diff": ""}
    fake = install_gh(
        monkeypatch,
        commit_prs={sha: [{"number": 9, "title": "PR title",
                           "body": "PR body"}]},
        pr_views={9: {"closingIssuesReferences": [
            closing_reference(12, "other/repo"),
        ]}},
        issues={12: {"number": 12, "title": "Colliding local issue",
                     "body": "Wrong text."}},
    )

    change = insights._change_text(repo, REPO, item)

    assert change["text"] == "Pull request #9: PR title\n\nPR body"
    assert not [c for c in fake.commands
                if c[:3] == ["gh", "issue", "view"]]


def test_a_foreign_reference_before_a_local_one_keeps_the_local_issue(
        monkeypatch, tmp_path):
    repo = init_repo(tmp_path / "repo")
    sha = commit_file(repo, "a.txt", "a\n", "later change", BASE_TIME)
    item = {"commit": sha, "diff": "", "touched_diff": ""}
    install_gh(
        monkeypatch,
        commit_prs={sha: [{"number": 9, "title": "PR title"}]},
        pr_views={9: {"closingIssuesReferences": [
            closing_reference(12, "other/repo"),
            closing_reference(13),
        ]}},
        issues={13: {"number": 13, "title": "Local motivating issue",
                     "body": "The local reason."}},
    )

    change = insights._change_text(repo, REPO, item)

    assert "Issue #13: Local motivating issue" in change["text"]
    assert "The local reason." in change["text"]


def test_a_malformed_later_change_issue_keeps_the_pr_text(
        monkeypatch, tmp_path):
    """An answer naming another Issue is no evidence either."""
    repo = init_repo(tmp_path / "repo")
    sha = commit_file(repo, "a.txt", "a\n", "later change", BASE_TIME)
    item = {"commit": sha, "diff": "", "touched_diff": ""}
    install_gh(
        monkeypatch,
        commit_prs={sha: [{"number": 9, "title": "PR title"}]},
        pr_views={9: {"closingIssuesReferences": [closing_reference(12)]}},
        issues={12: {"number": 13, "title": "A different Issue"}},
    )

    change = insights._change_text(repo, REPO, item)

    assert change["text"] == "Pull request #9: PR title"


def test_the_later_change_issue_text_counts_toward_the_evidence_budget():
    """The added Issue text is change text: it spends the budget."""
    issue_text = "Issue #12: Later\n\n" + ("y" * 4000)
    changes = [{
        "change_id": "11", "diff": "FULL",
        "text": f"Pull request #11: later\n\n{issue_text}",
        "touched_diff": "TOUCHED-HUNK",
    }]
    evidence = insights.build_evidence(
        "Delivery Issue", "D", changes, max_chars=600,
    )
    assert evidence.startswith("# Delivery Issue\n\n")
    assert "[truncated]" in evidence
    assert "TOUCHED-HUNK" in evidence
    assert len(evidence) < 700
    assert "y" * 4000 not in evidence


def test_cut_clamps_zero_and_marks_truncation():
    assert insights._cut("abc", 0) == ""
    assert insights._cut("abc", -1) == ""
    assert insights._cut("abc", 3) == "abc"
    assert "[truncated]" in insights._cut("abcdef", 5)


def test_an_oversized_issue_never_crowds_out_the_touched_hunks():
    """The hunks are the evidence; a long Issue body is only background."""
    changes = [{
        "change_id": "9", "text": "PR", "diff": "FULL",
        "touched_diff": "TOUCHED-HUNK",
    }]
    evidence = insights.build_evidence("x" * 5000, "D", changes, max_chars=300)
    assert evidence.startswith("# Delivery Issue")
    assert "TOUCHED-HUNK" in evidence
    assert len(evidence) < 600


def test_a_budget_too_small_for_any_block_still_names_the_delivery():
    changes = [{
        "change_id": "9", "text": "PR", "diff": "FULL",
        "touched_diff": "TOUCHED",
    }]
    evidence = insights.build_evidence("issue", "D", changes, max_chars=20)
    assert evidence.startswith("# Delivery Issue\n\n")


def test_cached_verdicts_requires_a_judged_entry():
    assert insights._cached_verdicts(None, ["1"]) is None
    assert insights._cached_verdicts({"status": "failed"}, ["1"]) is None
    assert insights._cached_verdicts({"status": "judged", "verdicts": []},
                                     ["1"]) is None


def test_render_text_shows_an_unjudged_change():
    result = {
        "repo": REPO, "deliveries": [{
            "pr": 1, "issue": 2, "merged_at": "2026-01-01",
            "reworked": True,
            "changes": [{"change": "3", "category": None}],
        }],
        "counts": {category: 0 for category in insights.INSIGHTS_CATEGORIES},
        "week": "2026w04", "report": None, "proposals": [], "groups": [],
    }
    assert "judgment failed" in insights.render_text(result)


def test_render_text_states_the_week_the_report_the_proposals_and_the_groups():
    result = {
        "repo": REPO, "deliveries": [], "week": "2026w04", "report": 7,
        "proposals": [{
            "issue": 8, "title": "State the rule", "why": "One cause.",
        }],
        "groups": [
            {"status": "filed", "verdicts": ["1:11", "2:22"],
             "deliveries": [1, 2], "issue": 8, "reason": None},
            {"status": "single", "verdicts": ["3:33"],
             "deliveries": [3], "issue": None, "reason": None},
        ],
        "counts": {category: 0 for category in insights.INSIGHTS_CATEGORIES},
    }
    text = insights.render_text(result)
    assert "week=2026w04" in text
    assert "report=#7" in text
    assert "proposal=#8 State the rule: One cause." in text
    assert "group=filed verdicts=2 deliveries=2 proposal=#8 reason=-" in text
    assert "group=single verdicts=1 deliveries=1 proposal=- reason=-" in text
    assert "report=-" in insights.render_text({**result, "report": None})


def test_run_insights_accepts_a_naive_now_and_a_non_reworked_delivery(
        monkeypatch, tmp_path):
    repo = init_repo(tmp_path / "repo")
    commit_file(repo, "a.txt", "base\n", "base", BASE_TIME)
    delivery = commit_file(
        repo, "a.txt", "a\n", "delivery", BASE_TIME + timedelta(days=1),
    )
    pr = delivery_pr(5, 6, delivery, BASE_TIME + timedelta(days=1))
    install_gh(monkeypatch, pull_requests=[pr], issues={})
    config = __import__("orbi.config", fromlist=["RunnerConfig"]).RunnerConfig(
        repo_dir=repo, deploy_home=tmp_path, base_branch="main",
        source_repos=(REPO,),
    )
    result = insights.run_insights(
        config, repo=REPO, now=datetime(2026, 1, 20),
    )
    assert result["generated_at"].endswith("+00:00")
    assert result["deliveries"][0]["judgment"] == "not_reworked"


def test_cache_treats_corrupt_and_shape_less_files_as_empty(tmp_path):
    path = tmp_path / "cache.json"
    assert insights_cache.load(path)["deliveries"] == {}
    path.write_text("{not json", encoding="utf-8")
    assert insights_cache.load(path)["deliveries"] == {}
    path.write_text(json.dumps({"version": 1}), encoding="utf-8")
    assert insights_cache.load(path)["deliveries"] == {}
    insights_cache.save(path, {"version": 1, "deliveries": {"5": {}}})
    assert insights_cache.load(path)["deliveries"] == {"5": {}}


# --- diff parser edge cases ----------------------------------------------

def test_parse_diff_without_a_file_is_empty_and_a_bad_hunk_fails():
    assert parse_diff("") == []
    assert parse_diff("not a diff\n") == []
    with pytest.raises(ValueError, match="malformed"):
        parse_diff("diff --git a/a b/a\n@@ nonsense @@\n")


def test_parse_diff_reads_dev_null_backslash_and_plain_paths():
    raw = (
        "diff --git a/new.txt b/new.txt\n"
        "--- /dev/null\n"
        "+++ b/new.txt\n"
        "@@ -0,0 +1 @@\n"
        "+new\n"
        "\\ No newline at end of file\n"
        "diff --git a/old.txt b/old.txt\n"
        "--- old.txt\n"
        "+++ old.txt\n"
    )
    patches = parse_diff(raw)
    assert patches[0].old_path is None
    assert patches[0].new_path == "new.txt"
    assert patches[0].path == "new.txt"
    assert patches[1].old_path == "old.txt"
    assert patches[1].hunks == ()
    assert patches[1].render() == "\n".join(patches[1].header)


def test_render_diff_can_keep_only_touched_hunks():
    patch = parse_diff(
        "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n"
        "@@ -1 +1 @@\n-a\n+b\n@@ -3 +3 @@\n-c\n+d\n"
    )[0]
    assert "-a" in render_diff([patch], {0: {0}})
    assert "-c" not in render_diff([patch], {0: {0}})
    assert "-c" in render_diff([patch])


def test_blame_on_a_missing_file_has_no_lines(tmp_path):
    repo = init_repo(tmp_path / "repo")
    commit_file(repo, "a.txt", "a\n", "base", BASE_TIME)
    assert blame_commits(repo, "HEAD", "missing.txt") == []


def test_delivery_base_walks_a_rebased_delivery():
    import tempfile
    repo = init_repo(Path(tempfile.mkdtemp()) / "repo")
    first = commit_file(repo, "a.txt", "a\n", "first", BASE_TIME)
    second = commit_file(repo, "a.txt", "b\n", "second", BASE_TIME)
    third = commit_file(repo, "a.txt", "c\n", "third", BASE_TIME)
    assert delivery_base(repo, third, {first, second, third}) == f"{first}^"


def test_find_rework_with_a_delivery_that_changed_no_files(tmp_path):
    repo = init_repo(tmp_path / "repo")
    commit_file(repo, "a.txt", "a\n", "base", BASE_TIME)
    result = subprocess.run(
        ["git", "commit", "--allow-empty", "-m", "empty"],
        cwd=repo, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
        text=True, timeout=30,
    ).stdout.strip()
    assert find_rework(repo, sha, {sha}, BASE_TIME, "main") == []


def test_parse_verdicts_rejects_a_non_object_item():
    assert parse_verdicts({"verdicts": ["bad"]}, ["1"]) is None


def test_closing_issue_skips_a_malformed_reference():
    pr = dict(PR, closingIssuesReferences=[
        None, {"number": 7}, closing_reference(6),
    ])
    assert insights.delivery_from_pr(pr, REPO).issue_number == 6


def test_parse_diff_ignores_an_unknown_line_inside_a_hunk():
    raw = (
        "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n"
        "@@ -1 +1 @@\n?not a diff line\n-a\n+b\n"
    )
    patches = parse_diff(raw)
    assert [kind for kind, _ in patches[0].hunks[0].lines] == ["-", "+"]


def test_the_git_helper_fails_fast(tmp_path):
    from fakes.insights import git
    repo = init_repo(tmp_path / "repo")
    with pytest.raises(AssertionError, match="git"):
        git(repo, "not-a-command")


def test_the_fake_gh_rejects_unknown_reads():
    from fakes.insights import FakeGhReads
    fake = FakeGhReads()
    with pytest.raises(subprocess.CalledProcessError):
        fake(["gh", "issue", "view", "404", "--json", "number"])
    with pytest.raises(subprocess.CalledProcessError):
        fake(["gh", "pr", "view", "404", "--json", "number"])
    with pytest.raises(subprocess.CalledProcessError):
        fake(["gh", "release", "list"])
