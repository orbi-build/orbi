"""Bounded task-worktree reclamation at tick start (Issue #760).

The worktrees only ever grew: every delivered or failed run left its
`repo_dir/.worktrees/orbi-{slug}-issue-{N}-{run_id}` directory behind and
nothing ever removed it (275 worktrees / 18.7G across the three dogfood
deployments, 95% for Issues closed long ago). Issue #760 adds ONE bounded,
idempotent, never-fatal reclamation pass at the tick start, beside the
unit-drift check: a registered task worktree whose Issue is CLOSED and past
the retention window is `git worktree remove --force`d — never an open
Issue's worktree, never an in-flight run's scene, and a failure is a
warning, never a failed tick.

The tests drive REAL git repositories with REAL registered worktrees (the
`git worktree remove` path is the product path); only the GitHub read
(`list_issues`) and the clock are faked.
"""
from orbi import config as config_domain
import json
import logging
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import dataclasses

from orbi import claim, gh_rate_limit, gitops, runner, run_state, worktree_retention
from orbi.delivery_scene import RunContext
from tests.fakes.github import FakeGh, command_is, install_run_command
import orbi.journal as journal
from orbi.delivery_labels import (
    BLOCKED_LABEL,
    FIX_NEEDED_LABEL,
    IN_PROGRESS_LABEL,
    MERGED_LABEL,
    PR_OPENED_LABEL,
    READY_LABEL,
)
from seam import seam
from tests.fakes.github import install_absent_repo_policy

LOGGER_NAME = "orbi.bootstrap"
NOW = datetime(2026, 9, 12, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _absent_repo_policy(monkeypatch):
    """The policy read is incidental to the reclamation (Issue #2253)."""
    install_absent_repo_policy(monkeypatch)


def _git_repo(path: Path) -> Path:
    """A real Git checkout with one commit (worktree add needs a HEAD)."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(path)],
        check=True, capture_output=True,
    )
    (path / "README.md").write_text("repo", encoding="utf-8")
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
    subprocess.run(
        ["git", *identity, "add", "README.md"],
        cwd=path, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", *identity, "commit", "-q", "-m", "init"],
        cwd=path, check=True, capture_output=True,
    )
    return path


def _register(repo: Path, name: str, content: str = "x") -> Path:
    """Register one detached worktree with an orbi-style (or any) name."""
    worktrees = repo / ".worktrees"
    worktrees.mkdir(exist_ok=True)
    target = worktrees / name
    subprocess.run(
        ["git", "worktree", "add", "--detach", "-q", str(target)],
        cwd=repo, check=True, capture_output=True,
    )
    (target / "data.txt").write_text(content, encoding="utf-8")
    return target


def _registered(repo: Path) -> list[str]:
    """The repo's registered worktree paths, straight from git."""
    listing = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout
    return [
        line.removeprefix("worktree ")
        for line in listing.splitlines()
        if line.startswith("worktree ")
    ]


def _config(repo: Path) -> dict:
    """The minimal config `reclaim_released_worktrees` reads."""
    return config_domain.RunnerConfig(repo_dir=repo, source_repos=("owner/repo",), worktree_retain_hours=72)


def _closed(number: int, hours_ago: float, labels=()) -> dict:
    """One closed Issue in the exact `gh issue list --json` shape
    (verified live: closedAt is a UTC ISO-8601 `Z` timestamp)."""
    closed_at = (NOW - timedelta(hours=hours_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ",
    )
    return {
        "number": number,
        "state": "CLOSED",
        "closedAt": closed_at,
        "labels": [{"name": name} for name in labels],
    }


def _stub_closed(monkeypatch, *issues: dict) -> None:
    """Stub the per-candidate Issue read; unlisted candidates read as open."""
    by_number = {int(issue["number"]): issue for issue in issues}

    def fake_issue_view(number, fields, *, repo=None, **kwargs):
        assert "closedAt" in fields and "labels" in fields
        issue = by_number.get(int(number))
        if issue is None:
            return {
                "number": int(number), "state": "OPEN",
                "closedAt": None, "labels": [],
            }
        return issue

    monkeypatch.setattr(seam, "issue_view", fake_issue_view)


def test_reclaims_closed_issue_worktree_past_window(tmp_path, monkeypatch, caplog):
    """The core scene: a delivered run's worktree whose Issue closed 100h
    ago (window 72h) is removed; the journal carries the structured
    `worktree_reclaimed count=N freed=<bytes>` line."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-9-abcd1234")
    _stub_closed(monkeypatch, _closed(9, hours_ago=100))
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(worktree) not in _registered(repo)
    assert not worktree.exists()
    line = [
        record.getMessage() for record in caplog.records
        if "worktree_reclaimed" in record.getMessage()
    ]
    assert any("count=1" in text and "freed=" in text for text in line), line


@pytest.mark.parametrize(
    "scene", ["git-file-gone", "directory-empty", "directory-removed"],
)
def test_reclaims_a_closed_issue_worktree_with_a_broken_registration(
    tmp_path, monkeypatch, scene,
):
    """Issue #2541: real git refuses `worktree remove` for a registration
    whose worktree `.git` is gone (the directory present, or recreated
    empty). The reclaim removes THAT one registration and its directory —
    never a global prune — and leaves another healthy task worktree of the
    same repository untouched."""
    repo = _git_repo(tmp_path / "repo")
    broken = _delivery_worktree(
        repo, "orbi-owner-repo-issue-9-abcd1234",
        gitops.task_branch("owner/repo", 9),
    )
    if scene == "directory-empty":
        shutil.rmtree(broken)
        broken.mkdir()
    elif scene == "directory-removed":
        shutil.rmtree(broken)
    else:
        (broken / ".git").unlink()
    assert "prunable" in subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout
    healthy = _delivery_worktree(
        repo, "orbi-owner-repo-issue-10-efab5678",
        gitops.task_branch("owner/repo", 10),
    )
    healthy_head = _head(healthy)
    _stub_closed(monkeypatch, _closed(9, hours_ago=100))

    runner.reclaim_released_worktrees(_config(repo), now=NOW)

    assert not broken.exists()
    assert str(broken) not in _registered(repo)
    # The healthy worktree registered in the same repository is untouched.
    assert str(healthy) in _registered(repo)
    assert (healthy / ".git").exists()
    assert _branch_of(healthy) == gitops.task_branch("owner/repo", 10)
    assert _head(healthy) == healthy_head


def test_journal_line_reports_bytes_freed(tmp_path, monkeypatch, caplog):
    """`freed=` is the bytes of the removed worktree, not a placeholder."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-9-abcd1234")
    # A dangling symlink stats as OSError inside the size walk: the size
    # is journal metadata, never a gate — the removal still happens.
    (worktree / "dangling.lnk").symlink_to(worktree / "missing-target")
    _stub_closed(monkeypatch, _closed(9, hours_ago=100))
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.reclaim_released_worktrees(_config(repo), now=NOW)
    freed = next(
        int(text.split("freed=")[1].split()[0])
        for record in caplog.records
        if "worktree_reclaimed" in (text := record.getMessage())
    )
    assert freed >= 10
    assert not worktree.exists()


def test_keeps_open_issue_worktree(tmp_path, monkeypatch):
    """Acceptance: an OPEN Issue's worktree is NEVER deleted — the Issue
    is absent from the closed map, so the scene stays for its run."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-10-abcd1234")
    _stub_closed(monkeypatch)  # no closed Issues at all
    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(worktree) in _registered(repo)


def test_keeps_worktree_within_retention_window(tmp_path, monkeypatch):
    """An Issue closed 1h ago stays far inside the 72h window: keep the
    scene for post-incident inspection (the Issue's explicit demand)."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-11-abcd1234")
    _stub_closed(monkeypatch, _closed(11, hours_ago=1))
    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(worktree) in _registered(repo)


def test_keeps_worktree_of_this_process_active_run(
    tmp_path, monkeypatch, bind_run_id,
):
    """The Issue's run_id criterion: a worktree held by THIS process's
    bound run is never reclaimed, even when its Issue reads closed."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-12-abcd1234")
    _stub_closed(monkeypatch, _closed(12, hours_ago=100))
    bind_run_id("abcd1234")
    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(worktree) in _registered(repo)


def test_keeps_worktree_bound_as_active_scene(tmp_path, monkeypatch):
    """The stop-scene binding (Issue #48) is a second active-run guard:
    the exact worktree path of the in-flight delivery is never reclaimed
    (an external takeover checks out a path whose name is not derived
    from the run id)."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-12-abcd1234")
    _stub_closed(monkeypatch, _closed(12, hours_ago=100))
    monkeypatch.setattr(journal, "_ACTIVE_RUN", {"worktree": str(worktree)},
    )
    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(worktree) in _registered(repo)


@pytest.mark.parametrize(
    "labels",
    [
        [IN_PROGRESS_LABEL],
        [PR_OPENED_LABEL],
        [FIX_NEEDED_LABEL],
        [],  # a closed Issue whose labels a human already removed
        # The production examples of Issue #2447: closed, no terminal
        # label, stale in-flight/queue labels left behind forever.
        [READY_LABEL, PR_OPENED_LABEL],
        [READY_LABEL, FIX_NEEDED_LABEL],
        # And a terminal label beside a stale in-flight one.
        [MERGED_LABEL, IN_PROGRESS_LABEL],
        [BLOCKED_LABEL, FIX_NEEDED_LABEL],
    ],
    ids=[
        "in-progress", "pr-opened", "fix-needed", "no-labels",
        "ready+pr-opened", "ready+fix-needed",
        "merged+in-progress", "blocked+fix-needed",
    ],
)
def test_labels_never_decide_reclamation(tmp_path, monkeypatch, labels):
    """Issue #2447: ONE rule decides — the Issue has been closed past the
    retention window. Labels no longer protect a scene: a closed Issue is
    never resumed, so its stale labels (an in-flight one included) would
    keep the worktree on disk forever."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-13-abcd1234")
    _stub_closed(
        monkeypatch, _closed(13, hours_ago=100, labels=labels),
    )
    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(worktree) not in _registered(repo)


def test_reclaims_everything_installed_inside_the_worktree(
    tmp_path, monkeypatch,
):
    """Issue #2447: installed content goes with the worktree — the removal
    is the whole directory (git worktree remove --force), so a heavy
    untracked tree such as node_modules is freed with it."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-17-abcd1234")
    installed = worktree / "node_modules" / "pkg" / "index.js"
    installed.parent.mkdir(parents=True)
    installed.write_text("x" * 64, encoding="utf-8")
    _stub_closed(
        monkeypatch,
        _closed(17, hours_ago=100, labels=[READY_LABEL, PR_OPENED_LABEL]),
    )
    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert not worktree.exists()
    assert not installed.exists()


def test_default_retention_window_is_seven_days(tmp_path, monkeypatch):
    """Acceptance 4: with no explicit worktree_retain_hours, a scene
    closed 6 days ago is kept and one closed 8 days ago is removed."""
    repo = _git_repo(tmp_path / "repo")
    inside = _register(repo, "orbi-owner-repo-issue-30-aaaa1111")
    outside = _register(repo, "orbi-owner-repo-issue-31-bbbb2222")
    _stub_closed(
        monkeypatch,
        _closed(30, hours_ago=6 * 24, labels=[PR_OPENED_LABEL]),
        _closed(31, hours_ago=8 * 24, labels=[PR_OPENED_LABEL]),
    )
    # The real user path: a deploy-home orbi.toml with no
    # worktree_retain_hours line, loaded by the engine at start.
    config_path = repo / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nrepo_dir = "."\n',
        encoding="utf-8",
    )
    config = config_domain.load_config(config_path)
    assert config.worktree_retain_hours == 168.0
    runner.reclaim_released_worktrees(config, now=NOW)
    registered = _registered(repo)
    assert str(inside) in registered
    assert str(outside) not in registered


@pytest.mark.parametrize("terminal", [MERGED_LABEL, BLOCKED_LABEL])
def test_reclaims_closed_issue_with_terminal_label(
    tmp_path, monkeypatch, terminal,
):
    """A closed Issue with only a terminal label is reclaimable."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-16-abcd1234")
    _stub_closed(monkeypatch, _closed(16, hours_ago=100, labels=[terminal]))
    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(worktree) not in _registered(repo)


def test_candidate_lifecycle_never_reads_the_limit_1000_history(
    tmp_path, monkeypatch,
):
    """Issue #2744: two ticks with the same local candidate set issue no
    closed-Issue `--limit 1000` list — only the candidate Issue read. The
    candidate appearing, closing past the window and reopening is still
    reconciled exactly as before."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-9-abcd1234")
    issue = {"number": 9, "state": "OPEN", "closedAt": None, "labels": []}
    calls: list[list[str]] = []
    real_run = seam.run_command

    def run(command, **kwargs):
        calls.append(list(command))
        if command_is(command, "gh", "issue", "view"):
            return json.dumps(issue)
        return real_run(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", run)

    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(worktree) in _registered(repo)
    issue_reads = [
        command for command in calls
        if command_is(command, "gh", "issue", "view")
    ]
    assert len(issue_reads) == 2, calls
    assert not any(
        command_is(command, "gh", "issue", "list") for command in calls
    ), calls

    issue.update(
        state="CLOSED",
        closedAt=(NOW - timedelta(hours=100)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(worktree) not in _registered(repo)
    assert not worktree.exists()

    reopened = _register(repo, "orbi-owner-repo-issue-9-efgh5678")
    issue["state"] = "OPEN"
    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(reopened) in _registered(repo)


def test_skips_unrecognized_names_and_unconfigured_slugs(
    tmp_path, monkeypatch,
):
    """Only orbi's own naming for the CONFIGURED source repos is ever
    touched: a foreign worktree and an old-slug worktree (a repo renamed
    long ago, Issue #219) stay."""
    repo = _git_repo(tmp_path / "repo")
    foreign = _register(repo, "my-own-worktree")
    old_slug = _register(repo, "orbi-owner-oldrepo-issue-9-abcd1234")
    _stub_closed(monkeypatch, _closed(9, hours_ago=100))
    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(foreign) in _registered(repo)
    assert str(old_slug) in _registered(repo)


def test_same_issue_number_in_two_source_repos_is_not_crossed(
    tmp_path, monkeypatch,
):
    """The closed-Issue read is matched per (source repo, number), never
    by number alone: two configured repos can carry the same Issue
    number, and one repo's closed #9 must never answer for the other
    repo's still-open #9 (an open Issue's scene is never deleted)."""
    repo = _git_repo(tmp_path / "repo")
    closed_one = _register(repo, "orbi-owner-one-issue-9-aaaaaaaa")
    open_two = _register(repo, "orbi-owner-two-issue-9-bbbbbbbb")

    def fake_issue_view(number, fields, *, repo=None, **kwargs):
        assert int(number) == 9
        assert "closedAt" in fields and "labels" in fields
        if repo == "owner/one":
            return _closed(9, hours_ago=100)
        assert repo == "owner/two"
        return {"number": 9, "state": "OPEN", "closedAt": None, "labels": []}

    monkeypatch.setattr(seam, "issue_view", fake_issue_view)
    config = _config(repo)
    config = dataclasses.replace(config, source_repos=["owner/one", "owner/two"])
    runner.reclaim_released_worktrees(config, now=NOW)
    assert str(closed_one) not in _registered(repo)
    assert str(open_two) in _registered(repo)


def _rate_limited_closed_read(real_run, refused: list, reset_calls: list):
    def run(command, **kwargs):
        if command_is(command, "gh", "issue", "view"):
            refused.append(list(command))
            raise subprocess.CalledProcessError(
                1, command,
                stderr="GraphQL: API rate limit already exceeded for user ID 1.",
            )
        if command_is(command, "gh", "api", "rate_limit"):
            reset_calls.append(list(command))
            return json.dumps({"resources": {
                "core": {"reset": 1900000000},
                "graphql": {"reset": 1900000000},
            }})
        return real_run(command, **kwargs)
    return run


def test_primary_rate_limit_on_the_closed_issue_read_propagates(
    tmp_path, monkeypatch,
):
    """Issue #2717: the reclamation read is a preflight cleanup read; its
    primary-limit refusal stops the tick instead of warning and returning."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-9-abcd1234")
    real_run = seam.run_command
    refused: list = []
    reset_calls: list = []
    install_run_command(
        monkeypatch, _rate_limited_closed_read(real_run, refused, reset_calls),
    )
    with pytest.raises(gh_rate_limit.GitHubRateLimited) as caught:
        runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert len(refused) == 1, refused
    assert reset_calls == [["gh", "api", "rate_limit"]]
    assert caught.value.reset == 1900000000
    assert str(worktree) in _registered(repo)


def test_preflight_lets_a_worktree_reclaim_primary_limit_reach_the_tick(
    tmp_path, monkeypatch,
):
    """Issue #2717: the preflight caller does not swallow the dedicated
    failure after the reclamation re-raises it."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-9-abcd1234")
    real_run = seam.run_command
    refused: list = []
    reset_calls: list = []
    install_run_command(
        monkeypatch, _rate_limited_closed_read(real_run, refused, reset_calls),
    )
    with pytest.raises(gh_rate_limit.GitHubRateLimited):
        runner._preflight(_preflight_config(repo))
    assert len(refused) == 1, refused
    assert str(worktree) in _registered(repo)


def test_main_ends_cleanly_when_preflight_worktree_read_is_rate_limited(
    tmp_path, monkeypatch, caplog,
):
    """Issue #2717: the real tick exits 0 on a preflight cleanup refusal,
    leaving the worktree and every Issue untouched."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-9-abcd1234")
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    for name in ("prompt.md", "prompt_review.md"):
        (prompts / name).write_text("prompt", encoding="utf-8")
    config = tmp_path / "orbi.toml"
    config.write_text(
        f'source_repos = ["owner/repo"]\nrepo_dir = "{repo}"\n'
        f'deploy_home = "{tmp_path}"\n',
        encoding="utf-8",
    )
    real_run = seam.run_command
    refused: list = []
    reset_calls: list = []
    install_run_command(
        monkeypatch, _rate_limited_closed_read(real_run, refused, reset_calls),
    )
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        assert runner.main(["--config", str(config)]) == 0
    assert len(refused) == 1, refused
    assert str(worktree) in _registered(repo)
    assert "github_rate_limited" in caplog.text


def test_read_failure_removes_nothing_and_warns(tmp_path, monkeypatch, caplog):
    """The GitHub read is the safe direction: when it fails, NOTHING is
    removed and the tick continues (宁可不删，不可误删)."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-9-abcd1234")

    def failing_issue_view(number, fields, *, repo=None, **kwargs):
        raise RuntimeError("gh is down")

    monkeypatch.setattr(seam, "issue_view", failing_issue_view)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(worktree) in _registered(repo)
    assert any(
        "worktree_reclaim_failed" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize("stderr", [
    "GraphQL: Could not resolve to an Issue with the number of 1.",
    "GraphQL: Could not resolve to an issue or pull request with the "
    "number of 1. (repository.issue)",
])
def test_missing_issue_keeps_its_worktree_and_reclaims_the_others(
    tmp_path, monkeypatch, caplog, stderr,
):
    """Issue #2751: one deleted/transferred ticket no longer stops the pass.

    Its worktree stays (the closing time cannot be read), the other closed
    ticket's worktree is removed, and the journal names the missing Issue
    and its kept worktree."""
    repo = _git_repo(tmp_path / "repo")
    missing = _register(repo, "orbi-owner-repo-issue-1-aaaa1111")
    closed = _register(repo, "orbi-owner-repo-issue-2-bbbb2222")
    closed_issue = _closed(2, hours_ago=100)
    real_run = seam.run_command

    def run(command, **kwargs):
        if command_is(command, "gh", "issue", "view"):
            if command[3] == "1":
                raise subprocess.CalledProcessError(
                    1, command, stderr=stderr,
                )
            assert command[3] == "2"
            return json.dumps(closed_issue)
        return real_run(command, **kwargs)

    install_run_command(monkeypatch, run)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.reclaim_released_worktrees(_config(repo), now=NOW)

    assert str(missing) in _registered(repo)
    assert str(closed) not in _registered(repo)
    assert not closed.exists()
    journal_text = "\n".join(
        record.getMessage() for record in caplog.records
    )
    assert "worktree_reclaim_missing_issue" in journal_text
    assert "issue=1" in journal_text
    assert "repo=owner/repo" in journal_text
    assert str(missing) in journal_text
    assert "worktree_reclaimed count=1" in journal_text


@pytest.mark.parametrize("stderr", [
    "error connecting to api.github.com: dial tcp: i/o timeout",
    "HTTP 502: Bad Gateway",
    "gh: To use GitHub CLI in a GitHub Actions workflow, set the GH_TOKEN",
    "GraphQL: Could not resolve to a Repository with the name 'owner/repo'.",
])
def test_other_read_failures_remove_nothing_in_the_pass(
    tmp_path, monkeypatch, caplog, stderr,
):
    """Acceptance 3: network, 5xx, auth and an unresolvable repository still
    abort the whole pass and remove nothing."""
    repo = _git_repo(tmp_path / "repo")
    first = _register(repo, "orbi-owner-repo-issue-1-aaaa1111")
    second = _register(repo, "orbi-owner-repo-issue-2-bbbb2222")
    closed_issue = _closed(1, hours_ago=100)
    real_run = seam.run_command

    def run(command, **kwargs):
        if command_is(command, "gh", "issue", "view"):
            if command[3] == "2":
                raise subprocess.CalledProcessError(
                    1, command, stderr=stderr,
                )
            assert command[3] == "1"
            return json.dumps(closed_issue)
        return real_run(command, **kwargs)

    install_run_command(monkeypatch, run)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(first) in _registered(repo)
    assert str(second) in _registered(repo)
    assert any(
        "worktree_reclaim_failed" in record.getMessage()
        and "removing nothing" in record.getMessage()
        for record in caplog.records
    )


def test_single_removal_failure_warns_and_continues(
    tmp_path, monkeypatch, caplog,
):
    """One unremovable worktree (permissions, occupied) is a warning with
    the path; the remaining candidates are still reclaimed and the tick
    continues."""
    repo = _git_repo(tmp_path / "repo")
    stuck = _register(repo, "orbi-owner-repo-issue-20-11111111")
    other = _register(repo, "orbi-owner-repo-issue-21-22222222")
    _stub_closed(
        monkeypatch, _closed(20, hours_ago=100), _closed(21, hours_ago=90),
    )
    real_run_command = runner.run_command

    def run_command(command, **kwargs):
        if command[:3] == ["git", "worktree", "remove"] \
                and command[-1] == str(stuck):
            raise RuntimeError("boom")
        return real_run_command(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", run_command)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(stuck) in _registered(repo)
    assert str(other) not in _registered(repo)
    failure = [
        record.getMessage() for record in caplog.records
        if "worktree_reclaim_failed" in record.getMessage()
    ]
    assert any(str(stuck) in text and "boom" in text for text in failure)
    reclaimed = [
        record.getMessage() for record in caplog.records
        if "worktree_reclaimed" in record.getMessage()
    ]
    assert any("count=1" in text for text in reclaimed)


def test_per_tick_cap_reclaims_oldest_closed_first(tmp_path, monkeypatch):
    """The pass is bounded: at most 25 removals per tick, oldest-closed
    first, so a 275-worktree backlog drains over ticks deterministically
    and one tick can never spend unbounded time on `rm -rf`."""
    repo = _git_repo(tmp_path / "repo")
    kept = {}
    for number in range(1, 28):
        name = f"orbi-owner-repo-issue-{number}-{number:08x}"
        kept[number] = _register(repo, name)
    _stub_closed(
        monkeypatch, *(
            # Issue 1 closed longest ago ... Issue 27 closed most recently.
            _closed(number, hours_ago=200 - number * 5)
            for number in range(1, 28)
        ),
    )
    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    registered = _registered(repo)
    removed = [
        number for number in range(1, 28)
        if str(kept[number]) not in registered
    ]
    assert removed == list(range(1, 26))


def test_reclaims_a_closedat_written_in_another_offset(tmp_path, monkeypatch):
    """Issue #2398: the same instant in a `+08:00` closedAt is the same
    retention window — the offset is not read as different digits."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-21-abcd1234")
    closed_at = (NOW - timedelta(hours=100)).astimezone(
        timezone(timedelta(hours=8)),
    ).strftime("%Y-%m-%dT%H:%M:%S+08:00")
    _stub_closed(monkeypatch, {"number": 21, "state": "CLOSED",
                                "closedAt": closed_at, "labels": []})
    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(worktree) not in _registered(repo)


@pytest.mark.parametrize(
    "closed_at",
    [None, "2026-06-01T00:00:00"],  # missing / naive (no timezone anchor)
    ids=["missing", "naive"],
)
def test_keeps_worktree_with_unusable_closedat(
    tmp_path, monkeypatch, caplog, closed_at,
):
    """A closed Issue without a parsable or timezone-anchored closedAt
    has no trustworthy window anchor: skip it (never guess)."""
    repo = _git_repo(tmp_path / "repo")
    worktree = _register(repo, "orbi-owner-repo-issue-14-abcd1234")
    _stub_closed(
        monkeypatch,
        {"number": 14, "state": "CLOSED", "closedAt": closed_at, "labels": []},
    )
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert str(worktree) in _registered(repo)


def test_noop_without_worktrees_directory(tmp_path, monkeypatch):
    """A deployment without any worktrees makes no GitHub read at all."""
    repo = _git_repo(tmp_path / "repo")
    called = []
    monkeypatch.setattr(seam, "issue_view",
        lambda *a, **k: called.append(a) or {},
    )
    runner.reclaim_released_worktrees(_config(repo), now=NOW)
    assert called == []


# --- Issue #760: the retention window is configurable ------------------------

def test_load_config_defaults_worktree_retain_hours_to_168(tmp_path):
    """Omitted -> 168 hours (Issue #2447): one rule, seven days after the
    Issue closes, whatever its labels."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    assert config_domain.load_config(config_path).worktree_retain_hours == 168.0


def test_load_config_reads_explicit_worktree_retain_hours(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nworktree_retain_hours = 24\n',
        encoding="utf-8",
    )
    assert config_domain.load_config(config_path).worktree_retain_hours == 24.0


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("true", "not a boolean"),
        ("0", "positive"),
        ("-1", "positive"),
        ("nan", "finite"),
        ("inf", "finite"),
        ('"72"', "number"),
    ],
)
def test_load_config_rejects_invalid_worktree_retain_hours(
    tmp_path, value, reason,
):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\n'
        f"worktree_retain_hours = {value}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as excinfo:
        config_domain.load_config(config_path)
    assert "worktree_retain_hours" in str(excinfo.value)
    assert reason in str(excinfo.value)


# --- Issue #760: the preflight wiring (beside the unit-drift check) ----------

def _preflight_config(tmp_path) -> dict:
    """The keys `_preflight` itself reads (every gate it calls is stubbed
    by conftest or by the test)."""
    return config_domain.RunnerConfig(source_repos=("owner/repo",), active_milestone=None, repo_dir=tmp_path, deploy_home=tmp_path, git_transport="ssh", max_concurrency=1)


def test_preflight_runs_the_reclamation(tmp_path, monkeypatch):
    """The tick start calls the reclamation with the effective config,
    beside `check_unit_drift` (Issue #760: NOT a manual command)."""
    config = _preflight_config(tmp_path)
    calls = []
    monkeypatch.setattr(
        runner, "reclaim_released_worktrees",
        lambda config: calls.append(config),
    )
    runner._preflight(config)
    assert calls == [config]


def test_preflight_reclaim_failure_never_fails_the_start(
    tmp_path, monkeypatch, caplog,
):
    """The reclamation is a pure bypass (Issue #79 discipline): a failure
    logs `worktree_reclaim_failed` and the tick start continues."""
    config = _preflight_config(tmp_path)

    def failing_reclaim(config):
        raise RuntimeError("disk gone")

    monkeypatch.setattr(runner, "reclaim_released_worktrees", failing_reclaim)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        runner._preflight(config)
    assert any(
        "worktree_reclaim_failed" in record.getMessage()
        for record in caplog.records
    )

# --- Issue #2175: retained terminally failed worktrees ----------------------
#
# A terminal `ai-blocked` delivery used to remove its worktree unconditionally,
# so a failed attempt's uncommitted candidate, its Pi session, its
# `.orbi/test.log` and its plan were gone before a human could look. The
# host-only `keep_failed_worktrees` key (default ON) keeps that scene: the
# stable delivery branch is detached (so a retry can create its own worktree on
# it) and the directory stays until the existing reclamation pass removes it
# after the Issue is closed and `worktree_retain_hours` has passed.


def _delivery_worktree(repo: Path, name: str, branch: str, *,
                       create_branch: bool = True) -> Path:
    """A worktree on the STABLE delivery branch — the real failed scene."""
    worktrees = repo / ".worktrees"
    worktrees.mkdir(exist_ok=True)
    target = worktrees / name
    args = (
        ["-b", branch, str(target), "HEAD"] if create_branch
        else [str(target), branch]
    )
    subprocess.run(
        ["git", "worktree", "add", "-q", *args],
        cwd=repo, check=True, capture_output=True,
    )
    return target


def _head(path: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _branch_of(path: Path) -> str | None:
    """The branch checked out at `path`, or None when HEAD is detached."""
    result = subprocess.run(
        ["git", "-C", str(path), "symbolic-ref", "-q", "--short", "HEAD"],
        capture_output=True, text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _seed_failed_scene(wt: Path) -> None:
    """The evidence a failed attempt leaves: candidate code, session, log."""
    (wt / "candidate.py").write_text("work in progress\n", encoding="utf-8")
    (wt / ".pi-session").mkdir()
    (wt / ".pi-session" / "session.jsonl").write_text("{}\n", encoding="utf-8")
    (wt / ".orbi").mkdir()
    (wt / ".orbi" / "test.log").write_text("exit=1\n", encoding="utf-8")
    (wt / ".orbi" / "plan.md").write_text("plan\n", encoding="utf-8")


def _write_state(worktree: Path, run_id: str, created_at: str) -> None:
    """Write one scene's run-state.json with an explicit start stamp."""
    (worktree / ".orbi").mkdir(parents=True, exist_ok=True)
    (worktree / ".orbi" / "run-state.json").write_text(
        json.dumps({
            "run_id": run_id, "issue": 4, "repo": "owner/repo",
            "branch": "orbi/owner-repo-issue-4",
            "worktree": str(worktree), "created_at": created_at,
        }),
        encoding="utf-8",
    )


def _run_ctx(wt: Path, run_id: str) -> runner.RunContext:
    return runner.RunContext(
        run_id=run_id, issue=4, branch="orbi/owner-repo-issue-4",
        worktree=wt, source_repo="owner/repo",
    )


def test_cleanup_task_worktree_retains_the_whole_scene_when_keep_is_on(
    tmp_path, caplog,
):
    """Acceptance 1: the terminal scene survives on disk with its
    uncommitted candidate, its session and its test output, on a DETACHED
    HEAD (so the stable branch is free for a retry), with one
    `worktree_retained` journal event carrying the retained head."""
    repo = _git_repo(tmp_path / "repo")
    wt = _delivery_worktree(
        repo, "orbi-owner-repo-issue-4-abc12345", "orbi/owner-repo-issue-4",
    )
    _seed_failed_scene(wt)
    head = _head(wt)

    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.cleanup_task_worktree(_run_ctx(wt, "abc12345"), repo, keep=True)

    assert wt.is_dir(), "the retained scene must stay on disk"
    assert (wt / "candidate.py").read_text(encoding="utf-8") == "work in progress\n"
    assert (wt / ".pi-session" / "session.jsonl").is_file()
    assert (wt / ".orbi" / "test.log").read_text(encoding="utf-8") == "exit=1\n"
    assert (wt / ".orbi" / "plan.md").is_file()
    assert _branch_of(wt) is None, "a retained scene sits on a detached HEAD"
    assert _head(wt) == head, "detaching must not move the retained head"
    retained = [
        record.getMessage() for record in caplog.records
        if "worktree_retained" in record.getMessage()
    ]
    assert len(retained) == 1, caplog.text
    for field in (
        "issue=4", "run_id=abc12345", f"worktree={wt}",
        "branch=orbi/owner-repo-issue-4", f"head={head}",
    ):
        assert field in retained[0], retained[0]
    assert "worktree_cleaned" not in caplog.text


def test_a_retry_creates_its_worktree_beside_the_retained_scene(tmp_path):
    """Acceptance 2: detaching freed the stable branch, so a NEW run of the
    same Issue creates its own worktree on it — and the retained scene's
    uncommitted candidate is still there afterwards."""
    from orbi import gitops

    repo = _git_repo(tmp_path / "repo")
    base_sha = _head(repo)
    old = _delivery_worktree(
        repo, "orbi-owner-repo-issue-4-abc12345",
        gitops.task_branch("owner/repo", 4),
    )
    _seed_failed_scene(old)
    runner.cleanup_task_worktree(_run_ctx(old, "abc12345"), repo, keep=True)

    new = gitops.create_worktree(repo, "owner/repo", 4, "def67890", base_sha)

    assert new.is_dir()
    assert new != old
    assert _branch_of(new) == gitops.task_branch("owner/repo", 4)
    assert (old / "candidate.py").is_file(), (
        "the old scene's uncommitted evidence must survive the retry"
    )
    assert (old / ".pi-session" / "session.jsonl").is_file()


def test_cleanup_task_worktree_removes_the_scene_when_keep_is_off(tmp_path):
    """Acceptance 4: `keep_failed_worktrees = false` is exactly today's
    behaviour — the directory is gone and git's metadata is pruned."""
    repo = _git_repo(tmp_path / "repo")
    wt = _delivery_worktree(
        repo, "orbi-owner-repo-issue-4-abc12345", "orbi/owner-repo-issue-4",
    )
    _seed_failed_scene(wt)

    runner.cleanup_task_worktree(_run_ctx(wt, "abc12345"), repo, keep=False)

    assert not wt.exists()
    assert str(wt) not in _registered(repo)


def test_worktree_resume_scene_picks_the_new_run_beside_a_retained_scene(
    tmp_path,
):
    """Acceptance 3: with a retained failed scene and an interrupted new run
    side by side, the resume is the NEW run — chosen by `created_at` in
    `run-state.json`, never by directory mtime (the detached checkout
    refreshes the retained directory's mtime)."""
    import json

    repo = _git_repo(tmp_path / "repo")
    old = _delivery_worktree(
        repo, "orbi-owner-repo-issue-4-abc12345",
        gitops.task_branch("owner/repo", 4),
    )
    _seed_failed_scene(old)
    _write_state(old, "abc12345", "2026-09-12T10:00:00Z")
    runner.cleanup_task_worktree(_run_ctx(old, "abc12345"), repo, keep=True)
    new = _delivery_worktree(
        repo, "orbi-owner-repo-issue-4-def67890",
        gitops.task_branch("owner/repo", 4), create_branch=False,
    )
    _write_state(new, "def67890", "2026-09-12T11:00:00Z")
    # The retained scene is the newest DIRECTORY (its detach and its later
    # evidence refresh came last): mtime is the wrong key here.
    os.utime(old, (2_000_000_000, 2_000_000_000))
    os.utime(new, (1_000_000_000, 1_000_000_000))

    scene = runner.worktree_resume_scene(repo, "owner/repo", 4)

    assert scene == ("def67890", new)


def test_reclaim_removes_a_retained_scene_of_a_closed_issue(
    monkeypatch, tmp_path,
):
    """Acceptance 5: the retained worktree of a closed Issue past
    `worktree_retain_hours` is removed by the existing reclamation pass —
    retention never leaks a scene forever."""
    repo = _git_repo(tmp_path / "repo")
    wt = _delivery_worktree(
        repo, "orbi-owner-repo-issue-4-abc12345", "orbi/owner-repo-issue-4",
    )
    _seed_failed_scene(wt)
    runner.cleanup_task_worktree(_run_ctx(wt, "abc12345"), repo, keep=True)
    assert wt.is_dir()
    _stub_closed(
        monkeypatch,
        {"number": 4, "state": "CLOSED",
         "closedAt": (NOW - timedelta(hours=100)).isoformat(),
         "labels": [{"name": BLOCKED_LABEL}]},
    )

    runner.reclaim_released_worktrees(_config(repo), now=NOW)

    assert not wt.exists(), "a closed Issue's retained scene is reclaimed"


# --- Issue #2175: the host-only retention key -------------------------------

def _config_file(tmp_path: Path, extra: str = "") -> Path:
    path = tmp_path / "orbi.toml"
    path.write_text(
        'source_repos = ["owner/repo"]\n' + extra, encoding="utf-8",
    )
    return path


def test_load_config_defaults_keep_failed_worktrees_to_on(tmp_path):
    """Acceptance 6: no `keep_failed_worktrees` line means ON — a failed
    attempt's evidence is kept unless the host opts out."""
    config = config_domain.load_config(_config_file(tmp_path))
    assert config.keep_failed_worktrees is True


def test_load_config_reads_explicit_keep_failed_worktrees(tmp_path):
    config = config_domain.load_config(
        _config_file(tmp_path, "keep_failed_worktrees = false\n"),
    )
    assert config.keep_failed_worktrees is False


@pytest.mark.parametrize("value", ['"true"', "1", "0", "[]"])
def test_load_config_rejects_a_non_boolean_keep_failed_worktrees(
    tmp_path, value,
):
    with pytest.raises(ValueError) as excinfo:
        config_domain.load_config(
            _config_file(tmp_path, f"keep_failed_worktrees = {value}\n"),
        )
    assert "keep_failed_worktrees must be a boolean" in str(excinfo.value)


def test_keep_failed_worktrees_is_host_only():
    """A repository policy may never decide that the host keeps disk."""
    from orbi.repo_config import HOST_ONLY_KEYS

    assert "keep_failed_worktrees" in HOST_ONLY_KEYS


# --- Issue #2397: one module for the worktree lifecycle ---------------------
#
# A failed task's scene used to be removed with `shutil.rmtree` followed by a
# GLOBAL `git worktree prune`. The prune rewrites the one `worktrees/` registry
# every worktree of the repository shares, so the fresh registration of a
# worktree another run is creating at that moment can be dropped (the `draft`
# path documents exactly that damage and never prunes). The scene is now
# removed with `git worktree remove --force` — its own registration only — and
# the delivery path never prunes.


def test_failed_cleanup_leaves_a_worktree_created_at_the_same_time_valid(
    tmp_path, monkeypatch,
):
    """Acceptance 1: cleanup of one scene while another worktree of the same
    repository is being created leaves that other worktree valid, and no
    global `git worktree prune` runs."""
    repo = _git_repo(tmp_path / "repo")
    failed = _delivery_worktree(
        repo, "orbi-owner-repo-issue-4-abc12345",
        gitops.task_branch("owner/repo", 4),
    )
    _seed_failed_scene(failed)
    other = repo / ".worktrees" / "orbi-owner-repo-issue-5-def67890"
    other_branch = gitops.task_branch("owner/repo", 5)
    head = _head(repo)
    commands = []
    real_run_command = runner.run_command

    def run(command, **kwargs):
        commands.append(list(command))
        if (
            command == ["git", "worktree", "remove", "--force", str(failed)]
            and not other.exists()
        ):
            # The other run registers ITS worktree exactly while this
            # cleanup is removing the failed one.
            subprocess.run(
                ["git", "worktree", "add", "-q", "-b", other_branch,
                 str(other), "HEAD"],
                cwd=repo, check=True, capture_output=True,
            )
            (other / "wip.txt").write_text("wip\n", encoding="utf-8")
        return real_run_command(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", run)

    runner.cleanup_task_worktree(_run_ctx(failed, "abc12345"), repo, keep=False)

    # The cleaned scene and its registration are gone ...
    assert not failed.exists()
    assert str(failed) not in _registered(repo)
    # ... and the worktree created while the cleanup ran is untouched.
    assert other.is_dir()
    assert str(other) in _registered(repo)
    assert _branch_of(other) == other_branch
    assert _head(other) == head
    assert (other / "wip.txt").read_text(encoding="utf-8") == "wip\n"
    assert subprocess.run(
        ["git", "-C", str(other), "status", "--porcelain"],
        check=True, capture_output=True, text=True,
    ).stdout == "?? wip.txt\n"
    # No global prune ran on the delivery path.
    assert not any("prune" in command for command in commands)


def test_creation_reclaim_and_status_share_the_one_worktree_parser(
    tmp_path, monkeypatch,
):
    """Acceptance 2: one parser feeds creation, reclaim and status.

    For the same repository, `gitops.list_worktrees` is the one reading of
    `git worktree list --porcelain`: creation (`create_release_worktree`)
    finds its scene in that set, reclamation decides from it, and the status
    attributions name exactly its task worktrees.
    """
    from orbi import status_observe as observe

    repo = _git_repo(tmp_path / "repo")
    base_sha = _head(repo)
    kept = _delivery_worktree(
        repo, "orbi-owner-repo-issue-21-aaaaaaaa",
        gitops.task_branch("owner/repo", 21),
    )
    released = _delivery_worktree(
        repo, "orbi-owner-repo-issue-22-bbbbbbbb",
        gitops.task_branch("owner/repo", 22),
    )
    parsed = {entry.path for entry in gitops.list_worktrees(repo)}
    assert parsed == {repo, kept, released}

    # Creation: the release worktree IS the parser's entry for its branch —
    # no second worktree is created beside it.
    assert gitops.create_release_worktree(
        repo, "owner/repo", 21, "aaaaaaaa", base_sha,
    ) == kept

    # Status: the attributions name exactly the parsed task worktrees.
    assert {
        tree.path for tree in observe.worktree_attributions(repo, "owner/repo")
    } == parsed - {repo}

    # Reclaim: the closed Issue's scene goes, the open one stays — the two
    # decisions are the same parser's set.
    _stub_closed(monkeypatch, _closed(22, hours_ago=100))
    runner.reclaim_released_worktrees(_config(repo), now=NOW)

    assert not released.exists()
    assert kept.is_dir()
    assert {entry.path for entry in gitops.list_worktrees(repo)} == {
        repo, kept,
    }


# --- Issue #2694: a retained terminal scene never authorizes a restart ------


def _run_state_scene(
    repo: Path, issue: int, run_id: str, *, branch_create: bool = True,
) -> tuple[Path, RunContext]:
    branch = gitops.task_branch("owner/repo", issue)
    worktree = _delivery_worktree(
        repo, f"orbi-owner-repo-issue-{issue}-{run_id}", branch,
        create_branch=branch_create,
    )
    ctx = RunContext(
        run_id=run_id, issue=issue, branch=branch,
        worktree=worktree, source_repo="owner/repo",
    )
    run_state.write_run_state(ctx)
    return worktree, ctx


def _started(run_id: str) -> str:
    return (
        f"<!-- orbi:run={run_id} -->\n"
        "<!-- orbi:comment=started -->\n"
        "**Orbi started Pi:** run details"
    )


def _ended(run_id: str, kind: str) -> str:
    return (
        f"<!-- orbi:run={run_id} -->\n"
        f"<!-- orbi:comment={kind} -->\ndetail"
    )


def test_restart_scan_skips_retained_scene_with_another_deployments_retry(
    tmp_path, monkeypatch, caplog,
):
    """Issue #2694: with only A's retained failed attempt on disk and B's
    live retry on GitHub, A skips the Issue before any write, comment,
    model call or push, and the retained evidence is unchanged."""
    repo = _git_repo(tmp_path / "repo")
    worktree, ctx = _run_state_scene(repo, 5, "aaaa1111")
    (worktree / "unfinished-change.txt").write_text("local edit")

    worktree_retention.cleanup_task_worktree(ctx, repo, keep=True)
    fake = FakeGh("owner/repo", login="selfhosted")
    fake.add_issue(5, labels=("ai-in-progress",))
    fake.comment(5, _started("aaaa1111"), login="selfhosted")
    fake.comment(5, _ended("aaaa1111", "failure"), login="selfhosted")
    monkeypatch.setattr(seam, "run_command", fake)
    fake.comment(5, _started("bbbb2222"), login="cloud")
    state_before = (worktree / ".orbi" / "run-state.json").read_text()
    before_commands = len(fake.commands)

    with caplog.at_level(logging.INFO):
        picked = claim.pick_in_progress_issue(
            "owner/repo", repo / "slots", 1, repo_dir=repo,
        )

    assert picked is None
    assert "restart_scan_skipped" in caplog.text
    assert "issue=5" in caplog.text
    assert "terminally_retained" in caplog.text
    writes = [
        command for command in fake.commands[before_commands:]
        if command[:3] in (["gh", "issue", "edit"], ["gh", "issue", "comment"])
    ]
    assert writes == []
    assert (worktree / "unfinished-change.txt").read_text() == "local edit"
    assert (worktree / ".orbi" / "run-state.json").read_text() == state_before
    # The dispatch-side shared lookup agrees: this is not a resumable scene.
    assert runner.worktree_resume_scene(repo, "owner/repo", 5) is None


def test_restart_scan_keeps_looking_past_a_retained_scene(
    tmp_path, monkeypatch,
):
    """Issue #2694: the retained skip must not hide another eligible local
    interruption later in the same scan page."""
    repo = _git_repo(tmp_path / "repo")
    worktree, ctx = _run_state_scene(repo, 5, "aaaa1111")
    worktree_retention.cleanup_task_worktree(ctx, repo, keep=True)
    other, _ = _run_state_scene(repo, 6, "cccc3333")

    fake = FakeGh("owner/repo", login="selfhosted")
    fake.add_issue(6, labels=("ai-in-progress",))
    fake.add_issue(5, labels=("ai-in-progress",))
    monkeypatch.setattr(seam, "run_command", fake)

    picked = claim.pick_in_progress_issue(
        "owner/repo", repo / "slots", 1, repo_dir=repo,
    )

    assert picked is not None and picked["number"] == 6
    assert runner.worktree_resume_scene(repo, "owner/repo", 6) == (
        "cccc3333", other,
    )
    assert runner.worktree_resume_scene(repo, "owner/repo", 5) is None


def test_restart_lookup_resumes_a_local_interruption_beside_a_retained_scene(
    tmp_path,
):
    """Issue #2694: an older retained failed attempt never outranks the
    untouched interrupted run; the original run id and worktree resume."""
    repo = _git_repo(tmp_path / "repo")
    old, old_ctx = _run_state_scene(repo, 5, "aaaa1111")
    worktree_retention.cleanup_task_worktree(old_ctx, repo, keep=True)
    current, _ = _run_state_scene(repo, 5, "bbbb2222", branch_create=False)
    (current / "unfinished-change.txt").write_text("keep me")
    old_before = sorted(p.name for p in old.iterdir())

    scene = runner.worktree_resume_scene(repo, "owner/repo", 5)

    assert scene == ("bbbb2222", current)
    assert sorted(p.name for p in old.iterdir()) == old_before
    assert (current / "unfinished-change.txt").read_text() == "keep me"


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_restart_lookup_keeps_the_missing_or_corrupt_state_diagnostic(
    tmp_path, damage,
):
    """Issue #2694: a genuine local interruption with missing or corrupt
    run state still fails fast with the concrete worktree path."""
    repo = _git_repo(tmp_path / "repo")
    worktree, _ = _run_state_scene(repo, 7, "dddd7777")
    state_path = run_state.run_state_path(worktree)
    if damage == "missing":
        state_path.unlink()
    else:
        state_path.write_text("{not json", encoding="utf-8")

    with pytest.raises(RuntimeError, match="run state") as excinfo:
        runner.worktree_resume_scene(repo, "owner/repo", 7)
    assert str(worktree) in str(excinfo.value)
