"""One launcher for every model session (Issue #2391).

Every Pi session -- implement, review, ticket-only, draft, fidelity, suggest
and suggest-understanding -- starts through pi_session.launch_pi_session:
the per-run agent directory, the extension environment, the
provider_config_loaded journal line and the watch options are set there
once. A starter that assembled them itself left a model-start failure with no
provider record in the journal (the confirmed defect: draft and suggest wrote
none).

The stream_pi fake lives in tests/fakes/ (the patch ratchet excludes it,
Issue #789): the observable evidence here is the recorded argv, the Pi child
environment and the journal line.
"""
from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest

import orbi.draft as draft
import orbi.pi_session as pi_session
import orbi.suggest as suggest
from orbi import config as config_domain
from orbi.delivery_scene import RunContext
from tests.fakes import draft as draft_fakes
from tests.fakes.bootstrap_preflight import GROQ_PROVIDERS, _user_agent_dir
from tests.fakes.github import install_empty_issue_comments

REPO = "owner.invalid/repo"
EXTENSION_ENV = "ORBI_FIXTURE_TOKEN"
EXTENSION_TOKEN = "fixture-secret"
PACKAGE_DIR = Path(__file__).resolve().parent.parent / "src" / "orbi"


def _config(tmp_path: Path) -> config_domain.RunnerConfig:
    """The ONE config every starter gets: a provider file and an extension."""
    prompt = tmp_path / "prompt.md"
    prompt.write_text("SYSTEM", encoding="utf-8")
    prompt_review = tmp_path / "prompt_review.md"
    prompt_review.write_text("REVIEW", encoding="utf-8")
    return config_domain.RunnerConfig(
        prompt=prompt, prompt_review=prompt_review,
        repo_dir=tmp_path / "checkout", deploy_home=tmp_path,
        source_repos=(REPO,), workspace_root=tmp_path,
        context_files=(), skills=(), base_branch="main",
        base_sha="abc123def456", run_id="83b0295c",
        pi_provider="groq", pi_model="qwen/qwen3.8-27b",
        pi_providers_data=GROQ_PROVIDERS,
        pi_extensions=(
            {"source": "npm:fixture@1.2.3", "enabled": True,
             "env": {EXTENSION_ENV: EXTENSION_TOKEN}},
        ),
    )


def _implement(tmp_path: Path, config: config_domain.RunnerConfig) -> None:
    issue = {"number": 41, "title": "t", "body": "b"}
    pi_session.run_pi(
        issue,
        RunContext(run_id=config.run_id, issue=41, branch="b",
                   worktree=tmp_path, source_repo=REPO),
        config,
    )


def _review(tmp_path: Path, config: config_domain.RunnerConfig) -> None:
    pi_session.run_review(
        RunContext(run_id=config.run_id, issue=41, branch="b",
                   worktree=tmp_path, source_repo=REPO),
        {"number": 7, "url": "https://x/pull/7", "base_oid": "b1",
         "head_oid": "h1", "head_ref": "h"},
        config, 1,
    )


def _ticket(tmp_path: Path, config: config_domain.RunnerConfig) -> None:
    pi_session.run_ticket_agent(
        {"number": 99, "title": "Thread", "body": "Write copy"}, config, REPO,
    )


def _draft(tmp_path: Path, config: config_domain.RunnerConfig) -> None:
    draft.run_draft_session(
        config, REPO, session_root=tmp_path / "draft",
        system_prompt="prompt", context="context", run_id=config.run_id,
        out_path=tmp_path / "draft" / "answer.json",
    )


def _fidelity(tmp_path: Path, config: config_domain.RunnerConfig) -> None:
    draft.run_fidelity_session(
        config, REPO, session_root=tmp_path / "fidelity",
        system_prompt="rules", context="{}", run_id=config.run_id,
    )


def _suggest(tmp_path: Path, config: config_domain.RunnerConfig) -> None:
    run_dir = tmp_path / "suggest"
    run_dir.mkdir(parents=True, exist_ok=True)
    context_path = run_dir / "context.json"
    context_path.write_text('{"repo": "owner.invalid/repo"}', encoding="utf-8")
    suggest._run_session(
        config, REPO, config.run_id, run_dir, context_path, tmp_path,
    )


def _understanding(tmp_path: Path, config: config_domain.RunnerConfig) -> None:
    run_dir = tmp_path / "understand"
    run_dir.mkdir(parents=True, exist_ok=True)
    suggest._run_understanding(
        config, REPO, config.run_id, run_dir, tmp_path,
    )


# starter -> (call, role, the issue number its provider line names,
#             whether the session loads the CONFIGURED extensions)
STARTERS = {
    "implement": (_implement, "implement", 41, True),
    "review": (_review, "review", 41, True),
    "ticket": (_ticket, "ticket", 99, True),
    # The draft session loads only the engine's own draft extension
    # (--extension, no configured one), like the fidelity pass and the
    # understanding session, which disable extensions outright.
    "draft": (_draft, "suggest", 0, False),
    "fidelity": (_fidelity, "ticket", 0, False),
    "suggest": (_suggest, "suggest", 0, True),
    "suggest_understanding": (_understanding, "suggest", 0, False),
}


@pytest.mark.parametrize("starter", sorted(STARTERS))
def test_every_session_starter_launches_through_the_launcher(
    starter, monkeypatch, tmp_path, caplog,
):
    """Issue #2391 acceptance 1: one launcher, one provider line each."""
    home = tmp_path / "home"
    _user_agent_dir(home, auth=False, settings=False)
    monkeypatch.setenv("HOME", str(home))
    install_empty_issue_comments(monkeypatch)
    calls = draft_fakes.stub_stream_pi(monkeypatch)
    config = _config(tmp_path)
    call, role, issue_number, extensions = STARTERS[starter]

    with caplog.at_level(logging.INFO):
        call(tmp_path, config)

    recorded = [line for line in caplog.text.splitlines()
                if " provider_config_loaded " in line]
    assert len(recorded) == 1, recorded
    line = recorded[0]
    assert f"role={role}" in line
    assert f"issue={REPO}#{issue_number}" in line
    assert "provider=groq" in line
    assert "model=qwen/qwen3.8-27b" in line

    assert len(calls) == 1
    pi_env = calls[0]["pi_env"]
    # The launcher materializes the per-run agent dir for the session root
    # and hands it to the Pi child through the environment only.
    assert pi_env["PI_CODING_AGENT_DIR"] == str(
        calls[0]["cwd"] / ".orbi" / "pi-agent"
    )
    # The extension environment reaches the sessions whose command loads
    # the configured extension, and only those: a session that disables
    # extensions or loads only the engine's own one gets none of it.
    assert ("npm:fixture@1.2.3" in calls[0]["command"]) is extensions
    assert (pi_env.get(EXTENSION_ENV) == EXTENSION_TOKEN) is extensions
    # The provider config never rides on the journaled command.
    assert EXTENSION_TOKEN not in " ".join(calls[0]["log_command"])
    assert str(pi_env["PI_CODING_AGENT_DIR"]) not in " ".join(
        calls[0]["log_command"]
    )


def test_the_launcher_hands_the_command_through_unchanged(monkeypatch, tmp_path):
    """Issue #2391 acceptance 1: the attachment arguments stay in the argv.

    The launcher owns the session environment, never the command: the argv a
    starter built (its prompt, its tool boundary and the attached files'
    arguments) reaches stream_pi exactly as it was built.
    """
    home = tmp_path / "home"
    _user_agent_dir(home, auth=False, settings=False)
    monkeypatch.setenv("HOME", str(home))
    calls = draft_fakes.stub_stream_pi(monkeypatch)
    config = _config(tmp_path)
    command = ["pi", "--tools", "read", "@ctx", str(tmp_path / "image.png")]
    pi_session.launch_pi_session(
        command, config=config, cwd=tmp_path,
        ctx=RunContext(run_id=config.run_id, issue=0, branch="",
                       worktree=tmp_path, source_repo=REPO),
        agent_root=tmp_path, role="suggest", extensions=True, started=0.0,
        log_command=["pi", "--print"],
    )
    assert calls[0]["command"] is command


def _calls_of(tree: ast.Module, name: str) -> list[str]:
    """Every function in tree that calls the module-level name."""
    owners: list[str] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node: ast.Call) -> None:
            if isinstance(node.func, ast.Name) and node.func.id == name:
                owners.append(self.stack[-1] if self.stack else "<module>")
            self.generic_visit(node)

    Visitor().visit(tree)
    return owners


def test_only_the_launcher_calls_stream_pi_and_prepare_pi_agent_dir():
    """Issue #2391 acceptance 2: no starter assembles the launch itself."""
    offenders: list[str] = []
    for path in sorted(PACKAGE_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if path.name == "pi_process.py":
            # stream_pi is DEFINED there (the process seam itself).
            continue
        for name in ("stream_pi", "prepare_pi_agent_dir"):
            offenders.extend(
                f"{path.name}: {name} called from {owner}"
                for owner in _calls_of(tree, name)
                if owner != "launch_pi_session"
            )
    assert offenders == []
