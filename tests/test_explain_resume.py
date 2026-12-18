"""`orbi explain`'s resume answer for one delivery-state Issue (Issue #2691)."""
from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import orbi.claim as claim
import orbi.cli as cli
import orbi.explain as explain
import orbi.pilot_slots as pilot_slots
import orbi.resume_decision as resume_decision
import orbi.run_state as run_state
from orbi import config as config_domain, delivery_labels
from orbi import runner
from orbi.delivery_scene import RunContext
from orbi.gitops import task_branch
from orbi import scene as scene_mod
from seam import resume_deps, seam
from tests.fakes.github import FakeGh
from tests.test_explain import _issue_state, _run_explain, _write_config

REPO = "acme/shop"
CHECK_OK = {"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"}
CHECK_PENDING = {"name": "tests", "status": "IN_PROGRESS", "conclusion": None}
PR_URL = f"https://github.com/{REPO}/pull/51"
RUN_ID = "a1b2c3d4"


def _config(tmp_path: Path, *, human_gate: bool = False,
            max_concurrency: int = 1):
    checkout = tmp_path / "checkout"
    (checkout / "prompts").mkdir(parents=True, exist_ok=True)
    for name in ("prompt.md", "prompt_review.md"):
        (checkout / "prompts" / name).write_text("prompt", encoding="utf-8")
    lines = [
        f'source_repos = ["{REPO}"]',
        f'repo_dir = "{checkout}"',
        f'deploy_home = "{checkout}"',
        f"max_concurrency = {max_concurrency}",
    ]
    if human_gate:
        lines.append("human_review_gate = true")
    path = tmp_path / "orbi.toml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return config_domain.load_config(path)


def _install(monkeypatch, fake: FakeGh, *, diff: str = "",
             pr_list_failure: bool = False, policy_failure: bool = False):
    """Install FakeGh on the one subprocess seam, plus a git-diff answer."""
    def run(command, **kwargs):
        parts = [str(part) for part in command]
        if parts[:2] == ["git", "diff"]:
            return diff
        if parts[:3] == ["gh", "pr", "list"] and pr_list_failure:
            raise subprocess.CalledProcessError(
                1, command, stderr="gh: fake pr list failed",
            )
        if policy_failure and "/contents/" in " ".join(parts):
            raise subprocess.CalledProcessError(
                1, command, stderr="gh: fake policy read failed",
            )
        return fake(command, **kwargs)
    monkeypatch.setattr(seam, "run_command", run)



def _fake(*, login: str = "orbi-bot") -> FakeGh:
    fake = FakeGh(REPO, login=login)
    fake.add_collaborator("maintainer", "admin")
    fake.add_collaborator("orbi-bot", "admin")
    return fake


def _issue(fake: FakeGh, labels, *, number: int = 47, body: str = "",
           state: str = "open"):
    fake.add_issue(
        number, title="Restore checkout", body=body,
        labels=tuple(labels), state=state,
    )


def _opened_pr_body(run_id: str = RUN_ID, pr_url: str = PR_URL) -> str:
    return (
        f"<!-- orbi:run={run_id} -->\n"
        + scene_mod.render(scene_mod.Scene(
            run_id=run_id, base_branch="main",
            base_sha="a" * 40, pr_url=pr_url,
        ))
        + f"\nOrbi opened PR: {pr_url}"
    )


def _started_body(run_id: str) -> str:
    return (
        f"<!-- orbi:run={run_id} -->\n"
        "<!-- orbi:comment=started -->\n"
        f"Orbi started Pi: run_id={run_id} priority=normal"
    )


def _worktree(repo_dir: Path, number: int = 47, *,
              run_id: str = RUN_ID, state: bool = True,
              retained: bool = False) -> Path:
    worktree = (
        repo_dir / ".worktrees"
        / f"orbi-acme-shop-issue-{number}-{run_id}"
    )
    worktree.mkdir(parents=True, exist_ok=True)
    if state:
        run_state.write_run_state(RunContext(
            run_id=run_id, issue=number,
            branch=task_branch(REPO, number),
            worktree=worktree, source_repo=REPO,
        ))
        if retained:
            run_state.mark_terminal_retained(worktree)
    return worktree


def _preview(config, number: int = 47) -> dict:
    return explain.explain_issue(config, REPO, number)


def _add_pr(fake: FakeGh, *, number: int = 51, head: str | None = None,
            checks=(CHECK_OK,), url: str = PR_URL, state: str = "OPEN"):
    fake.add_pr(
        number, head=head or task_branch(REPO, 47), state=state,
        url=url, checks=tuple(checks),
    )


# --- shared helper edges ---------------------------------------------------


def test_external_pr_route_state_edges():
    assert resume_decision.external_pr_route_state(
        {"number": 1, "body": None}, REPO,
    ) is None
    issue = {"number": 1, "body": "<!-- orbi:external-pr:55 -->"}
    assert resume_decision.external_pr_route_state(
        issue, REPO,
        read_command=lambda command: json.dumps({"state": "OPEN"}),
    ) == "OPEN"
    assert resume_decision.external_pr_route_state(
        issue, REPO,
        read_command=lambda command: json.dumps({"state": 1}),
    ) is None

    def boom(command):
        raise RuntimeError("gh down")

    assert resume_decision.external_pr_route_state(
        issue, REPO, read_command=boom,
    ) is None


def test_probe_missing_pr_scene_covers_every_status():
    worktree = Path("/tmp/wt")

    def no_resume(*args):
        return None

    assert resume_decision.probe_missing_pr_scene(
        7, REPO, worktree,
        worktree_resume_scene=no_resume,
        read_run_state=lambda path: None,
        open_pr_for_branch=lambda *args: None,
    ).kind == "none"
    assert resume_decision.probe_missing_pr_scene(
        7, REPO, worktree,
        worktree_resume_scene=lambda *args: (RUN_ID, worktree),
        read_run_state=lambda path: None,
        open_pr_for_branch=lambda *args: None,
    ).kind == "none"

    def pr_boom(*args):
        raise RuntimeError("boom")

    error = resume_decision.probe_missing_pr_scene(
        7, REPO, worktree,
        worktree_resume_scene=lambda *args: (RUN_ID, worktree),
        read_run_state=lambda path: {"branch": "b"},
        open_pr_for_branch=pr_boom,
    )
    assert error.kind == "recoverable_pending"
    assert isinstance(error.error, RuntimeError)

    assert resume_decision.probe_missing_pr_scene(
        7, REPO, worktree,
        worktree_resume_scene=lambda *args: (RUN_ID, worktree),
        read_run_state=lambda path: {"branch": "b"},
        open_pr_for_branch=lambda *args: None,
    ).kind == "none"
    pending = resume_decision.probe_missing_pr_scene(
        7, REPO, worktree,
        worktree_resume_scene=lambda *args: (RUN_ID, worktree),
        read_run_state=lambda path: {"branch": "b"},
        open_pr_for_branch=lambda *args: {"url": "u"},
    )
    assert pending.kind == "recoverable_pending"
    ready = resume_decision.probe_missing_pr_scene(
        7, REPO, worktree,
        worktree_resume_scene=lambda *args: (RUN_ID, worktree),
        read_run_state=lambda path: {"branch": "b"},
        open_pr_for_branch=lambda *args: {
            "baseRefName": "main", "baseRefOid": "b" * 40, "url": "u",
        },
    )
    assert ready.kind == "would_recover"
    assert resume_decision.probe_missing_pr_scene(
        7, REPO, worktree,
        worktree_resume_scene=pr_boom,
        read_run_state=lambda path: None,
        open_pr_for_branch=lambda *args: None,
    ).kind == "none"
    assert resume_decision._pr_url(None) is None
    assert resume_decision._pr_url({"url": ""}) is None
    assert resume_decision._pr_url({"url": "u"}) == "u"


# --- implementation-stage Issues ------------------------------------------


def test_implementation_resumable_matches_the_restart_scan(
    tmp_path, monkeypatch,
):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.IN_PROGRESS_LABEL,))
    _worktree(config.repo_dir)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["claim"] is None
    assert document["resume"] == {
        "state": "resumable", "reasons": [],
        "keep": {"pr_url": None, "worktree": True},
    }
    picked = claim.pick_in_progress_issue(
        REPO, config.slot_dir, config.max_concurrency,
        repo_dir=config.repo_dir,
    )
    assert picked is not None and picked["number"] == 47


def test_implementation_no_local_run_state_journal_code(
    tmp_path, monkeypatch, caplog,
):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.IN_PROGRESS_LABEL,))
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "not_resumable",
        "reasons": [{"code": "no_local_run_state"}],
        "keep": {"pr_url": None, "worktree": False},
    }
    with caplog.at_level(logging.INFO):
        assert claim.pick_in_progress_issue(
            REPO, config.slot_dir, config.max_concurrency,
            repo_dir=config.repo_dir,
        ) is None
    assert "reason=no_local_run_state" in caplog.text


def test_implementation_invalid_worktree_goes_to_dispatch_and_scan_selects(
    tmp_path, monkeypatch,
):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.IN_PROGRESS_LABEL,))
    _worktree(config.repo_dir, state=False)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "to_dispatch_blocked",
        "reasons": [{"code": "no_valid_run_state"}],
        "keep": {"pr_url": None, "worktree": True},
    }
    assert claim.pick_in_progress_issue(
        REPO, config.slot_dir, config.max_concurrency,
        repo_dir=config.repo_dir,
    ) is not None


def test_implementation_retained_worktree_is_terminally_retained(
    tmp_path, monkeypatch, caplog,
):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.IN_PROGRESS_LABEL,))
    _worktree(config.repo_dir, retained=True)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "not_resumable",
        "reasons": [{"code": "terminally_retained"}],
        "keep": {"pr_url": None, "worktree": True},
    }
    with caplog.at_level(logging.INFO):
        assert claim.pick_in_progress_issue(
            REPO, config.slot_dir, config.max_concurrency,
            repo_dir=config.repo_dir,
        ) is None
    assert "reason=terminally_retained" in caplog.text


def test_implementation_running_and_waiting_name_the_slot_numbers(
    tmp_path, monkeypatch,
):
    config = _config(tmp_path, max_concurrency=2)
    fake = _fake()
    _issue(fake, (delivery_labels.IN_PROGRESS_LABEL,))
    _worktree(config.repo_dir)
    _install(monkeypatch, fake)
    slot_dir = config.slot_dir
    first = pilot_slots.acquire_slot(slot_dir, 2, 111)
    second = pilot_slots.acquire_slot(slot_dir, 2, 222)
    assert first is not None and second is not None
    first_index = int(first.path.name.split("-")[1])
    second_index = int(second.path.name.split("-")[1])
    second.release()
    try:
        pilot_slots.mark_slot_delivery(first, REPO, 47)
        document = _preview(config)
        assert document["resume"]["state"] == "running"
        assert document["resume"]["reasons"] == [
            {"code": "held_by_live_runner", "slot": first_index},
        ]
    finally:
        first.release()
    second = pilot_slots.acquire_slot(slot_dir, 2, 222)
    assert second is not None
    second_index = int(second.path.name.split("-")[1])
    try:
        pilot_slots.mark_slot_delivery(second, REPO, 99)
        document = _preview(config)
        assert document["resume"] == {
            "state": "waiting",
            "reasons": [
                {"code": "waiting_for_idle_runner", "slot": second_index},
            ],
            "keep": {"pr_url": None, "worktree": True},
        }
    finally:
        second.release()


def test_implementation_other_slot_and_no_worktree_lists_both_reasons(
    tmp_path, monkeypatch,
):
    config = _config(tmp_path, max_concurrency=2)
    fake = _fake()
    _issue(fake, (delivery_labels.IN_PROGRESS_LABEL,))
    _install(monkeypatch, fake)
    slot_dir = config.slot_dir
    first = pilot_slots.acquire_slot(slot_dir, 2, 111)
    second = pilot_slots.acquire_slot(slot_dir, 2, 222)
    assert first is not None and second is not None
    second_index = int(second.path.name.split("-")[1])
    first.release()  # leave only slot 2 held
    try:
        pilot_slots.mark_slot_delivery(second, REPO, 99)
        document = _preview(config)
    finally:
        second.release()
    assert document["resume"] == {
        "state": "not_resumable",
        "reasons": [
            {"code": "no_local_run_state"},
            {"code": "waiting_for_idle_runner", "slot": second_index},
        ],
        "keep": {"pr_url": None, "worktree": False},
    }


def test_implementation_scene_not_claimable(tmp_path, monkeypatch):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (
        delivery_labels.IN_PROGRESS_LABEL, delivery_labels.EPIC_LABEL,
    ))
    _worktree(config.repo_dir)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "not_resumable",
        "reasons": [{"code": "scene_not_claimable"}],
        "keep": {"pr_url": None, "worktree": True},
    }


def test_repo_config_invalid_is_a_dispatch_block_on_a_delivery(
    tmp_path, monkeypatch,
):
    config = _config(tmp_path)
    fake = _fake()
    fake.set_repo_config("dispatch_label = 1\n")
    _issue(fake, (delivery_labels.IN_PROGRESS_LABEL,))
    _worktree(config.repo_dir)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "to_dispatch_blocked",
        "reasons": [{"code": "repo_config_invalid"}],
        "keep": {"pr_url": None, "worktree": True},
    }


def test_repo_config_read_failure_on_a_delivery_ends_explain_failed(
    tmp_path, monkeypatch, capsys,
):
    """A failed policy read is not `repo_config_invalid`: it fails the answer."""
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.IN_PROGRESS_LABEL,))
    _worktree(config.repo_dir)
    _install(monkeypatch, fake, policy_failure=True)
    assert cli.main([
        "explain", "47", "--config", str(config.config_path), "--json",
    ]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "explain_failed repo=acme/shop issue=47 reason=" in captured.err


def test_repo_config_invalid_still_fails_a_non_delivery_answer(
    tmp_path, monkeypatch, capsys,
):
    config = _config(tmp_path)
    fake = _fake()
    fake.set_repo_config("dispatch_label = 1\n")
    _issue(fake, (delivery_labels.READY_LABEL,))
    _install(monkeypatch, fake)
    assert cli.main([
        "explain", "47", "--config", str(config.config_path), "--json",
    ]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "explain_failed repo=acme/shop issue=47 reason=" in captured.err


# --- opened-PR Issues ------------------------------------------------------


def test_opened_pr_resumable_matches_the_resume_scan(tmp_path, monkeypatch):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,))
    fake.comment(47, _opened_pr_body(), login="maintainer")
    _add_pr(fake)
    _worktree(config.repo_dir)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "resumable", "reasons": [],
        "keep": {"pr_url": PR_URL, "worktree": True},
    }
    found = claim.pick_resumable_delivery(
        REPO, config.slot_dir, config.max_concurrency,
        repo_dir=config.repo_dir, hooks=resume_deps(), language_code="en",
    )
    assert found is not None and found[0]["number"] == 47
    assert found[1].parsed.run_id == RUN_ID


def test_awaiting_merge_resumable_matches_the_deferred_scan(
    tmp_path, monkeypatch,
):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.AWAITING_MERGE_LABEL,))
    fake.comment(47, _opened_pr_body(), login="maintainer")
    _add_pr(fake)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"]["state"] == "resumable"
    found = claim.pick_awaiting_merge_delivery(
        REPO, config.slot_dir, config.max_concurrency,
        repo_dir=config.repo_dir, hooks=resume_deps(), language_code="en",
    )
    assert found is not None and found[0]["number"] == 47


def test_awaiting_merge_human_gate_is_still_the_awaiting_scan_answer(
    tmp_path, monkeypatch,
):
    config = _config(tmp_path, human_gate=True)
    fake = _fake()
    _issue(fake, (delivery_labels.AWAITING_MERGE_LABEL,))
    fake.comment(47, _opened_pr_body(), login="maintainer")
    _add_pr(fake)
    _worktree(config.repo_dir)
    _install(monkeypatch, fake, diff="src/app.py")
    document = _preview(config)
    assert document["resume"] == {
        "state": "resumable", "reasons": [],
        "keep": {"pr_url": PR_URL, "worktree": True},
    }
    found = claim.pick_awaiting_merge_delivery(
        REPO, config.slot_dir, config.max_concurrency,
        repo_dir=config.repo_dir, hooks=resume_deps(), language_code="en",
    )
    assert found is not None and found[0]["number"] == 47


def test_closed_implementation_issue_is_not_resumable(tmp_path, monkeypatch):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.IN_PROGRESS_LABEL,), state="closed")
    _worktree(config.repo_dir)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "not_resumable",
        "reasons": [{"code": "closed"}],
        "keep": {"pr_url": None, "worktree": True},
    }
    assert claim.pick_in_progress_issue(
        REPO, config.slot_dir, config.max_concurrency,
        repo_dir=config.repo_dir,
    ) is None


def test_closed_opened_pr_issue_is_not_resumable(tmp_path, monkeypatch):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,), state="closed")
    fake.comment(47, _opened_pr_body(), login="maintainer")
    _add_pr(fake)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"]["state"] == "not_resumable"
    assert document["resume"]["reasons"][0] == {"code": "closed"}
    assert claim.pick_resumable_delivery(
        REPO, config.slot_dir, config.max_concurrency,
        repo_dir=config.repo_dir, hooks=resume_deps(), language_code="en",
        config=config,
    ) is None


def test_terminal_labels_are_the_scene_without_reading_the_scene(
    tmp_path, monkeypatch,
):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (
        delivery_labels.PR_OPENED_LABEL, delivery_labels.BLOCKED_LABEL,
    ))
    fake.comment(
        47, f"<!-- orbi:run={RUN_ID} -->\n<!-- orbi:scene:v1 {{broken -->",
        login="maintainer",
    )
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "not_resumable",
        "reasons": [{"code": "scene_blocked"}],
        "keep": {"pr_url": None, "worktree": False},
    }
    fake2 = _fake()
    _issue(fake2, (
        delivery_labels.PR_OPENED_LABEL, delivery_labels.MERGED_LABEL,
    ))
    _install(monkeypatch, fake2)
    document = _preview(config)
    assert document["resume"]["reasons"] == [{"code": "scene_not_claimable"}]


def test_opened_pr_checks_pending_is_waiting(tmp_path, monkeypatch, caplog):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,))
    fake.comment(47, _opened_pr_body(), login="maintainer")
    _add_pr(fake, checks=(CHECK_PENDING,))
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "waiting",
        "reasons": [{"code": "checks_pending"}],
        "keep": {"pr_url": PR_URL, "worktree": False},
    }
    with caplog.at_level(logging.INFO):
        assert claim.pick_resumable_delivery(
            REPO, config.slot_dir, config.max_concurrency,
            repo_dir=config.repo_dir, hooks=resume_deps(),
            language_code="en",
        ) is None
    assert "delivery_ci_pending" in caplog.text


def test_refused_pr_check_read_reports_the_resume_selection(
    tmp_path, monkeypatch, capsys,
):
    """Issue #2724: a refused PR check read is not a failed read the
    answer needs — explain reports the resume scan's selection, resumable."""
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,))
    fake.comment(47, _opened_pr_body(), login="maintainer")
    _add_pr(fake, checks=(CHECK_PENDING,))
    _install(monkeypatch, fake)
    assert cli.main([
        "explain", "47", "--config", str(config.config_path), "--json",
    ]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["resume"] == {
        "state": "waiting",
        "reasons": [{"code": "checks_pending"}],
        "keep": {"pr_url": PR_URL, "worktree": False},
    }
    fake.set_check_read_failure()
    assert cli.main([
        "explain", "47", "--config", str(config.config_path), "--json",
    ]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["resume"] == {
        "state": "resumable",
        "reasons": [],
        "keep": {"pr_url": PR_URL, "worktree": False},
    }


def test_opened_pr_human_review_wait_preview_writes_nothing(
    tmp_path, monkeypatch, caplog,
):
    config = _config(tmp_path, human_gate=True)
    fake = _fake()
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,))
    fake.comment(47, _opened_pr_body(), login="maintainer")
    _add_pr(fake)
    _worktree(config.repo_dir)
    _install(monkeypatch, fake, diff="src/app.py")
    before_comments = len(fake.issues[47]["comments"])
    before_commands = len(fake.commands)
    document = _preview(config)
    assert document["resume"] == {
        "state": "waiting",
        "reasons": [{"code": "scene_human_review_wait"}],
        "keep": {"pr_url": PR_URL, "worktree": True},
    }
    assert len(fake.issues[47]["comments"]) == before_comments
    def is_write(command):
        return "--method" in command or (
            "gh" in command and "issue" in command
            and any(part in ("edit", "comment") for part in command)
        )

    writes = [
        command for command in fake.commands[before_commands:]
        if is_write(command)
    ]
    assert writes == []
    with caplog.at_level(logging.INFO):
        assert claim.pick_resumable_delivery(
            REPO, config.slot_dir, config.max_concurrency,
            repo_dir=config.repo_dir, hooks=resume_deps(),
            language_code="en", config=config,
        ) is None
    assert "reason=scene_human_review_wait" in caplog.text


def test_opened_pr_label_set_no_scan_resumes(tmp_path, monkeypatch):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (
        delivery_labels.PR_OPENED_LABEL, delivery_labels.EPIC_LABEL,
    ))
    fake.comment(47, _opened_pr_body(), login="maintainer")
    _add_pr(fake)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "not_resumable",
        "reasons": [{"code": "scene_not_claimable"}],
        "keep": {"pr_url": PR_URL, "worktree": False},
    }


def test_other_executor_live_names_account_and_run(
    tmp_path, monkeypatch, caplog,
):
    config = _config(tmp_path)
    fake = _fake()
    fake.add_collaborator("cloud", "none")
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,))
    fake.comment(47, _opened_pr_body(), login="maintainer")
    fake.comment(47, _started_body("bbbb2222"), login="cloud")
    _add_pr(fake)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "not_resumable",
        "reasons": [{
            "code": "other_executor_live",
            "by": "cloud", "run": "bbbb2222",
        }],
        "keep": {"pr_url": PR_URL, "worktree": False},
    }
    text = explain.render_text(document)
    assert "    other_executor_live: by=cloud run=bbbb2222" in text
    assert f"  keep: worktree=absent pr={PR_URL}" in text
    with caplog.at_level(logging.INFO):
        assert claim.pick_resumable_delivery(
            REPO, config.slot_dir, config.max_concurrency,
            repo_dir=config.repo_dir, hooks=resume_deps(),
            language_code="en",
        ) is None
    assert "reason=other_executor_live" in caplog.text


def test_other_executor_live_without_trusted_scene_resolves_the_open_pr(
    tmp_path, monkeypatch,
):
    config = _config(tmp_path)
    fake = _fake()
    fake.add_collaborator("cloud", "none")
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,))
    fake.comment(47, _started_body("cccc3333"), login="cloud")
    _add_pr(fake)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"]["state"] == "not_resumable"
    assert document["resume"]["reasons"] == [{
        "code": "other_executor_live",
        "by": "cloud", "run": "cccc3333",
    }]
    assert document["resume"]["keep"] == {
        "pr_url": PR_URL, "worktree": False,
    }


def test_scene_invalid_corrupt_and_external_route(tmp_path, monkeypatch):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,))
    fake.comment(
        47, f"<!-- orbi:run={RUN_ID} -->\n<!-- orbi:scene:v1 {{broken -->",
        login="maintainer",
    )
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "to_dispatch_blocked",
        "reasons": [{"code": "scene_invalid", "branch": "blocked"}],
        "keep": {"pr_url": None, "worktree": False},
    }
    fake.issues[47]["body"] = "<!-- orbi:external-pr:55 -->\nfix"
    fake.add_pr(55, head="external", checks=(CHECK_OK,))
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "to_dispatch_blocked",
        "reasons": [{
            "code": "scene_invalid", "branch": "external_route",
        }],
        "keep": {"pr_url": None, "worktree": False},
    }


def test_missing_scene_external_route_and_taken_over(tmp_path, monkeypatch):
    config = _config(tmp_path)
    fake = _fake()
    _issue(
        fake, (delivery_labels.FIX_NEEDED_LABEL,),
        body="<!-- orbi:external-pr:55 -->\nfix",
    )
    fake.add_pr(55, head="external", checks=(CHECK_OK,))
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"]["state"] == "to_dispatch_blocked"
    assert document["resume"]["reasons"] == [{
        "code": "scene_invalid", "branch": "external_route",
    }]

    fake2 = _fake()
    _issue(fake2, (delivery_labels.FIX_NEEDED_LABEL,))
    _add_pr(fake2)
    _install(monkeypatch, fake2)
    config2 = _config(tmp_path / "second")
    document = _preview(config2)
    assert document["resume"] == {
        "state": "resumable", "reasons": [],
        "keep": {"pr_url": PR_URL, "worktree": False},
    }
    found = claim.pick_resumable_delivery(
        REPO, config2.slot_dir, config2.max_concurrency,
        repo_dir=config2.repo_dir, hooks=resume_deps(), language_code="en",
    )
    assert found is not None and found[0]["number"] == 47
    assert found[1] is None


def test_taken_over_label_set_that_does_not_fresh_claim(
    tmp_path, monkeypatch,
):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (
        delivery_labels.FIX_NEEDED_LABEL, delivery_labels.EPIC_LABEL,
    ))
    _add_pr(fake)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "not_resumable",
        "reasons": [{"code": "scene_not_claimable"}],
        "keep": {"pr_url": PR_URL, "worktree": False},
    }


def test_missing_scene_restored_from_local_run_state(tmp_path, monkeypatch):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,))
    _worktree(config.repo_dir)
    _add_pr(fake)
    _install(monkeypatch, fake)
    before_comments = len(fake.issues[47]["comments"])
    document = _preview(config)
    assert document["resume"] == {
        "state": "resumable", "reasons": [],
        "keep": {"pr_url": PR_URL, "worktree": True},
    }
    # The scan would rewrite the scene comment; the preview does not.
    assert len(fake.issues[47]["comments"]) == before_comments
    found = claim.pick_resumable_delivery(
        REPO, config.slot_dir, config.max_concurrency,
        repo_dir=config.repo_dir, hooks=resume_deps(),
        language_code="en", config=config,
    )
    assert found is not None and found[0]["number"] == 47
    assert len(fake.issues[47]["comments"]) == before_comments + 1


def test_missing_scene_recovery_pending_defers(tmp_path, monkeypatch):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,))
    _worktree(config.repo_dir)
    _add_pr(fake)
    fake.prs[51]["baseRefOid"] = None  # the open PR lacks the base snapshot
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "waiting",
        "reasons": [{"code": "scene_pending"}],
        "keep": {"pr_url": PR_URL, "worktree": True},
    }
    assert claim.pick_resumable_delivery(
        REPO, config.slot_dir, config.max_concurrency,
        repo_dir=config.repo_dir, hooks=resume_deps(),
        language_code="en", config=config,
    ) is None


def test_missing_scene_without_open_pr_is_blocked(tmp_path, monkeypatch):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,))
    _worktree(config.repo_dir)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "to_dispatch_blocked",
        "reasons": [{"code": "scene_invalid", "branch": "blocked"}],
        "keep": {"pr_url": None, "worktree": True},
    }


# --- failure paths, shared reads, and writes-nothing -----------------------


def test_delivery_comment_read_failure_ends_explain_failed(tmp_path):
    state = _issue_state(
        47, labels=(delivery_labels.IN_PROGRESS_LABEL,),
    )
    state["comments_failure"] = True
    config = _write_config(tmp_path)
    result = _run_explain(
        tmp_path, state, args=("47", "--json"), config=config,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert "explain_failed repo=acme/shop issue=47 reason=" in result.stderr


def test_needed_pr_read_failure_ends_explain_failed(
    tmp_path, monkeypatch, capsys,
):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.FIX_NEEDED_LABEL,))
    _install(monkeypatch, fake, pr_list_failure=True)
    assert cli.main([
        "explain", "47", "--config", str(config.config_path), "--json",
    ]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "explain_failed repo=acme/shop issue=47 reason=" in captured.err


def test_delivery_reads_comments_once_and_writes_nothing(
    tmp_path, monkeypatch,
):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,))
    fake.comment(47, _opened_pr_body(), login="maintainer")
    fake.comment(47, _started_body("dddd4444"), login="orbi-bot")
    _add_pr(fake, checks=(CHECK_PENDING,))
    _worktree(config.repo_dir)
    slot = pilot_slots.acquire_slot(config.slot_dir, 2, 333)
    assert slot is not None
    pilot_slots.mark_slot_delivery(slot, REPO, 99)
    try:
        _install(monkeypatch, fake)
        files_before = {
            str(path): path.read_bytes()
            for path in sorted(config.repo_dir.rglob("*")) if path.is_file()
        }
        before_commands = len(fake.commands)
        document = _preview(config)
    finally:
        slot.release()
    assert document["resume"]["state"] == "waiting"
    logged = fake.commands[before_commands:]
    comment_reads = [
        command for command in logged
        if "api" in command and "/issues/47/comments" in " ".join(command)
    ]
    assert len(comment_reads) == 1
    for command in logged:
        assert not ({"POST", "PATCH", "PUT", "DELETE"} & set(command))
        assert "--method" not in command
        assert not (
            "gh" in command and "issue" in command
            and any(part in ("edit", "comment") for part in command)
        )
    files_after = {
        str(path): path.read_bytes()
        for path in sorted(config.repo_dir.rglob("*")) if path.is_file()
    }
    assert files_after == files_before


def test_user_flow_text_for_waiting_and_keep(tmp_path, monkeypatch):
    config = _config(tmp_path, max_concurrency=2)
    fake = _fake()
    _issue(fake, (delivery_labels.IN_PROGRESS_LABEL,))
    _worktree(config.repo_dir)
    _install(monkeypatch, fake)
    first = pilot_slots.acquire_slot(config.slot_dir, 2, 111)
    second = pilot_slots.acquire_slot(config.slot_dir, 2, 222)
    assert first is not None and second is not None
    second_index = int(second.path.name.split("-")[1])
    first.release()
    try:
        pilot_slots.mark_slot_delivery(second, REPO, 99)
        document = _preview(config)
    finally:
        second.release()
    assert explain.render_text(document).splitlines() == [
        f"issue: {REPO}#47 Restore checkout "
        f"https://github.com/{REPO}/issues/47 state=open "
        f"labels={delivery_labels.IN_PROGRESS_LABEL}",
        "  resume: waiting",
        f"    waiting_for_idle_runner: slot={second_index}",
        "  keep: worktree=present pr=-",
    ]


def test_resumable_text_has_no_reason_lines_and_keep(tmp_path, monkeypatch):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.IN_PROGRESS_LABEL,))
    _worktree(config.repo_dir)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert explain.render_text(document).splitlines()[-2:] == [
        "  resume: resumable",
        "  keep: worktree=present pr=-",
    ]


def test_preview_without_repo_dir_covers_absent_worktree_paths():
    config = SimpleNamespace(repo_dir=None, slot_dir=None, max_concurrency=1)
    implementation = {
        "number": 47, "title": "Restore checkout", "body": "",
        "labels": [{"name": delivery_labels.IN_PROGRESS_LABEL}],
    }
    document = resume_decision.preview_resume(
        config, REPO, 47, implementation, [], policy_invalid=False,
    )
    assert document == {
        "state": "not_resumable",
        "reasons": [{"code": "no_local_run_state"}],
        "keep": {"pr_url": None, "worktree": False},
    }
    opened = {
        "number": 47, "title": "Restore checkout", "body": "",
        "labels": [{"name": delivery_labels.FIX_NEEDED_LABEL}],
    }
    document = resume_decision.preview_resume(
        config, REPO, 47, opened, [], policy_invalid=False,
    )
    assert document == {
        "state": "to_dispatch_blocked",
        "reasons": [{"code": "scene_invalid", "branch": "blocked"}],
        "keep": {"pr_url": None, "worktree": False},
    }


def test_implementation_reasons_without_labels_and_empty_opened_reasons():
    assert resume_decision._implementation_reasons(
        {"number": 47, "body": "", "labels": []}, "present", [],
    ) == []


def test_opened_pr_preview_without_labels_still_uses_the_trusted_scene(
    tmp_path, monkeypatch,
):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, ())
    fake.comment(47, _opened_pr_body(), login="maintainer")
    _add_pr(fake)
    _install(monkeypatch, fake)
    comments = [
        {"author": {"login": "maintainer"},
         "authorAssociation": "MEMBER",
         "createdAt": "2026-12-01T08:00:00Z",
         "body": _opened_pr_body()},
    ]
    assert resume_decision._opened_pr_reasons(
        config, REPO, 47,
        {"number": 47, "body": "", "labels": []}, comments,
    ) == ([], PR_URL)


def test_missing_scene_external_route_through_the_scan_hooks(
    tmp_path, monkeypatch,
):
    config = _config(tmp_path)
    fake = _fake()
    _issue(
        fake, (delivery_labels.FIX_NEEDED_LABEL,),
        body="<!-- orbi:external-pr:55 -->\nfix",
    )
    fake.add_pr(55, head="external", checks=(CHECK_OK,))
    _install(monkeypatch, fake)
    assert claim.pick_resumable_delivery(
        REPO, config.slot_dir, config.max_concurrency,
        repo_dir=config.repo_dir, hooks=resume_deps(),
        language_code="en", config=config,
    ) is None
    labels = fake.issues[47]["labels"]
    assert delivery_labels.READY_LABEL in labels
    assert delivery_labels.FIX_NEEDED_LABEL not in labels


def test_fix_needed_missing_scene_without_open_pr_blocks(tmp_path, monkeypatch):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.FIX_NEEDED_LABEL,))
    _worktree(config.repo_dir)
    _install(monkeypatch, fake)
    document = _preview(config)
    assert document["resume"] == {
        "state": "to_dispatch_blocked",
        "reasons": [{"code": "scene_invalid", "branch": "blocked"}],
        "keep": {"pr_url": None, "worktree": True},
    }


def test_opened_pr_candidate_without_labels_selects_through_fake_hooks(
    tmp_path, monkeypatch, caplog,
):
    fake = _fake()
    fake.add_issue(47, title="Restore checkout", labels=())
    fake.comment(47, _opened_pr_body(), login="maintainer")
    _add_pr(fake)
    _install(monkeypatch, fake)
    scene = run_state.resume_scene(
        [{"author": {"login": "maintainer"},
          "authorAssociation": "MEMBER",
          "createdAt": "2026-12-01T08:00:00Z",
          "body": _opened_pr_body()}],
        repo=REPO,
    )
    hooks = SimpleNamespace(
        resume_scene=lambda comments, repo: scene,
        route_external_pr_ticket=lambda *args, **kwargs: False,
        block_scene_failure=lambda *args, **kwargs: None,
        recover_missing_pr_scene=lambda *args, **kwargs: None,
        has_recoverable_pr_scene=lambda *args, **kwargs: False,
        comment_pr=lambda *args, **kwargs: None,
    )
    result = resume_decision.opened_pr_candidate(
        {"number": 47, "title": "Restore checkout", "state": "OPEN",
         "labels": [], "body": ""},
        repo=REPO, repo_dir=None, hooks=hooks, language_code="en",
        ready_label=None, status_url=None, review_waiting=None,
        config=None,
    )
    assert result.selected is True
    assert result.issue["number"] == 47


def test_route_external_pr_ticket_states(tmp_path, monkeypatch, caplog):
    for state in ("OPEN", "CLOSED"):
        fake = _fake()
        _issue(fake, (delivery_labels.PR_OPENED_LABEL,),
               body="<!-- orbi:external-pr:55 -->\nfix")
        fake.add_pr(55, head="external", state=state, checks=(CHECK_OK,))
        _install(monkeypatch, fake)
        assert runner._route_external_pr_ticket(
            {"number": 47, "body": "<!-- orbi:external-pr:55 -->"},
            REPO, language_code="en",
        ) is True
        assert delivery_labels.READY_LABEL in fake.issues[47]["labels"]

    fake = _fake()
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,),
           body="<!-- orbi:external-pr:55 -->\nfix")
    fake.add_pr(55, head="external", state="MERGED", checks=(CHECK_OK,))
    _install(monkeypatch, fake)
    assert runner._route_external_pr_ticket(
        {"number": 47, "body": "<!-- orbi:external-pr:55 -->"},
        REPO, language_code="en",
    ) is True
    assert fake.issues[47]["state"] == "closed"

    fake = _fake()
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,),
           body="<!-- orbi:external-pr:55 -->\nfix")
    fake.add_pr(55, head="external", state="DRAFT", checks=(CHECK_OK,))
    _install(monkeypatch, fake)
    assert runner._route_external_pr_ticket(
        {"number": 47, "body": "<!-- orbi:external-pr:55 -->"},
        REPO, language_code="en",
    ) is False
    assert runner._route_external_pr_ticket(
        {"number": 47, "body": "no marker"},
        REPO, language_code="en",
    ) is False
    assert runner._route_external_pr_ticket(
        {"number": 47, "body": "<!-- orbi:external-pr:99 -->"},
        REPO, language_code="en",
    ) is False


def test_recovery_helper_logs_a_probe_failure(tmp_path, monkeypatch, caplog):
    config = _config(tmp_path)
    fake = _fake()
    _issue(fake, (delivery_labels.PR_OPENED_LABEL,))
    _worktree(config.repo_dir)
    _add_pr(fake)
    _install(monkeypatch, fake, pr_list_failure=True)
    with caplog.at_level(logging.WARNING):
        assert runner._recover_missing_pr_scene(
            {"number": 47, "title": "Restore checkout"}, REPO,
            config.repo_dir, language_code="en",
        ) is None
    assert "missing PR scene retry failed" in caplog.text
    assert runner._has_recoverable_pr_scene(
        {"number": 47}, REPO, config.repo_dir,
    ) is True
