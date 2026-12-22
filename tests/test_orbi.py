from orbi import config as config_domain
import inspect
import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import dataclasses

import orbi.pi_activity as pi_activity
import orbi.runner as runner
import orbi.cli as orbi
import orbi.cli_commands as cli_commands
import orbi.cli_doctor as cli_doctor
import orbi.github as github
import orbi.cli_status as cli_status
import orbi.installed_units as installed_units
import orbi.scheduler as scheduler
import orbi.session_command as session_command
import orbi.source_pool as source_pool
import orbi.claim as claim_domain
import orbi.status_observe as observe
from seam import seam
from tests.fakes.github import FakeGh, no_current_issue

# The systemd-shape deployment/setup contract, pinned to the systemd
# impl on every host (the conftest fixture documents the seam).
pytestmark = pytest.mark.usefixtures("systemd_scheduler")


def _write_prompts(tmp_path):
    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    for name in ("prompt.md", "prompt_review.md"):
        (prompts / name).write_text("prompt", encoding="utf-8")


def test_issue_number_extracts_number_from_github_url():
    assert github.issue_number_from_url(
        "https://github.com/owner.invalid/repo/issues/3"
    ) == 3


def test_issue_number_rejects_url_without_issue_number():
    with pytest.raises(ValueError, match="no issue number"):
        github.issue_number_from_url("https://github.com/owner.invalid/repo")


def test_create_issue_runs_gh_issue_create_and_returns_its_number(monkeypatch):
    """The ONE creation leaf (Issue #2394): the `gh issue create` argv and
    the number parsed out of the URL gh prints."""
    calls = []
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: calls.append(command)
        or "https://github.com/owner.invalid/repo/issues/13",
    )
    number = github.create_issue(
        "owner.invalid/repo", title="New task", body="Do it",
    )
    assert number == 13
    assert calls == [[
        "gh", "issue", "create", "--repo", "owner.invalid/repo",
        "--title", "New task", "--body", "Do it",
    ]]


def test_dispatch_issue_creates_issue_and_adds_ai_ready(monkeypatch):
    gh = FakeGh("owner.invalid/repo")
    monkeypatch.setattr(seam, "run_command", gh)
    url = cli_commands.dispatch_issue("owner.invalid/repo", "New task", "Do it")
    number, issue = next(iter(gh.issues.items()))
    assert url == f"https://github.com/owner.invalid/repo/issues/{number}"
    assert issue["title"] == "New task"
    assert issue["body"] == "Do it"
    assert issue["labels"] == ["ai-ready"]


def test_dispatch_issue_uses_english_first_body_when_body_is_omitted(monkeypatch):
    gh = FakeGh("owner.invalid/repo")
    monkeypatch.setattr(seam, "run_command", gh)
    cli_commands.dispatch_issue("owner.invalid/repo", "English task", "")
    body = next(iter(gh.issues.values()))["body"]
    assert body.startswith("## User outcome")
    assert all(section in body for section in (
        "## Preconditions", "## Acceptance", "## Evidence",
    ))


def test_dispatch_issue_propagates_create_failure(monkeypatch):
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: (_ for _ in ()).throw(
            runner.subprocess.CalledProcessError(1, command, stderr="nope"),
        ),
    )
    with pytest.raises(runner.subprocess.CalledProcessError):
        cli_commands.dispatch_issue("owner.invalid/repo", "t", "b")


def test_list_labeled_issues_queries_github_with_label_and_state(monkeypatch):
    issue = {"number": 3, "title": "task", "url": "u"}
    calls = []
    monkeypatch.setattr(seam, "run_command",
        lambda command, **kwargs: calls.append(command)
        or json.dumps([issue]),
    )
    issues = cli_status.list_labeled_issues(
        "owner.invalid/repo", "ai-in-progress", state="open",
    )
    assert issues == [issue]
    assert calls == [[
        "gh", "issue", "list", "--repo", "owner.invalid/repo",
        "--state", "open", "--search", "label:ai-in-progress",
        "--json", "number,title,url,state", "--limit", "1",
    ]]


def test_list_labeled_issues_returns_empty_list_when_idle(monkeypatch):
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: "[]")
    assert cli_status.list_labeled_issues("owner.invalid/repo", "ai-ready") == []


def test_current_issue_returns_first_in_progress_issue(monkeypatch):
    issue = {"number": 3, "title": "task", "url": "u"}
    monkeypatch.setattr(
        cli_status, "list_labeled_issues",
        lambda repo, label, state="open": [issue] if label == "ai-in-progress" else [],
    )
    assert cli_status.current_issue("owner.invalid/repo") == issue


def test_current_issue_returns_none_when_idle(monkeypatch):
    monkeypatch.setattr(cli_status, "list_labeled_issues", lambda *a, **k: [])
    assert cli_status.current_issue("owner.invalid/repo") is None


def test_ready_issue_runs_the_claim_searches_under_the_status_bound(
        monkeypatch):
    """The ready decision has ONE owner (Issue #1773): the CLI issues the
    claim's own searches — never a query of its own — and keeps the
    status read bound (Issue #1668)."""
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs.get("timeout")))
        return "[]"

    monkeypatch.setattr(seam, "run_command", fake_run)
    config = config_domain.RunnerConfig(active_milestone="v1.0")
    assert cli_status.ready_issue("owner.invalid/repo", config) is None
    searches = [
        command[command.index("--search") + 1]
        for command, _ in calls
        if "--search" in command
    ]
    assert len(searches) == 1
    assert searches[0].startswith("label:ai-ready,ai-in-progress,")
    assert "milestone:" not in searches[0]
    assert {timeout for _, timeout in calls} == {
        observe.STATUS_READ_TIMEOUT_SECONDS,
    }


def test_ready_issue_builds_no_search_of_its_own():
    """Criterion #1773: no second ready query lives in the CLI."""
    source = inspect.getsource(cli_status.ready_issue)
    assert "label:" not in source


def test_ready_issue_returns_none_when_idle(monkeypatch):
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: "[]")
    assert cli_status.ready_issue(
        "owner.invalid/repo", config_domain.RunnerConfig(),
    ) is None


def test_recent_result_returns_newest_pr_opened_or_blocked_issue(monkeypatch):
    pr_opened = {"number": 2, "title": "done", "url": "u2", "state": "CLOSED"}
    blocked = {"number": 5, "title": "stuck", "url": "u5", "state": "OPEN"}
    calls = []

    def fake_list(repo, label, state="open", timeout=None):
        calls.append((label, state))
        if label == "ai-pr-opened":
            return [pr_opened]
        if label in ("ai-fix-needed", "ai-merged"):
            return []
        return [blocked]

    monkeypatch.setattr(cli_status, "list_labeled_issues", fake_list)
    assert cli_status.recent_result("owner.invalid/repo") == blocked
    assert calls == [
        ("ai-pr-opened", "all"), ("ai-fix-needed", "all"),
        ("ai-merged", "all"), ("ai-blocked", "all"),
    ]


def test_recent_result_includes_fix_needed_issue(monkeypatch):
    """`ai-fix-needed` is a result state too: a delivery waiting for the
    Fixer shows up in the status report (Issue #45 round-5 review,
    Major 1)."""
    fix_needed = {"number": 7, "title": "fixing", "url": "u7", "state": "OPEN"}
    blocked = {"number": 5, "title": "stuck", "url": "u5", "state": "OPEN"}

    def fake_list(repo, label, state="open", timeout=None):
        if label == "ai-fix-needed":
            return [fix_needed]
        if label == "ai-blocked":
            return [blocked]
        return []

    monkeypatch.setattr(cli_status, "list_labeled_issues", fake_list)
    assert cli_status.recent_result("owner.invalid/repo") == fix_needed


def test_recent_result_includes_merged_issue(monkeypatch):
    """`ai-merged` is the success terminal state: a delivery the Runner
    merged itself shows up in the status result (Issue #34 round-1
    review, Major 3)."""
    merged = {"number": 8, "title": "shipped", "url": "u8", "state": "CLOSED"}
    blocked = {"number": 5, "title": "stuck", "url": "u5", "state": "OPEN"}

    def fake_list(repo, label, state="open", timeout=None):
        if label == "ai-merged":
            return [merged]
        if label == "ai-blocked":
            return [blocked]
        return []

    monkeypatch.setattr(cli_status, "list_labeled_issues", fake_list)
    assert cli_status.recent_result("owner.invalid/repo") == merged


def test_recent_result_prefers_pr_opened_when_newer(monkeypatch):
    pr_opened = {"number": 9, "title": "done", "url": "u9", "state": "OPEN"}
    blocked = {"number": 5, "title": "stuck", "url": "u5", "state": "OPEN"}

    def fake_list(repo, label, state="open", timeout=None):
        if label == "ai-pr-opened":
            return [pr_opened]
        if label in ("ai-fix-needed", "ai-merged"):
            return []
        return [blocked]

    monkeypatch.setattr(cli_status, "list_labeled_issues", fake_list)
    assert cli_status.recent_result("owner.invalid/repo") == pr_opened


def test_recent_result_returns_none_when_no_result(monkeypatch):
    monkeypatch.setattr(cli_status, "list_labeled_issues", lambda *a, **k: [])
    assert cli_status.recent_result("owner.invalid/repo") is None


def test_format_issue_shows_number_title_and_url():
    issue = {"number": 3, "title": "task", "url": "https://x/3"}
    assert cli_status.format_issue(issue) == "#3 task https://x/3"


def _raw_delivery_issue(number, *, title="task", url="u", state="open",
                        labels=("ai-in-progress",)):
    """One raw gh/REST Issue object the status observer reads."""
    return {
        "number": number, "title": title, "url": url, "state": state,
        "labels": [{"name": name} for name in labels],
    }


def _status_observer(config, raw_by_repo):
    """Build a refreshed observer over synthetic Issue objects.

    The queue/result/base lookups are the CLI's own (already
    monkeypatched here), exactly as `main` wires them, so the
    observer's GitHub cycle is the only place that reads them.
    """
    scope = observe.parse_scope(config.source_repos)
    observer = observe.StatusObserver(
        config, scope, read_issues=lambda repo: raw_by_repo.get(repo, []),
        read_ready=lambda repo: cli_status.ready_issue(repo, config),
        read_result=cli_status.recent_result,
        read_base=cli_commands.freeze_base,
    )
    observer.refresh()
    return scope, observer


class _NoopObserver:
    """Observer stand-in for CLI dispatch tests that stub status_report."""

    confirmed: dict = {}
    deliveries: dict = {}
    ended: list = []
    cycle = SimpleNamespace(
        base={}, ready={}, result={}, deliveries={}, confirmed={},
        ended=[], slots=[],
    )
    error: BaseException | None = None

    def refresh(self) -> None:
        pass

    def due(self, timestamp=None) -> bool:
        return True

    def start_read(self) -> bool:
        return True

    def read_error(self):
        error, self.error = self.error, None
        return error


def test_status_report_lists_sources_active_ready_and_result(monkeypatch):
    ready = {"number": 11, "title": "next", "url": "u11"}
    result = {"number": 2, "title": "done", "url": "u2"}
    monkeypatch.setattr(cli_status, "ready_issue", lambda repo, config: ready)
    monkeypatch.setattr(cli_status, "recent_result", lambda repo: result)
    monkeypatch.setattr(cli_commands, "freeze_base", lambda repo_dir, base_branch: "abc123def456")
    config = config_domain.RunnerConfig(source_repos=("owner.invalid/repo",), repo_dir=Path("/srv/orbi/orbi"), base_branch="main", max_concurrency=1, slot_dir=Path("/srv/orbi/orbi/.orbi/slots"))
    scope, observer = _status_observer(config, {
        "owner.invalid/repo": [_raw_delivery_issue(3, title="now", url="u3")],
    })
    report = cli_status.status_report(config, scope, observer)
    assert "source: owner.invalid/repo" in report
    assert "base: main abc123def456" in report
    assert "active: #3 now u3 state=open labels=ai-in-progress" in report
    assert "ready: #11 next u11" in report
    assert "result: #2 done u2" in report


def test_status_report_freezes_base_from_configured_repo_dir(monkeypatch):
    calls = []
    monkeypatch.setattr(
        cli_commands, "freeze_base",
        lambda repo_dir, base_branch: calls.append((repo_dir, base_branch)) or "abc123def456",
    )
    monkeypatch.setattr(cli_status, "ready_issue", lambda repo, config: None)
    monkeypatch.setattr(cli_status, "recent_result", lambda repo: None)
    config = config_domain.RunnerConfig(source_repos=("owner.invalid/repo",), repo_dir=Path("/srv/orbi/orbi"), base_branch="develop", max_concurrency=1, slot_dir=Path("/srv/orbi/orbi/.orbi/slots"))
    scope, observer = _status_observer(config, {})
    cli_status.status_report(config, scope, observer)
    assert calls == [(Path("/srv/orbi/orbi"), "develop")]


def test_status_report_marks_empty_lookups(monkeypatch):
    monkeypatch.setattr(cli_status, "ready_issue", lambda repo, config: None)
    monkeypatch.setattr(cli_status, "recent_result", lambda repo: None)
    monkeypatch.setattr(cli_commands, "freeze_base", lambda repo_dir, base_branch: "abc123def456")
    config = config_domain.RunnerConfig(source_repos=("owner.invalid/repo",), repo_dir=Path("/srv/orbi/orbi"), base_branch="main", max_concurrency=1, slot_dir=Path("/srv/orbi/orbi/.orbi/slots"))
    scope, observer = _status_observer(config, {})
    report = cli_status.status_report(config, scope, observer)
    assert "base: main abc123def456" in report
    assert "active: -" in report
    assert "ready: -" in report
    assert "result: -" in report


def test_main_add_dispatches_to_selected_source_repo(monkeypatch, tmp_path, capsys):
    config = tmp_path / "orbi.toml"
    config.write_text(
        "source_repos = [\"owner.invalid/repo\"]\n",
        encoding="utf-8",
    )
    _write_prompts(tmp_path)
    calls = []
    monkeypatch.setattr(
        cli_commands, "dispatch_issue",
        lambda repo, title, body: calls.append((repo, title, body))
        or "https://github.com/owner.invalid/repo/issues/13",
    )
    assert orbi.main([
        "add", "New task", "--body", "Do it", "--config", str(config),
    ]) == 0
    assert calls == [("owner.invalid/repo", "New task", "Do it")]
    out = capsys.readouterr().out
    assert "created: https://github.com/owner.invalid/repo/issues/13" in out
    assert "label: ai-ready" in out


def test_main_add_uses_explicit_repo_override(monkeypatch, tmp_path, capsys):
    config = tmp_path / "orbi.toml"
    config.write_text(
        "source_repos = [\"owner.invalid/repo\"]\n",
        encoding="utf-8",
    )
    _write_prompts(tmp_path)
    calls = []
    monkeypatch.setattr(
        cli_commands, "dispatch_issue",
        lambda repo, title, body: calls.append(repo) or "https://github.com/x/y/issues/1",
    )
    assert orbi.main([
        "add", "T", "--repo", "owner.invalid/repo", "--config", str(config),
    ]) == 0
    assert calls == ["owner.invalid/repo"]


def test_main_add_rejects_repo_not_in_config(monkeypatch, tmp_path):
    config = tmp_path / "orbi.toml"
    config.write_text("source_repos = [\"owner.invalid/repo\"]\n", encoding="utf-8")
    _write_prompts(tmp_path)
    with pytest.raises(SystemExit):
        orbi.main([
            "add", "T", "--repo", "other/repo", "--config", str(config),
        ])


def test_main_status_prints_report(monkeypatch, tmp_path, capsys):
    config = tmp_path / "orbi.toml"
    config.write_text("source_repos = [\"owner.invalid/repo\"]\n", encoding="utf-8")
    _write_prompts(tmp_path)
    monkeypatch.setattr(
        observe, "StatusObserver",
        lambda config, scope, **kwargs: _NoopObserver(),
    )
    monkeypatch.setattr(
        cli_status, "status_report",
        lambda config, scope, observer: "source: owner.invalid/repo\nactive: -",
    )
    assert orbi.main(["status", "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "source: owner.invalid/repo" in out
    assert "active: -" in out
    assert orbi.main(["status", "--json", "--config", str(config)]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["version"] == 1
    assert document["repositories"][0]["repo"] == "owner.invalid/repo"


class _FlakyObserver(_NoopObserver):
    """The read succeeds `fail_after` times, then fails: the error path."""

    def __init__(self, fail_after=2):
        self.calls = 0
        self.fail_after = fail_after
        self.error = None

    def start_read(self):
        self.calls += 1
        if self.calls > self.fail_after:
            self.error = subprocess.CalledProcessError(1, ["gh"], stderr="boom")
        return True


def test_main_status_rejects_issue_only_selection_with_two_repositories(
    tmp_path, capsys,
):
    """Multiple repositories plus --issue fails clearly before any read."""
    config = tmp_path / "orbi.toml"
    config.write_text(
        "source_repos = [\"acme/shop\", \"acme/blog\"]\n", encoding="utf-8",
    )
    _write_prompts(tmp_path)
    assert orbi.main(["status", "--issue", "5", "--config", str(config)]) == 1
    err = capsys.readouterr().err
    assert "status_failed" in err
    assert "--issue requires --repo" in err


def test_main_status_rejects_an_unknown_repository(tmp_path, capsys):
    config = tmp_path / "orbi.toml"
    config.write_text("source_repos = [\"acme/shop\"]\n", encoding="utf-8")
    _write_prompts(tmp_path)
    assert orbi.main([
        "status", "--repo", "other/repo", "--config", str(config),
    ]) == 1
    assert "unknown repository" in capsys.readouterr().err


def test_main_status_reports_a_read_failure(tmp_path, monkeypatch, capsys):
    config = tmp_path / "orbi.toml"
    config.write_text("source_repos = [\"acme/shop\"]\n", encoding="utf-8")
    _write_prompts(tmp_path)

    class _FailingObserver(_NoopObserver):
        def refresh(self):
            raise subprocess.CalledProcessError(1, ["gh"], stderr="boom")

    monkeypatch.setattr(
        observe, "StatusObserver",
        lambda config, scope, **kwargs: _FailingObserver(),
    )
    assert orbi.main(["status", "--config", str(config)]) == 1
    err = capsys.readouterr().err
    assert "status_failed scope=acme/shop" in err
    assert "non-zero exit status 1" in err


def test_main_status_reports_a_render_read_failure(
    tmp_path, monkeypatch, capsys,
):
    """A read that fails while rendering the view (the queue/result/base
    reads) uses the same scoped failure contract."""
    config = tmp_path / "orbi.toml"
    config.write_text("source_repos = [\"acme/shop\"]\n", encoding="utf-8")
    _write_prompts(tmp_path)
    monkeypatch.setattr(
        observe, "StatusObserver",
        lambda config, scope, **kwargs: _NoopObserver(),
    )

    def failing_report(config, scope, observer):
        raise subprocess.CalledProcessError(1, ["gh"], stderr="boom")

    monkeypatch.setattr(cli_status, "status_report", failing_report)
    assert orbi.main(["status", "--config", str(config)]) == 1
    assert "status_failed scope=acme/shop" in capsys.readouterr().err


def test_main_status_follow_reports_a_read_failure(
    tmp_path, monkeypatch, capsys,
):
    config = tmp_path / "orbi.toml"
    config.write_text("source_repos = [\"acme/shop\"]\n", encoding="utf-8")
    _write_prompts(tmp_path)
    monkeypatch.setattr(
        observe, "StatusObserver",
        lambda config, scope, **kwargs: _FlakyObserver(),
    )
    monkeypatch.setattr(
        cli_status, "status_report", lambda config, scope, observer: "view",
    )
    assert orbi.main([
        "status", "--follow", "--config", str(config),
    ]) == 1
    captured = capsys.readouterr()
    assert "status_failed scope=acme/shop" in captured.err
    assert "view" in captured.out


def test_main_status_follow_reports_a_first_cycle_failure_without_a_view(
    tmp_path, monkeypatch, capsys,
):
    """A failure before any complete view was rendered prints no view."""
    config = tmp_path / "orbi.toml"
    config.write_text("source_repos = [\"acme/shop\"]\n", encoding="utf-8")
    _write_prompts(tmp_path)
    monkeypatch.setattr(
        observe, "StatusObserver",
        lambda config, scope, **kwargs: _NoopObserver(),
    )

    def failing_report(config, scope, observer):
        raise subprocess.CalledProcessError(1, ["gh"], stderr="boom")

    monkeypatch.setattr(cli_status, "status_report", failing_report)
    assert orbi.main([
        "status", "--follow", "--config", str(config),
    ]) == 1
    captured = capsys.readouterr()
    assert "status_failed scope=acme/shop" in captured.err
    assert "view" not in captured.out


def test_main_status_follow_ends_cleanly_on_ctrl_c(
    tmp_path, monkeypatch, capsys,
):
    config = tmp_path / "orbi.toml"
    config.write_text("source_repos = [\"acme/shop\"]\n", encoding="utf-8")
    _write_prompts(tmp_path)
    monkeypatch.setattr(
        observe, "StatusObserver",
        lambda config, scope, **kwargs: _NoopObserver(),
    )
    monkeypatch.setattr(
        cli_status, "status_report", lambda config, scope, observer: "view",
    )

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(observe, "follow", interrupt)
    assert orbi.main([
        "status", "--follow", "--config", str(config),
    ]) == 0


def test_main_status_ends_cleanly_on_ctrl_c_during_the_first_read(
    tmp_path, monkeypatch, capsys,
):
    """Ctrl-C during the synchronous first read ends observation cleanly
    too — no traceback, no failure line, exit 0."""
    config = tmp_path / "orbi.toml"
    config.write_text("source_repos = [\"acme/shop\"]\n", encoding="utf-8")
    _write_prompts(tmp_path)

    class _InterruptedObserver(_NoopObserver):
        def refresh(self):
            raise KeyboardInterrupt

    monkeypatch.setattr(
        observe, "StatusObserver",
        lambda config, scope, **kwargs: _InterruptedObserver(),
    )
    assert orbi.main(["status", "--config", str(config)]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_main_doctor_fails_fast_on_multiple_source_repos(tmp_path, caplog):
    """Issue #697: the CLI command paths enforce the Runner's
    single-source-repo contract, so `orbi doctor` reports a config the
    Runner will reject instead of staying green while every tick fails."""
    config = tmp_path / "orbi.toml"
    config.write_text(
        "source_repos = [\"owner.invalid/repo\", \"owner.invalid/repo-backlog\"]\n",
        encoding="utf-8",
    )
    _write_prompts(tmp_path)
    with caplog.at_level("ERROR"):
        assert orbi.main(["doctor", "--config", str(config)]) == 1
    # endswith: the RunIdFilter may prefix the line when a run id is
    # bound (the same pattern as the structured-reason test below).
    assert caplog.records[-1].message.endswith(
        "config_invalid reason=multiple source_repos are not supported "
        "with one checkout; configure exactly one source repository "
        "until multi-repo workspaces are available"
    )


def test_main_rejects_unknown_command(tmp_path):
    with pytest.raises(SystemExit):
        orbi.main(["deploy", "--config", str(tmp_path / "c.toml")])


# --- session (Issue #74) ------------------------------------------------------


def _session_config(tmp_path):
    config = tmp_path / "orbi.toml"
    config.write_text(
        "source_repos = [\"owner.invalid/repo\"]\nrepo_dir = \".\"\n",
        encoding="utf-8",
    )
    _write_prompts(tmp_path)
    return config


def _write_session(tmp_path, name="sess.jsonl", records=None, run="run1"):
    session_dir = tmp_path / ".worktrees" / \
        f"orbi-owner.invalid-repo-issue-3-{run}" / ".pi-session"
    session_dir.mkdir(parents=True, exist_ok=True)
    path = session_dir / name
    path.write_text(
        "".join(json.dumps(record) + "\n" for record in (records or [])),
        encoding="utf-8",
    )
    return path


def test_find_session_file_returns_newest_jsonl_under_worktrees(tmp_path):
    old = _write_session(tmp_path, name="old.jsonl", run="run1")
    new = _write_session(tmp_path, name="new.jsonl", run="run2")
    old_time = old.stat().st_mtime
    os.utime(old, (old_time - 100, old_time - 100))
    assert session_command.find_session_file(tmp_path) == new


def test_find_session_file_uses_the_shared_newest_rule(tmp_path):
    """Issue #1854: every worktree `.pi-session` is resolved through the
    one newest-`*.jsonl` helper, so the rule cannot drift."""
    old = _write_session(tmp_path, name="old.jsonl", run="run1")
    new = _write_session(tmp_path, name="new.jsonl", run="run2")
    old_time = old.stat().st_mtime
    os.utime(old, (old_time - 100, old_time - 100))
    per_directory = [
        pi_activity.latest_session_file(directory)
        for directory in (tmp_path / ".worktrees").glob("*/.pi-session")
    ]
    assert per_directory
    assert session_command.find_session_file(tmp_path) == new
    assert session_command.find_session_file(tmp_path) == max(
        per_directory, key=lambda path: path.stat().st_mtime,
    )


def test_find_session_file_ignores_non_jsonl_and_missing_dir(tmp_path):
    (tmp_path / ".worktrees").mkdir()
    (tmp_path / ".worktrees" / "wt" / ".pi-session").mkdir(parents=True)
    (tmp_path / ".worktrees" / "wt" / ".pi-session" / "notes.txt").write_text(
        "nope\n", encoding="utf-8",
    )
    assert session_command.find_session_file(tmp_path) is None
    empty = tmp_path / "empty"
    empty.mkdir()
    assert session_command.find_session_file(empty) is None


def test_session_prints_path_and_returns_zero(tmp_path, capsys):
    path = _write_session(tmp_path, records=[
        {"type": "session", "id": "sess-1", "cwd": "/w"},
    ])
    assert orbi.main([
        "session", "--config", str(_session_config(tmp_path)),
    ]) == 0
    assert capsys.readouterr().out.strip() == str(path)


def test_session_without_session_file_fails_fast_nonzero(tmp_path, capsys):
    (tmp_path / ".worktrees").mkdir()
    assert orbi.main([
        "session", "--config", str(_session_config(tmp_path)),
    ]) == 1
    err = capsys.readouterr().err
    assert "no pi session" in err
    assert "no Pi is running" in err


def test_follow_session_file_yields_new_lines(tmp_path):
    """Issue #74: the follow generator yields the existing lines and
    then the new lines as they are appended (tail -f semantics). It
    follows the ONE file it was given: a newer file appearing in the
    same directory is never picked up mid-run."""
    path = _write_session(tmp_path, records=[
        {"type": "session", "id": "sess-1", "cwd": "/w"},
    ])
    # A newer file appears while following: it must be ignored.
    def appear_later():
        time.sleep(0.3)
        _write_session(tmp_path, name="later.jsonl", run="run9")
        time.sleep(0.3)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "type": "message", "id": "a1",
                "timestamp": "2026-08-26T00:00:00Z",
                "message": {"role": "assistant", "content": [
                    {"type": "text", "text": "hello"}]},
            }) + "\n")
        time.sleep(0.3)
        path.unlink()

    thread = threading.Thread(target=appear_later)
    thread.start()
    lines = list(session_command.follow_session_file(path, poll_interval=0.05))
    thread.join(timeout=5)
    assert len(lines) == 2
    assert "sess-1" in lines[0]
    assert "hello" in lines[1]


def test_follow_session_file_stops_when_file_is_gone(tmp_path):
    """Issue #74: the file disappearing (worktree cleanup) stops the
    follow — fail fast, no fallback to another file. A file that is
    gone before the first poll yields nothing."""
    path = _write_session(tmp_path, records=[
        {"type": "session", "id": "sess-1", "cwd": "/w"},
    ])
    path.unlink()
    assert list(
        session_command.follow_session_file(path, poll_interval=0.05),
    ) == []


def test_session_follow_prints_new_lines_of_the_selected_file(
    tmp_path, capsys, monkeypatch,
):
    """Issue #74: `main session --follow` tails the file selected at
    start and prints each new line as it arrives (raw JSONL by
    default)."""
    _write_session(tmp_path, records=[
        {"type": "session", "id": "sess-1", "cwd": "/w"},
    ])
    monkeypatch.setattr(
        session_command, "follow_session_file",
        lambda path, poll_interval=0.5: iter([
            json.dumps({"type": "session", "id": "sess-1", "cwd": "/w"}),
            json.dumps({"type": "message", "id": "a1",
                        "timestamp": "2026-08-26T00:00:00Z",
                        "message": {"role": "assistant", "content": [
                            {"type": "text", "text": "hello"}]}}),
        ]),
    )
    assert orbi.main([
        "session", "--follow", "--config",
        str(_session_config(tmp_path)),
    ]) == 0
    out = capsys.readouterr().out
    assert "sess-1" in out
    assert "hello" in out


def test_session_follow_pretty_prints_summaries(tmp_path, capsys, monkeypatch):
    _write_session(tmp_path, records=[
        {"type": "session", "id": "sess-1", "cwd": "/w"},
    ])
    monkeypatch.setattr(
        session_command, "follow_session_file",
        lambda path, poll_interval=0.5: iter([
            json.dumps({"type": "message", "id": "a1",
                        "timestamp": "2026-08-26T00:00:00Z",
                        "message": {"role": "assistant", "content": [
                            {"type": "text", "text": "hello"}]}}),
        ]),
    )
    assert orbi.main([
        "session", "--follow", "--pretty", "--config",
        str(_session_config(tmp_path)),
    ]) == 0
    out = capsys.readouterr().out
    assert "assistant" in out
    assert "hello" in out
    assert "sess.jsonl" not in out


def test_follow_session_file_rereads_shrunk_file(tmp_path):
    """Issue #74: a file that shrank below the read offset (truncated
    and rewritten) is re-read from the start — the same rule as the
    session watcher."""
    path = _write_session(tmp_path, records=[
        {"type": "session", "id": "s1", "cwd": "/w"},
        {"type": "message", "id": "a1",
         "timestamp": "2026-08-26T00:00:00Z",
         "message": {"role": "assistant", "content": [
             {"type": "text", "text": "one"}]}},
    ])
    generator = session_command.follow_session_file(path, poll_interval=0.05)
    first = next(generator)
    second = next(generator)
    assert "s1" in first
    assert "one" in second
    # Truncate below the offset and rewrite: re-read from the start.
    path.write_text(
        json.dumps({"type": "session", "id": "s2", "cwd": "/w"}) + "\n",
        encoding="utf-8",
    )
    third = next(generator)
    assert "s2" in third
    path.unlink()


def test_follow_session_file_skips_blank_lines(tmp_path):
    """Issue #74: blank lines between records (a writer flush leaving
    an empty line) are skipped, not yielded."""
    path = tmp_path / "blank.jsonl"
    path.write_text(
        json.dumps({"type": "session", "id": "s1", "cwd": "/w"})
        + "\n\n"
        + json.dumps({"type": "session", "id": "s2", "cwd": "/w"})
        + "\n",
        encoding="utf-8",
    )
    generator = session_command.follow_session_file(path, poll_interval=0.05)
    first = next(generator)
    second = next(generator)
    assert "s1" in first
    assert "s2" in second
    path.unlink()


def test_follow_session_file_never_splits_a_record_being_written(
    tmp_path,
):
    """Issue #74: a record the writer is still flushing (no trailing
    newline yet) must not be yielded as fragments: only complete lines
    are yielded, the partial tail is left for the next read (the same
    rule as the session watcher). Without this a record written while
    following appears as split lines in raw mode and is silently
    dropped in `--pretty` mode (every fragment fails to parse)."""
    path = tmp_path / "partial.jsonl"
    path.write_text(
        json.dumps({"type": "session", "id": "s1", "cwd": "/w"}) + "\n",
        encoding="utf-8",
    )
    record = json.dumps({
        "type": "message", "id": "a1",
        "timestamp": "2026-08-26T00:00:00Z",
        "message": {"role": "assistant", "content": [
            {"type": "text", "text": "VISIBLE-RECORD"}]},
    })

    def write_in_chunks():
        time.sleep(0.2)
        with path.open("a", encoding="utf-8") as handle:
            for i in range(0, len(record), 8):
                handle.write(record[i:i + 8])
                handle.flush()
                time.sleep(0.05)
            handle.write("\n")
        time.sleep(0.5)
        path.unlink()

    thread = threading.Thread(target=write_in_chunks)
    thread.start()
    lines = list(
        session_command.follow_session_file(path, poll_interval=0.05),
    )
    thread.join(timeout=5)
    # The record is yielded exactly once, complete, never as fragments.
    assert lines.count(record) == 1
    assert len(lines) == 2
    assert "s1" in lines[0]
    # Every yielded line is a complete record (the pretty path keeps it).
    for line in lines:
        parsed = json.loads(line)
        assert isinstance(parsed, dict)


def test_session_follow_without_session_file_fails_fast(tmp_path, capsys):
    (tmp_path / ".worktrees").mkdir()
    assert orbi.main([
        "session", "--follow", "--config",
        str(_session_config(tmp_path)),
    ]) == 1
    assert "no pi session" in capsys.readouterr().err


def test_format_session_line_summarizes_message_roles(tmp_path):
    line = session_command.format_session_line({
        "type": "message", "id": "a1",
        "timestamp": "2026-08-26T00:00:00Z",
        "message": {"role": "assistant", "content": [
            {"type": "toolCall", "name": "bash",
             "arguments": {"command": "pytest tests/"}},
        ]},
    })
    assert "2026-08-26T00:00:00Z" in line
    assert "assistant" in line
    assert "bash" in line
    assert "pytest tests/" in line


def test_format_session_line_summarizes_tool_result(tmp_path):
    line = session_command.format_session_line({
        "type": "message", "id": "r1",
        "timestamp": "2026-08-26T00:01:00Z",
        "message": {"role": "toolResult", "toolName": "bash",
                    "isError": True,
                    "content": [{"type": "text", "text": "boom"}]},
    })
    assert "toolResult" in line
    assert "bash" in line
    assert "error" in line.lower()


def test_format_session_line_summarizes_session_record(tmp_path):
    line = session_command.format_session_line({
        "type": "session", "id": "sess-1",
        "timestamp": "2026-08-26T00:00:00Z", "cwd": "/w",
    })
    assert "session" in line
    assert "sess-1" in line


def test_format_session_line_truncates_long_content(tmp_path):
    line = session_command.format_session_line({
        "type": "message", "id": "a1",
        "timestamp": "2026-08-26T00:00:00Z",
        "message": {"role": "assistant", "content": [
            {"type": "text", "text": "x" * 500},
        ]},
    })
    assert len(line) < 300


def test_format_session_line_tool_call_without_command_falls_back(
    tmp_path,
):
    """Issue #74: a tool call without a `command` argument shows the
    first path-like argument instead."""
    line = session_command.format_session_line({
        "type": "message", "id": "a1",
        "timestamp": "2026-08-26T00:00:00Z",
        "message": {"role": "assistant", "content": [
            {"type": "toolCall", "name": "read",
             "arguments": {"path": "/tmp/x.py"}},
        ]},
    })
    assert "read" in line
    assert "/tmp/x.py" in line


def test_format_session_line_skips_non_dict_content_items(tmp_path):
    line = session_command.format_session_line({
        "type": "message", "id": "a1",
        "timestamp": "2026-08-26T00:00:00Z",
        "message": {"role": "assistant", "content": [
            "garbage",
            {"type": "unknown"},
            {"type": "text"},
            {"type": "text", "text": "ok"},
        ]},
    })
    assert "ok" in line
    assert "garbage" not in line


def test_format_session_line_summarizes_thinking(tmp_path):
    line = session_command.format_session_line({
        "type": "message", "id": "a1",
        "timestamp": "2026-08-26T00:00:00Z",
        "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "hmm"},
        ]},
    })
    assert "thinking" in line
    assert "hmm" in line


def test_format_session_line_handles_non_list_content(tmp_path):
    line = session_command.format_session_line({
        "type": "message", "id": "a1",
        "timestamp": "2026-08-26T00:00:00Z",
        "message": {"role": "assistant", "content": "no list"},
    })
    assert line.endswith("assistant")


def test_format_session_line_handles_unknown_record_kind(tmp_path):
    line = session_command.format_session_line({
        "type": "compaction",
        "timestamp": "2026-08-26T00:00:00Z",
    })
    assert "compaction" in line


def test_format_session_line_handles_missing_message(tmp_path):
    line = session_command.format_session_line({
        "type": "message",
        "timestamp": "2026-08-26T00:00:00Z",
    })
    assert line.endswith("message -")


def test_format_session_line_tool_call_without_any_known_argument(
    tmp_path,
):
    """Issue #74: a tool call whose arguments carry none of the known
    keys shows the tool name only (no guessed detail)."""
    line = session_command.format_session_line({
        "type": "message", "id": "a1",
        "timestamp": "2026-08-26T00:00:00Z",
        "message": {"role": "assistant", "content": [
            {"type": "toolCall", "name": "mcpTool",
             "arguments": {"other": 1}},
        ]},
    })
    assert "mcpTool" in line
    assert "other" not in line


def test_format_session_line_tool_call_skips_empty_argument_values(
    tmp_path,
):
    """Issue #74: empty argument values are skipped, the next known
    key wins."""
    line = session_command.format_session_line({
        "type": "message", "id": "a1",
        "timestamp": "2026-08-26T00:00:00Z",
        "message": {"role": "assistant", "content": [
            {"type": "toolCall", "name": "search",
             "arguments": {"path": "", "query": "needle"}},
        ]},
    })
    assert "needle" in line


def test_format_session_line_thinking_without_text(tmp_path):
    line = session_command.format_session_line({
        "type": "message", "id": "a1",
        "timestamp": "2026-08-26T00:00:00Z",
        "message": {"role": "assistant", "content": [
            {"type": "thinking"},
        ]},
    })
    assert line.endswith("assistant")


def test_session_pretty_skips_blank_and_malformed_lines(
    tmp_path, capsys,
):
    """Issue #74: `--pretty` (one-shot) skips blank lines, unparseable
    lines and non-object JSON — only real records are summarized."""
    path = _write_session(tmp_path, records=[
        {"type": "session", "id": "sess-1",
         "timestamp": "2026-08-26T00:00:00Z", "cwd": "/w"},
    ])
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\ngarbage-not-json\n\"just a string\"\n")
    assert orbi.main([
        "session", "--pretty", "--config", str(_session_config(tmp_path)),
    ]) == 0
    out = capsys.readouterr().out
    assert "sess-1" in out
    assert "garbage-not-json" not in out
    assert "just a string" not in out


def test_session_follow_pretty_skips_malformed_lines(
    tmp_path, capsys, monkeypatch,
):
    """Issue #74: `--follow --pretty` skips unparseable lines and
    non-object JSON; valid records are summarized."""
    _write_session(tmp_path, records=[
        {"type": "session", "id": "sess-1", "cwd": "/w"},
    ])
    monkeypatch.setattr(
        session_command, "follow_session_file",
        lambda path, poll_interval=0.5: iter([
            json.dumps({"type": "message", "id": "a1",
                        "timestamp": "2026-08-26T00:00:00Z",
                        "message": {"role": "assistant", "content": [
                            {"type": "text", "text": "hello"}]}}),
            "garbage-not-json",
            "123",
        ]),
    )
    assert orbi.main([
        "session", "--follow", "--pretty", "--config",
        str(_session_config(tmp_path)),
    ]) == 0
    out = capsys.readouterr().out
    assert "hello" in out
    assert "garbage-not-json" not in out
    assert "123" not in out


def test_session_pretty_prints_summaries_instead_of_raw_jsonl(
    tmp_path, capsys,
):
    _write_session(tmp_path, records=[
        {"type": "session", "id": "sess-1",
         "timestamp": "2026-08-26T00:00:00Z", "cwd": "/w"},
        {"type": "message", "id": "a1",
         "timestamp": "2026-08-26T00:00:01Z",
         "message": {"role": "assistant", "content": [
             {"type": "text", "text": "hello"}]},
        }],
    )
    assert orbi.main([
        "session", "--pretty", "--config", str(_session_config(tmp_path)),
    ]) == 0
    out = capsys.readouterr().out
    # The path is not printed in pretty mode; summaries are.
    assert "sess-1" in out
    assert "assistant" in out
    assert "hello" in out
    assert "sess.jsonl" not in out


def test_main_reports_missing_config_with_actionable_location_and_fix(
    tmp_path, caplog,
):
    """Issue #1001: distinguish a missing config from missing paths it names."""
    import logging

    config_path = tmp_path / "missing.toml"
    with caplog.at_level(logging.ERROR, logger="orbi.cli"):
        assert orbi.main(
            ["status", "--config", str(config_path)],
        ) == 1
    assert "config_not_found" in caplog.text
    assert f"path={config_path.resolve()}" in caplog.text
    assert "ORBI_CONFIG" in caplog.text
    assert "fix=" in caplog.text
    assert "required path missing" not in caplog.text


def test_installed_unit_config_scan_ignores_directories_and_unconfigured_units(
    tmp_path, monkeypatch,
):
    installed = tmp_path / "units"
    installed.mkdir()
    (installed / "nested").mkdir()
    (installed / "plain.service").write_text("unit", encoding="utf-8")
    (installed / "orbi-unconfigured.service").write_text(
        "unit", encoding="utf-8",
    )
    fake = SimpleNamespace(
        installed_unit_dir=lambda: installed,
        unit_config=lambda path: None,
    )
    monkeypatch.setattr(scheduler, "detect", lambda: fake)
    assert source_pool.installed_unit_configs() == ()


def test_check_reports_missing_config_when_no_unit_is_available(
    tmp_path, monkeypatch, capsys,
):
    # These tests exercise the IMPLICIT config path, so an ambient
    # ORBI_CONFIG (every deployment host exports one) must not leak in:
    # it flips main() to the explicit-config behavior under test's nose.
    monkeypatch.delenv("ORBI_CONFIG", raising=False)
    installed = tmp_path / "absent-units"
    fake = SimpleNamespace(
        installed_unit_dir=lambda: installed,
        unit_config=lambda path: None,
    )
    monkeypatch.setattr(scheduler, "detect", lambda: fake)
    monkeypatch.setattr(orbi.setup_checks, "run_machine_checks", lambda **_: ([], []))
    assert orbi.main(["check"]) == 1
    assert "config_not_found" in capsys.readouterr().err


def test_check_resolves_the_single_existing_installed_unit_config(
    tmp_path, monkeypatch, capsys,
):
    monkeypatch.delenv("ORBI_CONFIG", raising=False)
    config = tmp_path / "deployment.toml"
    config.write_text('source_repos = ["owner/repo"]\nrepo_dir = "."\n', encoding="utf-8")
    _write_prompts(tmp_path)
    installed = tmp_path / "units"
    installed.mkdir()
    unit = installed / "orbi@1.service"
    unit.write_text("unit", encoding="utf-8")
    fake = SimpleNamespace(
        installed_unit_dir=lambda: installed,
        unit_config=lambda path: config if path == unit else None,
    )
    monkeypatch.setattr(scheduler, "detect", lambda: fake)
    monkeypatch.setattr(orbi.pilot_setup, "run_checks", lambda *args, **kwargs: ["ok"])
    assert orbi.main(["check"]) == 0
    assert capsys.readouterr().out.strip() == "ok"


def test_check_with_explicit_missing_config_keeps_unit_candidate_list(
    tmp_path, monkeypatch, capsys,
):
    installed = tmp_path / "units"
    installed.mkdir()
    unit = installed / "orbi@1.service"
    unit.write_text("unit", encoding="utf-8")
    candidate = tmp_path / "candidate.toml"
    candidate.write_text("config", encoding="utf-8")
    fake = SimpleNamespace(
        installed_unit_dir=lambda: installed,
        unit_config=lambda path: candidate if path == unit else None,
    )
    monkeypatch.setattr(scheduler, "detect", lambda: fake)
    monkeypatch.setattr(orbi.setup_checks, "run_machine_checks", lambda **_: ([], []))
    monkeypatch.setattr(orbi.pilot_setup, "run_checks", lambda *args, **kwargs: ["ok"])
    missing = tmp_path / "missing.toml"
    assert orbi.main(["check", "--config", str(missing)]) == 1
    error = capsys.readouterr().err
    assert "config_not_found" in error
    assert str(candidate.resolve()) in error


def test_setup_reports_missing_config_with_setup_prefix(
    tmp_path, monkeypatch, capsys,
):
    installed = tmp_path / "units"
    installed.mkdir()
    fake = SimpleNamespace(
        installed_unit_dir=lambda: installed,
        unit_config=lambda path: None,
    )
    monkeypatch.setattr(scheduler, "detect", lambda: fake)
    monkeypatch.setattr(
        orbi.setup_config, "ensure_config",
        lambda path: (_ for _ in ()).throw(config_domain.ConfigFileMissingError(path)),
    )
    assert orbi.main(["setup"]) == 1
    assert "setup_failed reason=config_not_found" in capsys.readouterr().err


def test_runner_reports_missing_config_without_traceback(tmp_path, caplog):
    config = tmp_path / "missing.toml"
    with caplog.at_level(logging.ERROR, logger="orbi.runner"):
        assert runner.main(["--config", str(config)]) == 1
    assert "config_not_found" in caplog.text


def test_cli_and_runner_share_one_missing_config_message(tmp_path, monkeypatch,
                                                         caplog):
    """Issue #2403: one message, and the direct Runner names installed units.

    A Runner started with a wrong `--config` used to keep its own shorter
    copy of the `config_not_found` line, without the deployment directories
    of the installed units the CLI names.
    """
    monkeypatch.delenv("ORBI_CONFIG", raising=False)
    candidate = tmp_path / "candidate.toml"
    _install_one_unit(tmp_path, monkeypatch, candidate)
    missing = tmp_path / "missing.toml"

    with caplog.at_level(logging.ERROR, logger="orbi.cli"):
        assert orbi.main(["status", "--config", str(missing)]) == 1
    cli_messages = [
        record.getMessage() for record in caplog.records
        if record.getMessage().startswith("config_not_found")
    ]

    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="orbi.bootstrap"):
        assert runner.main(["--config", str(missing)]) == 1
    runner_messages = [
        record.getMessage() for record in caplog.records
        if record.getMessage().startswith("config_not_found")
    ]

    assert cli_messages and cli_messages == runner_messages
    message = cli_messages[-1]
    assert f"path={missing.resolve()}" in message
    assert f"candidate={candidate}" in message
    assert "units=orbi@1.service" in message


def test_missing_config_message_text_is_defined_once():
    """Issue #2403: the `config_not_found` text exists in one module."""
    source = Path(__file__).resolve().parent.parent / "src" / "orbi"
    holders = sorted(
        path.relative_to(source).as_posix()
        for path in source.rglob("*.py")
        if "config_not_found path=" in path.read_text(encoding="utf-8")
    )
    assert holders == ["config_hint.py"]


def test_status_resolves_the_single_existing_installed_unit_config(
    tmp_path, monkeypatch, caplog,
):
    monkeypatch.delenv("ORBI_CONFIG", raising=False)
    config = tmp_path / "deployment.toml"
    config.write_text('source_repos = ["owner/repo"]\nrepo_dir = "."\n', encoding="utf-8")
    _write_prompts(tmp_path)
    installed = tmp_path / "units"
    installed.mkdir()
    unit = installed / "orbi@1.service"
    unit.write_text("unit", encoding="utf-8")
    fake = SimpleNamespace(
        installed_unit_dir=lambda: installed,
        unit_config=lambda path: config if path == unit else None,
    )
    monkeypatch.setattr(scheduler, "detect", lambda: fake)
    monkeypatch.setattr(
        observe, "StatusObserver",
        lambda config, scope, **kwargs: _NoopObserver(),
    )
    monkeypatch.setattr(
        cli_status, "status_report", lambda config, scope, observer: "ok",
    )
    with caplog.at_level(logging.INFO, logger="orbi.cli"):
        assert orbi.main(["status"]) == 0
    assert "config_resolved_from_unit" in caplog.text
    assert str(config.resolve()) in caplog.text


def test_unit_scan_ignores_unrelated_scheduler_files(
    tmp_path, monkeypatch,
):
    installed = tmp_path / "units"
    installed.mkdir()
    unrelated = installed / "backup.service"
    unrelated.write_text("unit", encoding="utf-8")
    candidate = tmp_path / "wrong.toml"
    candidate.write_text("config", encoding="utf-8")
    fake = SimpleNamespace(
        installed_unit_dir=lambda: installed,
        unit_config=lambda path: candidate if path == unrelated else None,
    )
    monkeypatch.setattr(scheduler, "detect", lambda: fake)
    assert source_pool.installed_unit_configs() == ()


def test_status_does_not_guess_between_installed_unit_configs(
    tmp_path, monkeypatch, caplog,
):
    monkeypatch.delenv("ORBI_CONFIG", raising=False)
    configs = [tmp_path / "one.toml", tmp_path / "two.toml"]
    for config in configs:
        config.write_text('source_repos = ["owner/repo"]\nrepo_dir = "."\n', encoding="utf-8")
    installed = tmp_path / "units"
    installed.mkdir()
    units = [installed / "orbi-one.service", installed / "orbi-two.service"]
    for unit in units:
        unit.write_text("unit", encoding="utf-8")
    fake = SimpleNamespace(
        installed_unit_dir=lambda: installed,
        unit_config=lambda path: configs[units.index(path)] if path in units else None,
    )
    monkeypatch.setattr(scheduler, "detect", lambda: fake)
    with caplog.at_level(logging.ERROR, logger="orbi.cli"):
        assert orbi.main(["status"]) == 1
    assert "config_not_found" in caplog.text
    assert all(str(config.resolve()) in caplog.text for config in configs)


def test_mutating_command_lists_a_unit_config_without_using_it(
    tmp_path, monkeypatch, caplog,
):
    monkeypatch.delenv("ORBI_CONFIG", raising=False)
    config = tmp_path / "deployment.toml"
    config.write_text('source_repos = ["owner/repo"]\nrepo_dir = "."\n', encoding="utf-8")
    installed = tmp_path / "units"
    installed.mkdir()
    unit = installed / "orbi@1.service"
    unit.write_text("unit", encoding="utf-8")
    fake = SimpleNamespace(
        installed_unit_dir=lambda: installed,
        unit_config=lambda path: config if path == unit else None,
    )
    monkeypatch.setattr(scheduler, "detect", lambda: fake)
    with caplog.at_level(logging.ERROR, logger="orbi.cli"):
        assert orbi.main(["milestone", "set", "v1"]) == 1
    assert "config_not_found" in caplog.text
    assert str(config.resolve()) in caplog.text


# --- Issue #2190: an INVALID implicit config names the installed units -------

def _install_one_unit(tmp_path, monkeypatch, unit_config):
    """One really installed unit, found through the `$ORBI_UNIT_DIR` seam.

    `unit_config` None writes a unit with no ORBI_CONFIG (the "no installed
    deployment" fixture); a path is written as the unit's real
    `Environment=ORBI_CONFIG=` line, which the scheduler implementation
    parses exactly as it parses an operator's installed unit.
    """
    installed = tmp_path / "units"
    installed.mkdir()
    environment = "" if unit_config is None else (
        f'Environment="ORBI_CONFIG={unit_config}"\n'
    )
    (installed / "orbi@1.service").write_text(
        f"[Service]\n{environment}", encoding="utf-8",
    )
    monkeypatch.setenv("ORBI_UNIT_DIR", str(installed))


def _invalid_local_config(tmp_path, monkeypatch, body):
    """The #2180 scene: an invalid ./orbi.toml in the working directory."""
    monkeypatch.delenv("ORBI_CONFIG", raising=False)
    work = tmp_path / "checkout"
    work.mkdir()
    config = work / "orbi.toml"
    config.write_text(body, encoding="utf-8")
    monkeypatch.chdir(work)
    return config


# An invalid value (unit_name charset) and a named path that does not exist
# (the reported scene: prompt paths resolved against the checkout).
INVALID_LOCAL_CONFIGS = {
    "invalid_value": (
        'source_repos = ["owner/repo"]\nrepo_dir = "."\nunit_name = "not ok"\n',
        "config_invalid reason=unit_name must contain only letters, "
        "numbers, '-' or '_'",
    ),
    "missing_prompt_path": (
        'source_repos = ["owner/repo"]\nrepo_dir = "."\n'
        'prompt = "prompts/absent.md"\n',
        None,
    ),
}


@pytest.mark.parametrize(
    "command", ["doctor", "status"],
)
@pytest.mark.parametrize("body,expected", INVALID_LOCAL_CONFIGS.values(),
                         ids=INVALID_LOCAL_CONFIGS.keys())
def test_read_only_command_names_the_installed_config_when_the_local_one_is_invalid(
    tmp_path, monkeypatch, caplog, capsys, command, body, expected,
):
    _invalid_local_config(tmp_path, monkeypatch, body)
    deployment = tmp_path / "deployment.toml"
    deployment.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    _install_one_unit(tmp_path, monkeypatch, deployment)
    with caplog.at_level(logging.ERROR, logger="orbi.cli"):
        assert orbi.main([command]) == 1
    # Acceptance 3: the invalid local config is never replaced by the
    # installed one, so no report for that deployment is produced.
    assert capsys.readouterr().out == ""
    message = caplog.records[-1].message
    if expected is not None:
        assert message.startswith(expected)
    else:
        assert message.startswith("config_invalid reason=required path missing: ")
    assert f"candidate={deployment.resolve()}" in message
    assert "units=orbi@1.service" in message
    assert "--config" in message and "ORBI_CONFIG" in message


@pytest.mark.parametrize("command", ["doctor", "status"])
def test_invalid_local_config_without_installed_units_keeps_todays_line(
    tmp_path, monkeypatch, caplog, command,
):
    body, expected = INVALID_LOCAL_CONFIGS["invalid_value"]
    _invalid_local_config(tmp_path, monkeypatch, body)
    _install_one_unit(tmp_path, monkeypatch, None)
    with caplog.at_level(logging.ERROR, logger="orbi.cli"):
        assert orbi.main([command]) == 1
    assert caplog.records[-1].message == expected


@pytest.mark.parametrize("explicit", ["flag", "env"])
def test_explicit_invalid_config_names_no_unit_candidate(
    tmp_path, monkeypatch, caplog, explicit,
):
    # Acceptance 4: the user already chose a config; no candidate list.
    body, expected = INVALID_LOCAL_CONFIGS["invalid_value"]
    invalid = _invalid_local_config(tmp_path, monkeypatch, body)
    if explicit == "env":
        monkeypatch.setenv("ORBI_CONFIG", str(invalid))
    deployment = tmp_path / "deployment.toml"
    deployment.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    _install_one_unit(tmp_path, monkeypatch, deployment)
    args = (
        ["doctor", "--config", str(invalid)]
        if explicit == "flag" else ["doctor"]
    )
    with caplog.at_level(logging.ERROR, logger="orbi.cli"):
        assert orbi.main(args) == 1
    assert caplog.records[-1].message == expected


def test_mutating_command_keeps_the_plain_invalid_config_line(
    tmp_path, monkeypatch, caplog,
):
    # Acceptance 5: a mutating command never gets the read-only hint.
    body, expected = INVALID_LOCAL_CONFIGS["invalid_value"]
    _invalid_local_config(tmp_path, monkeypatch, body)
    deployment = tmp_path / "deployment.toml"
    deployment.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    _install_one_unit(tmp_path, monkeypatch, deployment)
    with caplog.at_level(logging.ERROR, logger="orbi.cli"):
        assert orbi.main(["milestone", "set", "v1"]) == 1
    assert caplog.records[-1].message == expected


def test_bare_runner_entry_keeps_its_own_config_diagnosis(
    tmp_path, monkeypatch, caplog,
):
    # Acceptance 5: the bare tick IS the Runner entry, not a read-only
    # command — runner.main owns its diagnosis, with no unit candidate list.
    body, _ = INVALID_LOCAL_CONFIGS["invalid_value"]
    _invalid_local_config(tmp_path, monkeypatch, body)
    deployment = tmp_path / "deployment.toml"
    deployment.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    _install_one_unit(tmp_path, monkeypatch, deployment)
    with caplog.at_level(logging.ERROR):
        assert orbi.main([]) == 1
    assert "config_invalid" in caplog.text
    assert "unit_name must contain only letters" in caplog.text
    assert "candidate=" not in caplog.text


def test_main_preserves_required_path_missing_for_existing_config(
    tmp_path, caplog,
):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner/repo"]\nrepo_dir = "missing-repo"\n',
        encoding="utf-8",
    )
    import logging

    with caplog.at_level(logging.ERROR, logger="orbi.cli"):
        assert orbi.main(["status", "--config", str(config_path)]) == 1
    assert "config_invalid reason=required path missing" in caplog.text


def test_status_report_shows_active_observation_for_an_issue(
    monkeypatch, tmp_path,
):
    """The active section attributes the run from the worktree name and
    the session/activity from the complete JSONL records."""
    worktree = tmp_path / ".worktrees" / "orbi-owner.invalid-repo-issue-3-86b57234"
    session_dir = worktree / ".pi-session"
    session_dir.mkdir(parents=True)
    with (session_dir / "s.jsonl").open("w", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "type": "session", "id": "sess-1",
            "timestamp": "2026-08-25T02:00:00Z", "cwd": str(worktree),
        }) + "\n")
        handle.write(json.dumps({
            "type": "message", "id": "a1",
            "timestamp": "2026-08-25T02:00:05Z",
            "message": {"role": "assistant", "content": [
                {"type": "toolCall", "id": "t1", "name": "read",
                 "arguments": {"path": "src/login.ts"}}]},
        }) + "\n")
    monkeypatch.setattr(cli_status, "ready_issue", lambda repo, config: None)
    monkeypatch.setattr(cli_status, "recent_result", lambda repo: None)
    monkeypatch.setattr(cli_commands, "freeze_base", lambda repo_dir, base_branch: "abc123def456")
    config = config_domain.RunnerConfig(source_repos=("owner.invalid/repo",), repo_dir=tmp_path, base_branch="main", max_concurrency=1, slot_dir=tmp_path / ".orbi" / "slots")
    scope, observer = _status_observer(config, {
        "owner.invalid/repo": [_raw_delivery_issue(3, title="now", url="u3")],
    })
    report = cli_status.status_report(config, scope, observer)
    assert "active: #3 now u3 state=open labels=ai-in-progress" in report
    assert (
        "    observation: run=86b57234 session=sess-1 "
        "at=2026-08-25T02:00:05Z kind=read target=src/login.ts"
    ) in report
    assert "ready: -" in report


def test_status_report_repo_scope_excludes_the_other_repository(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(cli_status, "ready_issue", lambda repo, config: None)
    monkeypatch.setattr(cli_status, "recent_result", lambda repo: None)
    monkeypatch.setattr(cli_commands, "freeze_base", lambda repo_dir, base_branch: "abc123def456")
    config = config_domain.RunnerConfig(source_repos=("acme/shop", "acme/blog"), repo_dir=tmp_path, base_branch="main", max_concurrency=1, slot_dir=tmp_path / ".orbi" / "slots")
    scope = observe.parse_scope(config.source_repos, repo="acme/shop")
    observer = observe.StatusObserver(
        config, scope,
        read_issues=lambda repo: [_raw_delivery_issue(3, title="now", url="u3")],
    )
    observer.refresh()
    report = cli_status.status_report(config, scope, observer)
    assert "source: acme/shop" in report
    assert "acme/blog" not in report
    assert "active: #3 now u3 state=open labels=ai-in-progress" in report


def test_status_report_issue_scope_shows_confirmed_state(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(cli_status, "ready_issue", lambda repo, config: None)
    monkeypatch.setattr(cli_status, "recent_result", lambda repo: None)
    monkeypatch.setattr(cli_commands, "freeze_base", lambda repo_dir, base_branch: "abc123def456")
    config = config_domain.RunnerConfig(source_repos=("owner.invalid/repo",), repo_dir=tmp_path, base_branch="main", max_concurrency=1, slot_dir=tmp_path / ".orbi" / "slots")
    scope = observe.parse_scope(config.source_repos, issue=7)
    observer = observe.StatusObserver(
        config, scope,
        read_issue=lambda number, fields, *, repo, timeout=None: _raw_delivery_issue(
            number, title="done", url="u7", state="closed",
            labels=("ai-merged",),
        ),
    )
    observer.refresh()
    report = cli_status.status_report(config, scope, observer)
    assert "issue: #7 done u7 state=closed labels=ai-merged" in report
    assert "observation: none" in report


def test_status_report_issue_scope_without_a_confirmed_read(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(cli_status, "ready_issue", lambda repo, config: None)
    monkeypatch.setattr(cli_status, "recent_result", lambda repo: None)
    monkeypatch.setattr(cli_commands, "freeze_base", lambda repo_dir, base_branch: "abc123def456")
    config = config_domain.RunnerConfig(source_repos=("owner.invalid/repo",), repo_dir=tmp_path, base_branch="main", max_concurrency=1, slot_dir=tmp_path / ".orbi" / "slots")
    scope = observe.parse_scope(config.source_repos, issue=7)
    observer = observe.StatusObserver(config, scope)
    report = cli_status.status_report(config, scope, observer)
    assert "issue:" not in report
    assert "observation: none" in report


def test_status_report_marks_no_active_delivery(monkeypatch, tmp_path):
    monkeypatch.setattr(cli_status, "ready_issue", lambda repo, config: None)
    monkeypatch.setattr(cli_status, "recent_result", lambda repo: None)
    monkeypatch.setattr(cli_commands, "freeze_base", lambda repo_dir, base_branch: "abc123def456")
    config = config_domain.RunnerConfig(source_repos=("owner.invalid/repo",), repo_dir=tmp_path, base_branch="main", max_concurrency=1, slot_dir=tmp_path / ".orbi" / "slots")
    scope, observer = _status_observer(config, {})
    report = cli_status.status_report(config, scope, observer)
    assert "active: -" in report
    assert "ready: -" in report


# --- capacity and slot status (Issue #39) ------------------------------------


def test_status_report_shows_capacity_and_free_slots(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cli_commands, "freeze_base",
        lambda repo_dir, base_branch: "abc123def456",
    )
    monkeypatch.setattr(cli_status, "ready_issue", lambda repo, config: None)
    monkeypatch.setattr(cli_status, "recent_result", lambda repo: None)
    config = config_domain.RunnerConfig(source_repos=("owner.invalid/repo",), repo_dir=tmp_path, base_branch="main", max_concurrency=2, slot_dir=tmp_path / ".orbi" / "slots")
    scope, observer = _status_observer(config, {})
    report = cli_status.status_report(config, scope, observer)
    assert "capacity: 2" in report
    assert "slots: 0/2" in report
    assert "slot-1" not in report


def test_status_report_shows_occupied_slots_with_pids(monkeypatch, tmp_path):
    from orbi import pilot_slots

    slot_dir = tmp_path / ".orbi" / "slots"
    # A slot is occupied only while its flock lock is held: hold it in
    # this process for the duration of the report.
    held = pilot_slots.acquire_slot(slot_dir, 1, os.getpid())
    assert held is not None
    monkeypatch.setattr(
        cli_commands, "freeze_base",
        lambda repo_dir, base_branch: "abc123def456",
    )
    monkeypatch.setattr(cli_status, "ready_issue", lambda repo, config: None)
    monkeypatch.setattr(cli_status, "recent_result", lambda repo: None)
    config = config_domain.RunnerConfig(source_repos=("owner.invalid/repo",), repo_dir=tmp_path, base_branch="main", max_concurrency=2, slot_dir=slot_dir)
    scope, observer = _status_observer(config, {})
    report = cli_status.status_report(config, scope, observer)
    assert "capacity: 2" in report
    assert "slots: 1/2" in report
    assert f"slot-1: pid={os.getpid()}" in report
    assert "slot-2" not in report
    held.release()


def test_status_report_shows_free_slot_when_file_exists_without_lock(
    monkeypatch, tmp_path,
):
    """The lock, not the file, is the token: a leftover slot file from a
    dead process is reported as free."""
    slot_dir = tmp_path / ".orbi" / "slots"
    slot_dir.mkdir(parents=True)
    (slot_dir / "slot-1").write_text("4242\n", encoding="utf-8")
    monkeypatch.setattr(
        cli_commands, "freeze_base",
        lambda repo_dir, base_branch: "abc123def456",
    )
    monkeypatch.setattr(cli_status, "ready_issue", lambda repo, config: None)
    monkeypatch.setattr(cli_status, "recent_result", lambda repo: None)
    config = config_domain.RunnerConfig(source_repos=("owner.invalid/repo",), repo_dir=tmp_path, base_branch="main", max_concurrency=1, slot_dir=slot_dir)
    scope, observer = _status_observer(config, {})
    report = cli_status.status_report(config, scope, observer)
    assert "slots: 0/1" in report


def test_slot_lines_ignores_corrupted_slot_file(tmp_path):
    slot_dir = tmp_path / "slots"
    slot_dir.mkdir()
    (slot_dir / "slot-1").write_text("garbage", encoding="utf-8")
    lines = cli_status.slot_lines(slot_dir, 1)
    assert lines == ["slots: 0/1"]


def test_slot_lines_reports_held_unknown_pid(monkeypatch, tmp_path):
    """A slot whose lock is held with an unreadable PID counts as taken
    and renders as `pid=unknown (held)` — never silently free."""
    monkeypatch.setattr(
        cli_status, "slot_states",
        lambda state_dir, capacity: [
            cli_status.SlotState(1, True, None, None, None),
        ],
    )
    assert cli_status.slot_lines(tmp_path / "slots", 1) == [
        "slots: 1/1", "  slot-1: pid=unknown (held) issue=-",
    ]


# --- deployment consistency (Issue #103) ------------------------------------


def _deploy_world(
        tmp_path, drift: bool = False,
) -> tuple[config_domain.RunnerConfig, Path]:
    """A deployment checkout with templates plus an installed unit dir.

    The installed copies go through the install's own writer
    (``installed_units.write_unit``), so a "clean" deployment carries
    the explicit installed mode a real install writes instead of the
    ambient umask (Issue #2455).
    """
    repo = tmp_path / "repo"
    (repo / "systemd").mkdir(parents=True)
    for name, body in (
        ("orbi@.service", "[Service]\nExecStart=/usr/bin/python3 bootstrap_runner.py\n"),
        ("orbi@.timer", "[Timer]\nOnCalendar=*-*-* *:00/5\n"),
        # Issue #2609: the weekly insights unit pair of the deployment.
        ("orbi-insights@.service",
         "[Service]\nExecStart=%h/.local/bin/orbi insights\n"),
        ("orbi-insights@.timer",
         "[Timer]\nOnCalendar=Mon *-*-* 04:00:00\nPersistent=true\n"
         "Unit=orbi-insights@%i.service\n"),
    ):
        (repo / "systemd" / name).write_text(body, encoding="utf-8")
    installed = tmp_path / "units"
    installed.mkdir()
    for name in ("orbi@.service", "orbi@.timer",
                 "orbi-insights@.service", "orbi-insights@.timer"):
        installed_units.write_unit(
            installed / name,
            (repo / "systemd" / name).read_text(encoding="utf-8"),
        )
    if drift:
        installed_units.write_unit(
            installed / "orbi@.service", "[Service]\n# drift\n",
        )
    config = config_domain.RunnerConfig(
        source_repos=("owner.invalid/repo",),
        repo_dir=repo,
        # Issue #330: the bootstrap deployment — home == delivery checkout.
        deploy_home=repo,
        base_branch="main",
        # Issue #580: the configured delivery transport (default ssh).
        git_transport="ssh",
        # Issue #827: capacity two exercises the multi-instance report.
        max_concurrency=2,
        slot_dir=repo / ".orbi" / "slots",
    )
    return config, installed


def _fake_doctor_commands(monkeypatch, ssh_down: bool = False,
                          dirty: str = "",
                          engine_expected: str | None = None,
                          insights_state: str = "enabled",
                          timers_disabled: bool = False,
                          timer_state: str = "active",
                          merge_gate_lines: list[str] | None = None,
                          launchd_fake=None,
                          sched=None) -> list:
    calls: list = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if launchd_fake is not None and command and command[0] == "launchctl":
            return launchd_fake(command)
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return "0123456789abcdef0123456789abcdef01234567"
        # Issue #535: the engine-source probes (read-only local git).
        if command[:2] == ["git", "tag"]:
            return "v0.4.2\nv0.4.8"
        if command[:3] == ["git", "rev-parse", "--verify"]:
            if "v9.9.9" in command[-1]:
                raise subprocess.CalledProcessError(128, command)
            return engine_expected or "0123456789abcdef0123456789abcdef01234567"
        if command[:2] == ["git", "config"]:
            return "git@github.com:owner.invalid/repo.git"
        if command[:2] == ["git", "status"]:
            return dirty
        if command[:2] == ["git", "ls-remote"]:
            if ssh_down:
                raise subprocess.CalledProcessError(
                    128, command,
                    stderr="git@github.com: Permission denied (publickey).",
                )
            return "abc\tHEAD"
        if command[:2] == ["systemctl", "--user"]:
            # The instance state query, the timer list read and the
            # insights timer's enablement (Issue #2609).
            if command[2] == "list-timers":
                return (
                    "NEXT\n"
                    "Mon 2026-08-31 04:00:00 +08  1h left  -  "
                    "orbi-insights@1.timer orbi-insights@1.service\n"
                )
            if command[2] == "is-enabled":
                # The real systemctl answer for a unit file that does not
                # exist at all: the state word on stdout, exit 4.
                unit = command[-1]
                if "insights" in unit and insights_state != "enabled":
                    raise subprocess.CalledProcessError(
                        4, command, output=insights_state + "\n",
                    )
                if unit.endswith(".timer") and timers_disabled:
                    raise subprocess.CalledProcessError(
                        1, command, output="disabled\n",
                    )
                return "enabled"
            assert command[2] == "show" and command[3:5] == [
                "-p", "ActiveState",
            ]
            unit = command[-1]
            if unit.endswith(".timer") and timer_state != "active":
                return timer_state
            return "active"
        if "journalctl" in command:
            return "line one\nline two"
        raise AssertionError(f"unexpected command: {command}")

    def fake_merge_gate(repo, branch):
        if merge_gate_lines is not None:
            return merge_gate_lines
        return [
            f"merge_gate: PASS repo={repo} branch={branch} protection readable",
        ]

    monkeypatch.setattr(cli_doctor, "run_command", fake_run)
    monkeypatch.setattr(cli_doctor, "merge_gate_preflight", fake_merge_gate)
    if sched is not None:
        monkeypatch.setattr(scheduler, "detect", lambda system=None: sched)
    return calls


def _quiet_issue_read(monkeypatch) -> None:
    """Answer the doctor's status issue read with an empty gh array.

    A fake on the gh read itself (the external boundary), not on a
    domain function: the patch ratchet hard-caps internal `setattr`
    sites (Issue #789).
    """
    from orbi import github

    monkeypatch.setattr(
        github, "run_gh_read_command", lambda command, **kwargs: "[]",
    )


def test_install_units_command_reports_commit_and_hashes(monkeypatch,
                                                        tmp_path):
    from orbi import scheduler, systemd_deploy

    config, _ = _deploy_world(tmp_path)
    installed = tmp_path / "elsewhere"
    captured = {}

    def fake_install(repo_dir, installed_dir, *, max_concurrency,
                     run_command, unit_name=None, insights=True, sched=None):
        captured["repo_dir"] = repo_dir
        captured["installed_dir"] = installed_dir
        captured["max_concurrency"] = max_concurrency
        captured["run_command"] = run_command
        captured["insights"] = insights
        return {
            "commit": "0123456789abcdef0123456789abcdef01234567",
            "installed_dir": installed,
            "units": {
                name: {"installed_path": installed / name,
                       "sha256": f"hash-{name}"}
                for name in systemd_deploy.UNIT_NAMES
            },
        }

    monkeypatch.setattr(scheduler, "install_units", fake_install)
    report = cli_commands.install_units_command(config, installed)
    assert captured["repo_dir"] == config.repo_dir
    assert captured["installed_dir"] == installed
    assert captured["max_concurrency"] == 2
    assert captured["run_command"] is cli_commands.run_command
    lines = report.splitlines()
    assert lines[0] == (
        "deployed commit=0123456789abcdef0123456789abcdef01234567 "
        f"installed_dir={installed}"
    )
    assert f"unit=orbi@.service sha256=hash-orbi@.service" \
        in lines
    assert f"unit=orbi@.timer sha256=hash-orbi@.timer" \
        in lines


def test_install_units_command_uses_deploy_home(monkeypatch, tmp_path):
    """Issue #330: `orbi install-units` deploys the unit templates from
    the deployment home — the delivery checkout (repo_dir) may be a
    foreign repo without a systemd/ directory."""
    from orbi import scheduler, systemd_deploy

    config, _ = _deploy_world(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    config = dataclasses.replace(config, deploy_home=home)
    config = dataclasses.replace(config, unit_name="website")
    installed = tmp_path / "elsewhere"
    captured = {}

    def fake_install(repo_dir, installed_dir, *, max_concurrency, run_command,
                     unit_name=None, insights=True, sched=None):
        captured["repo_dir"] = Path(repo_dir)
        captured["unit_name"] = unit_name
        return {
            "commit": "0123456789abcdef0123456789abcdef01234567",
            "installed_dir": installed_dir,
            "units": {
                name: {"installed_path": installed_dir / name,
                       "sha256": f"hash-{name}"}
                for name in scheduler.unit_names(unit_name)
            },
        }

    monkeypatch.setattr(scheduler, "install_units", fake_install)
    cli_commands.install_units_command(config, installed)
    assert captured["repo_dir"] == home
    assert captured["unit_name"] == "website"
    assert captured["repo_dir"] != config.repo_dir


def test_doctor_report_routes_home_checks_to_deploy_home(
    monkeypatch, tmp_path,
):
    """Issue #330: `orbi doctor` compares unit drift and the editable CLI
    source against the deployment home's templates and checkout — never
    the delivery checkout (which may be a foreign repo)."""
    from orbi import cli_source, scheduler, systemd_deploy

    config, installed = _deploy_world(tmp_path, drift=False)
    home = tmp_path / "home"
    home.mkdir()
    config = dataclasses.replace(config, deploy_home=home)
    config = dataclasses.replace(config, unit_name="website")
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    seen = {}

    def spy_unit_status(repo_dir, installed_dir, unit_name=None, *,
                        max_concurrency=1, insights=True, sched=None):
        seen["units"] = Path(repo_dir)
        seen["unit_name"] = unit_name
        return []

    def spy_cli_source(expected_repo_dir):
        seen["cli"] = Path(expected_repo_dir)
        return {"actual": str(home)}

    monkeypatch.setattr(
        scheduler, "unit_status", spy_unit_status,
    )
    monkeypatch.setattr(cli_source, "cli_source", spy_cli_source)
    monkeypatch.setattr(cli_source, "drift_line", lambda source: None)
    report = cli_doctor.doctor_report(config, installed)
    assert seen["units"] == home
    assert seen["unit_name"] == "website"
    assert seen["cli"] == home
    assert home != config.repo_dir
    assert "unit_drift: clean" in report.splitlines()
    assert f"cli_source: clean source={home}" in report.splitlines()


def test_main_install_units_prints_report_and_returns_zero(
    monkeypatch, tmp_path, capsys,
):
    config = tmp_path / "orbi.toml"
    config.write_text("source_repos = [\"owner.invalid/repo\"]\n",
                      encoding="utf-8")
    _write_prompts(tmp_path)
    seen = {}

    def fake_command(cfg, installed_dir):
        seen["installed_dir"] = installed_dir
        return "deployed commit=abc installed_dir=/x"

    monkeypatch.setattr(cli_commands, "install_units_command", fake_command)
    assert orbi.main([
        "install-units", "--config", str(config),
        "--installed-dir", str(tmp_path / "u"),
    ]) == 0
    assert seen["installed_dir"] == tmp_path / "u"
    out = capsys.readouterr().out
    assert "deployed commit=abc installed_dir=/x" in out


def _git_checkout_with_release_tag(tmp_path):
    """A bare origin plus a deploy-home clone carrying one annotated
    official release tag (the ExecStartPre sync's real git world)."""
    origin = tmp_path / "origin.git"
    runner.run_command(["git", "init", "--bare", "-b", "main", str(origin)])
    home = tmp_path / "deploy"
    runner.run_command(["git", "clone", str(origin), str(home)])
    runner.run_command(
        ["git", "config", "user.email", "pilot@test.local"], cwd=home,
    )
    runner.run_command(
        ["git", "config", "user.name", "Pilot"], cwd=home,
    )
    (home / "a.txt").write_text("a", encoding="utf-8")
    runner.run_command(["git", "add", "."], cwd=home)
    runner.run_command(["git", "commit", "-m", "c1"], cwd=home)
    commit = runner.run_command(["git", "rev-parse", "HEAD"], cwd=home)
    runner.run_command(
        ["git", "tag", "-a", "v0.4.2", "-m", "v0.4.2", commit], cwd=home,
    )
    runner.run_command(["git", "push", "origin", "main", "--tags"], cwd=home)
    return home, commit


def test_main_sync_engine_source_locks_the_deploy_home(
    tmp_path, monkeypatch,
):
    """Issue #535: `orbi sync-engine-source` is the ExecStartPre entry.
    Against real git it brings the deploy home to the configured channel
    (the annotated tag dereferences to its commit, detached HEAD) and
    exits 0; a fail-closed sync exits 1 with the structured line."""
    home, commit = _git_checkout_with_release_tag(tmp_path)
    _write_prompts(home)
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner.invalid/repo"]\n'
        'deploy_home = "deploy"\n'
        'engine_source_track = "tag:v0.4.2"\n',
        encoding="utf-8",
    )
    assert orbi.main([
        "sync-engine-source", "--config", str(config_path),
    ]) == 0
    assert runner.run_command(
        ["git", "rev-parse", "HEAD"], cwd=home,
    ) == commit
    assert runner.run_command(
        ["git", "rev-parse", "v0.4.2"], cwd=home,
    ) != commit  # the annotated tag object is not what HEAD points at


def test_main_sync_engine_source_fails_closed_on_a_dirty_checkout(
    tmp_path, monkeypatch, caplog,
):
    home, commit = _git_checkout_with_release_tag(tmp_path)
    (home / "a.txt").write_text("dirty", encoding="utf-8")
    _write_prompts(home)
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner.invalid/repo"]\n'
        'deploy_home = "deploy"\n'
        'engine_source_track = "tag:v0.4.2"\n',
        encoding="utf-8",
    )
    with caplog.at_level("ERROR"):
        assert orbi.main([
            "sync-engine-source", "--config", str(config_path),
        ]) == 1
    assert "deploy_home_dirty" in caplog.text
    assert "fix=" in caplog.text
    # Fail closed: the head is untouched.
    assert runner.run_command(["git", "rev-parse", "HEAD"], cwd=home) == commit


# --- setup (Issue #117) -------------------------------------------------------



def _setup_result() -> dict:
    """A complete run_setup result document (format_setup contract)."""
    return {
        "setup": "ok",
        "version": 2,
        "base_branch": "main",
        "cli": {
            "action": "verified",
            "source": "/repo/orbi.py",
        },
        "repos": [
            {
                "repo": "owner.invalid/repo",
                "permission": "ADMIN",
                "default_branch": "main",
                "labels": {"aligned": 7, "total": 7},
            },
        ],
        "service": {
            "installed": True,
            "installed_path": "/u/.config/systemd/user/orbi@.service",
            "sha256": "ab" * 32,
        },
        "timer": {
            "instances": {
                "orbi@1.timer": {
                    "enabled": True, "active": True, "next": "-",
                },
                "orbi@2.timer": {
                    "enabled": True, "active": True, "next": "-",
                },
            },
        },
        # Issue #2609: the weekly insights timer's own state.
        "insights": {
            "installed": True,
            "timer": {
                "unit": "orbi-insights@1.timer",
                "enabled": True,
                "active": False,
                "next": "-",
            },
        },
        "checkout": {
            "remote": "origin",
            "branch": "main",
            "clean": True,
            "base_fresh": True,
            "remote_url": "git@github.com:owner.invalid/repo.git",
            "remote_protocol": "ssh",
            "migrated": False,
            "ssh_reachable": True,
            "transport_reachable": True,
        },
    }

def _setup_world(tmp_path):
    config = tmp_path / "orbi.toml"
    config.write_text("source_repos = [\"owner.invalid/repo\"]\n",
                      encoding="utf-8")
    _write_prompts(tmp_path)
    return config


def test_main_setup_prints_key_value_lines_and_returns_zero(
    monkeypatch, tmp_path, capsys,
):
    config = _setup_world(tmp_path)
    seen = {}
    result = _setup_result()

    def fake_run_setup(cfg, installed_dir, **kwargs):
        seen["config"] = cfg
        seen["installed_dir"] = installed_dir
        seen.update(kwargs)
        return result

    monkeypatch.setattr(orbi.pilot_setup, "run_setup", fake_run_setup)
    assert orbi.main([
        "setup", "--config", str(config),
        "--installed-dir", str(tmp_path / "u"),
    ]) == 0
    assert seen["installed_dir"] == tmp_path / "u"
    assert seen["repos"] is None
    assert seen["config"].source_repos == ("owner.invalid/repo",)
    out = capsys.readouterr().out
    assert "setup=ok" in out
    # Issue #1576: without a terminal, setup prints the suggest hint
    # instead of asking (and makes no extra call).
    assert (
        "Run 'orbi suggest --repo owner.invalid/repo' to get three suggested Issues."
        in out
    )


def test_main_setup_json_prints_the_equivalent_document(
    monkeypatch, tmp_path, capsys,
):
    config = _setup_world(tmp_path)
    result = {"setup": "ok", "version": 1, "base_branch": "main"}
    monkeypatch.setattr(
        orbi.pilot_setup, "run_setup",
        lambda cfg, installed_dir, **kwargs: result,
    )
    assert orbi.main([
        "setup", "--json", "--config", str(config),
    ]) == 0
    out = capsys.readouterr().out
    assert json.loads(out) == result


def test_main_setup_repo_override_is_passed_through(
    monkeypatch, tmp_path, capsys,
):
    config = _setup_world(tmp_path)
    seen = {}

    def fake_run_setup(cfg, installed_dir, **kwargs):
        seen.update(kwargs)
        return _setup_result()

    monkeypatch.setattr(orbi.pilot_setup, "run_setup", fake_run_setup)
    assert orbi.main([
        "setup", "--repo", "owner.invalid/repo", "--config", str(config),
    ]) == 0
    assert seen["repos"] == ["owner.invalid/repo"]


def test_main_setup_config_failure_prints_structured_reason(
    monkeypatch, tmp_path, capsys,
):
    config = _setup_world(tmp_path)
    monkeypatch.setattr(
        config_domain, "load_config",
        lambda path, **kwargs: (_ for _ in ()).throw(
            ValueError("API key for provider 'ollama' references environment variable OLLAMA_API_KEY is not set")
        ),
    )
    assert orbi.main(["setup", "--config", str(config)]) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("setup_failed reason=API key")
    assert "Traceback" not in captured.err


def test_main_non_setup_config_failure_logs_structured_reason(
    monkeypatch, tmp_path, caplog,
):
    config = _setup_world(tmp_path)
    monkeypatch.setattr(
        config_domain, "load_config",
        lambda path, **kwargs: (_ for _ in ()).throw(
            ValueError("invalid configuration"),
        ),
    )
    with caplog.at_level("ERROR"):
        assert orbi.main(["status", "--config", str(config)]) == 1
    assert len(caplog.records) == 1
    assert caplog.records[0].message.endswith(
        "config_invalid reason=invalid configuration",
    )


def test_main_setup_failure_prints_the_reason_and_returns_nonzero(
    monkeypatch, tmp_path, capsys,
):
    config = _setup_world(tmp_path)

    def failing(cfg, installed_dir, **kwargs):
        raise orbi.pilot_setup.SetupError(
            "insufficient permission for owner.invalid/repo",
        )

    monkeypatch.setattr(orbi.pilot_setup, "run_setup", failing)
    assert orbi.main([
        "setup", "--config", str(config),
    ]) == 1
    err = capsys.readouterr().err
    assert "setup_failed" in err
    assert "insufficient permission" in err


def test_doctor_report_reports_the_notify_finding(tmp_path, monkeypatch):
    """Issue #1673: a chat id without a token is a doctor finding that
    names the variable and the env file, never the (absent) value."""
    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    monkeypatch.delenv("ORBI_TELEGRAM_BOT_TOKEN", raising=False)
    config = dataclasses.replace(config, telegram_chat_id="-1001234567890")
    report = cli_doctor.doctor_report(config, installed)
    assert any(
        line.startswith("notify:") and "ORBI_TELEGRAM_BOT_TOKEN" in line
        for line in report.splitlines()
    )


def test_doctor_report_reports_provider_key_finding(tmp_path, monkeypatch):
    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    config = dataclasses.replace(config, pi_provider_key_finding={
        "provider": "ollama", "variable": "OLLAMA_API_KEY",
        "state": "is set but empty", "path": tmp_path / ".orbi/pi-providers.json",
    })
    report = cli_doctor.doctor_report(config, installed)
    assert (
        "model_endpoint: provider=ollama key=OLLAMA_API_KEY "
        f"is set but empty (file: {tmp_path / '.orbi/pi-providers.json'})"
    ) in report.splitlines()


def test_doctor_report_clean(tmp_path, monkeypatch):
    config, installed = _deploy_world(tmp_path, drift=False)
    calls = _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    assert lines[0] == f"repo: {config.repo_dir}"
    assert lines[1] == "commit: 0123456789abcdef0123456789abcdef01234567"
    assert "unit_drift: clean" in lines
    assert "deploy_home: clean" in lines
    assert "  merge_gate: PASS repo=owner.invalid/repo branch=main protection readable" in lines
    # Both units are reported with their installed hash.
    from orbi import scheduler, systemd_deploy
    status = scheduler.unit_status(config.repo_dir, installed)
    for entry in status:
        assert (
            f"  {entry['unit']}: sha256={entry['installed_sha256']}"
        ) in lines
    # The git transport (Issue #114): the checkout's origin is SSH for
    # the configured source repo and the SSH probe succeeded.
    assert (
        "transport: remote=origin "
        "url=git@github.com:owner.invalid/repo.git protocol=ssh "
        "expected=git@github.com:owner.invalid/repo.git "
        "ssh_reachable=true transport_reachable=true"
    ) in lines
    # The probe is the real read-only command (verified against the
    # live CLI: exit 0 = reachable + authenticated).
    assert [
        "git", "ls-remote", "git@github.com:owner.invalid/repo.git",
    ] in calls
    # Issue #149: all FOUR instances are reported (the doctor world runs
    # at capacity two); Issue #827: the instance set follows the
    # configured capacity.
    assert "orbi@1.timer: active enabled" in lines
    assert "orbi@2.timer: active enabled" in lines
    assert "orbi@1.service: active" in lines
    assert "orbi@2.service: active" in lines
    assert "slots: 0/2" in lines
    assert "pi: none" in lines
    assert "source: owner.invalid/repo" in lines
    assert "  current: -" in lines
    assert "journal:" in lines
    assert "  line one" in lines
    assert "  line two" in lines
    # The exact read-only commands (verified against the live machine:
    # instance names, never the bare template name).
    for unit in ("orbi@1.timer", "orbi@2.timer",
                 "orbi@1.service", "orbi@2.service"):
        assert [
            "systemctl", "--user", "show", "-p", "ActiveState",
            "--value", unit,
        ] in calls
    for unit in ("orbi@1.timer", "orbi@2.timer"):
        assert ["systemctl", "--user", "is-enabled", unit] in calls
    assert ["systemctl", "--user", "is-enabled", "orbi@1.service"] not in calls
    # Issue #849: the journal tail goes through the scheduler layer —
    # one bounded `journalctl` query per service instance.
    for unit in ("orbi@1.service", "orbi@2.service"):
        assert [
            "timeout", "30", "journalctl", "--user", "-u", unit,
            "-n", "20", "--no-pager", "-q",
        ] in calls
    # Issue #747: no hand-written units in this world — the scan runs
    # and reports zero.
    assert "unmanaged_units: 0" in lines


def test_doctor_report_lists_unmanaged_units(tmp_path, monkeypatch):
    """Issue #747: hand-written orbi units without the @ template form
    bypass every deployment's check_unit_drift, so doctor must surface
    them with their ORBI_CONFIG and the repair path."""
    from orbi import scheduler, systemd_deploy

    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    core_cfg = tmp_path / "zcode-core" / "orbi-zai.toml"
    core_cfg.parent.mkdir()
    (installed / "orbi-core.service").write_text(
        f"[Service]\nEnvironment=ORBI_CONFIG={core_cfg}\n", encoding="utf-8",
    )
    (installed / "orbi-core-2.service").write_text(
        f"[Service]\nEnvironment=ORBI_CONFIG=\"{core_cfg}\"\n",
        encoding="utf-8",
    )
    (installed / "orbi-core.timer").write_text(
        "[Timer]\nOnCalendar=*-*-* *:00/5\n", encoding="utf-8",
    )
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    assert "unmanaged_units: 3" in lines
    assert (
        f"  orbi-core.service (ORBI_CONFIG={core_cfg.resolve()})"
    ) in lines
    assert (
        f"  orbi-core-2.service (ORBI_CONFIG={core_cfg.resolve()})"
    ) in lines
    # A timer carries no ORBI_CONFIG — rendered as '-'.
    assert "  orbi-core.timer (ORBI_CONFIG=-)" in lines
    assert (
        f"  fix: {scheduler.UNMANAGED_FIX}"
    ) in lines
    # The managed template units are NOT listed as unmanaged.
    assert "  orbi@.service (ORBI_CONFIG=" not in report


def test_doctor_report_includes_the_engine_source_channel(
    tmp_path, monkeypatch,
):
    """Issue #535: doctor reports the configured engine source track,
    the resolved ref/tag and the deployment home's HEAD SHA."""
    config, installed = _deploy_world(tmp_path, drift=False)
    config = dataclasses.replace(config, engine_source_track="tag:v0.4.2")
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    assert (
        "engine_source: track=tag:v0.4.2 resolved=refs/tags/v0.4.2 "
        "head=0123456789abcdef0123456789abcdef01234567"
    ) in report.splitlines()


def test_doctor_report_resolves_the_release_track(
    tmp_path, monkeypatch,
):
    """Issue #535: `release` resolves to the newest official semver tag
    the doctor can see locally (pre-releases excluded)."""
    config, installed = _deploy_world(tmp_path, drift=False)
    config = dataclasses.replace(config, engine_source_track="release")
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    assert (
        "engine_source: track=release resolved=refs/tags/v0.4.8 "
        "head=0123456789abcdef0123456789abcdef01234567"
    ) in report.splitlines()


def test_doctor_report_defaults_the_engine_source_track_to_main(
    tmp_path, monkeypatch,
):
    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    assert (
        "engine_source: track=main resolved=refs/remotes/origin/main "
        "head=0123456789abcdef0123456789abcdef01234567"
    ) in report.splitlines()


def test_doctor_report_reports_a_failed_engine_source_channel(
    tmp_path, monkeypatch,
):
    """Issue #535: doctor is the diagnostic report — an unresolvable
    channel is REPORTED with its structured reason while the rest of
    the health report stays readable (the fail-closed gate is the
    ExecStartPre sync / the freshness gate, not doctor)."""
    config, installed = _deploy_world(tmp_path, drift=False)
    config = dataclasses.replace(config, engine_source_track="tag:v9.9.9")
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    failed = [
        line for line in report.splitlines()
        if line.startswith("engine_source: FAILED")
    ]
    assert len(failed) == 1
    assert "engine_source_unresolved" in failed[0]
    assert "reason=tag_not_found" in failed[0]
    assert "unit_drift: clean" in report.splitlines()


def test_doctor_report_reports_a_drifted_engine_source_channel(
    tmp_path, monkeypatch,
):
    """Issue #535: a checkout not yet at the channel's resolved commit
    (e.g. the track was edited after the last start) is REPORTED as
    DRIFT with both SHAs — the next service start syncs it."""
    config, installed = _deploy_world(tmp_path, drift=False)
    config = dataclasses.replace(config, engine_source_track="tag:v0.4.2")
    _fake_doctor_commands(
        monkeypatch,
        engine_expected="9999999999999999999999999999999999999999",
    )
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    drifted = [
        line for line in report.splitlines()
        if line.startswith("engine_source: DRIFT")
    ]
    assert len(drifted) == 1
    assert "track=tag:v0.4.2" in drifted[0]
    assert "expected=9999999999999999999999999999999999999999" in drifted[0]


def test_doctor_report_reports_dirty_deploy_home(tmp_path, monkeypatch):
    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(
        monkeypatch,
        dirty=(
            " M src/orbi/pilot_setup.py\n"
            " D deleted.py\n"
            "R  old.py -> new.py\n"
            "?? ignored.txt\n"
        ),
    )
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    assert "deploy_home: DRIFT" in lines
    assert "  files: src/orbi/pilot_setup.py, deleted.py, old.py -> new.py" in lines
    assert "ignored.txt" not in report
    assert (
        "  fix: git -C " + str(config.deploy_home)
        + " stash && systemctl --user start orbi@1.service"
    ) in lines


def test_doctor_report_reports_a_failed_transport(tmp_path, monkeypatch):
    """Issue #114: doctor is the diagnostic report — a failed transport
    (SSH unreachable) is REPORTED with the structured reason, not
    raised: the rest of the health report stays readable. The
    fail-fast gate is the pre-start check, not doctor."""
    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(monkeypatch, ssh_down=True)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    failed = [line for line in lines if line.startswith("transport: FAILED")]
    assert len(failed) == 1
    assert "ssh_unreachable" in failed[0]
    assert "Permission denied (publickey)" in failed[0]
    # The report continues past the transport failure.
    assert "slots: 0/2" in lines
    assert "journal:" in lines


def test_doctor_report_drift_carries_paths_hashes_and_fix(
    tmp_path, monkeypatch,
):
    config, installed = _deploy_world(tmp_path, drift=True)
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    from orbi import scheduler, systemd_deploy
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    assert "unit_drift: DRIFT" in lines
    drifted = [
        e for e in scheduler.unit_status(
            config.repo_dir, installed,
        ) if e["drifted"]
    ]
    assert len(drifted) == 1
    entry = drifted[0]
    assert (
        f"  {entry['unit']}: repo={entry['repo_path']} "
        f"installed={entry['installed_path']} "
        f"repo_sha256={entry['repo_sha256']} "
        f"installed_sha256={entry['installed_sha256']}"
    ) in lines
    assert f"  fix: {scheduler.FIX_COMMAND}" in lines


def _fake_cli_source(monkeypatch, drifted: bool = False) -> dict:
    """Stub the read-only CLI source check (Issue #152) for the doctor
    tests: a clean editable source from the world's checkout, or a
    drifted site-packages source with the exact fix command."""
    import types

    if drifted:
        actual = Path(
            "/home/u/.local/share/uv/tools/orbi/"
            "lib/python3.14/site-packages/orbi/__init__.py",
        )
    else:
        actual = None  # filled per-world below
    state = {"actual": actual}

    def fake_cli_source(expected_repo_dir):
        if state["actual"] is None:
            state["actual"] = (
                Path(expected_repo_dir)
                / "src" / "orbi" / "__init__.py"
            )
        return {
            "actual": Path(state["actual"]),
            "expected": Path(expected_repo_dir).resolve(),
            "editable": not drifted,
            "fix": (
                "uv tool install --force --reinstall --editable "
                f"--python /usr/bin/python3 {Path(expected_repo_dir)}"
            ),
        }

    def fake_drift_line(source):
        if source["editable"]:
            return None
        from orbi.journal import quote_value

        return (
            "cli_source_drift "
            f"source={quote_value(str(source['actual']))} "
            f"expected={quote_value(str(source['expected']))} "
            f"fix={quote_value(source['fix'])}"
        )

    stub = types.SimpleNamespace(
        cli_source=fake_cli_source, drift_line=fake_drift_line,
    )
    monkeypatch.setattr(cli_doctor, "cli_source", stub)
    return state


def test_doctor_report_cli_source_clean(tmp_path, monkeypatch):
    """Issue #152: doctor read-only verifies that the running process
    imports `orbi` from the configured repo_dir (the editable
    uv tool install): the clean report names the import source."""
    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(monkeypatch)
    _fake_cli_source(monkeypatch, drifted=False)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    assert any(
        line.startswith("cli_source: clean") for line in lines
    ), report
    assert (
        "cli_source: clean source="
        f"{config.repo_dir / 'src' / 'orbi' / '__init__.py'}"
    ) in lines
    assert "cli_source_drift" not in report


def test_doctor_report_cli_source_drift_carries_source_expected_fix(
    tmp_path, monkeypatch,
):
    """Issue #152: a non-editable (site-packages) or stale source is
    REPORTED with the structured `cli_source_drift` line (actual path,
    expected repo_dir, the exact editable reinstall command) — the fix
    leads with the editable reinstall, never with
    `orbi install-units` alone. The report stays readable and
    the rest of the health report is still produced."""
    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(monkeypatch)
    _fake_cli_source(monkeypatch, drifted=True)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    assert "cli_source: DRIFT" in lines
    assert any(
        line.startswith("  cli_source_drift ")
        and "source=/home/u/.local/share/uv/tools/orbi/"
        in line
        and f"expected={config.repo_dir.resolve()}" in line
        and (
            'fix="uv tool install --force --reinstall --editable '
            '--python /usr/bin/python3 '
            f"{config.repo_dir}\""
        ) in line
        for line in lines
    ), f"drift line missing or malformed in:\n{report}"
    # The report continues past the drift (doctor is read-only).
    assert "slots: 0/2" in lines
    assert "journal:" in lines


def test_doctor_report_missing_installed_unit_is_drift(tmp_path, monkeypatch):
    config, installed = _deploy_world(tmp_path, drift=False)
    (installed / "orbi@.timer").unlink()
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    assert "unit_drift: DRIFT" in report
    assert "orbi@.timer" in report
    assert "installed_sha256=-" in report


def test_doctor_report_defaults_to_the_standard_installed_dir(
    tmp_path, monkeypatch,
):
    """Without --installed-dir the report checks the standard user dir
    (here pointed at the test world via ORBI_UNIT_DIR)."""
    config, installed = _deploy_world(tmp_path, drift=False)
    monkeypatch.setenv("ORBI_UNIT_DIR", str(installed))
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, None)
    assert "unit_drift: clean" in report


def test_doctor_report_shows_current_issue_and_session(tmp_path, monkeypatch):
    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(monkeypatch)
    issue = {"number": 7, "title": "task",
             "url": "https://github.com/owner.invalid/repo/issues/7"}
    monkeypatch.setattr(
        cli_status, "current_issue", lambda repo: issue,
    )
    session = (config.repo_dir / ".worktrees" / "w" / ".pi-session"
               / "s.jsonl")
    session.parent.mkdir(parents=True)
    session.write_text("{}", encoding="utf-8")
    report = cli_doctor.doctor_report(config, installed)
    assert "  current: #7 task https://github.com/owner.invalid/repo/issues/7" in report
    assert f"pi: {session}" in report


def _write_orbi_unit(installed: Path, name: str, config: Path) -> Path:
    """One installed systemd unit pointing ORBI_CONFIG at ``config``."""
    unit = installed / name
    unit.write_text(
        f"[Service]\nEnvironment=ORBI_CONFIG={config}\n",
        encoding="utf-8",
    )
    return unit


def _source_pool_world(tmp_path, repos=("owner.invalid/repo",)):
    """A deployment world with an on-disk current config path."""
    config, installed = _deploy_world(tmp_path, drift=False)
    this_config = tmp_path / "this-deploy" / "orbi.toml"
    this_config.parent.mkdir()
    this_config.write_text(
        "source_repos = [" + ", ".join(f'"{repo}"' for repo in repos)
        + "]\n",
        encoding="utf-8",
    )
    config = dataclasses.replace(
        config, config_path=this_config, source_repos=tuple(repos),
    )
    return config, installed, this_config


def _other_config(
    path: Path, repos=("owner.invalid/repo",), *, body: str | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if body is None:
        body = (
            "source_repos = ["
            + ", ".join(f'"{repo}"' for repo in repos)
            + "]\n"
        )
    path.write_text(body, encoding="utf-8")
    return path


def test_doctor_source_pool_reports_overlap_between_named_deployments(
    tmp_path, monkeypatch,
):
    """Issue #1519 acceptance 1: two differently named deployments that
    serve the same repository are reported as FAILED with the repository,
    both config paths and the repair action."""
    config, installed, this_config = _source_pool_world(tmp_path)
    _write_orbi_unit(installed, "orbi-this.service", this_config)
    other_config = _other_config(
        tmp_path / "other-deploy" / "orbi.toml", ("owner.invalid/repo",),
    )
    _write_orbi_unit(installed, "orbi-other.service", other_config)
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    failed = [
        line for line in lines if line.startswith("source_pool: FAILED")
    ]
    assert len(failed) == 1, report
    assert "repo=owner.invalid/repo" in failed[0]
    assert f"this_config={this_config.resolve()}" in failed[0]
    assert f"other_config={other_config.resolve()}" in failed[0]
    assert "max_concurrency" in failed[0]
    assert not any(
        line.startswith("source_pool: healthy") for line in lines
    )


def test_doctor_source_pool_is_healthy_for_slots_and_aliases(
    tmp_path, monkeypatch,
):
    """Issue #1519 acceptance 2: one deployment referenced by several
    slots and a symlink alias is a single deployment — no false conflict."""
    config, installed, this_config = _source_pool_world(tmp_path)
    _write_orbi_unit(installed, "orbi-this-1.service", this_config)
    _write_orbi_unit(installed, "orbi-this-2.service", this_config)
    alias = tmp_path / "this-deploy" / "alias.toml"
    alias.symlink_to(this_config)
    _write_orbi_unit(installed, "orbi-alias.service", alias)
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    assert "source_pool: healthy deployments=1" in lines
    assert not any(line.startswith("source_pool: FAILED") for line in lines)


def test_doctor_source_pool_is_healthy_for_disjoint_pools(
    tmp_path, monkeypatch,
):
    """Issue #1519: disjoint task pools report a healthy result."""
    config, installed, this_config = _source_pool_world(tmp_path)
    _write_orbi_unit(installed, "orbi-this.service", this_config)
    other_config = _other_config(
        tmp_path / "other-deploy" / "orbi.toml", ("someone/else",),
    )
    _write_orbi_unit(installed, "orbi-other.service", other_config)
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    assert "source_pool: healthy deployments=2" in report.splitlines()


def test_doctor_source_pool_detects_repository_case_variants(
    tmp_path, monkeypatch,
):
    """Issue #1519 acceptance 3: GitHub repository identifiers are
    compared case-insensitively."""
    config, installed, this_config = _source_pool_world(tmp_path)
    _write_orbi_unit(installed, "orbi-this.service", this_config)
    other_config = _other_config(
        tmp_path / "other-deploy" / "orbi.toml", ("OWNER.INVALID/Repo",),
    )
    _write_orbi_unit(installed, "orbi-other.service", other_config)
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    failed = [
        line for line in report.splitlines()
        if line.startswith("source_pool: FAILED")
    ]
    assert len(failed) == 1, report
    assert "repo=owner.invalid/repo" in failed[0]
    assert f"other_config={other_config.resolve()}" in failed[0]


@pytest.mark.parametrize(
    ("kind", "marker", "body"),
    (
        ("missing", "reason=missing", None),
        ("unreadable", "reason=unreadable", None),
        ("malformed", "reason=malformed", "source_repos = [\n"),
        ("invalid_empty_list", "reason=invalid_source_repos", "source_repos = []\n"),
        ("invalid_type", "reason=invalid_source_repos", 'source_repos = "owner.invalid/repo"\n'),
        ("invalid_element", "reason=invalid_source_repos", 'source_repos = ["owner.invalid/repo", 3]\n'),
        ("invalid_empty_string", "reason=invalid_source_repos", 'source_repos = [""]\n'),
    ),
)
def test_doctor_source_pool_reports_incomplete_discovered_config(
    tmp_path, monkeypatch, kind, marker, body,
):
    """Issue #1519 acceptance 4: a missing/unreadable/malformed/invalid
    discovered config is an explicit INCOMPLETE diagnosis, never an
    all-clear."""
    config, installed, this_config = _source_pool_world(tmp_path)
    _write_orbi_unit(installed, "orbi-this.service", this_config)
    other_config = tmp_path / "other-deploy" / "orbi.toml"
    if kind == "unreadable":
        # A directory can never be a config: read_text raises OSError.
        other_config.mkdir(parents=True)
    elif body is not None:
        _other_config(other_config, body=body)
    # "missing": the unit points at a path that is never created.
    _write_orbi_unit(installed, "orbi-other.service", other_config)
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    incomplete = [
        line for line in lines if line.startswith("source_pool: INCOMPLETE")
    ]
    assert len(incomplete) == 1, report
    assert f"config={other_config.resolve()}" in incomplete[0]
    assert marker in incomplete[0]
    assert "fix=" in incomplete[0]
    assert not any(
        line.startswith("source_pool: healthy") for line in lines
    )


def test_doctor_source_pool_reports_each_overlap_once(
    tmp_path, monkeypatch,
):
    """Issue #1519: a duplicate repository entry in a discovered config
    and two overlapping deployments each produce exactly one FAILED line
    per (repository, config) pair, deterministically."""
    config, installed, this_config = _source_pool_world(tmp_path)
    _write_orbi_unit(installed, "orbi-this.service", this_config)
    first = _other_config(
        tmp_path / "b-deploy" / "orbi.toml",
        body='source_repos = ["owner.invalid/repo", "XQLIU/orbi"]\n',
    )
    second = _other_config(
        tmp_path / "a-deploy" / "orbi.toml", ("owner.invalid/repo",),
    )
    _write_orbi_unit(installed, "orbi-b.service", first)
    _write_orbi_unit(installed, "orbi-a.service", second)
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    report = cli_doctor.doctor_report(config, installed)
    failed = [
        line for line in report.splitlines()
        if line.startswith("source_pool: FAILED")
    ]
    assert len(failed) == 2, report
    # Deterministic: sorted by other config path, one line per pair.
    assert f"other_config={second.resolve()}" in failed[0]
    assert f"other_config={first.resolve()}" in failed[1]


def test_installed_unit_configs_discovers_systemd_and_launchd_fixtures(
    tmp_path,
):
    """Issue #1519 acceptance 5: systemd and launchd fixtures both
    discover their ORBI_CONFIG through the existing abstraction."""
    import plistlib

    from orbi import launchd_deploy

    other_config = _other_config(
        tmp_path / "other-deploy" / "orbi.toml", ("owner.invalid/repo",),
    )

    systemd_dir = tmp_path / "systemd-units"
    systemd_dir.mkdir()
    _write_orbi_unit(systemd_dir, "orbi-other.service", other_config)
    assert source_pool.installed_unit_configs(systemd_dir) == (
        (other_config.resolve(), "orbi-other.service"),
    )

    launchd_dir = tmp_path / "launchd-units"
    launchd_dir.mkdir()
    (launchd_dir / "org.orbi.other.runner.1.plist").write_bytes(
        plistlib.dumps({
            "Label": "org.orbi.other.runner.1",
            "EnvironmentVariables": {"ORBI_CONFIG": str(other_config)},
        }),
    )
    assert source_pool.installed_unit_configs(
        launchd_dir, launchd_deploy.LaunchdScheduler(),
    ) == (
        (other_config.resolve(), "org.orbi.other.runner.1.plist"),
    )


def test_main_doctor_reports_source_pool_overlap_via_cli(
    tmp_path, monkeypatch, capsys,
):
    """Issue #1519: the user-facing `orbi doctor` command reaches the
    task-pool diagnosis — the real public CLI entry point, not only the
    helper it calls."""
    config, installed, this_config = _source_pool_world(tmp_path)
    _write_prompts(this_config.parent)
    _write_orbi_unit(installed, "orbi-this.service", this_config)
    other_config = _other_config(
        tmp_path / "other-deploy" / "orbi.toml", ("owner.invalid/repo",),
    )
    _write_orbi_unit(installed, "orbi-other.service", other_config)
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    assert orbi.main([
        "doctor", "--config", str(this_config),
        "--installed-dir", str(installed),
    ]) == 3
    out = capsys.readouterr().out
    assert (
        f"source_pool: FAILED repo=owner.invalid/repo "
        f"this_config={this_config.resolve()}" in out
    )
    assert f"other_config={other_config.resolve()}" in out
    assert "fix=" in out
    assert out.splitlines()[-1].startswith("doctor=attention failed=")
    assert "source_pool" in out.splitlines()[-1]


def test_doctor_source_pool_never_loads_or_mutates_other_deployments(
    tmp_path, monkeypatch,
):
    """Issue #1519 acceptance 6: comparing pools reads only source_repos;
    it never loads another deployment's env file or provider secrets."""
    config, installed, this_config = _source_pool_world(tmp_path)
    _write_orbi_unit(installed, "orbi-this.service", this_config)
    other_home = tmp_path / "other-deploy"
    (other_home / ".orbi").mkdir(parents=True)
    (other_home / ".orbi" / "env").write_text(
        "PI_MODEL_API_KEY=secret-value\n", encoding="utf-8",
    )
    other_config = _other_config(
        other_home / "orbi.toml", ("owner.invalid/repo",),
        body=(
            'source_repos = ["owner.invalid/repo"]\n'
            f'repo_dir = "{other_home}"\n'
            'pi_provider = "openai"\n'
        ),
    )
    _write_orbi_unit(installed, "orbi-other.service", other_config)
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)

    calls: list = []
    monkeypatch.setattr(
        config_domain, "load_config",
        lambda *args, **kwargs: calls.append(args),
    )
    before = dict(os.environ)
    report = cli_doctor.doctor_report(config, installed)
    assert "source_pool: FAILED" in report
    assert calls == []
    assert "PI_MODEL_API_KEY" not in os.environ
    assert dict(os.environ) == before


def _deployment_toml(
    repos, *, repo_dir: Path, capacity: int = 1,
) -> str:
    return (
        "source_repos = ["
        + ", ".join(f'"{repo}"' for repo in repos)
        + "]\n"
        + f"max_concurrency = {capacity}\n"
        + f'repo_dir = "{repo_dir}"\n'
    )


def test_doctor_lists_each_installed_deployment_with_capacity_and_slots(
    tmp_path, monkeypatch,
):
    """Issue #2689 acceptance 1/2: three installed deployments, one
    referenced by two instances and one through a symlink, are listed
    once each with resolved path, repositories, capacity and held slots;
    the current deployment is marked and its held issue is shown in the
    same format as doctor's own slot lines."""
    from orbi import pilot_slots

    config, installed, this_config = _source_pool_world(
        tmp_path, repos=("acme/shop",),
    )
    _write_orbi_unit(installed, "orbi-this-1.service", this_config)
    _write_orbi_unit(installed, "orbi-this-2.service", this_config)
    a_repo = tmp_path / "a-repo"
    b_repo = tmp_path / "b-repo"
    a_config = _other_config(
        tmp_path / "a-deploy" / "orbi.toml",
        body=_deployment_toml(
            ("acme/api", "acme/api-docs"),
            repo_dir=a_repo, capacity=1,
        ),
    )
    alias = tmp_path / "a-deploy" / "alias.toml"
    alias.symlink_to(a_config)
    _write_orbi_unit(installed, "orbi-a.service", a_config)
    _write_orbi_unit(installed, "orbi-a-alias.service", alias)
    b_config = _other_config(
        tmp_path / "b-deploy" / "orbi.toml",
        body=_deployment_toml(("acme/web",), repo_dir=b_repo, capacity=3),
    )
    _write_orbi_unit(installed, "orbi-b.service", b_config)
    held = pilot_slots.acquire_slot(config.slot_dir, 2, os.getpid())
    assert held is not None
    try:
        pilot_slots.mark_slot_delivery(held, "acme/shop", 42)
        _fake_doctor_commands(monkeypatch)
        _quiet_issue_read(monkeypatch)
        report = cli_doctor.doctor_report(config, installed)
    finally:
        held.release()
    lines = report.splitlines()
    assert "source_pool: healthy deployments=3" in lines
    deployments = [line for line in lines if " repos=" in line]
    assert deployments == [
        f"  {a_config.resolve()} repos=acme/api,acme/api-docs "
        "capacity=1 held=0",
        f"  {b_config.resolve()} repos=acme/web capacity=3 held=0",
        f"  {this_config.resolve()} repos=acme/shop capacity=2 held=1 "
        "(this)",
    ]
    assert (
        f"    slot-1: pid={os.getpid()} issue=acme/shop#42" in lines
    )


def test_doctor_lists_another_deployments_live_slot_and_ignores_leftover(
    tmp_path, monkeypatch,
):
    """Issue #2689 acceptance 2: a slot held by a live process under
    another deployment shows its recorded Issue; a free slot with a
    leftover record does not."""
    from test_pilot_slots import run_slot_script

    config, installed, this_config = _source_pool_world(tmp_path)
    _write_orbi_unit(installed, "orbi-this.service", this_config)
    other_repo = tmp_path / "other-repo"
    other_config = _other_config(
        tmp_path / "other-deploy" / "orbi.toml",
        body=_deployment_toml(
            ("acme/api",), repo_dir=other_repo, capacity=2,
        ),
    )
    _write_orbi_unit(installed, "orbi-other.service", other_config)
    slot_dir = other_repo / ".orbi" / "slots"
    holder = run_slot_script(
        "import os, time\n"
        "from orbi import pilot_slots\n"
        f"state = {str(slot_dir)!r}\n"
        "slot = pilot_slots.acquire_slot(state, 2, os.getpid())\n"
        "pilot_slots.mark_slot_delivery(slot, 'acme/api', 7)\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n"
    )
    assert holder.stdout.readline().strip() == "ready"
    try:
        (slot_dir / "slot-2").write_text(
            "99999\nstale/repo#99\n", encoding="utf-8",
        )
        _fake_doctor_commands(monkeypatch)
        _quiet_issue_read(monkeypatch)
        report = cli_doctor.doctor_report(config, installed)
    finally:
        holder.terminate()
        holder.wait(timeout=10)
    lines = report.splitlines()
    assert (
        f"  {other_config.resolve()} repos=acme/api capacity=2 held=1"
        in lines
    )
    assert (
        f"    slot-1: pid={holder.pid} issue=acme/api#7" in lines
    )
    assert not any("stale/repo#99" in line for line in lines)
    assert not any("slot-2" in line for line in lines)


def test_doctor_lists_shared_slot_dir_once_and_flags_capacity_conflict(
    tmp_path, monkeypatch,
):
    """Issue #2689 acceptance 3: two configs sharing one slot directory
    show its held slots once (on the first) and both carry
    capacity_conflict when capacities differ."""
    from orbi import pilot_slots

    config, installed, this_config = _source_pool_world(tmp_path)
    _write_orbi_unit(installed, "orbi-this.service", this_config)
    shared_repo = tmp_path / "shared-repo"
    first_config = _other_config(
        tmp_path / "a-deploy" / "orbi.toml",
        body=_deployment_toml(
            ("acme/api",), repo_dir=shared_repo, capacity=2,
        ),
    )
    second_config = _other_config(
        tmp_path / "b-deploy" / "orbi.toml",
        body=_deployment_toml(
            ("acme/web",), repo_dir=shared_repo, capacity=3,
        ),
    )
    _write_orbi_unit(installed, "orbi-a.service", first_config)
    _write_orbi_unit(installed, "orbi-b.service", second_config)
    held = pilot_slots.acquire_slot(
        shared_repo / ".orbi" / "slots", 3, os.getpid(),
    )
    assert held is not None
    try:
        pilot_slots.mark_slot_delivery(held, "acme/api", 5)
        _fake_doctor_commands(monkeypatch)
        _quiet_issue_read(monkeypatch)
        report = cli_doctor.doctor_report(config, installed)
    finally:
        held.release()
    lines = report.splitlines()
    first_line = (
        f"  {first_config.resolve()} repos=acme/api capacity=2 held=1 "
        "capacity_conflict"
    )
    second_line = (
        f"  {second_config.resolve()} repos=acme/web capacity=3 held=1 "
        f"slots=shared with {first_config.resolve()} capacity_conflict"
    )
    assert first_line in lines
    assert second_line in lines
    slot_lines = [
        line for line in lines
        if "slot-1: pid=" in line and "acme/api#5" in line
    ]
    assert slot_lines == [
        f"    slot-1: pid={os.getpid()} issue=acme/api#5",
    ]
    assert lines.index(slot_lines[0]) == lines.index(first_line) + 1


@pytest.mark.parametrize(
    ("field", "reason"),
    (
        ("max_concurrency = 9\n", "invalid_max_concurrency"),
        ("repo_dir = 3\n", "invalid_repo_dir"),
    ),
)
def test_doctor_reports_invalid_other_config_capacity_or_repo_dir(
    tmp_path, monkeypatch, field, reason,
):
    """Issue #2689 acceptance 4: a sibling config with an invalid
    max_concurrency or non-string repo_dir is INCOMPLETE, is not listed,
    and doctor still completes."""
    config, installed, this_config = _source_pool_world(tmp_path)
    _write_orbi_unit(installed, "orbi-this.service", this_config)
    other_config = _other_config(
        tmp_path / "other-deploy" / "orbi.toml",
        body='source_repos = ["acme/api"]\n' + field,
    )
    _write_orbi_unit(installed, "orbi-other.service", other_config)
    _fake_doctor_commands(monkeypatch)
    _quiet_issue_read(monkeypatch)
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    incomplete = [
        line for line in lines if line.startswith("source_pool: INCOMPLETE")
    ]
    assert len(incomplete) == 1, report
    assert f"config={other_config.resolve()}" in incomplete[0]
    assert f"reason={reason}" in incomplete[0]
    assert not any(
        str(other_config.resolve()) in line and " repos=" in line
        for line in lines
    )
    assert not any(
        line.startswith("source_pool: healthy") for line in lines
    )


def test_doctor_lists_missing_repo_dir_as_no_slots(tmp_path, monkeypatch):
    """Issue #2689 acceptance 4: a repo_dir that does not exist is still
    listed with held=0."""
    config, installed, this_config = _source_pool_world(tmp_path)
    _write_orbi_unit(installed, "orbi-this.service", this_config)
    missing_repo = tmp_path / "does-not-exist"
    other_config = _other_config(
        tmp_path / "other-deploy" / "orbi.toml",
        body=_deployment_toml(
            ("acme/api",), repo_dir=missing_repo, capacity=2,
        ),
    )
    _write_orbi_unit(installed, "orbi-other.service", other_config)
    _fake_doctor_commands(monkeypatch)
    _quiet_issue_read(monkeypatch)
    report = cli_doctor.doctor_report(config, installed)
    assert (
        f"  {other_config.resolve()} repos=acme/api capacity=2 held=0"
        in report.splitlines()
    )


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root lists unreadable directories",
)
def test_doctor_reports_unlistable_sibling_slots_without_failing(
    tmp_path, monkeypatch,
):
    """Issue #2689 boundary: a sibling deployment whose slot directory
    cannot be listed is an INCOMPLETE diagnosis, never a doctor crash and
    never a false held=0; the rest of the report still prints."""
    config, installed, this_config = _source_pool_world(tmp_path)
    _write_orbi_unit(installed, "orbi-this.service", this_config)
    locked_repo = tmp_path / "locked-repo"
    slots = locked_repo / ".orbi" / "slots"
    slots.mkdir(parents=True)
    other_config = _other_config(
        tmp_path / "other-deploy" / "orbi.toml",
        body=_deployment_toml(
            ("acme/api",), repo_dir=locked_repo, capacity=1,
        ),
    )
    _write_orbi_unit(installed, "orbi-other.service", other_config)
    _fake_doctor_commands(monkeypatch)
    _quiet_issue_read(monkeypatch)
    slots.chmod(0o000)
    try:
        report = cli_doctor.doctor_report(config, installed)
    finally:
        slots.chmod(0o700)
    lines = report.splitlines()
    incomplete = [
        line for line in lines if line.startswith("source_pool: INCOMPLETE")
    ]
    assert len(incomplete) == 1, report
    assert f"config={other_config.resolve()}" in incomplete[0]
    assert "reason=unreadable_slots" in incomplete[0]
    assert "fix=" in incomplete[0]
    assert not any(
        str(other_config.resolve()) in line and " repos=" in line
        for line in lines
    )
    assert any(
        line.startswith(f"  {this_config.resolve()} ")
        and line.endswith("(this)")
        for line in lines
    )


def test_doctor_keeps_overlap_and_incomplete_lines_and_lists_readable(
    tmp_path, monkeypatch,
):
    """Issue #2689 acceptance 5: overlap FAILED and unreadable INCOMPLETE
    lines stay unchanged; readable deployments are still listed."""
    config, installed, this_config = _source_pool_world(tmp_path)
    _write_orbi_unit(installed, "orbi-this.service", this_config)
    overlap_config = _other_config(
        tmp_path / "a-overlap" / "orbi.toml",
        ("owner.invalid/repo", "OWNER.INVALID/repo"),
    )
    readable_config = _other_config(
        tmp_path / "b-readable" / "orbi.toml", ("acme/api",),
    )
    missing_config = tmp_path / "c-missing" / "orbi.toml"
    for name, path in (
        ("orbi-overlap.service", overlap_config),
        ("orbi-readable.service", readable_config),
        ("orbi-missing.service", missing_config),
    ):
        _write_orbi_unit(installed, name, path)
    _fake_doctor_commands(monkeypatch)
    _quiet_issue_read(monkeypatch)
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    assert any(
        line.startswith("source_pool: FAILED")
        and f"other_config={overlap_config.resolve()}" in line
        for line in lines
    )
    assert any(
        line.startswith("source_pool: INCOMPLETE")
        and f"config={missing_config.resolve()}" in line
        and "reason=missing" in line
        for line in lines
    )
    assert any(
        f"  {readable_config.resolve()} repos=acme/api capacity=1 held=0"
        == line for line in lines
    )
    assert any(
        f"  {this_config.resolve()} repos=owner.invalid/repo "
        "capacity=2 held=0 (this)" == line for line in lines
    )
    assert not any(
        str(missing_config.resolve()) in line and " repos=" in line
        for line in lines
    )


def test_doctor_never_reads_other_config_env_or_provider_files(
    tmp_path, monkeypatch,
):
    """Issue #2689 acceptance 6: sibling env and provider files are never
    read, even when unreadable, and no gh/git runs for that deployment."""
    config, installed, this_config = _source_pool_world(tmp_path)
    _write_orbi_unit(installed, "orbi-this.service", this_config)
    other_home = tmp_path / "other-deploy"
    (other_home / ".orbi").mkdir(parents=True)
    # A directory where the env file would be makes any read fail loudly.
    (other_home / ".orbi" / "env").mkdir()
    (other_home / "providers.json").mkdir()
    other_config = _other_config(
        other_home / "orbi.toml",
        body=_deployment_toml(
            ("acme/api",), repo_dir=other_home, capacity=1,
        )
        + 'pi_provider = "openai"\n'
        + 'pi_providers = "providers.json"\n',
    )
    _write_orbi_unit(installed, "orbi-other.service", other_config)
    calls = _fake_doctor_commands(monkeypatch)
    _quiet_issue_read(monkeypatch)
    before = dict(os.environ)
    report = cli_doctor.doctor_report(config, installed)
    assert (
        f"  {other_config.resolve()} repos=acme/api capacity=1 held=0"
        in report.splitlines()
    )
    assert dict(os.environ) == before
    assert not any(
        "other-deploy" in " ".join(command)
        or "acme/api" in " ".join(command)
        for command in calls
    )


def test_fake_doctor_commands_rejects_unexpected_commands(
    tmp_path, monkeypatch,
):
    """The doctor fake must fail loudly on any command it does not
    answer (no silent pass for an unexpected external call)."""
    _deploy_world(tmp_path)
    _fake_doctor_commands(monkeypatch)
    with pytest.raises(AssertionError, match="unexpected command"):
        cli_doctor.run_command(["gh", "issue", "list"])


def test_doctor_report_fails_fast_when_a_command_fails(tmp_path, monkeypatch):
    import subprocess

    config, installed = _deploy_world(tmp_path, drift=False)
    monkeypatch.setattr(
        cli_doctor, "run_command",
        lambda command, **kwargs: (_ for _ in ()).throw(
            subprocess.CalledProcessError(1, command, stderr="boom"),
        ),
    )
    with pytest.raises(subprocess.CalledProcessError):
        cli_doctor.doctor_report(config, installed)


def test_main_doctor_prints_report_and_returns_zero(
    monkeypatch, tmp_path, capsys,
):
    config = tmp_path / "orbi.toml"
    config.write_text("source_repos = [\"owner.invalid/repo\"]\n",
                      encoding="utf-8")
    _write_prompts(tmp_path)
    seen = {}

    def fake_report(cfg, installed_dir):
        seen["installed_dir"] = installed_dir
        return "repo: /x\nunit_drift: clean"

    monkeypatch.setattr(cli_commands, "doctor_report", fake_report)
    assert orbi.main([
        "doctor", "--config", str(config),
        "--installed-dir", str(tmp_path / "u"),
    ]) == 0
    assert seen["installed_dir"] == tmp_path / "u"
    out = capsys.readouterr().out
    assert "unit_drift: clean" in out


def test_doctor_report_reports_configured_model_provider(tmp_path, monkeypatch):
    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(monkeypatch)
    monkeypatch.setattr(cli_status, "current_issue", lambda repo: None)
    config = dataclasses.replace(
        config,
        pi_providers=tmp_path / "providers.json", pi_provider="openai",
        pi_model="gpt", pi_providers_data={"providers": {
            "openai": {"apiKey": "$OPENAI_API_KEY"},
        }},
    )
    report = cli_doctor.doctor_report(config, installed)
    assert "model_provider: ok provider=openai model=gpt key=OPENAI_API_KEY=set" in report


@pytest.mark.parametrize(("provider", "model", "expected"), [
    (None, None, "provider=- model=-"),
    ("openai", "gpt", "provider=openai model=gpt"),
])
def test_doctor_report_reports_path_a_model_provider(
    tmp_path, monkeypatch, provider, model, expected,
):
    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(monkeypatch)
    no_current_issue(monkeypatch)
    config = dataclasses.replace(
        config, pi_provider=provider, pi_model=model,
    )
    report = cli_doctor.doctor_report(config, installed)
    assert (
        f"model_provider: ok source=pi {expected} auth=unverified"
    ) in report
    assert "model_provider: NOT CONFIGURED" not in report


REVIEW_PROVIDER_KEY = "ORBI_DOCTOR_REVIEW_KEY"
IMPLEMENT_PROVIDER_KEY = "ORBI_DOCTOR_IMPLEMENT_KEY"


def _distinct_provider_world(tmp_path, implement_api_key, review_api_key):
    """A deploy world plus a real provider file and orbi.toml on disk."""
    config, installed = _deploy_world(tmp_path, drift=False)
    providers = {"providers": {
        "implement": {
            "baseUrl": "https://implement.example.test/v1",
            "api": "openai-completions", "apiKey": implement_api_key,
            "models": [{"id": "m"}],
        },
        "review": {
            "baseUrl": "https://review.example.test/v1",
            "api": "openai-completions",
            "apiKey": review_api_key,
            "models": [{"id": "m"}],
        },
    }}
    providers_path = config.repo_dir / "providers.json"
    providers_path.write_text(json.dumps(providers), encoding="utf-8")
    config_path = config.repo_dir / "orbi.toml"
    config_path.write_text(
        'source_repos = ["owner.invalid/repo"]\n'
        'pi_providers = "providers.json"\n'
        'pi_provider = "implement"\n'
        'pi_model = "m"\n'
        'review_pi_provider = "review"\n'
        'review_pi_model = "m"\n',
        encoding="utf-8",
    )
    return config_path, providers_path, installed


def _review_provider_world(tmp_path):
    return _distinct_provider_world(
        tmp_path, "local", f"${REVIEW_PROVIDER_KEY}",
    )


@pytest.mark.parametrize(("environment", "expected"), [
    ("unset", "is not set"), ("empty", "is set but empty"),
])
def test_doctor_report_reports_the_review_provider_key_finding(
    tmp_path, monkeypatch, environment, expected,
):
    """Issue #1893: a distinct review selection with an unresolved key is
    still a doctor finding — the real loader, status and report agree."""
    config_path, providers_path, installed = _review_provider_world(tmp_path)
    if environment == "unset":
        monkeypatch.delenv(REVIEW_PROVIDER_KEY, raising=False)
    else:
        monkeypatch.setenv(REVIEW_PROVIDER_KEY, "")
    _fake_doctor_commands(monkeypatch)
    no_current_issue(monkeypatch)
    config = config_domain.load_config(
        config_path, check_provider_api_keys=False,
    )
    finding = config.pi_provider_key_finding
    assert (finding["provider"], finding["variable"]) == (
        "review", REVIEW_PROVIDER_KEY,
    )
    assert finding["state"] == expected
    assert finding["path"] == providers_path
    status = orbi.pilot_setup.model_provider_status(config)
    assert status["state"] == "NOT CONFIGURED"
    assert status["env_variable"] == REVIEW_PROVIDER_KEY
    lines = cli_doctor.doctor_report(config, installed).splitlines()
    assert (
        f"model_endpoint: provider=review key={REVIEW_PROVIDER_KEY} "
        f"{expected} (file: {providers_path})"
    ) in lines
    provider_lines = [
        line for line in lines if line.startswith("model_provider: ")
    ]
    assert len(provider_lines) == 1
    assert provider_lines[0].startswith("model_provider: NOT CONFIGURED ")


def test_doctor_report_keeps_ok_for_a_resolved_review_key(
    tmp_path, monkeypatch,
):
    """A resolved review key keeps the existing report: no finding line
    and the implement selection's ok status."""
    config_path, _, installed = _review_provider_world(tmp_path)
    monkeypatch.setenv(REVIEW_PROVIDER_KEY, "review-secret")
    _fake_doctor_commands(monkeypatch)
    no_current_issue(monkeypatch)
    config = config_domain.load_config(
        config_path, check_provider_api_keys=False,
    )
    assert config.pi_provider_key_finding is None
    lines = cli_doctor.doctor_report(config, installed).splitlines()
    assert not any(line.startswith("model_endpoint: ") for line in lines)
    assert (
        "model_provider: ok provider=implement model=m key=literal=set"
    ) in lines


@pytest.mark.parametrize(("environment", "expected"), [
    ("unset", "is not set"), ("empty", "is set but empty"),
])
def test_doctor_report_reports_missing_implementation_key_with_resolved_review(
    tmp_path, monkeypatch, environment, expected,
):
    """Issue #2687: a resolved review key must not hide the missing
    implementation key from doctor or the provider status."""
    config_path, providers_path, installed = _distinct_provider_world(
        tmp_path, f"${IMPLEMENT_PROVIDER_KEY}", "review-literal",
    )
    if environment == "unset":
        monkeypatch.delenv(IMPLEMENT_PROVIDER_KEY, raising=False)
    else:
        monkeypatch.setenv(IMPLEMENT_PROVIDER_KEY, "")
    _fake_doctor_commands(monkeypatch)
    no_current_issue(monkeypatch)
    config = config_domain.load_config(
        config_path, check_provider_api_keys=False,
    )
    finding = config.pi_provider_key_finding
    assert (finding["provider"], finding["variable"]) == (
        "implement", IMPLEMENT_PROVIDER_KEY,
    )
    assert finding["state"] == expected
    status = orbi.pilot_setup.model_provider_status(config)
    assert status["state"] == "NOT CONFIGURED"
    assert status["env_variable"] == IMPLEMENT_PROVIDER_KEY
    lines = cli_doctor.doctor_report(config, installed).splitlines()
    assert (
        f"model_endpoint: provider=implement key={IMPLEMENT_PROVIDER_KEY} "
        f"{expected} (file: {providers_path})"
    ) in lines
    provider_lines = [
        line for line in lines if line.startswith("model_provider: ")
    ]
    assert len(provider_lines) == 1
    assert provider_lines[0].startswith("model_provider: NOT CONFIGURED ")


def test_doctor_report_names_both_missing_distinct_keys(tmp_path, monkeypatch):
    """Issue #2687: both unresolved selections get their own
    model_endpoint line and the status is NOT CONFIGURED."""
    config_path, providers_path, installed = _distinct_provider_world(
        tmp_path,
        f"${IMPLEMENT_PROVIDER_KEY}",
        f"${REVIEW_PROVIDER_KEY}",
    )
    monkeypatch.delenv(IMPLEMENT_PROVIDER_KEY, raising=False)
    monkeypatch.delenv(REVIEW_PROVIDER_KEY, raising=False)
    _fake_doctor_commands(monkeypatch)
    no_current_issue(monkeypatch)
    config = config_domain.load_config(
        config_path, check_provider_api_keys=False,
    )
    lines = cli_doctor.doctor_report(config, installed).splitlines()
    assert [
        line for line in lines if line.startswith("model_endpoint: ")
    ] == [
        f"model_endpoint: provider=implement key={IMPLEMENT_PROVIDER_KEY} "
        f"is not set (file: {providers_path})",
        f"model_endpoint: provider=review key={REVIEW_PROVIDER_KEY} "
        f"is not set (file: {providers_path})",
    ]
    provider_lines = [
        line for line in lines if line.startswith("model_provider: ")
    ]
    assert len(provider_lines) == 1
    assert provider_lines[0].startswith("model_provider: NOT CONFIGURED ")


# --- Issue #1669: orbi status and a maintainer-blocked delivery -----------


def _stub_status_github(monkeypatch, issue):
    """Route the real observer active-set read to one synthetic Issue."""
    monkeypatch.setattr(
        observe, "run_gh_read_command",
        lambda command, **kwargs: json.dumps([[issue]]),
    )
    monkeypatch.setattr(
        cli_status, "ready_issue",
        lambda repo, config, held=None: None,
    )
    monkeypatch.setattr(cli_status, "recent_result", lambda repo: None)
    monkeypatch.setattr(
        cli_commands, "freeze_base", lambda repo_dir, base_branch: "abc123",
    )

    def no_policy(command, **kwargs):
        raise subprocess.CalledProcessError(
            1, command,
            output='{"message":"Not Found","status":"404"}',
        )

    monkeypatch.setattr(seam, "run_command", no_policy)


def test_main_status_excludes_a_maintainer_blocked_delivery(
    monkeypatch, tmp_path, capsys,
):
    """Acceptance #1669: a maintainer's ai-blocked manual wait wins over
    the ai-pr-opened label the merge gate left in place, so orbi status
    shows no active delivery for that repository."""
    config = tmp_path / "orbi.toml"
    config.write_text('source_repos = ["acme/shop"]', encoding="utf-8")
    _write_prompts(tmp_path)
    _stub_status_github(monkeypatch, _raw_delivery_issue(
        42, title="Fix login", labels=("ai-blocked", "ai-pr-opened"),
    ))
    assert orbi.main(["status", "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "  active: -" in out
    assert "#42" not in out

def test_doctor_report_reports_the_insights_timer_as_managed(
    tmp_path, monkeypatch,
):
    """Issue #2609: the weekly insights timer is one of the deployment's
    managed units — the drift section carries its hash, its schedule
    state is reported and a tampered copy is DRIFT with the fix."""
    from orbi import scheduler

    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(monkeypatch)
    _quiet_issue_read(monkeypatch)
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    status = scheduler.unit_status(
        config.repo_dir, installed, insights=config.insights_timer,
    )
    insights = [
        entry for entry in status if entry["unit"].startswith(
            "orbi-insights@"
        )
    ]
    assert insights
    for entry in insights:
        assert (
            f"  {entry['unit']}: sha256={entry['installed_sha256']}"
        ) in lines
    assert "orbi-insights@1.timer: active" in lines
    # The next list-timers trigger is read for the insights timer too.
    assert (
        'insights=orbi-insights@1.timer enabled active=true '
        'next="Mon 2026-08-31 04:00:00 +08"'
    ) not in lines  # that line belongs to `orbi setup`, not doctor

    # A tampered installed timer is DRIFT with the repair command.
    tampered = installed / "orbi-insights@.timer"
    tampered.write_text(
        tampered.read_text(encoding="utf-8") + "# drift\n", encoding="utf-8",
    )
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    assert "unit_drift: DRIFT" in lines
    assert any(
        line.strip().startswith("orbi-insights@.timer: repo=")
        for line in lines
    )
    assert f"  fix: {scheduler.FIX_COMMAND}" in lines


def test_doctor_report_reports_the_insights_timer_switched_off(
    tmp_path, monkeypatch,
):
    """``insights_timer = false``: the timer is not a managed unit, so it
    is neither checked nor silently expected — the report says why. A
    deployment set up with the switch off carries no insights unit (the
    install removes them), so nothing is reported as drift."""
    from orbi import systemd_deploy

    config, installed = _deploy_world(tmp_path, drift=False)
    for name in systemd_deploy.INSIGHTS_UNIT_NAMES:
        (installed / name).unlink()
    _fake_doctor_commands(monkeypatch)
    _quiet_issue_read(monkeypatch)
    config = dataclasses.replace(config, insights_timer=False)
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    assert "unit_drift: clean" in lines
    assert "insights_timer: disabled (insights_timer = false)" in lines
    assert not any(line.startswith("orbi-insights@") for line in lines)


def test_doctor_report_survives_a_never_installed_insights_timer(
    tmp_path, monkeypatch,
):
    """The documented upgrade path (Issue #2609): ``insights_timer`` defaults
    to true, an EXISTING deployment has no insights unit until ``orbi
    setup`` runs once, and systemctl answers ``not-found`` for it. The
    report is produced and names the timer (plus the missing managed unit
    as drift with the fix) instead of dying with a traceback while
    diagnosing the deployment."""
    from orbi import scheduler, systemd_deploy

    config, installed = _deploy_world(tmp_path, drift=False)
    for name in systemd_deploy.INSIGHTS_UNIT_NAMES:
        (installed / name).unlink()
    _fake_doctor_commands(monkeypatch, insights_state="not-found")
    _quiet_issue_read(monkeypatch)
    report = cli_doctor.doctor_report(config, installed)
    lines = report.splitlines()
    # The report is produced (the ``not-found`` answer is not a tool
    # failure) and names the timer plus the missing managed unit.
    assert any(
        line.startswith("orbi-insights@1.timer: ") for line in lines
    )
    assert "unit_drift: DRIFT" in lines
    assert f"  fix: {scheduler.FIX_COMMAND}" in lines


def test_doctor_report_prints_the_same_slot_lines_as_status(
    tmp_path, monkeypatch,
):
    """Issue #2669: doctor and status share the slot lines, including
    the delivery each held slot is working on."""
    from orbi import pilot_slots

    config, installed = _deploy_world(tmp_path)
    held = pilot_slots.acquire_slot(
        config.slot_dir, config.max_concurrency, os.getpid(),
    )
    assert held is not None
    try:
        pilot_slots.mark_slot_delivery(held, "owner.invalid/repo", 42)
        _fake_doctor_commands(monkeypatch)
        _quiet_issue_read(monkeypatch)
        doctor_lines = cli_doctor.doctor_report(
            config, installed,
        ).splitlines()
        scope = observe.parse_scope(config.source_repos)
        observer = observe.StatusObserver(
            config, scope, read_issues=lambda repo: [],
            read_ready=lambda repo: None, read_result=lambda repo: None,
            read_base=lambda repo_dir, branch: "0" * 40,
        )
        observer.refresh()
        status_lines = cli_status.status_report(
            config, scope, observer,
        ).splitlines()
        prefix = ("slots:", "  slot-")
        doctor_slots = [
            line for line in doctor_lines if line.startswith(prefix)
        ]
        status_slots = [
            line for line in status_lines if line.startswith(prefix)
        ]
        assert doctor_slots == status_slots
        assert (
            f"  slot-1: pid={os.getpid()} "
            "issue=owner.invalid/repo#42"
        ) in doctor_slots
    finally:
        held.release()


# --- Issue #2688: doctor verdict line, exit codes and timer enablement ---


def test_doctor_command_healthy_deployment_ends_with_doctor_ok(
    tmp_path, monkeypatch, capsys,
):
    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(monkeypatch)
    _quiet_issue_read(monkeypatch)
    _fake_cli_source(monkeypatch, drifted=False)
    code = cli_commands.command_doctor(
        config, SimpleNamespace(installed_dir=installed), None,
    )
    lines = capsys.readouterr().out.splitlines()
    assert "orbi@1.timer: active enabled" in lines
    assert "orbi@1.service: active" in lines
    assert lines[-1] == "doctor=ok"
    assert code == 0


def test_doctor_command_unknown_merge_gate_is_ok(
    tmp_path, monkeypatch, capsys,
):
    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(
        monkeypatch,
        merge_gate_lines=["merge_gate: UNKNOWN cannot read target branch"],
    )
    _quiet_issue_read(monkeypatch)
    _fake_cli_source(monkeypatch, drifted=False)
    code = cli_commands.command_doctor(
        config, SimpleNamespace(installed_dir=installed), None,
    )
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1] == "doctor=ok unknown=merge_gate"
    assert code == 0


def test_doctor_command_engine_source_drift_and_disabled_insights_are_ok(
    tmp_path, monkeypatch, capsys,
):
    from orbi import systemd_deploy

    config, installed = _deploy_world(tmp_path, drift=False)
    for name in systemd_deploy.INSIGHTS_UNIT_NAMES:
        (installed / name).unlink()
    config = dataclasses.replace(
        config, engine_source_track="tag:v0.4.2", insights_timer=False,
    )
    _fake_doctor_commands(
        monkeypatch,
        engine_expected="9999999999999999999999999999999999999999",
    )
    _quiet_issue_read(monkeypatch)
    _fake_cli_source(monkeypatch, drifted=False)
    code = cli_commands.command_doctor(
        config, SimpleNamespace(installed_dir=installed), None,
    )
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("engine_source: DRIFT") for line in lines)
    assert "insights_timer: disabled (insights_timer = false)" in lines
    assert lines[-1] == "doctor=ok"
    assert code == 0


@pytest.mark.parametrize(
    "name",
    (
        "engine_source", "deploy_home", "transport", "unit_drift",
        "unmanaged_units", "source_pool", "model_provider",
        "cli_source", "merge_gate", "timer",
    ),
)
def test_doctor_command_each_failed_check_ends_with_attention(
    tmp_path, monkeypatch, capsys, name,
):
    helper_kwargs = {}
    if name == "source_pool":
        config, installed, _this_config = _source_pool_world(tmp_path)
        other_config = _other_config(
            tmp_path / "other-deploy" / "orbi.toml",
            ("owner.invalid/repo",),
        )
        _write_orbi_unit(installed, "orbi-other@.service", other_config)
    else:
        config, installed = _deploy_world(
            tmp_path, drift=(name == "unit_drift"),
        )
    if name == "engine_source":
        config = dataclasses.replace(
            config, engine_source_track="tag:v9.9.9",
        )
    elif name == "deploy_home":
        helper_kwargs["dirty"] = " M tracked.py\n"
    elif name == "transport":
        helper_kwargs["ssh_down"] = True
    elif name == "unmanaged_units":
        (installed / "orbi-local.timer").write_text(
            "[Timer]\nOnCalendar=*-*-* *:00/5\n", encoding="utf-8",
        )
    elif name == "model_provider":
        config = dataclasses.replace(
            config, pi_providers=tmp_path / "providers.json",
        )
    elif name == "cli_source":
        _fake_cli_source(monkeypatch, drifted=True)
    elif name == "merge_gate":
        helper_kwargs["merge_gate_lines"] = [
            "merge_gate: FAILED classic protection enforces admins; "
            "repair: disable it",
        ]
    elif name == "timer":
        helper_kwargs["timers_disabled"] = True
    _fake_doctor_commands(monkeypatch, **helper_kwargs)
    _quiet_issue_read(monkeypatch)
    if name != "cli_source":
        _fake_cli_source(monkeypatch, drifted=False)
    code = cli_commands.command_doctor(
        config, SimpleNamespace(installed_dir=installed), None,
    )
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1] == f"doctor=attention failed={name}"
    assert code == 3


@pytest.mark.parametrize(
    ("fake_kwargs", "timer_line"),
    (
        ({"timers_disabled": True}, "orbi@1.timer: active disabled"),
        ({"timer_state": "inactive"}, "orbi@1.timer: inactive enabled"),
        ({"timer_state": "failed"}, "orbi@1.timer: failed enabled"),
    ),
)
def test_doctor_command_systemd_timer_not_enabled_or_inactive_is_attention(
    tmp_path, monkeypatch, capsys, fake_kwargs, timer_line,
):
    config, installed = _deploy_world(tmp_path, drift=False)
    _fake_doctor_commands(monkeypatch, **fake_kwargs)
    _quiet_issue_read(monkeypatch)
    _fake_cli_source(monkeypatch, drifted=False)
    code = cli_commands.command_doctor(
        config, SimpleNamespace(installed_dir=installed), None,
    )
    lines = capsys.readouterr().out.splitlines()
    assert timer_line in lines
    assert lines[-1] == "doctor=attention failed=timer"
    assert code == 3


def _launchd_doctor_world(tmp_path):
    from orbi import launchd_deploy

    repo = tmp_path / "repo"
    (repo / "launchd").mkdir(parents=True)
    templates = Path(__file__).resolve().parents[1] / "launchd"
    for name in (
        launchd_deploy.TEMPLATE_NAME,
        launchd_deploy.INSIGHTS_TEMPLATE_NAME,
    ):
        (repo / "launchd" / name).write_bytes(
            (templates / name).read_bytes(),
        )
    (repo / "orbi.toml").write_text(
        'source_repos = ["owner.invalid/repo"]\n', encoding="utf-8",
    )
    installed = tmp_path / "agents"
    installed.mkdir()
    config = config_domain.RunnerConfig(
        source_repos=("owner.invalid/repo",),
        repo_dir=repo,
        deploy_home=repo,
        base_branch="main",
        git_transport="ssh",
        max_concurrency=1,
        slot_dir=repo / ".orbi" / "slots",
        config_path=repo / "orbi.toml",
    )
    sched = launchd_deploy.LaunchdScheduler()
    for index, (template_name, name) in enumerate(
        scheduler.managed_pairs(sched, None, 1, True), start=1,
    ):
        rendered = sched.render_unit(
            (repo / "launchd" / template_name).read_text(encoding="utf-8"),
            repo, None, instance=index,
        )
        installed_units.write_unit(installed / name, rendered)
    return config, installed, sched


def test_doctor_launchd_enabled_idle_job_is_ok(
    tmp_path, monkeypatch, capsys,
):
    from tests.fakes.launchd import FakeLaunchd

    config, installed, sched = _launchd_doctor_world(tmp_path)
    fake = FakeLaunchd()
    fake.load("org.orbi.runner.1", state="not running")
    _fake_doctor_commands(monkeypatch, launchd_fake=fake, sched=sched)
    _quiet_issue_read(monkeypatch)
    _fake_cli_source(monkeypatch, drifted=False)
    code = cli_commands.command_doctor(
        config, SimpleNamespace(installed_dir=installed), None,
    )
    lines = capsys.readouterr().out.splitlines()
    assert "org.orbi.runner.1: inactive enabled" in lines
    assert lines[-1] == "doctor=ok"
    assert code == 0


def test_doctor_launchd_disabled_job_is_attention_timer(
    tmp_path, monkeypatch, capsys,
):
    from tests.fakes.launchd import FakeLaunchd

    config, installed, sched = _launchd_doctor_world(tmp_path)
    fake = FakeLaunchd()
    fake.load("org.orbi.runner.1", state="not running")
    fake.disabled.add("org.orbi.runner.1")
    _fake_doctor_commands(monkeypatch, launchd_fake=fake, sched=sched)
    _quiet_issue_read(monkeypatch)
    _fake_cli_source(monkeypatch, drifted=False)
    code = cli_commands.command_doctor(
        config, SimpleNamespace(installed_dir=installed), None,
    )
    lines = capsys.readouterr().out.splitlines()
    assert "org.orbi.runner.1: inactive disabled" in lines
    assert lines[-1] == "doctor=attention failed=timer"
    assert code == 3


def test_main_doctor_invalid_config_exits_1_without_verdict_line(
    tmp_path, capsys,
):
    config = tmp_path / "orbi.toml"
    config.write_text(
        'source_repos = ["owner.invalid/repo", '
        '"owner.invalid/repo-backlog"]\n',
        encoding="utf-8",
    )
    _write_prompts(tmp_path)
    assert orbi.main(["doctor", "--config", str(config)]) == 1
    captured = capsys.readouterr()
    assert "doctor=" not in captured.out
    assert "doctor=" not in captured.err


def test_doctor_unknown_flag_is_argparse_usage_error(tmp_path):
    with pytest.raises(SystemExit) as excinfo:
        orbi.main(["doctor", "--no-such-flag"])
    assert excinfo.value.code == 2
