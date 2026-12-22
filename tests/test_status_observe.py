"""Behavioral tests for the scoped orbi-status observation (Issue #1656).

The settled contract lives in docs/public-contracts.mdx; these tests
exercise the observable behavior with synthetic repositories, JSONL
events, GitHub responses and controlled time: scope/selection, exact
attribution, active-set membership, confirmed removal, the two read
cycles, bounded termination and the failure path.
"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import orbi.status_observe as observe
from orbi import cli, cli_status, pilot_slots, pi_activity, progress_summary
from orbi.config import RunnerConfig
from seam import seam


def _issue(number, *, title="task", url="u", state="open",
           labels=("ai-in-progress",), pull_request=None):
    issue = {
        "number": number, "title": title, "url": url, "state": state,
        "labels": [{"name": name} for name in labels],
    }
    if pull_request is not None:
        issue["pull_request"] = pull_request
    return issue


def _config(tmp_path, repos=("acme/shop",), pi_providers=None):
    return RunnerConfig(
        source_repos=tuple(repos), repo_dir=tmp_path, base_branch="main",
        max_concurrency=1, slot_dir=tmp_path / ".orbi" / "slots",
        pi_providers=pi_providers,
    )


def _worktree(root, name):
    path = root / ".worktrees" / name
    path.mkdir(parents=True)
    return path


def _assistant(items):
    return {"type": "message",
            "message": {"role": "assistant", "content": items}}


# --- selector validation (before any read) ---------------------------------


def test_parse_scope_defaults_to_all_configured_repositories():
    scope = observe.parse_scope(("acme/shop", "acme/blog"))
    assert scope.repos == ("acme/shop", "acme/blog")
    assert scope.issue is None


def test_parse_scope_repo_selects_one_repository():
    scope = observe.parse_scope(("acme/shop", "acme/blog"), repo="acme/blog")
    assert scope.repos == ("acme/blog",)


def test_parse_scope_rejects_unknown_repository():
    with pytest.raises(observe.StatusSelectorError, match="unknown repository"):
        observe.parse_scope(("acme/shop",), repo="other/repo")


def test_parse_scope_accepts_issue_with_explicit_repo():
    scope = observe.parse_scope(
        ("acme/shop", "acme/blog"), repo="acme/shop", issue=42,
    )
    assert scope.repos == ("acme/shop",)
    assert scope.issue == 42


def test_parse_scope_accepts_issue_with_one_repository():
    assert observe.parse_scope(("acme/shop",), issue=42).issue == 42


def test_parse_scope_rejects_issue_without_repo_when_several_configured():
    with pytest.raises(observe.StatusSelectorError, match="requires --repo"):
        observe.parse_scope(("acme/shop", "acme/blog"), issue=42)


@pytest.mark.parametrize("issue", [0, -1, True, "x"])
def test_parse_scope_rejects_non_positive_issue(issue):
    with pytest.raises(observe.StatusSelectorError, match="invalid issue number"):
        observe.parse_scope(("acme/shop",), issue=issue)


# --- GitHub delivery mapping -----------------------------------------------


def test_delivery_from_issue_maps_fields():
    delivery = observe.delivery_from_issue(
        "acme/shop",
        _issue(3, title="T", url="U", labels=("ai-in-progress", "bug")),
    )
    assert delivery == observe.Delivery(
        "acme/shop", 3, "T", "U", "open", ("ai-in-progress", "bug"),
    )


def test_delivery_from_issue_accepts_rest_html_url_and_uppercase_state():
    delivery = observe.delivery_from_issue("acme/shop", {
        "number": 3, "title": "T", "html_url": "H", "state": "CLOSED",
        "labels": [{"name": "ai-merged"}, {"not_name": 1}, "raw"],
    })
    assert delivery.url == "H"
    assert delivery.state == "closed"
    assert delivery.labels == ("ai-merged",)


def test_delivery_from_issue_links_rest_and_gh_view_shapes_to_same_issue_page():
    page = "https://github.com/acme/shop/issues/42"
    common = dict(number=42, title="Example", labels=[{"name": "ai-in-progress"}],
                  state="open")
    rest = dict(common, url="https://api.github.com/repos/acme/shop/issues/42",
                html_url=page)
    gh_view = dict(common, url=page)
    from_rest = observe.delivery_from_issue("acme/shop", rest)
    from_view = observe.delivery_from_issue("acme/shop", gh_view)
    assert from_rest.url == from_view.url == page
    assert observe.read_active_deliveries(
        "acme/shop", read_issues=lambda repo: [rest],
    )[0].url == observe.confirmed_delivery(
        "acme/shop", 42, read_issue=lambda *a, **k: gh_view,
    ).url == page


def test_delivery_from_issue_defaults_missing_optional_fields():
    delivery = observe.delivery_from_issue("acme/shop", {"number": 3})
    assert delivery.title == ""
    assert delivery.url == ""
    assert delivery.state == ""
    assert delivery.labels == ()


def test_delivery_from_issue_rejects_non_object():
    with pytest.raises(ValueError, match="not an object"):
        observe.delivery_from_issue("acme/shop", "nope")


def test_delivery_from_issue_rejects_missing_number():
    with pytest.raises(ValueError, match="no numeric number"):
        observe.delivery_from_issue("acme/shop", {"title": "T"})


def test_delivery_from_issue_rejects_boolean_number():
    with pytest.raises(ValueError, match="no numeric number"):
        observe.delivery_from_issue("acme/shop", {"number": True})


def test_is_active_matches_only_active_delivery_labels():
    assert observe.is_active(
        observe.delivery_from_issue("acme/shop", _issue(1)),
    ) is True
    assert observe.is_active(
        observe.delivery_from_issue("acme/shop", _issue(2, labels=("ai-merged",))),
    ) is False


def test_open_issues_complete_reads_paginated_pages(monkeypatch):
    calls = []

    def fake_run(command, timeout=None):
        calls.append((command, timeout))
        return '[[{"number": 1}]]'

    monkeypatch.setattr(observe, "run_gh_read_command", fake_run)
    assert observe.open_issues_complete("acme/shop") == [{"number": 1}]
    assert calls == [(
        ["gh", "api", "repos/acme/shop/issues?state=open&per_page=100",
         "--paginate", "--slurp"], 30,
    )]


def test_read_active_deliveries_excludes_prs_closed_and_inactive():
    raw = [
        _issue(1),
        _issue(2, pull_request={}),
        _issue(3, state="closed"),
        _issue(4, labels=("ai-merged",)),
        _issue(5, labels=("ai-fix-needed",)),
    ]
    deliveries = observe.read_active_deliveries(
        "acme/shop", read_issues=lambda repo: raw,
    )
    assert [delivery.number for delivery in deliveries] == [1, 5]


def test_read_active_deliveries_sorts_by_number():
    raw = [_issue(9), _issue(2)]
    deliveries = observe.read_active_deliveries(
        "acme/shop", read_issues=lambda repo: raw,
    )
    assert [delivery.number for delivery in deliveries] == [2, 9]


def test_confirmed_delivery_reads_one_issue():
    calls = []

    def read_issue(number, fields, *, repo, timeout=None):
        calls.append((number, fields, repo))
        return _issue(number, state="closed", labels=("ai-merged",))

    delivery = observe.confirmed_delivery(
        "acme/shop", 7, read_issue=read_issue,
    )
    assert delivery.state == "closed"
    assert calls == [(7, observe.ISSUE_FIELDS, "acme/shop")]


# --- worktree and session attribution --------------------------------------


def test_worktree_attributions_returns_empty_without_worktrees_dir(tmp_path):
    assert observe.worktree_attributions(tmp_path, "acme/shop") == []


def test_worktree_attributions_uses_the_full_naming_convention(tmp_path):
    good = _worktree(tmp_path, "orbi-acme-shop-issue-42-86b57234")
    _worktree(tmp_path, "orbi-acme-shop-issue-420-86b57234")
    _worktree(tmp_path, "orbi-acme-shop-issue-42-nothex")
    _worktree(tmp_path, "orbi-acme-blog-issue-42-86b57234")
    (tmp_path / ".worktrees" / "plain-file").write_text("x", encoding="utf-8")
    trees = observe.worktree_attributions(tmp_path, "acme/shop", 42)
    assert [(tree.issue, tree.run_id) for tree in trees] == [(42, "86b57234")]
    assert trees[0].path == good


def test_worktree_attributions_skips_malformed_names(tmp_path):
    base = tmp_path / ".worktrees"
    base.mkdir()
    for name in (
        "orbi-acme-shop-issue-",
        "orbi-acme-shop-issue-x-86b57234",
        "unrelated",
    ):
        (base / name).mkdir()
    assert observe.worktree_attributions(tmp_path, "acme/shop") == []


def test_worktree_attributions_sorts_by_issue_and_run(tmp_path):
    _worktree(tmp_path, "orbi-acme-shop-issue-7-bbbbbbbb")
    _worktree(tmp_path, "orbi-acme-shop-issue-7-aaaaaaaa")
    _worktree(tmp_path, "orbi-acme-shop-issue-3-cccccccc")
    trees = observe.worktree_attributions(tmp_path, "acme/shop")
    assert [(tree.issue, tree.run_id) for tree in trees] == [
        (3, "cccccccc"), (7, "aaaaaaaa"), (7, "bbbbbbbb"),
    ]


def test_session_files_returns_empty_without_session_dir(tmp_path):
    assert observe.session_files(tmp_path) == []


def test_session_files_sorted_by_name_and_files_only(tmp_path):
    session_dir = tmp_path / ".pi-session"
    session_dir.mkdir()
    (session_dir / "b.jsonl").write_text("", encoding="utf-8")
    (session_dir / "a.jsonl").write_text("", encoding="utf-8")
    (session_dir / "c.jsonl").mkdir()
    (session_dir / "notes.txt").write_text("", encoding="utf-8")
    assert [path.name for path in observe.session_files(tmp_path)] == [
        "a.jsonl", "b.jsonl",
    ]


# --- path policy -----------------------------------------------------------


def test_safe_target_normalizes_a_relative_path(tmp_path):
    assert observe.safe_target(tmp_path, "./src/login.ts") == "src/login.ts"


def test_safe_target_rejects_absolute_and_escaping_paths(tmp_path):
    assert observe.safe_target(tmp_path, "/etc/passwd") is None
    assert observe.safe_target(tmp_path, "../secrets") is None
    assert observe.safe_target(tmp_path, "..") is None
    assert observe.safe_target(tmp_path, ".") is None
    assert observe.safe_target(tmp_path, "a/../../b") is None


def test_safe_target_publishes_an_absolute_in_worktree_path(tmp_path):
    """The shared path policy: an absolute target inside the worktree is
    published as its repository-relative form, never as an absolute one."""
    assert observe.safe_target(
        tmp_path, str(tmp_path / "src" / "login.ts"),
    ) == "src/login.ts"


def test_safe_target_rejects_non_string_and_empty(tmp_path):
    assert observe.safe_target(tmp_path, None) is None
    assert observe.safe_target(tmp_path, "  ") is None


def test_safe_target_rejects_runtime_and_git_paths(tmp_path):
    assert observe.safe_target(tmp_path, ".orbi/plan.md") is None
    assert observe.safe_target(tmp_path, ".worktrees/x") is None
    assert observe.safe_target(tmp_path, ".pi-session/x.jsonl") is None
    assert observe.safe_target(tmp_path, ".pi/x") is None
    assert observe.safe_target(tmp_path, ".git/config") is None
    assert observe.safe_target(tmp_path, "src/.git/x") is None
    # Issue #2588: plan.md / test.log / verify.md are ordinary agent
    # files outside .orbi/, so they are published like any other target.
    assert observe.safe_target(tmp_path, "plan.md") == "plan.md"
    assert observe.safe_target(tmp_path, "docs/plan.md") == "docs/plan.md"
    assert observe.safe_target(tmp_path, "tests/test.log") == "tests/test.log"


def test_local_observer_excludes_the_configured_provider_file(tmp_path):
    """The credential/provider file the existing configuration already
    resolved is null even when it sits inside the worktree."""
    tree = _worktree(tmp_path, "orbi-acme-shop-issue-1-aaaaaaaa")
    provider = tree / "provider.json"
    provider.write_text("{}", encoding="utf-8")
    session = tree / ".pi-session"
    session.mkdir()
    (session / "s.jsonl").write_text(
        json.dumps({
            "type": "message", "timestamp": "2026-10-15T06:20:18Z",
            "message": {"role": "assistant", "content": [
                {"type": "toolCall", "name": "read",
                 "arguments": {"path": "provider.json"}},
            ]},
        }) + "\n",
        encoding="utf-8",
    )
    config = _config(tmp_path, pi_providers=provider)
    observer = observe.StatusObserver(
        config, observe.parse_scope(config.source_repos),
    )
    entry = observer.observations("acme/shop", {1})[1][0]
    assert entry.kind == "read"
    assert entry.target is None


def test_safe_target_rejects_a_configured_excluded_path(tmp_path):
    excluded = str((tmp_path / "secrets" / "token").resolve())
    assert observe.safe_target(
        tmp_path, "secrets/token", exclude_paths=frozenset({excluded}),
    ) is None


# --- activity classification -----------------------------------------------


def test_activity_of_classifies_read_with_target():
    record = _assistant([
        {"type": "toolCall", "name": "read",
         "arguments": {"path": "src/a.ts"}},
    ])
    assert observe.activity_of(record) == ("read", "src/a.ts")


def test_activity_of_classifies_edit_with_file_path():
    record = _assistant([
        {"type": "toolCall", "name": "write",
         "arguments": {"file_path": "src/b.ts"}},
    ])
    assert observe.activity_of(record) == ("edit", "src/b.ts")


def test_activity_of_classifies_read_without_an_argument():
    record = _assistant([
        {"type": "toolCall", "name": "read", "arguments": "x"},
    ])
    assert observe.activity_of(record) == ("read", None)


def test_activity_of_read_tool_without_a_path_key():
    record = _assistant([
        {"type": "toolCall", "name": "read", "arguments": {"other": 1}},
    ])
    assert observe.activity_of(record) == ("read", None)


def test_activity_of_classifies_command_without_target():
    record = _assistant([
        {"type": "toolCall", "name": "bash", "arguments": {"command": "ls"}},
    ])
    assert observe.activity_of(record) == ("command", None)


def test_activity_of_clears_a_tool_outside_the_whitelist():
    """A tool the progress whitelist does not carry publishes no
    activity: the record clears the activity, exactly as the published
    activity does (Issue #2577)."""
    record = _assistant([{"type": "toolCall", "name": "webfetch"}])
    assert observe.activity_of(record) == (None, None)


def test_activity_of_takes_the_newest_content_item():
    """The real Pi assistant message carries thinking before its tool
    call, and the progress writer folds the newest item: the local
    observation reports the same kind and target for that record."""
    record = _assistant([
        {"type": "thinking", "thinking": "..."},
        {"type": "toolCall", "name": "codemode", "arguments": {"code": "x"}},
    ])
    assert observe.activity_of(record) == ("command", None)
    read_after_text = _assistant([
        {"type": "text", "text": "..."},
        {"type": "toolCall", "name": "edit",
         "arguments": {"file_path": "src/a.ts"}},
    ])
    assert observe.activity_of(read_after_text) == ("edit", "src/a.ts")


def test_activity_of_classifies_text_as_analysis():
    record = _assistant([{"type": "text", "text": "..."}])
    assert observe.activity_of(record) == ("analysis", None)


def test_activity_of_ignores_non_activity_records():
    assert observe.activity_of({"type": "session"}) is None
    assert observe.activity_of({"type": "message", "message": "x"}) is None
    assert observe.activity_of({
        "type": "message", "message": {"role": "user", "content": []},
    }) is None
    assert observe.activity_of({
        "type": "message", "message": {"role": "assistant", "content": "x"},
    }) is None
    assert observe.activity_of(_assistant(["raw", {"type": "other"}])) is None
    assert observe.activity_of(_assistant([])) is None


# --- one fold for both readers (Issue #2577) -------------------------------


def test_status_observation_matches_the_published_activity_every_record(
    tmp_path,
):
    """The same session record publishes the same kind and target through
    the progress writer and through `orbi status` (Issue #2577).

    Each side reads the same JSONL through its own entry: the session
    watcher that feeds the progress comment, and the status observer's
    record handling. One assistant record with no activity-bearing item
    (only text-less content) keeps the previous activity; otherwise the
    newest item decides — a whitelisted tool or text/thinking sets that
    activity, a tool outside the whitelist clears it.
    """
    tree = _worktree(tmp_path, "orbi-acme-shop-issue-1-aaaaaaaa")
    session_dir = tree / ".pi-session"
    session_dir.mkdir()
    path = session_dir / "s.jsonl"
    path.write_text("", encoding="utf-8")
    watcher = pi_activity.SessionWatcher(session_dir, now=lambda: 1_000_000.0)
    observer = observe.LocalObserver(tmp_path)
    records = [
        (
            _assistant([
                {"type": "thinking", "thinking": "..."},
                {"type": "toolCall", "name": "read",
                 "arguments": {"path": "src/a.ts"}},
            ]),
            ("read", "src/a.ts"),
        ),
        (
            _assistant([
                {"type": "toolCall", "name": "edit",
                 "arguments": {"path": "src/b.ts"}},
                {"type": "text", "text": "..."},
            ]),
            ("analysis", None),
        ),
        (
            _assistant([
                {"type": "thinking", "thinking": "..."},
                {"type": "toolCall", "name": "webfetch"},
            ]),
            (None, None),
        ),
        (
            _assistant([
                {"type": "toolCall", "name": "read",
                 "arguments": {"path": "src/c.ts"}},
            ]),
            ("read", "src/c.ts"),
        ),
        (
            _assistant([{"type": "toolCall", "name": "webfetch"}]),
            (None, None),
        ),
        (
            _assistant([
                {"type": "toolCall", "name": "edit",
                 "arguments": {"path": "src/d.ts"}},
            ]),
            ("edit", "src/d.ts"),
        ),
        (_assistant([]), ("edit", "src/d.ts")),
        (_assistant([{"type": "text", "text": "..."}]), ("analysis", None)),
    ]
    for index, (record, expected) in enumerate(records):
        record = dict(record, timestamp=f"2026-12-04T09:00:{index:02d}Z")
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
        published = progress_summary.safe_activity(tree, watcher.poll())
        published_pair = (
            (published["kind"], published["target"]) if published
            else (None, None)
        )
        entry = observer.observations("acme/shop", {1})[1][0]
        assert published_pair == (entry.kind, entry.target) == expected


# --- local observation -----------------------------------------------------


def test_local_observer_returns_nothing_without_matching_worktrees(tmp_path):
    assert observe.LocalObserver(tmp_path).observations("acme/shop", {1}) == {}


def test_local_observer_reports_no_readable_activity_without_a_session(tmp_path):
    _worktree(tmp_path, "orbi-acme-shop-issue-1-aaaaaaaa")
    entries = observe.LocalObserver(tmp_path).observations("acme/shop", {1})
    assert entries[1][0].run_id == "aaaaaaaa"
    assert entries[1][0].session_id is None
    assert entries[1][0].at is None


def test_local_observer_attributes_session_and_activity(tmp_path):
    tree = _worktree(tmp_path, "orbi-acme-shop-issue-1-aaaaaaaa")
    session = tree / ".pi-session"
    session.mkdir()
    (session / "s.jsonl").write_text(
        json.dumps({
            "type": "session", "id": "sess-1",
            "timestamp": "2026-10-15T06:20:00Z",
        }) + "\n"
        + json.dumps({
            "type": "message", "timestamp": "2026-10-15T06:20:18Z",
            "message": {"role": "assistant", "content": [
                {"type": "toolCall", "name": "read",
                 "arguments": {"path": "src/login.ts"}},
            ]},
        }) + "\n",
        encoding="utf-8",
    )
    entry = observe.LocalObserver(tmp_path).observations("acme/shop", {1})[1][0]
    assert entry.session_id == "sess-1"
    assert entry.at == "2026-10-15T06:20:18Z"
    assert entry.kind == "read"
    assert entry.target == "src/login.ts"


def test_local_observer_reads_only_new_records_on_the_next_cycle(tmp_path):
    tree = _worktree(tmp_path, "orbi-acme-shop-issue-1-aaaaaaaa")
    session = tree / ".pi-session"
    session.mkdir()
    path = session / "s.jsonl"
    path.write_text(
        json.dumps({"type": "session", "id": "sess-1"}) + "\n",
        encoding="utf-8",
    )
    observer = observe.LocalObserver(tmp_path)
    assert observer.observations("acme/shop", {1})[1][0].session_id == "sess-1"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "type": "message", "timestamp": "2026-10-15T06:20:18Z",
            "message": {"role": "assistant", "content": [
                {"type": "toolCall", "name": "bash",
                 "arguments": {"command": "ls"}},
            ]},
        }) + "\n")
    entry = observer.observations("acme/shop", {1})[1][0]
    assert entry.kind == "command"
    assert entry.target is None


def test_local_observer_ignores_incomplete_records(tmp_path):
    """An incomplete record attributes nothing (Issue #2328): kind, target
    and time are one observation, so a record whose timestamp is not a
    timestamp never appears as an observation of its own."""
    tree = _worktree(tmp_path, "orbi-acme-shop-issue-1-aaaaaaaa")
    session = tree / ".pi-session"
    session.mkdir()
    (session / "s.jsonl").write_text(
        json.dumps({"type": "session"}) + "\n"
        + json.dumps({"type": "other"}) + "\n"
        + json.dumps({
            "type": "message", "timestamp": 123,
            "message": {"role": "assistant", "content": [
                {"type": "toolCall", "name": "read",
                 "arguments": {"path": "src/a.ts"}},
            ]},
        }) + "\n",
        encoding="utf-8",
    )
    entry = observe.LocalObserver(tmp_path).observations("acme/shop", {1})[1][0]
    assert entry.session_id is None
    assert entry.kind is None
    assert entry.target is None
    assert entry.at is None


def test_local_observer_keeps_ambiguous_worktrees_separate(tmp_path):
    _worktree(tmp_path, "orbi-acme-shop-issue-1-aaaaaaaa")
    _worktree(tmp_path, "orbi-acme-shop-issue-1-bbbbbbbb")
    entries = observe.LocalObserver(tmp_path).observations("acme/shop", {1})
    assert [entry.run_id for entry in entries[1]] == ["aaaaaaaa", "bbbbbbbb"]


# --- rendering -------------------------------------------------------------


def test_observation_lines_without_observations():
    assert observe.observation_lines([]) == ["    observation: none"]


def test_observation_lines_render_no_readable_activity():
    entry = observe.Observation("aaaaaaaa", None, None, None, None, None)
    assert observe.observation_lines([entry]) == [
        "    observation: run=aaaaaaaa no readable activity",
    ]


def test_observation_lines_render_full_attribution():
    entry = observe.Observation(
        "aaaaaaaa", "sess-1", Path("/x"), "2026-10-15T06:20:18Z",
        "read", "src/a.ts",
    )
    assert observe.observation_lines([entry]) == [
        "    observation: run=aaaaaaaa session=sess-1 "
        "at=2026-10-15T06:20:18Z kind=read target=src/a.ts",
    ]


def test_observation_lines_render_null_target_as_dash():
    entry = observe.Observation(
        "aaaaaaaa", "sess-1", Path("/x"), "2026-10-15T06:20:18Z",
        "command", None,
    )
    assert observe.observation_lines([entry]) == [
        "    observation: run=aaaaaaaa session=sess-1 "
        "at=2026-10-15T06:20:18Z kind=command target=-",
    ]


def test_format_delivery_includes_state_and_labels():
    delivery = observe.Delivery(
        "acme/shop", 3, "T", "U", "open", ("ai-in-progress",),
    )
    assert observe.format_delivery(delivery) == (
        "#3 T U state=open labels=ai-in-progress"
    )


def test_format_delivery_omits_empty_state_labels_and_title():
    delivery = observe.Delivery("acme/shop", 3, "", "", "", ())
    assert observe.format_delivery(delivery) == "#3"


# --- observer and cycles ---------------------------------------------------


def test_observer_due_before_and_after_refresh(tmp_path):
    config = _config(tmp_path)
    scope = observe.parse_scope(config.source_repos)
    observer = observe.StatusObserver(
        config, scope, read_issues=lambda repo: [], now=lambda: 100.0,
    )
    assert observer.due() is True
    observer.refresh()
    assert observer.due() is False
    assert observer.due(100.0 + observe.GITHUB_CYCLE_SECONDS) is True


def test_observer_refresh_enumerates_all_active_deliveries(tmp_path):
    config = _config(tmp_path)
    scope = observe.parse_scope(config.source_repos)
    raw = [_issue(5), _issue(2), _issue(9, labels=("ai-merged",))]
    observer = observe.StatusObserver(config, scope, read_issues=lambda repo: raw)
    observer.refresh()
    assert [
        delivery.number
        for delivery in observer.cycle.deliveries["acme/shop"]
    ] == [2, 5]


def test_observer_refresh_reads_confirmed_state_for_an_issue_scope(tmp_path):
    config = _config(tmp_path)
    scope = observe.parse_scope(config.source_repos, issue=7)
    observer = observe.StatusObserver(
        config, scope,
        read_issue=lambda number, fields, *, repo, timeout=None: _issue(
            number, state="closed", labels=("ai-merged",),
        ),
    )
    observer.refresh()
    assert observer.cycle.confirmed["acme/shop"].state == "closed"
    assert observer.cycle.deliveries == {}


def test_observer_reports_an_ended_delivery_with_its_confirmed_state(tmp_path):
    config = _config(tmp_path)
    scope = observe.parse_scope(config.source_repos)
    state = {"raw": [_issue(1), _issue(2)]}
    reads = []

    def read_issue(number, fields, *, repo, timeout=None):
        reads.append(number)
        return _issue(number, state="closed", labels=("ai-merged",))

    observer = observe.StatusObserver(
        config, scope, read_issues=lambda repo: state["raw"],
        read_issue=read_issue,
    )
    observer.refresh()
    state["raw"] = [_issue(2), _issue(3)]
    observer.refresh()
    assert reads == [1]
    assert observer.cycle.ended == [
        "  ended: #1 task u state=closed labels=ai-merged",
    ]


def test_observer_reads_base_queue_and_result_on_the_github_cycle(tmp_path):
    """The base, the ready queue and the recent result are GitHub-backed
    view data of the same cycle as the active set (Issue #1656)."""
    config = _config(tmp_path)
    scope = observe.parse_scope(config.source_repos)
    calls = []
    observer = observe.StatusObserver(
        config, scope, read_issues=lambda repo: [],
        read_base=lambda repo_dir, branch: calls.append(
            ("base", repo_dir, branch),
        ) or "abc123",
        read_ready=lambda repo: calls.append(("ready", repo)) or {"n": 11},
        read_result=lambda repo: calls.append(("result", repo)) or None,
    )
    observer.refresh()
    assert calls == [
        ("base", tmp_path, "main"), ("ready", "acme/shop"),
        ("result", "acme/shop"),
    ]
    snapshot = observer.cycle
    assert snapshot.base["acme/shop"] == "abc123"
    assert snapshot.ready["acme/shop"] == {"n": 11}
    assert snapshot.result["acme/shop"] is None


def test_render_re_reads_no_github_state(tmp_path):
    """A local render (the 0.5-second cycle) re-reads no GitHub state:
    the queue/result/base come from the last complete cycle."""
    config = _config(tmp_path)
    scope = observe.parse_scope(config.source_repos)
    reads = []
    observer = observe.StatusObserver(
        config, scope, read_issues=lambda repo: [],
        read_base=lambda repo_dir, branch: reads.append("base") or "abc123",
        read_ready=lambda repo: reads.append("ready") or None,
        read_result=lambda repo: reads.append("result") or None,
    )
    observer.refresh()
    reads.clear()
    report = cli_status.status_report(config, scope, observer)
    assert "  base: main abc123" in report
    assert reads == []


def test_render_keeps_each_issue_and_run_attributed(tmp_path):
    """Acceptance: an Issue that rotated implementation -> review run
    keeps its own attributed runs/sessions while another Issue produces
    newer files; neither picks up the other's activity."""
    def write_jsonl(tree_name, session_id, at, target):
        session = tmp_path / ".worktrees" / tree_name / ".pi-session"
        session.mkdir(parents=True)
        (session / "s.jsonl").write_text(
            json.dumps({
                "type": "session", "id": session_id,
                "timestamp": "2026-10-15T06:00:00Z",
            }) + "\n"
            + json.dumps({
                "type": "message", "timestamp": at,
                "message": {"role": "assistant", "content": [
                    {"type": "toolCall", "name": "read",
                     "arguments": {"path": target}},
                ]},
            }) + "\n",
            encoding="utf-8",
        )

    write_jsonl(
        "orbi-acme-shop-issue-3-aaaaaaaa", "sess-old",
        "2026-10-15T06:10:00Z", "src/old.ts",
    )
    write_jsonl(
        "orbi-acme-shop-issue-3-bbbbbbbb", "sess-new",
        "2026-10-15T06:20:00Z", "src/login.ts",
    )
    write_jsonl(
        "orbi-acme-shop-issue-5-cccccccc", "sess-5",
        "2026-10-15T06:30:00Z", "src/other.ts",
    )
    config = _config(tmp_path)
    scope = observe.parse_scope(config.source_repos)
    observer = observe.StatusObserver(
        config, scope, read_issues=lambda repo: [_issue(3), _issue(5)],
        read_base=lambda repo_dir, branch: "abc123",
        read_ready=lambda repo: None, read_result=lambda repo: None,
    )
    observer.refresh()
    blocks = cli_status.status_report(config, scope, observer).split("  active: #")
    assert len(blocks) == 3
    assert "run=aaaaaaaa session=sess-old" in blocks[1]
    assert "run=bbbbbbbb session=sess-new" in blocks[1]
    assert "run=cccccccc session=sess-5" in blocks[2]
    assert "run=aaaaaaaa" not in blocks[2]
    assert "run=bbbbbbbb" not in blocks[2]


def test_observer_covers_two_repositories_and_discovers_new_tasks(tmp_path):
    config = _config(tmp_path, repos=("acme/shop", "acme/blog"))
    scope = observe.parse_scope(config.source_repos)
    state = {"acme/shop": [_issue(1)], "acme/blog": []}
    observer = observe.StatusObserver(
        config, scope, read_issues=lambda repo: state[repo],
    )
    observer.refresh()
    assert [
        delivery.number
        for delivery in observer.cycle.deliveries["acme/shop"]
    ] == [1]
    assert observer.cycle.deliveries["acme/blog"] == []
    state["acme/blog"] = [_issue(9)]
    observer.refresh()
    assert [
        delivery.number
        for delivery in observer.cycle.deliveries["acme/blog"]
    ] == [9]


def test_failed_scope_refresh_keeps_the_last_complete_view(tmp_path):
    """Acceptance #2327: a failure on a later repository publishes
    nothing — the render keeps the whole last complete scope instead of
    one repository from the failed cycle next to another from the last
    good one."""
    repos = ("acme/shop", "acme/blog")
    config = _config(tmp_path, repos=repos)
    entered, release = threading.Event(), threading.Event()
    state = {"second": False}

    def read(repo):
        if state["second"] and repo == repos[1]:
            entered.set()
            assert release.wait(4)
            raise ValueError("fixture: unavailable")
        return [_issue(42)] + ([_issue(43)] if state["second"] else [])

    scope = observe.parse_scope(repos)
    observer = observe.StatusObserver(config, scope, read_issues=read)

    def report():
        return cli_status.status_report(config, scope, observer)

    observer.refresh()
    baseline = report()
    assert "active: #42" in baseline
    state["second"] = True
    assert observer.start_read()
    try:
        assert entered.wait(4)
        during = report()
    finally:
        release.set()
        observer._read_thread.join(4)
    assert isinstance(observer.read_error(), ValueError)
    after = report()
    assert during == after == baseline
    assert "#43" not in after


def test_failed_refresh_publishes_no_ended_row(tmp_path):
    """Acceptance #2327: the ended rows belong to the same cycle as the
    active set — a failed cycle publishes neither."""
    repos = ("acme/shop", "acme/blog")
    config = _config(tmp_path, repos=repos)
    state = {"cycle": 1, "raw": [_issue(1), _issue(2)]}

    def read(repo):
        if repo == repos[1] and state["cycle"] == 2:
            raise ValueError("fixture: unavailable")
        return state["raw"]

    observer = observe.StatusObserver(
        config, observe.parse_scope(repos), read_issues=read,
        read_issue=lambda number, fields, *, repo, timeout=None: _issue(
            number, state="closed", labels=("ai-merged",),
        ),
    )
    observer.refresh()
    assert observer.cycle.ended == []
    state["cycle"] = 2
    state["raw"] = [_issue(2)]
    with pytest.raises(ValueError):
        observer.refresh()
    assert observer.cycle.ended == []
    assert [
        delivery.number
        for delivery in observer.cycle.deliveries["acme/shop"]
    ] == [1, 2]


class _CountingCycleObserver:
    """A render input that counts how often its published cycle is read."""

    def __init__(self, cycle):
        self._cycle = cycle
        self.reads = 0

    @property
    def cycle(self):
        self.reads += 1
        return self._cycle

    def observations(self, repo, numbers):
        return {}


def test_render_captures_one_cycle_snapshot(tmp_path):
    """Acceptance #2327: one snapshot per render, so a render can never
    mix two published cycles."""
    config = _config(tmp_path)
    scope = observe.parse_scope(config.source_repos)
    observer = observe.StatusObserver(
        config, scope, read_issues=lambda repo: [_issue(1)],
    )
    observer.refresh()
    counting = _CountingCycleObserver(observer.cycle)
    report = cli_status.status_report(config, scope, counting)
    assert counting.reads == 1
    assert "  active: #1" in report


def test_scope_label_names_repository_and_issue():
    scope = observe.parse_scope(("acme/shop", "acme/blog"))
    assert observe.scope_label(scope) == "acme/shop,acme/blog"
    scoped = observe.parse_scope(("acme/shop",), issue=5)
    assert observe.scope_label(scoped) == "acme/shop#5"


class _ScriptedObserver:
    """A deterministic observer stand-in for the follow loop.

    The loop's cycle, termination and failure contract is the subject
    here, so its read is the fake's own synchronous step: the real
    observer's background thread never interleaves with the controlled
    clock (its own behavior is covered below).
    """

    def __init__(self, read, due=True):
        self._read = read
        self._due = due
        self._error = None
        self.reads = 0

    def due(self, timestamp=None):
        return self._due

    def start_read(self):
        self.reads += 1
        self._error = None
        try:
            self._read()
        except observe.READ_ERRORS as exc:
            self._error = exc
        return True

    def read_error(self):
        error, self._error = self._error, None
        return error


def test_follow_renders_bounded_cycles(capsys):
    rc = observe.follow(
        _ScriptedObserver(lambda: None), lambda: "view",
        sleep=lambda seconds: None, now=lambda: 0.0, max_cycles=3,
    )
    assert rc == 0
    assert capsys.readouterr().out.count("view") == 3


def test_follow_keeps_rendering_without_a_due_github_read(capsys):
    """A cycle that is not due starts no read: the local cycle keeps
    rendering the last complete reads."""
    observer = _ScriptedObserver(lambda: None, due=False)
    rc = observe.follow(
        observer, lambda: "view", sleep=lambda seconds: None,
        now=lambda: 0.0, max_cycles=2,
    )
    assert rc == 0
    assert observer.reads == 0
    assert capsys.readouterr().out.count("view") == 2


def test_follow_fails_fast_and_preserves_the_last_view(capsys):
    calls = {"count": 0}

    def read():
        calls["count"] += 1
        if calls["count"] > 1:
            raise subprocess.CalledProcessError(1, ["gh"], stderr="boom")

    errors = []
    rc = observe.follow(
        _ScriptedObserver(read), lambda: "view",
        sleep=lambda seconds: None, now=lambda: 0.0, max_cycles=5,
        on_error=lambda exc, last: errors.append((str(exc), last)),
    )
    assert rc == 1
    assert errors == [
        ("Command '['gh']' returned non-zero exit status 1.", "view"),
    ]
    assert capsys.readouterr().out.count("view") == 2


def test_follow_without_a_handler_still_fails_fast():
    def read():
        raise subprocess.CalledProcessError(1, ["gh"], stderr="boom")

    assert observe.follow(
        _ScriptedObserver(read), lambda: "view",
        sleep=lambda seconds: None, max_cycles=None,
    ) == 1


def test_follow_fails_fast_on_a_hung_gh_read():
    """A hung gh (TimeoutExpired) is the same read failure class as a
    non-zero exit: no traceback, non-zero return."""
    def read():
        raise subprocess.TimeoutExpired(["gh"], 30)

    assert observe.follow(
        _ScriptedObserver(read), lambda: "view",
        sleep=lambda seconds: None, max_cycles=None,
    ) == 1


def test_follow_preserves_the_last_view_when_the_render_fails():
    """A failure in the rendered view keeps the last successful view."""
    views = iter(["view-1", "view-2"])

    def render():
        value = next(views, None)
        if value is None:
            raise subprocess.CalledProcessError(1, ["gh"], stderr="boom")
        return value

    errors = []
    rc = observe.follow(
        _ScriptedObserver(lambda: None), render, sleep=lambda seconds: None,
        now=lambda: 0.0, max_cycles=8,
        on_error=lambda exc, last: errors.append((str(exc), last)),
    )
    assert rc == 1
    assert errors == [
        ("Command '['gh']' returned non-zero exit status 1.", "view-2"),
    ]


# --- the background GitHub cycle -------------------------------------------


def _wait_until(predicate, timeout=5.0):
    """Wait for the background read, with a bounded termination guard."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.001)
    raise AssertionError("background read did not finish")


def test_wait_until_guard_fails_fast_on_a_stuck_predicate():
    """The wait helper is bounded by construction (Issue #95): a
    predicate that never becomes true fails the test instead of
    hanging."""
    with pytest.raises(AssertionError, match="background read did not finish"):
        _wait_until(lambda: False, timeout=0.01)


def test_background_read_does_not_block_the_rendered_view(tmp_path):
    """A due GitHub read runs in the background: the cycle keeps
    rendering the last complete reads, and two read cycles never
    overlap."""
    gate = threading.Event()

    def read_issues(repo):
        gate.wait(5)
        return [_issue(1)]

    config = _config(tmp_path)
    scope = observe.parse_scope(config.source_repos)
    observer = observe.StatusObserver(config, scope, read_issues=read_issues)
    assert observer.start_read() is True
    assert observer.reading() is True
    # The render sees the last complete reads, not a blocked read.
    assert observer.cycle.deliveries == {}
    assert observer.start_read() is False
    gate.set()
    _wait_until(lambda: not observer.reading())
    assert [
        delivery.number
        for delivery in observer.cycle.deliveries["acme/shop"]
    ] == [1]
    assert observer.read_error() is None


def test_background_read_failure_surfaces_once_and_keeps_the_cycle(tmp_path):
    def read_issues(repo):
        raise subprocess.CalledProcessError(1, ["gh"], stderr="boom")

    config = _config(tmp_path)
    scope = observe.parse_scope(config.source_repos)
    observer = observe.StatusObserver(config, scope, read_issues=read_issues)
    observer.start_read()
    _wait_until(lambda: not observer.reading())
    assert isinstance(observer.read_error(), subprocess.CalledProcessError)
    assert observer.read_error() is None
    # A failed cycle schedules no next one: only the foreground decides.
    assert observer.due() is True


def test_github_cycle_restarts_when_the_read_completed(tmp_path):
    """Completion-based timing: the next cycle is due 15 seconds after
    the read finished, never 15 seconds after it started."""
    clock = {"now": 100.0}

    def read_issues(repo):
        clock["now"] += 5.0
        return []

    config = _config(tmp_path)
    scope = observe.parse_scope(config.source_repos)
    observer = observe.StatusObserver(
        config, scope, read_issues=read_issues, now=lambda: clock["now"],
    )
    observer.refresh()
    assert clock["now"] == 105.0
    assert observer.due(115.0) is False
    assert observer.due(120.0) is True


# --- the bounded GitHub reads of one status cycle (Issue #1668) ------------


def test_status_read_bound_is_the_existing_thirty_seconds():
    """The one bound every GitHub-backed status read carries."""
    assert observe.STATUS_READ_TIMEOUT_SECONDS == 30


def test_open_issues_complete_reads_under_the_status_bound(monkeypatch):
    calls = []

    def fake_run(command, timeout=None):
        calls.append(timeout)
        return "[]"

    monkeypatch.setattr(observe, "run_gh_read_command", fake_run)
    assert observe.open_issues_complete("acme/shop") == []
    assert calls == [observe.STATUS_READ_TIMEOUT_SECONDS]


def test_confirmed_delivery_reads_the_issue_under_the_status_bound():
    calls = []

    def read_issue(number, fields, *, repo, timeout=None):
        calls.append(timeout)
        return _issue(number)

    observe.confirmed_delivery("acme/shop", 7, read_issue=read_issue)
    assert calls == [observe.STATUS_READ_TIMEOUT_SECONDS]


def test_ready_issue_and_recent_result_read_under_the_status_bound(
        monkeypatch, tmp_path):
    """Every GitHub read of the ready decision — the claim's own scans
    (Issue #1773) and the result scan — carries the status bound."""
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs.get("timeout")))
        return "[]"

    monkeypatch.setattr(seam, "run_command", fake_run)
    assert cli_status.ready_issue("acme/shop", _config(tmp_path)) is None
    assert cli_status.recent_result("acme/shop") is None
    assert {timeout for _, timeout in calls} == {
        observe.STATUS_READ_TIMEOUT_SECONDS,
    }


def _stalling_gh(tmp_path, *, stall_subcommand):
    """A `gh` on PATH that never answers one Issue subcommand."""
    bin_dir = tmp_path / "gh-bin"
    bin_dir.mkdir()
    script = bin_dir / "gh"
    script.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = "issue" ] && [ "$2" = "{stall_subcommand}" ]; then\n'
        "  exec sleep 5\n"
        "fi\n"
        'echo "[]"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return bin_dir


def _git(*args):
    subprocess.run(
        ["git", "-c", "user.email=orbi@example.com", "-c", "user.name=orbi",
         *args],
        check=True, capture_output=True, text=True,
    )


def _local_checkout(tmp_path):
    """A checkout whose `origin` is a local bare repository: the base read
    (`git fetch origin <branch>`) runs for real and offline."""
    remote = tmp_path / "remote.git"
    checkout = tmp_path / "checkout"
    _git("init", "--bare", "-b", "main", str(remote))
    _git("init", "-b", "main", str(checkout))
    (checkout / "README.md").write_text("base", encoding="utf-8")
    _git("-C", str(checkout), "add", ".")
    _git("-C", str(checkout), "commit", "-m", "base")
    _git("-C", str(checkout), "remote", "add", "origin", str(remote))
    _git("-C", str(checkout), "push", "origin", "main")
    return checkout


def _run_status(monkeypatch, tmp_path, argv, *, stall_subcommand=None,
                gh_bin=None):
    """Run the real `orbi status` entry with a stalling `gh` on PATH.

    Only the bound is shrunk: the command, the config load and scope
    selection, the observer cycle, the gh subprocess, the local git
    checkout and the failure line are the real user path. `gh_bin`
    replaces the stalling `gh` with another fake binary.
    """
    monkeypatch.setattr(observe, "STATUS_READ_TIMEOUT_SECONDS", 1)
    bin_dir = gh_bin or _stalling_gh(
        tmp_path, stall_subcommand=stall_subcommand,
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    checkout = _local_checkout(tmp_path)
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    for name in ("prompt.md", "prompt_review.md"):
        (prompts / name).write_text("prompt", encoding="utf-8")
    config = tmp_path / "orbi.toml"
    config.write_text(
        'source_repos = ["acme/shop"]\n'
        f'repo_dir = "{checkout}"\n',
        encoding="utf-8",
    )
    return cli.main([
        "status", "--config", str(config), *argv,
    ])


def test_status_issue_scope_bounds_a_hung_issue_view(monkeypatch, tmp_path,
                                                     capsys,
                                                     allow_external_commands):
    """Acceptance: `orbi status --repo acme/shop --issue 42` with a
    `gh issue view` that never answers exits 1 within the bound, with
    the scope named."""
    rc = _run_status(
        monkeypatch, tmp_path, ["--repo", "acme/shop", "--issue", "42"],
        stall_subcommand="view",
    )
    assert rc == 1
    failure = [
        line for line in capsys.readouterr().err.splitlines()
        if line.startswith("status_failed")
    ]
    assert len(failure) == 1
    assert failure[0].startswith("status_failed scope=acme/shop#42 reason=")
    assert "timed out after 1 seconds" in failure[0]


def test_status_repo_scope_bounds_a_hung_ready_list(monkeypatch, tmp_path,
                                                    capsys,
                                                    allow_external_commands):
    """Acceptance: repository scope with a ready-queue `gh issue list`
    that never answers exits 1 within the bound, with the scope named."""
    rc = _run_status(
        monkeypatch, tmp_path, ["--repo", "acme/shop"],
        stall_subcommand="list",
    )
    assert rc == 1
    failure = [
        line for line in capsys.readouterr().err.splitlines()
        if line.startswith("status_failed")
    ]
    assert len(failure) == 1
    assert failure[0].startswith("status_failed scope=acme/shop reason=")
    assert "timed out after 1 seconds" in failure[0]


def _search_failing_gh(tmp_path):
    """A `gh` on PATH that fails exactly the ready decision's scans.

    The ready decision's own queries (Issue #1773) are the ones carrying
    the claim's delivery-state exclusion `-label:ai-in-progress`; every
    other read (`gh api`, the open-Issue listing, the result scan)
    answers an empty result, so only the ready read can fail here. The
    failure is a non-transient 422, so the read retry does not mask it
    behind backoff sleeps.
    """
    bin_dir = tmp_path / "gh-bin"
    bin_dir.mkdir()
    script = bin_dir / "gh"
    script.write_text(
        "#!/bin/sh\n"
        'for arg in "$@"; do\n'
        '  case "$arg" in\n'
        '    *label:ai-ready,ai-in-progress,*)\n'
        '      echo "error: HTTP 422: Validation Failed" >&2\n'
        "      exit 1\n"
        "      ;;\n"
        "  esac\n"
        "done\n"
        'echo "[]"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return bin_dir


def test_status_repo_scope_names_a_failed_ready_scan(monkeypatch, tmp_path,
                                                     capsys,
                                                     allow_external_commands):
    """Acceptance #1773 + #1668: the ready decision is the claim's own
    scan, so a ready-scan read that fails must be NAMED and exit non-zero
    — it is never rendered as `ready: -`, an empty queue.

    The claim itself keeps failing open (a broken query must not deadlock
    the queue); only this observation asks for the failure.
    """
    rc = _run_status(
        monkeypatch, tmp_path, ["--repo", "acme/shop"],
        gh_bin=_search_failing_gh(tmp_path),
    )
    captured = capsys.readouterr()
    assert rc == 1
    failure = [
        line for line in captured.err.splitlines()
        if line.startswith("status_failed")
    ]
    assert len(failure) == 1
    assert failure[0].startswith("status_failed scope=acme/shop reason=")
    assert "ready:" not in captured.out


# --- Issue #1669: a maintainer's confirmed manual wait wins ---------------


def test_is_active_is_false_for_a_maintainer_blocked_delivery():
    """A confirmed manual wait wins over the delivery label (Issue #1669):
    the merge gate leaves ai-pr-opened in place while ai-blocked stops the
    delivery, exactly as delivery_scene.classify orders BLOCKED before
    every opened-PR state."""
    assert observe.is_active(
        observe.delivery_from_issue(
            "acme/shop", _issue(42, labels=("ai-blocked", "ai-pr-opened")),
        ),
    ) is False


def test_read_active_deliveries_excludes_a_maintainer_blocked_delivery():
    raw = [
        _issue(1),
        _issue(42, labels=("ai-blocked", "ai-pr-opened")),
    ]
    deliveries = observe.read_active_deliveries(
        "acme/shop", read_issues=lambda repo: raw,
    )
    assert [delivery.number for delivery in deliveries] == [1]


def test_render_excludes_a_maintainer_blocked_delivery_from_active(tmp_path):
    """Acceptance #1669: orbi status shows 'active: -' for a repository
    whose only labelled delivery is a maintainer-blocked Issue."""
    config = _config(tmp_path)
    scope = observe.parse_scope(config.source_repos)
    observer = observe.StatusObserver(
        config, scope,
        read_issues=lambda repo: [
            _issue(42, title="Fix login",
                   labels=("ai-blocked", "ai-pr-opened")),
        ],
    )
    observer.refresh()
    report = cli_status.status_report(config, scope, observer)
    assert "  active: -" in report
    assert "#42" not in report


def test_render_issue_scope_shows_a_blocked_delivery_with_its_observations(
    tmp_path,
):
    """Acceptance #1669: orbi status --issue 42 keeps the confirmed labels
    and the retained, timed observations of a blocked delivery."""
    session = (
        tmp_path / ".worktrees" / "orbi-acme-shop-issue-42-86b57234"
        / ".pi-session"
    )
    session.mkdir(parents=True)
    (session / "s.jsonl").write_text(
        json.dumps({
            "type": "session", "id": "sess-42",
            "timestamp": "2026-10-15T06:00:00Z",
        }) + "\n"
        + json.dumps({
            "type": "message", "timestamp": "2026-10-15T06:20:00Z",
            "message": {"role": "assistant", "content": [
                {"type": "toolCall", "name": "read",
                 "arguments": {"path": "src/login.ts"}},
            ]},
        }) + "\n",
        encoding="utf-8",
    )
    config = _config(tmp_path)
    scope = observe.parse_scope(config.source_repos, issue=42)
    observer = observe.StatusObserver(
        config, scope,
        read_issue=lambda number, fields, *, repo, timeout=None: _issue(
            number, title="Fix login", url="u42",
            labels=("ai-blocked", "ai-pr-opened"),
        ),
    )
    observer.refresh()
    report = cli_status.status_report(config, scope, observer)
    assert (
        "  issue: #42 Fix login u42 state=open "
        "labels=ai-blocked,ai-pr-opened"
    ) in report
    assert (
        "run=86b57234 session=sess-42 at=2026-10-15T06:20:00Z "
        "kind=read target=src/login.ts"
    ) in report

# --- Issue #2328: one observation is one complete event --------------------


def _answering_gh(tmp_path):
    """A `gh` on PATH that answers `issue view` and every other read empty."""
    bin_dir = tmp_path / "gh-answering"
    bin_dir.mkdir()
    script = bin_dir / "gh"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1 $2" = "issue view" ]; then\n'
        '  echo \'{"number":42,"title":"task","state":"OPEN",'
        '"labels":[{"name":"ai-in-progress"}]}\'\n'
        "  exit 0\n"
        "fi\n"
        'echo "[]"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return bin_dir


def test_status_does_not_give_an_untimed_edit_the_preceding_events_time(
    monkeypatch, tmp_path, capsys, allow_external_commands,
):
    """Acceptance #2328: an untimed edit never shows another event's time.

    The real CLI, local git and local files: a timed analysis record
    followed by an untimed edit must render the last complete timed
    observation, never `at=<analysis time> kind=edit`.
    """
    checkout = _local_checkout(tmp_path)
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    for name in ("prompt.md", "prompt_review.md"):
        (prompts / name).write_text("prompt", encoding="utf-8")
    session = (
        checkout / ".worktrees" / "orbi-acme-shop-issue-42-aabb1234"
        / ".pi-session"
    )
    session.mkdir(parents=True)
    timed = _assistant([{"type": "text", "text": "fixture"}])
    timed["timestamp"] = "2026-10-15T06:20:18Z"
    untimed = _assistant([
        {"type": "toolCall", "name": "edit", "arguments": {"path": "next.py"}},
    ])
    (session / "s.jsonl").write_text(
        "\n".join(map(json.dumps, [
            {"type": "session", "id": "S"}, timed, untimed,
        ])) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(
        "PATH", f"{_answering_gh(tmp_path)}:{os.environ['PATH']}",
    )
    config = tmp_path / "orbi.toml"
    config.write_text(
        'source_repos = ["acme/shop"]\n'
        f'repo_dir = "{checkout}"\n',
        encoding="utf-8",
    )
    assert cli.main([
        "status", "--config", str(config),
        "--repo", "acme/shop", "--issue", "42",
    ]) == 0
    output = capsys.readouterr().out
    print(output)
    assert (
        "observation: run=aabb1234 session=S at=2026-10-15T06:20:18Z "
        "kind=analysis target=-"
    ) in output
    assert "at=2026-10-15T06:20:18Z kind=edit" not in output


def test_local_observation_keeps_the_last_complete_timed_event(tmp_path):
    """Regression #2328: timed analysis -> untimed edit -> timed edit.

    The untimed middle event is not a complete observation, so it never
    combines its kind/target with the analysis time; the following timed
    edit still shows its own time, kind and target.
    """
    tree = _worktree(tmp_path, "orbi-acme-shop-issue-1-aaaaaaaa")
    session = tree / ".pi-session"
    session.mkdir()
    path = session / "s.jsonl"
    path.write_text(
        json.dumps({"type": "session", "id": "sess-1"}) + "\n"
        + json.dumps(dict(
            _assistant([{"type": "text", "text": "..."}]),
            timestamp="2026-10-15T06:20:18Z",
        )) + "\n",
        encoding="utf-8",
    )
    observer = observe.LocalObserver(tmp_path)
    entry = observer.observations("acme/shop", {1})[1][0]
    assert (entry.at, entry.kind, entry.target) == (
        "2026-10-15T06:20:18Z", "analysis", None,
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(_assistant([
            {"type": "toolCall", "name": "edit",
             "arguments": {"path": "next.py"}},
        ]))) + "\n")
    entry = observer.observations("acme/shop", {1})[1][0]
    assert (entry.at, entry.kind, entry.target) == (
        "2026-10-15T06:20:18Z", "analysis", None,
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(
            _assistant([
                {"type": "toolCall", "name": "edit",
                 "arguments": {"path": "next.py"}},
            ]),
            timestamp="2026-10-15T06:21:00Z",
        )) + "\n")
    entry = observer.observations("acme/shop", {1})[1][0]
    assert (entry.at, entry.kind, entry.target) == (
        "2026-10-15T06:21:00Z", "edit", "next.py",
    )


def test_status_document_builds_every_scope_from_one_cycle(tmp_path):
    """The JSON document and its exact fields for a repository scope and an
    Issue scope, including the shared slot observation and observations."""
    config = RunnerConfig(
        source_repos=("acme/shop",), repo_dir=tmp_path,
        base_branch="main", max_concurrency=2,
        slot_dir=tmp_path / ".orbi" / "slots",
    )
    session = (
        tmp_path / ".worktrees" / "orbi-acme-shop-issue-42-86b57234"
        / ".pi-session"
    )
    session.mkdir(parents=True)
    (session / "s.jsonl").write_text(
        json.dumps({"type": "session", "id": "sess-1"}) + "\n"
        + json.dumps({
            "type": "message", "timestamp": "2026-12-16T06:20:00Z",
            "message": {"role": "assistant", "content": [
                {"type": "toolCall", "name": "edit",
                 "arguments": {"path": "src/x.py"}},
            ]},
        }) + "\n",
        encoding="utf-8",
    )
    slot = pilot_slots.acquire_slot(config.slot_dir, 2, os.getpid())
    assert slot is not None
    try:
        pilot_slots.mark_slot_delivery(slot, "acme/shop", 42)
        scope = observe.parse_scope(("acme/shop",))
        observer = observe.StatusObserver(
            config, scope,
            read_issues=lambda repo: [_issue(
                42, title="Ship", url="u42",
                labels=("ai-in-progress",),
            )],
            read_ready=lambda repo: {"number": 47, "title": "next"},
            read_result=lambda repo: {
                "number": 40, "title": "done", "url": "u40",
            },
            read_base=lambda repo_dir, branch: "a" * 40,
        )
        observer.refresh()
        document = cli_status.status_document(config, scope, observer)
        assert set(document) == {
            "version", "capacity", "slots", "repositories",
        }
        assert document["version"] == 1
        assert document["capacity"] == 2
        assert document["slots"][0] == {
            "slot": 1, "held": True, "pid": os.getpid(),
            "repo": "acme/shop", "issue": 42,
        }
        assert document["slots"][1] == {
            "slot": 2, "held": False, "pid": None,
            "repo": None, "issue": None,
        }
        repo = document["repositories"][0]
        assert repo["repo"] == "acme/shop"
        assert repo["base"] == {"branch": "main", "sha": "a" * 40}
        assert repo["confirmed"] is None
        assert repo["ready"] == {"number": 47, "title": "next"}
        assert repo["result"] == {
            "number": 40, "title": "done", "url": "u40",
        }
        delivery = repo["active"][0]
        assert set(delivery) == {
            "number", "title", "url", "state", "labels", "observations",
        }
        assert delivery["labels"] == ["ai-in-progress"]
        assert delivery["observations"] == [{
            "run_id": "86b57234", "session_id": "sess-1",
            "at": "2026-12-16T06:20:00Z", "kind": "edit",
            "target": "src/x.py",
        }]
        assert json.loads(
            cli_status.status_json(config, scope, observer),
        ) == document
        observer.cycle.slots = [
            pilot_slots.SlotState(1, True, None, "acme/shop", 42),
        ]
        unknown_pid = cli_status.status_document(config, scope, observer)
        assert unknown_pid["slots"] == [{
            "slot": 1, "held": True, "pid": None,
            "repo": "acme/shop", "issue": 42,
        }]

        issue_scope = observe.parse_scope(("acme/shop",), issue=42)
        issue_observer = observe.StatusObserver(
            config, issue_scope,
            read_issue=lambda number, fields, *, repo, timeout=None: _issue(
                number, title="Ship", url="u42", state="closed",
                labels=("ai-merged",),
            ),
            read_ready=lambda repo: None, read_result=lambda repo: None,
            read_base=lambda repo_dir, branch: "a" * 40,
        )
        issue_observer.refresh()
        scoped = cli_status.status_document(
            config, issue_scope, issue_observer,
        )["repositories"][0]
        assert scoped["active"] == []
        assert scoped["ready"] is None
        assert scoped["result"] is None
        assert set(scoped["confirmed"]) == {
            "number", "title", "url", "state", "labels", "observations",
        }
        assert scoped["confirmed"]["observations"][0]["run_id"] == "86b57234"

        empty_scope_observer = observe.StatusObserver(config, issue_scope)
        empty = cli_status.status_document(
            config, issue_scope, empty_scope_observer,
        )["repositories"][0]
        assert empty["confirmed"] is None
        assert empty["ready"] is None
    finally:
        slot.release()


# --- Issue #2669: status slot deliveries and --json document ---------------

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_holder_script(root: Path) -> Path:
    """A real process holding a slot and recording its delivery."""
    holder = root / "holder.py"
    holder.write_text(
        "import os, sys, time\n"
        "from orbi import pilot_slots\n"
        "state, repo, number, ready = sys.argv[1:5]\n"
        "capacity = int(sys.argv[5]) if len(sys.argv) > 5 else 1\n"
        "watch = int(sys.argv[6]) if len(sys.argv) > 6 else 0\n"
        "slot = pilot_slots.acquire_slot(state, capacity, os.getpid())\n"
        "if slot is None:\n"
        "    sys.exit(2)\n"
        "if number != '-':\n"
        "    pilot_slots.mark_slot_delivery(slot, repo, int(number))\n"
        "staged = ready + '.tmp'\n"
        "with open(staged, 'w', encoding='utf-8') as handle:\n"
        "    handle.write(str(os.getpid()))\n"
        "os.replace(staged, ready)\n"
        "if watch:\n"
        "    while True:\n"
        "        try:\n"
        "            os.kill(watch, 0)\n"
        "        except ProcessLookupError:\n"
        "            break\n"
        "        except PermissionError:\n"
        "            pass\n"
        "        time.sleep(0.05)\n"
        "else:\n"
        "    while True:\n"
        "        time.sleep(1)\n",
        encoding="utf-8",
    )
    return holder


_FAKE_GH_SCRIPT = r'''#!{{PYTHON}}
import json, os, subprocess, sys, time

state = json.load(open(os.environ["FAKE_GH_STATE"], encoding="utf-8"))
with open(os.environ["FAKE_GH_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")
args = sys.argv[1:]
fail = state.get("fail_contains")
if fail and any(fail in arg for arg in args):
    sys.stderr.write("error: HTTP 422: Validation Failed\n")
    sys.exit(1)
if args[:2] == ["issue", "view"]:
    number = args[2]
    record = state.get("issue_views", {}).get(number)
    if record is None:
        record = next(
            (item for item in state.get("issues", [])
             if str(item["number"]) == number), None,
        )
    print(json.dumps(record or {}))
    sys.exit(0)
if args[:2] == ["issue", "list"]:
    search = args[args.index("--search") + 1] if "--search" in args else ""
    wanted = args[args.index("--state") + 1] if "--state" in args else "open"
    trigger = state.get("ready_trigger")
    plain = (
        "label:ai-ready" in search
        and all(word not in search for word in (
            "label:p0", "label:bug", "label:ai-release", '"orbi:external-pr"',
        ))
    )
    if trigger and plain and not os.path.exists(trigger["marker"]):
        open(trigger["marker"], "w", encoding="utf-8").write("1")
        subprocess.Popen(
            [sys.executable, trigger["holder"], trigger["slot_dir"],
             trigger["repo"], str(trigger["issue"]), trigger["ready_file"],
             str(trigger.get("capacity", 1)), str(os.getppid())],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        deadline = time.time() + 5
        while not os.path.exists(trigger["ready_file"]) and time.time() < deadline:
            time.sleep(0.02)
    tokens = search.split()
    include_groups = []
    excludes = []
    for token in tokens:
        if token.startswith("-label:"):
            excludes.append(token[7:])
        elif token.startswith("label:"):
            include_groups.append(token[6:].split(","))
    issues = []
    for issue in state.get("issues", []):
        names = [
            label["name"] for label in issue.get("labels", [])
            if isinstance(label, dict)
        ]
        if wanted == "open" and issue.get("state", "open") != "open":
            continue
        if any(not (set(group) & set(names)) for group in include_groups):
            continue
        if any(name in names for name in excludes):
            continue
        issues.append(issue)
    issues.sort(key=lambda item: item["number"])
    print(json.dumps(issues))
    sys.exit(0)
if args[:1] == ["api"]:
    endpoint = args[1] if len(args) > 1 else ""
    if "/issues?" in endpoint or endpoint.endswith("/issues"):
        active = state.get("active", [])
        print(json.dumps([active] if active else []))
    elif "/contents/" in endpoint:
        print("{}")
    else:
        print("[]")
    sys.exit(0)
print("[]")
'''


def _status_world(tmp_path, state, *, capacity=1, repo="acme/shop"):
    """A real local checkout, config, fake `gh` on PATH and env."""
    checkout = _local_checkout(tmp_path)
    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    for name in ("prompt.md", "prompt_review.md"):
        (prompts / name).write_text("prompt", encoding="utf-8")
    config = tmp_path / "orbi.toml"
    config.write_text(
        f'source_repos = ["{repo}"]\n'
        f'repo_dir = "{checkout}"\n'
        f'max_concurrency = {capacity}\n',
        encoding="utf-8",
    )
    gh_bin = tmp_path / "gh-bin"
    gh_bin.mkdir()
    state_file = tmp_path / "gh-state.json"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    log_file = tmp_path / "gh-calls.log"
    gh = gh_bin / "gh"
    gh.write_text(
        _FAKE_GH_SCRIPT.replace("{{PYTHON}}", sys.executable),
        encoding="utf-8",
    )
    gh.chmod(0o755)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_REPO_ROOT / "src")
    env["PATH"] = f"{gh_bin}{os.pathsep}{env['PATH']}"
    env["FAKE_GH_STATE"] = str(state_file)
    env["FAKE_GH_LOG"] = str(log_file)
    env.pop("ORBI_CONFIG", None)
    return checkout, config, env, state_file, log_file


def _run_cli_status(config, env, *argv):
    return subprocess.run(
        [sys.executable, "-m", "orbi.cli", "status",
         "--config", str(config), *argv],
        cwd=config.parent, env=env, capture_output=True, text=True,
        timeout=30,
    )


def _start_slot_holder(holder, env, slot_dir, repo, issue, ready,
                       capacity=1):
    process = subprocess.Popen(
        [sys.executable, str(holder), str(slot_dir), repo, str(issue),
         str(ready), str(capacity)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True,
    )
    _wait_until(ready.exists)
    return process, int(ready.read_text(encoding="utf-8"))


def _stop_process(process):
    if process.poll() is None:
        process.terminate()
        process.wait(timeout=5)


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_status_text_and_json_show_slot_deliveries_and_free_leftover(
    tmp_path, allow_external_commands,
):
    holder = _write_holder_script(tmp_path)
    checkout, config, env, _, _ = _status_world(
        tmp_path, {"issues": [], "active": []}, capacity=2,
    )
    slot_dir = checkout / ".orbi" / "slots"
    p1, pid1 = _start_slot_holder(
        holder, env, slot_dir, "acme/shop", 1, tmp_path / "ready1",
        capacity=2,
    )
    processes = [p1]
    try:
        p2, pid2 = _start_slot_holder(
            holder, env, slot_dir, "acme/shop", 2, tmp_path / "ready2",
            capacity=2,
        )
        processes.append(p2)
        text = _run_cli_status(config, env)
        assert text.returncode == 0, text.stderr
        assert f"  slot-1: pid={pid1} issue=acme/shop#1" in text.stdout
        assert f"  slot-2: pid={pid2} issue=acme/shop#2" in text.stdout
        as_json = _run_cli_status(config, env, "--json")
        assert as_json.returncode == 0, as_json.stderr
        doc = json.loads(as_json.stdout)
        assert doc["version"] == 1
        assert doc["capacity"] == 2
        assert doc["slots"] == [
            {"slot": 1, "held": True, "pid": pid1,
             "repo": "acme/shop", "issue": 1},
            {"slot": 2, "held": True, "pid": pid2,
             "repo": "acme/shop", "issue": 2},
        ]
        _stop_process(p1)
        assert (slot_dir / "slot-1").is_file()  # leftover file, lock gone
        text_after = _run_cli_status(config, env)
        assert text_after.returncode == 0, text_after.stderr
        assert "slot-1:" not in text_after.stdout
        assert f"  slot-2: pid={pid2} issue=acme/shop#2" in text_after.stdout
        json_after = _run_cli_status(config, env, "--json")
        assert json_after.returncode == 0, json_after.stderr
        doc_after = json.loads(json_after.stdout)
        assert doc_after["slots"][0] == {
            "slot": 1, "held": False, "pid": None,
            "repo": None, "issue": None,
        }
        assert doc_after["slots"][1]["issue"] == 2
    finally:
        for process in processes:
            _stop_process(process)


def test_status_held_slot_without_delivery_reports_issue_dash(
    tmp_path, allow_external_commands,
):
    holder = _write_holder_script(tmp_path)
    checkout, config, env, _, _ = _status_world(
        tmp_path, {"issues": [], "active": []}, capacity=1,
    )
    slot_dir = checkout / ".orbi" / "slots"
    process, pid = _start_slot_holder(
        holder, env, slot_dir, "acme/shop", "-", tmp_path / "ready",
        capacity=1,
    )
    try:
        text = _run_cli_status(config, env)
        assert text.returncode == 0, text.stderr
        assert f"  slot-1: pid={pid} issue=-" in text.stdout
        as_json = _run_cli_status(config, env, "--json")
        assert as_json.returncode == 0, as_json.stderr
        assert json.loads(as_json.stdout)["slots"] == [{
            "slot": 1, "held": True, "pid": pid,
            "repo": None, "issue": None,
        }]
    finally:
        _stop_process(process)


def test_status_ready_excludes_held_and_blocked_issue(
    tmp_path, allow_external_commands,
):
    holder = _write_holder_script(tmp_path)
    issues = [
        {
            "number": 1, "title": "blocked p0", "state": "open",
            "url": "https://x/1",
            "labels": [{"name": "ai-ready"}, {"name": "p0"}],
            "blockedBy": {"nodes": [{"number": 99, "state": "OPEN"}],
                          "totalCount": 1},
        },
        {
            "number": 2, "title": "held ready", "state": "open",
            "url": "https://x/2", "labels": [{"name": "ai-ready"}],
        },
        {
            "number": 3, "title": "eligible", "state": "open",
            "url": "https://x/3", "labels": [{"name": "ai-ready"}],
        },
    ]
    checkout, config, env, _, _ = _status_world(
        tmp_path, {"issues": issues, "active": []}, capacity=1,
    )
    slot_dir = checkout / ".orbi" / "slots"
    process, _ = _start_slot_holder(
        holder, env, slot_dir, "acme/shop", 2, tmp_path / "ready",
        capacity=1,
    )
    try:
        result = _run_cli_status(config, env, "--json")
        assert result.returncode == 0, result.stderr
        doc = json.loads(result.stdout)
        repo = doc["repositories"][0]
        assert repo["ready"] == {"number": 3, "title": "eligible"}
        held = [slot for slot in doc["slots"] if slot["held"]]
        assert len(held) == 1
        assert (held[0]["repo"], held[0]["issue"]) == ("acme/shop", 2)
    finally:
        _stop_process(process)


def test_status_slots_and_ready_share_the_slot_observation(
    tmp_path, allow_external_commands,
):
    holder = _write_holder_script(tmp_path)
    issues = [{
        "number": 47, "title": "ready task", "state": "open",
        "url": "https://x/47", "labels": [{"name": "ai-ready"}],
    }]
    trigger = {
        "marker": str(tmp_path / "trigger.marker"),
        "ready_file": str(tmp_path / "trigger.ready"),
        "holder": str(holder),
        "slot_dir": str(tmp_path / "checkout" / ".orbi" / "slots"),
        "repo": "acme/shop", "issue": 47, "capacity": 1,
    }
    checkout, config, env, _, _ = _status_world(
        tmp_path, {"issues": issues, "active": [], "ready_trigger": trigger},
        capacity=1,
    )
    result = _run_cli_status(config, env, "--json")
    assert result.returncode == 0, result.stderr
    doc = json.loads(result.stdout)
    assert doc["repositories"][0]["ready"]["number"] == 47
    assert all(slot["issue"] != 47 for slot in doc["slots"])
    assert Path(trigger["marker"]).is_file()
    assert Path(trigger["ready_file"]).is_file()
    holder_pid = int(Path(trigger["ready_file"]).read_text(encoding="utf-8"))
    assert _pid_alive(os.getpid())
    _wait_until(lambda: not _pid_alive(holder_pid), timeout=4.0)
    assert not _pid_alive(holder_pid)


def test_status_json_matches_text_numbers_and_has_the_exact_shape(
    tmp_path, allow_external_commands,
):
    active_page = "https://github.com/acme/shop/issues/42"
    active_issue = {
        "number": 42, "title": "Ship", "state": "open",
        "url": "https://api.github.com/repos/acme/shop/issues/42",
        "html_url": active_page,
        "labels": [{"name": "ai-in-progress"}],
    }
    ready_issue = {
        "number": 47, "title": "next", "state": "open",
        "url": "https://x/47", "labels": [{"name": "ai-ready"}],
    }
    result_issue = {
        "number": 40, "title": "done", "state": "open",
        "url": "https://x/40", "labels": [{"name": "ai-pr-opened"}],
    }
    checkout, config, env, _, _ = _status_world(
        tmp_path,
        {"issues": [ready_issue, result_issue], "active": [active_issue],
         "issue_views": {"42": {
             "number": 42, "title": "Ship", "state": "open",
             "url": active_page,
             "labels": [{"name": "ai-in-progress"}],
         }}},
        capacity=1,
    )
    session = (
        checkout / ".worktrees" / "orbi-acme-shop-issue-42-86b57234"
        / ".pi-session"
    )
    session.mkdir(parents=True)
    (session / "s.jsonl").write_text(
        json.dumps({
            "type": "session", "id": "sess-1",
            "timestamp": "2026-12-16T06:20:00Z",
        }) + "\n"
        + json.dumps({
            "type": "message", "timestamp": "2026-12-16T06:20:00Z",
            "message": {"role": "assistant", "content": [
                {"type": "toolCall", "name": "edit",
                 "arguments": {"path": "src/x.py"}},
            ]},
        }) + "\n",
        encoding="utf-8",
    )
    text = _run_cli_status(config, env)
    assert text.returncode == 0, text.stderr
    lines = text.stdout.splitlines()
    ready_line = next(line for line in lines if line.startswith("  ready:"))
    result_line = next(line for line in lines if line.startswith("  result:"))
    active_line = next(line for line in lines if line.startswith("  active:"))
    as_json = _run_cli_status(config, env, "--json")
    assert as_json.returncode == 0, as_json.stderr
    doc = json.loads(as_json.stdout)
    assert set(doc) == {"version", "capacity", "slots", "repositories"}
    assert doc["version"] == 1
    assert set(doc["slots"][0]) == {"slot", "held", "pid", "repo", "issue"}
    repo = doc["repositories"][0]
    assert set(repo) == {
        "repo", "base", "active", "confirmed", "ready", "result",
    }
    assert set(repo["base"]) == {"branch", "sha"}
    assert set(repo["ready"]) == {"number", "title"}
    assert set(repo["result"]) == {"number", "title", "url"}
    assert repo["confirmed"] is None
    delivery = repo["active"][0]
    assert delivery["url"] == active_page
    assert "api.github.com" not in active_line
    assert active_page in active_line
    assert set(delivery) == {
        "number", "title", "url", "state", "labels", "observations",
    }
    observation = delivery["observations"][0]
    assert set(observation) == {
        "run_id", "session_id", "at", "kind", "target",
    }
    assert observation == {
        "run_id": "86b57234", "session_id": "sess-1",
        "at": "2026-12-16T06:20:00Z", "kind": "edit",
        "target": "src/x.py",
    }
    assert repo["ready"]["number"] == int(ready_line.split("#")[1].split()[0])
    assert repo["result"]["number"] == int(result_line.split("#")[1].split()[0])
    assert delivery["number"] == int(active_line.split("#")[1].split()[0])
    assert (
        "    observation: run=86b57234 session=sess-1 "
        "at=2026-12-16T06:20:00Z kind=edit target=src/x.py"
    ) in text.stdout
    assert ".pi-session" not in as_json.stdout
    assert str(session) not in as_json.stdout

    issue_scope = _run_cli_status(
        config, env, "--repo", "acme/shop", "--issue", "42", "--json",
    )
    assert issue_scope.returncode == 0, issue_scope.stderr
    scoped = json.loads(issue_scope.stdout)["repositories"][0]
    assert scoped["active"] == []
    assert set(scoped["confirmed"]) == {
        "number", "title", "url", "state", "labels", "observations",
    }
    assert scoped["confirmed"]["number"] == 42
    assert scoped["confirmed"]["url"] == active_page
    assert scoped["confirmed"]["observations"][0]["run_id"] == "86b57234"


def test_status_json_empty_queue_failed_read_and_follow_conflict(
    tmp_path, allow_external_commands,
):
    checkout, config, env, state_file, log_file = _status_world(
        tmp_path, {"issues": [], "active": []}, capacity=1,
    )
    empty = _run_cli_status(config, env, "--json")
    assert empty.returncode == 0, empty.stderr
    doc = json.loads(empty.stdout)
    assert doc["repositories"][0]["ready"] is None
    assert doc["repositories"][0]["result"] is None
    assert doc["repositories"][0]["active"] == []
    assert doc["repositories"][0]["confirmed"] is None

    state = json.loads(state_file.read_text(encoding="utf-8"))
    state["fail_contains"] = "label:ai-ready,ai-in-progress,"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    failed = _run_cli_status(config, env, "--json")
    assert failed.returncode != 0
    assert failed.stdout == ""
    assert "status_failed scope=acme/shop" in failed.stderr

    conflict = _run_cli_status(config, env, "--json", "--follow")
    assert conflict.returncode != 0
    assert conflict.stdout == ""
    assert "not allowed with argument" in conflict.stderr
    lines_before = log_file.read_text(encoding="utf-8").splitlines()
    assert lines_before  # the failed read above ran the fake gh
    state_file.write_text(
        json.dumps({"issues": [], "active": []}), encoding="utf-8",
    )
    conflict_again = _run_cli_status(config, env, "--json", "--follow")
    assert conflict_again.returncode != 0
    assert log_file.read_text(encoding="utf-8").splitlines() == lines_before

    bad_repo = _run_cli_status(
        config, env, "--json", "--repo", "other/repo",
    )
    assert bad_repo.returncode == 1
    assert bad_repo.stdout == ""
    assert "status_failed reason=unknown repository" in bad_repo.stderr
