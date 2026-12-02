"""Issue #2536: a fork delivery is updated to the parent default branch.

The repo is a fork under orbi-build; its default branch is a snapshot, so a
delivery tested against it can be handed upstream after the parent moved.
These tests pin one runtime outcome: at handover the branch absorbs the
parent's CURRENT default branch head, the existing CI is re-read on the
updated head, and a conflict or a failing check asks a person instead of
reporting the delivery ready. A non-fork repository is untouched.
"""
import json
import logging
import subprocess

import pytest

import orbi.failure as failure
import orbi.fork_handover as fork_handover
import orbi.question as question
import orbi.run_state as run_state
from tests.fakes.github import command_is, install_run_command

REPO = "owner/repo"
PARENT = "upstream/repo"
PARENT_SHA = "a" * 40
HEAD = "b" * 40
ISSUE = 7
RUN_ID = "a1b2c3d4"


def _seed_run_state(worktree):
    state = {
        "run_id": RUN_ID, "issue": ISSUE, "repo": REPO,
        "branch": "orbi/owner-repo-issue-7", "worktree": str(worktree),
    }
    path = worktree / ".orbi" / "run-state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state) + "\n", encoding="utf-8")


def _commands(calls):
    return [list(command) for command in calls]


def _passing_runs():
    return [{
        "name": "tests", "status": "completed", "conclusion": "success",
    }]


def _failing_runs():
    return [{
        "name": "tests", "status": "completed", "conclusion": "failure",
    }]


def _pending_runs():
    return [{
        "name": "tests", "status": "in_progress", "conclusion": None,
    }]


def _stub_question_history(monkeypatch):
    install_run_command(
        monkeypatch, lambda command, **kwargs: json.dumps([[]]),
    )


def test_a_non_fork_repository_is_left_exactly_as_today(monkeypatch, tmp_path):
    """No parent -> no parent fetch, no merge, no record."""
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command_is(command, "gh", "api", f"repos/{REPO}"):
            return json.dumps({"fork": False, "parent": None})

    install_run_command(monkeypatch, fake_run)
    assert fake_run(["unexpected"]) is None
    assert fork_handover.bring_up_to_date(
        tmp_path, repo=REPO, repo_dir=tmp_path, issue=ISSUE,
    ) is None
    assert not any(
        command_is(command, "git", "fetch") for command in _commands(calls)
    )
    assert fork_handover.read_record(tmp_path) is None


def test_the_parent_default_branch_is_read_from_the_repository_api(
        monkeypatch, tmp_path):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        assert command_is(command, "gh", "api", f"repos/{REPO}"), command
        return json.dumps({
            "fork": True,
            "parent": {"full_name": PARENT, "default_branch": "trunk"},
        })

    install_run_command(monkeypatch, fake_run)
    assert fork_handover.parent_repository(REPO) == {
        "full_name": PARENT, "default_branch": "trunk",
    }


def test_an_unreadable_parent_is_not_a_fork_scene(monkeypatch, caplog):
    """Only for forks with a readable parent: an API failure skips the
    handover instead of failing an otherwise unchanged delivery."""
    def fake_run(command, **kwargs):
        raise subprocess.CalledProcessError(
            1, command, stderr="gh: Server Error (HTTP 502)",
        )

    install_run_command(monkeypatch, fake_run)
    with caplog.at_level(logging.INFO):
        assert fork_handover.parent_repository(REPO) is None
    assert "fork_parent_unreadable" in caplog.text


@pytest.mark.parametrize(
    ("transport", "parent_url"),
    [
        ("ssh", "git@github.com:upstream/repo.git"),
        ("https", "https://github.com/upstream/repo.git"),
    ],
)
def test_the_branch_absorbs_the_parent_head_and_records_the_commit(
        monkeypatch, tmp_path, caplog, transport, parent_url):
    """Acceptance 1: the parent moved; a plain merge brings the branch up to
    date (never a rewrite/force push) and the parent commit is recorded.

    The parent fetch is a git data operation like every other one: it uses
    the deployment's configured transport (Issue #114/#580), so the same
    handover works in ssh mode and in https mode.
    """
    calls = []
    _seed_run_state(tmp_path)

    def fake_run(command, **kwargs):
        calls.append(command)
        if command_is(command, "git", "rev-parse", "refs/orbi/fork-parent/upstream-repo"):
            return PARENT_SHA
        if command_is(command, "git", "merge-base", "--is-ancestor"):
            raise subprocess.CalledProcessError(1, command)
        if command_is(command, "git", "fetch"):
            return ""
        if command_is(command, "git", "merge", PARENT_SHA):
            return ""
        if command_is(command, "git", "rev-parse", "HEAD"):
            return HEAD

    install_run_command(monkeypatch, fake_run)
    with caplog.at_level(logging.INFO):
        record = fork_handover.bring_up_to_date(
            tmp_path, repo=REPO, repo_dir=tmp_path, issue=ISSUE,
            parent={"full_name": PARENT, "default_branch": "main"},
            transport=transport,
        )
    assert record["parent_commit"] == PARENT_SHA
    assert record["parent_repo"] == PARENT
    assert record["parent_branch"] == "main"
    assert record["head"] == HEAD
    assert fork_handover.read_record(tmp_path) == record
    # The parent is fetched from its own URL, into a separate ref, under
    # the one base-sync lock; the delivery branch is never rewritten.
    assert any(
        command_is(command, "git", "fetch")
        and parent_url in command
        and "+refs/heads/main:refs/orbi/fork-parent/upstream-repo" in command
        for command in _commands(calls)
    )
    assert ["git", "merge", PARENT_SHA] in _commands(calls)
    assert not any("rebase" in command or "--force" in command
                   for command in _commands(calls))
    assert "base_absorbed" in caplog.text
    assert fake_run(["unexpected"]) is None


def test_an_already_current_parent_adds_no_merge_commit(monkeypatch, tmp_path):
    calls = []
    _seed_run_state(tmp_path)

    def fake_run(command, **kwargs):
        calls.append(command)
        if command_is(command, "git", "rev-parse", "refs/orbi/fork-parent/upstream-repo"):
            return PARENT_SHA
        if command_is(command, "git", "merge-base", "--is-ancestor"):
            return ""
        if command_is(command, "git", "fetch"):
            return ""

    install_run_command(monkeypatch, fake_run)
    assert fork_handover.bring_up_to_date(
        tmp_path, repo=REPO, repo_dir=tmp_path, issue=ISSUE,
        parent={"full_name": PARENT, "default_branch": "main"},
    ) is None
    assert not any(command_is(command, "git", "merge") for command in calls)
    assert fork_handover.read_record(tmp_path) is None
    assert fake_run(["unexpected"]) is None


def test_a_parent_conflict_rolls_back_and_asks_a_person(
        monkeypatch, tmp_path):
    """Acceptance 2a: a conflict with the parent's current branch stops the
    delivery with a structured question; the worktree is unchanged."""
    calls = []
    _seed_run_state(tmp_path)

    def fake_run(command, **kwargs):
        calls.append(command)
        if command_is(command, "git", "rev-parse", "refs/orbi/fork-parent/upstream-repo"):
            return PARENT_SHA
        if command_is(command, "git", "merge-base", "--is-ancestor"):
            raise subprocess.CalledProcessError(1, command)
        if command_is(command, "git", "fetch"):
            return ""
        if command_is(command, "git", "merge", PARENT_SHA):
            raise subprocess.CalledProcessError(
                1, command, stderr="CONFLICT (content): Merge conflict",
            )
        if command_is(command, "git", "merge", "--abort"):
            return ""
        if command_is(
                command, "gh", "api",
                f"repos/{REPO}/issues/{ISSUE}/comments"):
            return json.dumps([[]])

    install_run_command(monkeypatch, fake_run)
    with pytest.raises(fork_handover.ForkHandoverStopped) as raised:
        fork_handover.bring_up_to_date(
            tmp_path, repo=REPO, repo_dir=tmp_path, issue=ISSUE,
            parent={"full_name": PARENT, "default_branch": "main"},
        )
    assert ["git", "merge", "--abort"] in _commands(calls)
    assert not any(command_is(command, "git", "push") for command in calls)
    assert raised.value.failure_record == failure.Failure(
        "human_decision_required",
        *failure.DISPOSITIONS["human_decision_required"],
    )
    assert isinstance(raised.value.question, question.StopQuestion)
    assert raised.value.question.question.id == "q1"
    assert PARENT_SHA in str(raised.value)
    assert fake_run(["unexpected"]) is None


def test_a_passing_ci_result_is_recorded_on_the_updated_head(tmp_path):
    """Acceptance 1: the SAME CI the delivery already uses runs on the
    updated head and its result is recorded."""
    _seed_run_state(tmp_path)
    fork_handover._write_record(tmp_path, {
        "parent_repo": PARENT, "parent_branch": "main",
        "parent_commit": PARENT_SHA, "head": HEAD, "tests": "pending",
        "checks": [],
    })
    sleeps = []
    fork_handover.verify_updated_head(
        tmp_path, repo=REPO, head=HEAD, issue=ISSUE,
        fetch_checks=lambda repo, commit: _passing_runs(),
        sleep=sleeps.append,
    )
    record = fork_handover.read_record(tmp_path)
    assert record["tests"] == "passed"
    assert record["checks"] == _passing_runs()
    assert record["head"] == HEAD
    assert sleeps == []


def test_a_failed_check_after_the_update_asks_a_person(monkeypatch, tmp_path):
    """Acceptance 2b: a check that fails after the update stops the
    delivery; the record keeps the failing result."""
    _seed_run_state(tmp_path)
    _stub_question_history(monkeypatch)
    fork_handover._write_record(tmp_path, {
        "parent_repo": PARENT, "parent_branch": "main",
        "parent_commit": PARENT_SHA, "head": HEAD, "tests": "pending",
        "checks": [],
    })
    with pytest.raises(fork_handover.ForkHandoverStopped) as raised:
        fork_handover.verify_updated_head(
            tmp_path, repo=REPO, head=HEAD, issue=ISSUE,
            fetch_checks=lambda repo, commit: _failing_runs(),
            sleep=lambda delay: None,
        )
    assert fork_handover.read_record(tmp_path)["tests"] == "failed: tests"
    assert isinstance(raised.value.question, question.StopQuestion)
    assert "tests" in str(raised.value)
    assert "CI" in str(raised.value)


def test_pending_checks_are_bounded_and_wait_for_their_conclusion(tmp_path):
    """Pending is not a verdict: the wait is bounded, then the conclusion is
    read again — the same pending/passed classifier as the merge gate."""
    _seed_run_state(tmp_path)
    fork_handover._write_record(tmp_path, {
        "parent_repo": PARENT, "parent_branch": "main",
        "parent_commit": PARENT_SHA, "head": HEAD, "tests": "pending",
        "checks": [],
    })
    reads = iter([_pending_runs(), _passing_runs()])
    sleeps = []
    fork_handover.verify_updated_head(
        tmp_path, repo=REPO, head=HEAD, issue=ISSUE,
        fetch_checks=lambda repo, commit: next(reads),
        sleep=sleeps.append, wait_seconds=60.0, registration_seconds=0.0,
        poll_interval=30.0,
    )
    assert sleeps == [30.0]
    assert fork_handover.read_record(tmp_path)["tests"] == "passed"


def test_a_pending_check_that_never_concludes_asks_a_person(
        monkeypatch, tmp_path):
    _seed_run_state(tmp_path)
    _stub_question_history(monkeypatch)
    fork_handover._write_record(tmp_path, {
        "parent_repo": PARENT, "parent_branch": "main",
        "parent_commit": PARENT_SHA, "head": HEAD, "tests": "pending",
        "checks": [],
    })
    with pytest.raises(fork_handover.ForkHandoverStopped) as raised:
        fork_handover.verify_updated_head(
            tmp_path, repo=REPO, head=HEAD, issue=ISSUE,
            fetch_checks=lambda repo, commit: _pending_runs(),
            sleep=lambda delay: None, wait_seconds=0.0,
            registration_seconds=0.0,
        )
    assert fork_handover.read_record(tmp_path)["tests"] == "pending"
    assert "did not conclude" in str(raised.value)


def test_a_repository_without_checks_records_that_no_check_ran(tmp_path):
    """The same CI policy, not a new one: no check runs means no test
    command was declared, recorded as a dash — never invented as passed."""
    _seed_run_state(tmp_path)
    fork_handover._write_record(tmp_path, {
        "parent_repo": PARENT, "parent_branch": "main",
        "parent_commit": PARENT_SHA, "head": HEAD, "tests": "pending",
        "checks": [],
    })
    fork_handover.verify_updated_head(
        tmp_path, repo=REPO, head=HEAD, issue=ISSUE,
        fetch_checks=lambda repo, commit: [],
        sleep=lambda delay: None, registration_seconds=0.0,
    )
    record = fork_handover.read_record(tmp_path)
    assert record["tests"] == "-"
    assert record["checks"] == []


def test_the_record_survives_a_resumed_run_state_refresh(tmp_path):
    """A closeout resumed on the next tick keeps the handover evidence, so
    the progress comment can still name the parent commit."""
    _seed_run_state(tmp_path)
    fork_handover._write_record(tmp_path, {
        "parent_repo": PARENT, "parent_branch": "main",
        "parent_commit": PARENT_SHA, "head": HEAD, "tests": "passed",
        "checks": _passing_runs(),
    })
    from orbi.delivery_scene import RunContext
    run_state.write_run_state(RunContext(
        run_id=RUN_ID, issue=ISSUE, branch="orbi/owner-repo-issue-7",
        worktree=tmp_path, source_repo=REPO,
    ))
    assert fork_handover.read_record(tmp_path)["parent_commit"] == PARENT_SHA


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        "[]",
        '{"fork": true}',
        '{"fork": true, "parent": {"full_name": "", "default_branch": "main"}}',
        '{"fork": true, "parent": {"full_name": "up/repo", "default_branch": ""}}',
    ],
)
def test_a_malformed_or_unreadable_parent_is_not_a_fork_scene(
        monkeypatch, caplog, payload,
):
    install_run_command(monkeypatch, lambda command, **kwargs: payload)
    with caplog.at_level(logging.INFO):
        assert fork_handover.parent_repository(REPO) is None


def test_verify_skips_a_delivery_without_a_handover_record(tmp_path):
    fork_handover.verify_updated_head(
        tmp_path, repo=REPO, head=HEAD, issue=ISSUE,
        fetch_checks=lambda repo, commit: (_ for _ in ()).throw(
            AssertionError("no checks read without a record")
        ),
    )


def test_registration_waits_for_the_first_check(tmp_path):
    """GitHub registers CheckRuns seconds after the push: an empty list is
    not "nothing to test" until the registration grace period is spent."""
    _seed_run_state(tmp_path)
    fork_handover._write_record(tmp_path, {
        "parent_repo": PARENT, "parent_branch": "main",
        "parent_commit": PARENT_SHA, "head": HEAD, "tests": "pending",
        "checks": [],
    })
    reads = iter([[], _passing_runs()])
    sleeps = []
    fork_handover.verify_updated_head(
        tmp_path, repo=REPO, head=HEAD, issue=ISSUE,
        fetch_checks=lambda repo, commit: next(reads),
        sleep=sleeps.append, registration_seconds=60.0, poll_interval=30.0,
    )
    assert sleeps == [30.0]
    assert fork_handover.read_record(tmp_path)["tests"] == "passed"


def test_read_record_tolerates_a_corrupt_state_file(tmp_path):
    path = tmp_path / ".orbi" / "run-state.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    assert fork_handover.read_record(tmp_path) is None


def test_write_record_is_safe_without_a_readable_state(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        fork_handover._write_record(tmp_path, {"parent_commit": PARENT_SHA})
    assert "fork_handover_unrecorded" in caplog.text


def test_write_record_is_safe_when_its_state_is_corrupt(tmp_path, caplog):
    path = tmp_path / ".orbi" / "run-state.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        fork_handover._write_record(tmp_path, {"parent_commit": PARENT_SHA})
    assert "fork_handover_unrecorded" in caplog.text


def test_a_record_write_failure_never_fails_the_delivery(
        monkeypatch, tmp_path, caplog,
):
    from tests.fakes.fork_handover import install_write_failure

    _seed_run_state(tmp_path)
    install_write_failure(monkeypatch)
    with caplog.at_level(logging.WARNING):
        fork_handover._write_record(tmp_path, {"parent_commit": PARENT_SHA})
    assert "fork_handover_unrecorded" in caplog.text


def test_recording_a_result_without_a_record_is_a_no_op(tmp_path):
    fork_handover._record_result(tmp_path, head=HEAD, runs=[])

