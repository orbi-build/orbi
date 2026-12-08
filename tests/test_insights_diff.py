"""Git-only rework detection for `orbi insights` (Issue #2603).

Every scenario is a real fixture git repository: the later change is a
real commit on the base branch, and `git blame` is the real authority.
"""
from __future__ import annotations

from datetime import timedelta

from fakes.insights import BASE_TIME, commit_file, scenario_repo
from orbi.insights_diff import find_rework

DELIVERED = "alpha\nBETA delivery\ngamma\n"


def _reworks(repo, delivery, merged_at):
    return find_rework(repo, delivery, {delivery}, merged_at, "main")


def test_modifying_a_delivery_line_is_rework(tmp_path):
    repo, delivery, merged_at = scenario_repo(
        tmp_path / "repo", DELIVERED, "alpha\nBETA changed\ngamma\n",
    )
    reworks = _reworks(repo, delivery, merged_at)
    assert len(reworks) == 1
    assert "-BETA delivery" in reworks[0]["touched_diff"]
    assert "+BETA changed" in reworks[0]["touched_diff"]


def test_moving_the_delivery_line_is_not_rework(tmp_path):
    repo, delivery, merged_at = scenario_repo(
        tmp_path / "repo", DELIVERED,
        "BETA delivery\nalpha\ngamma\n",
    )
    assert _reworks(repo, delivery, merged_at) == []


def test_a_whitespace_only_change_is_not_rework(tmp_path):
    repo, delivery, merged_at = scenario_repo(
        tmp_path / "repo", DELIVERED,
        "alpha\nBETA   delivery\ngamma\n",
    )
    assert _reworks(repo, delivery, merged_at) == []


def test_a_line_added_next_to_the_delivery_lines_is_rework(tmp_path):
    repo, delivery, merged_at = scenario_repo(
        tmp_path / "repo", DELIVERED,
        "alpha\nBETA delivery\nnearby\ngamma\n",
    )
    reworks = _reworks(repo, delivery, merged_at)
    assert len(reworks) == 1
    assert "+nearby" in reworks[0]["touched_diff"]


def test_a_direct_push_counts_like_a_pull_request(tmp_path):
    """Detection is per first-parent commit, not per PR association."""
    repo, delivery, merged_at = scenario_repo(
        tmp_path / "repo", DELIVERED, "alpha\nBETA changed\ngamma\n",
    )
    # No PR metadata is read here at all; the commit alone decides.
    assert len(_reworks(repo, delivery, merged_at)) == 1


def test_a_change_after_fourteen_days_does_not_count(tmp_path):
    repo, delivery, merged_at = scenario_repo(
        tmp_path / "repo", DELIVERED, "alpha\nBETA changed\ngamma\n",
        later_day=16,
    )
    assert _reworks(repo, delivery, merged_at) == []


def test_a_change_touching_only_another_file_is_not_rework(tmp_path):
    from fakes.insights import init_repo

    repo = init_repo(tmp_path / "repo")
    commit_file(repo, "a.txt", "alpha\nbeta\ngamma\n", "base", BASE_TIME)
    merged_at = BASE_TIME + timedelta(days=1)
    delivery = commit_file(repo, "a.txt", DELIVERED, "delivery", merged_at)
    commit_file(
        repo, "b.txt", "other\n", "unrelated",
        merged_at + timedelta(days=2),
    )
    assert _reworks(repo, delivery, merged_at) == []


def test_two_modified_delivery_lines_in_one_file_are_rework(tmp_path):
    repo, delivery, merged_at = scenario_repo(
        tmp_path / "repo", "alpha\nBETA delivery\ngamma\nDELTA delivery\n",
        "alpha\nBETA changed\ngamma\nDELTA changed\n",
    )
    assert len(_reworks(repo, delivery, merged_at)) == 1


def test_a_later_change_of_another_later_change_is_not_rework(tmp_path):
    from datetime import timedelta as _timedelta
    from fakes.insights import init_repo, BASE_TIME

    repo = init_repo(tmp_path / "repo")
    commit_file(repo, "a.txt", "base\n", "base", BASE_TIME)
    merged_at = BASE_TIME + _timedelta(days=1)
    delivery = commit_file(repo, "a.txt", "delivery\n", "delivery", merged_at)
    commit_file(
        repo, "a.txt", "first change\n", "first",
        merged_at + _timedelta(days=2),
    )
    commit_file(
        repo, "a.txt", "second change\n", "second",
        merged_at + _timedelta(days=3),
    )
    reworks = _reworks(repo, delivery, merged_at)
    assert len(reworks) == 1
    assert "+first change" in reworks[0]["touched_diff"]


def test_a_blank_added_line_next_to_the_delivery_is_not_rework(tmp_path):
    repo, delivery, merged_at = scenario_repo(
        tmp_path / "repo", DELIVERED, "alpha\nBETA delivery\n\ngamma\n",
    )
    assert _reworks(repo, delivery, merged_at) == []


def test_a_rebase_merge_is_recognised_from_the_delivery_commit_set(tmp_path):
    """A rebase puts the delivery's commits on the first-parent line.

    The delivery is two commits (the SHAs a rebase merge reports), so the
    base is the commit before the FIRST one and both belong to it.
    """
    from datetime import timedelta as _timedelta
    from fakes.insights import init_repo, BASE_TIME

    repo = init_repo(tmp_path / "repo")
    commit_file(repo, "a.txt", "base\n", "base", BASE_TIME)
    merged_at = BASE_TIME + _timedelta(days=1)
    first = commit_file(
        repo, "a.txt", "alpha\nBETA first\ngamma\n", "first", merged_at,
    )
    second = commit_file(
        repo, "a.txt", "alpha\nBETA first\nDELTA second\n",
        "second", merged_at + _timedelta(minutes=5),
    )
    commit_file(
        repo, "a.txt", "alpha\nBETA changed\nDELTA second\n", "later",
        merged_at + _timedelta(days=2),
    )

    reworks = find_rework(
        repo, second, {first, second}, merged_at, "main",
    )

    assert len(reworks) == 1
    assert "-BETA first" in reworks[0]["touched_diff"]
