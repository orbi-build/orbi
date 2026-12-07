"""A draft follows the repository instructions a delivery follows (Issue #2595).

The delivery session reads the target repository's `AGENTS.md` and
`CLAUDE.md` (Pi discovers both in the worktree) and receives the repository's
`context_files`
(`src/orbi/pi_session.py`). The drafting session runs elsewhere with
`--no-context-files`, so the engine hands it that same text from the draft
view of `origin/<base_branch>`. These tests assert it on the session input
the stubbed Pi recorded, in the first round and in a rewrite round.
"""
from __future__ import annotations

import dataclasses
import io
import json
from pathlib import Path

import pytest

import orbi.draft as draft
import orbi.draft_cli as draft_cli
from orbi.config import RunnerConfig

from tests.fakes import draft as draft_fakes

REPO = "acme/app"
MARKER = "MARKER-RULE: every acceptance item names a user-visible result."

OUTCOME = "## Outcome\n\nA user can tag a note."
ACCEPTANCE = "## Acceptance\n\n- Adding a tag makes the note findable."


def issue(title: str = "Tag a note") -> dict:
    return {"title": title, "body": f"{OUTCOME}\n\n{ACCEPTANCE}"}


@pytest.fixture
def config(tmp_path, monkeypatch) -> RunnerConfig:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    # The fixture checkout stands in for the fetched origin/<base> view.
    draft_fakes.stop_repo_view(monkeypatch)
    deploy = tmp_path / "deploy"
    rules = deploy / draft.FIDELITY_REL
    rules.parent.mkdir(parents=True)
    rules.write_text("Fidelity: remove what the person did not ask for.",
                     encoding="utf-8")
    return RunnerConfig(
        repo_dir=checkout, deploy_home=deploy, workspace_root=tmp_path,
        source_repos=(REPO,),
    )


@pytest.fixture
def sessions(monkeypatch):
    return draft_fakes.install_sessions(monkeypatch)


def run_round_cli(config, payload: dict, session_dir: Path):
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, session_dir=session_dir,
        stdin=io.StringIO(json.dumps(payload)),
        stdout=out, stderr=err,
    )
    return code, out.getvalue(), err.getvalue()


def test_the_target_agents_md_reaches_the_first_and_the_rewrite_round(
    config, sessions, monkeypatch, tmp_path,
):
    (Path(config.repo_dir) / "AGENTS.md").write_text(MARKER, encoding="utf-8")
    draft_fakes.judge_sequence(monkeypatch, [
        (False, ("single_outcome",)),
        (True, ()),
    ])
    sessions.queue_draft(issue("One big thing"))
    sessions.queue_draft(issue("Tag a note"))

    code, out, err = run_round_cli(
        config, {"message": "everything"}, tmp_path / "session",
    )

    assert code == 0, err
    assert json.loads(out)["check"] == "passed"
    # Exactly two drafting sessions: the first draft and its ONE rewrite.
    assert len(sessions.calls) == 2
    for call in sessions.calls:
        assert MARKER in call.context


def test_the_target_claude_md_reaches_the_first_and_the_rewrite_round(
    config, sessions, monkeypatch, tmp_path,
):
    """A repository set up with Claude Code carries its rules in CLAUDE.md."""
    (Path(config.repo_dir) / "CLAUDE.md").write_text(MARKER, encoding="utf-8")
    draft_fakes.judge_sequence(monkeypatch, [
        (False, ("single_outcome",)),
        (True, ()),
    ])
    sessions.queue_draft(issue("One big thing"))
    sessions.queue_draft(issue("Tag a note"))

    code, out, err = run_round_cli(
        config, {"message": "everything"}, tmp_path / "session",
    )

    assert code == 0, err
    assert len(sessions.calls) == 2
    for call in sessions.calls:
        assert MARKER in call.context
        assert "--- CLAUDE.md ---" in call.context


def test_both_agents_md_and_claude_md_reach_the_draft(
    config, sessions, monkeypatch, tmp_path,
):
    agents_marker = "AGENTS-RULE: name the user-visible result."
    claude_marker = "CLAUDE-RULE: remove what the person did not ask for."
    (Path(config.repo_dir) / "AGENTS.md").write_text(
        agents_marker, encoding="utf-8",
    )
    (Path(config.repo_dir) / "CLAUDE.md").write_text(
        claude_marker, encoding="utf-8",
    )
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(issue())

    code, out, err = run_round_cli(
        config, {"message": "notes need tags"}, tmp_path / "session",
    )

    assert code == 0, err
    context = sessions.calls[0].context
    assert agents_marker in context
    assert claude_marker in context


def test_a_deployment_config_context_file_reaches_the_draft(
    config, sessions, monkeypatch, tmp_path,
):
    extra = tmp_path / "operator-rules.md"
    extra.write_text(MARKER, encoding="utf-8")
    config = dataclasses.replace(config, context_files=(extra,))
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(issue())

    code, out, err = run_round_cli(
        config, {"message": "notes need tags"}, tmp_path / "session",
    )

    assert code == 0, err
    assert MARKER in sessions.calls[0].context
    assert "operator-rules.md" in sessions.calls[0].context


def test_a_repository_context_file_from_orbitoml_reaches_the_draft(
    config, sessions, monkeypatch, tmp_path,
):
    checkout = Path(config.repo_dir)
    (checkout / ".github").mkdir()
    (checkout / ".github" / "orbi.toml").write_text(
        'context_files = ["CONTRIBUTING.md"]\n', encoding="utf-8",
    )
    (checkout / "CONTRIBUTING.md").write_text(MARKER, encoding="utf-8")
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(issue())

    code, out, err = run_round_cli(
        config, {"message": "notes need tags"}, tmp_path / "session",
    )

    assert code == 0, err
    assert MARKER in sessions.calls[0].context


def test_a_resolved_repository_context_files_list_is_honored(
    config, sessions, monkeypatch, tmp_path,
):
    checkout = Path(config.repo_dir)
    (checkout / "CONTRIBUTING.md").write_text(MARKER, encoding="utf-8")
    config = dataclasses.replace(
        config, repo_context_files=("CONTRIBUTING.md",),
    )
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(issue())

    code, out, err = run_round_cli(
        config, {"message": "notes need tags"}, tmp_path / "session",
    )

    assert code == 0, err
    assert MARKER in sessions.calls[0].context


def test_an_orbitoml_without_context_files_adds_nothing(
    config, sessions, monkeypatch, tmp_path,
):
    (Path(config.repo_dir) / ".github").mkdir()
    (Path(config.repo_dir) / ".github" / "orbi.toml").write_text(
        'message_language = "en"\n', encoding="utf-8",
    )
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(issue())

    code, out, err = run_round_cli(
        config, {"message": "notes need tags"}, tmp_path / "session",
    )

    assert code == 0, err
    assert sessions.calls[0].context == draft.render_context(
        {"message": "notes need tags"}, repo_dir=Path(config.repo_dir),
    )


def test_a_context_file_listed_twice_is_handed_over_once(
    config, sessions, monkeypatch, tmp_path,
):
    checkout = Path(config.repo_dir)
    (checkout / "AGENTS.md").write_text(MARKER, encoding="utf-8")
    config = dataclasses.replace(
        config, context_files=(checkout / "AGENTS.md",),
    )
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(issue())

    code, out, err = run_round_cli(
        config, {"message": "notes need tags"}, tmp_path / "session",
    )

    assert code == 0, err
    assert sessions.calls[0].context.count(MARKER) == 1


def test_a_missing_deployment_context_file_is_skipped(
    config, sessions, monkeypatch, tmp_path,
):
    config = dataclasses.replace(
        config, context_files=(tmp_path / "missing-rules.md",),
    )
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(issue())

    code, out, err = run_round_cli(
        config, {"message": "notes need tags"}, tmp_path / "session",
    )

    assert code == 0, err
    assert sessions.calls[0].context == draft.render_context(
        {"message": "notes need tags"}, repo_dir=Path(config.repo_dir),
    )


def test_a_deployment_context_file_inside_the_checkout_is_read_from_the_view(
    config, sessions, monkeypatch, tmp_path,
):
    """The path is repository content, so the draft view's copy is the text."""
    checkout = Path(config.repo_dir)
    (checkout / "RULES.md").write_text("STALE-CHECKOUT-COPY", encoding="utf-8")
    config = dataclasses.replace(
        config, context_files=(checkout / "RULES.md",),
    )
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(issue())
    # The view is the freshly fetched base, not the checkout at that path.
    base = tmp_path / "base"
    base.mkdir()
    (base / "RULES.md").write_text(MARKER, encoding="utf-8")
    draft_fakes.use_view(monkeypatch, base)

    code, out, err = run_round_cli(
        config, {"message": "notes need tags"}, tmp_path / "session",
    )

    assert code == 0, err
    context = sessions.calls[0].context
    assert MARKER in context
    assert "STALE-CHECKOUT-COPY" not in context


def test_a_repository_without_agents_md_drafts_exactly_as_before(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(issue())
    payload = {"message": "notes need tags"}

    code, out, err = run_round_cli(
        config, payload, tmp_path / "session",
    )

    assert code == 0, err
    # No new section, byte for byte the pre-#2595 context.
    assert sessions.calls[0].context == draft.render_context(
        payload, repo_dir=Path(config.repo_dir),
    )


def test_the_orbi_checkouts_own_agents_md_is_not_handed_to_the_session(
    config, sessions, monkeypatch, tmp_path,
):
    (tmp_path / "AGENTS.md").write_text(
        "ORBI-OWN-RULE: never hand this to a draft.", encoding="utf-8",
    )
    (tmp_path / "session").mkdir()
    (tmp_path / "session" / "AGENTS.md").write_text(
        "ORBI-OWN-RULE: never hand this to a draft.", encoding="utf-8",
    )
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(issue())

    code, out, err = run_round_cli(
        config, {"message": "notes need tags"}, tmp_path / "session",
    )

    assert code == 0, err
    assert "ORBI-OWN-RULE" not in sessions.calls[0].context


def test_the_orbi_checkouts_own_claude_md_is_not_handed_to_the_session(
    config, sessions, monkeypatch, tmp_path,
):
    (tmp_path / "CLAUDE.md").write_text(
        "ORBI-OWN-RULE: never hand this to a draft.", encoding="utf-8",
    )
    (tmp_path / "session").mkdir()
    (tmp_path / "session" / "CLAUDE.md").write_text(
        "ORBI-OWN-RULE: never hand this to a draft.", encoding="utf-8",
    )
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(issue())

    code, out, err = run_round_cli(
        config, {"message": "notes need tags"}, tmp_path / "session",
    )

    assert code == 0, err
    assert "ORBI-OWN-RULE" not in sessions.calls[0].context
