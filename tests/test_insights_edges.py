"""Edge and contract cases for the insights leaves (Issue #2603)."""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fakes.insights import (
    BASE_TIME, REPO, commit_file, delivery_pr, install_gh, install_judgment,
    init_repo,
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
        dict(PR, commits=None),
        dict(PR, commits=[{}]),
        dict(PR, closingIssuesReferences="bad"),
    ):
        with pytest.raises(ValueError):
            insights.delivery_from_pr(broken, REPO)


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


def test_delivery_issue_falls_back_to_the_pr_and_rejects_bad_evidence(
        monkeypatch, tmp_path):
    repo = init_repo(tmp_path / "repo")
    delivery = insights.Delivery(
        number=5, issue_number=5, title="Title", body="Body", url="url",
        merged_at=BASE_TIME, merge_commit="a" * 40,
        commit_shas=frozenset({"a" * 40}),
    )
    assert insights.delivery_issue(delivery, REPO)["title"] == "Title"

    install_gh(monkeypatch, issues={6: {"number": 7}})
    other = insights.Delivery(
        number=5, issue_number=6, title="", body="", url="",
        merged_at=BASE_TIME, merge_commit="a" * 40,
        commit_shas=frozenset({"a" * 40}),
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


def test_cut_clamps_zero_and_marks_truncation():
    assert insights._cut("abc", 0) == ""
    assert insights._cut("abc", -1) == ""
    assert insights._cut("abc", 3) == "abc"
    assert "[truncated]" in insights._cut("abcdef", 5)


def test_oversized_evidence_can_drop_every_change_block():
    changes = [{
        "change_id": "9", "text": "PR", "diff": "FULL",
        "touched_diff": "TOUCHED",
    }]
    evidence = insights.build_evidence("x" * 500, "D", changes, max_chars=50)
    assert "TOUCHED" not in evidence
    assert evidence.startswith("# Delivery Issue")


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
    }
    assert "judgment failed" in insights.render_text(result)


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
    pr = dict(PR, closingIssuesReferences=[None, {"number": 6}])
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
        fake(["gh", "release", "list"])
