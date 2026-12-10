"""The ticket-agent optional role/session boundary (Issue #2603)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from fakes.bootstrap_pi import make_fake_pi, startup_records, stub_pi_command
from fakes.github import install_empty_issue_comments
from fakes.insights import install_stream_pi
from orbi import config as config_domain
from orbi import pi_session
from orbi.insights_judge import INSIGHTS_EXTENSION


def test_run_ticket_agent_uses_the_review_role_and_keeps_its_session(
        monkeypatch, tmp_path):
    install_empty_issue_comments(monkeypatch)
    calls = []
    install_stream_pi(
        monkeypatch,
        lambda command, **kwargs: calls.append((command, kwargs)) or "ok",
    )
    config = config_domain.RunnerConfig(
        repo_dir=tmp_path, run_id="a1b2c3d4", skills=(),
        pi_model="implement-model", review_pi_model="review-model",
    )
    session = tmp_path / "kept-session"

    result = pi_session.run_ticket_agent(
        {"number": 7, "title": "Ticket", "body": "Body"},
        config, "owner/repo",
        role="review", session_dir=session,
        system_prompt="prompt", context="context", timeout=600,
        extension=str(INSIGHTS_EXTENSION),
        env={"ORBI_INSIGHTS_OUT": str(session / "verdict.json")},
    )

    assert result == "ok"
    command, kwargs = calls[0]
    assert kwargs["role"] == "review"
    assert command[command.index("--session-dir") + 1] == str(session)
    assert command[command.index("--model") + 1] == "review-model"
    assert "--no-builtin-tools" in command
    assert command[command.index("--extension") + 1] == str(INSIGHTS_EXTENSION)
    assert (session / "system-prompt.md").is_file()
    assert (session / "task-context.md").read_text().startswith("context")


def test_run_ticket_agent_watches_the_session_dir_pi_writes_to(
        monkeypatch, tmp_path, caplog):
    """Issue #2653: an insights session is watched where Pi writes.

    `run_ticket_agent` moves `--session-dir` to the caller's directory
    while cwd stays the transient ticket dir. The watcher must follow the
    directory Pi was given: polling `<cwd>/.pi-session` reported every
    answered session as `startup_failed reason=session_not_created`.
    """
    install_empty_issue_comments(monkeypatch)
    session = tmp_path / "kept-session"
    command = make_fake_pi(
        tmp_path, session_dir=session, session_records=startup_records(),
        stdout="ok", sleep=0.2,
    )
    stub_pi_command(monkeypatch, command)
    config = config_domain.RunnerConfig(
        repo_dir=tmp_path, run_id="a1b2c3d4", skills=(),
    )

    with caplog.at_level("INFO"):
        result = pi_session.run_ticket_agent(
            {"number": 7, "title": "Ticket", "body": "Body"},
            config, "owner/repo", session_dir=session,
        )

    assert result == "ok"
    lines = caplog.text.splitlines()
    assert any(" session_created " in line for line in lines)
    assert any(" first_response_received " in line for line in lines)
    assert " startup_failed " not in caplog.text


def test_run_ticket_agent_reports_a_session_that_never_wrote_its_file(
        monkeypatch, tmp_path, caplog):
    """Issue #2653: the real failure stays visible — a Pi that exits
    without writing any session file into the given `session_dir`
    still logs `startup_failed reason=session_not_created`."""
    install_empty_issue_comments(monkeypatch)
    session = tmp_path / "kept-session"
    command = make_fake_pi(
        tmp_path, session_dir=session, session_records=[],
        stderr="boom", exit_code=3,
    )
    stub_pi_command(monkeypatch, command)
    config = config_domain.RunnerConfig(
        repo_dir=tmp_path, run_id="a1b2c3d4", skills=(),
    )

    with caplog.at_level("INFO"):
        with pytest.raises(subprocess.CalledProcessError):
            pi_session.run_ticket_agent(
                {"number": 7, "title": "Ticket", "body": "Body"},
                config, "owner/repo", session_dir=session,
            )

    lines = [line for line in caplog.text.splitlines()
             if " startup_failed " in line]
    assert len(lines) == 1
    assert "reason=session_not_created" in lines[0]
