"""One resolver for a repository's effective dispatch label and Milestone.

Issue #2396: a source repository's effective `dispatch_label` and
`active_milestone` are resolved by ONE function
(`orbi.effective_config.resolve_repo_context`) that every reader calls:

- `active_milestone`: the repository's `.github/orbi.toml` value when it
  declares one, the host `orbi.toml` value otherwise;
- `dispatch_label`: repository-only (`docs/configuration.mdx:67`) — the
  repository's value, else the `queue` role in `labels.toml`.

The defect this pins: each reader derived the pair itself, so the claim
scan, the idle diagnostics, runner health, `orbi draft`, `orbi suggest` and
the terminal ticket command could disagree about the label and the
Milestone they act on.

Every case below drives a REAL `orbi.toml` through `load_config`: the host
config carries `active_milestone` (a host key) and never `dispatch_label`
(a repository-only key), so no test can depend on a value the loader does
not read.
"""
from __future__ import annotations

import argparse
import logging

import pytest

import orbi.claim as claim
import orbi.cli_ticket_command as cli_ticket_command
import orbi.draft as draft
import orbi.effective_config as effective_config
import orbi.runner as runner
import orbi.runner_health as runner_health
import orbi.suggest as suggest
from orbi import config as config_domain
from orbi import delivery_labels
from conftest import git
from tests.fakes import suggest as suggest_fakes
from tests.fakes.github import FakeGh, command_is, install_run_command
from tests.test_cli_ticket_commands import (
    ISSUE, paused, triage_issues, world,
)


# The `queue` role in the shipped `labels.toml`: the label a repository with
# NO policy file is claimed on.
QUEUE_LABEL = delivery_labels.queue_label()
HOST_MILESTONE = "v1.0.0"
REPO_LABEL = "repo-ready"
REPO_MILESTONE = "v2.0.0"
REPO = "owner/repo"
REPO_POLICY = (
    f'dispatch_label = "{REPO_LABEL}"\n'
    f'active_milestone = "{REPO_MILESTONE}"\n'
)

# Every reader is asked the same two questions: which repository policy file
# answers it (none = the host Milestone and the queue role), and which
# (label, Milestone) it must act on.
CASES = [
    pytest.param(None, QUEUE_LABEL, HOST_MILESTONE,
                 id="no-repository-policy"),
    pytest.param(REPO_POLICY, REPO_LABEL, REPO_MILESTONE,
                 id="repository-policy"),
]


def _host_config(
    tmp_path, *, repo: str = REPO, repo_dir=None, extra: str = "",
) -> config_domain.RunnerConfig:
    """The host configuration, built by the ONE real constructor.

    The file carries the host key of the pair (`active_milestone`) and never
    `dispatch_label`, which is repository-only (`docs/configuration.mdx:67`);
    a hand-built `RunnerConfig(dispatch_label=...)` could always hold a value
    no `orbi.toml` produces, and that shape hides exactly the derivation this
    Issue removes.
    """
    deploy_home = tmp_path / "deploy"
    target = repo_dir if repo_dir is not None else tmp_path / "target"
    path = tmp_path / "orbi.toml"
    path.write_text(
        f'source_repos = ["{repo}"]\n'
        f'repo_dir = "{target}"\n'
        f'deploy_home = "{deploy_home}"\n'
        f'active_milestone = "{HOST_MILESTONE}"\n'
        + extra,
        encoding="utf-8",
    )
    return config_domain.load_config(path)


def _suggest_answer(command, **kwargs):
    """The suggest session's answer: one empty Suggestions document."""
    return '{"suggestions": []}'


def _policy_world(monkeypatch, tmp_path, policy_text, *, repo: str = REPO):
    """One repository (its policy file, or none) behind the one gh seam."""
    fake = FakeGh(repo)
    if policy_text is not None:
        fake.set_repo_config(policy_text)
    # Both Milestones are open, so a reader that resolves the WRONG title
    # still finds one and the test can tell which it resolved.
    fake.add_milestone(1, title=HOST_MILESTONE)
    fake.add_milestone(2, title=REPO_MILESTONE)
    install_run_command(monkeypatch, fake)
    return fake, _host_config(tmp_path, repo=repo)


# --- the one resolver -------------------------------------------------------

@pytest.mark.parametrize(("policy_text", "label", "milestone"), CASES)
def test_the_one_resolver_fuses_the_repository_policy_over_the_host(
    policy_text, label, milestone, monkeypatch, tmp_path,
):
    _fake, config = _policy_world(monkeypatch, tmp_path, policy_text)
    resolved = effective_config.resolve_repo_context(
        config, REPO, config.active_milestone,
    )
    resolved_milestone, resolved_label, policy = resolved
    assert (resolved_milestone, resolved_label) == (milestone, label)
    assert (policy is not None) == (policy_text is not None)


def test_the_host_orbi_toml_does_not_read_dispatch_label(
    monkeypatch, tmp_path,
):
    """`dispatch_label` is repository-only (docs/configuration.mdx:67).

    A host file that still carries the key — the shape the shipped example
    used to invite — resolves the queue role, so no reader can be driven by
    a host value the loader never reads.
    """
    fake = FakeGh(REPO)
    install_run_command(monkeypatch, fake)
    config = _host_config(tmp_path, extra='dispatch_label = "bot-ready"\n')
    assert config.dispatch_label is None
    _milestone, label, _policy = effective_config.resolve_repo_context(
        config, REPO, config.active_milestone,
    )
    assert label == QUEUE_LABEL


def test_the_one_resolver_falls_back_to_the_queue_role_without_a_policy(
    monkeypatch, tmp_path,
):
    """No repository file must resolve the `queue` role from `labels.toml`
    (and the host Milestone), never a label derived somewhere else."""
    _fake, config = _policy_world(monkeypatch, tmp_path, None)
    milestone, label, policy = effective_config.resolve_repo_context(
        config, REPO, config.active_milestone,
    )
    assert (label, milestone, policy) == (QUEUE_LABEL, HOST_MILESTONE, None)


def test_the_one_resolver_fails_open_on_a_rejected_policy(
    monkeypatch, tmp_path, caplog,
):
    """A rejected repository file keeps the host keys (the claim itself then
    blocks the Issue with the readable reason) and is journalled once."""
    _fake, config = _policy_world(
        monkeypatch, tmp_path, "dispatch_label = 1\n",
    )
    with caplog.at_level(logging.ERROR):
        resolved = effective_config.resolve_repo_context(
            config, REPO, config.active_milestone,
        )
    assert resolved == (HOST_MILESTONE, QUEUE_LABEL, None)
    assert "repo_config_invalid" in caplog.text


def test_every_reader_binds_the_one_resolver():
    """One operation, one entry point: no reader re-derives the two keys."""
    for module in (claim, cli_ticket_command, draft, runner,
                   runner_health, suggest):
        assert module.resolve_repo_context is (
            effective_config.resolve_repo_context
        ), module.__name__


# --- the readers ------------------------------------------------------------

@pytest.mark.parametrize(("policy_text", "label", "milestone"), CASES)
def test_the_claim_scan_uses_the_effective_label_and_milestone(
    policy_text, label, milestone, monkeypatch, tmp_path,
):
    fake, config = _policy_world(monkeypatch, tmp_path, policy_text)
    other = 1 if milestone == REPO_MILESTONE else 2
    fake.add_issue(7, title="other milestone", labels=(label,), milestone=other)
    assert claim.pick_ready_issue(
        REPO, config.active_milestone, config,
    ) is None
    fake.add_issue(8, title="in scope", labels=(label,),
                   milestone=2 if other == 1 else 1)
    picked = claim.pick_ready_issue(REPO, config.active_milestone, config)
    assert picked is not None and picked["number"] == 8
    searches = "\n".join(" ".join(command) for command in fake.commands)
    assert f"label:{label}," in searches
    assert "milestone:" not in searches


@pytest.mark.parametrize(("policy_text", "label", "milestone"), CASES)
def test_the_idle_diagnostics_use_the_effective_label_and_milestone(
    policy_text, label, milestone, monkeypatch, tmp_path, caplog,
):
    fake, config = _policy_world(monkeypatch, tmp_path, policy_text)
    # One queued Issue without a Milestone: it is outside the scope the idle
    # diagnostics report, and it names the label the scan counted.
    fake.add_issue(7, title="queued", labels=(label,))
    with caplog.at_level(logging.INFO):
        assert runner.log_ready_outside_milestone(
            [REPO], config.active_milestone, config=config,
        )
    listed = [
        command for command in fake.commands
        if command_is(command, "gh", "issue", "list")
    ]
    assert listed
    assert f"label:{label}," in listed[0][listed[0].index("--search") + 1]
    assert "ready_outside_milestone" in caplog.text
    assert f"active_milestone={milestone}" in caplog.text


@pytest.mark.parametrize(("policy_text", "label", "milestone"), CASES)
def test_runner_health_uses_the_effective_label(
    policy_text, label, milestone, monkeypatch, tmp_path,
):
    """Health must not disagree with the claim about the queue label."""
    _fake, config = _policy_world(monkeypatch, tmp_path, policy_text)
    assert runner_health.queue_label(config, REPO) == label


@pytest.mark.parametrize(("policy_text", "label", "milestone"), CASES)
def test_orbi_draft_uses_the_effective_label_and_milestone(
    policy_text, label, milestone, monkeypatch, tmp_path,
):
    _fake, config = _policy_world(monkeypatch, tmp_path, policy_text)
    assert draft.policy_keys(config, REPO) == (label, milestone)


@pytest.mark.parametrize(("policy_text", "label", "milestone"), CASES)
def test_orbi_suggest_uses_the_effective_label_and_milestone(
    policy_text, label, milestone, monkeypatch, tmp_path,
):
    fake = FakeGh(REPO)
    if policy_text is not None:
        fake.set_repo_config(policy_text)
    # The document reads its own base sha with real git in the fetched view.
    repo_dir = tmp_path / "target"
    repo_dir.mkdir()
    git(repo_dir, "init", "-q")
    git(repo_dir, "config", "user.email", "t@example.com")
    git(repo_dir, "config", "user.name", "T")
    git(repo_dir, "commit", "-qm", "init", "--allow-empty")
    # The session seams and the repository view are boundary patches
    # (tests/fakes/suggest.py); the document itself runs for real.
    suggest_fakes.stop_repo_view(monkeypatch)
    suggest_fakes.stub_stream_pi(monkeypatch, _suggest_answer)
    suggest_fakes.install_gh(monkeypatch, fake)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    config = _host_config(tmp_path, repo_dir=repo_dir)
    # The earlier batches' home: `orbi suggest` keeps its runs there.
    (config.deploy_home / ".orbi" / "suggest").mkdir(parents=True)
    _document, _context, dispatch_label, resolved_milestone = (
        suggest._build_document(config, REPO, "abcdef12", run_dir)
    )
    assert (dispatch_label, resolved_milestone) == (label, milestone)
    # The same resolution drives the "does this repository already deliver?"
    # read, through the repository's own search.
    assert suggest._has_delivery_label(config, REPO) is False


@pytest.mark.parametrize(("policy_text", "label", "milestone"), CASES)
def test_the_ticket_command_uses_the_effective_label_and_milestone(
    policy_text, label, milestone, tmp_path, monkeypatch,
):
    """The terminal spelling files its triage Issue with the resolved pair."""
    from tests.test_base_ci_red import REPO as BASE_REPO

    gh = world(monkeypatch)
    if policy_text is not None:
        gh.set_repo_config(policy_text)
    # The paused base-red ticket whose triage Issue the command opens.
    paused(gh)
    # ONLY the effective Milestone exists, so a triage Issue filed under the
    # other title cannot be created at all.
    gh.milestones = {}
    gh.add_milestone(7, title=milestone)
    # The fake's own login IS the operator, so the auth-status read answers
    # it the way the credential store would (no patch).
    args = argparse.Namespace(
        ticket_command="fix_base", repo=BASE_REPO, issue=ISSUE,
    )
    config = _host_config(tmp_path, repo=BASE_REPO)
    assert cli_ticket_command.command_ticket_command(
        config, args, argparse.ArgumentParser(),
    ) == 0
    created = next(iter(triage_issues(gh).values()))
    assert created["labels"] == [label, "p0"]
    assert created["milestone"] == 7
