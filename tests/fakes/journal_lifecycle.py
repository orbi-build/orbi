"""Production emission scaffolding for the lifecycle journal field test (Issue #2684).

Lives under tests/fakes/ so its internal seam patches stay outside the test
corpus patch ratchet; the test drives the real emitters and only reads the
resulting journal lines.
"""
import json
from pathlib import Path
from unittest.mock import Mock

import orbi.claim as claim
import orbi.failure_report as failure_report
import orbi.github as github
import orbi.pi_session as pi_session
import orbi.release_run as release_run
import orbi.runner as runner
from orbi import config as config_domain, journal
from tests.fakes.bootstrap_release import (
    RELEASE_DECLARATION_BODY,
    make_release_process_env,
)
from seam import seam

_REAL_SET_RUN_ID = journal.set_run_id


def patch_claim_blockers(monkeypatch) -> None:
    monkeypatch.setattr(github, "open_blocker_numbers", lambda issue: [])


def _gh_api(command, posted):
    if "--method" not in command:
        return json.dumps([])
    method = command[command.index("--method") + 1]
    if method == "POST":
        body = command[command.index("--field") + 1]
        posted.append(body[len("body="):])
        return json.dumps({
            "id": 77, "body": body[len("body="):],
            "url": "https://example.invalid/77",
        })
    return ""


def process_delivery(monkeypatch, tmp_path, *, pr_url):
    """Run `runner.process_issue` through a delivery closeout.

    `pr_url` is a URL for the PR-opened delivery shape, None for the
    closed-Issue delivery shape.
    """
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    monkeypatch.setattr(
        seam, "freeze_base", lambda repo_dir, base_branch: "abc123def456",
    )
    monkeypatch.setattr(seam, "new_run_id", lambda: "a1b2c3d4")
    monkeypatch.setattr(
        seam, "create_worktree", lambda *args, **kwargs: tmp_path / "wt",
    )
    monkeypatch.setattr(pi_session, "run_pi", lambda *args, **kwargs: "done")
    monkeypatch.setattr(runner, "deliver_pr", lambda *args, **kwargs: pr_url)
    monkeypatch.setattr(seam, "comment_issue", lambda *args, **kwargs: None)
    posted: list[str] = []

    def fake_run(command, **kwargs):
        if command[:2] == ["gh", "api"]:
            return _gh_api(command, posted)
        if command[:3] == ["gh", "issue", "view"]:
            return json.dumps({"labels": [{"name": "ai-ready"}]})
        return "0123456789abcdef0123456789abcdef01234567"

    monkeypatch.setattr(seam, "run_command", fake_run)
    return runner.process_issue(
        {"number": 4, "title": "Fix", "body": "Body"},
        config_domain.RunnerConfig(
            repo_dir=tmp_path, prompt=tmp_path / "prompt.md",
            base_branch="main",
        ),
        "owner.invalid/repo-backlog",
    )


def process_ticket_only(monkeypatch):
    """Run `runner.process_ticket_only` to its `run_end` line."""
    issue = {
        "number": 99, "title": "Launch thread", "body": "Write copy",
        "labels": [{"name": "ai-content-only"}],
    }
    monkeypatch.setattr(seam, "new_run_id", lambda: "a1b2c3d4")
    monkeypatch.setattr(seam, "edit_issue", lambda *args, **kwargs: None)
    monkeypatch.setattr(seam, "comment_issue", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        pi_session, "run_ticket_agent", lambda *args, **kwargs: "content",
    )
    monkeypatch.setattr(runner, "ProgressPublisher", Mock())
    monkeypatch.setattr(seam, "issue_labels", lambda *args, **kwargs: [])
    monkeypatch.setattr(seam, "set_issue_labels", lambda *args, **kwargs: None)
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: "")
    monkeypatch.setattr(seam, "safe_publish", lambda **kwargs: None)
    return runner.process_ticket_only(
        issue, config_domain.RunnerConfig(repo_dir=Path("/repo")), "o/r",
    )


def process_ops_delivery(monkeypatch, tmp_path):
    """Run `runner.process_issue` through the ops-only delivery closeout."""
    issue = {
        "number": 99, "title": "Merge the beta PR and verify deploy",
        "body": "Merge PR #7 into main, then verify the deployment.",
        "labels": [{"name": "ai-ready"}, {"name": "ai-ops-only"}],
    }
    monkeypatch.setattr(claim, "is_release", lambda i: False)
    monkeypatch.setattr(seam, "new_run_id", lambda: "a1b2c3d4")
    monkeypatch.setattr(seam, "has_in_progress_label", lambda n, r: False)
    monkeypatch.setattr(seam, "freeze_base", lambda r, b: "abc123")
    monkeypatch.setattr(seam, "edit_issue", Mock())
    monkeypatch.setattr(seam, "set_active_run", Mock())
    worktree = tmp_path / "wt"
    worktree.mkdir()
    monkeypatch.setattr(seam, "create_worktree", lambda *a, **k: worktree)
    monkeypatch.setattr(seam, "comment_issue", Mock())
    monkeypatch.setattr(runner, "ProgressPublisher", Mock())
    monkeypatch.setattr(
        failure_report, "activity_snapshot", lambda p: None,
    )
    monkeypatch.setattr(seam, "safe_publish", lambda **k: None)
    monkeypatch.setattr(pi_session, "run_pi", lambda *a, **k: None)
    monkeypatch.setattr(runner.runner_health, "record_run_attempt", Mock())
    monkeypatch.setattr(runner.runner_health, "record_pickup", Mock())

    def fake_run(command, **kwargs):
        if command[0:3] == ["gh", "issue", "view"] and command[-1] == "labels":
            return json.dumps({"labels": issue["labels"]})
        if command[:2] == ["git", "rev-parse"]:
            return command[2] if command[2].endswith("^{tree}") else "abc123"
        if command[:2] == ["git", "status"]:
            return ""
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run)
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "prompt.md").write_text("dev", encoding="utf-8")
    (prompts / "prompt_ops.md").write_text("ops", encoding="utf-8")
    return runner.process_issue(
        issue,
        config_domain.RunnerConfig(
            base_branch="main", repo_dir=tmp_path,
            prompt=prompts / "prompt.md",
        ),
        "o/r",
    )


def process_release(monkeypatch):
    """Run `release_run.process_release` with the bound run-id prefix real."""
    state = make_release_process_env(monkeypatch)
    # The release env replaces set_run_id to record ids only; restore the real
    # binding so the emitted line carries the documented `[run_id]` prefix.
    monkeypatch.setattr(seam, "set_run_id", _REAL_SET_RUN_ID)
    issue = {
        "number": 99, "title": "Release v0.3.0",
        "body": RELEASE_DECLARATION_BODY,
        "labels": [{"name": "ai-ready"}, {"name": "ai-release"}],
    }
    url = release_run.process_release(
        issue,
        config_domain.RunnerConfig(repo_dir=Path("/r"), base_branch="main"),
        "o/r",
    )
    return state, url
