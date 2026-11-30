"""E2E run_id correlation tests (Issue #41).

Real git (local bare origin + clone) plus a fake ``pi`` executable that
behaves like the delivery agent: it reads the run id from the injected
system prompt, writes a run-scoped plan artifact and commits (Issue #186:
the agent stops at the committed delivery — the Runner pushes the task
branch and opens the PR). A stateful fake ``gh`` answers the runner's
issue/PR calls: ``pr list`` is empty until the Runner's ``pr create``
lands, and every comment is captured.

Together these prove the acceptance criteria:

- one attempt (implement → review → fix → merge) carries ONE run_id through
  every journal line, Issue comment, branch/worktree name and artifact;
- a retry of the same Issue gets a new run_id while the old scene stays
  queryable by the old run_id;
- a failed attempt marks the Issue blocked with the same run_id marker.
"""
from orbi import delivery_labels
from orbi import config as config_domain
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from conftest import git

import dataclasses

import orbi.github as github
import orbi.runner as runner
from seam import seam

from tests.fakes.clarify import stub_runner_login
from tests.fakes.pi import install_fake_pi

REPO = "owner/repo"
ISSUE_NUMBER = 41
PR_URL = "https://github.com/owner/repo/pull/41"
# The account the fake runner posts its comments with: the real runner's
# identity read reports an App with its [bot] suffix while GraphQL drops
# it (Issue #1806), so the fake exercises one login in both shapes.
FAKE_RUNNER_LOGIN = "orbi-bot[bot]"

# The fake pi behaves like the delivery agent: it extracts the run id from
# the injected system prompt (exactly where the real runner puts it), writes
# the plan artifact into the Runner-created .orbi/ run dir (Issue #302:
# excluded from the delivery tree, never committed) with the stable marker,
# then commits a real tracked source file. It does NOT push
# and does NOT create the PR (Issue #186: the Runner owns the push and the
# PR creation — the e2e proves the closeout lands without agent help).
FAKE_PI = """#!/usr/bin/env python3
import os, re, subprocess, sys
args = sys.argv[1:]
prompt_arg = args[args.index("--system-prompt") + 1]
# Issue #1634: --system-prompt carries a FILE path; Pi reads the
prompt = (open(prompt_arg, encoding="utf-8").read()
          if os.path.exists(prompt_arg) else prompt_arg)
run_id = re.search(r"Run id: `([0-9a-f]{8})`", prompt).group(1)
cwd = os.getcwd()
os.makedirs(os.path.join(cwd, ".pi-session"), exist_ok=True)
plan = (
    f"<!-- orbi:run={run_id} -->\\n"
    f"# Plan\\n\\nrun_id={run_id}\\n"
)
with open(os.path.join(cwd, ".orbi", "plan.md"), "w",
          encoding="utf-8") as handle:
    handle.write(plan)
with open(os.path.join(cwd, "impl.py"), "w", encoding="utf-8") as handle:
    handle.write("# impl\\n\\nagent delivery\\n")
for command in (
    ["git", "add", "."],
    ["git", "commit", "-m", f"delivery for run {run_id}"],
):
    subprocess.run(command, cwd=cwd, check=True, capture_output=True)
"""

# Like a real failed attempt it leaves an uncommitted candidate behind
# (Issue #2175: retention keeps it, the opt-out removes it).
FAKE_PI_FAILING = """#!/usr/bin/env python3
import os, sys
os.makedirs(os.path.join(os.getcwd(), ".pi-session"), exist_ok=True)
open("candidate.py", "w").write("work in progress\\n")
sys.stderr.write("pi exploded")
sys.exit(3)
"""

# The reported `TrebuchetDynamics/kit#128` scene (Issue #2292): the agent
# stops to ask a question a person must answer and leaves its candidate
# change uncommitted. `deliver_pr`'s commit boundary rejects it with
# `RecoverablePiFailure`; the same dirty scene repeats every resume.
FAKE_PI_UNCOMMITTED = """#!/usr/bin/env python3
import os, sys
os.makedirs(os.path.join(os.getcwd(), ".pi-session"), exist_ok=True)
open("candidate.py", "w").write("work in progress\\n")
sys.stdout.write("waiting for a human answer")
"""

# The startup-scene fake pi (Issue #176): like FAKE_PI it plans and
# commits, but it ALSO writes a full session JSONL (session, the model
# Pi selected, the first request, the first response) with fresh
# timestamps — the real record order of Pi 0.84.3 — so the runner's
# startup milestones fire on the real Runner path.
FAKE_PI_STARTUP = """#!/usr/bin/env python3
import json, os, re, subprocess, sys
from datetime import datetime, timezone
args = sys.argv[1:]
prompt_arg = args[args.index("--system-prompt") + 1]
# Issue #1634: --system-prompt carries a FILE path; Pi reads the
prompt = (open(prompt_arg, encoding="utf-8").read()
          if os.path.exists(prompt_arg) else prompt_arg)
run_id = re.search(r"Run id: `([0-9a-f]{8})`", prompt).group(1)
cwd = os.getcwd()
session_dir = os.path.join(cwd, ".pi-session")
os.makedirs(session_dir, exist_ok=True)
now = datetime.now(timezone.utc).isoformat()
records = [
    {"type": "session", "id": f"e2e-{run_id}", "timestamp": now,
     "cwd": cwd},
    {"type": "model_change", "id": "m1", "timestamp": now,
     "provider": "local-qwen", "modelId": "qwen3.8:27b"},
    {"type": "message", "id": "u1", "timestamp": now,
     "message": {"role": "user",
                 "content": [{"type": "text", "text": "prompt"}]}},
    {"type": "message", "id": "a1", "timestamp": now,
     "message": {"role": "assistant",
                 "content": [{"type": "text", "text": "done"}]}},
]
with open(os.path.join(session_dir, "s.jsonl"), "a", encoding="utf-8") as handle:
    for record in records:
        handle.write(json.dumps(record) + "\\n")
plan = (
    f"<!-- orbi:run={run_id} -->\\n"
    f"# Plan\\n\\nrun_id={run_id}\\n"
)
with open(os.path.join(cwd, ".orbi", "plan.md"), "w",
          encoding="utf-8") as handle:
    handle.write(plan)
with open(os.path.join(cwd, "impl.py"), "w", encoding="utf-8") as handle:
    handle.write("# impl\\n\\nagent delivery\\n")
for command in (
    ["git", "add", "."],
    ["git", "commit", "-m", f"delivery for run {run_id}"],
):
    subprocess.run(command, cwd=cwd, check=True, capture_output=True)
sys.stdout.write("done")
"""


@pytest.fixture()
def clone(tmp_path: Path) -> Path:
    """Local bare origin plus a clone with two commits on main."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    git(origin, "init", "--bare", "-b", "main")
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", str(origin), str(clone)],
        capture_output=True, text=True, check=True,
    )
    git(clone, "config", "user.email", "pilot@test.local")
    git(clone, "config", "user.name", "Pilot")
    (clone / "a.txt").write_text("a", encoding="utf-8")
    git(clone, "add", ".")
    git(clone, "commit", "-m", "first")
    (clone / "b.txt").write_text("b", encoding="utf-8")
    git(clone, "add", ".")
    git(clone, "commit", "-m", "second")
    git(clone, "push", "origin", "main")
    return clone


@pytest.fixture(autouse=True)
def _reset_run_id(bind_run_id):
    """Each test starts without a bound run id."""
    bind_run_id(None)


def install_fake_gh(monkeypatch, comments: list[str],
                    labels: dict[int, list[str]] | None = None,
                    bodies: dict[int, str] | None = None,
                    fail_blocked_edit: bool = False) -> None:
    """Answer the runner's ``gh`` calls; capture every Issue comment.

    ``gh pr list`` / ``gh pr create`` are stateful (Issue #186): no PR
    exists until the Runner's ``pr create`` lands, and the created PR
    carries the local HEAD as ``headRefOid`` plus the exact body the
    Runner passed (run marker + ``Fixes #<issue>``). This is what makes
    the e2e prove the Runner — not the agent — completes the push/PR
    closeout.

    ``labels`` (when given) tracks the Issue's labels: the runner's
    label edits are applied to it, and the restart-resume scan
    (``gh issue list --search label:ai-in-progress``) answers from it,
    like the real GitHub state (Issue #18).

    ``bodies`` (when given) records the Issue body each
    ``gh issue edit --body`` writes, so a test asserts the text the user
    sees on the ticket (Issue #2206) instead of an internal value.
    """
    comment_ids: list[int] = []
    created_prs: list[dict] = []
    real_run = runner.run_command

    def fake_run(command, **kwargs):
        if command[:1] == ["gh"]:
            if command[1] == "issue":
                if command[2] == "comment":
                    comment_ids.append(len(comments) + 1)
                    comments.append(command[-1])
                    return ""
                if command[2] == "edit":
                    if (fail_blocked_edit and "--add-label" in command
                            and command[
                                command.index("--add-label") + 1
                            ] == "ai-blocked"):
                        # A failed terminal label write: the stop could not
                        # land, so the Issue must stay resumable.
                        raise subprocess.CalledProcessError(1, command)
                    if bodies is not None and "--body" in command:
                        bodies[int(command[3])] = command[
                            command.index("--body") + 1
                        ]
                    if labels is not None:
                        number = int(command[3])
                        current = labels.setdefault(number, [])
                        if "--add-label" in command:
                            label = command[command.index("--add-label") + 1]
                            if label not in current:
                                current.append(label)
                        if "--remove-label" in command:
                            label = command[command.index("--remove-label") + 1]
                            if label in current:
                                current.remove(label)
                    return ""
                if command[2] == "view":
                    # The pre-claim in-progress recheck reads the Issue
                    # directly (Issue #658): answer from the tracked
                    # labels, like the real GitHub state. The pre-PR
                    # closeout reads the state (Issue #746): the Issue
                    # is open in these scenes.
                    if command[-1] == "state":
                        return json.dumps({"state": "OPEN"})
                    tracked = (labels or {}).get(int(command[3]), [])
                    return json.dumps({"labels": [
                        {"name": label} for label in tracked
                    ]})
                if command[2] == "list":
                    # The restart-resume scan (Issue #18): answer from
                    # the tracked labels, like the real GitHub state.
                    if "label:ai-in-progress" in " ".join(command):
                        if labels is not None:
                            return json.dumps([
                                {"number": number}
                                for number in labels
                                if "ai-in-progress" in labels[number]
                            ])
                        return "[]"
                    return "[]"
            if command[1] == "api":
                if "/comments" in command[2] and "--method" not in command:
                    # The ONE paginated comment read (Issue #2406) serves
                    # the thin-ticket gate's stop history (Issue #1904) and
                    # the progress publisher's tracked comment. Each comment
                    # carries its author (the trust read) and, for a
                    # posted comment, its REST id (the in-place PATCH).
                    offset = len(comments) - len(comment_ids)
                    page = [
                        {
                            "body": body,
                            "user": {"login": FAKE_RUNNER_LOGIN[:-5]},
                        }
                        for body in comments
                    ]
                    for index, comment_id in enumerate(comment_ids):
                        page[offset + index]["id"] = comment_id
                    return json.dumps([page])
                if command[2:4] == ["--method", "PUT"]:
                    # Issues #2369/#2426: the whole-set label replacement
                    # is the observable result of a label change.
                    number = int(command[4].rsplit("/", 2)[-2])
                    new_labels = [
                        value[len("labels[]="):] for value in command
                        if value.startswith("labels[]=")
                    ]
                    if fail_blocked_edit and "ai-blocked" in new_labels:
                        # A failed terminal label write: the stop could not
                        # land, so the Issue must stay resumable.
                        raise subprocess.CalledProcessError(1, command)
                    if labels is not None:
                        labels[number] = new_labels
                    return json.dumps([
                        {"name": name} for name in new_labels
                    ])
                # The progress publisher (Issue #18) keeps the single
                # per-run comment via gh api: list (GET), create (POST),
                # update (PATCH). Comments are tracked by id like the
                # real API, so a PATCH updates the exact comment;
                # `comments` stays the chronological body history.
                if command[2].endswith("/permission"):
                    # The #1806 trust read: the runner's own comments are
                    # written by a repository writer.
                    return json.dumps({"permission": "admin"})
                if "--method" in command:
                    method = command[command.index("--method") + 1]
                    body = command[command.index("--field") + 1][
                        len("body="):]
                    if method == "POST":
                        comment_id = len(comments) + 1
                        comment_ids.append(comment_id)
                        comments.append(body)
                        return json.dumps(
                            {"id": comment_id, "body": body},
                        )
                    if method == "PATCH":
                        comment_id = int(command[2].rsplit("/", 1)[1])
                        index = comment_ids.index(comment_id)
                        comments[index] = body
                        return ""
                return json.dumps([
                    {"id": comment_id, "body": body}
                    for comment_id, body in zip(comment_ids, comments)
                ])
            if command[1] == "pr":
                if command[2] == "list":
                    # The runner always scopes the list to the task
                    # branch (`--head`), so a second delivery of the
                    # same Issue (a retry) never sees the first
                    # delivery's PR.
                    head = command[command.index("--head") + 1]
                    return json.dumps(
                        [pr for pr in created_prs
                         if pr["headRefName"] == head]
                    )
                if command[2] == "create":
                    base = command[command.index("--base") + 1]
                    branch = command[command.index("--head") + 1]
                    title = command[command.index("--title") + 1]
                    body = command[command.index("--body") + 1]
                    head = real_run(
                        ["git", "rev-parse", "HEAD"], cwd=kwargs["cwd"],
                    )
                    created_prs.append({
                        "url": PR_URL,
                        "baseRefName": base,
                        "headRefName": branch,
                        "headRefOid": head,
                        "headRepository": {"name": "repo"},
                        "headRepositoryOwner": {"login": "owner"},
                        "body": body,
                        "title": title,
                    })
                    return PR_URL
                raise AssertionError(f"unexpected gh pr command: {command}")
            raise AssertionError(f"unexpected gh command: {command}")
        return real_run(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)
    # The identity the runner's own comments are recognized by — the thin
    # ticket gate reads its stop marker only from them (Issue #1904).
    stub_runner_login(monkeypatch, FAKE_RUNNER_LOGIN)


def write_prompt(tmp_path: Path) -> Path:
    prompt = tmp_path / "prompt.md"
    prompt.write_text(
        "You are the delivery agent.\n"
        "- Delivery base branch: `{{BASE_BRANCH}}`\n"
        "- Delivery base SHA: `{{BASE_SHA}}`\n"
        "- Run id: `{{RUN_ID}}`\n",
        encoding="utf-8",
    )
    return prompt


def config_for(clone: Path, tmp_path: Path) -> dict:
    return config_domain.RunnerConfig(repo_dir=clone, prompt=write_prompt(tmp_path), base_branch="main", source_repos=(REPO,), workspace_root=tmp_path, context_files=(), skills=())


def issue() -> dict:
    return {"number": ISSUE_NUMBER, "title": "E2E", "body": "body"}


def worktree_for(clone: Path, run_id: str) -> Path:
    return (
        clone / ".worktrees"
        / f"orbi-{REPO.replace('/', '-')}-issue-{ISSUE_NUMBER}-{run_id}"
    )


def test_fake_gh_rejects_unexpected_command(monkeypatch, tmp_path):
    install_fake_gh(monkeypatch, [])
    with pytest.raises(AssertionError, match="unexpected gh command"):
        runner.run_command(["gh", "release", "list"])


def test_fake_gh_rejects_unexpected_pr_command(monkeypatch, tmp_path):
    # The runner only ever lists and creates PRs (Issue #186): any
    # other pr subcommand is a contract violation and fails fast.
    install_fake_gh(monkeypatch, [])
    with pytest.raises(AssertionError, match="unexpected gh pr command"):
        runner.run_command(["gh", "pr", "view", "1", "--repo", REPO])


def test_fake_gh_ignores_unknown_api_methods(monkeypatch):
    # The runner only POSTs and PATCHes comments via gh api; any other
    # method answers with the comment list (no crash).
    comments: list[str] = []
    install_fake_gh(monkeypatch, comments)
    raw = runner.run_command(
        ["gh", "api", "repos/owner/repo/issues/41/comments",
         "--method", "DELETE", "--field", "body=x"],
    )
    assert json.loads(raw) == []


def test_e2e_one_run_id_carries_every_event_of_the_attempt(
    clone, tmp_path, monkeypatch, caplog,
):
    comments: list[str] = []
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI)
    install_fake_gh(monkeypatch, comments)
    caplog.set_level("INFO")

    result = runner.process_issue(issue(), config_for(clone, tmp_path), REPO)

    assert result.url == PR_URL
    run_id = runner.current_run_id()
    assert re.fullmatch(r"[0-9a-f]{8}", run_id)

    # 1. Every journal line of the attempt starts with the same [run_id].
    assert caplog.messages, "no journal lines captured"
    for message in caplog.messages:
        assert message.startswith(f"[{run_id}]"), message

    # 2. Every Issue comment carries the visible field and the hidden
    # marker: the live progress comment, the unaffected plan-ready
    # milestone and the two scene comments.
    assert len(comments) == 4
    for body in comments:
        assert f"run_id={run_id}" in body
        assert f"<!-- orbi:run={run_id} -->" in body

    # 3. The local worktree remains run-scoped, while the delivery branch
    # is the stable Issue identity.
    worktree = worktree_for(clone, run_id)
    assert worktree.is_dir()
    assert git(worktree, "branch", "--show-current") == (
        f"orbi/{REPO.replace('/', '-')}-issue-{ISSUE_NUMBER}"
    )

    # 4. Run artifacts live inside the run-scoped worktree (in the
    #    excluded .orbi/ run dir, Issue #302) and carry the marker; the
    #    Pi session dir is under the same run-scoped path.
    plan = (worktree / ".orbi" / "plan.md").read_text(encoding="utf-8")
    assert f"<!-- orbi:run={run_id} -->" in plan
    assert (worktree / ".pi-session").is_dir()


def test_e2e_retry_of_same_issue_gets_new_run_id_and_keeps_old_scene(
    clone, tmp_path, monkeypatch, caplog,
):
    run_ids = iter(["a1b2c3d4", "b2c3d4e5"])
    monkeypatch.setattr(seam, "new_run_id", lambda: next(run_ids))
    comments: list[str] = []
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI)
    install_fake_gh(monkeypatch, comments)
    caplog.set_level("INFO")
    config = config_for(clone, tmp_path)

    runner.process_issue(issue(), config, REPO)
    # A real fresh claim includes the ai-ready label; this is the
    # relabel/takeover path for the already-open stable PR.
    ready_issue = {
        **issue(),
        "labels": [{"name": delivery_labels.READY_LABEL}],
    }
    runner.process_issue(ready_issue, config, REPO)

    first = worktree_for(clone, "a1b2c3d4")
    second = worktree_for(clone, "b2c3d4e5")
    assert first.is_dir() and second.is_dir()
    assert git(second, "branch", "--show-current") == (
        f"orbi/{REPO.replace('/', '-')}-issue-{ISSUE_NUMBER}"
    )

    # The old scene remains in its local worktree; takeover reviews the
    # existing PR and does not run a second implementer or create a PR.
    assert "a1b2c3d4" in (first / ".orbi" / "plan.md").read_text(
        encoding="utf-8",
    )
    assert not (second / ".orbi" / "plan.md").exists()

    # The takeover has only started/progress/opened-scene comments; the
    # existing PR is reused and no second PR is created.
    assert len(comments) == 7
    assert "<!-- orbi:run=a1b2c3d4 -->" in comments[0]
    assert "b2c3d4e5" not in comments[0]
    assert "<!-- orbi:run=a1b2c3d4 -->" in comments[1]
    assert "<!-- orbi:run=b2c3d4e5 -->" in comments[4]
    assert "a1b2c3d4" not in comments[4]
    assert "<!-- orbi:run=b2c3d4e5 -->" in comments[5]
    assert "<!-- orbi:run=b2c3d4e5 -->" in comments[6]

    # The journal timeline splits cleanly into the two runs.
    first_lines = [
        m for m in caplog.messages if m.startswith("[a1b2c3d4]")
    ]
    second_lines = [
        m for m in caplog.messages if m.startswith("[b2c3d4e5]")
    ]
    assert first_lines and second_lines
    assert len(first_lines) + len(second_lines) == len(caplog.messages)


def test_e2e_failed_attempt_marks_blocked_with_same_run_id(
    clone, tmp_path, monkeypatch, caplog,
):
    monkeypatch.setattr(seam, "new_run_id", lambda: "a1b2c3d4")
    comments: list[str] = []
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI_FAILING)
    install_fake_gh(monkeypatch, comments)
    caplog.set_level("INFO")

    # Issue #239: the failure is terminal — `process_issue` returns
    # `None` instead of re-raising; the run-id assertions below are
    # unchanged. Issue #2175: the host opted OUT of terminal retention, so
    # this is exactly the pre-#2175 scene (the worktree is removed).
    config = dataclasses.replace(
        config_for(clone, tmp_path), keep_failed_worktrees=False,
    )
    assert runner.process_issue(issue(), config, REPO).kind == "failed"

    # The failure report carries the same run id as the start comment
    # (progress + started Pi + failure + blocked milestone).
    assert len(comments) == 4
    start = [c for c in comments if "Orbi started Pi:" in c][0]
    failure = [c for c in comments if "Orbi failed:" in c][0]
    assert "<!-- orbi:run=a1b2c3d4 -->" in start
    assert "Orbi failed:" in failure
    assert "<!-- orbi:run=a1b2c3d4 -->" in failure
    assert "run_id=a1b2c3d4" in failure
    blocked = [c for c in comments if "Orbi: blocked" in c]
    assert blocked
    assert "<!-- orbi:run=a1b2c3d4 -->" in blocked[0]

    # Every journal line of the failed attempt carries the same run id.
    for message in caplog.messages:
        assert message.startswith("[a1b2c3d4]"), message

    # Issue #256: with retention OFF the terminal scene is cleaned up.
    worktree = worktree_for(clone, "a1b2c3d4")
    assert not worktree.is_dir()


def test_e2e_terminal_failure_retains_the_whole_scene_by_default(
    clone, tmp_path, monkeypatch, caplog,
):
    """Issue #2175, on the REAL `process_issue` path (not a mocked
    cleanup): the default-on `keep_failed_worktrees` leaves a terminally
    failed attempt's worktree on disk with its session evidence and the
    `worktree_retained` journal line, on a DETACHED HEAD so the stable
    delivery branch is free for a retry — and `ai-blocked` is unchanged."""
    comments: list[str] = []
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI_FAILING)
    install_fake_gh(monkeypatch, comments)
    caplog.set_level("INFO")

    assert runner.process_issue(issue(), config_for(clone, tmp_path),
                                REPO).kind == "failed"

    [worktree] = list(
        (clone / ".worktrees").glob(f"orbi-owner-repo-issue-{ISSUE_NUMBER}-*")
    )
    assert worktree.is_dir(), "the failed attempt's evidence must stay on disk"
    assert (worktree / ".pi-session").is_dir()
    # The uncommitted candidate change is still there, still uncommitted.
    assert (worktree / "candidate.py").read_text() == "work in progress\n"
    assert "candidate.py" in git(worktree, "status", "--porcelain")
    # Detaching frees the stable branch: a retry can create its own
    # worktree on `orbi/owner-repo-issue-<n>` while this scene stays.
    assert git(worktree, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    retained = [m for m in caplog.messages if "worktree_retained" in m]
    assert len(retained) == 1, caplog.text
    assert f"worktree={worktree}" in retained[0]
    assert "worktree_cleaned" not in caplog.text
    assert any("Orbi: blocked" in body for body in comments)


def test_e2e_repeated_recoverable_failure_stops_and_keeps_the_work(
    clone, tmp_path, monkeypatch, caplog,
):
    """Issue #2292 acceptance: the same recoverable failure (the commit
    boundary rejecting the agent's uncommitted change) on 3 consecutive
    rounds ends the Issue `ai-blocked` with exactly ONE blocker comment
    naming the reason and the human decision — and the agent's change is
    still in the retained failed worktree, uncommitted."""
    comments: list[str] = []
    labels: dict[int, list[str]] = {ISSUE_NUMBER: ["ai-ready"]}
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI_UNCOMMITTED)
    install_fake_gh(monkeypatch, comments, labels)
    caplog.set_level("INFO")
    config = config_for(clone, tmp_path)

    for _ in range(3):
        assert runner.process_issue(issue(), config, REPO).kind == "failed"

    run_id = runner.current_run_id()
    assert re.fullmatch(r"[0-9a-f]{8}", run_id)
    worktree = worktree_for(clone, run_id)
    assert "ai-blocked" in labels[ISSUE_NUMBER]
    assert "ai-in-progress" not in labels[ISSUE_NUMBER]

    blockers = [body for body in comments if "Orbi failed:" in body]
    assert len(blockers) == 1, comments
    blocker = blockers[0]
    assert f"<!-- orbi:run={run_id} -->" in blocker
    assert f"run_id={run_id}" in blocker
    # The reason: the agent's uncommitted change stopped the closeout.
    assert "uncommitted changes" in blocker
    # The decision a person must make ...
    assert "Answer the agent's question or amend the ticket" in blocker
    # ... and the guarantee that the work was not lost.
    assert "were not lost" in blocker
    assert "retained failed worktree" in blocker
    # The classified dead-loop record comes from the shared blocked path.
    assert "3 consecutive times" in blocker
    assert "<!-- orbi:failure:v1" in blocker
    # The recovery scene comment stays the one folded record of the two
    # earlier occurrences; the third ends as the blocker.
    recovered = [
        body for body in comments if "Pi failure recovered:" in body
    ]
    assert len(recovered) == 1, comments
    assert "<!-- orbi:fail=" in recovered[0]

    # The uncommitted candidate is still there, still uncommitted, in the
    # worktree retained on a detached HEAD (frees the delivery branch).
    assert worktree.is_dir(), "the failed worktree must be retained"
    assert (worktree / "candidate.py").read_text(encoding="utf-8") == (
        "work in progress\n"
    )
    assert "candidate.py" in git(worktree, "status", "--porcelain")
    assert git(worktree, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    retained = [m for m in caplog.messages if "worktree_retained" in m]
    assert len(retained) == 1, caplog.text


def test_e2e_repeated_recoverable_failure_with_retention_off_says_so(
    clone, tmp_path, monkeypatch,
):
    """Issue #2292: the same stop under `keep_failed_worktrees = false`
    says the work was NOT retained and removes the failed worktree — the
    comment never claims a preserved scene that no longer exists."""
    comments: list[str] = []
    labels: dict[int, list[str]] = {ISSUE_NUMBER: ["ai-ready"]}
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI_UNCOMMITTED)
    install_fake_gh(monkeypatch, comments, labels)
    config = dataclasses.replace(
        config_for(clone, tmp_path), keep_failed_worktrees=False,
    )

    for _ in range(3):
        assert runner.process_issue(issue(), config, REPO).kind == "failed"

    blockers = [body for body in comments if "Orbi failed:" in body]
    assert len(blockers) == 1, comments
    assert "were not retained" in blockers[0]
    assert "keep_failed_worktrees = false" in blockers[0]
    assert not worktree_for(clone, runner.current_run_id()).exists()


def test_e2e_blocked_report_failure_keeps_the_run_resumable(
    clone, tmp_path, monkeypatch, caplog,
):
    """Issue #2292: the escalated stop is not allowed to crash the tick.
    When its label/comment write fails, the Issue keeps `ai-in-progress`,
    the worktree is left for the same-run resume and the next tick can
    retry the stop."""
    comments: list[str] = []
    labels: dict[int, list[str]] = {ISSUE_NUMBER: ["ai-ready"]}
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI_UNCOMMITTED)
    install_fake_gh(
        monkeypatch, comments, labels, fail_blocked_edit=True,
    )
    caplog.set_level("INFO")
    config = config_for(clone, tmp_path)

    for _ in range(3):
        assert runner.process_issue(issue(), config, REPO).kind == "failed"

    run_id = runner.current_run_id()
    assert "ai-in-progress" in labels[ISSUE_NUMBER]
    assert "ai-blocked" not in labels[ISSUE_NUMBER]
    assert not any("Orbi failed:" in body for body in comments)
    worktree = worktree_for(clone, run_id)
    assert worktree.is_dir(), "a failed stop keeps the scene resumable"
    assert (worktree / "candidate.py").is_file()
    assert "failure reporting failed" in caplog.text
    assert "worktree_retained" not in caplog.text


def test_e2e_single_recoverable_failure_stays_in_progress_and_resumes(
    clone, tmp_path, monkeypatch,
):
    """Issue #2292 acceptance: ONE recoverable failure is not a dead
    loop — the Issue keeps `ai-in-progress`, no blocker comment is
    posted, and the next tick resumes the same run and worktree."""
    comments: list[str] = []
    labels: dict[int, list[str]] = {ISSUE_NUMBER: ["ai-ready"]}
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI_UNCOMMITTED)
    install_fake_gh(monkeypatch, comments, labels)
    config = config_for(clone, tmp_path)

    assert runner.process_issue(issue(), config, REPO).kind == "failed"
    run_id = runner.current_run_id()
    worktree = worktree_for(clone, run_id)
    assert "ai-in-progress" in labels[ISSUE_NUMBER]
    assert "ai-blocked" not in labels[ISSUE_NUMBER]
    assert not any("Orbi failed:" in body for body in comments)
    assert worktree.is_dir()

    # The next tick resumes the SAME run; the healthy agent delivers.
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI)
    result = runner.process_issue(issue(), config, REPO)

    assert result.kind == "pr"
    assert runner.current_run_id() == run_id
    assert "ai-pr-opened" in labels[ISSUE_NUMBER]
    assert "ai-blocked" not in labels[ISSUE_NUMBER]


def test_e2e_restart_reuses_run_id_worktree_and_progress_comment(
    clone, tmp_path, monkeypatch, caplog,
):
    """Restart resume (Issue #18): the runner is killed with the task
    worktree and the `ai-in-progress` label behind (the failure path
    never ran, so no label edit reached GitHub). The next claim reuses
    the newest worktree's run id — the same branch, the same worktree
    and the SAME progress comment (found by its hidden run marker) —
    instead of creating a second run."""
    comments: list[str] = []
    labels: dict[int, list[str]] = {ISSUE_NUMBER: ["ai-ready"]}
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI_FAILING)
    install_fake_gh(monkeypatch, comments, labels)
    caplog.set_level("INFO")
    config = config_for(clone, tmp_path)

    # ---- First attempt: the runner is killed after the claim (the
    # `ai-in-progress` edit reached GitHub) but before the failure path
    # could remove the label.
    real_write = github.set_issue_labels

    def claiming_write(number, *, repo, labels):
        # Only the claim write reaches GitHub before the kill; the failure
        # path's terminal write never happens. That write RAISING (Issue
        # #256) is what keeps the Issue recoverable (ai-in-progress) — the
        # terminal worktree cleanup is gated on the ai-blocked transition
        # actually landing.
        if "ai-in-progress" in labels and "ai-blocked" not in labels:
            return real_write(number, repo=repo, labels=labels)
        raise AssertionError("kill simulation: label write must not land")

    monkeypatch.setattr(seam, "set_issue_labels", claiming_write)
    monkeypatch.setattr(seam, "new_run_id", lambda: "a1b2c3d4")
    # Issue #239: the failure path runs (the `claiming_write` above
    # suppresses its label transition, simulating the kill) and
    # `process_issue` returns `None` instead of re-raising.
    assert runner.process_issue(issue(), config, REPO).kind == "failed"
    first_worktree = worktree_for(clone, "a1b2c3d4")
    assert first_worktree.is_dir()
    # The kill left the label behind: the fake state still carries it.
    assert "ai-in-progress" in labels[ISSUE_NUMBER]
    first_progress = [
        body for body in comments if "**Orbi progress**" in body
    ]
    assert len(first_progress) == 1

    # ---- Restart: the next claim resumes the same run, and the
    # implementer (now healthy) delivers.
    caplog.clear()
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI)
    monkeypatch.setattr(seam, "set_issue_labels", real_write)
    monkeypatch.setattr(seam, "new_run_id", lambda: "b2c3d4e5")
    result = runner.process_issue(issue(), config, REPO)

    # The reused run id drives the branch and the worktree: no second
    # worktree, the first one is the scene the run continues in.
    assert result.url == PR_URL
    assert runner.current_run_id() == "a1b2c3d4"
    assert not worktree_for(clone, "b2c3d4e5").exists()
    assert git(
        first_worktree, "branch", "--show-current",
    ) == f"orbi/{REPO.replace('/', '-')}-issue-{ISSUE_NUMBER}"

    # Exactly ONE progress comment: the restarted run PATCHed the
    # existing one (found by its run marker), never a second one.
    progress_bodies = [
        body for body in comments if "**Orbi progress**" in body
    ]
    assert len(progress_bodies) == 1, (
        f"restart must not create a second progress comment: {comments}"
    )
    # Issue #1733: the PR is open and waiting for checks and review.
    assert "waiting for checks and review" in progress_bodies[0]
    assert "<!-- orbi:run=a1b2c3d4 -->" in progress_bodies[0]
    assert "b2c3d4e5" not in progress_bodies[0]

    # Issue #1369: the started scene is upserted across a real resume too
    # — the restarted tick PATCHes the started comment the first attempt
    # POSTed (still the first comment, still one of them), instead of
    # appending a near-identical duplicate for every resume.
    started_bodies = [
        body for body in comments if "Orbi started Pi:" in body
    ]
    assert len(started_bodies) == 1, (
        f"restart must not create a second started comment: {comments}"
    )
    assert "Orbi started Pi:" in comments[0]
    assert "<!-- orbi:run=a1b2c3d4 -->" in comments[0]

    # The delivery finished: the in-progress label is gone.
    assert "ai-in-progress" not in labels[ISSUE_NUMBER]
    assert "ai-pr-opened" in labels[ISSUE_NUMBER]


def test_e2e_startup_sequence_visible_in_journal(
    clone, tmp_path, monkeypatch, caplog,
):
    """Issue #176: a run stuck at `starting` must be locatable to its
    startup sub-phase from the journal alone. The REAL Runner path
    (process_issue -> run_pi -> stream_pi) logs the full startup
    sequence in order — every line carrying the run id — and a healthy
    run never logs `startup_failed`."""
    comments: list[str] = []
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI_STARTUP)
    install_fake_gh(monkeypatch, comments)
    caplog.set_level("INFO")

    result = runner.process_issue(issue(), config_for(clone, tmp_path), REPO)
    assert result.url == PR_URL
    run_id = runner.current_run_id()

    lines = [m for m in caplog.messages if m.startswith(f"[{run_id}]")]
    kinds = (
        "provider_config_loaded", "process_spawned", "run_start",
        "session_created", "first_request_started",
        "first_response_received",
    )
    positions = {}
    for kind in kinds:
        matches = [i for i, m in enumerate(lines) if f" {kind} " in m]
        assert len(matches) == 1, f"{kind}: {matches}"
        positions[kind] = matches[0]
    # The sequence is strictly ordered: the provider config is resolved
    # before the spawn, the session milestones follow the scene line.
    assert (positions["provider_config_loaded"]
            < positions["process_spawned"]
            < positions["run_start"]
            < positions["session_created"]
            < positions["first_request_started"]
            < positions["first_response_received"])
    # The real selection (the session's model_change record) is visible
    # on the milestone lines.
    requested = lines[positions["first_request_started"]]
    responded = lines[positions["first_response_received"]]
    assert "provider=local-qwen" in requested
    assert "model=qwen3.8:27b" in requested
    assert "provider=local-qwen" in responded
    assert "model=qwen3.8:27b" in responded
    # A healthy startup never reports a startup failure.
    assert not any(" startup_failed " in m for m in lines)


def test_fake_gh_tracks_labels_for_the_resume_scan(monkeypatch, tmp_path):
    """The fake gh applies the runner's label edits and answers the
    restart-resume scan from the tracked state, like the real GitHub
    state (Issue #18)."""
    comments: list[str] = []
    labels: dict[int, list[str]] = {ISSUE_NUMBER: ["ai-ready"]}
    install_fake_gh(monkeypatch, comments, labels)

    def scan() -> list[dict]:
        return json.loads(runner.run_command([
            "gh", "issue", "list", "--repo", REPO, "--state", "all",
            "--search", "label:ai-in-progress",
            "--json", "number", "--limit", "50",
        ]))

    # The claim adds `ai-in-progress`; the scan sees it.
    runner.run_command([
        "gh", "issue", "edit", str(ISSUE_NUMBER), "--repo", REPO,
        "--add-label", "ai-in-progress",
    ])
    assert labels[ISSUE_NUMBER] == ["ai-ready", "ai-in-progress"]
    assert scan() == [{"number": ISSUE_NUMBER}]

    # A re-add of the same label is a no-op (idempotent edits).
    runner.run_command([
        "gh", "issue", "edit", str(ISSUE_NUMBER), "--repo", REPO,
        "--add-label", "ai-in-progress",
    ])
    assert labels[ISSUE_NUMBER].count("ai-in-progress") == 1

    # The delivery removes it; the scan no longer sees it.
    runner.run_command([
        "gh", "issue", "edit", str(ISSUE_NUMBER), "--repo", REPO,
        "--add-label", "ai-pr-opened",
        "--remove-label", "ai-in-progress",
    ])
    assert labels[ISSUE_NUMBER] == ["ai-ready", "ai-pr-opened"]
    assert scan() == []

    # A remove-only edit without the label is a no-op (idempotent).
    runner.run_command([
        "gh", "issue", "edit", str(ISSUE_NUMBER), "--repo", REPO,
        "--remove-label", "ai-in-progress",
    ])
    assert labels[ISSUE_NUMBER] == ["ai-ready", "ai-pr-opened"]

    # Without tracked labels the scan answers empty (fresh-claim fakes).
    install_fake_gh(monkeypatch, comments)
    assert scan() == []

    # A non-resume `issue list` scan (the ready queue) answers empty
    # regardless of the tracked state.
    assert json.loads(runner.run_command([
        "gh", "issue", "list", "--repo", REPO, "--state", "open",
        "--search", "label:ai-ready", "--json", "number",
    ])) == []

    # An `issue` subcommand that is neither comment, edit nor list is
    # rejected (like every other unexpected gh command).
    with pytest.raises(AssertionError, match="unexpected gh command"):
        runner.run_command(["gh", "issue", "create", "--repo", REPO])
