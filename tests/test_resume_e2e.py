"""E2E: the review session fixes the same PR in-session (Issues #45, #82).

Real git (local bare origin + clone) plus a fake ``pi`` executable that
behaves like the delivery agent in both modes:

- implement mode (``Run id:`` in the system prompt): writes the
  run-scoped plan artifact (`.orbi/plan.md`, Issue #302 — the run dir
  the Runner creates and excludes before the session starts) and
  commits a real tracked source file — the first delivery (Issue
  #186: the agent stops at the committed delivery; the Runner pushes
  the task branch and opens the PR);
- review mode (system prompt without the run id): Issue #82 — the
  independent review session fixes findings IN THE SAME SESSION: it
  absorbs the latest base (plain ``git merge origin/<base>``, resolves
  the conflict), commits and pushes to the SAME branch, and ends with
  a clean verdict covering the fixed head.

The acceptance criteria proven here:

- main advances on top of an old delivery and edits the SAME file; the
  review session merges the latest main into the ORIGINAL branch,
  resolves the conflict, reruns the push, and the PR keeps the same
  number, head branch, run_id and worktree — no cold-start fixer, no
  third review;
- exactly one PR exists at the end;
- a review session that cannot finish marks the Issue ``ai-blocked``
  and preserves the PR, branch and worktree.
"""
from orbi import config as config_domain
import json
import os
import re
import subprocess
from pathlib import Path

import dataclasses
import pytest

from conftest import git

import orbi.claim as claim
import orbi.review_wait as review_wait
import orbi.runner as runner
import orbi.merge_exec as merge_exec
import orbi.review_merge as review_merge
import orbi.run_state as run_state
from orbi import human_review
from orbi import scene as scene_mod
from seam import resume_deps, seam

from tests.fakes.pi import install_fake_pi
from tests.fakes.telegram import TelegramEndpoint, bind_notify

REPO = "owner/repo"
ISSUE_NUMBER = 45
PR_URL = "https://github.com/owner/repo/pull/45"

FAKE_PI = """#!/usr/bin/env python3
import os, re, subprocess, sys
args = sys.argv[1:]
prompt_arg = args[args.index("--system-prompt") + 1]
# Issue #1634: --system-prompt carries a FILE path; Pi reads the
prompt = (open(prompt_arg, encoding="utf-8").read()
          if os.path.exists(prompt_arg) else prompt_arg)
cwd = os.getcwd()
os.makedirs(os.path.join(cwd, ".pi-session"), exist_ok=True)
match = re.search(r"Run id: `([0-9a-f]{8})`", prompt)
if match is None:
    # Review mode (Issue #82): the independent review session fixes the
    # finding IN THE SAME SESSION — absorb the latest base (plain merge
    # into the SAME branch), resolve the conflict, commit and push, and
    # end with a clean verdict covering the fixed head.
    subprocess.run(["git", "fetch", "origin", "main"], cwd=cwd,
                   check=True, capture_output=True)
    merge = subprocess.run(
        ["git", "merge", "--no-ff", "-m", "merge main (review session)",
         "origin/main"],
        cwd=cwd, capture_output=True,
    )
    if merge.returncode != 0:
        # Conflict: resolve it in this session (never auto-resolved by
        # the runner). The carrier is the tracked source file the fake
        # pi really delivers (Issue #302: the plan artifact left the
        # tracked surface — it lives in the excluded .orbi/ run dir).
        with open(os.path.join(cwd, "impl.py"), "w",
                  encoding="utf-8") as handle:
            handle.write("# impl\\n\\nmerged main\\n")
        subprocess.run(["git", "add", "."], cwd=cwd, check=True,
                       capture_output=True)
        subprocess.run(["git", "commit", "--no-edit"], cwd=cwd,
                       check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "HEAD"], cwd=cwd,
                   check=True, capture_output=True)
    # Issue #591: the verdict carries the pushed head it covers.
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cwd,
                          check=True, capture_output=True,
                          text=True).stdout.strip()
    print('REVIEW_VERDICT ' + '{"verdict": "pass", "head": "%s", '
          '"blockers": 0, "majors": 0, "minors": 0, "findings": []}'
          % head)
    sys.exit(0)
# Implement mode: first delivery.
run_id = match.group(1)
plan = (
    f"<!-- orbi:run={run_id} -->\\n"
    f"# Plan\\n\\nrun_id={run_id}\\n"
)
# The plan artifact lives in the Runner-created .orbi/ run dir (Issue
# #302): excluded from the delivery tree, never committed. The delivery
# itself is a real tracked source file.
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

FAKE_PI_DOCS = """#!/usr/bin/env python3
import os, re, subprocess, sys
args = sys.argv[1:]
prompt_arg = args[args.index("--system-prompt") + 1]
prompt = (open(prompt_arg, encoding="utf-8").read()
          if os.path.exists(prompt_arg) else prompt_arg)
cwd = os.getcwd()
os.makedirs(os.path.join(cwd, ".pi-session"), exist_ok=True)
run_id = re.search(r"Run id: `([0-9a-f]{8})`", prompt).group(1)
os.makedirs(os.path.join(cwd, ".orbi"), exist_ok=True)
with open(os.path.join(cwd, ".orbi", "plan.md"), "w",
          encoding="utf-8") as handle:
    handle.write(f"<!-- orbi:run={run_id} -->\\n# Plan\\n\\nrun_id={run_id}\\n")
# A documentation-only delivery: the checklist's column 2 stays empty
# when CI passed, so the gate asks no person to step in (Issue #1691).
os.makedirs(os.path.join(cwd, "docs"), exist_ok=True)
with open(os.path.join(cwd, "docs", "notes.md"), "w",
          encoding="utf-8") as handle:
    handle.write("# Notes\\n")
for command in (
    ["git", "add", "."],
    ["git", "commit", "-m", f"delivery for run {run_id}"],
):
    subprocess.run(command, cwd=cwd, check=True, capture_output=True)
"""

FAKE_PI_REVIEW_FAILING = """#!/usr/bin/env python3
import os, sys
os.makedirs(os.path.join(os.getcwd(), ".pi-session"), exist_ok=True)
sys.stderr.write("review session could not finish")
sys.exit(3)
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
                    edits: list[list[str]] | None = None,
                    served_comments: list[dict] | None = None,
                    pr: dict | None = None,
                    labels: list[str] | None = None,
                    rollup: list | None = None,
                    fail_checklist_posts: int = 0) -> None:
    """Answer the runner's ``gh`` calls; capture comments and label edits.

    ``gh pr list`` answers with the local HEAD as ``headRefOid`` and a PR
    body carrying the marker of the run id embedded in the task branch.
    ``gh pr view`` answers the merge gate (state/mergeable/headRefOid =
    local HEAD) and, once ``pr["merged"]`` is set, the confirm_merged
    shape (MERGED + mergeCommit = the merged head). ``fail_checklist_posts``
    makes that many human-review checklist writes fail transiently
    (Issue #2336: the PR stays open, only the artifact is lost).
    ``gh pr merge``
    lands the head on origin/main like real GitHub (a merge commit in a
    throwaway clone when the base advanced in the meantime). ``gh issue
    view --json comments`` returns the captured comment history in the
    production shape (a top-level object with a ``.comments`` array;
    every comment names the maintainer's author identity, which the trust
    decision reads — Issue #1806 — and the permission endpoint answers,
    which is how the resume scene is recovered after a
    ``gh pr view --json state,statusCheckRollup`` read answers with
    ``rollup`` as the PR head's checks (Issue #1691: an empty checklist
    column 2 needs a passing CI result) and with no rollup otherwise.
    Pass ``served_comments`` to serve a fixed comment history
    (e.g. public comments) instead of the captured one.
    """
    comment_ids: list[int] = []
    # Issue #2299: the author of each comment this fake recorded. The
    # engine's own comments are authored by the runner account the identity
    # below pins (`orbi-bot`); anything a test pre-seeds is the maintainer's.
    # The opened-PR scan pairs a live run by ACCOUNT, so a fake that named
    # the engine's own started comment after somebody else would report
    # "another executor is live" on every scene.
    engine_comment_ids: set[int] = set()
    if pr is None:
        pr = {"state": "OPEN", "merged": False}
    if labels is None:
        labels = ["ai-pr-opened"]
    real_run = runner.run_command

    def fake_run(command, **kwargs):
        nonlocal fail_checklist_posts
        if command[:1] == ["gh"]:
            if command[1] == "issue":
                if command[2] == "comment":
                    if (fail_checklist_posts
                            and human_review.CHECKLIST_MARKER in command[-1]):
                        fail_checklist_posts -= 1
                        raise RuntimeError("temporary comment outage")
                    comment_ids.append(len(comments) + 1)
                    engine_comment_ids.add(len(comments) + 1)
                    comments.append(command[-1])
                    return ""
                if command[2] == "edit":
                    if edits is not None:
                        edits.append(command)
                    if "--add-label" in command:
                        label = command[command.index("--add-label") + 1]
                        if label not in labels:
                            labels.append(label)
                    if "--remove-label" in command:
                        label = command[command.index("--remove-label") + 1]
                        if label in labels:
                            labels.remove(label)
                    return ""
                if command[2] == "view":
                    if command[-1] == "state":
                        # The pre-PR closeout reads the source Issue
                        # state (Issue #746): open in these scenes.
                        return json.dumps({"state": "OPEN"})
                    if command[-1] == "labels":
                        return json.dumps({
                            "labels": [{"name": name} for name in labels],
                        })
                    if command[-1] == "title":
                        # The notification title read (Issue #1684).
                        return json.dumps({
                            "title": "Continue fixing the same PR",
                        })
                    if served_comments is not None:
                        return json.dumps({"comments": served_comments})
                    return json.dumps({
                        "comments": [
                            {"id": comment_id, "body": body,
                             "authorAssociation": "OWNER",
                             # Issue #1806: the trust decision reads the
                             # author's repository permission, so the
                             # maintainer's comments name a writer (the
                             # endpoint below answers); the engine's own
                             # carry the runner account (Issue #2299).
                             "author": {"login": (
                                 "orbi-bot"
                                 if comment_id in engine_comment_ids
                                 else "maintainer"
                             )}}
                            for comment_id, body in zip(
                                comment_ids, comments,
                            )
                        ],
                    })
                if command[2] == "list":
                    # One shared open-Issue read feeds every scan (Issue
                    # #2743); this scene serves the opened-PR Issue.
                    if any(arg.startswith("label:ai-ready,")
                           for arg in command):
                        return json.dumps([{
                            "number": ISSUE_NUMBER,
                            "title": "Continue fixing the same PR",
                            "state": "OPEN",
                            "body": "",
                            "url": f"https://github.com/{REPO}/issues/{ISSUE_NUMBER}",
                            "labels": [
                                {"name": name} for name in labels
                            ],
                        }])
                    return "[]"
                return ""
            if command[1] == "api":
                if command[2:4] == ["--method", "PUT"]:
                    # Issues #2369/#2426: the whole-set label replacement,
                    # which IS the observable result of a label change.
                    new_labels = [
                        value[len("labels[]="):] for value in command
                        if value.startswith("labels[]=")
                    ]
                    labels[:] = new_labels
                    if edits is not None:
                        edits.append(new_labels)
                    return json.dumps([
                        {"name": name} for name in new_labels
                    ])
                if "/collaborators/" in command[2]:
                    # Issue #1806: the author's repository permission.
                    login = command[2].rsplit("/", 2)[-2]
                    permission = (
                        "none" if login in {"drive-by", "stranger"}
                        else "admin"
                    )
                    return json.dumps({
                        "permission": permission,
                        "role_name": permission,
                    })
                if "check-runs" in command[2]:
                    return json.dumps([{
                        "name": "tests", "status": "completed",
                        "conclusion": "success",
                    }])
                # The ONE paginated Issue-comment read (Issue #2406)
                # serves the scene history and the progress publisher's
                # tracked comment from the same store.
                if command[2].endswith("/comments") and "--method" not in command:
                    history = served_comments if served_comments is not None else [
                        {"id": comment_id, "body": body,
                         "authorAssociation": "OWNER",
                         "author": {"login": (
                             "orbi-bot"
                             if comment_id in engine_comment_ids
                             else "maintainer"
                         )}}
                        for comment_id, body in zip(comment_ids, comments)
                    ]
                    progress = [
                        {"id": comment_id, "body": body}
                        for comment_id, body in zip(comment_ids, comments)
                    ]
                    return json.dumps([[*history, *progress]])
                # The progress publisher (Issue #18) keeps the single
                # per-run comment via gh api: list (GET), create (POST),
                # update (PATCH). Comments are tracked by id like the
                # real API, so a PATCH updates the exact comment;
                # `comments` stays the chronological body history.
                if "--method" in command:
                    method = command[command.index("--method") + 1]
                    body = command[command.index("--field") + 1][
                        len("body="):]
                    if method == "POST":
                        comment_id = len(comments) + 1
                        comment_ids.append(comment_id)
                        engine_comment_ids.add(comment_id)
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
                if command[2] == "comment":
                    # Issue #50: the failure comment is written to the
                    # PR too (the same body as the Issue comment).
                    comment_ids.append(len(comments) + 1)
                    engine_comment_ids.add(len(comments) + 1)
                    comments.append(command[-1])
                    return ""
                if command[2] == "view":
                    if rollup is not None and "statusCheckRollup" in \
                            command[-1]:
                        return json.dumps({
                            "state": pr["state"],
                            "statusCheckRollup": rollup,
                        })
                    cwd = kwargs.get("cwd")
                    if cwd is None:
                        # `pr_state` only needs the state (no git).
                        return json.dumps({"state": pr["state"]})
                    head = real_run(
                        ["git", "rev-parse", "HEAD"], cwd=cwd,
                    )
                    if pr["merged"]:
                        return json.dumps({
                            "state": "MERGED",
                            "mergedAt": "2026-08-26T00:00:00Z",
                            "mergeCommit": {"oid": pr["merged_head"]},
                        })
                    return json.dumps({
                        "state": pr["state"],
                        "mergeable": "MERGEABLE",
                        "headRefOid": head,
                    })
                if command[2] == "merge":
                    # Land the head on origin/main like real GitHub: a
                    # merge commit in a throwaway clone (the base may
                    # have advanced in the meantime).
                    import tempfile
                    head = real_run(
                        ["git", "rev-parse", "HEAD"], cwd=kwargs["cwd"],
                    )
                    with tempfile.TemporaryDirectory() as td:
                        real_run(
                            ["git", "clone",
                             real_run(["git", "remote", "get-url",
                                       "origin"], cwd=kwargs["cwd"]),
                             td],
                        )
                        real_run(["git", "config", "user.email",
                                  "pilot@test.local"], cwd=Path(td))
                        real_run(["git", "config", "user.name", "Pilot"],
                                 cwd=Path(td))
                        real_run(["git", "fetch", "origin"], cwd=Path(td))
                        real_run(["git", "merge", "--no-ff",
                                  "-m", "Merge PR (fake)", head],
                                 cwd=Path(td))
                        real_run(["git", "push", "origin",
                                  "HEAD:main"], cwd=Path(td))
                    pr["merged"] = True
                    pr["merged_head"] = head
                    return ""
                branch = command[command.index("--head") + 1]
                run_id = runner.current_run_id() or "a1b2c3d4"
                head = real_run(
                    ["git", "rev-parse", "HEAD"], cwd=kwargs["cwd"],
                )
                base_oid = real_run(
                    ["git", "rev-parse", "origin/main"], cwd=kwargs["cwd"],
                )
                return json.dumps([{
                    "number": ISSUE_NUMBER,
                    "url": PR_URL,
                    "baseRefName": "main",
                    "baseRefOid": base_oid,
                    "headRefName": branch,
                    "headRefOid": head,
                    "headRepository": {
                        "name": REPO.split("/")[1],
                    },
                    "headRepositoryOwner": {
                        "login": REPO.split("/")[0],
                    },
                    "body": (
                        f"<!-- orbi:run={run_id} -->\n\n"
                        f"Fixes #{ISSUE_NUMBER}\n\n"
                        f"Plan for {branch}"
                    ),
                }])
            raise AssertionError(f"unexpected gh command: {command}")
        return real_run(command, **kwargs)

    # Issue #1806 keeps the runner's own account as the second trust
    # channel; the fallback resolves it through `gh auth status`, which
    # this fake does not model, so the identity is pinned to the runner
    # bot it posts as.
    monkeypatch.setattr(
        seam, "authenticated_github_login", lambda: "orbi-bot",
    )
    monkeypatch.setattr(seam, "run_command", fake_run)


def write_prompt(tmp_path: Path) -> Path:
    prompt = tmp_path / "prompt.md"
    prompt.write_text(
        "You are the delivery agent.\n"
        "- Delivery base branch: `{{BASE_BRANCH}}`\n"
        "- Delivery base SHA: `{{BASE_SHA}}`\n"
        "- Run id: `{{RUN_ID}}`\n",
        encoding="utf-8",
    )
    # validate_config requires the review prompt to exist as well (the
    # Runner runs the independent review itself). The review prompt
    # carries NO `Run id:` line: the fake pi uses that to tell review
    # mode (Issue #82: the review session fixes in the same session)
    # from implement mode.
    (tmp_path / "prompt_review.md").write_text("review", encoding="utf-8")
    return prompt


def config_for(clone: Path, tmp_path: Path) -> dict:
    return config_domain.RunnerConfig(repo_dir=clone, prompt=write_prompt(tmp_path), prompt_review=Path(tmp_path) / "prompt_review.md", base_branch="main", source_repos=(REPO,), workspace_root=tmp_path, context_files=(), skills=())


def issue() -> dict:
    return {
        "number": ISSUE_NUMBER,
        "title": "Continue fixing the same PR",
        "body": "body",
    }


def worktree_for(clone: Path, run_id: str) -> Path:
    return (
        clone / ".worktrees"
        / f"orbi-{REPO.replace('/', '-')}-issue-{ISSUE_NUMBER}-{run_id}"
    )


def test_fake_gh_answers_other_commands_and_rejects_unknown(monkeypatch):
    comments: list[str] = []
    edits: list[list[str]] = []
    install_fake_gh(monkeypatch, comments, edits)
    # A non-resumable issue list answers with an empty queue...
    assert runner.run_command([
        "gh", "issue", "list", "--repo", REPO, "--state", "open",
        "--search", "label:ai-ready", "--json", "number", "--limit", "1",
    ]) == "[]"
    # ...other issue subcommands fall through to the empty answer...
    assert runner.run_command(
        ["gh", "issue", "status", "--repo", REPO],
    ) == ""
    # ...and anything outside issue/pr is rejected.
    with pytest.raises(AssertionError, match="unexpected gh command"):
        runner.run_command(["gh", "release", "list"])


def test_fake_gh_ignores_unknown_api_methods(monkeypatch):
    # The runner only POSTs and PATCHes comments via gh api; any other
    # method answers with the comment list (no crash).
    comments: list[str] = []
    install_fake_gh(monkeypatch, comments)
    raw = runner.run_command(
        ["gh", "api", "repos/owner/repo/issues/45/comments",
         "--method", "DELETE", "--field", "body=x"],
    )
    assert json.loads(raw) == []


def test_e2e_base_advances_and_review_fixes_the_same_pr_in_session(
    allow_external_commands,
    clone, tmp_path, monkeypatch, caplog,
):
    """Issue #82: when the base advances with a conflict, the review
    session absorbs the latest base IN THE SAME SESSION (no cold-start
    fixer, no third review), pushes the fixed head, and the runner
    re-freezes and merges the SAME PR."""
    comments: list[str] = []
    pr = {"state": "OPEN", "merged": False}
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI)
    install_fake_gh(monkeypatch, comments, pr=pr)
    caplog.set_level("INFO")
    config = config_for(clone, tmp_path)

    # ---- First delivery: PR A is opened on the old base.
    result = runner.process_issue(issue(), config, REPO)
    assert result.url == PR_URL
    run_id = runner.current_run_id()
    assert re.fullmatch(r"[0-9a-f]{8}", run_id)
    branch = f"orbi/{REPO.replace('/', '-')}-issue-{ISSUE_NUMBER}"
    worktree = worktree_for(clone, run_id)
    assert worktree.is_dir()
    # The started Pi scene comment is posted first; the live progress
    # comment and unaffected milestones follow, then the opened PR scene.
    started = comments[0]
    opened = comments[3]
    assert "Orbi started Pi:" in started
    assert f"Orbi opened PR: {PR_URL}" in opened
    assert f"run_id={run_id}" in opened

    # ---- origin/main advances and edits the SAME tracked source file
    #      the delivery carries (impl.py — Issue #302: the conflict
    #      carrier is real tracked code, never the excluded plan
    #      artifact).
    (clone / "impl.py").write_text(
        "main edited impl.py after the PR was opened\n", encoding="utf-8",
    )
    git(clone, "add", ".")
    git(clone, "commit", "-m", "main advances with a conflicting edit")
    git(clone, "push", "origin", "main")
    origin_main = git(clone, "rev-parse", "origin/main")

    # The delivery is now behind: the frozen base is not the latest main.
    assert origin_main not in git(worktree, "log", "--format=%H")

    # ---- Resume: the next tick recovers the scene from the Issue
    #      comments and runs the SAME independent review on the
    #      ORIGINAL worktree (Issue #82: no cold-start fixer).
    resumed, scene = claim.pick_resumable_delivery(
        REPO, tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    )
    assert scene is not None
    # The scene carries only what the runner cannot derive itself;
    # branch and worktree are derived from config + issue + run id.
    base_sha = re.search(r"- base_sha: ([0-9a-f]{40})", opened).group(1)
    # Issue #2053: the recovered scene is the parsed `Scene` value, with
    # the scene comment's `createdAt` beside it.
    assert scene.parsed == scene_mod.Scene(
        run_id=run_id,
        base_branch="main",
        base_sha=base_sha,
        pr_url=PR_URL,
        # Issue #788: the scene carries the review-round counter (0 when
        # the PR opens).
        review_round=0,
    )
    assert scene.scene_at is None
    assert runner.task_branch(REPO, ISSUE_NUMBER, run_id) == branch
    assert runner.worktree_path(
        config.repo_dir, REPO, ISSUE_NUMBER, run_id,
    ) == worktree

    # The dispatch binds the scene's run id and enters the delivery
    # wait, which runs the independent review of the frozen PR.
    runner.set_run_id(run_id)
    review_config = dataclasses.replace(
        config,
        base_sha=scene.parsed.base_sha,
        run_id=scene.parsed.run_id,
    )
    def _review_once(review_record=None, body_sha=None):
        return review_merge.review_and_merge_if_clean(
            worktree, branch, "main", review_config, REPO, ISSUE_NUMBER,
            title=issue()["title"],
            # Issue #101: the step derives the priority from the scanned
            # issue's labels (no extra gh call).
            priority=runner.issue_priority(issue()),
            scene=scene,
            review_record=review_record,
            issue_body_sha256=body_sha,
        )

    # Issue #1626: the review session pushes its in-session fix, so THIS
    # tick defers and records the reviewed head; the next tick merges the
    # record without another review session.
    assert _review_once() is False
    record = review_wait.read_reviewed(worktree)
    assert record is not None
    assert record[0] == git(worktree, "rev-parse", "HEAD")
    merged = _review_once(review_record=record, body_sha=record[1])
    assert merged is True
    assert pr["merged"] is True

    # The same run id is bound for the whole resumed attempt.
    assert runner.current_run_id() == run_id

    # The latest base was merged into the ORIGINAL branch by the review
    # session: the head contains both the delivery work and the new
    # main commit.
    head = git(worktree, "rev-parse", "HEAD")
    assert origin_main in git(worktree, "log", "--format=%H", head)
    assert git(worktree, "branch", "--show-current") == branch
    # The conflict was resolved by the review session, not
    # auto-resolved.
    assert "merged main" in (worktree / "impl.py").read_text(
        encoding="utf-8",
    )

    # The SAME PR updated: exactly one open PR for the head branch, and
    # its head is the new local HEAD (pushed by the review session).
    raw = runner.run_command([
        "gh", "pr", "list", "--state", "open", "--head", branch,
        "--json", "url,baseRefName,headRefOid", "--limit", "2",
    ], cwd=worktree)
    prs = json.loads(raw)
    assert len(prs) == 1
    assert prs[0]["url"] == PR_URL
    assert prs[0]["headRefOid"] == head

    # The runner merged the RE-FROZEN head (the fixed one), not the
    # frozen head: origin/main carries the in-session fix.
    assert pr["merged_head"] == head
    assert origin_main in git(
        clone, "log", "--format=%H", "origin/main",
    )

    # Every journal line of the resumed attempt carries the same run id.
    for message in caplog.messages:
        assert message.startswith(f"[{run_id}]"), message

    # One PR, one branch, one worktree, one run id: nothing was
    # recreated. Four comments from the first delivery (started Pi,
    # progress, plan ready milestone, opened PR) plus two from the
    # review (merged milestone, merged PR comment).
    assert len(comments) == 6
    merged_comment = [
        body for body in comments
        if "Orbi merged PR:" in body
    ]
    assert merged_comment
    assert f"<!-- orbi:run={run_id} -->" in merged_comment[0]
    assert git(worktree, "branch", "--show-current") == branch
    assert worktree.is_dir()


def test_e2e_pr_opened_without_fix_needed_never_starts_a_fixer(
    clone, tmp_path, monkeypatch, caplog,
):
    """Round-5 review (Major 1) + Issue #70: a clean PR that is simply
    awaiting review (`ai-pr-opened`, no `ai-fix-needed`, no finding, no
    base conflict) must NOT be sent to the Fixer. The next tick resumes
    the SAME delivery through the resumable scan (which now also
    covers `ai-pr-opened`) and sends it straight to the delivery wait
    (independent review) — no fixer, no fresh claim, no second Pi.
    Issue #178: the resumed delivery is in flight from the verified PR
    on, so the tick writes no label at all (Issue #2357) and starts no
    comment — the round keeps `ai-pr-opened`."""
    comments: list[str] = []
    edits: list[list[str]] = []
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI)
    install_fake_gh(monkeypatch, comments, edits)
    caplog.set_level("INFO")
    config = config_for(clone, tmp_path)

    # First delivery: PR A is opened; the Issue is now awaiting review.
    result = runner.process_issue(issue(), config, REPO)
    assert result.url == PR_URL
    run_id = runner.current_run_id()
    worktree = worktree_for(clone, run_id)
    head_before = git(worktree, "rev-parse", "HEAD")
    edits_before = len(edits)
    comments_before = len(comments)

    # The next tick: the resumable scan now also covers `ai-pr-opened`
    # (Issue #70), so the stranded delivery is found and its scene is
    # recovered; the dispatch verifies the open PR BEFORE any git/Pi
    # mutation (Issue #89: the pre-#82 resume check, restored — the
    # wait receives the verified URL, never the comment string) and
    # then sends it straight to the delivery wait (independent review)
    # — no fixer, no fresh claim (Issue #82). The gh calls of the
    # awaiting-review tick: the opened-PR scan (fix-needed OR
    # pr-opened) finds the stranded delivery, the scene is recovered
    # from the comment history, the Issue #1473 CI read answers the
    # candidate's PR state + rollup (completed/success — the resumed
    # candidate is not CI-pending), the resume verification reads the
    # open PR of the derived branch and writes NO label (the round keeps
    # `ai-pr-opened`, Issue #2357) — then the wait (stubbed below) takes
    # over. The in-flight and ready scans never run (the delivery is
    # resumed, so nothing is claimed), and the fake rejects anything else.
    def fake_run(command, **kwargs):
        if command[:1] == ["git"]:
            # The resume verification reads the derived worktree's
            # branch and HEAD (real git, real worktree).
            return subprocess.run(
                command, cwd=kwargs.get("cwd"), capture_output=True,
                text=True, check=True,
            ).stdout.strip()
        if (command[0] == "gh" and command[1] == "api"
                and "/collaborators/" in command[2]):
            # Issue #1806: the author's repository permission.
            login = command[2].rsplit("/", 2)[-2]
            permission = (
                "none" if login in {"drive-by", "stranger"} else "admin"
            )
            return json.dumps({
                "permission": permission, "role_name": permission,
            })
        if (command[0] == "gh" and command[1] == "api"
                and command[2].endswith("/comments")
                and "--method" not in command):
            # The ONE paginated Issue-comment read (Issue #2406).
            return json.dumps([[
                {"id": i + 1, "body": body,
                 "authorAssociation": "OWNER",
                 "author": {"login": "orbi-bot"}}
                for i, body in enumerate(comments)
            ]])
        if command[:1] == ["gh"] and command[1] == "issue":
            if command[2] == "list":
                search = " ".join(command)
                if "label:ai-ready," in search:
                    return json.dumps([{
                        "number": ISSUE_NUMBER,
                        "title": "Continue fixing the same PR",
                        "state": "OPEN",
                        "body": "",
                        "url": f"https://github.com/{REPO}/issues/{ISSUE_NUMBER}",
                        "labels": [{"name": "ai-pr-opened"}],
                    }])
                raise AssertionError(f"unexpected command: {command}")
            if command[2] == "view":
                return json.dumps({
                    "comments": [
                        {"id": i + 1, "body": body,
                         "authorAssociation": "OWNER",
                         # Issue #1806: the trust decision reads the
                         # author's repository permission. Every comment
                         # here was written by the engine, so they carry
                         # the runner account the fake pins below: the
                         # opened-PR scan pairs a live run by ACCOUNT
                         # (Issue #2299), and naming the engine's own
                         # started comment after somebody else would read
                         # as another executor's live run.
                         "author": {"login": "orbi-bot"}}
                        for i, body in enumerate(comments)
                    ],
                })
            if command[2] == "edit":
                # Issue #2357: a resumed round writes no label.
                edits.append(command)
                return ""
        if command[1] == "pr" and command[2] == "view":
            # Issue #1473: the resumable scan reads the candidate's PR
            # state and check rollup before resuming it. A
            # completed/success rollup is the normal resume branch;
            # this fake answers it explicitly instead of letting the
            # call raise into the read-failure fallback.
            return json.dumps({
                "state": "OPEN",
                "statusCheckRollup": [
                    {"name": "tests", "status": "COMPLETED",
                     "conclusion": "SUCCESS"},
                ],
            })
        if command[:2] == ["gh", "pr"] and command[2] == "list":
            # The resume verification (Issue #89): exactly one open PR
            # of the derived branch, in the source repo, on the
            # configured base, carrying the run marker and the Fixes
            # keyword, with the scene's exact URL. The verification
            # always queries by head branch; anything else is
            # rejected.
            if "--head" not in command:
                raise AssertionError(f"unexpected command: {command}")
            branch = command[command.index("--head") + 1]
            run_id = runner.current_run_id() or "a1b2c3d4"
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=kwargs["cwd"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            return json.dumps([{
                "number": ISSUE_NUMBER,
                "url": PR_URL,
                "baseRefName": "main",
                "headRefName": branch,
                "headRefOid": head,
                "headRepository": {"name": REPO.split("/")[1]},
                "headRepositoryOwner": {"login": REPO.split("/")[0]},
                "body": (
                    f"<!-- orbi:run={run_id} -->\n\n"
                    f"Fixes #{ISSUE_NUMBER}\n\nPlan for {branch}"
                ),
            }])
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(seam, "run_command", fake_run)
    # The delivery wait (slot held until merge, Issue #39) is out of
    # scope here: this test proves the awaiting-review tick resumes the
    # review of the SAME PR without starting a fixer, so the wait is
    # stubbed.
    waits = []
    monkeypatch.setattr(
        runner, "delivery_step",
        lambda *args, **kwargs: waits.append((args, kwargs)),
    )
    prompt = write_prompt(tmp_path)
    config_path = tmp_path / "orbi.toml"
    review_prompt = tmp_path / "prompt_review.md"
    config_path.write_text(
        f'source_repos = ["{REPO}"]\n'
        f'repo_dir = "{clone}"\n'
        f'workspace_root = "{tmp_path}"\n'
        f'prompt = "{prompt}"\n'
        f'prompt_review = "{review_prompt}"\n',
        encoding="utf-8",
    )
    assert runner.main(["--config", str(config_path)]) == 0
    # The stranded delivery's own PR is the one that is waited on
    # (the fresh-claim path never ran: no ready Issue was claimed):
    # the URL that the resume verification (Issue #89) verified.
    assert waits[0][0][0] == PR_URL
    assert waits[0][0][1]["number"] == ISSUE_NUMBER
    # No fixer ran: the delivery HEAD is unchanged, no comment touched
    # the delivery Issue and NO label was written during the
    # awaiting-review tick — the resumed round keeps `ai-pr-opened`
    # (no ai-in-progress backfill, Issue #2357).
    assert git(worktree, "rev-parse", "HEAD") == head_before
    assert edits[edits_before:] == []
    assert len(comments) == comments_before
    assert not any("fixed PR" in c for c in comments)
    # The awaiting-review fake rejects anything but the issue scans.
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run(["gh", "pr", "list"])
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run([
            "gh", "issue", "list", "--repo", REPO, "--state", "open",
            "--search", "label:ai-blocked", "--json", "number",
        ])
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run(["gh", "issue", "create", "--repo", REPO])


def test_e2e_public_comment_scene_is_never_resumed(
    clone, tmp_path, monkeypatch,
):
    """BLOCKER (F1): a public comment (authorAssociation=NONE) that
    carries a perfectly formatted scene — pointing at an arbitrary local
    worktree and branch — must never become the recovery scene. The
    runner does not follow the attacker's scene: it marks the Issue
    `ai-blocked` with the concrete reason and continues the tick (Issue
    #672), without touching any git state or starting a fixer."""
    comments: list[str] = []
    edits: list[list[str]] = []
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI)
    install_fake_gh(
        monkeypatch, comments, edits,
        served_comments=[{
            "body": (
                "<!-- orbi:run=a1b2c3d4 -->\n"
                "Orbi opened PR: "
                "https://github.com/owner/repo/pull/999 "
                "(base_branch=main base_sha=abc123def456 "
                "run_id=a1b2c3d4 branch=orbi/owner-repo-issue-45-"
                "a1b2c3d4 worktree=/tmp/attacker-controlled-worktree)"
            ),
            "authorAssociation": "NONE",
            "author": {"login": "drive-by"},
        }],
    )

    # The Issue looks resumable (ai-pr-opened, open), but its only
    # scene comment is public: no resume from it, no git work, no
    # fixer — the Issue is marked ai-blocked instead, and the scan
    # returns None so the tick continues.
    assert claim.pick_resumable_delivery(
        REPO, tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    ) is None
    # The blocked transition happened (ONE whole-set replacement ending on
    # ai-blocked alone, Issue #2426) and the failure comment names the
    # reason...
    assert ["ai-blocked"] in edits
    assert len(comments) == 1
    assert "Orbi failed:" in comments[0]
    assert "trusted" in comments[0]
    # ...but the attacker's scene was never followed: no merge, no push,
    # no worktree touched, no fixer comment.
    assert not any("fixed PR" in c for c in comments)
    assert not any("merge" in " ".join(e) for e in edits)


def test_e2e_review_failure_keeps_pr_and_stays_fix_needed(
    clone, tmp_path, monkeypatch, caplog,
):
    """Issue #82 + #50: a review session that cannot finish (the Pi
    fails, the fix is not verifiable) is a RECOVERABLE failure: the
    Issue is marked ``ai-fix-needed`` (never ``ai-blocked``) and the
    PR, branch and worktree are preserved (never deleted, never
    force-pushed, never re-claimed); the failure comment (Issue AND
    PR) carries the run marker, the concrete error and the full
    scene, and the next timer resumes the same run, branch, worktree
    and PR."""
    comments: list[str] = []
    edits: list[list[str]] = []
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI)
    install_fake_gh(monkeypatch, comments, edits)
    caplog.set_level("INFO")
    config = config_for(clone, tmp_path)

    result = runner.process_issue(issue(), config, REPO)
    assert result.url == PR_URL
    run_id = runner.current_run_id()
    branch = f"orbi/{REPO.replace('/', '-')}-issue-{ISSUE_NUMBER}"
    worktree = worktree_for(clone, run_id)

    # The review session cannot finish (the Pi fails): the delivery
    # wait keeps the Issue in the automatic fix loop (ai-fix-needed).
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI_REVIEW_FAILING)
    runner.set_run_id(run_id)
    runner.delivery_step(result.url, issue(), config, REPO)

    # The Issue is marked ai-fix-needed (leaving the opened-PR state) in
    # ONE whole-set replacement (Issue #2426) — never ai-blocked (#50) ...
    assert ["ai-fix-needed"] in edits
    assert not any("ai-blocked" in edit for edit in edits)
    # ...the PR, branch and worktree are all preserved (never deleted,
    # never force-pushed).
    assert worktree.is_dir()
    assert git(worktree, "branch", "--show-current") == branch
    # The failure report is written to the Issue AND the PR (the last
    # two issue comments: the failure, then the fix-needed milestone;
    # the progress comment is PATCHed in place, never re-posted).
    failure = comments[-2]
    assert "Orbi needs a fix:" in failure
    assert "the delivery command failed" in failure
    assert "Command [" not in failure
    assert "exit_code=3" in failure
    assert f"<!-- orbi:run={run_id} -->" in failure
    assert f"branch: `{branch}`" in failure
    assert "worktree: `local runner worktree`" in failure
    fix_needed = comments[-1]
    assert "Orbi: fix needed" in fix_needed
    assert f"<!-- orbi:run={run_id} -->" in fix_needed


def test_e2e_pr_closed_while_fix_needed_removes_leftover_label(
    clone, tmp_path, monkeypatch, caplog,
):
    """Issue #82: a PR closed without a merge while the Issue awaits
    the next review session (`ai-fix-needed`) is terminal: the Issue
    is marked `ai-blocked` and the leftover `ai-fix-needed` label is
    removed too, so the terminal state is `ai-blocked` alone."""
    comments: list[str] = []
    edits: list[list[str]] = []
    labels = ["ai-pr-opened"]
    pr = {"state": "OPEN", "merged": False}
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI)
    install_fake_gh(
        monkeypatch, comments, edits, pr=pr, labels=labels,
    )
    caplog.set_level("INFO")
    config = config_for(clone, tmp_path)

    result = runner.process_issue(issue(), config, REPO)
    assert result.url == PR_URL
    run_id = runner.current_run_id()

    # The review found a finding the session could not fix: the Issue
    # awaits the next review session.
    assert "ai-pr-opened" in labels
    labels.remove("ai-pr-opened")
    labels.append("ai-fix-needed")
    # The PR is closed WITHOUT a merge while in that state.
    pr["state"] = "CLOSED"

    runner.set_run_id(run_id)
    runner.delivery_step(result.url, issue(), config, REPO)

    # The Issue is marked ai-blocked; the blocked patch clears every
    # delivery-state label that is present — here only `ai-fix-needed`
    # (the delivery was awaiting the next review session) — in ONE
    # whole-set write (Issue #2426), so the change cannot half-apply.
    assert edits[-1] == ["ai-blocked"]
    # The terminal state is ai-blocked alone.
    assert labels == ["ai-blocked"]
    # The failure comment carries the run marker.
    failure = [
        body for body in comments if "Orbi failed:" in body
    ]
    assert failure
    assert f"<!-- orbi:run={run_id} -->" in failure[0]
    assert "closed without a merge" in failure[0]


def test_e2e_human_review_gate_posts_the_checklist_once_and_holds(
    clone, tmp_path, monkeypatch, caplog,
):
    """Issue #763: with the gate on and a non-empty column 2, the
    delivery posts its acceptance checklist ONCE at PR-open; the review
    round then holds BEFORE any session — the ticket returns to
    `ai-ready`, the PR stays open and unmerged, and the reviewer Pi
    never runs. The next tick costs one label read."""
    comments: list[str] = []
    edits: list[list[str]] = []
    labels = ["ai-pr-opened"]
    pr = {"state": "OPEN", "merged": False}
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI)
    install_fake_gh(
        monkeypatch, comments, edits, pr=pr, labels=labels,
    )
    caplog.set_level("INFO")
    config = dataclasses.replace(
        config_for(clone, tmp_path), human_review_gate=True,
    )

    result = runner.process_issue(issue(), config, REPO)
    assert result.url == PR_URL
    run_id = runner.current_run_id()
    checklists = [
        body for body in comments
        if human_review.CHECKLIST_MARKER in body
    ]
    assert len(checklists) == 1
    # The fake delivery changes impl.py (non-test source): the intent
    # item fires, and the checklist carries the run correlation.
    # The checklist follows the run's message language (Issue #1660);
    # this run binds the default (`en`).
    assert "Intent judgment" in checklists[0]
    assert f"run_id={run_id}" in checklists[0]

    # The delivery wait holds at the gate: one label read, no label write
    # (the claim already removed the queue entry, #2309), no review
    # session, the slot released.
    runner.delivery_step(result.url, issue(), config, REPO)
    assert set(labels) == {"ai-pr-opened"}
    assert "ai-fix-needed" not in labels
    assert pr["merged"] is False
    worktree = worktree_for(clone, run_id)
    # The reviewer session never ran: the delivered file is untouched.
    assert "merged main" not in (worktree / "impl.py").read_text(
        encoding="utf-8",
    )
    # The checklist was posted exactly once (no re-post while waiting).
    checklists = [
        body for body in comments
        if human_review.CHECKLIST_MARKER in body
    ]
    assert len(checklists) == 1
    assert "human_review_waiting" in caplog.text


@pytest.mark.parametrize("seed", [
    # A ticket claimed before the upgrade still carries the queue label: the
    # REAL PR-opened transition of `process_issue` removes it here (Issue
    # #2309), and the waiting ticks that follow write nothing.
    ["ai-ready", "ai-pr-opened"],
    # The normal case: the claim removed it, so a waiting tick writes
    # nothing at all.
    ["ai-pr-opened"],
])
def test_e2e_human_review_wait_sends_one_needs_you_message(
    clone, tmp_path, monkeypatch, seed,
):
    """Issue #1691: with the gate on and a non-empty column 2, the PR-open
    tick sends ONE "waiting for your review" message (status, Issue line,
    link, compact help line — Issue #2289) next to the checklist; two
    more gate ticks add
    nothing. The label patch is not the trigger, so the message arrives
    whatever labels the delivery carries. The wire is the local recording
    endpoint from #1673."""
    comments: list[str] = []
    edits: list[list[str]] = []
    labels = list(seed)
    pr = {"state": "OPEN", "merged": False}
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI)
    install_fake_gh(monkeypatch, comments, edits, pr=pr, labels=labels)
    config = dataclasses.replace(
        config_for(clone, tmp_path), human_review_gate=True,
    )
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind_notify(
            monkeypatch,
            # The message state only: the merged-PR scan tick_start also
            # runs is the tick preflight's step, covered by its own tests.
            dataclasses.replace(
                config, telegram_chat_id="-1001234567890", source_repos=(),
            ),
            "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ",
        )
        result = runner.process_issue(issue(), config, REPO)
        assert result.url == PR_URL
        # The checklist block sends the wait message when the PR opens.
        assert endpoint.texts() == [
            "Orbi · Needs your attention: Waiting for your review\n"
            f"{REPO}#{ISSUE_NUMBER} Continue fixing the same PR\n"
            f"https://github.com/{REPO}/issues/{ISSUE_NUMBER}\n"
            "Help: https://t.me/+kJRTTpFGBRU0M2Y9"
        ]
        # Two gate ticks hold the delivery; no message is sent again. The
        # first may clear a pre-upgrade queue label, the second writes
        # nothing at all (Issue #2309).
        for tick in range(2):
            edits_before = len(edits)
            runner.delivery_step(result.url, issue(), config, REPO)
            assert set(labels) == {"ai-pr-opened"}
            if tick:
                assert len(edits) == edits_before
            assert pr["merged"] is False
        assert len(endpoint.texts()) == 1


def test_e2e_human_review_column2_empty_posts_the_checklist_and_no_message(
    clone, tmp_path, monkeypatch,
):
    """Issue #1691 acceptance 2: with the gate on, a passing CI rollup and
    a docs-only delivery, column 2 is empty — nobody has to confirm
    anything, so the checklist is posted and NO message is sent."""
    comments: list[str] = []
    pr = {"state": "OPEN", "merged": False}
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI_DOCS)
    install_fake_gh(
        monkeypatch, comments, pr=pr,
        labels=["ai-ready", "ai-pr-opened"],
        rollup=[{"name": "tests", "status": "COMPLETED",
                 "conclusion": "SUCCESS"}],
    )
    config = dataclasses.replace(
        config_for(clone, tmp_path), human_review_gate=True,
    )
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind_notify(
            monkeypatch,
            # The message state only: the merged-PR scan tick_start also
            # runs is the tick preflight's step, covered by its own tests.
            dataclasses.replace(
                config, telegram_chat_id="-1001234567890", source_repos=(),
            ),
            "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ",
        )
        result = runner.process_issue(issue(), config, REPO)
        assert endpoint.texts() == []
    assert result.url == PR_URL
    checklists = [
        body for body in comments
        if human_review.CHECKLIST_MARKER in body
    ]
    assert len(checklists) == 1
    # The empty column 2 is the target state: no human intervention needed.
    assert "no human intervention needed" in checklists[0]
    # Issue #2339: the real checklist writer reports the checks the rollup
    # named and the per-job link — never a code/interface test layer.
    assert "observed: tests=SUCCESS" in checklists[0]
    assert f"{PR_URL}/checks" in checklists[0]
    assert "automated assertions cover" not in checklists[0]
    assert "Changed files: 1" in checklists[0]


def test_e2e_human_review_checklist_failure_is_a_bypass(
    clone, tmp_path, monkeypatch, caplog,
):
    """Issue #763 + #79: a failed checklist never fails the delivery —
    the PR still opens (the gate itself is the label check in the
    review rounds) and the failure is logged."""
    comments: list[str] = []
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI)
    install_fake_gh(monkeypatch, comments)
    caplog.set_level("INFO")
    config = dataclasses.replace(
        config_for(clone, tmp_path), human_review_gate=True,
    )

    def boom(*args, **kwargs):
        raise RuntimeError("github down")

    monkeypatch.setattr(
        merge_exec, "publish_human_review_checklist", boom,
    )
    result = runner.process_issue(issue(), config, REPO)
    assert result.url == PR_URL
    assert not [
        body for body in comments
        if human_review.CHECKLIST_MARKER in body
    ]
    assert "progress_comment_failed" in caplog.text


def test_e2e_lost_checklist_is_reconciled_once_by_the_waiting_tick(
    clone, tmp_path, monkeypatch, caplog,
):
    """Issue #2336: the PR-open checklist write is a bypass, so a transient
    failure must not leave a human gate waiting for an artifact the Issue
    never received. The first waiting tick reconciles from a complete read
    and publishes the one readable checklist (PR link + `ai-human-review`
    instruction); the next wait appends nothing, starts no session, applies
    the human label and consumes no review round."""
    comments: list[str] = []
    edits: list[list[str]] = []
    labels = ["ai-pr-opened"]
    pr = {"state": "OPEN", "merged": False}
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI)
    install_fake_gh(
        monkeypatch, comments, edits, pr=pr, labels=labels,
        fail_checklist_posts=1,
    )
    caplog.set_level("INFO")
    config = dataclasses.replace(
        config_for(clone, tmp_path), human_review_gate=True,
    )

    result = runner.process_issue(issue(), config, REPO)
    assert result.url == PR_URL
    run_id = runner.current_run_id()
    # The PR opened; only the checklist write was lost, and it was logged.
    assert any("Orbi opened PR:" in body for body in comments)
    assert not [
        body for body in comments
        if human_review.CHECKLIST_MARKER in body
    ]
    assert "human_review_checklist_failed" in caplog.text

    runner.delivery_step(result.url, issue(), config, REPO)
    checklists = [
        body for body in comments
        if human_review.CHECKLIST_MARKER in body
    ]
    assert len(checklists) == 1
    assert PR_URL in checklists[0]
    assert "ai-human-review" in checklists[0]

    # The next wait finds the checklist: no duplicate, no session, no
    # label write, no review round.
    edits_before = list(edits)
    runner.delivery_step(result.url, issue(), config, REPO)
    assert [
        body for body in comments
        if human_review.CHECKLIST_MARKER in body
    ] == checklists
    assert set(labels) == {"ai-pr-opened"}
    assert edits == edits_before
    assert pr["merged"] is False
    worktree = worktree_for(clone, run_id)
    assert "merged main" not in (worktree / "impl.py").read_text(
        encoding="utf-8",
    )
    assert not [body for body in comments if "Orbi review round " in body]
