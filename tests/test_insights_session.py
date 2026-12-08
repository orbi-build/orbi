"""The ticket-agent optional role/session boundary (Issue #2603)."""
from __future__ import annotations

from pathlib import Path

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
