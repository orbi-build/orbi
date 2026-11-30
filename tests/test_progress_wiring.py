"""Tests for the automatic GitHub progress comment wiring (Issue #18).

`process_issue` and `review_and_merge_if_clean` must keep exactly one
live progress comment per run (hidden run marker), PATCH it live while
any Pi session runs and at most every 30 seconds, post short milestone
comments for the key events, and end with either the final delivery
summary or the blocked scene — in the same comment.
"""
from orbi import config as config_domain
import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, call as mock_call

import pytest

import orbi.failure_report as failure_report
import orbi.runner as runner
import orbi.merge_exec as merge_exec
import orbi.review_merge as review_merge
import orbi.pi_session as pi_session
import orbi.milestone as milestone
import orbi.plan_milestone as plan_milestone
import orbi.release as release
from seam import seam
import orbi.journal as journal
from orbi import language, pi_process, progress, run_state, scene
from orbi.delivery_scene import RunContext
from orbi.pi_process import PiWatchOptions
from tests.fakes.progress import freeze_report_time, patched_comment_bodies


# The blocked scene headline has two spellings: the classic
# `**Orbi blocked — ...**` of the scenes that carry no failure record (a PR
# closed without a merge) and the shared stop headline `**Orbi: blocked —
# ...**` of every reported failure (Issue #2351). One predicate keeps an
# assertion reading "a blocked scene" / "no blocked scene" for both.
BLOCKED_SCENE_MARKERS = ("Orbi blocked", "Orbi: blocked")


def is_blocked_scene(body: str) -> bool:
    return any(marker in body for marker in BLOCKED_SCENE_MARKERS)


@pytest.fixture(autouse=True)
def _repository_permissions(monkeypatch):
    """Issue #1806: the trusted comments in these scenarios are written
    by a repository maintainer (`maintainer`); a non-writer names an
    outsider. The read is answered here so each inline `gh` fake keeps
    modelling only the command it exists for."""
    monkeypatch.setattr(
        seam, "repository_permission",
        lambda login, *, repo: (
            "none" if login in {"drive-by", "stranger", "outsider"}
            else "admin"
        ),
    )
    monkeypatch.setattr(
        seam, "authenticated_github_login", lambda: "orbi-bot[bot]",
    )


def make_fake_gh(monkeypatch, comments=None, in_progress=False):
    """Answer every gh call; return (calls, posted_bodies).

    `in_progress` controls the restart-resume scan (`gh issue list
    --search label:ai-in-progress`): True when the Issue still carries
    the label (a run is, or was when the runner died, in flight),
    False for a fresh claim (Issue #18).
    """
    calls = []
    posted = []

    def fake_run_command(command, **kwargs):
        calls.append(command)
        if command[:2] == ["gh", "api"]:
            if "--method" not in command:
                # Plain GET of the comment list.
                return json.dumps([comments or []])
            method = command[command.index("--method") + 1]
            if method == "POST":
                body = command[command.index("--field") + 1]
                posted.append(body[len("body="):])
                # Real `gh api` replies with the full comment object.
                return json.dumps({"id": 77, "body": body[len("body="):],
                                   "url": "https://x/77"})
            return ""
        if command[:3] == ["gh", "issue", "view"]:
            # The pre-claim in-progress recheck reads the Issue
            # directly (Issue #658) — the same `in_progress` truth the
            # search-based resume scan encodes.
            return json.dumps({"labels": [
                {"name": "ai-in-progress"}] if in_progress
                else [{"name": "ai-ready"}],
            })
        if command[:3] == ["gh", "issue", "list"]:
            return json.dumps([{"number": 18}] if in_progress else [])
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run_command)
    # Issue #286: the release subsystem (orbi.release) resolves the gh
    # primitive in its own module globals — moved-path callers of this
    # helper must see the same fake there.
    monkeypatch.setattr(seam, "run_command", fake_run_command)
    return calls, posted


def _label_writes(calls):
    """The whole-set label replacements (Issue #2369) among `calls`."""
    return [
        command for command in calls
        if command[0:2] == ["gh", "api"]
        and command[2:4] == ["--method", "PUT"]
        and command[4].endswith("/labels")
    ]


def make_config(tmp_path):
    return config_domain.RunnerConfig(repo_dir=tmp_path, prompt=tmp_path / "prompt.md", base_branch="main")


def make_issue():
    return {"number": 18, "title": "Publish progress", "body": "body"}


def derived_wt(tmp_path, number=18):
    """The worktree path `worktree_path` derives for the fakes' scene."""
    return runner.worktree_path(tmp_path, "owner.invalid/repo", number, "a1b2c3d4")


def patch_process_deps(
    monkeypatch, tmp_path, *, run_pi_side_effect=None,
    deliver_pr_result="https://github.com/owner.invalid/repo/pull/40",
):
    monkeypatch.setattr(seam, "edit_issue", Mock())
    monkeypatch.setattr(seam, "freeze_base",
                        lambda repo_dir, base_branch: "abc123def456")
    monkeypatch.setattr(seam, "new_run_id", lambda: "a1b2c3d4")

    def fake_create_worktree(*args, **kwargs):
        path = derived_wt(tmp_path)
        path.mkdir(parents=True, exist_ok=True)
        # Issue #302: the real run_pi creates the .orbi/ run dir before
        # the session; the fake worktree mirrors that guarantee.
        (path / ".orbi").mkdir(exist_ok=True)
        return path

    monkeypatch.setattr(seam, "create_worktree", fake_create_worktree)
    monkeypatch.setattr(
        failure_report, "activity_snapshot",
        lambda session_dir: {
            "session_id": "sess-1",
            "session_file": str(derived_wt(tmp_path) / ".pi-session" / "s.jsonl"),
            "events": 3,
            "phase": "test",
            "last_activity": "2026-08-25T02:30:00Z",
            "action": "bash pytest tests/",
            "result": "ok",
            "model_wait": False,
            "changed": False,
            "stale_seconds": 1.0,
        },
    )
    if run_pi_side_effect is not None:
        monkeypatch.setattr(pi_session, "run_pi",
                            Mock(side_effect=run_pi_side_effect))
    else:
        monkeypatch.setattr(pi_session, "run_pi",
                            Mock(return_value="done"))
    # Issue #186: the fresh-claim closeout is `deliver_pr` (the Runner
    # pushes the task branch and opens the PR); the agent no longer does.
    monkeypatch.setattr(runner, "deliver_pr",
                        lambda *args, **kwargs: deliver_pr_result)


# --- helpers ------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _orbi_run_dir(tmp_path):
    """Issue #302: the runner creates the excluded `.orbi/` run dir
    before every Pi session; the milestone readers expect the run
    artifacts there. Stand-in for the real preflight (run_pi is mocked
    in the wiring tests)."""
    (tmp_path / ".orbi").mkdir(exist_ok=True)


def test_delivery_head_advanced_detects_new_commits(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "run_command",
        lambda command, **kwargs: "1111111111111111111111111111111111111111",
    )
    assert runner.delivery_head_advanced(
        tmp_path, "2222222222222222222222222222222222222222",
    ) is True


def test_delivery_head_advanced_is_false_when_head_equals_base(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(seam, "run_command",
        lambda command, **kwargs: "2222222222222222222222222222222222222222",
    )
    assert runner.delivery_head_advanced(
        tmp_path, "2222222222222222222222222222222222222222",
    ) is False


def test_delivery_head_advanced_fails_fast_when_git_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "run_command",
        lambda command, **kwargs: (_ for _ in ()).throw(
            subprocess.CalledProcessError(128, command, stderr="not a repo"),
        ),
    )
    with pytest.raises(subprocess.CalledProcessError):
        runner.delivery_head_advanced(
            tmp_path, "2222222222222222222222222222222222222222",
        )


def test_failure_detail_keeps_subprocess_stderr_visible():
    exc = subprocess.CalledProcessError(1, ["pi"], stderr="boom")
    assert "boom" in runner.failure_detail(exc)


def test_failure_detail_without_stderr_uses_message():
    assert runner.failure_detail(RuntimeError("plain")) == "plain"


def _outcome_state() -> dict:
    """The state both outcome-rendering tests render."""
    return {"language": "en",
        "run_id": "a1b2c3d4", "issue": 18,
        "issue_title": "Publish progress", "role": "implement",
        "phase": "test", "elapsed": "1s", "last_activity": None,
        "last_action": None, "tests": None, "review_round": 0,
        "branch": "b", "pr": None, "session": None,
    }


def _without_report_time(body: str, moment: str) -> str:
    """The rendered body with the one clock-generated value blanked.

    `reported_at` is the only field the report clock fills; it renders
    in the v1 block and in the visible row. Every other byte of two
    renders of the same state must agree no matter when they ran.
    """
    assert moment in body
    return body.replace(moment, "<report time>")


def test_progress_body_outcome_renders_below_the_formal_prefix(monkeypatch):
    """Issue #1667: the run marker and the v1 block stay first; the
    terminal outcome renders below them, never in front.

    Issue #1961: the report clock is pinned for both renders — the v1
    block carries the report time, so comparing two real-time renders
    fails whenever the clock ticks between them.
    """
    state = _outcome_state()
    freeze_report_time(monkeypatch)
    body = runner.progress_body_with_outcome(state, outcome="**done**")
    lines = body.splitlines()
    assert lines[0] == "<!-- orbi:run=a1b2c3d4 -->"
    assert lines[1].startswith("<!-- orbi:progress:v1 ")
    assert body.index("**done**") > body.index("<!-- orbi:progress:v1")
    assert runner.progress_body_with_outcome(state) == progress.progress_body(state)


def test_progress_body_outcome_ignores_a_report_time_tick(monkeypatch):
    """Issue #1961: the pass-through must hold when the clock ticks
    between the two renders.

    The release gate of v0.7.21 saw this assertion fail on a
    `macos-compatibility` run (the two renders crossed a second
    boundary), so the case is pinned instead of left to timing: render,
    advance the report clock by exactly one second, render again.
    """
    state = _outcome_state()
    first = freeze_report_time(monkeypatch, "2026-10-15T06:20:20Z")
    with_outcome = runner.progress_body_with_outcome(state)
    second = freeze_report_time(monkeypatch, "2026-10-15T06:20:21Z")
    plain = progress.progress_body(state)
    assert _without_report_time(with_outcome, first) \
        == _without_report_time(plain, second)


def test_plan_ready_milestone_posts_once_per_run(tmp_path):
    """Issue #2293: a resumed round of the same run re-reaches the plan
    milestone with `.orbi/plan.md` in its worktree, and the run already
    announced it — kit#128 collected 294 identical plan-ready comments
    from one run (`f75b7c1d`). One run id keeps exactly one plan-ready
    comment; a later run of the same Issue posts its own, and a failure
    milestone still posts per outcome.
    """
    comments, posted = [], []

    def fake_run_command(command, **kwargs):
        if "--method" not in command:
            # The dedup reads the Issue's comments (what was posted so far).
            return json.dumps([comments])
        body = command[command.index("--field") + 1].removeprefix("body=")
        posted.append(body)
        comments.append({"id": len(comments) + 1, "body": body})
        return json.dumps({"id": len(comments)})

    def publish(run_id):
        plan_milestone.publish(
            progress.ProgressPublisher(
                18, "owner.invalid/repo", run_id, run_command=fake_run_command,
                language_code="en",
            ),
            tmp_path,
        )

    publish("a1b2c3d4")
    assert posted == []  # no plan artifact yet: no milestone at all
    (tmp_path / ".orbi" / "plan.md").write_text("# Plan\n", encoding="utf-8")
    publish("a1b2c3d4")
    publish("a1b2c3d4")  # the resumed round: same run, same plan artifact
    plan_ready = [body for body in posted if "plan ready" in body]
    assert len(plan_ready) == 1
    # The hidden marker rides on the line right under the run marker, so a
    # restarted runner instance folds on the same anchored prefix.
    assert plan_ready[0].startswith(
        "<!-- orbi:run=a1b2c3d4 -->\n<!-- orbi:milestone=plan-ready -->\n"
    )
    publish("0123abcd")  # a later run of the same Issue posts its own
    plan_ready = [body for body in posted if "plan ready" in body]
    assert len(plan_ready) == 2
    assert plan_ready[1].startswith(
        "<!-- orbi:run=0123abcd -->\n<!-- orbi:milestone=plan-ready -->\n"
    )
    # Only the plan-ready milestone is once per run: every failure
    # milestone reports a different outcome and keeps posting.
    failure = progress.ProgressPublisher(
        18, "owner.invalid/repo", "a1b2c3d4", run_command=fake_run_command,
        language_code="en",
    )
    failure.milestone("blocked: boom")
    failure.milestone("blocked: boom")
    assert len([body for body in posted if "blocked" in body]) == 2


# --- process_issue wiring -----------------------------------------------------


def test_process_issue_creates_progress_comment_with_marker(monkeypatch, tmp_path):
    calls, posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    runner.process_issue(make_issue(), make_config(tmp_path),
                         "owner.invalid/repo")
    progress_posts = [
        body for body in posted
        if "**Orbi progress**" in body
    ]
    assert len(progress_posts) == 1, (
        f"expected exactly one progress comment, got: {posted}"
    )
    body = progress_posts[0]
    # Issue #100: the issue line shows the number AND the title.
    assert "**#18 Publish progress**" in body
    assert "- role: implement" in body
    assert "- branch: orbi/owner.invalid-repo-issue-18" in body
    assert "- PR: -" in body


def test_process_issue_p0_progress_comment_and_milestones_carry_priority(
    monkeypatch, tmp_path,
):
    """Issue #101: a P0 pickup (the scan's issue dict carries `labels`)
    shows `priority: p0` in the progress comment and `priority=p0` in
    the journal/scene text (run_info and started-Pi scene comment) —
    the explicit field is visible end to end."""
    calls, posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    edit = Mock()
    # AFTER patch_process_deps: it installs its own edit_issue mock.
    monkeypatch.setattr(seam, "edit_issue", edit)
    issue = make_issue()
    issue["labels"] = [{"name": "p0"}, {"name": "ai-ready"}]
    runner.process_issue(issue, make_config(tmp_path), "owner.invalid/repo")
    progress_posts = [
        body for body in posted if "**Orbi progress**" in body
    ]
    assert len(progress_posts) == 1
    assert "- priority: p0" in progress_posts[0]
    # The started-Pi scene comment (run_info) carries the priority too.
    started_posts = [
        body for body in posted if "Orbi started Pi:" in body
    ]
    assert any("priority=p0" in body for body in started_posts)


def test_process_issue_p0_failure_enters_ai_blocked_terminal_state(
    monkeypatch, tmp_path,
):
    """Issue #101: a failed P0 run enters the terminal state
    `ai-blocked` ALONE (the claim label is removed, the `ai-ready`
    residue is excluded by every ready scan) — no tick can re-claim it,
    so there is no infinite retry; the blocked scene keeps the
    priority visible and the concrete failure reason."""
    calls, posted = make_fake_gh(monkeypatch)
    patch_process_deps(
        monkeypatch, tmp_path,
        run_pi_side_effect=subprocess.CalledProcessError(
            3, ["pi"], stderr="pi exploded",
        ),
    )
    edit = Mock()
    # AFTER patch_process_deps: it installs its own edit_issue mock.
    monkeypatch.setattr(seam, "edit_issue", edit)
    issue = make_issue()
    issue["labels"] = [{"name": "p0"}, {"name": "ai-ready"}]
    # Issue #239: the failure is terminal — `process_issue` returns `None`
    # instead of re-raising; the terminal-state assertions below are
    # unchanged.
    assert runner.process_issue(issue, make_config(tmp_path),
                                "owner.invalid/repo").kind == "failed"
    # Issue #2369: the claim is ONE whole-set replacement (the queue
    # entry goes, `ai-in-progress` comes). Issue #2426: the blocked
    # terminal is ONE more, ending on `ai-blocked` alone.
    assert _label_writes(calls) == [
        [
            "gh", "api", "--method", "PUT",
            "repos/owner.invalid/repo/issues/18/labels",
            "-f", "labels[]=ai-in-progress", "--include",
        ],
        [
            "gh", "api", "--method", "PUT",
            "repos/owner.invalid/repo/issues/18/labels",
            "-f", "labels[]=ai-blocked", "--include",
        ],
    ]
    # The failure comment carries the run marker and the reason.
    failure_comments = [
        call for call in calls
        if call[:2] == ["gh", "issue"] and "comment" in call
        and "Orbi failed" in call[-1]
    ]
    assert failure_comments, f"no failure comment: {calls}"
    assert "<!-- orbi:run=a1b2c3d4 -->" in failure_comments[0][-1]
    assert "pi exploded" in failure_comments[0][-1]
    # The blocked progress scene keeps the priority visible.
    final_patches = [
        command for command in calls
        if command[:2] == ["gh", "api"]
        and command[2] == "repos/owner.invalid/repo/issues/comments/77"
        and "PATCH" in command
    ]
    assert final_patches, "no PATCH of the progress comment"
    last_body = final_patches[-1][
        final_patches[-1].index("--field") + 1
    ][len("body="):] if final_patches else ""
    assert is_blocked_scene(last_body)
    assert "- priority: p0" in last_body
    assert "pi exploded" in last_body
    # Issue #100: the P0 blocked scene shows the number AND the title.
    assert "**#18 Publish progress**" in last_body


def test_process_issue_fails_fast_on_missing_issue_title(
    monkeypatch, tmp_path,
):
    """Issue #100: a scanned issue without a title violates the GitHub
    issue data contract: `process_issue` fails fast (KeyError) instead
    of fabricating a title or publishing a bare `#<number>` line."""
    make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    issue = {"number": 18, "body": "body"}  # no "title"
    with pytest.raises(KeyError):
        runner.process_issue(issue, make_config(tmp_path),
                             "owner.invalid/repo")


def test_process_issue_passes_issue_number_to_deliver_pr(
    monkeypatch, tmp_path,
):
    """The fresh path verifies the `Fixes #<issue>` keyword against the
    source Issue number (Issue #53) — now inside the Runner's
    `deliver_pr` closeout (Issue #186), which forwards it to
    `verify_pr`."""
    make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    deliver_calls = []

    def fake_deliver_pr(*args, **kwargs):
        deliver_calls.append((args, kwargs))
        return "https://github.com/owner.invalid/repo/pull/40"

    monkeypatch.setattr(runner, "deliver_pr", fake_deliver_pr)
    runner.process_issue(make_issue(), make_config(tmp_path),
                         "owner.invalid/repo")
    assert len(deliver_calls) == 1
    args, kwargs = deliver_calls[0]
    assert args[0].issue == 18, (
        f"deliver_pr must verify the Fixes keyword against the source "
        f"Issue number, got args={args} kwargs={kwargs}"
    )


def test_process_issue_posts_one_scene_announcement_per_delivery_transition(
    monkeypatch, tmp_path,
):
    """Started and PR-opened scenes are resume state, not duplicate
    milestones: each transition gets exactly one Issue announcement."""
    calls, posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    runner.process_issue(make_issue(), make_config(tmp_path),
                         "owner.invalid/repo")

    comments = [
        command[-1] for command in calls
        if command[:2] == ["gh", "issue"] and "comment" in command
    ]
    # The started scene is upserted through the progress publisher
    # (Issue #1369); the opened scene stays on `gh issue comment`.
    started = [body for body in posted if "Orbi started Pi:" in body]
    opened = [body for body in comments if "Orbi opened PR:" in body]
    assert len(started) == 1
    assert len(opened) == 1
    assert not any("Orbi: started" in body for body in posted)
    assert not any("Orbi: PR opened" in body for body in posted)


def test_process_issue_finishes_progress_comment_with_delivery_summary(
    monkeypatch, tmp_path,
):
    calls, posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)

    def fake_run_pi(*args, **kwargs):
        (derived_wt(tmp_path) / ".orbi" / "test.log").write_text(
            "156 passed in 4.43s\n", encoding="utf-8",
        )
        return "done"

    monkeypatch.setattr(pi_session, "run_pi", fake_run_pi)
    runner.process_issue(make_issue(), make_config(tmp_path),
                         "owner.invalid/repo")
    # The final PATCH of comment 77 must carry the delivery summary.
    final_patches = [
        command for command in calls
        if command[:2] == ["gh", "api"]
        and command[2] == "repos/owner.invalid/repo/issues/comments/77"
        and "--method" in command
        and "PATCH" in command
    ]
    assert final_patches, "no PATCH of the progress comment"
    last_body = final_patches[-1][
        final_patches[-1].index("--field") + 1
    ][len("body="):]
    # Issue #1733: the PR is open and waiting for checks and review;
    # the delivery is not "delivered" (merged) yet.
    assert "waiting for checks and review" in last_body
    assert "Orbi delivered" not in last_body
    assert "https://github.com/owner.invalid/repo/pull/40" in last_body
    # Issue #1613: no PR/checks at implementation end -> no test status
    # (the progress comment never parses the local test log).
    assert "- tests: -" in last_body
    assert "<!-- orbi:run=a1b2c3d4 -->" in last_body


def test_progress_outcome_line_follows_the_language_on_delivery(
    monkeypatch, tmp_path,
):
    """Issue #1702: the implement-phase finish means the PR was opened,
    so its own outcome line follows the bound message language
    (Issue #1733: it says the PR waits for checks and review, not that
    it was delivered)."""
    calls, _posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    runner.process_issue(make_issue(), _zh_config(tmp_path), "owner.invalid/repo")
    last_body = _last_progress_body(calls)
    assert "**Orbi 已打开 PR：等待检查与评审**" in last_body
    assert "Orbi delivered" not in last_body
    assert "https://github.com/owner.invalid/repo/pull/40" in last_body


def _visible_step_row(body: str, language_code: str) -> str:
    """The readable `step` row of one progress body.

    The label follows the run's message language; the rendered stage is
    the documented vocabulary value.
    """
    label = language.text(language_code, "progress.field.step")
    rows = [
        line for line in body.splitlines()
        if line.startswith(f"- {label}: ")
    ]
    assert len(rows) == 1, body
    return rows[0]


def _merge_gate_checks_body(language_code: str) -> str:
    """The merge gate's `checks` progress body.

    Rendered through the merge gate's own publication helper
    (`review_merge.round_update` is this `step_publisher` bound to the
    review role), so the PR-opened report is compared with the real
    merge-gate rendering, never with a copy of it.
    """
    published = []
    publisher = Mock(language_code=language_code)
    publisher.finish = published.append
    publish = progress.step_publisher(
        publisher,
        RunContext(
            run_id="a1b2c3d4", issue=18, branch="b",
            worktree=Path("-"), source_repo="owner.invalid/repo",
        ),
        role=runner.ROLE_REVIEW, title="Publish progress", started=0.0,
        priority="normal",
    )
    publish("https://github.com/owner.invalid/repo/pull/40", 1, step="checks")
    assert len(published) == 1
    return published[0]


@pytest.mark.parametrize("language_code", ["en", "zh"])
def test_pr_opened_progress_reports_the_checks_stage(
    monkeypatch, tmp_path, language_code,
):
    """Issue #1733: between the PR opening and the next tick's review
    session, the run's last report names the state it left behind —
    `checks`, rendered exactly like the merge gate's `checks` update in
    the same language — instead of the finished `implement` stage."""
    calls, _posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    config = (make_config(tmp_path) if language_code == "en"
              else _zh_config(tmp_path))
    runner.process_issue(make_issue(), config, "owner.invalid/repo")
    body = _last_progress_body(calls)
    match = re.search(r"<!-- orbi:progress:v1 ({.*?}) -->", body)
    assert match is not None, body
    payload = json.loads(match.group(1))
    assert payload["step"] == "checks", payload
    assert payload["reported_at"], payload
    assert _visible_step_row(body, language_code) == _visible_step_row(
        _merge_gate_checks_body(language_code), language_code,
    ), body


@pytest.mark.parametrize(
    "language_code, expected",
    [
        ("en", "waiting for checks and review"),
        ("zh", "等待检查与评审"),
    ],
)
def test_pr_opened_outcome_says_the_pr_waits_for_checks_and_review(
    monkeypatch, tmp_path, language_code, expected,
):
    """Issue #1733: the PR-opened outcome is the catalogue entry for the
    bound language and names no wait duration."""
    calls, _posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    config = (make_config(tmp_path) if language_code == "en"
              else _zh_config(tmp_path))
    runner.process_issue(make_issue(), config, "owner.invalid/repo")
    body = _last_progress_body(calls)
    assert language.text(
        language_code, "delivery.outcome_pr_opened",
    ) in body
    assert expected in body
    assert "Orbi delivered" not in body
    assert "Orbi 已交付" not in body


def test_progress_outcome_line_follows_the_language_when_the_issue_closes(
    monkeypatch, tmp_path,
):
    """Issue #1702: the Issue-closed-during-delivery outcome follows the
    bound message language."""
    calls, _posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path, deliver_pr_result=None)
    result = runner.process_issue(
        make_issue(), _zh_config(tmp_path), "owner.invalid/repo",
    )
    assert result == ("issue-closed", None)
    last_body = _last_progress_body(calls)
    assert "**Orbi 已停止：Issue 在交付过程中被关闭**" in last_body
    assert "Issue closed during delivery" not in last_body


def test_progress_outcome_line_follows_the_language_on_recoverable_failure(
    monkeypatch, tmp_path,
):
    """Issue #1702: the recoverable-failure outcome line (heading, codes
    and next step) follows the bound message language."""
    calls, _posted = make_fake_gh(monkeypatch)
    patch_process_deps(
        monkeypatch, tmp_path,
        run_pi_side_effect=runner.RecoverablePiProcessError(
            1, ["pi"], stderr="provider unavailable",
        ),
    )
    runner.process_issue(make_issue(), _zh_config(tmp_path), "owner.invalid/repo")
    last_body = _last_progress_body(calls)
    assert "**Orbi Pi 失败已恢复**" in last_body
    assert "下一步：无需操作" in last_body
    assert "next step: nothing" not in last_body


def test_process_issue_pi_infrastructure_failure_keeps_run_for_resume(
    monkeypatch, tmp_path,
):
    """Issue #325: a Pi process exit is recoverable infrastructure
    failure, not a terminal task failure.  The claim, worktree and
    run-state survive so the next tick can resume the same run."""
    calls, posted = make_fake_gh(monkeypatch)
    error = runner.RecoverablePiProcessError(
        1, ["pi"], stderr="provider unavailable",
    )
    patch_process_deps(monkeypatch, tmp_path, run_pi_side_effect=error)
    runner.process_issue(make_issue(), make_config(tmp_path), "owner.invalid/repo")

    # Issue #2369: the claim is the one whole-set replacement.
    assert _label_writes(calls) == [[
        "gh", "api", "--method", "PUT",
        "repos/owner.invalid/repo/issues/18/labels",
        "-f", "labels[]=ai-in-progress", "--include",
    ]]
    state = json.loads(
        (derived_wt(tmp_path) / ".orbi" / "run-state.json").read_text(),
    )
    assert state["run_id"] == "a1b2c3d4"
    assert any("Pi failure recovered" in str(call) for call in calls)
    assert not any("ai-blocked" in str(call) for call in calls)


def test_process_issue_repeated_recoverable_failure_updates_one_comment(
    monkeypatch, tmp_path,
):
    """Issue #645 acceptance: the same recoverable failure retrying every
    tick inside the provider quota window (same run id — the next tick
    resumes the same run) keeps exactly ONE failure scene comment on the
    Issue: the repeated identical failure updates the existing comment
    in place (the progress.py patch path) instead of appending a
    duplicate that buries the delivery progress. The provider's original
    error string is preserved verbatim — never translated or wrapped.
    The retry rhythm and the ai-in-progress state are unchanged."""
    # A stateful fake GitHub comment store: the plain GET lists, the
    # POST appends, the PATCH updates in place, `gh issue comment`
    # always appends (the legacy transport) — exactly the traffic the
    # runner makes.
    comments: list[dict] = []
    calls: list[list[str]] = []
    next_id = iter(range(101, 300))
    patches: list[tuple[int, str]] = []

    def fake_gh(command, **kwargs):
        calls.append(command)
        if command[:2] == ["gh", "api"]:
            endpoint = command[2]
            if "--method" not in command:
                return json.dumps([[
                    {"id": c["id"], "body": c["body"],
                     "user": {"login": "orbi-bot[bot]"}}
                    for c in comments
                ]])
            method = command[command.index("--method") + 1]
            if method == "PUT":
                # Issue #2369: the claim's whole-set replacement.
                return ""
            body = command[command.index("--field") + 1][len("body="):]
            if method == "POST":
                comment = {"id": next(next_id), "body": body}
                comments.append(comment)
                return json.dumps(comment)
            # PATCH: update the tracked comment in place.
            comment_id = int(endpoint.rsplit("/", 1)[-1])
            patches.append((comment_id, body))
            target = next(c for c in comments if c["id"] == comment_id)
            target["body"] = body
            return json.dumps(target)
        if command[:2] == ["gh", "issue"] and "comment" in command:
            comments.append({"id": next(next_id), "body": command[-1]})
            return ""
        if command[:3] == ["gh", "issue", "view"]:
            # The pre-claim in-progress recheck reads the Issue
            # directly (Issue #658): a fresh claim — `ai-ready`, never
            # `ai-in-progress`, so the restart-resume scan is skipped
            # and each tick re-claims; the run id stays pinned by
            # patch_process_deps, so both ticks are the SAME run
            # retrying.
            return json.dumps({"labels": [{"name": "ai-ready"}]})
        return ""

    monkeypatch.setattr(seam, "run_command", fake_gh)
    quota_error = runner.RecoverablePiProcessError(
        1, ["pi", "--provider", "z-ai", "--model", "glm-5.3-flash"],
        stderr=(
            '429: {"code":"1113","message":"Insufficient balance or no '
            'resource package. Please recharge."}'
        ),
    )
    patch_process_deps(
        monkeypatch, tmp_path, run_pi_side_effect=quota_error,
    )
    # Two consecutive ticks fail with the SAME recoverable failure under
    # the SAME run id.
    for _ in range(2):
        assert runner.process_issue(
            make_issue(), make_config(tmp_path), "owner.invalid/repo",
        ).kind == "failed"

    scenes = [
        comment for comment in comments
        if "Orbi Pi failure recovered:" in comment["body"]
    ]
    assert len(scenes) == 1, (
        f"repeated identical failures must update ONE comment, "
        f"got {len(scenes)}"
    )
    # The provider's original error string is preserved verbatim.
    assert (
        '429: {"code":"1113","message":"Insufficient balance or no '
        'resource package. Please recharge."}' in scenes[0]["body"]
    )
    assert "<!-- orbi:run=a1b2c3d4 -->" in scenes[0]["body"]
    # The repeated failure went through the patch path: the existing
    # comment was updated in place, never posted a second time.
    assert any(
        comment_id == scenes[0]["id"]
        and "Orbi Pi failure recovered:" in body
        for comment_id, body in patches
    ), "the repeated failure must update the existing comment in place"
    # The retry scene is unchanged: every tick keeps `ai-in-progress`
    # (claim label only, never a terminal state).
    writes = _label_writes(calls)
    assert len(writes) == 2
    assert all(
        "labels[]=ai-in-progress" in write for write in writes
    )


PROVIDER_401_A = (
    '401: {"message":"Authentication Fails, Your api key: '
    '****lder is invalid (request_id: A)"}'
)
PROVIDER_401_B = PROVIDER_401_A.replace("request_id: A", "request_id: B")


def _stateful_comments(monkeypatch):
    """A stateful gh comment store: GET lists, POST appends (returning
    the comment object), PATCH updates in place. Returns the live
    comments, the PATCH log and the POST log — exactly the traffic the
    runner makes against the real Issue (Issue #1465 acceptance)."""
    comments: list[dict] = []
    calls: list[list[str]] = []
    next_id = iter(range(301, 900))
    patches: list[tuple[int, str]] = []
    posts: list[dict] = []

    def fake_gh(command, **kwargs):
        calls.append(command)
        if command[0] == "gh" and command[1] == "api":
            endpoint = command[2]
            if "--method" not in command:
                return json.dumps([[
                    {"id": c["id"], "body": c["body"],
                     "user": {"login": "orbi-bot[bot]"}}
                    for c in comments
                ]])
            method = command[command.index("--method") + 1]
            if method == "PUT":
                # Issue #2369: the claim's whole-set replacement.
                return ""
            body = command[command.index("--field") + 1][len("body="):]
            if method == "POST":
                comment = {"id": next(next_id), "body": body}
                comments.append(comment)
                posts.append(comment)
                return json.dumps(comment)
            comment_id = int(endpoint.rsplit("/", 1)[-1])
            patches.append((comment_id, body))
            target = next(c for c in comments if c["id"] == comment_id)
            target["body"] = body
            return json.dumps(target)
        if (command[0] == "gh" and command[1] == "issue"
                and command[2] == "comment"):
            body = command[command.index("--body") + 1]
            comment = {"id": next(next_id), "body": body}
            comments.append(comment)
            posts.append(comment)
            return ""
        if (command[0] == "gh" and command[1] == "issue"
                and command[2] == "view"):
            if "comments" in command:
                # The #825/#2292 streak scan reads the trusted history;
                # the runner's own comments are trusted by the identity
                # stub of `_repository_permissions`.
                return json.dumps({"comments": [
                    {"body": comment["body"],
                     "author": {"login": "orbi-bot[bot]"}}
                    for comment in comments
                ]})
            return json.dumps({"labels": [{"name": "ai-ready"}]})
        return ""

    monkeypatch.setattr(seam, "run_command", fake_gh)
    return comments, patches, posts, calls


def _recoverable_scenes(comments):
    return [
        comment for comment in comments
        if "Orbi Pi failure recovered:" in comment["body"]
    ]


def _pi_401(stderr: str):
    return runner.RecoverablePiProcessError(1, ["pi"], stderr=stderr)


def test_recoverable_401_posts_one_classified_comment(monkeypatch, tmp_path):
    """Issue #1465 acceptance, refined by #2292: a recoverable provider
    401 posts ONE comment whose headline names the credential rejection
    and the retry, carries the `orbi:fail` fingerprint marker the
    dead-loop guard reads, and no `orbi:failure:v1` block, and leaves
    the Issue `ai-in-progress`."""
    from orbi import runner_health

    comments, _, _, calls = _stateful_comments(monkeypatch)
    error = _pi_401(PROVIDER_401_A)
    patch_process_deps(
        monkeypatch, tmp_path, run_pi_side_effect=error,
    )
    assert runner.process_issue(
        make_issue(), make_config(tmp_path), "owner.invalid/repo",
    ).kind == "failed"
    scenes = _recoverable_scenes(comments)
    assert len(scenes) == 1, scenes
    body = scenes[0]["body"]
    assert "credential_missing" in body
    assert "retrying on the next tick" in body
    assert "<!-- orbi:recovered=credential_missing -->" in body
    assert (
        f"<!-- orbi:fail="
        f"{runner_health.failure_fingerprint(error)} -->"
    ) in body
    assert "<!-- orbi:failure:v1" not in body
    # The Issue stays ai-in-progress: the only label write is the claim.
    assert _label_writes(calls) == [[
        "gh", "api", "--method", "PUT",
        "repos/owner.invalid/repo/issues/18/labels",
        "-f", "labels[]=ai-in-progress", "--include",
    ]]


def test_recoverable_401_next_tick_patches_the_same_comment(
    monkeypatch, tmp_path,
):
    """Issue #1465 acceptance: the same 401 on the next tick with a new
    request id PATCHes the same comment (no second comment)."""
    comments, patches, _, _calls = _stateful_comments(monkeypatch)
    patch_process_deps(
        monkeypatch, tmp_path,
        run_pi_side_effect=[_pi_401(PROVIDER_401_A), _pi_401(PROVIDER_401_B)],
    )
    for _ in range(2):
        assert runner.process_issue(
            make_issue(), make_config(tmp_path), "owner.invalid/repo",
        ).kind == "failed"
    scenes = _recoverable_scenes(comments)
    assert len(scenes) == 1, scenes
    scene_id = scenes[0]["id"]
    assert any(
        comment_id == scene_id
        and "Orbi Pi failure recovered:" in body
        for comment_id, body in patches
    ), patches
    updated = next(
        comment["body"] for comment in comments
        if comment["id"] == scene_id
    )
    assert "request_id: B" in updated
    assert "<!-- orbi:recovered=credential_missing:2 -->" in updated


def test_recoverable_401_stops_after_three_identical_ticks(monkeypatch, tmp_path):
    """Issues #1465/#2292: two occurrences keep the Issue `ai-in-progress`
    and patch the same recovery comment, but the same fingerprint on the
    third consecutive round is a dead loop — the Issue ends `ai-blocked`
    with ONE blocker comment, never a fifth, sixth ... resume."""
    comments, _, _, _calls = _stateful_comments(monkeypatch)
    patch_process_deps(
        monkeypatch, tmp_path, run_pi_side_effect=[_pi_401(PROVIDER_401_A)] * 4,
    )
    for _ in range(2):
        assert runner.process_issue(
            make_issue(), make_config(tmp_path), "owner.invalid/repo",
        ).kind == "failed"
    assert all(
        "labels[]=ai-blocked" not in write
        for write in _label_writes(_calls)
    )
    assert len(_recoverable_scenes(comments)) == 1

    assert runner.process_issue(
        make_issue(), make_config(tmp_path), "owner.invalid/repo",
    ).kind == "failed"
    blockers = [
        body for body in (comment["body"] for comment in comments)
        if "Orbi failed:" in body
    ]
    assert len(blockers) == 1, comments
    # Issue #2426: the terminal is the last label write, ONE whole-set
    # replacement ending on ai-blocked alone.
    writes = _label_writes(_calls)
    assert writes[-1] == [
        "gh", "api", "--method", "PUT", "repos/owner.invalid/repo/issues/18/labels",
        "-f", "labels[]=ai-blocked", "--include",
    ]
    # The recovery comment keeps the two prior occurrences.
    assert len(_recoverable_scenes(comments)) == 1
    assert "<!-- orbi:fail=" in _recoverable_scenes(comments)[0]["body"]


def test_recoverable_timeout_posts_its_own_comment(monkeypatch, tmp_path):
    """Issue #1465 acceptance: a DIFFERENT cause (a timeout) in the same
    run posts its own comment with its own reason — both remain."""
    comments, _, _, _calls = _stateful_comments(monkeypatch)
    patch_process_deps(
        monkeypatch, tmp_path,
        run_pi_side_effect=[
            _pi_401(PROVIDER_401_A),
            _pi_401("request timed out after 30s"),
        ],
    )
    for _ in range(2):
        assert runner.process_issue(
            make_issue(), make_config(tmp_path), "owner.invalid/repo",
        ).kind == "failed"
    scenes = _recoverable_scenes(comments)
    assert len(scenes) == 2, scenes
    bodies = "\n\n".join(comment["body"] for comment in scenes)
    assert "credential_missing" in bodies
    assert "github_transient" in bodies
    assert "request timed out" in bodies


def test_process_issue_resumes_update_one_started_comment(monkeypatch, tmp_path):
    """Issue #1369: a run that starts and then resumes three times keeps
    exactly ONE `Orbi started Pi:` comment. The first tick POSTs it;
    every resume PATCHes the same comment id (the recorded API calls:
    one POST, three PATCHes)."""
    comments: list[dict] = []
    next_id = iter(range(101, 400))
    started_posts: list[dict] = []
    started_patches: list[tuple[int, str]] = []

    def fake_gh(command, **kwargs):
        if command[0] == "gh" and command[1] == "api":
            endpoint = command[2]
            if "--method" not in command:
                return json.dumps([[
                    {"id": c["id"], "body": c["body"],
                     "user": {"login": "orbi-bot[bot]"}}
                    for c in comments
                ]])
            method = command[command.index("--method") + 1]
            if method == "PUT":
                # Issue #2369: the claim's whole-set replacement.
                return ""
            body = command[command.index("--field") + 1][len("body="):]
            if method == "POST":
                comment = {"id": next(next_id), "body": body}
                comments.append(comment)
                if "Orbi started Pi:" in body:
                    started_posts.append(comment)
                return json.dumps(comment)
            comment_id = int(endpoint.rsplit("/", 1)[-1])
            for comment in comments:
                if comment["id"] == comment_id:
                    comment["body"] = body
            if "Orbi started Pi:" in body:
                started_patches.append((comment_id, body))
            return ""
        if (command[0] == "gh" and command[1] == "issue"
                and command[2] == "view"):
            return json.dumps({"labels": [{"name": "ai-ready"}]})
        return ""

    monkeypatch.setattr(seam, "run_command", fake_gh)
    patch_process_deps(
        monkeypatch, tmp_path,
        run_pi_side_effect=runner.RecoverablePiProcessError(
            1, ["pi"], stderr="provider unavailable",
        ),
    )
    # The run starts, then resumes three times under the SAME run id.
    for _ in range(4):
        assert runner.process_issue(
            make_issue(), make_config(tmp_path), "owner.invalid/repo",
        ).kind == "failed"

    assert len(started_posts) == 1, started_posts
    assert len(started_patches) == 3, started_patches
    assert {cid for cid, _ in started_patches} == {started_posts[0]["id"]}
    updated = [
        c for c in comments if c["id"] == started_posts[0]["id"]
    ][0]
    # The anchors the engine parses stay in the updated comment.
    assert "<!-- orbi:run=a1b2c3d4 -->" in updated["body"]
    assert "Orbi started Pi:" in updated["body"]


def test_process_issue_keeps_the_claim_when_the_journal_proves_the_request(
    monkeypatch, tmp_path,
):
    """Issue #656: the REAL `stream_pi` classification of the #655
    scene — a Pi that exits fast while its journal (flushed by the
    dying process) holds the request and the provider error — must
    reach `process_issue`'s recoverable branch: the Issue keeps
    `ai-in-progress`, never gets `ai-blocked`, and the run state stays
    for the next tick's same-run resume."""
    calls, posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    records = [
        {"type": "session", "id": "sess-1",
         "timestamp": "2026-09-09T18:25:39.607Z", "cwd": "/w"},
        {"type": "message", "id": "u1",
         "timestamp": "2026-09-09T18:25:40.382Z",
         "message": {"role": "user", "content": [
             {"type": "text", "text": "hi"}]}},
        {"type": "message", "id": "a1",
         "timestamp": "2026-09-09T18:25:41.499Z",
         "message": {
             "role": "assistant", "content": [],
             "stopReason": "error",
             "errorMessage": "Codex error: The usage limit has been "
                             "reached"}},
    ]

    def fake_run_pi(issue, ctx, config, **kwargs):
        session_dir = ctx.worktree / ".pi-session"
        script = (
            "import json, pathlib, sys\n"
            f"d = pathlib.Path({str(session_dir)!r})\n"
            "d.mkdir(exist_ok=True)\n"
            f"recs = {records!r}\n"
            "(d / 'sess.jsonl').write_text("
            "''.join(json.dumps(r) + '\\n' for r in recs))\n"
            "sys.stderr.write('Codex error: The usage limit has been "
            "reached\\n')\n"
            "sys.exit(1)\n"
        )
        return pi_session.stream_pi(
            [sys.executable, "-c", script], ctx=ctx,
            watch=PiWatchOptions(poll_interval=0.1), cwd=ctx.worktree,
        )

    class StaleWatcher(pi_process.SessionWatcher):
        """The live watcher of the #655 scene: its last poll predates
        the journal the dying Pi flushed."""

        def _next_session_file(self):
            return None

    monkeypatch.setattr(pi_session, "run_pi", fake_run_pi)
    monkeypatch.setattr(pi_process, "SessionWatcher", StaleWatcher)
    # The worktree carries the stable derived name so the next tick's
    # in-flight scan can derive the same scene from it (Issue #219).
    worktree = derived_wt(tmp_path)

    def fake_create_worktree(*args, **kwargs):
        worktree.mkdir(parents=True, exist_ok=True)
        (worktree / ".orbi").mkdir(exist_ok=True)
        return worktree

    monkeypatch.setattr(seam, "create_worktree", fake_create_worktree)
    result = runner.process_issue(
        make_issue(), make_config(tmp_path), "owner.invalid/repo",
    )
    assert result.kind == "failed"
    # The only label transition is the claim's whole-set replacement
    # (Issue #2369): the Issue stays ai-in-progress (no `ai-blocked`).
    assert _label_writes(calls) == [[
        "gh", "api", "--method", "PUT",
        "repos/owner.invalid/repo/issues/18/labels",
        "-f", "labels[]=ai-in-progress", "--include",
    ]]
    state = json.loads(
        (worktree / ".orbi" / "run-state.json").read_text(),
    )
    assert state["run_id"] == "a1b2c3d4"
    assert any("Pi failure recovered" in str(call) for call in calls)
    # The next tick's in-flight restart scan resumes the SAME run.
    assert runner.worktree_resume_scene(tmp_path, "owner.invalid/repo", 18) == (
        "a1b2c3d4", worktree,
    )


def test_process_issue_failure_updates_progress_comment_with_blocked_scene(
    monkeypatch, tmp_path,
):
    calls, posted = make_fake_gh(monkeypatch)
    patch_process_deps(
        monkeypatch, tmp_path,
        run_pi_side_effect=subprocess.CalledProcessError(
            3, ["pi"], stderr="pi exploded",
        ),
    )
    # Issue #239: the failure is terminal — `process_issue` returns `None`
    # instead of re-raising; the blocked-scene assertions below are
    # unchanged.
    assert runner.process_issue(make_issue(), make_config(tmp_path),
                                "owner.invalid/repo").kind == "failed"
    milestones = [
        body for body in posted
        if any(line.startswith(progress.MILESTONE_PREFIX)
               for line in body.splitlines())
    ]
    assert any(is_blocked_scene(body) for body in milestones)
    final_patches = [
        command for command in calls
        if command[:2] == ["gh", "api"]
        and command[2] == "repos/owner.invalid/repo/issues/comments/77"
        and "PATCH" in command
    ]
    assert final_patches, "no PATCH of the progress comment"
    last_body = final_patches[-1][
        final_patches[-1].index("--field") + 1
    ][len("body="):]
    assert is_blocked_scene(last_body)
    assert "pi exploded" in last_body
    assert "<!-- orbi:run=a1b2c3d4 -->" in last_body


def test_process_issue_resumes_existing_progress_comment_after_restart(
    monkeypatch, tmp_path,
):
    existing = {
        "id": 77,
        "body": (
            "<!-- orbi:run=a1b2c3d4 -->\n\n"
            "**Orbi progress**\n\nstale implementer state"
        ),
    }
    calls, posted = make_fake_gh(monkeypatch, comments=[existing])
    patch_process_deps(monkeypatch, tmp_path)
    runner.process_issue(make_issue(), make_config(tmp_path),
                         "owner.invalid/repo")
    # No new progress comment is posted: the restarted run reuses id 77.
    progress_posts = [
        body for body in posted
        if "**Orbi progress**" in body
    ]
    assert progress_posts == [], (
        f"restart must not create a second progress comment: {posted}"
    )
    patches = [
        command for command in calls
        if command[:2] == ["gh", "api"]
        and command[2] == "repos/owner.invalid/repo/issues/comments/77"
        and "PATCH" in command
    ]
    assert patches, "existing progress comment was not updated"
    # And the final summary still lands in the same comment
    # (Issue #1733: the PR-opened state, waiting for checks and review).
    last_body = patches[-1][patches[-1].index("--field") + 1][len("body="):]
    assert "waiting for checks and review" in last_body


def test_process_issue_posts_plan_ready_milestone_when_plan_written(
    monkeypatch, tmp_path,
):
    calls, posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    # The fake pi session writes plan.md into the worktree.
    def fake_run_pi(*args, **kwargs):
        (derived_wt(tmp_path) / ".orbi" / "plan.md").write_text(
            "# Plan\n\n## Goal\n\nship it\n", encoding="utf-8",
        )
        return "done"

    monkeypatch.setattr(pi_session, "run_pi", fake_run_pi)
    runner.process_issue(make_issue(), make_config(tmp_path),
                         "owner.invalid/repo")
    milestones = [
        body for body in posted
        if any(line.startswith(progress.MILESTONE_PREFIX)
               for line in body.splitlines())
    ]
    assert any(
        "Orbi: plan ready" in body for body in milestones
    )


def test_process_issue_posts_no_tests_milestone(monkeypatch, tmp_path):
    """Issue #1613: test status comes from the PR's GitHub Actions
    checks, not a local log parse — an implementation session ends with
    no `tests passed/failed` milestone, even when `.orbi/test.log`
    holds a passing run."""
    calls, posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)

    def fake_run_pi(*args, **kwargs):
        (derived_wt(tmp_path) / ".orbi" / "plan.md").write_text(
            "# Plan\n", encoding="utf-8",
        )
        (derived_wt(tmp_path) / ".orbi" / "test.log").write_text(
            "156 passed in 4.43s\n", encoding="utf-8",
        )
        return "done"

    monkeypatch.setattr(pi_session, "run_pi", fake_run_pi)
    runner.process_issue(make_issue(), make_config(tmp_path),
                         "owner.invalid/repo")
    milestones = [
        body for body in posted
        if any(line.startswith(progress.MILESTONE_PREFIX)
               for line in body.splitlines())
    ]
    assert any("Orbi: plan ready" in body for body in milestones)
    assert not any(
        "tests passed" in body or "tests failed" in body
        for body in milestones
    )


def test_process_issue_never_posts_fix_pushed_on_a_fresh_claim(
    monkeypatch, tmp_path,
):
    # The implementer always commits the delivery on top of the frozen
    # base, so the head always advanced: a fresh claim must not turn
    # that into a `fix pushed` milestone. Issue #82 removed the fixer and its
    # `fix pushed` milestone — findings are fixed by the review
    # session, which records its own round comments).
    calls, posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    monkeypatch.setattr(runner, "delivery_head_advanced", lambda *args: True)
    runner.process_issue(make_issue(), make_config(tmp_path),
                         "owner.invalid/repo")
    milestones = [
        body for body in posted
        if any(line.startswith(progress.MILESTONE_PREFIX)
               for line in body.splitlines())
    ]
    assert not any("fix pushed" in body for body in milestones)


# --- Issue #60: progress failures after the PR open must not fail the
# --- delivery (no ai-blocked, no re-raise; progress_publish_failed only) -----


def make_failing_gh(monkeypatch, is_failing, comments=None):
    """Like `make_fake_gh`, but calls matching `is_failing` raise the
    `gh: Not Found (HTTP 404)` error — the shape of the #57 delivered
    PATCH failure (Issue #60)."""
    calls = []
    posted = []

    def fake_run_command(command, **kwargs):
        calls.append(command)
        if is_failing(command):
            raise subprocess.CalledProcessError(
                1, command, stderr="gh: Not Found (HTTP 404)",
            )
        if command[:2] == ["gh", "api"]:
            if "--method" not in command:
                return json.dumps([comments or []])
            method = command[command.index("--method") + 1]
            if method == "POST":
                body = command[command.index("--field") + 1]
                posted.append(body[len("body="):])
                return json.dumps({"id": 77, "body": body[len("body="):],
                                   "url": "https://x/77"})
            return ""
        if command[:3] == ["gh", "issue", "view"]:
            return json.dumps({"labels": [{"name": "ai-ready"}]})
        if command[:3] == ["gh", "issue", "list"]:
            return "[]"
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run_command)
    # Issue #286: the release subsystem (orbi.release) resolves the gh
    # primitive in its own module globals — moved-path callers of this
    # helper must see the same fake there.
    monkeypatch.setattr(seam, "run_command", fake_run_command)
    return calls, posted


def _progress_patch_of(command) -> bool:
    return (
        command[:2] == ["gh", "api"]
        # GitHub update route (Issue #58): no issue number.
        and command[2] == "repos/owner.invalid/repo/issues/comments/77"
        and "--method" in command
        and "PATCH" in command
    )


def _last_progress_body(calls) -> str:
    """The final tracked-progress PATCH body of one tick."""
    patches = [command for command in calls if _progress_patch_of(command)]
    assert patches, "no PATCH of the tracked progress comment"
    last = patches[-1]
    return last[last.index("--field") + 1][len("body="):]


def _zh_config(tmp_path):
    """The wiring config with a Chinese message language (Issue #1702)."""
    return config_domain.RunnerConfig(
        repo_dir=tmp_path, prompt=tmp_path / "prompt.md",
        base_branch="main", message_language="zh",
    )


def _delivery_record_of(command) -> bool:
    """The two `ProgressPublisher` delivery-record calls after the PR
    is verified and labeled: the `PR opened` milestone and the
    delivered finish() PATCH (both are progress publishing; neither may
    fail the delivery, Issue #60). The opened-PR scene comment is NOT
    part of this set: it is the resume contract (Issue #45/#89) and
    stays fail-fast (Issue #79)."""
    if command[:2] == ["gh", "api"]:
        if "--method" in command and "POST" in command:
            return "Orbi: PR opened" in command[-1]
        return _progress_patch_of(command)
    return False


def test_pr_opened_transition_removes_a_pre_upgrade_queue_label(
    monkeypatch, tmp_path,
):
    """Issue #2309: a ticket whose scan snapshot still carries the queue
    label (a claim made under the older rule) loses it at the REAL PR-opened
    entry of `implementation_delivery` — not only inside `label_patch`.
    The claim drops it first, and the PR-opened patch reads the real snapshot
    so its own patch removes the residue too."""
    calls, _posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    issue = make_issue()
    issue["labels"] = [{"name": "ai-ready"}]

    result = runner.process_issue(issue, make_config(tmp_path), "owner.invalid/repo")

    assert result.url == "https://github.com/owner.invalid/repo/pull/40"
    # Issue #2369: both transitions are one whole-set replacement each;
    # the PR-opened one ends on `ai-pr-opened` with the queue residue gone.
    writes = [
        [value for value in command if value.startswith("labels[]=")]
        for command in _label_writes(calls)
    ]
    assert writes == [
        ["labels[]=ai-in-progress"],
        ["labels[]=ai-pr-opened"],
    ]


def test_process_issue_delivered_patch_failure_does_not_fail_delivery(
    monkeypatch, tmp_path, caplog,
):
    """The #57 scene: the PR is verified and labeled `ai-pr-opened`,
    then the delivered finish() PATCH 404s. The delivery must NOT fail:
    no re-raise, no `ai-blocked`, the error is logged like the in-stream
    callback (`progress_publish_failed`) and the PR URL is returned so
    the run continues into the review/merge wait loop."""
    calls, posted = make_failing_gh(monkeypatch, _progress_patch_of)
    patch_process_deps(monkeypatch, tmp_path)
    caplog.set_level("ERROR")

    result = runner.process_issue(make_issue(), make_config(tmp_path),
                                  "owner.invalid/repo")

    assert result.url == "https://github.com/owner.invalid/repo/pull/40"
    # The state transition happened (the Issue awaits review)...
    writes = _label_writes(calls)
    assert len(writes) == 2
    assert "labels[]=ai-pr-opened" in writes[-1]
    # ...and the delivery was NOT marked blocked.
    assert not any("ai-blocked" in str(command) for command in calls)
    # The failure is logged like the in-stream callback...
    assert any(
        "progress_publish_failed" in line
        and "run=a1b2c3d4" in line
        and "issue=owner.invalid/repo#18" in line
        and "role=implement" in line
        for line in caplog.text.splitlines()
    ), caplog.text
    # ...and the delivery summary was attempted (the 404'd PATCH).
    delivered_patches = [c for c in calls if _progress_patch_of(c)]
    assert delivered_patches, "the delivered finish was not attempted"
    last_body = delivered_patches[-1][
        delivered_patches[-1].index("--field") + 1
    ][len("body="):]
    assert "waiting for checks and review" in last_body


def test_process_issue_pr_opened_scene_has_no_duplicate_milestone(
    monkeypatch, tmp_path, caplog,
):
    """The PR-opened scene remains the delivery record and has no
    duplicate milestone; the delivered finish still runs."""
    calls, posted = make_failing_gh(
        monkeypatch,
        lambda command: (
            command[:2] == ["gh", "api"]
            and "--method" in command
            and "POST" in command
            and "Orbi: PR opened" in " ".join(command)
        ),
    )
    patch_process_deps(monkeypatch, tmp_path)
    edits = []
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: edits.append(list(labels)))
    caplog.set_level("ERROR")

    result = runner.process_issue(make_issue(), make_config(tmp_path),
                                  "owner.invalid/repo")

    assert result.url == "https://github.com/owner.invalid/repo/pull/40"
    assert ["ai-blocked"] not in edits
    # No duplicate PR-opened milestone is attempted. The delivered
    # finish still ran (independent step)...
    delivered_patches = [c for c in calls if _progress_patch_of(c)]
    assert delivered_patches, "the delivered finish was not attempted"
    last_body = delivered_patches[-1][
        delivered_patches[-1].index("--field") + 1
    ][len("body="):]
    assert "waiting for checks and review" in last_body
    # ...and the failed milestone was not posted.
    assert not any("Orbi: PR opened" in body for body in posted)


def test_process_issue_post_pr_comment_failure_keeps_delivery_open(
    monkeypatch, tmp_path, caplog,
):
    """A notification failure after PR creation is a pure bypass.

    The PR and ``ai-pr-opened`` label are the delivery result; the
    notification is observable but must not send the Issue to blocked.
    """
    calls, posted = make_failing_gh(
        monkeypatch,
        lambda command: (
            command[:2] == ["gh", "issue"]
            and "comment" in command
            and "Orbi opened PR:" in command[-1]
        ),
    )
    patch_process_deps(monkeypatch, tmp_path)
    caplog.set_level("WARNING")

    result = runner.process_issue(make_issue(), make_config(tmp_path),
                                  "owner.invalid/repo")

    assert result.url == "https://github.com/owner.invalid/repo/pull/40"
    writes = _label_writes(calls)
    assert len(writes) == 2
    assert "labels[]=ai-pr-opened" in writes[-1]
    assert "progress_comment_failed" in caplog.text
    assert "pr=https://github.com/owner.invalid/repo/pull/40" in caplog.text
    assert any(command[:2] == ["gh", "issue"] for command in calls)
    assert not any("Orbi failed" in body for body in posted)

def test_process_issue_publishing_failure_still_logs_run_end(
    monkeypatch, tmp_path, caplog,
):
    """The `run_end` line is the journal record of the successful
    delivery; it must be logged even when the delivery-record publishing
    failed."""
    make_failing_gh(monkeypatch, _progress_patch_of)
    patch_process_deps(monkeypatch, tmp_path)
    caplog.set_level("INFO")

    runner.process_issue(make_issue(), make_config(tmp_path),
                         "owner.invalid/repo")

    ends = [line for line in caplog.text.splitlines()
            if " run_end " in line]
    assert len(ends) == 1
    assert "result=pr_opened" in ends[0]
    assert "pr=https://github.com/owner.invalid/repo/pull/40" in ends[0]


def test_process_issue_publishing_failure_is_never_blocked_scene(
    monkeypatch, tmp_path,
):
    """The failure report (blocked milestone, blocked progress scene,
    `Orbi failed` comment) must NOT run for a progress failure
    after the PR open: the delivery succeeded."""
    calls, posted = make_failing_gh(monkeypatch, _delivery_record_of)
    patch_process_deps(monkeypatch, tmp_path)

    result = runner.process_issue(make_issue(), make_config(tmp_path),
                                  "owner.invalid/repo")

    assert result.url == "https://github.com/owner.invalid/repo/pull/40"
    # No blocked milestone...
    assert not any(is_blocked_scene(body) for body in posted)
    # ...no `Orbi failed` comment...
    comment_bodies = [
        command[-1] for command in calls
        if command[:2] == ["gh", "issue"] and "comment" in command
    ]
    assert not any("Orbi failed" in body
                   for body in comment_bodies)
    # ...and no blocked progress scene.
    assert not any(
        is_blocked_scene(body)
        for command in calls if _progress_patch_of(command)
        for body in [command[command.index("--field") + 1][len("body="):]]
    )


# --- Issue #79: the whole ProgressPublisher path is a bypass --------------


def test_process_issue_ensure_failure_does_not_fail_delivery(
    monkeypatch, tmp_path, caplog,
):
    """Issue #79 acceptance: the progress comment cannot even be
    created (the ensure GET/POST 404s) BEFORE `run_pi`. The delivery
    must not fail: Pi still runs, the PR is still opened, the Issue is
    never `ai-blocked`, and the error is logged as
    `progress_publish_failed` (the same bypass semantics as the
    in-stream callback)."""
    calls, posted = make_failing_gh(
        monkeypatch,
        lambda command: (
            command[0:2] == ["gh", "api"]
            # Issue #2369: the claim's whole-set label write is not the
            # progress path this test fails.
            and not (command[2:4] == ["--method", "PUT"]
                     and command[4].endswith("/labels"))
        ),
    )
    patch_process_deps(monkeypatch, tmp_path)
    caplog.set_level("ERROR")

    result = runner.process_issue(make_issue(), make_config(tmp_path),
                                  "owner.invalid/repo")

    # The delivery completed: the PR is open and awaits review...
    assert result.url == "https://github.com/owner.invalid/repo/pull/40"
    assert any(
        "labels[]=ai-pr-opened" in command for command in calls
    )
    # ...Pi ran (run_pi was not skipped because ensure failed)...
    assert pi_session.run_pi.called
    # ...and the delivery was NOT marked blocked.
    assert not any("ai-blocked" in str(command) for command in calls)
    # The failure is logged like the in-stream callback.
    assert any(
        "progress_publish_failed" in line
        and "run=a1b2c3d4" in line
        and "issue=owner.invalid/repo#18" in line
        and "role=implement" in line
        for line in caplog.text.splitlines()
    ), caplog.text
    # No blocked scene was published.
    assert not any(is_blocked_scene(body) for body in posted)


def test_process_issue_started_scene_has_no_duplicate_milestone(
    monkeypatch, tmp_path, caplog,
):
    """The started scene remains the announcement before `run_pi`;
    no duplicate milestone is attempted."""
    calls, posted = make_failing_gh(
        monkeypatch,
        lambda command: (
            command[:2] == ["gh", "api"]
            and "--method" in command
            and "POST" in command
            and "Orbi: started" in " ".join(command)
        ),
    )
    patch_process_deps(monkeypatch, tmp_path)
    edits = []
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: edits.append(list(labels)))
    caplog.set_level("ERROR")

    result = runner.process_issue(make_issue(), make_config(tmp_path),
                                  "owner.invalid/repo")

    assert result.url == "https://github.com/owner.invalid/repo/pull/40"
    assert pi_session.run_pi.called
    assert ["ai-blocked"] not in edits
    # The ensure itself succeeded; the scene comment is the sole
    # started announcement...
    assert any("Orbi progress" in body for body in posted)
    # ...and the failed milestone was not posted.
    assert not any("Orbi: started" in body for body in posted)


def test_process_issue_plan_milestone_failure_does_not_fail_delivery(
    monkeypatch, tmp_path, caplog,
):
    """Issue #79: the post-Pi `plan ready` milestone POST failing is the
    same contract: logged, not fatal; the PR is still opened and the run
    continues into the review wait (Issue #1613 removed the test
    milestone, so `plan ready` is the only failing POST here)."""
    calls, posted = make_failing_gh(
        monkeypatch,
        lambda command: (
            command[:2] == ["gh", "api"]
            and "--method" in command
            and "POST" in command
            and "Orbi: plan ready" in " ".join(command)
        ),
    )
    patch_process_deps(monkeypatch, tmp_path)
    edits = []
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: edits.append(list(labels)))
    caplog.set_level("ERROR")

    # The worktree (created by the patched create_worktree) carries a
    # plan.md so the plan milestone would post.
    worktree = derived_wt(tmp_path)
    worktree.mkdir(parents=True, exist_ok=True)
    (worktree / ".orbi").mkdir(exist_ok=True)
    (worktree / ".orbi" / "plan.md").write_text("# Plan\n", encoding="utf-8")
    (worktree / ".orbi" / "test.log").write_text(
        "5 passed in 1.0s\n", encoding="utf-8",
    )

    result = runner.process_issue(make_issue(), make_config(tmp_path),
                                  "owner.invalid/repo")

    assert result.url == "https://github.com/owner.invalid/repo/pull/40"
    assert ["ai-blocked"] not in edits
    assert caplog.text.count("progress_publish_failed") >= 1, caplog.text
    # The failed milestone was not posted...
    assert not any("Orbi: plan ready" in body for body in posted)
    assert not any("Orbi: tests passed" in body for body in posted)
    # ...and the delivery record still completed without a duplicate
    # PR-opened announcement.
    assert not any("Orbi: PR opened" in body for body in posted)


def test_process_issue_failure_path_progress_failure_keeps_blocked_transition(
    monkeypatch, tmp_path, caplog,
):
    """Issue #79: on a REAL delivery failure (Pi exploded), the
    failure-path progress publishing (blocked milestone, blocked-scene
    finish) is bypass too: a 404 there must not abort the `ai-blocked`
    label transition or the `Orbi failed` comment — the progress
    failure only logs `progress_publish_failed` (a bypass failure never
    decides whether the delivery succeeded, Issue #79). Issue #239: the
    handled failure returns `None` from `process_issue` instead of
    re-raising."""
    calls, posted = make_failing_gh(
        monkeypatch,
        lambda command: (
            command[:2] == ["gh", "api"]
            and "--method" in command
            and (
                # The blocked milestone POST...
                ("POST" in command
                 and is_blocked_scene(" ".join(command)))
                # ...and the blocked-scene finish PATCH.
                or "PATCH" in command
            )
        ),
    )
    patch_process_deps(
        monkeypatch, tmp_path,
        run_pi_side_effect=subprocess.CalledProcessError(
            3, ["pi"], stderr="pi exploded",
        ),
    )
    edits = []
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: edits.append(list(labels)))
    caplog.set_level("ERROR")

    # Issue #239: the failure is terminal — `process_issue` returns
    # `None` instead of re-raising; the bypass assertions below are
    # unchanged.
    assert runner.process_issue(make_issue(), make_config(tmp_path),
                                "owner.invalid/repo").kind == "failed"

    # The `ai-blocked` transition completed even though the progress
    # publishing 404'd...
    assert ["ai-blocked"] in edits
    # ...the `Orbi failed` comment was posted...
    comment_bodies = [
        command[-1] for command in calls
        if command[:2] == ["gh", "issue"] and "comment" in command
    ]
    assert any("Orbi failed" in body for body in comment_bodies)
    # ...and the progress failures were logged as bypass, not re-raised
    # out of the failure report.
    assert any(
        "progress_publish_failed" in line
        and "run=a1b2c3d4" in line
        and "role=implement" in line
        for line in caplog.text.splitlines()
    ), caplog.text
    # The failure report did not die on the first progress failure:
    # the blocked-scene finish was still attempted after the blocked
    # milestone 404'd (independent bypass steps), so the blocked scene
    # PATCH was attempted...
    attempted_patches = [
        command for command in calls
        if command[:2] == ["gh", "api"]
        and "--method" in command
        and "PATCH" in command
    ]
    assert attempted_patches, "the blocked-scene finish was not attempted"
    # ...both bypass steps failed (two logged failures)...
    assert caplog.text.count("progress_publish_failed") >= 2, caplog.text
    # ...and the blocked milestone was never posted.
    assert not any(is_blocked_scene(body) for body in posted)


# --- review_and_merge_if_clean wiring (the reviewer stays observable) ---------


def test_review_and_merge_posts_review_findings_milestone(monkeypatch, tmp_path):
    findings_verdict = "REVIEW_VERDICT " + json.dumps({
        "verdict": "findings", "head": "h1", "blockers": 1, "majors": 0,
        "minors": 0,
        "findings": [{"level": "Blocker", "location": "a.py:1",
                      "note": "x"}],
    })
    merged, edits, calls, posted = _run_review_and_merge(
        monkeypatch, tmp_path, verdict=findings_verdict,
    )
    assert merged is False
    assert ["ai-fix-needed"] in edits
    milestones = [
        body for body in posted
        if any(line.startswith(progress.MILESTONE_PREFIX)
               for line in body.splitlines())
    ]
    assert any("Orbi: review findings" in body for body in milestones)
    assert any("round 1" in body for body in milestones)
    final_patches = [
        command for command in calls
        if command[:2] == ["gh", "api"]
        and command[2] == "repos/owner.invalid/repo/issues/comments/77"
        and "PATCH" in command
    ]
    assert final_patches
    last_body = final_patches[-1][
        final_patches[-1].index("--field") + 1
    ][len("body="):]
    assert "Orbi review findings" in last_body
    assert "- review/fix round: 1" not in last_body


def test_review_and_merge_posts_merged_milestone_and_final_summary(
    monkeypatch, tmp_path,
):
    pass_verdict = "REVIEW_VERDICT " + json.dumps({
        "verdict": "pass", "head": "h1", "blockers": 0, "majors": 0,
        "minors": 0, "findings": [],
    })
    merged, edits, calls, posted = _run_review_and_merge(
        monkeypatch, tmp_path, verdict=pass_verdict,
    )
    assert merged is True
    assert ["ai-merged"] in edits
    milestones = [
        body for body in posted
        if any(line.startswith(progress.MILESTONE_PREFIX)
               for line in body.splitlines())
    ]
    assert any("Orbi: merged" in body for body in milestones)
    merged_milestone = next(
        body for body in milestones if "Orbi: merged" in body
    )
    visible, details = merged_milestone.split(
        "<details><summary>Run details</summary>", 1,
    )
    assert "merge_commit" not in visible
    assert "- merge_commit: m1" in details
    # The merged-as-is fields ride the same milestone (Issue #833);
    # this fixture records no engine push, so the honest value is
    # `unknown` — the 0/K evidence lives in test_review_merge.
    assert any("- external_commits: unknown" in body for body in milestones)
    assert any("- commits: 1" in body for body in milestones)
    final_patches = [
        command for command in calls
        if command[:2] == ["gh", "api"]
        and command[2] == "repos/owner.invalid/repo/issues/comments/77"
        and "PATCH" in command
    ]
    assert final_patches
    last_body = final_patches[-1][
        final_patches[-1].index("--field") + 1
    ][len("body="):]
    assert "Orbi delivered" in last_body
    assert "merge_commit=m1" in last_body
    assert "- review:" not in last_body


# --- Issue #79: the whole ProgressPublisher path is a bypass in the
# --- review/merge step (a 404 never marks the Issue ai-blocked) ----------


def _progress_call_of(command) -> bool:
    """True for the `ProgressPublisher` gh traffic (issue comments API:
    the ensure GET/POST, the milestone POST, the finish PATCH).

    A delivery-label replacement is `gh api` too but not progress
    traffic, so the Issue's label endpoint is excluded (Issue #2426)."""
    return command[:2] == ["gh", "api"] and not any(
        part.endswith("/labels") for part in command)


def _run_review_and_merge(monkeypatch, tmp_path, *, verdict,
                          fail_progress=None):
    """Run `review_and_merge_if_clean` with a fake gh that optionally
    404s the progress calls; return (merged, edits, calls, posted).
    The fake serves ONLY the progress API (issue comments): every
    other command is rejected, so the test proves the review step's
    gh traffic is progress publishing plus the mocked delivery steps."""
    calls = []
    posted = []

    def fake_run_command(command, **kwargs):
        calls.append(command)
        if command[:3] == ["gh", "issue", "view"]:
            return json.dumps({"labels": [{"name": "ai-pr-opened"}]})
        if fail_progress is not None and fail_progress(command):
            raise subprocess.CalledProcessError(
                1, command, stderr="gh: Not Found (HTTP 404)",
            )
        if command[0] == "git" and command[1] == "rev-list" \
                and command[2] == "--count":
            # The merge record's commit counts (Issue #833); this
            # fixture is about progress traffic, the counts' real-git
            # evidence lives in test_review_merge.
            return "1"
        if (command[0] == "gh" and command[1] == "pr"
                and command[2] == "view"):
            # Issue #1626: the absorb arm reads the PR mergeability.
            return json.dumps({"mergeable": "MERGEABLE"})
        if command[0] == "git" and command[1] == "merge-base" \
                and command[2] == "--is-ancestor":
            # The absorb-contract arm (Issue #877) probes the base
            # ancestor at round start; this fixture is about progress
            # traffic, so the answer is "contained" (unarmed) — the
            # armed-round evidence lives in test_review_merge.
            return ""
        if command[0] == "git" and command[1] == "rev-parse" \
                and command[2] == "HEAD":
            # The round-start head adoption (Issue #833) compares the
            # frozen PR head with the worktree head; this fixture has
            # no recorded push and a non-git worktree, so no adoption
            # runs — its real-git evidence lives in test_review_merge.
            return "local-head"
        if command[:2] == ["gh", "api"]:
            method = command[command.index("--method") + 1]
            if method == "POST":
                body = command[command.index("--field") + 1]
                posted.append(body[len("body="):])
                return json.dumps({"id": 77, "body": body[len("body="):],
                                   "url": "https://x/77"})
            return ""
        raise AssertionError(f"unexpected command: {command}")

    # The fake rejects anything that is not progress API traffic.
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run_command(["gh", "release", "list"])
    monkeypatch.setattr(seam, "run_command", fake_run_command)
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: {
        "number": 4, "url": "https://github.com/owner.invalid/repo/pull/40",
        "base_ref": "main", "base_oid": "b1",
        "head_ref": "h", "head_oid": "h1",
    })
    monkeypatch.setattr(
        pi_session, "run_review",
        lambda *a, **k: pi_session.ReviewSessionResult(
            output=verdict, issue_body_sha256="0" * 64),
    )
    # CI-as-gate is exercised in test_review_merge; keep this fixture focused
    # on ProgressPublisher's bypass behavior. Issue #788: the gate's CI read
    # is one-shot inside merge_gate itself, so no separate stub is needed.
    edits = []
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: edits.append(list(labels)),
    )
    monkeypatch.setattr(seam, "comment_issue", Mock())
    monkeypatch.setattr(failure_report, "comment_pr", Mock())
    if "pass" in verdict:
        monkeypatch.setattr(merge_exec, "merge_gate", lambda *a, **k: {
            "number": 4, "url": "https://github.com/owner.invalid/repo/pull/40",
            "base_ref": "main", "base_oid": "b1",
            "head_ref": "h", "head_oid": "h1", "merged": True,
        })
        monkeypatch.setattr(merge_exec, "confirm_merged", lambda *a, **k: {
            "state": "MERGED", "merge_commit": "m1",
        })
        monkeypatch.setattr(merge_exec, "sync_base_checkout", Mock())
    else:
        # Findings: the merge gate must never be reached (the Issue
        # moves to ai-fix-needed instead).
        monkeypatch.setattr(merge_exec, "merge_gate",
                            lambda *a, **k: (_ for _ in ()).throw(
                                AssertionError("no merge")))
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main",
        config_domain.RunnerConfig(repo_dir=tmp_path, base_branch="main", base_sha="b1", run_id="a1b2c3d4"),
        "owner.invalid/repo", 18, title="Publish progress",
        priority="normal",
        scene=run_state.ResumeScene(parsed=scene.Scene(
            run_id="a1b2c3d4", base_branch="main", base_sha="b1",
            pr_url="u", external="", review_round=0,
        )),
    )
    return merged, edits, calls, posted


def test_review_and_merge_ensure_failure_does_not_block_issue(
    monkeypatch, tmp_path, caplog,
):
    """Issue #79 acceptance: the progress comment 404s in the review
    step (the ensure GET/POST before the review Pi). The review must
    still run and the delivery state must still move: findings land
    `ai-fix-needed`, a clean verdict merges and lands `ai-merged` —
    never `ai-blocked`, and the failure is logged as
    `progress_publish_failed` only."""
    findings_verdict = "REVIEW_VERDICT " + json.dumps({
        "verdict": "findings", "head": "h1", "blockers": 1, "majors": 0,
        "minors": 0,
        "findings": [{"level": "Blocker", "location": "a.py:1",
                      "note": "x"}],
    })
    caplog.set_level("ERROR")
    merged, edits, calls, posted = _run_review_and_merge(
        monkeypatch, tmp_path, verdict=findings_verdict,
        fail_progress=_progress_call_of,
    )
    assert merged is False
    # The findings state transition happened (the next review session
    # retries the same PR)...
    assert ["ai-fix-needed"] in edits
    # ...the review ran (run_review was called: the findings comment
    # was posted to the Issue)...
    assert runner.comment_issue.called
    # ...and the delivery was NOT marked blocked.
    assert ["ai-blocked"] not in edits
    # The progress failure is logged as bypass.
    assert any(
        "progress_publish_failed" in line
        and "run=a1b2c3d4" in line
        and "issue=owner.invalid/repo#18" in line
        and "role=review" in line
        for line in caplog.text.splitlines()
    ), caplog.text
    # No progress comment was posted (the fake 404s all progress
    # traffic), but the delivery-record steps still ran: the findings
    # milestone was attempted...
    assert posted == []
    attempted_milestones = [
        command for command in calls
        if command[:2] == ["gh", "api"]
        and "--method" in command
        and "POST" in command
        and "Orbi: review findings" in " ".join(command)
    ]
    assert attempted_milestones, "the findings milestone was not attempted"
    # ...and the findings finish was attempted too (it raises
    # `no progress comment to update` because the ensure 404'd, and
    # that is logged as bypass as well — no PATCH can run without a
    # tracked comment id).
    assert caplog.text.count("progress_publish_failed") >= 2, caplog.text


def test_review_and_merge_clean_verdict_merges_despite_progress_404(
    monkeypatch, tmp_path, caplog,
):
    """Issue #79: the same 404 on a clean verdict must not stop the
    merge: the PR is merged, the Issue is labeled `ai-merged`, and the
    progress failure is logged as `progress_publish_failed` only."""
    pass_verdict = "REVIEW_VERDICT " + json.dumps({
        "verdict": "pass", "head": "h1", "blockers": 0, "majors": 0,
        "minors": 0, "findings": [],
    })
    caplog.set_level("ERROR")
    merged, edits, calls, posted = _run_review_and_merge(
        monkeypatch, tmp_path, verdict=pass_verdict,
        fail_progress=_progress_call_of,
    )
    assert merged is True
    # The merge landed and the Issue is ai-merged...
    assert ["ai-merged"] in edits
    # ...the merged PR scene comment was posted (delivery record, not
    # progress)...
    assert runner.comment_issue.called
    # ...and the delivery was NOT marked blocked.
    assert ["ai-blocked"] not in edits
    # The progress failures are logged as bypass (the merged milestone
    # and the delivered finish were both attempted and 404'd).
    assert caplog.text.count("progress_publish_failed") >= 2, caplog.text
    assert all(
        "role=review" in line
        for line in caplog.text.splitlines()
        if "progress_publish_failed" in line
    ), caplog.text
    assert posted == []


def test_review_and_merge_findings_publish_failure_does_not_block_issue(
    monkeypatch, tmp_path, caplog,
):
    """Issue #79: the findings-branch milestone/finish 404 AFTER the
    review verdict is the same contract: logged, not fatal; the
    `ai-fix-needed` transition still lands."""
    findings_verdict = "REVIEW_VERDICT " + json.dumps({
        "verdict": "findings", "head": "h1", "blockers": 1, "majors": 0,
        "minors": 0,
        "findings": [{"level": "Blocker", "location": "a.py:1",
                      "note": "x"}],
    })
    caplog.set_level("ERROR")
    merged, edits, calls, posted = _run_review_and_merge(
        monkeypatch, tmp_path, verdict=findings_verdict,
        fail_progress=lambda command: (
            command[:2] == ["gh", "api"]
            and "--method" in command
            and (
                ("POST" in command
                 and "Orbi: review findings" in " ".join(command))
                or "PATCH" in command
            )
        ),
    )
    assert merged is False
    assert ["ai-fix-needed"] in edits
    assert ["ai-blocked"] not in edits
    assert any("progress_publish_failed" in line
               for line in caplog.text.splitlines()), caplog.text
    # The ensure succeeded (only the findings milestone/finish 404'd)...
    assert any("Orbi progress" in body for body in posted)
    # ...the failed milestone was not posted...
    assert not any("Orbi: review findings" in body
                   for body in posted)
    # ...and the findings finish was still attempted (independent
    # bypass step).
    attempted_patches = [
        command for command in calls
        if command[:2] == ["gh", "api"]
        and "--method" in command
        and "PATCH" in command
    ]
    assert attempted_patches, "the findings finish was not attempted"


# --- delivery_step terminal failures stay observable ----------------------


def test_delivery_step_closed_unmerged_posts_blocked_milestone(
    monkeypatch, bind_run_id,
):
    pr_url = "https://github.com/owner/repo/pull/46"
    api_calls = []
    posted = []
    # The blocked scene derives the round from the trusted
    # review-round comments (review round 2, PR #42); Issue
    # #82: both opened-PR states are review states, so the
    # role is always `review` (the label lookup only serves
    # the leftover-label cleanup below).
    _wait_delivery_fake_gh(
        monkeypatch, pr_state="CLOSED",
        labels=[{"name": "ai-fix-needed"}],
        comments=_review_round_comments(),
        fail_progress=lambda command: False,
        api_calls=api_calls, posted=posted,
    )
    monkeypatch.setattr(seam, "edit_issue", Mock())
    monkeypatch.setattr(seam, "comment_issue", Mock())
    bind_run_id("a1b2c3d4")
    runner.delivery_step(
        pr_url, {"number": 39, "title": "t", "body": ""},
        config_domain.RunnerConfig(), "owner/repo",
    )
    posted_bodies = [
        command[command.index("--field") + 1][len("body="):]
        for command in api_calls
        if "--method" in command and "POST" in command
    ]
    # The blocked milestone carries the mobile notification...
    assert any(is_blocked_scene(body) for body in posted_bodies)
    assert any(
        ("closed without a merge" in body for body in posted_bodies),
    )
    # ...and the tracked progress comment becomes the blocked scene
    # (Issue #18): the same terminal body the other failure paths write.
    assert not any(
        "**Orbi progress**" in body for body in posted_bodies
    )
    patches = [
        command for command in api_calls
        if command[:2] == ["gh", "api"]
        and command[2] == "repos/owner/repo/issues/comments/77"
        and "PATCH" in command
    ]
    assert patches, "the tracked progress comment was not updated"
    blocked = patches[-1][patches[-1].index("--field") + 1][len("body="):]
    assert is_blocked_scene(blocked)
    assert "closed without a merge" in blocked
    assert "What Orbi will do next:" in blocked
    assert "<!-- orbi:run=a1b2c3d4 -->" in blocked
    # Issue #100: the wait-loop blocked scene shows the number AND
    # the title, consistent with the other scenes.
    assert "**#39 t**" in blocked
    # The blocked scene carries the actual role (Issue #82: both
    # opened-PR states are review states, so always `review`) and the
    # completed review rounds (review round 2, PR #42).
    assert "- role: review" in blocked
    assert "- review/fix round: 2" not in blocked


def test_delivery_step_review_failure_finishes_progress_comment_with_blocked_scene(
    monkeypatch, bind_run_id,
):
    """A review that cannot run is a terminal failure: the Issue is
    marked `ai-blocked` AND the tracked progress comment becomes the
    blocked scene with the next-step reason (Issue #18) — not only the
    blocked milestone."""
    pr_url = "https://github.com/owner/repo/pull/46"
    api_calls = []
    posted = []
    # The review scan: the Issue is awaiting review, and the
    # comment history carries no trusted scene, so the review
    # fails fast. The trusted review-round comments still count
    # for the blocked scene's round field (review round 2,
    # PR #42).
    _wait_delivery_fake_gh(
        monkeypatch, pr_state="OPEN",
        labels=[{"name": "ai-pr-opened"}],
        comments=_review_round_comments(),
        fail_progress=lambda command: False,
        api_calls=api_calls, posted=posted,
    )
    monkeypatch.setattr(seam, "edit_issue", Mock())
    monkeypatch.setattr(seam, "comment_issue", Mock())
    bind_run_id("a1b2c3d4")
    runner.delivery_step(
        pr_url, {"number": 39, "title": "t", "body": ""},
        config_domain.RunnerConfig(repo_dir=Path("/srv/repo")), "owner/repo",
    )
    posted_bodies = [
        command[command.index("--field") + 1][len("body="):]
        for command in api_calls
        if "--method" in command and "POST" in command
    ]
    assert any(is_blocked_scene(body) for body in posted_bodies)
    assert any(
        "independent review" in body and "failed" in body
        for body in posted_bodies
    )
    patches = [
        command for command in api_calls
        if command[:2] == ["gh", "api"]
        and command[2] == "repos/owner/repo/issues/comments/77"
        and "PATCH" in command
    ]
    assert patches, "the tracked progress comment was not updated"
    last_body = patches[-1][patches[-1].index("--field") + 1][len("body="):]
    assert is_blocked_scene(last_body)
    assert "independent review" in last_body
    assert "What Orbi will do next:" in last_body
    assert "<!-- orbi:run=a1b2c3d4 -->" in last_body
    # The blocked scene carries the actual role (the failure happened
    # during the independent review) and the completed review rounds
    # (review round 2, PR #42) — not the hardcoded fix/0.
    assert "- role: review" in last_body
    assert "- review/fix round: 2" not in last_body
    # No second progress comment was created.
    assert not any(
        "**Orbi progress**" in body for body in posted_bodies
    )


# --- Issue #79: the blocked-scene progress publishing in the wait loop is
# --- bypass (a 404 never escapes the loop, the terminal bookkeeping
# --- completes and the slot is released) -------------------------------------


def _wait_delivery_fake_gh(monkeypatch, *, pr_state, labels, comments,
                           fail_progress, api_calls, posted):
    """Fake gh for `delivery_step`: fixed PR state/labels/comments,
    and a progress API that raises when `fail_progress` matches.
    `api_calls` records every attempt (including the 404'd ones);
    `posted` records only the bodies that were actually posted."""
    existing = {
        "id": 77,
        "body": (
            "<!-- orbi:run=a1b2c3d4 -->\n\n"
            "**Orbi progress**\n\nawaiting review"
        ),
    }

    def fake_run(command, **kwargs):
        if command[:2] == ["gh", "pr"]:
            return json.dumps({"state": pr_state})
        if command[:2] == ["gh", "issue"]:
            if command[-1] == "labels":
                return json.dumps({"labels": labels})
            return json.dumps({"comments": comments})
        api_calls.append(command)
        if fail_progress(command):
            raise subprocess.CalledProcessError(
                1, command, stderr="gh: Not Found (HTTP 404)",
            )
        if "--method" not in command:
            return json.dumps([[*comments, existing]])
        method = command[command.index("--method") + 1]
        if method == "POST":
            body = command[command.index("--field") + 1]
            posted.append(body[len("body="):])
            return json.dumps({"id": 78, "body": body[len("body="):],
                               "url": "https://x/78"})
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run)


def _review_round_comments():
    return [
        {
            "body": (
                "<!-- orbi:run=a1b2c3d4 -->\n"
                "Orbi review round 1 for PR #46: clean"
            ),
            "authorAssociation": "OWNER",
            "author": {"login": "maintainer"},
        },
        {
            "body": (
                "<!-- orbi:run=a1b2c3d4 -->\n"
                "Orbi review round 2 for PR #46: findings"
            ),
            "authorAssociation": "OWNER",
            "author": {"login": "maintainer"},
        },
    ]


def _old_pr_round_comments(pr_number=100, count=5):
    """Completed review rounds of an EARLIER PR, shaped like the real
    round comments (marker + heading + scene)."""
    return [
        {
            "body": (
                "<!-- orbi:run=oldrun01 -->\n"
                f"Orbi review round {round_no} for PR #{pr_number}: findings\n"
                + scene.render(scene.Scene(
                    run_id="oldrun01", base_branch="main",
                    base_sha="old-base",
                    pr_url=(
                        f"https://github.com/owner/repo/pull/{pr_number}"
                    ),
                    review_round=round_no,
                ))
            ),
            "authorAssociation": "OWNER",
        }
        for round_no in range(1, count + 1)
    ]


def _opened_pr_scene_comment(pr_number=46, round_no=0):
    """The current delivery's "Orbi opened PR" scene comment."""
    return {
        "body": (
            "<!-- orbi:run=a1b2c3d4 -->\n"
            f"Orbi opened PR: https://github.com/owner/repo/pull/{pr_number}\n"
            + scene.render(scene.Scene(
                run_id="a1b2c3d4", base_branch="main",
                base_sha="abc123def456",
                pr_url=f"https://github.com/owner/repo/pull/{pr_number}",
                review_round=round_no,
            ))
        ),
        "authorAssociation": "OWNER",
        "author": {"login": "maintainer"},
    }


def _round_row_present(body, expected_round):
    if expected_round is None:
        return "- review/fix round:" not in body
    return f"- review/fix round: {expected_round}" in body


def _current_round_scene_body(monkeypatch, *, pr_state,
                              old_pr_rounds, scene_round):
    """Run one delivery step against that comment history; return the
    terminal progress scene it writes into the tracked comment."""
    api_calls, posted = [], []
    comments = (
        _old_pr_round_comments(count=old_pr_rounds) if old_pr_rounds else []
    ) + [_opened_pr_scene_comment(round_no=scene_round)]
    _wait_delivery_fake_gh(
        monkeypatch, pr_state=pr_state,
        labels=[{
            "name": "ai-pr-opened" if pr_state == "OPEN"
            else "ai-fix-needed",
        }],
        comments=comments,
        fail_progress=lambda command: False,
        api_calls=api_calls, posted=posted,
    )
    monkeypatch.setattr(seam, "edit_issue", Mock())
    monkeypatch.setattr(seam, "comment_issue", Mock())
    journal.set_run_id("a1b2c3d4")
    runner.delivery_step(
        "https://github.com/owner/repo/pull/46",
        {"number": 39, "title": "t", "body": ""},
        # The worktree derived from this repo_dir does not exist, so the
        # review fails AFTER the trusted scene was recovered.
        config_domain.RunnerConfig(repo_dir=Path("/srv/repo")), "owner/repo",
    )
    bodies = patched_comment_bodies(api_calls)
    assert bodies, "the tracked progress comment was not updated"
    return bodies[-1]


# Issue #1772: five rounds on an EARLIER PR, then a new PR at round 0; and
# a single PR whose scene round is 3 (the row is rendered from round 3 on).
# The reported round is the round the review is ON (Issue #1779): the new
# PR's is round 1 (no row), the three-round PR's is round 4.
_CURRENT_ROUND_CASES = [
    (5, 0, None),
    (0, 3, "4"),
]


@pytest.mark.parametrize(
    ("old_pr_rounds", "scene_round", "expected_round"), _CURRENT_ROUND_CASES,
)
def test_delivery_step_review_failure_reports_the_current_pr_round(
        monkeypatch, old_pr_rounds, scene_round, expected_round,
):
    """Issue #1772 acceptance 1/2 on the review path: the failure report
    shows the CURRENT PR's scene round — the number the review loop reads
    — never a recount of an earlier PR's rounds."""
    scene_body = _current_round_scene_body(
        monkeypatch, pr_state="OPEN",
        old_pr_rounds=old_pr_rounds, scene_round=scene_round,
    )
    assert "- role: review" in scene_body
    assert "worktree missing" in scene_body
    assert _round_row_present(scene_body, expected_round)


@pytest.mark.parametrize(
    ("old_pr_rounds", "scene_round", "expected_round"), _CURRENT_ROUND_CASES,
)
def test_delivery_step_pr_closed_reports_the_current_pr_round(
        monkeypatch, old_pr_rounds, scene_round, expected_round,
):
    """Issue #1772 acceptance 1/2 on the closed-PR path: the blocked scene
    shows the CURRENT PR's scene round, not the earlier PR's rounds."""
    blocked = _current_round_scene_body(
        monkeypatch, pr_state="CLOSED",
        old_pr_rounds=old_pr_rounds, scene_round=scene_round,
    )
    assert "closed without a merge" in blocked
    assert "- role: review" in blocked
    assert _round_row_present(blocked, expected_round)


def _blocked_progress_failures(command) -> bool:
    """404 the blocked-scene progress traffic: the blocked milestone
    POST and the blocked-scene finish PATCH."""
    return (
        command[:2] == ["gh", "api"]
        and "--method" in command
        and (
            ("POST" in command
             and is_blocked_scene(" ".join(command)))
            or "PATCH" in command
        )
    )


def test_delivery_step_closed_unmerged_progress_failure_still_releases(
    monkeypatch, caplog, bind_run_id,
):
    """Issue #79: the PR is closed without a merge and the blocked-scene
    progress publishing (milestone, blocked-scene finish) 404s. The
    terminal bookkeeping must still complete — the Issue is marked
    `ai-blocked` with the failure comment — and the loop RETURNS (the
    slot is released); the progress failure is logged as
    `progress_publish_failed` only, never re-raised."""
    api_calls = []
    posted = []
    _wait_delivery_fake_gh(
        monkeypatch, pr_state="CLOSED",
        labels=[{"name": "ai-fix-needed"}],
        comments=_review_round_comments(),
        fail_progress=_blocked_progress_failures, api_calls=api_calls,
        posted=posted,
    )
    edits = []
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: edits.append(list(labels)),
    )
    comments = []
    monkeypatch.setattr(seam, "comment_issue",
        lambda number, **kwargs: comments.append(kwargs),
    )
    bind_run_id("a1b2c3d4")
    caplog.set_level("ERROR")

    # No exception: the loop completed the terminal failure and the
    # slot is released by the caller.
    runner.delivery_step(
        "https://github.com/owner/repo/pull/46",
        {"number": 39, "title": "t", "body": ""},
        config_domain.RunnerConfig(), "owner/repo",
    )

    # The `ai-blocked` transition (ONE whole-set write that clears every
    # delivery-state label present — here only `ai-fix-needed`) completed
    # even though the progress publishing 404'd (Issue #2426)...
    assert edits[-1] == ["ai-blocked"]
    # ...the failure comment was posted...
    assert any(
        "closed without a merge" in kwargs.get("body", "")
        for kwargs in comments
    )
    # ...and the progress failures were logged as bypass (the blocked
    # milestone and the blocked-scene finish were both attempted).
    assert caplog.text.count("progress_publish_failed") >= 2, caplog.text
    assert all(
        "role=review" in line
        for line in caplog.text.splitlines()
        if "progress_publish_failed" in line
    ), caplog.text
    # Nothing was posted (the fake 404s the blocked milestone POST)...
    assert not any(is_blocked_scene(body) for body in posted)
    # ...but the blocked milestone was attempted...
    attempted_milestones = [
        command for command in api_calls
        if command[:2] == ["gh", "api"]
        and "--method" in command
        and "POST" in command
        and is_blocked_scene(" ".join(command))
    ]
    assert attempted_milestones, "the blocked milestone was not attempted"
    # ...and the blocked-scene finish was still attempted (independent
    # bypass step).
    patches = [
        command for command in api_calls
        if command[:2] == ["gh", "api"]
        and command[2] == "repos/owner/repo/issues/comments/77"
        and "PATCH" in command
    ]
    assert patches, "the blocked-scene finish was not attempted"


def test_delivery_step_review_failure_progress_failure_still_releases(
    monkeypatch, caplog, bind_run_id,
):
    """Issue #79: the independent review cannot run (no trusted scene)
    and the blocked-scene progress publishing 404s. The terminal
    bookkeeping must still complete — the Issue is marked `ai-blocked`
    ALONE with the failure comment — and the loop RETURNS (the slot is
    released); the progress failure is logged as
    `progress_publish_failed` only, never re-raised."""
    api_calls = []
    posted = []
    _wait_delivery_fake_gh(
        monkeypatch, pr_state="OPEN",
        labels=[{"name": "ai-pr-opened"}],
        comments=_review_round_comments(),
        fail_progress=_blocked_progress_failures, api_calls=api_calls,
        posted=posted,
    )
    edits = []
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: edits.append(list(labels)),
    )
    comments = []
    monkeypatch.setattr(seam, "comment_issue",
        lambda number, **kwargs: comments.append(kwargs),
    )
    bind_run_id("a1b2c3d4")
    caplog.set_level("ERROR")

    # No exception: the loop completed the terminal failure and the
    # slot is released by the caller.
    runner.delivery_step(
        "https://github.com/owner/repo/pull/46",
        {"number": 39, "title": "t", "body": ""},
        config_domain.RunnerConfig(repo_dir=Path("/srv/repo")), "owner/repo",
    )

    # The `ai-blocked` transition completed even though the progress
    # publishing 404'd: ONE whole-set write (Issue #2426)...
    assert edits[-1] == ["ai-blocked"]
    # ...the failure comment was posted...
    assert any(
        "independent review" in kwargs.get("body", "")
        and "failed" in kwargs.get("body", "")
        for kwargs in comments
    )
    # ...and the progress failures were logged as bypass (the blocked
    # milestone and the blocked-scene finish were both attempted).
    assert caplog.text.count("progress_publish_failed") >= 2, caplog.text
    assert all(
        "role=review" in line
        for line in caplog.text.splitlines()
        if "progress_publish_failed" in line
    ), caplog.text
    # The blocked-scene finish was still attempted (independent bypass
    # step).
    patches = [
        command for command in api_calls
        if command[:2] == ["gh", "api"]
        and command[2] == "repos/owner/repo/issues/comments/77"
        and "PATCH" in command
    ]
    assert patches, "the blocked-scene finish was not attempted"


# --- Issue #608: external contributor PR takeover ------------------------------


EXTERNAL_PR_BODY = (
    "## CI failure: tests\n\n"
    "- branch/PR: [PR #592](https://github.com/owner.invalid/repo/pull/592)"
    " (head branch `fix/outer`)\n"
    "- external PR: [592](https://github.com/owner.invalid/repo/pull/592) —"
    " head branch `fix/outer` is outside the stable delivery naming\n"
    "<!-- orbi:external-pr:592 -->\n"
)


def _make_takeover_gh(monkeypatch, monkeypatched, tmp_path, *, pr_state="OPEN",
                      pr_base="main"):
    """Fake gh for the external-takeover claim: no stable-branch PR, the
    external PR from the body marker resolvable; progress API answered."""
    calls = []
    posted = []

    def fake_run_command(command, **kwargs):
        calls.append(command)
        if command[:3] == ["gh", "issue", "view"]:
            return json.dumps({"labels": [{"name": "ai-ready"}]})
        if command[:3] == ["gh", "issue", "list"]:
            return "[]"
        if command[:3] == ["gh", "pr", "list"]:
            return "[]"
        if command[:3] == ["gh", "pr", "view"]:
            return json.dumps({
                "state": pr_state, "url":
                    "https://github.com/owner.invalid/repo/pull/592",
                "baseRefName": pr_base, "headRefName": "fix/outer",
                "headRefOid": "e592a11",
            })
        if command[:2] == ["gh", "api"]:
            if "--method" not in command:
                return json.dumps([[]])
            method = command[command.index("--method") + 1]
            if method == "POST":
                body = command[command.index("--field") + 1]
                posted.append(body[len("body="):])
                return json.dumps({"id": 77, "body": body[len("body="):],
                                   "url": "https://x/77"})
            return ""
        return ""

    monkeypatched.append(monkeypatch.setattr(seam, "run_command", fake_run_command))
    return calls, posted


def test_process_issue_claims_external_pr_and_skips_run_pi(
    monkeypatch, tmp_path,
):
    """Issue #608 acceptance (b): a triage Issue whose body routes to an
    external contributor PR takes that PR over — run_pi never runs, the
    scene comment marks the delivery external, and the result is the
    external PR (the delivery wait reviews it FIRST)."""
    calls, posted = _make_takeover_gh(monkeypatch, [], tmp_path)
    patch_process_deps(monkeypatch, tmp_path)
    worktree_calls = []

    def fake_create_worktree(*args, **kwargs):
        worktree_calls.append(kwargs)
        path = derived_wt(tmp_path, number=608)
        path.mkdir(parents=True, exist_ok=True)
        (path / ".orbi").mkdir(exist_ok=True)
        return path

    monkeypatch.setattr(seam, "create_worktree", fake_create_worktree)
    issue = {
        "number": 608, "title": "external PR CI failure",
        "body": EXTERNAL_PR_BODY,
        "labels": [{"name": "ai-ready"}],
    }
    result = runner.process_issue(issue, make_config(tmp_path), "owner.invalid/repo")
    assert result.kind == "external-pr"
    assert result.url == "https://github.com/owner.invalid/repo/pull/592"
    # The implementer never ran: the review loop is the FIRST touch.
    assert not pi_session.run_pi.called
    # The worktree was created on the contributor's head branch.
    assert worktree_calls[0]["branch"] == "fix/outer"
    assert worktree_calls[0]["pr_number"] == 592
    assert worktree_calls[0]["existing_branch"] is True
    # The run state carries the external branch identity.
    state = json.loads(
        (derived_wt(tmp_path, number=608) / ".orbi" / "run-state.json")
        .read_text(),
    )
    assert state["branch"] == "fix/outer"
    # The scene comment marks the delivery external (the resume contract).
    scene = [
        command[-1] for command in calls
        if command[:2] == ["gh", "issue"] and "comment" in command
        and "Orbi opened PR:" in command[-1]
    ]
    assert len(scene) == 1
    assert "- external: true" in scene[0]
    assert "run_id=a1b2c3d4" in scene[0]


def test_process_issue_external_pr_closed_claims_fresh(monkeypatch, tmp_path):
    """The external PR in the marker is no longer open (merged by a human
    or closed): the claim is a normal fresh internal delivery."""
    _make_takeover_gh(monkeypatch, [], tmp_path, pr_state="CLOSED")
    patch_process_deps(monkeypatch, tmp_path)
    issue = {
        "number": 608, "title": "external PR CI failure",
        "body": EXTERNAL_PR_BODY,
        "labels": [{"name": "ai-ready"}],
    }
    result = runner.process_issue(issue, make_config(tmp_path), "owner.invalid/repo")
    assert result.kind == "pr"
    assert result.url == "https://github.com/owner.invalid/repo/pull/40"
    assert pi_session.run_pi.called


def test_process_issue_claims_fresh_with_surviving_stable_branch(
    monkeypatch, tmp_path, caplog,
):
    """Issue #1594: a requeued Issue whose stable delivery branch survived
    the earlier blocked run (present on origin, no open PR, no
    ai-in-progress label) is resumed by implementation ON that branch.

    The pre-claim race guard must not mistake the pre-existing branch for
    one that 'appeared' in the claim window and yield forever: the same
    Issue would be re-picked every tick and every Issue queued behind it
    would starve."""
    make_fake_gh(monkeypatch, in_progress=False)
    patch_process_deps(monkeypatch, tmp_path)
    # The branch is present at the scan AND at the pre-claim recheck.
    monkeypatch.setattr(seam, "stable_branch_exists", lambda *a, **k: True)
    worktree_calls = []

    def fake_create_worktree(*args, **kwargs):
        worktree_calls.append(kwargs)
        path = derived_wt(tmp_path)
        path.mkdir(parents=True, exist_ok=True)
        (path / ".orbi").mkdir(exist_ok=True)
        return path

    monkeypatch.setattr(seam, "create_worktree", fake_create_worktree)
    issue = {
        "number": 18, "title": "requeued blocked delivery", "body": "body",
        "labels": [{"name": "ai-ready"}],
    }
    with caplog.at_level("INFO"):
        result = runner.process_issue(
            issue, make_config(tmp_path), "owner.invalid/repo",
        )

    # The claim proceeded to implementation on the existing branch...
    assert worktree_calls, "the claim never reached worktree creation"
    assert worktree_calls[0].get("existing_branch") is True
    assert result.kind == "pr"
    # ...and the false race guard never fired.
    assert "claim_yield" not in caplog.text


def _external_wait_fake(monkeypatch, *, pr_state, fail_progress=None):
    """delivery_step fake for the external takeover scenes: the PR
    state drives the MERGED / CLOSED branches; issue close and comments
    are recorded."""
    close_calls = []
    comments: list = []

    def fake_run(command, **kwargs):
        if command[:3] == ["gh", "pr", "view"]:
            return json.dumps({"state": pr_state})
        if command[:3] == ["gh", "issue", "close"]:
            close_calls.append(command)
            return ""
        return json.dumps({"labels": [{"name": "ai-pr-opened"}]})

    monkeypatch.setattr(seam, "run_command", fake_run)
    return close_calls, comments


def test_delivery_step_external_merge_closes_the_triage_issue(
    monkeypatch, bind_run_id,
):
    """Issue #608: merging the external PR closes the triage Issue (the
    PR body carries no `Fixes #N` for it) — 合并外部 PR 即关票."""
    close_calls, _ = _external_wait_fake(monkeypatch, pr_state="MERGED")
    monkeypatch.setattr(seam, "comment_issue", Mock())
    bind_run_id("a1b2c3d4")
    runner.delivery_step(
        "https://github.com/owner.invalid/repo/pull/592",
        {"number": 608, "title": "t", "body": ""},
        config_domain.RunnerConfig(repo_dir=Path("/srv/repo"), base_branch="main"),
        "owner.invalid/repo", external_takeover=True,
    )
    assert close_calls == [
        ["gh", "issue", "close", "608", "--repo", "owner.invalid/repo"],
    ]
    body = runner.comment_issue.call_args.kwargs["body"]
    assert "<!-- orbi:run=a1b2c3d4 -->" in body
    assert "external PR" in body


def test_delivery_step_external_close_failure_never_rewrites(
    monkeypatch, caplog, bind_run_id,
):
    """The merge already landed: a failed close/comment is logged
    (bypass) — the delivered fact is never rewritten as a failure."""
    _external_wait_fake(monkeypatch, pr_state="MERGED")

    def failing_close(command, **kwargs):
        if command[:3] == ["gh", "issue", "close"]:
            raise subprocess.CalledProcessError(1, command, stderr="boom")
        return json.dumps({"state": "MERGED"})

    monkeypatch.setattr(seam, "run_command", failing_close)
    monkeypatch.setattr(seam, "comment_issue", Mock())
    bind_run_id("a1b2c3d4")
    caplog.set_level("ERROR")
    runner.delivery_step(
        "https://github.com/owner.invalid/repo/pull/592",
        {"number": 608, "title": "t", "body": ""},
        config_domain.RunnerConfig(repo_dir=Path("/srv/repo"), base_branch="main"),
        "owner.invalid/repo", external_takeover=True,
    )
    assert "external_takeover_close_failed" in caplog.text


def test_delivery_step_external_closed_requeues_for_internal_redo(
    monkeypatch, bind_run_id,
):
    """Issue #608: the external PR was closed without a merge (the
    contributor withdrew, or a maintainer rejected it) — the 放弃/不可修
    fallback requeues the Issue (`ai-ready`) for an internal redo and
    never marks `ai-blocked`. The supersession is explained on the PR
    thread too: the contributor watches their PR, never the triage
    Issue (docs/contributing.mdx)."""
    _external_wait_fake(monkeypatch, pr_state="CLOSED")
    edits = []
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: edits.append(list(labels)),
    )
    commented = []
    monkeypatch.setattr(seam, "comment_issue",
        lambda number, **kwargs: commented.append(kwargs),
    )
    pr_commented = []
    monkeypatch.setattr(
        failure_report, "comment_pr",
        lambda number, **kwargs: pr_commented.append(
            (number, kwargs["body"]),
        ),
    )
    bind_run_id("a1b2c3d4")
    runner.delivery_step(
        "https://github.com/owner.invalid/repo/pull/592",
        {"number": 608, "title": "t", "body": ""},
        config_domain.RunnerConfig(repo_dir=Path("/srv/repo"), base_branch="main"),
        "owner.invalid/repo", external_takeover=True,
    )
    assert edits == [["ai-ready"]]
    assert any(
        "closed without" in kwargs.get("body", "")
        and "internal" in kwargs.get("body", "")
        for kwargs in commented
    )
    # The supersession story reaches the contributor on the closed PR.
    assert len(pr_commented) == 1
    pr_number, pr_body = pr_commented[0]
    assert pr_number == 592
    assert "closed without" in pr_body and "internal" in pr_body
    assert "Issue #608" in pr_body
    assert "<!-- orbi:run=a1b2c3d4 -->" in pr_body


def _safe_publish_pin(source: str) -> tuple[int, list[str]]:
    """Scan one Python source; return (publish call count, violations).

    The Issue #294 pin: every bare `publish(...)` call forwards exactly
    one keyword `action` (the four constant `safe_publish` params stay
    in the per-function `functools.partial` binding); a direct
    `safe_publish(...)` call anywhere is a violation.
    """
    repeats: list[str] = []
    publish_calls = 0
    for node in ast.walk(ast.parse(source)):
        if not (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)):
            continue
        if node.func.id == "safe_publish":
            repeats.append(f"line {node.lineno}: direct safe_publish call")
        elif node.func.id == "publish":
            publish_calls += 1
            bad = (["<positional>"] if node.args else []) + [
                keyword.arg for keyword in node.keywords
                if keyword.arg != "action"
            ]
            if bad:
                repeats.append(
                    f"line {node.lineno}: publish passes {', '.join(bad)}"
                )
    return publish_calls, repeats


def test_safe_publish_pin_detects_the_boilerplate_debt():
    """The detector really detects: a direct `safe_publish` call, a
    repeated context param and a positional publish arg all violate."""
    calls, repeats = _safe_publish_pin(
        "safe_publish(action=f)\n"
        "publish(action=f, run_id='r')\n"
        "publish(f)\n"
    )
    assert calls == 2
    assert len(repeats) == 3
    assert "direct safe_publish call" in repeats[0]
    assert "publish passes run_id" in repeats[1]
    assert "publish passes <positional>" in repeats[2]


def test_safe_publish_call_sites_pass_only_action():
    """Issue #294: the four constant `safe_publish` params (`run_id`,
    `issue`, `source_repo`, `role`) are bound once per function with a
    local `publish = functools.partial(...)`. Every call site forwards
    only `action`; a direct `safe_publish(...)` call anywhere is the
    boilerplate debt this pin rejects."""
    calls, repeats = _safe_publish_pin(
        Path(runner.__file__).read_text(encoding="utf-8")
    )
    assert calls, "no publish call sites found - the pin is blind"
    assert repeats == [], (
        "publish call sites must forward only action= (bind the "
        f"constant context once per function, Issue #294): {repeats}"
    )


def test_process_ticket_only_publishes_the_bound_context(monkeypatch):
    """Issue #294: every publish of the ticket-only path carries the
    exact bound context (run_id, issue, source_repo, role) and only
    the action varies per call site — the AST pin above cannot see the
    bound values, this behavioral path can."""
    issue = {"number": 99, "title": "Launch thread", "body": "Write copy",
             "labels": [{"name": "ai-content-only"}]}
    seen = []
    monkeypatch.setattr(seam, "new_run_id", lambda: "a1b2c3d4")
    monkeypatch.setattr(seam, "set_run_id", lambda run_id: None)
    monkeypatch.setattr(seam, "edit_issue", lambda *args, **kwargs: None)
    monkeypatch.setattr(seam, "comment_issue", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        pi_session, "run_ticket_agent", lambda *args, **kwargs: "content")
    monkeypatch.setattr(runner, "ProgressPublisher", Mock())
    monkeypatch.setattr(seam, "issue_labels", lambda *a, **k: [])
    monkeypatch.setattr(seam, "set_issue_labels", lambda *a, **k: None)
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: "")
    monkeypatch.setattr(seam, "safe_publish", lambda **kwargs: seen.append(kwargs))

    runner.process_ticket_only(issue, config_domain.RunnerConfig(repo_dir=Path("/repo")), "o/r")

    # ensure (claim) -> delivered milestone -> finish.
    assert len(seen) == 3
    for kwargs in seen:
        assert kwargs["run_id"] == "a1b2c3d4"
        assert kwargs["issue"] == 99
        assert kwargs["source_repo"] == "o/r"
        assert kwargs["role"] == runner.ROLE_TICKET
        assert callable(kwargs["action"])


def _progress_block_payloads(calls):
    """The parsed progress-block payloads of the comment PATCHes."""
    payloads = []
    for command in calls:
        if command[:2] != ["gh", "api"] or "--method" not in command:
            continue
        if "PATCH" not in command:
            continue
        body = command[command.index("--field") + 1][len("body="):]
        match = re.search(r"<!-- orbi:progress:v1 (\{.*?\}) -->", body)
        assert match is not None, body
        payloads.append(json.loads(match.group(1)))
    return payloads


def test_review_round_reports_checks_then_merge_in_the_same_comment(
    monkeypatch, tmp_path,
):
    """Issue #1657: the Runner's own actions set `checks` (the merge
    gate's CI-check action on the reviewed head) and `merge` (the
    merged finish) in the one existing progress comment, and the
    block agrees with the readable step line."""
    pass_verdict = "REVIEW_VERDICT " + json.dumps({
        "verdict": "pass", "head": "h1", "blockers": 0, "majors": 0,
        "minors": 0, "findings": [],
    })
    merged, edits, calls, posted = _run_review_and_merge(
        monkeypatch, tmp_path, verdict=pass_verdict,
    )
    assert merged is True
    payloads = _progress_block_payloads(calls)
    assert [payload["step"] for payload in payloads][-2:] == [
        "checks", "merge",
    ], payloads
    assert all(payload["reported_at"] for payload in payloads)
    checks_body = [
        command[command.index("--field") + 1][len("body="):]
        for command in calls
        if command[0] == "gh" and command[1] == "api" and "PATCH" in command
        and command[2].startswith("repos/owner.invalid/repo/issues/comments/")
    ][-2]
    assert "- step: checks" in checks_body




# --- Issue #1826: the fixed project status link in real task notifications


STATUS_URL = "https://tasks.example.org/project-status?repo=example%2Fwidget"


def test_process_issue_notifications_carry_the_configured_status_link(
    monkeypatch, tmp_path,
):
    """The real orchestration entry posts the operator's fixed link in the
    run's task notifications, before the routine diagnostics — while the
    branding attribution stays disabled, because the link is independent
    of it (Issue #1826)."""
    calls, posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    from dataclasses import replace

    config = replace(
        make_config(tmp_path), status_url=STATUS_URL,
        attribution_footer=False,
    )
    runner.process_issue(make_issue(), config, "owner.invalid/repo")

    link = f"**Project status:** [Open project status]({STATUS_URL})"
    started = [body for body in posted if "Orbi started Pi:" in body]
    progress_posts = [body for body in posted if "**Orbi progress**" in body]
    assert started and progress_posts
    assert link in started[0]
    assert "**#18 Publish progress**" in started[0]
    body = progress_posts[-1]
    header_at = body.splitlines().index("**Orbi progress**")
    assert body.splitlines()[header_at + 2] == "**#18 Publish progress**"
    assert body.splitlines()[header_at + 3] == link
    # The milestone notifications (plan ready, findings, merged) go
    # through the same publisher seam at the GitHub boundary.
    milestone_posts = []

    def fake_milestone_gh(command, **kwargs):
        if "--method" not in command:
            # The plan-ready dedup reads the comment list before posting.
            return json.dumps([[]])
        milestone_posts.append(command[command.index("--field") + 1][5:])
        return json.dumps({"id": 88})

    milestone_publisher = progress.ProgressPublisher(
        18, "owner.invalid/repo", "a1b2c3d4", run_command=fake_milestone_gh,
        language_code="en", status_url=STATUS_URL,
    )
    plan_milestone.publish(milestone_publisher, derived_wt(tmp_path))
    milestone_publisher.milestone(
        "merged: https://github.com/owner.invalid/repo/pull/40 "
        "(merge_commit=m1 review_rounds=1 external_commits=0 commits=1)"
    )
    (derived_wt(tmp_path) / ".orbi").mkdir(parents=True, exist_ok=True)
    (derived_wt(tmp_path) / ".orbi" / "plan.md").write_text("# Plan\n")
    plan_milestone.publish(milestone_publisher, derived_wt(tmp_path))
    assert len(milestone_posts) == 2
    assert all(link in body for body in milestone_posts)
    # The plan-ready milestone keeps its own event text (the publisher's
    # notifications carry the run's identity + link, never a new state).
    assert "plan ready" in milestone_posts[-1]


def test_process_issue_notifications_stay_github_only_without_status_url(
    monkeypatch, tmp_path,
):
    """Omitting the optional value is quiet: no link, no placeholder."""
    calls, posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    runner.process_issue(make_issue(), make_config(tmp_path), "owner.invalid/repo")
    assert posted
    assert not any("Open project status" in body for body in posted)
    assert not any("Project status" in body for body in posted)


@pytest.mark.parametrize(
    ("raw", "reason", "language_code"),
    [
        ("https://user:secret@tasks.example.org/status", "userinfo_not_allowed",
         language.LANGUAGE_EN),
        # Issue #1830: the authority is `:443` — nonempty, but with no
        # hostname — so the value must be rejected like any other invalid one.
        # The same delivery posts its English and Chinese notification body.
        ("https://:443/status", "missing_host", language.LANGUAGE_EN),
        ("https://:443/status", "missing_host", language.LANGUAGE_ZH),
        ("https://:443?repo=owner%2Frepo", "missing_host",
         language.LANGUAGE_EN),
        ("https://:443?repo=owner%2Frepo", "missing_host",
         language.LANGUAGE_ZH),
    ],
)
def test_invalid_status_url_warns_and_the_same_delivery_continues(
    monkeypatch, tmp_path, caplog, raw, reason, language_code,
):
    """The real config loader ignores an invalid optional value with ONE
    safe warning (never the raw value) and the run's delivery continues
    exactly like an unconfigured host: GitHub links only, no link comment,
    no failed start (Issue #1826, #1830).

    The same delivery posts its English and Chinese notification bodies
    without a project-status link for the rejected value."""
    import logging
    from dataclasses import replace

    caplog.set_level(logging.WARNING, logger="orbi.bootstrap")
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        f'source_repos = ["owner.invalid/repo"]\nstatus_url = "{raw}"\n',
        encoding="utf-8",
    )
    loaded = config_domain.load_config(config_path)
    assert loaded.status_url is None
    status_url_warnings = [
        record for record in caplog.records
        if "key=status_url" in record.getMessage()
    ]
    assert len(status_url_warnings) == 1
    assert f"reason={reason}" in status_url_warnings[0].getMessage()
    assert not any(raw in record.getMessage() for record in caplog.records)

    calls, posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)
    config = replace(
        loaded, repo_dir=tmp_path, prompt=tmp_path / "prompt.md",
        base_branch="main", message_language=language_code,
    )
    runner.process_issue(make_issue(), config, "owner.invalid/repo")
    header = language.text(language_code, "progress.header")
    assert header in {line for body in posted for line in body.splitlines()}
    assert not any("Project status" in body for body in posted)
    assert not any("项目状态" in body for body in posted)
    assert not any(raw in body for body in posted)


# --- the cross-deployment fresh-claim race (Issue #2298) -------------------


def _started_scene(login: str, run_id: str) -> dict:
    """One executor's started comment, as GitHub reports it."""
    return {
        "author": {"login": login},
        "body": (
            f"<!-- orbi:run={run_id} -->\n"
            "<!-- orbi:comment=started -->\n"
            "**Orbi started Pi:** run details"
        ),
    }


def test_fresh_claim_yields_when_another_executor_already_started(
    monkeypatch, tmp_path, caplog,
):
    """Issue #2298 acceptance: the later fresh claim stops its round.

    Another account (cloud) already started the Issue, so the comment list
    this executor re-reads carries that live start; it posted its own
    started comment into the same list and yields: no Pi session, no
    progress comment, no label change and only its OWN worktree removed.
    The winner's labels and branch stay untouched."""
    other = _started_scene("cloud", "bbbb1111")
    calls, posted = make_fake_gh(monkeypatch, comments=[other])
    patch_process_deps(monkeypatch, tmp_path)
    edit_issue = seam.edit_issue

    with caplog.at_level("INFO"):
        result = runner.process_issue(
            make_issue(), make_config(tmp_path), "owner.invalid/repo",
        )

    assert result == runner.IssueResult("claim-yielded", None)
    # This executor kept its own started comment (the loser's record)...
    assert any("Orbi started Pi:" in body for body in posted)
    # ...and never reached the progress comment or Pi.
    assert not any("**Orbi progress**" in body for body in posted)
    assert not pi_session.run_pi.called
    # No label change after the claim: nothing removed, nothing blocked.
    assert [
        command for command in calls
        if command[0] == "gh" and command[1] == "issue"
        and command[2] == "edit"
    ] == []
    # The claim write itself landed before the yield; nothing removed it
    # (Issue #2369: one whole-set replacement).
    assert _label_writes(calls) == [[
        "gh", "api", "--method", "PUT",
        "repos/owner.invalid/repo/issues/18/labels",
        "-f", "labels[]=ai-in-progress", "--include",
    ]]
    assert edit_issue.call_args_list == []
    # Only its own local worktree is removed.
    assert not derived_wt(tmp_path).exists()
    assert "claim_yield" in caplog.text
    assert "reason=other_executor_started" in caplog.text


def test_fresh_claim_runs_when_no_other_executor_started(
    monkeypatch, tmp_path, caplog,
):
    """The winning side: no other live start in the comment list, so the
    round continues into Pi and the delivery."""
    calls, posted = make_fake_gh(monkeypatch)
    patch_process_deps(monkeypatch, tmp_path)

    with caplog.at_level("INFO"):
        result = runner.process_issue(
            make_issue(), make_config(tmp_path), "owner.invalid/repo",
        )

    assert result.kind == "pr"
    assert pi_session.run_pi.called
    assert any("Orbi started Pi:" in body for body in posted)
    assert "claim_yield" not in caplog.text
