"""A delivery session reads GitHub and never writes it (Issue #2572).

On 2026-12-02 the delivery of #2567 (run `537d8dfe`) posted seven fake
`ai-blocked` stops on a live Issue and set its label: an evidence script
called `failure_report.report_delivery_failure` "with only the GitHub write
faked", and the `comment_issue` / `apply_label_patch` bindings the module
imports by name ran the real `gh` with the credential the Pi child inherits
from the Runner. The stray label then stalled that delivery's own PR.

The boundary is the one subprocess seam (CONSTITUTION 3.4): while the child
session carries `ORBI_DELIVERY_SESSION=1`, `journal.run_command` refuses a
`gh` command outside the gh read surface, so every write path — the comment
post, the label replacement, the merge — fails locally with the same error
before a process starts. The Runner's own process carries no marker, and the
session keeps reading GitHub and pushing its task branch.
"""
import os
import subprocess
import sys

import pytest

import orbi.comment_write as comment_write
import orbi.github as github
import orbi.journal as journal
import orbi.pi_session as pi_session
from orbi.delivery_labels import BLOCKED_LABEL, EVENT_BLOCKED
from orbi.delivery_scene import RunContext
from orbi.gh_read_surface import SESSION_ENV, DeliverySessionWriteRefused
from orbi.pi_process import PiWatchOptions

NUMBER = 7
REPO = "o/r"


@pytest.fixture
def process_boundary(monkeypatch):
    """Record the process boundary instead of starting a process.

    Stubbing `subprocess.run` is exactly what the suite's external-command
    guard reads as "the boundary is faked", so its seam wrapper delegates to
    the real `run_command` — where the session refusal lives. The test
    therefore runs the real seam, and "no process was started" is asserted
    on the process boundary itself.
    """
    commands: list[list[str]] = []

    def record(command, **kwargs):
        commands.append(list(command))
        return subprocess.CompletedProcess(
            command, 0, stdout='{"labels": []}', stderr="",
        )

    monkeypatch.setattr(journal.subprocess, "run", record)
    return commands


@pytest.fixture
def session_env(monkeypatch):
    """The environment a delivery session receives (`pi_process`)."""
    monkeypatch.setenv(SESSION_ENV, "1")


def test_session_cannot_post_an_issue_comment(process_boundary, session_env):
    """The Issue-comment write `report_delivery_failure` posts with.

    Seven of those comments landed on #2567 from one evidence script.
    """
    with pytest.raises(DeliverySessionWriteRefused) as refused:
        comment_write.comment_issue(NUMBER, repo=REPO, body="evidence")
    assert "writes from a delivery session are not allowed" in str(
        refused.value,
    )
    gh_commands = [c for c in process_boundary if c[0] == "gh"]
    assert gh_commands == []


def test_session_cannot_set_an_issue_label(process_boundary, session_env):
    """The label write `report_delivery_failure` applies after the comment.

    Its label read stays allowed: only the write is refused.
    """
    with pytest.raises(DeliverySessionWriteRefused) as refused:
        github.apply_label_patch(NUMBER, repo=REPO, event=EVENT_BLOCKED)
    assert BLOCKED_LABEL in str(refused.value)
    assert process_boundary == [
        ["gh", "issue", "view", str(NUMBER), "--repo", REPO,
         "--json", "labels"],
    ]


@pytest.mark.parametrize(
    "command",
    [
        # gh's flag parser binds the value attached to the shorthand.
        ["gh", "api", "-XPUT", f"repos/{REPO}/issues/{NUMBER}/labels"],
        # --input carries the request body (gh api --help).
        ["gh", "api", f"repos/{REPO}/issues/{NUMBER}/comments",
         "--input", "/tmp/body.json"],
    ],
)
def test_session_cannot_reach_a_write_through_another_gh_flag_form(
    process_boundary, session_env, command,
):
    """Every gh write form is refused, not just the two-token `--method`."""
    with pytest.raises(DeliverySessionWriteRefused):
        journal.run_command(command)
    assert [c for c in process_boundary if c[0] == "gh"] == []


def test_runner_process_still_writes_the_comment_and_the_label(
    process_boundary,
):
    """No marker: the same two calls run, exactly as the Runner's do."""
    comment_write.comment_issue(NUMBER, repo=REPO, body="stopped")
    github.apply_label_patch(NUMBER, repo=REPO, event=EVENT_BLOCKED)
    posted, read, patched = [
        command for command in process_boundary if command[0] == "gh"
    ]
    assert posted[0:6] == [
        "gh", "issue", "comment", str(NUMBER), "--repo", REPO,
    ]
    assert read[0:3] == ["gh", "issue", "view"]
    assert patched[0:5] == [
        "gh", "api", "--method", "PUT", f"repos/{REPO}/issues/{NUMBER}/labels",
    ]
    assert f"labels[]={BLOCKED_LABEL}" in patched


def test_session_still_reads_github(process_boundary, session_env):
    """`gh pr view` and a `gh api` GET are reads: both run."""
    assert github.pr_view(NUMBER, "state", repo=REPO) == {"labels": []}
    assert journal.run_command(
        ["gh", "api", f"repos/{REPO}"],
    ) == '{"labels": []}'
    assert process_boundary == [
        ["gh", "pr", "view", str(NUMBER), "--repo", REPO, "--json", "state"],
        ["gh", "api", f"repos/{REPO}"],
    ]


def test_session_still_pushes_the_task_branch(process_boundary, session_env):
    """Git data is not a GitHub API write: the session pushes its branch."""
    branch = "orbi/orbi-build-orbi-issue-2572"
    journal.run_command(["git", "push", "origin", branch])
    assert process_boundary == [["git", "push", "origin", branch]]


def test_the_child_session_carries_the_boundary_marker(tmp_path):
    """The marker is set where the Pi child's environment is composed.

    The env var name is the session contract: every session the Runner
    spawns (implement, review, draft, suggest, clarify) is a delivery
    session for this boundary.
    """
    assert SESSION_ENV == "ORBI_DELIVERY_SESSION"
    (tmp_path / ".pi-session").mkdir()
    script = (
        "import os, sys\n"
        "sys.stdout.write(os.environ.get('ORBI_DELIVERY_SESSION', 'ABSENT'))\n"
    )
    result = pi_session.stream_pi(
        [sys.executable, "-c", script],
        ctx=RunContext(run_id="deadbeef", issue=2572, branch="b",
                       worktree=tmp_path, source_repo="owner.invalid/repo"),
        watch=PiWatchOptions(poll_interval=0.1), cwd=tmp_path,
        pi_env={"ORBI_DELIVERY_SESSION": "0"},
    )
    assert result == "1", (
        "the marker is set last, so an extension's pi_env cannot clear it"
    )
