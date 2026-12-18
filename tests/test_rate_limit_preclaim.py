"""Issue #2717: a primary rate-limit refusal from a pre-claim sweep ends the tick.

Issue #2482 made the read itself stop retrying and raise `GitHubRateLimited`,
but the enclosing pre-claim sweep catches treated it like an ordinary bypass
failure and started more reads in the same tick. These tests drive the real
claim entry point and the real tick boundary over the in-memory GitHub fake.
"""
from __future__ import annotations

import json
import logging
import subprocess

import pytest

from orbi import claim, gh_rate_limit, ticket_command, tick_reads
from orbi import runner
from orbi.resume_scan import ResumeHooks
from tests.fakes.github import (
    FakeGh, command_is, install_absent_repo_policy, install_run_command,
)
from tests.fakes.rate_limit import bind_preclaim_sweep_rate_limit

REPO = "acme/app"
RESET = 1900000000


def _hooks() -> ResumeHooks:
    noop = lambda *args, **kwargs: None  # noqa: E731
    return ResumeHooks(
        resume_scene=noop,
        route_external_pr_ticket=lambda *args, **kwargs: False,
        block_scene_failure=noop,
        recover_missing_pr_scene=noop,
        has_recoverable_pr_scene=lambda *args, **kwargs: False,
        comment_pr=noop,
    )


def _primary_limit(command: list[str]):
    return subprocess.CalledProcessError(
        1, command,
        stderr="GraphQL: API rate limit already exceeded for user ID 1.",
    )


def _refusing_run(gh: FakeGh, refused: list, reset_calls: list):
    """Refuse every list read, except GitHub's exempt reset lookup."""
    def run(command, **kwargs):
        if command_is(command, "gh", "api", "rate_limit"):
            reset_calls.append(list(command))
            return json.dumps({"resources": {
                "core": {"reset": RESET},
                "graphql": {"reset": RESET},
            }})
        if (
            command_is(command, "gh", "issue", "list")
            or command_is(command, "gh", "pr", "list")
        ):
            refused.append(list(command))
            raise _primary_limit(command)
        return gh(command, **kwargs)
    return run


def test_one_primary_limit_refusal_stops_the_tick_without_more_reads(
    monkeypatch, tmp_path, caplog,
):
    """The offline reproduction: one refused list read, then the dedicated
    exception reaches the tick boundary; the reset lookup stays intact and
    the next healthy tick picks the ready Issue."""
    gh = FakeGh(REPO)
    gh.add_issue(1, title="Ready work", body="Do the work.", labels=("ai-ready",))
    refused: list = []
    reset_calls: list = []
    install_run_command(monkeypatch, _refusing_run(gh, refused, reset_calls))

    tick_reads.begin()
    try:
        with caplog.at_level(logging.WARNING):
            with pytest.raises(gh_rate_limit.GitHubRateLimited) as caught:
                claim.pick_next_delivery(
                    [REPO], tmp_path / "slots", 1, config=None,
                    hooks=_hooks(),
                )
    finally:
        tick_reads.end()

    assert len(refused) == 1, refused
    assert reset_calls == [["gh", "api", "rate_limit"]]
    assert caught.value.reset == RESET
    assert gh.issues[1]["labels"] == ["ai-ready"]
    assert gh.issues[1]["comments"] == []
    assert gh.prs == {}

    # The next ordinary tick proceeds when the read succeeds.
    install_run_command(monkeypatch, gh)
    tick_reads.begin()
    try:
        selected = claim.pick_next_delivery(
            [REPO], tmp_path / "slots", 1, config=None, hooks=_hooks(),
        )
    finally:
        tick_reads.end()
    assert selected is not None
    repo, issue, scene = selected
    assert (repo, issue["number"], scene) == (REPO, 1, None)


@pytest.mark.parametrize("sweep", [
    "epic", "milestone", "orphan", "check_permission", "base_ci", "stopped",
])
def test_a_primary_limit_from_every_preclaim_sweep_reaches_the_boundary(
    monkeypatch, tmp_path, sweep,
):
    """Every pre-claim bypass lets the dedicated failure through instead of
    logging it and starting the next sweep's reads."""
    from tests.fakes.github import install_fake_gh_repositories

    install_fake_gh_repositories(monkeypatch, REPO)
    bind_preclaim_sweep_rate_limit(monkeypatch, sweep)
    with pytest.raises(gh_rate_limit.GitHubRateLimited):
        claim.pick_next_delivery(
            [REPO], tmp_path / "slots", 1, config=None, hooks=_hooks(),
        )


def test_main_ends_cleanly_on_a_preclaim_primary_limit_without_any_side_effect(
    monkeypatch, tmp_path, caplog,
):
    """The real tick boundary returns 0: no claim, label change, failure
    comment or model session starts after the refusal."""
    gh = FakeGh(REPO)
    gh.add_issue(1, title="Ready work", body="Do the work.", labels=("ai-ready",))
    refused: list = []
    reset_calls: list = []
    install_run_command(monkeypatch, _refusing_run(gh, refused, reset_calls))
    install_absent_repo_policy(monkeypatch)
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    for name in ("prompt.md", "prompt_review.md"):
        (prompts / name).write_text("prompt", encoding="utf-8")
    config = tmp_path / "orbi.toml"
    config.write_text(
        f'source_repos = ["{REPO}"]\nrepo_dir = "{tmp_path}"\n',
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING):
        assert runner.main(["--config", str(config)]) == 0

    assert len(refused) == 1, refused
    assert gh.issues[1]["labels"] == ["ai-ready"]
    assert gh.issues[1]["comments"] == []
    assert not (tmp_path / ".worktrees").exists()
    assert "github_rate_limited" in caplog.text


def test_a_command_step_primary_limit_is_not_a_failure_receipt():
    """Issue #2717: a stopped-ticket command step's rate-limited read must
    reach the tick boundary instead of becoming a failed-step comment."""
    def action():
        raise gh_rate_limit.GitHubRateLimited(
            1, ["gh", "pr", "view"], status=403,
            ratelimit_remaining=0, reset=RESET,
        )

    with pytest.raises(gh_rate_limit.GitHubRateLimited):
        ticket_command.run_step("read the pull request", action)
