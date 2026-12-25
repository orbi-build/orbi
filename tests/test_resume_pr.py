"""Resume the same PR from its opened-PR state (Issue #45, #82).

Unit tests for the runner's resume path: an Issue in an opened-PR state
(`ai-pr-opened` or `ai-fix-needed`) carries a run-scoped scene in its
`Orbi opened PR:` comment. The next tick recovers run_id, branch,
worktree and PR URL from that comment and resumes the delivery on the
ORIGINAL branch, worktree and PR. Issue #82 removed the cold-start
fixer: both states resume into the SAME independent review session,
which fixes findings in the same session. Failures mark the Issue
`ai-blocked` and preserve the PR, branch and worktree.
"""
from orbi import config as config_domain
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

import orbi.gitops as gitops
import orbi.claim as claim
import orbi.human_review_gate as human_review_gate
import orbi.resume_scan as resume_scan
import orbi.failure as failure
import orbi.failure_report as failure_report
import orbi.comment_trust as comment_trust
import orbi.runner as runner
import orbi.pr_verification as pr_verification
import orbi.resume_verification as resume_verification
import orbi.human_review as human_review
import orbi.review_merge as review_merge
import orbi.run_state as run_state
import orbi.pi_session as pi_session
from orbi.run_fields import RunFields
from orbi import language
from orbi import progress
from orbi import tick_reads
from orbi.delivery_labels import (
    AWAITING_MERGE_LABEL, HUMAN_REVIEW_LABEL, IN_PROGRESS_LABEL,
    PR_OPENED_LABEL, READY_LABEL,
)
from orbi import scene as scene_mod

# Issue #1826: the operator's one optional project status page.
TASK_STATUS_URL = "https://tasks.example.org/project-status?repo=example%2Fwidget"
from tests.test_progress_wiring import make_fake_gh
from tests.fakes.progress import (
    patched_comment_bodies, progress_comment_body,
)
from tests.fakes.github import FakeGh, command_is
from tests.fakes.gitops import FakeGit
import tests.fakes.review_round as review_round_fakes
from seam import resume_deps, seam
import orbi.journal as journal
import orbi.github as github


# Issue #1806: a comment is trusted (and a scene usable) when its author
# can WRITE to the repository, so these scenarios name their maintainers
# and everyone else reads as no access. The permission read is faked at
# the seam, so the fixtures speak in logins rather than GitHub state.
_WRITERS = frozenset({
    "maintainer", "xqliu", "orbi-dev-test", "orbi-build", "reviewer",
})


def _gh_status_for_this_suite(command, *args, **kwargs):
    """Answer the credential read the trust fallback makes, and only that.

    A comment from a non-writer falls through to the own-account trust
    fallback, which reads the RUNNER's own credential with
    ``gh auth status``. On a host or CI job with no GitHub login that
    read fails, and a test of the trust gate would then fail for a reason
    that is not its subject: pin the account here. Any other command is
    not this suite's subject — the tests patch the seam they need, and
    this default makes an unexpected subprocess a loud failure instead of
    a host-dependent answer. A scenario that exercises the identity
    resolution itself patches this seam in its own body, which wins.
    """
    assert [str(part) for part in command][:3] == ["gh", "auth", "status"], (
        f"unexpected command in a resume-scene test: {command}"
    )
    return (
        "github.com\n"
        "  \u2713 Logged in to github.com account orbi-bot (keyring)\n"
        "  - Active account: true\n"
        "  - Git operations protocol: https\n"
    )


@pytest.fixture(autouse=True)
def _repository_permissions(monkeypatch):
    monkeypatch.setattr(
        seam, "repository_permission",
        lambda login, *, repo: "admin" if login in _WRITERS else "none",
    )
    monkeypatch.setattr(seam, "run_command", _gh_status_for_this_suite)

from orbi.delivery_scene import RunContext


FAKE_RUN_ID = "a1b2c3d4"
FAKE_BRANCH = f"orbi/owner-repo-issue-9"
FAKE_WORKTREE = "/srv/repo/.worktrees/orbi-owner-repo-issue-9-a1b2c3d4"
FAKE_PR_URL = "https://github.com/owner/repo/pull/9"
# The merge commit of a MERGED scene PR (`gh pr view --json mergeCommit`),
# the fact a resume closeout journals (Issue #1895).
MERGED_COMMIT = "9f1e2d3c4b5a69788796a5b4c3d2e1f009182736"


def test_missing_pr_scene_recovery_republishes_from_run_state(monkeypatch):
    issue = {"number": 9}
    worktree = Path("/tmp/delivery")
    state = {"branch": "orbi/owner-repo-issue-9"}
    monkeypatch.setitem(
        runner.__dict__, "worktree_resume_scene",
        lambda *_args: (FAKE_RUN_ID, worktree),
    )
    monkeypatch.setitem(run_state.__dict__, "read_run_state", lambda _path: state)
    monkeypatch.setattr(
        seam, "open_pr_for_branch",
        lambda *_args: {"baseRefName": "main", "baseRefOid": "a" * 40,
                        "url": FAKE_PR_URL},
    )
    posted = []
    monkeypatch.setattr(
        seam, "comment_issue", lambda number, **kwargs: posted.append(kwargs["body"]),
    )
    found = runner._recover_missing_pr_scene(issue, "owner/repo", Path("/tmp/repo"), language_code="en")
    assert found.parsed.run_id == FAKE_RUN_ID
    assert found.parsed.pr_url == FAKE_PR_URL
    assert posted and "Orbi opened PR:" in posted[0]
    # Issue #1660: the re-posted scene is a Runner-owned opened-PR
    # comment, so its headline follows the bound message language; the
    # machine scene block the resume parses stays language-independent.
    posted.clear()
    found = runner._recover_missing_pr_scene(
        issue, "owner/repo", Path("/tmp/repo"), language_code="zh",
    )
    assert found is not None and found.parsed.pr_url == FAKE_PR_URL
    assert posted and "Orbi 已开启 PR：" in posted[0]
    parsed = scene_mod.parse(posted[0])
    assert parsed is not None and parsed.pr_url == FAKE_PR_URL


def test_missing_pr_scene_retry_stays_recoverable_on_write_failure(monkeypatch):
    issue = {"number": 9}
    worktree = Path("/tmp/delivery")
    monkeypatch.setitem(
        runner.__dict__, "worktree_resume_scene",
        lambda *_args: (FAKE_RUN_ID, worktree),
    )
    monkeypatch.setitem(run_state.__dict__, "read_run_state", lambda _path: {"branch": "branch"})
    monkeypatch.setattr(
        seam, "open_pr_for_branch",
        lambda *_args: {"baseRefName": "main", "baseRefOid": "a" * 40,
                        "url": FAKE_PR_URL},
    )
    monkeypatch.setattr(seam, "comment_issue", lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("down")))
    assert runner._recover_missing_pr_scene(issue, "owner/repo", Path("/tmp/repo"), language_code="en") is None
    assert runner._has_recoverable_pr_scene(issue, "owner/repo", Path("/tmp/repo"))


def test_missing_pr_scene_helper_handles_unavailable_state_pr_and_bad_pr(monkeypatch):
    issue = {"number": 9}
    worktree = Path("/tmp/delivery")
    monkeypatch.setitem(runner.__dict__, "worktree_resume_scene", lambda *_args: (FAKE_RUN_ID, worktree))
    monkeypatch.setitem(run_state.__dict__, "read_run_state", lambda _path: None)
    assert runner._recover_missing_pr_scene(issue, "owner/repo", Path("/tmp/repo"), language_code="en") is None
    monkeypatch.setitem(run_state.__dict__, "read_run_state", lambda _path: {"branch": "branch"})
    monkeypatch.setattr(seam, "open_pr_for_branch", lambda *_args: None)
    assert runner._recover_missing_pr_scene(issue, "owner/repo", Path("/tmp/repo"), language_code="en") is None
    monkeypatch.setattr(seam, "open_pr_for_branch", lambda *_args: {"url": FAKE_PR_URL})
    assert runner._recover_missing_pr_scene(issue, "owner/repo", Path("/tmp/repo"), language_code="en") is None


def test_missing_pr_scene_helper_handles_no_resume_and_unparseable_scene(monkeypatch):
    issue = {"number": 9}
    monkeypatch.setitem(runner.__dict__, "worktree_resume_scene", lambda *_args: None)
    assert runner._recover_missing_pr_scene(issue, "owner/repo", Path("/tmp/repo"), language_code="en") is None
    monkeypatch.setitem(runner.__dict__, "worktree_resume_scene", lambda *_args: (FAKE_RUN_ID, Path("/tmp/delivery")))
    monkeypatch.setitem(run_state.__dict__, "read_run_state", lambda _path: {"branch": "branch"})
    monkeypatch.setattr(seam, "open_pr_for_branch", lambda *_args: {
        "baseRefName": "main", "baseRefOid": "a" * 40, "url": FAKE_PR_URL,
    })
    monkeypatch.setattr(seam, "comment_issue", lambda *_args, **_kwargs: None)
    monkeypatch.setitem(run_state.__dict__, "parse_pr_comment", lambda _body: None)
    assert runner._recover_missing_pr_scene(issue, "owner/repo", Path("/tmp/repo"), language_code="en") is None


def test_has_recoverable_pr_scene_handles_probe_failure(monkeypatch):
    worktree = Path("/tmp/delivery")
    monkeypatch.setitem(
        runner.__dict__, "worktree_resume_scene",
        lambda *_args: (FAKE_RUN_ID, worktree),
    )
    monkeypatch.setitem(
        run_state.__dict__, "read_run_state",
        lambda _path: {"branch": "branch"},
    )
    monkeypatch.setattr(
        seam, "open_pr_for_branch",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("down")),
    )
    assert runner._has_recoverable_pr_scene(
        {"number": 9}, "owner/repo", Path("/tmp/repo"),
    )


def test_has_recoverable_pr_scene_handles_outer_probe_failure(monkeypatch):
    monkeypatch.setitem(
        runner.__dict__, "worktree_resume_scene",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("down")),
    )
    assert not runner._has_recoverable_pr_scene(
        {"number": 9}, "owner/repo", Path("/tmp/repo"),
    )


def test_has_recoverable_pr_scene_handles_missing_state(monkeypatch):
    worktree = Path("/tmp/delivery")
    monkeypatch.setitem(
        runner.__dict__, "worktree_resume_scene",
        lambda *_args: (FAKE_RUN_ID, worktree),
    )
    monkeypatch.setitem(run_state.__dict__, "read_run_state", lambda _path: None)
    assert not runner._has_recoverable_pr_scene(
        {"number": 9}, "owner/repo", Path("/tmp/repo"),
    )


def test_has_recoverable_pr_scene_rejects_missing_pr(monkeypatch):
    worktree = Path("/tmp/delivery")
    monkeypatch.setitem(
        runner.__dict__, "worktree_resume_scene",
        lambda *_args: (FAKE_RUN_ID, worktree),
    )
    monkeypatch.setitem(
        run_state.__dict__, "read_run_state",
        lambda _path: {"branch": "branch"},
    )
    monkeypatch.setattr(
        seam, "open_pr_for_branch", lambda *_args: None,
    )
    assert not runner._has_recoverable_pr_scene(
        {"number": 9}, "owner/repo", Path("/tmp/repo"),
    )


def test_missing_pr_scene_recovery_clears_scene_timestamp(monkeypatch):
    monkeypatch.setitem(runner.__dict__, "worktree_resume_scene", lambda *_args: (FAKE_RUN_ID, Path("/tmp/delivery")))
    monkeypatch.setitem(run_state.__dict__, "read_run_state", lambda _path: {"branch": "branch"})
    monkeypatch.setattr(seam, "open_pr_for_branch", lambda *_args: {
        "baseRefName": "main", "baseRefOid": "a" * 40, "url": FAKE_PR_URL,
    })
    monkeypatch.setattr(seam, "comment_issue", lambda *_args, **_kwargs: None)
    monkeypatch.setitem(
        run_state.__dict__, "parse_pr_comment", lambda _body: scene_for(),
    )
    # The re-posted comment was never read back from GitHub, so the
    # recovered scene carries no `createdAt` stamp.
    assert runner._recover_missing_pr_scene(
        {"number": 9}, "owner/repo", Path("/tmp/repo"), language_code="en",
    ) == run_state.ResumeScene(parsed=scene_for(), scene_at=None)


def test_pick_missing_pr_scene_recovers_or_defers_or_blocks(monkeypatch, tmp_path):
    issue = {"number": 9, "title": "delivery", "state": "OPEN",
             "labels": [{"name": "ai-pr-opened"}], "body": ""}
    monkeypatch.setattr(seam, "slot_held_deliveries", lambda *_args: set())
    monkeypatch.setattr(seam, "list_issues", lambda *args, **kwargs: [issue])
    monkeypatch.setattr(seam, "issue_comments", lambda *args, **kwargs: [])
    monkeypatch.setitem(runner.__dict__, "_route_external_pr_ticket", lambda *_args, **k: False)
    monkeypatch.setattr(seam, "apply_label_patch", lambda *args, **kwargs: None)
    monkeypatch.setattr(seam, "comment_issue", lambda *args, **kwargs: None)
    # Issue #1473: the recovered scene carries its PR URL (the real
    # recovery parses the comment's scene, which always carries it) and
    # the scan's CI read is answered with a completed/success rollup,
    # so the RESUME_REVIEW route runs its normal branch instead of the
    # read-failure fallback.
    monkeypatch.setattr(
        seam, "pr_delivery_rollup",
        lambda pr_url, repo: ("OPEN", [
            {"name": "tests", "status": "COMPLETED",
             "conclusion": "SUCCESS"},
        ]),
    )
    monkeypatch.setitem(
        runner.__dict__, "_recover_missing_pr_scene",
        lambda *args, **kwargs: make_resume_scene(),
    )
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1, tmp_path,
        hooks=resume_deps(), language_code="en",
    )[1].parsed.run_id == FAKE_RUN_ID
    monkeypatch.setitem(runner.__dict__, "_recover_missing_pr_scene", lambda *args, **k: None)
    monkeypatch.setitem(runner.__dict__, "_has_recoverable_pr_scene", lambda *args: True)
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1, tmp_path,
        hooks=resume_deps(), language_code="en",
    ) is None
    monkeypatch.setitem(runner.__dict__, "_has_recoverable_pr_scene", lambda *args, **k: False)
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1, tmp_path,
        hooks=resume_deps(), language_code="en",
    ) is None


@pytest.fixture(autouse=True)
def _reset_run_id(bind_run_id):
    """Each test starts without a bound run id."""
    bind_run_id(None)


def opened_pr_comment(run_id=FAKE_RUN_ID,
                      base_branch="main", base_sha="abc123def456",
                      pr_url=FAKE_PR_URL) -> str:
    # The runner is the only writer of this comment. It carries the run
    # scene (run_id, base, PR URL); branch and worktree are derived by
    # the runner from its own config and the run id, never parsed from a
    # comment (a public comment must not be able to name a local path).
    return (
        f"<!-- orbi:run={run_id} -->\n"
        + scene_mod.render(scene_mod.Scene(
            run_id=run_id, base_branch=base_branch,
            base_sha=base_sha, pr_url=pr_url,
        ))
        + f"\nOrbi opened PR: {pr_url}"
    )


def corrupted_scene(*, marker_run_id: str | None = None) -> str:
    """A trusted scene comment whose v1 block is present but corrupted
    (a required field is missing) — the only 损坏 shape there is now
    that the pre-v0.5.2 text grammar is gone (Issue #2068)."""
    payload = {
        "base_branch": "main", "base_sha": "abc123def456",
        "external": "", "pr_url": FAKE_PR_URL,
        "review_round": 0, "schema": 1,
    }
    head = f"<!-- orbi:run={marker_run_id} -->\n" if marker_run_id else ""
    return head + f"<!-- orbi:scene:v1 {json.dumps(payload)} -->"


def scene_for(**overrides) -> scene_mod.Scene:
    """The value `scene.parse` returns for the trusted opened-PR comment.

    Branch and worktree are NOT part of it: the runner derives them from
    its own config, the Issue number and the run id. `external` is the
    Issue #608 external-takeover marker — empty for a Runner-owned PR,
    `true` for a contributor-PR takeover. `review_round` travels with
    the scene (Issue #788): the round budget's counter, 0 when the PR
    opens. `resume_scene` wraps it in a `ResumeScene`, which adds the
    scene comment's `createdAt` (`scene_at`) beside it.
    """
    fields = {
        "run_id": FAKE_RUN_ID,
        "base_branch": "main",
        "base_sha": "abc123def456",
        "pr_url": FAKE_PR_URL,
    }
    fields.update(overrides)
    return scene_mod.Scene(**fields)


# ---------------------------------------------------------------- parse


def test_parse_pr_comment_returns_scene_for_multiline_opened_pr_comment():
    body = runner.opened_pr_comment_body(
        FAKE_RUN_ID,
        RunFields(
            run_id="a1b2c3d4", priority="normal", base_branch="main",
            base_sha="abc123def456",
        ),
        FAKE_PR_URL, language_code="en",
    )
    scene = run_state.parse_pr_comment(body)
    assert scene == scene_for()
    # Issue #786: the machine-readable record is the hidden
    # `orbi:scene:v1` block right under the run marker; the field lines
    # stay for humans only.
    scene_block = scene_mod.render(scene_mod.Scene(
        run_id=FAKE_RUN_ID,
        base_branch="main",
        base_sha="abc123def456",
        pr_url=FAKE_PR_URL,
    ))
    assert body.splitlines() == [
        f"<!-- orbi:run={FAKE_RUN_ID} -->",
        scene_block,
        f"Orbi opened PR: {FAKE_PR_URL}",
        "- base_branch: main",
        f"- run_id={FAKE_RUN_ID}",
        "- priority: normal",
        "",
        "<details><summary>Run details</summary>",
        "",
        "- base_sha: abc123def456",
        "",
        "</details>",
        "",
        f"<!-- runner={progress.runner_fingerprint()} -->",
    ]


def test_parse_pr_comment_preserves_unknown_head_counter():
    body = runner.opened_pr_comment_body(
        FAKE_RUN_ID,
        RunFields(
            run_id="a1b2c3d4", priority="normal", base_branch="main",
            base_sha="abc123def456",
        ),
        FAKE_PR_URL, language_code="en",
    )
    record = scene_mod.Scene(
        run_id=FAKE_RUN_ID, base_branch="main",
        base_sha="abc123def456", pr_url=FAKE_PR_URL,
        verdict_head_unknown_round=2,
    )
    parsed = run_state.parse_pr_comment(
        body.split(scene_mod.render(scene_mod.Scene(
            run_id=FAKE_RUN_ID, base_branch="main",
            base_sha="abc123def456", pr_url=FAKE_PR_URL,
        )), 1)[0] + scene_mod.render(record)
    )
    assert parsed.verdict_head_unknown_round == 2


def test_parse_pr_comment_returns_scene_for_the_opened_pr_comment():
    scene = run_state.parse_pr_comment(opened_pr_comment())
    assert scene == scene_for()


def test_parse_pr_comment_returns_none_for_opened_pr_text_without_a_block():
    """Issue #2068: the pre-v0.5.2 text grammar is gone, so a comment
    that only carries the readable line carries no scene at all — the
    shape a maintainer's own `Orbi opened PR: <url>` comment has."""
    body = (
        f"<!-- orbi:run={FAKE_RUN_ID} -->\n"
        f"Orbi opened PR: {FAKE_PR_URL}"
    )
    assert run_state.parse_pr_comment(body) is None


def test_parse_pr_comment_ignores_unrelated_new_format_line():
    body = runner.opened_pr_comment_body(
        FAKE_RUN_ID,
        RunFields(
            run_id="a1b2c3d4", priority="normal", base_branch="main",
            base_sha="abc123def456",
        ),
        FAKE_PR_URL, language_code="en",
    ) + "\nnot a field"
    assert run_state.parse_pr_comment(body) == scene_for()


def test_started_pi_comment_uses_multiline_field_block():
    body = runner.started_pi_comment_body(
        RunContext(
            run_id=FAKE_RUN_ID, issue=18, branch=FAKE_BRANCH,
            worktree=Path(FAKE_WORKTREE), source_repo="owner/repo",
        ),
        RunFields(
            run_id="a1b2c3d4", priority="normal", base_branch="main",
            base_sha="abc123def456",
        ),
        language_code="en",
    )
    assert body == (
        f"<!-- orbi:run={FAKE_RUN_ID} -->\n"
        "<!-- orbi:comment=started -->\n"
        f"Orbi started Pi: run_id={FAKE_RUN_ID} priority=normal\n"
        "- base_branch: main\n"
        f"- run_id={FAKE_RUN_ID}\n"
        "- priority: normal\n"
        "\n"
        "<details><summary>Run details</summary>\n"
        "\n"
        "- base_sha: abc123def456\n"
        f"- branch: {FAKE_BRANCH}\n"
        "\n"
        "</details>\n\n"
        f"<!-- runner={progress.runner_fingerprint()} -->"
    )


def test_parse_pr_comment_returns_none_for_started_comment():
    body = (
        f"<!-- orbi:run={FAKE_RUN_ID} -->\n"
        f"Orbi started Pi: base_branch=main base_sha=abc123def456 "
        f"run_id={FAKE_RUN_ID} branch={FAKE_BRANCH} worktree={FAKE_WORKTREE}"
    )
    assert run_state.parse_pr_comment(body) is None


def test_parse_pr_comment_returns_none_for_failed_comment():
    body = (
        f"<!-- orbi:run={FAKE_RUN_ID} -->\n"
        f"Orbi failed: boom (base_branch=main base_sha=abc123def456 "
        f"run_id={FAKE_RUN_ID})"
    )
    assert run_state.parse_pr_comment(body) is None


def test_parse_pr_comment_returns_none_for_empty_body():
    assert run_state.parse_pr_comment("") is None


def test_parse_pr_comment_fails_fast_on_invalid_run_id():
    body = opened_pr_comment(run_id="run1")
    with pytest.raises(ValueError, match="invalid run id"):
        run_state.parse_pr_comment(body)


def test_parse_pr_comment_fails_fast_on_empty_field_value():
    body = opened_pr_comment(pr_url="")
    with pytest.raises(ValueError, match="non-empty string"):
        run_state.parse_pr_comment(body)


def comment(body: str, association: str | None = "OWNER",
            author: str = "maintainer") -> dict:
    """One comment as the readers see it.

    The author login is what the trust decision reads (Issue #1806); the
    association rides along because it is what GitHub returns, never
    because it decides anything.
    """
    entry = {"body": body, "author": {"login": author}}
    if association is not None:
        entry["authorAssociation"] = association
    return entry


def test_resume_scene_returns_latest_trusted_opened_pr_scene():
    comments = [
        comment(opened_pr_comment(base_sha="oldsha123456")),
        comment("unrelated human comment"),
        comment(opened_pr_comment(base_sha="newsha123456")),
    ]
    scene = run_state.resume_scene(comments, repo="owner/repo")
    assert scene.parsed.base_sha == "newsha123456"
    assert scene.parsed.run_id == FAKE_RUN_ID


def test_resume_scene_fails_fast_when_no_opened_pr_comment_exists():
    comments = [comment("no PR here")]
    with pytest.raises(ValueError, match="no 'Orbi opened PR' comment"):
        run_state.resume_scene(comments, repo="owner/repo")


def test_resume_scene_skips_non_dict_comments():
    # The non-dict entry is hit first when scanning newest-first.
    comments = [
        comment(opened_pr_comment()),
        "not a dict",
    ]
    scene = run_state.resume_scene(comments, repo="owner/repo")
    assert scene.parsed.run_id == FAKE_RUN_ID


def test_resume_scene_is_one_parsed_scene_value_end_to_end():
    """Issue #2053: the recovered scene IS the value `scene.parse`
    returns — one frozen `Scene` carrying every counter, never a dict
    projection that drops a zero one. The comment's `createdAt` (the
    #483 budget reset's input) travels beside it, not as an extra key on
    the scene."""
    body = scene_mod.render(scene_mod.Scene(
        run_id=FAKE_RUN_ID, base_branch="main", base_sha="abc123def456",
        pr_url=FAKE_PR_URL, verdict_head_unknown_round=2,
    ))
    comments = [{
        **comment(body), "createdAt": "2026-01-01T00:00:00Z",
    }]
    recovered = run_state.resume_scene(comments, repo="owner/repo")
    assert isinstance(recovered, run_state.ResumeScene)
    assert recovered.parsed == scene_mod.Scene(
        run_id=FAKE_RUN_ID, base_branch="main", base_sha="abc123def456",
        pr_url=FAKE_PR_URL, verdict_head_unknown_round=2,
    )
    assert recovered.scene_at == "2026-01-01T00:00:00Z"


def test_authenticated_github_login_uses_active_gh_account(monkeypatch):
    calls = []
    monkeypatch.setattr(seam, "run_command",
        lambda command: calls.append(command) or (
            "github.com\n"
            "  ✓ Logged in to github.com account orbi-dev-test[bot] (keyring)\n"
            "  - Active account: true\n"
        ),
    )
    assert github.authenticated_github_login() == "orbi-dev-test[bot]"
    assert calls == [["gh", "auth", "status", "--hostname", "github.com"]]


def test_authenticated_github_login_selects_active_account(monkeypatch):
    monkeypatch.setattr(seam, "run_command",
        lambda command: (
            "github.com\n"
            "  ✓ Logged in to github.com account old-bot[bot] (keyring)\n"
            "  - Active account: false\n"
            "  ✓ Logged in to github.com account orbi-dev-test[bot] (keyring)\n"
            "  - Active account: true\n"
        ),
    )
    assert github.authenticated_github_login() == "orbi-dev-test[bot]"


def test_authenticated_github_login_reports_identity_resolution_failure(monkeypatch):
    def fail(command):
        raise RuntimeError("gh api installation: 404 Not Found")

    monkeypatch.setattr(seam, "run_command", fail)
    with pytest.raises(ValueError, match="identity resolution.*gh auth status"):
        github.authenticated_github_login()


def test_authenticated_github_login_rejects_missing_active_account(monkeypatch):
    monkeypatch.setattr(seam, "run_command", lambda command: "Active account: true\n",
    )
    with pytest.raises(ValueError, match="identity resolution"):
        github.authenticated_github_login()


def test_authenticated_github_login_resolves_despite_a_failed_inactive_account(
        monkeypatch):
    # Issue #1074: `gh auth status` exits 1 whenever ANY configured
    # account fails, even when the active account is valid — the
    # measured production report (stderr, run 27d71eef) must resolve
    # to the active account, not block the delivery.
    measured_report = (
        "github.com\n"
        "  ✓ Logged in to github.com account orbi-build[bot] (…/hosts.yml)\n"
        "  - Active account: true\n"
        "  - Git operations protocol: https\n"
        "  - Token: ghs_***\n"
        "  X Failed to log in to github.com account orbi-dev-test[bot]"
        " (…/hosts.yml)\n"
        "  - Active account: false\n"
    )

    def exit_one(command):
        raise subprocess.CalledProcessError(
            1, command, output="", stderr=measured_report)

    monkeypatch.setattr(seam, "run_command", exit_one)
    assert github.authenticated_github_login() == "orbi-build[bot]"


def test_authenticated_github_login_exit_one_without_an_active_account_fails(
        monkeypatch):
    # The real exit-1 no-account shape (isolated empty GH_CONFIG_DIR):
    # the report carries no `Active account: true` line, so the
    # existing error stays.
    def exit_one(command):
        raise subprocess.CalledProcessError(
            1, command, output="",
            stderr="You are not logged into any GitHub hosts. "
                   "To log in, run: gh auth login\n")

    monkeypatch.setattr(seam, "run_command", exit_one)
    with pytest.raises(ValueError, match="did not report an active account"):
        github.authenticated_github_login()


def test_resume_scene_accepts_the_authenticated_runner_app_bot(monkeypatch):
    comments = [{
        "body": opened_pr_comment(),
        "authorAssociation": "NONE",
        "author": {"login": "orbi-dev-test[bot]"},
    }]

    def gh_status(command):
        assert command == [
            "gh", "auth", "status", "--hostname", "github.com",
        ]
        return (
            "github.com\n"
            "  ✓ Logged in to github.com account orbi-dev-test[bot] (keyring)\n"
            "  - Active account: true\n"
        )

    monkeypatch.setattr(seam, "run_command", gh_status)
    scene = run_state.resume_scene(comments, repo="owner/repo")
    assert scene.parsed.run_id == FAKE_RUN_ID


def test_resume_scene_rejects_another_app_bot_even_with_the_marker(monkeypatch):
    comments = [{
        "body": opened_pr_comment(),
        "authorAssociation": "NONE",
        "author": {"login": "unrelated-app[bot]"},
    }]
    monkeypatch.setattr(
        seam, "authenticated_github_login",
        lambda: "orbi-dev-test[bot]",
    )
    with pytest.raises(ValueError, match="no 'Orbi opened PR' comment"):
        run_state.resume_scene(comments, repo="owner/repo")


# Issue #655: `gh issue view --json comments` (GraphQL) returns
# `author.login` without the `[bot]` suffix while REST keeps it. Both shapes
# describe the same App credential and must be trusted; a foreign App, with
# or without the suffix, must not.
@pytest.mark.parametrize("login,expected", [
    # The real GraphQL shape of this App bot (the reported failure).
    ("orbi-dev-test", True),
    # The REST shape of this App bot.
    ("orbi-dev-test[bot]", True),
    # Another App, suffix-less GraphQL shape.
    ("other-app", False),
    # Another App, REST shape.
    ("other-app[bot]", False),
    # A shared prefix must not match: the comparison is exact after
    # normalization.
    ("orbi-dev-test-2", False),
])
def test_comment_is_trusted_normalizes_optional_bot_suffix(
    monkeypatch, login, expected,
):
    monkeypatch.setattr(
        seam, "authenticated_github_login",
        lambda: "orbi-dev-test[bot]",
    )
    comment = {
        "body": opened_pr_comment(),
        "authorAssociation": "NONE",
        "author": {"login": login},
    }
    assert comment_trust.comment_is_trusted(comment, repo="owner/repo") is expected


def test_resume_scene_accepts_graphql_shaped_runner_app_bot(monkeypatch):
    """End-to-end resume with the exact GraphQL author shape that failed."""
    comments = [{
        "body": opened_pr_comment(),
        "authorAssociation": "NONE",
        "author": {"login": "orbi-dev-test"},
    }]
    monkeypatch.setattr(
        seam, "authenticated_github_login",
        lambda: "orbi-dev-test[bot]",
    )
    scene = run_state.resume_scene(comments, repo="owner/repo")
    assert scene.parsed.run_id == FAKE_RUN_ID


@pytest.mark.parametrize("author", [
    {"login": None},
    {"login": 7},
    {},
    "not-a-dict",
])
def test_comment_is_trusted_rejects_missing_or_non_string_login(
    monkeypatch, author,
):
    monkeypatch.setattr(
        seam, "authenticated_github_login",
        lambda: "orbi-dev-test[bot]",
    )
    comment = {
        "body": opened_pr_comment(),
        "authorAssociation": "NONE",
        "author": author,
    }
    assert comment_trust.comment_is_trusted(comment, repo="owner/repo") is False


# ------------------------------------------------- trusted comments (F1)


def test_resume_scene_ignores_a_non_writer_comment_with_a_scene():
    """A comment whose author cannot write to the repository must never
    steer the runner into an arbitrary local worktree/branch/PR, even
    when it is the only and newest scene comment (Issue #1806)."""
    comments = [
        comment(opened_pr_comment(), author="drive-by"),
    ]
    with pytest.raises(ValueError, match="no 'Orbi opened PR' comment"):
        run_state.resume_scene(comments, repo="owner/repo")


def test_resume_scene_ignores_a_non_writer_comment_even_when_newest():
    """The latest comment's author cannot write; the older one wins."""
    comments = [
        comment(opened_pr_comment(base_sha="trusted123456")),
        comment(opened_pr_comment(base_sha="attacker12345"),
                author="drive-by"),
    ]
    scene = run_state.resume_scene(comments, repo="owner/repo")
    assert scene.parsed.base_sha == "trusted123456"


def test_resume_scene_ignores_a_comment_without_a_readable_author():
    # No author login means no identity to check (Issue #1806), so the
    # comment is never trusted, whatever association it carries.
    comments = [{"body": opened_pr_comment(),
                 "authorAssociation": "OWNER"}]
    with pytest.raises(ValueError, match="no 'Orbi opened PR' comment"):
        run_state.resume_scene(comments, repo="owner/repo")


@pytest.mark.parametrize("permission,trusted,association", [
    ("admin", True, "MEMBER"),
    # Without the field at all: GitHub may omit it, and it decides
    # nothing either way (Issue #1806).
    ("write", True, None),
    ("read", False, "MEMBER"),
    ("none", False, "MEMBER"),
])
def test_resume_scene_trusts_exactly_the_write_permissions(
    monkeypatch, permission, trusted, association,
):
    """Issue #1806: the repository permission decides — `admin`/`write`
    pass, `read`/`none` do not — and the comment's association is never
    part of the decision."""
    monkeypatch.setattr(
        seam, "repository_permission", lambda login, *, repo: permission,
    )
    comments = [comment(opened_pr_comment(), association=association)]
    if not trusted:
        with pytest.raises(ValueError, match="no 'Orbi opened PR' comment"):
            run_state.resume_scene(comments, repo="owner/repo")
        return
    assert run_state.resume_scene(
        comments, repo="owner/repo",
    ).parsed.run_id == FAKE_RUN_ID


def test_resume_scene_skips_non_dict_trusted_comment():
    # A non-dict entry cannot carry an association, so it is skipped.
    comments = ["not a dict", comment(opened_pr_comment())]
    scene = run_state.resume_scene(comments, repo="owner/repo")
    assert scene.parsed.run_id == FAKE_RUN_ID


def test_issue_comments_reads_the_paginated_rest_shape(monkeypatch):
    """The one read is `gh api .../comments --paginate --slurp` (Issue
    #2406), normalized to the shape the readers use."""
    payload = json.dumps([[
        {"body": "first", "user": {"login": "alice"},
         "created_at": "t1", "author_association": "NONE"},
        {"body": "second", "user": {"login": "bob"},
         "created_at": "t2", "author_association": "OWNER"},
    ]])
    monkeypatch.setattr(seam, "run_command", lambda *a, **k: payload)
    comments = runner.issue_comments(9, repo="owner/repo")
    assert [comment["body"] for comment in comments] == ["first", "second"]
    assert comments[0]["author"] == {"login": "alice"}
    assert comments[0]["createdAt"] == "t1"


def test_issue_comments_rejects_a_flat_array_payload(monkeypatch):
    monkeypatch.setattr(seam, "run_command",
        lambda *a, **k: json.dumps([{"body": "first"}]),
    )
    with pytest.raises(ValueError, match="array of arrays"):
        runner.issue_comments(9, repo="owner/repo")


def test_issue_comments_rejects_a_payload_without_pages(monkeypatch):
    monkeypatch.setattr(seam, "run_command", lambda *a, **k: "{}")
    with pytest.raises(ValueError, match="array of arrays"):
        runner.issue_comments(9, repo="owner/repo")



# ---------------------------------------------------------------- pick


def gh_comments_payload(comments: list[str],
                        association: str = "OWNER",
                        author: str = "maintainer") -> str:
    # The production shape of the one read (Issue #2406): `gh api
    # .../comments --paginate --slurp` wraps the pages into one array of
    # arrays, and each REST comment names its author `user`. The author
    # login is what the trust decision reads (Issue #1806); the
    # association rides along because GitHub returns it.
    return json.dumps([[
        {"body": body, "user": {"login": author},
         "author_association": association}
        for body in comments
    ]])


def issue_payload(state: str = "OPEN",
                  labels: list[str] | None = None) -> str:
    if labels is None:
        labels = ["ai-fix-needed"]
    return json.dumps([
        {"number": 9, "title": "ship", "state": state,
         "url": "https://github.com/owner/repo/issues/9",
         "labels": [{"name": name} for name in labels]},
    ])


def make_pick_fake(list_payload: str, view_payload=None,
                   edits: list[list[str]] | None = None,
                   comments: list[str] | None = None,
                   api_comments: list[dict] | None = None,
                   api_calls: list[list[str]] | None = None, *,
                   pr_head: str | None = None,
                   pr_rollup: list | None = None):
    """Fake `gh` for the resumable scan; guard rejects anything else.

    `edits`/`comments` (when given) capture the label sets the one
    whole-set replacement wrote (Issue #2426) and the comments posted by
    the scene-failure blocked transition. `view_payload` may be
    a callable of the Issue number when each candidate needs its own
    `gh issue view` answer (Issue #1473's two-candidate scan). Since
    Issue #1473 the scan reads `gh pr view --json
    state,headRefOid,statusCheckRollup` for a RESUME_REVIEW candidate
    (Issue #2305 added the head to the same request), so a default
    completed/success rollup on a fixed head is answered here — the fakes
    exercise the normal branch, never the read-failure fallback. A
    `--json headRefOid` read answers the same head and the `gh api` comment
    routes answer `api_comments`, recording their commands in `api_calls`
    (Issue #2304's waiting line).
    """
    def fake_run(command, **kwargs):
        if command[1] == "issue":
            if command[2] == "list":
                return list_payload
            if command[2] == "view":
                if command[-1] == "labels":
                    # The terminal-transition presence read (Issue
                    # #2357) answers from the listed Issue state.
                    number = int(command[3])
                    for item in json.loads(list_payload):
                        if item.get("number") == number:
                            return json.dumps(
                                {"labels": item.get("labels", [])})
                    return json.dumps({"labels": []})
                if callable(view_payload):
                    return view_payload(command[3])
                return view_payload
            if command[2] == "edit":
                if edits is not None:
                    edits.append(command)
                return ""
            if command[2] == "comment":
                if comments is not None:
                    comments.append(command[-1])
                return ""
        if command[1] == "pr" and command[2] == "view":
            if command[-1] == "headRefOid":
                return json.dumps({"headRefOid": PENDING_HEAD})
            return json.dumps({
                "state": "OPEN",
                "headRefOid": PENDING_HEAD if pr_head is None else pr_head,
                "statusCheckRollup": pr_rollup if pr_rollup is not None else [
                    {"name": "tests", "status": "COMPLETED",
                     "conclusion": "SUCCESS"},
                ],
            })
        if command[1] == "api":
            if api_calls is not None:
                api_calls.append(command)
            if "--method" not in command:
                if "/comments" in command[2]:
                    # The one paginated comment read (Issue #2406) serves
                    # the scene history and the run's progress comment.
                    number = command[2].split("/")[-2]
                    page: list[dict] = []
                    if view_payload is not None:
                        payload = (view_payload(number)
                                   if callable(view_payload) else view_payload)
                        data = json.loads(payload)
                        page = (
                            data.get("comments") or []
                            if isinstance(data, dict)
                            else (data[0] if data else [])
                        )
                    return json.dumps([[*page, *(api_comments or [])]])
                return json.dumps(api_comments or [])
            if edits is not None and any(
                    part.endswith("/labels") for part in command):
                # Issue #2426: the label change is ONE whole-set
                # replacement; capture the set it wrote.
                edits.append([
                    argument.split("=", 1)[1] for argument in command
                    if argument.startswith("labels[]=")
                ])
            return ""
        raise AssertionError(f"unexpected command: {command}")

    return fake_run


def test_pick_fake_rejects_unexpected_command(monkeypatch):
    fake = make_pick_fake("[]")
    monkeypatch.setattr(seam, "run_command", fake)
    # Without a view payload the one comment read answers an empty page.
    assert json.loads(fake([
        "gh", "api", "repos/owner/repo/issues/9/comments",
    ])) == [[]]
    with pytest.raises(AssertionError, match="unexpected command"):
        runner.run_command(["gh", "release", "list"])
    # An `issue` subcommand that is neither list/view/edit/comment is
    # rejected too.
    with pytest.raises(AssertionError, match="unexpected command"):
        fake(["gh", "issue", "create", "--repo", "owner/repo"])


def test_pick_fake_answers_the_terminal_label_read_from_the_listed_state():
    """Issue #2357: the terminal transition's presence read is answered
    from the listed Issue state; an Issue outside the page has no label."""
    fake = make_pick_fake(
        issue_payload(labels=["ai-pr-opened"]),
        gh_comments_payload(["a human note"]),
    )
    assert json.loads(fake([
        "gh", "issue", "view", "9", "--repo", "owner/repo",
        "--json", "labels",
    ])) == {"labels": [{"name": "ai-pr-opened"}]}
    assert json.loads(fake([
        "gh", "issue", "view", "10", "--repo", "owner/repo",
        "--json", "labels",
    ])) == {"labels": []}


def test_pick_resumable_delivery_returns_issue_with_scene(
    monkeypatch, tmp_path,
):
    calls = []
    fake = make_pick_fake(
        issue_payload(),
        gh_comments_payload(["human note", opened_pr_comment()]),
    )

    def counting(command, **kwargs):
        calls.append(command)
        return fake(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", counting)
    issue, scene = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    )
    assert issue["number"] == 9
    assert scene.parsed.run_id == FAKE_RUN_ID
    assert scene.parsed.pr_url == FAKE_PR_URL
    # Oldest-first list (Issue #1734), then the full comment history of
    # that Issue.
    # Both reviewable opened-PR states are scanned (Issue #70): `label:a,b`
    # is GitHub's OR within one label qualifier. `ai-awaiting-merge` is NOT
    # in this query (Issue #1745): that delivery waits for a maintainer and
    # is re-checked by `pick_awaiting_merge_delivery` only after the whole
    # tick found nothing else. `ai-in-progress` is NOT excluded (Issue
    # #178): a runner killed during review leaves the backfilled in-flight
    # label behind, and the same scan must pick the delivery back up — the
    # positive `label:ai-fix-needed,ai-pr-opened` qualifier already
    # restricts the scan to opened-PR Issues (an implement-phase Issue has
    # `ai-ready`+`ai-in-progress` but neither opened-PR label, so it never
    # matches).
    assert calls[0][:7] == [
        "gh", "issue", "list", "--repo", "owner/repo", "--state", "open",
    ]
    search = calls[0][calls[0].index("--search") + 1]
    assert search.startswith("label:ai-ready,ai-in-progress,")
    assert "ai-fix-needed" in search and "ai-pr-opened" in search
    # The shared windowed read (Issue #2743) partitions the opened-PR
    # candidates in memory, oldest first, with the 100-candidate scan limit.
    assert calls[0][calls[0].index("--limit") + 1] == "200"
    assert calls[1] == [
        "gh", "api", "repos/owner/repo/issues/9/comments",
        "--paginate", "--slurp", "--include",
    ]


def test_pick_resumable_delivery_scans_all_open_pr_states(
    monkeypatch, tmp_path,
):
    """Every resumable opened-PR state is scanned: `ai-fix-needed`
    (a review finding or base conflict — Fixer work) and
    `ai-pr-opened` (awaiting review — a stranded delivery whose runner
    died, or the progress 404 that used to block the Issue before the
    review started). Blocked and merged Issues are excluded; a
    delivery that carries the backfilled `ai-in-progress` label is NOT
    excluded (Issue #178: a runner killed during review leaves it
    behind). A clean PR is still never sent to the Fixer: `main`
    routes an `ai-pr-opened` resume to the independent review (Issue
    #45 round-5 contract, tested in test_bootstrap_runner_main)."""
    calls = []

    def counting(command, **kwargs):
        calls.append(command)
        return "[]"

    monkeypatch.setattr(seam, "run_command", counting)
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    ) is None
    assert len(calls) == 1
    command = calls[0]
    assert command_is(command, "gh", "issue", "list")
    search = command[command.index("--search") + 1]
    assert search.startswith("label:ai-ready,ai-in-progress,")
    assert "ai-fix-needed" in search and "ai-pr-opened" in search
    assert command[command.index("--limit") + 1] == "200"


def test_pick_resumable_delivery_resumes_delivery_that_carries_in_progress_label(
    monkeypatch, tmp_path,
):
    """Issue #178: a runner killed DURING review leaves the backfilled
    `ai-in-progress` label behind on the opened-PR delivery (e.g.
    `ai-pr-opened` + `ai-in-progress`). The resumable scan must still
    find it and return the scene — otherwise the delivery is stranded
    (the in-progress scan excludes `ai-pr-opened`/`ai-fix-needed`, the
    ready scan excludes every delivery state)."""
    fake = make_pick_fake(
        issue_payload(),
        gh_comments_payload(["human note", opened_pr_comment()]),
    )
    monkeypatch.setattr(seam, "run_command", fake)
    issue, scene = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    )
    assert issue["number"] == 9
    assert scene.parsed.run_id == FAKE_RUN_ID
    assert scene.parsed.pr_url == FAKE_PR_URL


def test_pick_resumable_delivery_returns_none_when_queue_empty(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(seam, "run_command", make_pick_fake("[]"))
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    ) is None


def test_pick_resumable_delivery_skips_only_the_held_delivery(
    monkeypatch, tmp_path,
):
    """Issue #809, acceptance 2 (the semantic that must NOT regress): a
    delivery a live other runner HOLDS — its slot file names the
    (repo, issue) — is never resumed here. That is the #70 round-1
    protection at the right granularity: no second review Pi in the
    same worktree/branch/run, no second `gh pr merge
    --match-head-commit` on the already-merged PR. The pre-#809 guard
    abandoned the WHOLE scan whenever any slot was held; now only the
    held candidate is skipped and the scan still reads the queue — the
    held candidate's comments are never even fetched (an in-flight
    delivery is not touched)."""
    gh_calls = []
    monkeypatch.setattr(seam, "run_command",
        lambda command, **kwargs: gh_calls.append(command) or "[]",
    )
    monkeypatch.setattr(seam, "slot_held_deliveries",
                        lambda slot_dir, capacity: {("owner/repo", 9)})
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    ) is None
    assert len(gh_calls) == 1, "only the queue query, no candidate reads"
    assert gh_calls[0][:3] == ["gh", "issue", "list"]


def test_pick_resumable_delivery_reviews_free_pr_while_other_in_flight(
    monkeypatch, tmp_path,
):
    """Issue #809, acceptance 1: a delivery A in flight (another live
    runner's slot names it) must not stop the review of a DIFFERENT
    opened-PR delivery B. The pre-#809 guard returned None for the
    whole scan and the tick fell through to a fresh claim — the
    reported starvation (nine MERGEABLE PRs, the oldest 90 minutes,
    zero review ticks while new PRs kept opening)."""
    monkeypatch.setattr(
        seam, "slot_held_deliveries",
        lambda slot_dir, capacity: {("owner/repo", 7)},
    )
    monkeypatch.setattr(seam, "run_command", make_pick_fake(
        issue_payload(),
        gh_comments_payload(["human note", opened_pr_comment()]),
    ))
    issue, scene = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    )
    assert issue["number"] == 9
    assert scene.parsed.run_id == FAKE_RUN_ID
    assert scene.parsed.pr_url == FAKE_PR_URL


def test_pick_resumable_delivery_skips_held_and_reviews_next_free(
    monkeypatch, tmp_path,
):
    """Issue #809, acceptance 4: the scan skips every HELD candidate and
    reviews the oldest FREE one (Issue #1734 ordered the page oldest
    first), so the PR backlog drains even while several deliveries are
    in flight — the drain rate scales with the concurrency instead of
    dropping to zero."""
    issues = [
        {"number": 9, "title": "held", "state": "OPEN",
         "url": "https://github.com/owner/repo/issues/9",
         "labels": [{"name": "ai-pr-opened"}]},
        {"number": 10, "title": "free", "state": "OPEN",
         "url": "https://github.com/owner/repo/issues/10",
         "labels": [{"name": "ai-pr-opened"}]},
    ]
    views = []

    def fake_run(command, **kwargs):
        if command[1] == "api" and "/comments" in command[2]:
            views.append(command[2].split("/")[-2])
            return gh_comments_payload(
                [opened_pr_comment(run_id="b2c3d4e5")],
            )
        if command[1] == "issue":
            if command[2] == "list":
                return json.dumps(issues)
        if command[1] == "pr" and command[2] == "view":
            # Issue #1473: the resumed candidate's PR read answers a
            # completed rollup so the test exercises the normal branch.
            return json.dumps({
                "state": "OPEN",
                "statusCheckRollup": [
                    {"name": "tests", "status": "COMPLETED",
                     "conclusion": "SUCCESS"},
                ],
            })
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(seam, "slot_held_deliveries",
                        lambda slot_dir, capacity: {("owner/repo", 9)})
    monkeypatch.setattr(seam, "run_command", fake_run)
    issue, scene = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 2,
        hooks=resume_deps(), language_code="en",
    )
    assert issue["number"] == 10
    assert scene.parsed.run_id == "b2c3d4e5"
    # Only the FREE candidate's comments were read; the held one was
    # skipped before any candidate read.
    assert views == ["10"]
    # The fake is a contract, not a sink: its strict arm is driven here.
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run(["gh", "release", "view"])
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run(["gh", "issue", "edit", "9"])


def _oldest_first_scan(monkeypatch, *, ci_pending=(),
                       created=(2527, 2542, 2543, 2551, 2555), held=()):
    """Stub the candidate query at the gh seam with GitHub's order contract.

    Issue #1734: five reviewable opened-PR deliveries created A..E. The
    fake honours the REQUESTED order exactly as GitHub does — the
    documented `sort:created-asc` qualifier yields the oldest Issues
    first, any other query the default newest-created-first page — and
    the wrapper records the page the scan asked for (`pages`) plus
    every candidate whose comments the scan read (`reads`).
    `held` names the candidates a live co-runner holds; `created`
    overrides the candidate list (Issue #1792).
    """
    fake = FakeGh("owner/repo")
    for number in created:
        fake.add_issue(number, title=f"delivery {number}",
                       labels=("ai-pr-opened",))
        fake.comment(
            number,
            opened_pr_comment(
                run_id=f"{number:08x}",
                pr_url=f"https://github.com/owner/repo/pull/{number}",
            ),
            association="OWNER",
        )
        pending = number in ci_pending
        fake.add_pr(
            number, head=f"orbi/owner-repo-issue-{number}",
            checks=({"name": "tests", "status": "IN_PROGRESS"},) if pending
            else ({"name": "tests", "status": "COMPLETED",
                   "conclusion": "SUCCESS"},),
        )

    pages: list[list[int]] = []
    reads: list[int] = []

    def recording(command, **kwargs):
        answer = fake(command, **kwargs)
        if command[1:3] == ["issue", "list"]:
            # Issue #2743: the shared read uses the windowed read
            # (200/400/...) and the opened-PR partition applies its own
            # 100-candidate scan limit oldest first in memory.
            assert command[command.index("--limit") + 1] == "200"
            pages.append(sorted(
                issue["number"] for issue in json.loads(answer)
            ))
        elif command[1] == "api" and "/comments" in command[2]:
            # The one comments read (Issue #2406); a label/state view is
            # not a comment read. The scan and the claim both read the
            # selected candidate, so a candidate counts once.
            number = int(command[2].split("/")[-2])
            if number not in reads:
                reads.append(number)
        return answer

    if held:
        monkeypatch.setattr(seam, "slot_held_deliveries",
                            lambda slot_dir, capacity: {
                                ("owner/repo", number) for number in held
                            })
    monkeypatch.setattr(seam, "run_command", recording)
    return pages, reads


def test_pick_resumable_delivery_takes_the_oldest_candidates_first(
    monkeypatch, tmp_path,
):
    """Issue #1734 acceptance 1: five reviewable candidates created A..E,
    ordered oldest first. The scan reviews A. Before the fix the query
    used GitHub's default newest-first order, so the page was E, D, C and
    the earliest PR waited until no newer delivery was in flight."""
    pages, reads = _oldest_first_scan(monkeypatch)
    issue, scene = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 2,
        hooks=resume_deps(), language_code="en",
    )
    assert pages == [[2527, 2542, 2543, 2551, 2555]]
    assert issue["number"] == 2527
    assert scene.parsed.run_id == f"{2527:08x}"
    # The reviewed candidate is the only one whose comments were read.
    assert reads == [2527]


def test_pick_resumable_delivery_skips_a_ci_pending_oldest_candidate(
    monkeypatch, tmp_path,
):
    """Issue #1734 acceptance 2: A's PR still waits for CI (Issue #1473),
    so the scan skips it and reviews B. With the oldest-first page a
    CI-pending candidate holds its place only until its CI concludes —
    it never pushes the next waiting delivery out of the page."""
    pages, reads = _oldest_first_scan(monkeypatch, ci_pending={2527})
    issue, scene = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 2,
        hooks=resume_deps(), language_code="en",
    )
    assert pages == [[2527, 2542, 2543, 2551, 2555]]
    assert issue["number"] == 2542
    assert scene.parsed.run_id == f"{2542:08x}"
    assert reads == [2527, 2542]


def test_pick_resumable_delivery_reaches_a_free_candidate_behind_skips(
    monkeypatch, tmp_path,
):
    """Issue #1792 acceptance 1: with `max_concurrency = 2` and candidates
    #1-#4 oldest first, #1 is held by a live co-runner and #2/#3 wait for
    CI. The old page (`max_concurrency + 1` = 3) was built on the wrong
    premise that `held` is the ONLY skip reason, so it read #1-#3, found
    no free candidate and returned None — #4 waited behind the skips on
    every tick (live: #2641/PR #2652 in orbi-cloud). The scan must read
    on until the oldest FREE candidate: #4, in this tick."""
    candidates = [2600, 2601, 2602, 2603]
    pages, reads = _oldest_first_scan(
        monkeypatch, created=candidates, held={2600},
        ci_pending={2601, 2602},
    )
    issue, scene = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 2,
        hooks=resume_deps(), language_code="en",
    )
    assert pages == [candidates]
    assert issue["number"] == 2603
    assert scene.parsed.run_id == f"{2603:08x}"
    # #1 is held: its comments are never read. #2/#3 are read only to be
    # skipped (CI pending) — the free #4 is the candidate returned.
    assert reads == [2601, 2602, 2603]


# ------------------------- awaiting-merge never steals the tick (Issue #1745)


def _tick_queue(monkeypatch, *, diff=None):
    """A FakeGh-backed claim tick: the real scans, the real queries.

    Only the per-tick milestone reconciliation is stubbed: it is a
    bypass sweep with its own tests and it reads the releases API, which
    this queue has nothing to say about. The one `git diff` a gated tick's
    acceptance checklist reads (Issue #2335) answers `changed_files` — empty
    by default, so no delivery is a manual wait unless a test says so.

    `diff`, when given, answers one `git diff <base>...HEAD` from the base
    it names: the per-repository base-branch scenarios (Issue #2522) need a
    diff whose answer depends on which base the gate compares against.
    """
    fake = FakeGh("owner/repo")
    fake.changed_files: list[str] = []

    def run(command, **kwargs):
        parts = [str(part) for part in command]
        if parts[:2] == ["git", "diff"]:
            if diff is not None:
                # The range (`<base>...HEAD`) names the base to compare.
                return diff(next(
                    part for part in parts[2:] if "..." in part
                ).split("...", 1)[0])
            return "\n".join(fake.changed_files)
        return fake(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", run)
    monkeypatch.setattr(
        claim.milestone_bookkeeping, "milestone_reconcile_due",
        lambda *args, **kwargs: False,
    )
    return fake


def _add_delivery(fake, number, label, *, base_branch="main"):
    """One opened-PR delivery: its label, trusted scene and open PR."""
    fake.add_issue(number, title=f"delivery {number}", labels=(label,))
    fake.comment(
        number,
        opened_pr_comment(
            run_id=f"{number:08x}", base_branch=base_branch,
            pr_url=f"https://github.com/owner/repo/pull/{number}",
        ),
        association="OWNER",
    )
    fake.add_pr(
        number, head=f"orbi/owner-repo-issue-{number}",
        checks=({"name": "tests", "status": "COMPLETED",
                 "conclusion": "SUCCESS"},),
    )


def _tick(monkeypatch, tmp_path, *, max_concurrency=1,
          config=None):
    return claim.pick_next_delivery(
        ["owner/repo"], tmp_path / "slots", max_concurrency,
        config=config, hooks=resume_deps(),
    )


def _killed_run_worktree(repo_dir, number, run_id="abcdef02"):
    """THIS deployment's worktree + run state for a killed run.

    Since Issue #2256 the in-flight restart scan resumes an
    `ai-in-progress` Issue only when the deployment holds its worktree
    with a run state file — the label alone is shared with every other
    deployment serving the repository.
    """
    worktree = (repo_dir / ".worktrees"
                / f"orbi-owner-repo-issue-{number}-{run_id}")
    worktree.mkdir(parents=True)
    run_state.write_run_state(RunContext(
        run_id=run_id, issue=number, branch=f"orbi/owner-repo-issue-{number}",
        worktree=worktree, source_repo="owner/repo",
    ))
    return worktree


def test_tick_reviews_a_pr_before_an_older_awaiting_merge_delivery(
    monkeypatch, tmp_path,
):
    """Issue #1745 acceptance 1: an `ai-awaiting-merge` delivery created
    first used to win the opened-PR page (oldest first, #1734) on EVERY
    tick and the newer `ai-pr-opened` delivery was never reviewed. The
    waiting delivery is no longer in that page, so the tick reviews the
    PR."""
    fake = _tick_queue(monkeypatch)
    _add_delivery(fake, 1, AWAITING_MERGE_LABEL)
    _add_delivery(fake, 2, PR_OPENED_LABEL)
    repo, issue, scene = _tick(monkeypatch, tmp_path)
    assert (repo, issue["number"]) == ("owner/repo", 2)
    assert scene.parsed.run_id == f"{2:08x}"


def test_tick_claims_a_ready_issue_before_an_awaiting_merge_delivery(
    monkeypatch, tmp_path,
):
    """Issue #1745 acceptance 2: with only one waiting delivery and one
    `ai-ready` Issue, the tick claims the new work — a PR only a human
    can unblock never holds the queue."""
    fake = _tick_queue(monkeypatch)
    _add_delivery(fake, 1, AWAITING_MERGE_LABEL)
    fake.add_issue(2, title="new work", labels=(READY_LABEL,))
    repo, issue, scene = _tick(monkeypatch, tmp_path)
    assert (repo, issue["number"]) == ("owner/repo", 2)
    assert scene is None


def _gate_config(repo_dir):
    """The host configuration with the human acceptance gate ON."""
    return config_domain.RunnerConfig(
        repo_dir=repo_dir, base_branch="main", human_review_gate=True,
        slot_dir=repo_dir / ".orbi" / "slots",
    )


def _human_review_wait(fake, tmp_path, number, *,
                       changed=("src/app.py",), base_branch="main"):
    """One unconfirmed opened-PR delivery the gate holds (Issue #2335).

    The delivery's own worktree and run state exist (the gate only reads a
    worktree this deployment holds), the PR head has green checks
    (`_add_delivery`) and the delivered diff is the gate's own evidence —
    a source change, so checklist column 2 keeps the intent item and the
    delivery waits for a person. `base_branch` is the base the scene froze
    (Issue #2522's per-repository base).
    """
    _add_delivery(fake, number, PR_OPENED_LABEL, base_branch=base_branch)
    _killed_run_worktree(tmp_path, number, run_id=f"{number:08x}")
    fake.changed_files = list(changed)


def _wait_with_checklist(fake, tmp_path, number, **kwargs):
    """A human-review wait whose PR-open checklist is already posted."""
    _human_review_wait(fake, tmp_path, number, **kwargs)
    fake.comment(
        number,
        f"<!-- orbi:run={number:08x} -->\n"
        f"{human_review.CHECKLIST_MARKER}\n"
        "existing checklist",
        login="orbi-bot", association="NONE",
    )


def test_tick_skips_a_human_acceptance_wait_for_an_interrupted_restart(
    monkeypatch, tmp_path, caplog,
):
    """Issue #2335 acceptance 1: the same situation as the #1745 policy
    wait, for the human acceptance gate. An unconfirmed `ai-pr-opened`
    delivery used to be returned by the opened-PR scan on EVERY tick (the
    #763 gate is only discovered at dispatch, after the tick is spent), so
    an interrupted local run — the only other work there is — never got a
    turn. The known manual wait is skipped in the scan, the restart scan
    proceeds, and the waiting delivery is left exactly as it was: its
    label, no confirmation and no review session."""
    caplog.set_level("INFO")
    fake = _tick_queue(monkeypatch)
    _human_review_wait(fake, tmp_path, 1)
    fake.add_issue(2, title="killed run", labels=(IN_PROGRESS_LABEL,))
    _killed_run_worktree(tmp_path, 2, run_id="00000002")
    repo, issue, scene = _tick(
        monkeypatch, tmp_path, config=_gate_config(tmp_path),
    )
    assert (repo, issue["number"]) == ("owner/repo", 2)
    assert scene is None
    # The skip is journaled: a tick that passed over a delivery explains
    # itself (the run's record), and the wait is never confirmed (Issue #2309).
    assert "reason=scene_human_review_wait" in caplog.text
    assert fake.issues[1]["labels"] == [PR_OPENED_LABEL]


def test_tick_claims_ready_work_before_a_human_acceptance_wait(
    monkeypatch, tmp_path,
):
    """Issue #2335 acceptance 2: with only the unconfirmed delivery and an
    `ai-ready` Issue, the tick claims the new work — a merge only a person
    can unblock never holds the queue."""
    fake = _tick_queue(monkeypatch)
    _human_review_wait(fake, tmp_path, 1)
    fake.add_issue(3, title="unrelated work", labels=(READY_LABEL,))
    repo, issue, scene = _tick(
        monkeypatch, tmp_path, config=_gate_config(tmp_path),
    )
    assert (repo, issue["number"]) == ("owner/repo", 3)
    assert scene is None


def test_tick_publishes_a_lost_checklist_on_the_waiting_tick_once(
    monkeypatch, tmp_path,
):
    """Issue #2336: the PR-open checklist write is a bypass, so a transient
    failure there leaves the gate waiting for an artifact the Issue never
    received. The waiting tick IS the scan skip (Issue #2335), so that is
    where the repair has to happen: a complete read finds the checklist
    absent and the one writer posts it — PR link and `ai-human-review`
    instruction included — and the next healthy wait appends nothing."""
    fake = _tick_queue(monkeypatch)
    _human_review_wait(fake, tmp_path, 1)
    fake.add_issue(2, title="killed run", labels=(IN_PROGRESS_LABEL,))
    _killed_run_worktree(tmp_path, 2, run_id="00000002")

    def checklists() -> list[str]:
        return [
            comment["body"] for comment in fake.issues[1]["comments"]
            if human_review.CHECKLIST_MARKER in comment["body"]
        ]

    _tick(monkeypatch, tmp_path, config=_gate_config(tmp_path))
    published = checklists()
    assert len(published) == 1
    assert "https://github.com/owner/repo/pull/1" in published[0]
    assert HUMAN_REVIEW_LABEL in published[0]
    # The next wait finds the checklist: nothing is appended and the wait
    # is still never confirmed.
    _tick(monkeypatch, tmp_path, config=_gate_config(tmp_path))
    assert checklists() == published
    assert fake.issues[1]["labels"] == [PR_OPENED_LABEL]


def _comment_list_reads(fake):
    """How many complete Issue-comment reads the fake answered per Issue."""
    counts: dict[int, int] = {}
    for command in fake.commands:
        if (len(command) > 2 and command[1] == "api"
                and command[2].startswith("repos/owner/repo/issues/")
                and command[2].endswith("/comments")
                and "--method" not in command):
            number = int(command[2].split("/")[-2])
            counts[number] = counts.get(number, 0) + 1
    return counts


def test_tick_reads_each_human_review_wait_comment_list_once(
    monkeypatch, tmp_path,
):
    """Issue #2725: ten waiting Issues with their checklists already
    posted cost ONE complete comment-list read per Issue per scan — the
    scan's own scene read, shared with the checklist reconciliation."""
    fake = _tick_queue(monkeypatch)
    numbers = list(range(1, 11))
    for number in numbers:
        _human_review_wait(fake, tmp_path, number)
        fake.comment(
            number,
            f"<!-- orbi:run={number:08x} -->\n"
            f"{human_review.CHECKLIST_MARKER}\n"
            "existing checklist",
            login="orbi-bot", association="NONE",
        )

    def checklists(number):
        return [
            comment for comment in fake.issues[number]["comments"]
            if human_review.CHECKLIST_MARKER in comment["body"]
        ]

    fake.commands.clear()
    assert _tick(
        monkeypatch, tmp_path, config=_gate_config(tmp_path),
    ) is None
    assert _comment_list_reads(fake) == {
        number: 1 for number in numbers
    }
    assert [len(checklists(number)) for number in numbers] == [1] * 10

    # Issue #2756: delete one checklist: only the changed wait is read in
    # full and repaired; the nine unchanged waits cost no comment read.
    fake.issues[1]["comments"] = [
        comment for comment in fake.issues[1]["comments"]
        if human_review.CHECKLIST_MARKER not in comment["body"]
    ]
    fake.commands.clear()
    assert _tick(
        monkeypatch, tmp_path, config=_gate_config(tmp_path),
    ) is None
    assert [len(checklists(number)) for number in numbers] == [1] * 10
    assert "https://github.com/owner/repo/pull/1" in (
        checklists(1)[0]["body"]
    )
    assert _comment_list_reads(fake) == {1: 1}


def _gh_commands(fake, verb, sub=None):
    return [
        command for command in fake.commands
        if len(command) > 2 and command[1] == verb
        and (sub is None or command[2] == sub)
    ]


def _auth_reads(fake):
    return [
        command for command in fake.commands
        if len(command) > 2 and command[1] == "auth"
    ]


def _collaborator_reads(fake):
    return [
        command for command in fake.commands
        if len(command) > 2 and command[1] == "api"
        and "collaborators" in command[2]
    ]


def test_tick_skips_unchanged_human_review_waits_without_candidate_reads(
    monkeypatch, tmp_path, caplog,
):
    """Issue #2756: an unchanged known wait re-emits its claim_yield with
    no per-candidate read — no comments, PR view, permission, auth or
    Issue view — across N waiting deliveries."""
    caplog.set_level("INFO")
    fake = _tick_queue(monkeypatch)
    numbers = list(range(1, 6))
    for number in numbers:
        _wait_with_checklist(fake, tmp_path, number)
    config = _gate_config(tmp_path)
    assert _tick(monkeypatch, tmp_path, config=config) is None
    fake.commands.clear()
    caplog.clear()
    assert _tick(monkeypatch, tmp_path, config=config) is None
    assert caplog.text.count("reason=scene_human_review_wait") == len(numbers)
    assert _comment_list_reads(fake) == {}
    assert _gh_commands(fake, "pr", "view") == []
    assert _gh_commands(fake, "issue", "view") == []
    assert _collaborator_reads(fake) == []
    assert _auth_reads(fake) == []


def test_unchanged_wait_tick_command_count_does_not_grow_with_n(
    monkeypatch, tmp_path,
):
    """Issue #2756 acceptance: a tick with N unchanged waits issues the
    same number of gh commands whatever N is."""
    def second_tick_commands(count, root):
        root.mkdir()
        fake = _tick_queue(monkeypatch)
        for number in range(1, count + 1):
            _wait_with_checklist(fake, root, number)
        config = _gate_config(root)
        tick_reads.begin()
        try:
            assert _tick(monkeypatch, root, config=config) is None
        finally:
            tick_reads.end()
        fake.commands.clear()
        tick_reads.begin()
        try:
            assert _tick(monkeypatch, root, config=config) is None
        finally:
            tick_reads.end()
        return list(fake.commands)

    small = second_tick_commands(2, tmp_path / "two")
    large = second_tick_commands(5, tmp_path / "five")
    assert len(large) == len(small)


def test_changed_wait_is_fully_read_among_unchanged_waits(
    monkeypatch, tmp_path, caplog,
):
    """Issue #2756: in the same tick an unchanged wait is skipped and a
    changed wait (a person added `ai-human-review`) is read in full and
    selected."""
    caplog.set_level("INFO")
    fake = _tick_queue(monkeypatch)
    _wait_with_checklist(fake, tmp_path, 1)
    _wait_with_checklist(fake, tmp_path, 2)
    config = _gate_config(tmp_path)
    assert _tick(monkeypatch, tmp_path, config=config) is None
    fake.issues[2]["labels"].append(HUMAN_REVIEW_LABEL)
    fake.commands.clear()
    caplog.clear()
    repo, issue, scene = _tick(monkeypatch, tmp_path, config=config)
    assert (repo, issue["number"], scene.parsed.run_id) == (
        "owner/repo", 2, "00000002",
    )
    assert _comment_list_reads(fake) == {2: 1}
    assert "reason=scene_human_review_wait" in caplog.text


def test_finished_checks_redecide_a_known_wait_in_the_same_tick(
    monkeypatch, tmp_path,
):
    """Issue #2756: a wait whose PR checks finished is re-decided from the
    full evidence in the same tick — a green docs-only delivery becomes
    eligible immediately."""
    fake = _tick_queue(monkeypatch)
    _wait_with_checklist(
        fake, tmp_path, 1, changed=("docs/workflow.mdx",),
    )
    fake.prs[1]["statusCheckRollup"] = [
        {"name": "tests", "status": "IN_PROGRESS"},
    ]
    config = _gate_config(tmp_path)
    assert _tick(monkeypatch, tmp_path, config=config) is None
    fake.prs[1]["statusCheckRollup"] = [
        {"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"},
    ]
    fake.commands.clear()
    repo, issue, _scene = _tick(monkeypatch, tmp_path, config=config)
    assert (repo, issue["number"]) == ("owner/repo", 1)
    assert _comment_list_reads(fake) == {1: 1}


def test_new_comment_on_a_known_wait_is_fully_read_and_record_refreshed(
    monkeypatch, tmp_path, caplog,
):
    """Issue #2756: a new comment changes the Issue's updatedAt and forces
    the full read; once still a wait, the new fingerprint is recorded so
    the next unchanged tick is cheap again."""
    caplog.set_level("INFO")
    fake = _tick_queue(monkeypatch)
    _wait_with_checklist(fake, tmp_path, 1)
    config = _gate_config(tmp_path)
    assert _tick(monkeypatch, tmp_path, config=config) is None
    fake.comment(1, "a note from the reviewer", login="maintainer",
                 association="OWNER")
    fake.commands.clear()
    caplog.clear()
    assert _tick(monkeypatch, tmp_path, config=config) is None
    assert _comment_list_reads(fake) == {1: 1}
    assert "reason=scene_human_review_wait" in caplog.text
    fake.commands.clear()
    assert _tick(monkeypatch, tmp_path, config=config) is None
    assert _comment_list_reads(fake) == {}


def test_moved_pr_head_on_a_known_wait_is_fully_read_and_record_refreshed(
    monkeypatch, tmp_path,
):
    """Issue #2756: a moved PR head forces the full read; the refreshed
    record makes the next unchanged tick cheap again."""
    fake = _tick_queue(monkeypatch)
    _wait_with_checklist(fake, tmp_path, 1)
    config = _gate_config(tmp_path)
    assert _tick(monkeypatch, tmp_path, config=config) is None
    fake.prs[1]["headRefOid"] = "f" * 40
    fake.commands.clear()
    assert _tick(monkeypatch, tmp_path, config=config) is None
    assert _comment_list_reads(fake) == {1: 1}
    assert len(_gh_commands(fake, "pr", "view")) == 1
    fake.commands.clear()
    assert _tick(monkeypatch, tmp_path, config=config) is None
    assert _comment_list_reads(fake) == {}


def test_unreadable_pr_turns_a_known_wait_back_into_the_full_path(
    monkeypatch, tmp_path,
):
    """Issue #2756 failure path: an unreadable PR is not a known wait — the
    candidate takes the full path and the dispatch gate decides."""
    fake = _tick_queue(monkeypatch)
    _wait_with_checklist(fake, tmp_path, 1)
    config = _gate_config(tmp_path)
    assert _tick(monkeypatch, tmp_path, config=config) is None
    fake.check_read_failure = "Resource not accessible by integration"
    fake.commands.clear()
    repo, issue, _scene = _tick(monkeypatch, tmp_path, config=config)
    assert (repo, issue["number"]) == ("owner/repo", 1)
    assert _comment_list_reads(fake) == {1: 1}


def test_wait_state_write_failure_still_yields_the_wait(
    monkeypatch, tmp_path, caplog,
):
    """Issue #2756: the local wait fingerprint is a bypass — an unwritable
    state file never changes the wait decision."""
    caplog.set_level("INFO")
    state_dir = tmp_path / ".orbi"
    (state_dir / "human-review-waits.json").mkdir(parents=True)
    fake = _tick_queue(monkeypatch)
    _wait_with_checklist(fake, tmp_path, 1)
    assert _tick(
        monkeypatch, tmp_path, config=_gate_config(tmp_path),
    ) is None
    assert "reason=scene_human_review_wait" in caplog.text
    assert "human_review_wait_state_failed" in caplog.text


def test_unchanged_human_review_waits_falls_back_on_issue_list_failure(
    monkeypatch, tmp_path,
):
    """Issue #2756: a failed open-Issue read is not a known wait."""
    fake = _tick_queue(monkeypatch)
    fake.issue_list_failure = "gh: Server Error (HTTP 500)"
    assert resume_scan.unchanged_human_review_waits(
        _gate_config(tmp_path), "owner/repo",
    ) == set()


def test_unchanged_wait_issues_is_empty_without_the_gate_or_candidates(
    tmp_path,
):
    """Issue #2756: no gate or no candidates means no known-wait skip."""
    assert human_review_gate.unchanged_wait_issues(
        config_domain.RunnerConfig(), "owner/repo", [{"number": 1}],
    ) == set()
    assert human_review_gate.unchanged_wait_issues(
        _gate_config(tmp_path), "owner/repo", [],
    ) == set()


def test_tick_reviews_the_wait_once_a_person_confirms(
    monkeypatch, tmp_path,
):
    """Issue #2335 acceptance 3: the wait is a WAIT, not a kill — once a
    person applies `ai-human-review` the same delivery is the oldest
    resumable candidate again and the tick reviews it."""
    fake = _tick_queue(monkeypatch)
    _human_review_wait(fake, tmp_path, 1)
    fake.issues[1]["labels"].append(HUMAN_REVIEW_LABEL)
    repo, issue, scene = _tick(
        monkeypatch, tmp_path, config=_gate_config(tmp_path),
    )
    assert (repo, issue["number"]) == ("owner/repo", 1)
    assert scene.parsed.run_id == "00000001"


def test_tick_reviews_a_green_docs_only_delivery_with_the_gate_on(
    monkeypatch, tmp_path,
):
    """Issue #2335 acceptance 4: not every unlabeled PR is a wait. A green
    docs-only delivery keeps checklist column 2 EMPTY, so no person owes a
    confirmation and the scan still returns it."""
    fake = _tick_queue(monkeypatch)
    _human_review_wait(fake, tmp_path, 1, changed=("docs/workflow.mdx",))
    repo, issue, _scene = _tick(
        monkeypatch, tmp_path, config=_gate_config(tmp_path),
    )
    assert (repo, issue["number"]) == ("owner/repo", 1)


def test_tick_reviews_a_wait_this_deployment_cannot_prove(
    monkeypatch, tmp_path,
):
    """The skip needs a KNOWN wait: without this deployment's worktree the
    scan cannot read the checklist, so the delivery keeps its turn and the
    dispatch layer's gate decides. A missing worktree is never read as
    "nobody is needed" — and skipping never confirms a delivery."""
    fake = _tick_queue(monkeypatch)
    _add_delivery(fake, 1, PR_OPENED_LABEL)
    fake.changed_files = ["src/app.py"]
    repo, issue, _scene = _tick(
        monkeypatch, tmp_path, config=_gate_config(tmp_path),
    )
    assert (repo, issue["number"]) == ("owner/repo", 1)


def test_tick_reviews_a_wait_whose_pr_read_fails(monkeypatch, tmp_path):
    """An unreadable PR is not a KNOWN wait: the scan fails open, the
    delivery keeps its turn and the dispatch layer's gate reads the same
    facts again. A failed read must never hide a delivery."""
    fake = _tick_queue(monkeypatch)
    _human_review_wait(fake, tmp_path, 1)
    fake.check_read_failure = "Resource not accessible by integration"
    repo, issue, _scene = _tick(
        monkeypatch, tmp_path, config=_gate_config(tmp_path),
    )
    assert (repo, issue["number"]) == ("owner/repo", 1)


def test_tick_reviews_a_wait_whose_pr_left_the_opened_state(
    monkeypatch, tmp_path,
):
    """A terminal PR is no wait either: the skip claims nothing about a
    delivery it cannot see waiting, so the candidate reaches the ordinary
    path exactly as it did before #2335."""
    fake = _tick_queue(monkeypatch)
    _human_review_wait(fake, tmp_path, 1)
    fake.prs[1]["state"] = "CLOSED"
    repo, issue, _scene = _tick(
        monkeypatch, tmp_path, config=_gate_config(tmp_path),
    )
    assert (repo, issue["number"]) == ("owner/repo", 1)


def test_tick_reviews_the_wait_with_the_human_review_gate_off(
    monkeypatch, tmp_path,
):
    """The gate is off by default: with it off the delivery carries no
    manual wait at all, so the scan reads no checklist and returns it
    exactly as before (Issue #763)."""
    fake = _tick_queue(monkeypatch)
    _human_review_wait(fake, tmp_path, 1)
    repo, issue, _scene = _tick(
        monkeypatch, tmp_path,
        config=config_domain.RunnerConfig(
            repo_dir=tmp_path, base_branch="main",
        ),
    )
    assert (repo, issue["number"]) == ("owner/repo", 1)


# ------------- the gate judges the repository's own base branch (Issue #2522)

# The two layers that ask the human acceptance gate must judge a delivery
# with the SAME effective config: the repository's own base branch (its
# `[[repositories]]` entry or its `.github/orbi.toml` policy), never the
# host `base_branch`. Before Issue #2522 the scan diffed the delivery
# against the host base, the diff failed, the checklist reported the
# missing evidence in column 2 and the scan skipped the delivery on every
# tick — while the review round, whose config the dispatch resolves first,
# would have reviewed it.


def _diff_against(bases):
    """`git diff <base>...HEAD` answered per base, as the checklist reads it.

    A base this worktree does not carry raises the REAL `git diff` failure:
    `delivered_changed_files` returns None, so column 2 reports the
    unreadable changed-file list. That is exactly what the scan saw when it
    compared the delivery against the host base branch.
    """

    def diff(base):
        if base not in bases:
            raise subprocess.CalledProcessError(128, ["git", "diff", base])
        return "\n".join(bases[base])

    return diff


def _beta_policy_tick(monkeypatch, bases):
    """A tick whose repository policy moves the base branch to `beta`."""
    fake = _tick_queue(monkeypatch, diff=_diff_against(bases))
    fake.set_repo_config('base_branch = "beta"\n')
    return fake


def _dispatch_config(tmp_path):
    """The config the dispatch hands the review round.

    `runner.main` resolves the repository's effective base branch (the
    entry fallback, then the policy) BEFORE `delivery_step` reaches the
    round, so this is the same call with the same one implementation. The
    policy read is answered by the tick's fake.
    """
    host = _gate_config(tmp_path)
    return runner.resolve_source_base_branch(
        host, "owner/repo", runner.load_repo_policy(host, "owner/repo"),
    )


def _review_round(monkeypatch, config, number=1):
    """Run the REAL review round with only the Pi session faked.

    The round reads the delivery's labels, its trusted scene and its own
    `git diff` through the SAME adapter paths and fakes the tick uses, so
    the decision under test is the real one. Returns `(outcome, sessions)`:
    the round's own verdict and the review sessions it started (empty = the
    gate held and no session ran).
    """
    sessions = review_round_fakes.install_review_session(monkeypatch)

    def branch_read(command, **kwargs):
        # The round's one direct git read: the branch of its worktree.
        assert [str(part) for part in command][:3] == [
            "git", "branch", "--show-current"], command
        return f"orbi/owner-repo-issue-{number}"

    monkeypatch.setattr(review_merge, "run_command", branch_read)
    outcome = review_merge._run_review_round(
        f"https://github.com/owner/repo/pull/{number}",
        {"number": number, "title": f"delivery {number}"}, config,
        "owner/repo",
        checks=[{"name": "tests", "status": "COMPLETED",
                 "conclusion": "SUCCESS"}],
    )
    return outcome, sessions


def test_scan_and_round_review_a_docs_only_delivery_against_beta(
    monkeypatch, tmp_path, bind_run_id,
):
    """Issue #2522 acceptance 1: policy base `beta`, host base `main`, and a
    delivery whose diff against `beta` is docs-only with green checks. The
    scan returns the delivery (it is NOT skipped) and the review round
    reviews it — the two layers agree, and both judge against `beta`."""
    # Against the HOST base the very same delivery looks like a source
    # change, so this fixture also proves which base the scan compared.
    fake = _beta_policy_tick(monkeypatch, {
        "beta": ["docs/workflow.mdx"],
        "main": ["src/app.py"],
    })
    _human_review_wait(fake, tmp_path, 1, base_branch="beta")
    repo, issue, _scene = _tick(
        monkeypatch, tmp_path, config=_gate_config(tmp_path),
    )
    assert (repo, issue["number"]) == ("owner/repo", 1)
    bind_run_id("00000001")
    outcome, sessions = _review_round(
        monkeypatch, _dispatch_config(tmp_path),
    )
    # The round ran this delivery's independent review on the repository's
    # own base branch instead of waiting for a person.
    assert outcome is False
    assert [args[2] for args, _kwargs in sessions] == ["beta"]


def test_scan_and_round_wait_for_a_person_on_a_source_change_against_beta(
    monkeypatch, tmp_path, bind_run_id, caplog,
):
    """Issue #2522 acceptance 2: the same setup with a source change that
    needs a person. The scan skips it and the review round waits — the same
    decision on both sides, so a delivery is never skipped by the scan while
    the round would review it."""
    caplog.set_level("INFO")
    fake = _beta_policy_tick(monkeypatch, {"beta": ["src/app.py"]})
    _human_review_wait(fake, tmp_path, 1, base_branch="beta")
    assert _tick(monkeypatch, tmp_path, config=_gate_config(tmp_path)) is None
    assert "reason=scene_human_review_wait" in caplog.text
    bind_run_id("00000001")
    outcome, sessions = _review_round(
        monkeypatch, _dispatch_config(tmp_path),
    )
    assert outcome is None
    assert sessions == []


def test_scan_and_round_wait_when_the_delivery_diff_cannot_be_read(
    monkeypatch, tmp_path, bind_run_id,
):
    """Issue #2522's fail-closed half: when the delivery's diff against its
    repository base cannot be read (a worktree without the base ref, the
    same way the host base failed before the fix), the checklist reports the
    missing evidence in column 2 — the scan skips it and the review round
    waits, so an unreadable diff never becomes "nobody is needed"."""
    fake = _beta_policy_tick(monkeypatch, {})
    _human_review_wait(fake, tmp_path, 1, base_branch="beta")
    assert _tick(monkeypatch, tmp_path, config=_gate_config(tmp_path)) is None
    bind_run_id("00000001")
    outcome, sessions = _review_round(
        monkeypatch, _dispatch_config(tmp_path),
    )
    assert outcome is None
    assert sessions == []


def test_gate_off_ignores_the_repository_base_branch(monkeypatch, tmp_path):
    """Issue #2522 acceptance 3: gate off is unchanged — the delivery is
    returned as before and no acceptance-checklist diff is read at all."""
    diffs: list[str] = []
    fake = _tick_queue(
        monkeypatch, diff=lambda base: diffs.append(base) or "",
    )
    fake.set_repo_config('base_branch = "beta"\n')
    _human_review_wait(fake, tmp_path, 1, changed=("src/app.py",))
    repo, issue, _scene = _tick(
        monkeypatch, tmp_path,
        config=config_domain.RunnerConfig(
            repo_dir=tmp_path, base_branch="main",
        ),
    )
    assert (repo, issue["number"]) == ("owner/repo", 1)
    assert diffs == []


def test_tick_reviews_a_wait_whose_repository_policy_is_unreadable(
    monkeypatch, tmp_path,
):
    """Issue #2522: an unreadable policy is not a known wait. The scan fails
    open (the delivery keeps its turn) so the dispatch blocks it with the
    readable reason, exactly as the scan keys already fail open — a broken
    policy file never silently hides a delivery."""
    fake = _tick_queue(monkeypatch)
    # A host-only key: the file violates the schema (#527).
    fake.set_repo_config('repo_dir = "/elsewhere"\n')
    _human_review_wait(fake, tmp_path, 1)
    repo, issue, _scene = _tick(
        monkeypatch, tmp_path, config=_gate_config(tmp_path),
    )
    assert (repo, issue["number"]) == ("owner/repo", 1)


def test_tick_resumes_an_orphaned_in_progress_issue_before_awaiting_merge(
    monkeypatch, tmp_path,
):
    """Issue #1745 acceptance 3: a killed runner left
    `ai-in-progress` behind. That restart is resumed before the
    maintainer-blocked delivery is re-checked, so a stuck PR never
    strands an unfinished run."""
    fake = _tick_queue(monkeypatch)
    _add_delivery(fake, 1, AWAITING_MERGE_LABEL)
    fake.add_issue(
        2, title="killed run", labels=(READY_LABEL, IN_PROGRESS_LABEL),
    )
    _killed_run_worktree(tmp_path, 2)
    repo, issue, scene = _tick(
        monkeypatch, tmp_path,
        config=config_domain.RunnerConfig(repo_dir=tmp_path),
    )
    assert (repo, issue["number"]) == ("owner/repo", 2)
    assert scene is None


def test_tick_skips_an_in_progress_issue_another_deployment_started(
    monkeypatch, tmp_path,
):
    """Issue #2256 acceptance 1, on the real tick path: an `ai-in-progress`
    Issue this deployment holds no worktree for belongs to another
    deployment's live delivery. The tick resumes nothing, changes no label
    and posts no comment on it — the GitHub ledger stays exactly as it was,
    so the two deployments never fight over the same Issue and branch."""
    fake = _tick_queue(monkeypatch)
    fake.add_issue(
        2, title="another deployment's run",
        labels=(READY_LABEL, IN_PROGRESS_LABEL),
    )
    config = config_domain.RunnerConfig(repo_dir=tmp_path)
    assert _tick(monkeypatch, tmp_path, config=config) is None
    issue = fake.issues[2]
    assert issue["labels"] == [READY_LABEL, IN_PROGRESS_LABEL]
    assert issue["comments"] == []
    writes = [
        command for command in fake.commands
        if command[:3] in (["gh", "issue", "edit"], ["gh", "issue", "comment"])
    ]
    assert writes == []


def test_tick_reviews_a_pr_though_the_awaiting_merge_page_is_full(
    monkeypatch, tmp_path,
):
    """Issue #1745 acceptance 4: `max_concurrency + 1` awaiting-merge
    deliveries exist and are all older than one `ai-pr-opened` delivery.
    With the waiting state still in the query they took every page slot
    before the limit was applied (#1734) and the reviewable PR was never
    seen; the exclusion is part of the query, so the page is the
    reviewable PR."""
    fake = _tick_queue(monkeypatch)
    _add_delivery(fake, 1, AWAITING_MERGE_LABEL)
    _add_delivery(fake, 2, AWAITING_MERGE_LABEL)
    _add_delivery(fake, 3, PR_OPENED_LABEL)
    repo, issue, scene = _tick(monkeypatch, tmp_path)
    assert (repo, issue["number"]) == ("owner/repo", 3)
    assert scene.parsed.run_id == f"{3:08x}"


def test_tick_rechecks_a_lone_awaiting_merge_delivery_on_an_idle_tick(
    monkeypatch, tmp_path,
):
    """Issue #1745 acceptance 5 (the deferral is the ONLY change): when
    the queue holds just the maintainer-blocked delivery, the tick still
    picks it with its scene, so `delivery_step` runs the same merge-only
    path as before (the #1422 handoff stays de-duplicated) and the
    delivery merges by itself once the maintainer acts."""
    fake = _tick_queue(monkeypatch)
    _add_delivery(fake, 1, AWAITING_MERGE_LABEL)
    repo, issue, scene = _tick(monkeypatch, tmp_path)
    assert (repo, issue["number"]) == ("owner/repo", 1)
    assert scene.parsed.run_id == f"{1:08x}"
    assert scene.parsed.pr_url == "https://github.com/owner/repo/pull/1"


def test_tick_keeps_the_oldest_first_review_order(monkeypatch, tmp_path):
    """Issue #1745 acceptance 6: removing the waiting state from the page
    must not disturb #1734's oldest-first order of the candidates that
    remain — of two reviewable PRs the older Issue is reviewed first."""
    fake = _tick_queue(monkeypatch)
    _add_delivery(fake, 2, PR_OPENED_LABEL)
    _add_delivery(fake, 7, PR_OPENED_LABEL)
    repo, issue, scene = _tick(monkeypatch, tmp_path)
    assert (repo, issue["number"]) == ("owner/repo", 2)
    assert scene.parsed.run_id == f"{2:08x}"


def test_pick_awaiting_merge_delivery_queries_only_the_waiting_state(
    monkeypatch, tmp_path,
):
    """The deferred scan's own page: exactly the `ai-awaiting-merge`
    state, blocked/merged excluded, oldest Issue first (#1734) and the
    one full page (`OPENED_PR_SCAN_LIMIT`) it shares with the opened-PR
    scan (#1792)."""
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return "[]"

    monkeypatch.setattr(seam, "run_command", fake_run)
    assert claim.pick_awaiting_merge_delivery(
        "owner/repo", tmp_path / "slots", 2,
        hooks=resume_deps(), language_code="en",
    ) is None
    assert len(calls) == 1
    command = calls[0]
    assert command_is(command, "gh", "issue", "list")
    search = command[command.index("--search") + 1]
    assert search.startswith("label:ai-ready,ai-in-progress,")
    assert "ai-awaiting-merge" in search
    assert command[command.index("--limit") + 1] == "200"


def test_pick_resumable_delivery_ignores_holds_of_other_repos(
    monkeypatch, tmp_path,
):
    """Issue #809, acceptance 3 (the real deployment): two source repos
    share ONE slot dir (the same deploy_home derives it), so the held
    set carries deliveries of BOTH repos. A hold of repo A never blocks
    repo B's review — the skip matches on (repo, issue), never on the
    shared slot dir."""
    monkeypatch.setattr(
        seam, "slot_held_deliveries",
        lambda slot_dir, capacity: {("orbi-build/orbi-cloud", 367)},
    )
    monkeypatch.setattr(seam, "run_command", make_pick_fake(
        issue_payload(),
        gh_comments_payload(["human note", opened_pr_comment()]),
    ))
    issue, scene = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 2,
        hooks=resume_deps(), language_code="en",
    )
    assert issue["number"] == 9
    assert scene.parsed.run_id == FAKE_RUN_ID


@pytest.mark.parametrize("language_code", ["en", "zh"])
def test_pick_resumable_delivery_blocks_issue_without_scene_comment(
    monkeypatch, caplog, tmp_path, language_code,
):
    """An `ai-fix-needed` Issue whose comment history carries no trusted
    opened-PR comment at all cannot be resumed: it is blocked through
    the DISTINCT missing-scene branch (Issue #786 — never
    `block_scene_failure`, which only fires on a corrupted scene) and
    the scan returns None so the tick continues (Issue #672). The blocked
    comment gets the community help line from the ONE blocked exit
    (Issue #1730), in the run's language, exactly once."""
    edits: list[list[str]] = []
    comments: list[str] = []
    monkeypatch.setattr(seam, "run_command",
        make_pick_fake(
            issue_payload(),
            gh_comments_payload(["only a human comment here"]),
            edits=edits,
            comments=comments,
        ),
    )
    caplog.set_level("ERROR")
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code=language_code,
        status_url=TASK_STATUS_URL,
    ) is None
    # Issue #2426: the blocked terminal is ONE whole-set replacement
    # that ends on ai-blocked alone.
    assert edits == [["ai-blocked"]]
    assert "'Orbi opened PR'" in comments[0]
    # Issue #1826: the blocked task message carries the readable summary
    # (identity + the operator's fixed link) above the one help line.
    assert "**#9 " in comments[0]
    assert language.text(
        language_code, "summary.project_status", url=TASK_STATUS_URL,
    ) in comments[0]
    # The comment layer appends its hidden runner marker last; the visible
    # body ends with the language's one community help line (Issue #1730).
    help_line = language.text(language_code, "help.community")
    visible = re.sub(r"\n\n<!-- runner=[^>]+ -->$", "", comments[0])
    assert visible.endswith(f"\n\n{help_line}")
    assert visible.count(help_line) == 1
    assert "issue=9 resume scene is missing" in caplog.text


def test_pick_resumable_delivery_blocks_pr_opened_issue_without_scene(
    monkeypatch, caplog, tmp_path,
):
    """Issue #672 (the incident scene): an `ai-pr-opened` Issue with no
    trusted scene comment is a single-Issue failure. The scan adds
    `ai-blocked` and returns None so the tick keeps going — it never
    crashes the tick. The erroneous `ai-pr-opened` label is deliberately
    left for a human: cleaning it is a separate state-inference problem
    (Issue #672 scope)."""
    edits: list[list[str]] = []
    comments: list[str] = []
    monkeypatch.setattr(seam, "run_command",
        make_pick_fake(
            issue_payload(labels=["ai-pr-opened"]),
            gh_comments_payload(["only a human comment here"]),
            edits=edits,
            comments=comments,
        ),
    )
    caplog.set_level("ERROR")
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    ) is None
    # Issue #2426: the blocked terminal clears the stale opened-PR state
    # in the same ONE write that adds the terminal label.
    assert edits == [["ai-blocked"]]
    assert "Orbi failed:" in comments[0]
    assert "issue=9 resume scene is missing" in caplog.text


def test_pick_resumable_delivery_skips_closed_issue(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "run_command",
        make_pick_fake(issue_payload(state="CLOSED")),
    )
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    ) is None


# ------------------------------------- malformed scene → ai-blocked (F2)

def test_pick_resumable_delivery_blocks_issue_when_scene_is_malformed(
    monkeypatch, caplog, tmp_path,
):
    """A trusted opened-PR comment with a missing/invalid scene field is
    an unresolvable recovery state: the Issue is marked `ai-blocked` with
    the concrete reason and the scan returns None so the tick continues
    (Issue #672)."""
    calls = []
    edits: list[list[str]] = []
    comments: list[str] = []
    fake = make_pick_fake(
        issue_payload(),
        gh_comments_payload([corrupted_scene()]),
        edits=edits,
        comments=comments,
    )

    def counting(command, **kwargs):
        calls.append(command)
        return fake(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", counting)
    caplog.set_level("ERROR")
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    ) is None
    # The blocked transition: add ai-blocked, remove ai-fix-needed...
    # Issue #2426: the blocked terminal is ONE whole-set replacement
    # that ends on ai-blocked alone.
    assert edits == [["ai-blocked"]]
    # ...and a failure comment with the concrete reason...
    body = comments[0]
    assert "Orbi failed:" in body
    assert "missing fields" in body
    # ...but no run marker: no valid run id exists, so none is guessed.
    assert "orbi:run=" not in body
    assert "issue=9 resume scene is malformed" in caplog.text


def test_pick_resumable_delivery_routes_corrupted_marker_and_next_candidate(
    monkeypatch, tmp_path,
):
    """A corrupted trusted scene on a marker-bearing ticket is routed
    through the #726 external takeover (never `ai-blocked`), and the
    scan CONTINUES to the next candidate: with the #809 page the route
    of one candidate no longer ends the scan — the next free opened-PR
    delivery is still reviewed this tick."""
    issues = [
        {"number": 9, "title": "marker", "state": "OPEN",
         "url": "https://github.com/owner/repo/issues/9",
         "body": "<!-- orbi:external-pr:55 -->\nfix the thing",
         "labels": [{"name": "ai-pr-opened"}]},
        {"number": 10, "title": "free", "state": "OPEN",
         "url": "https://github.com/owner/repo/issues/10",
         "body": "b",
         "labels": [{"name": "ai-pr-opened"}]},
    ]
    edits: list[list[str]] = []
    comments: list[str] = []

    def fake_run(command, **kwargs):
        if (command[0] == "gh" and command[1] == "api"
                and "/comments" in command[2]
                and "--method" not in command):
            number = command[2].split("/")[-2]
            body = (
                # Trusted but corrupted: the block lacks run_id.
                corrupted_scene()
                if number == "9" else opened_pr_comment(
                    run_id="c3d4e5f6",
                )
            )
            return gh_comments_payload([body])
        if command[1] == "issue":
            if command[2] == "list":
                return json.dumps(issues)
            if command[2] == "view":
                if command[-1] == "labels":
                    return json.dumps({"labels": [{"name": "ai-pr-opened"}]})
            if command[2] == "edit":
                edits.append(command)
                return ""
            if command[2] == "comment":
                comments.append(command[-1])
                return ""
        if command[1] == "api":
            if any(part.endswith("/labels") for part in command):
                edits.append([
                    argument.split("=", 1)[1] for argument in command
                    if argument.startswith("labels[]=")
                ])
            return ""
        if command[1] == "pr" and command[2] == "view":
            return json.dumps({"state": "OPEN"})
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(seam, "run_command", fake_run)
    found = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 2,
        hooks=resume_deps(), language_code="en",
    )
    assert found is not None
    issue, scene = found
    assert issue["number"] == 10
    assert scene.parsed.run_id == "c3d4e5f6"
    # The corrupted marker ticket was routed to the takeover queue, not
    # blocked: the re-queue is ONE whole-set write ending on ai-ready
    # (Issue #2426).
    assert edits == [["ai-ready"]]
    assert any(
        "external contribution PR #55" in body for body in comments
    )
    # The fake is a contract, not a sink: its strict arm is driven here,
    # and so is its non-label `gh api` arm (progress traffic).
    assert fake_run(["gh", "api", "repos/owner/repo/issues/9"]) == ""
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run(["gh", "issue", "view", "9", "--json", "state"])


def test_pick_resumable_delivery_resumes_from_the_v1_scene_block(
    monkeypatch, tmp_path,
):
    """Issue #786: a production opened-PR comment carries the hidden
    `orbi:scene:v1` block, and the scan resumes the delivery from the
    block."""
    body = runner.opened_pr_comment_body(
        FAKE_RUN_ID,
        RunFields(
            run_id="a1b2c3d4", priority="normal", base_branch="main",
            base_sha="abc123def456",
        ),
        FAKE_PR_URL, language_code="en",
    )
    monkeypatch.setattr(seam, "run_command", make_pick_fake(
        issue_payload(), gh_comments_payload([body]),
    ))
    issue, scene = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    )
    assert issue["number"] == 9
    # The scan's scene carries the `scene_at` stamp (the fake comment
    # payload has no createdAt, so it is None here).
    assert scene == make_resume_scene()


def test_pick_resumable_delivery_is_not_blocked_by_a_readable_opened_pr_line(
    monkeypatch, tmp_path,
):
    """Issue #2068 acceptance: the pre-v0.5.2 text grammar is gone, so a
    newer comment from a writer that only reads
    `Orbi opened PR: <url>` carries no scene at all. It can no longer
    block the Issue (`block_scene_failure` is the corrupted-scene
    branch): the scan falls through to the delivery's real v1 scene and
    resumes it."""
    person_written = (
        f"<!-- orbi:run={FAKE_RUN_ID} -->\n"
        "Orbi opened PR: https://github.com/o/r/pull/1"
    )
    edits: list[list[str]] = []
    comments: list[str] = []
    monkeypatch.setattr(seam, "run_command", make_pick_fake(
        issue_payload(),
        gh_comments_payload([opened_pr_comment(), person_written]),
        edits=edits,
        comments=comments,
    ))
    issue, scene = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    )
    # Not blocked: no blocked label patch and no failure comment.
    assert edits == []
    assert comments == []
    assert issue["number"] == 9
    assert scene.parsed == scene_for()


def test_pick_resumable_delivery_blocks_on_a_corrupted_v1_block(
    monkeypatch, tmp_path,
):
    """Issue #786: a corrupted `orbi:scene:v1` block is 损坏 — the
    corrupted branch fires `block_scene_failure` (its only trigger)
    and never falls back to the legacy text beside the block."""
    body = (
        f"<!-- orbi:run={FAKE_RUN_ID} -->\n"
        "<!-- orbi:scene:v1 {broken -->\n"
        f"Orbi opened PR: {FAKE_PR_URL} "
        "(base_branch=main base_sha=abc123def456 run_id=a1b2c3d4)"
    )
    blocked = []
    monkeypatch.setattr(
        failure_report, "block_scene_failure",
        lambda issue, error, repo, comments, **kwargs: blocked.append(
            issue["number"],
        ),
    )
    monkeypatch.setattr(seam, "run_command", make_pick_fake(
        issue_payload(), gh_comments_payload([body]),
    ))
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    ) is None
    assert blocked == [9]


def test_pick_resumable_delivery_blocks_issue_when_no_trusted_scene(
    monkeypatch, caplog, tmp_path,
):
    """An `ai-fix-needed` Issue whose comment history carries no trusted
    opened-PR comment cannot be resumed: blocked, not skipped — through
    the missing-scene branch (Issue #786), never `block_scene_failure`."""
    calls = []
    edits: list[list[str]] = []
    comments: list[str] = []
    fake = make_pick_fake(
        issue_payload(),
        gh_comments_payload(["only a human comment here"]),
        edits=edits,
        comments=comments,
    )

    def counting(command, **kwargs):
        calls.append(command)
        return fake(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", counting)
    caplog.set_level("ERROR")
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    ) is None
    # Issue #2426: the blocked terminal is ONE whole-set replacement
    # that ends on ai-blocked alone.
    assert edits == [["ai-blocked"]]
    assert "Orbi failed:" in comments[0]
    assert "issue=9 resume scene is missing" in caplog.text


def test_pick_resumable_delivery_scene_blocked_clears_the_dispatch_label(
    monkeypatch, caplog, tmp_path,
):
    """Issue #1775: the missing-scene blocked terminal runs on a CLAIMED
    opened-PR Issue, which still carries the resolved queue label. The
    scan receives the label the claim scanned (`ready_label`), so with
    `dispatch_label = "ship"` the ticket ends `ai-blocked` ALONE."""
    edits: list[list[str]] = []
    comments: list[str] = []
    monkeypatch.setattr(seam, "run_command",
        make_pick_fake(
            issue_payload(labels=["ai-fix-needed", "ship"]),
            gh_comments_payload(["only a human comment here"]),
            edits=edits,
            comments=comments,
        ),
    )
    caplog.set_level("ERROR")
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en", ready_label="ship",
    ) is None
    assert edits == [["ai-blocked"]]


def test_pick_resumable_delivery_missing_scene_names_the_run_marker(
    monkeypatch, tmp_path,
):
    """The missing-scene block names the run when some OTHER trusted
    comment (e.g. the progress comment) still carries its marker — the
    same run id, never a new one."""
    comments: list[str] = []
    monkeypatch.setattr(seam, "run_command", make_pick_fake(
        issue_payload(),
        gh_comments_payload([
            f"<!-- orbi:run={FAKE_RUN_ID} -->\n\n**Orbi progress**\n"
            "- phase: review",
        ]),
        edits=[],
        comments=comments,
    ))
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    ) is None
    assert f"<!-- orbi:run={FAKE_RUN_ID} -->" in comments[0]
    assert "no trusted 'Orbi opened PR'" in comments[0]


def test_pick_resumable_delivery_missing_scene_reporting_failure_is_bypass(
    monkeypatch, caplog, tmp_path,
):
    """A failure of the missing-scene REPORTING itself is logged, never
    raised (the same bypass contract as the corrupted path): the scan
    returns None so the tick continues."""
    monkeypatch.setattr(seam, "issue_comments", lambda number, repo: [])
    monkeypatch.setattr(seam, "run_command",
                        make_pick_fake(issue_payload()))

    def failing_edit(*args, **kwargs):
        raise RuntimeError("gh down")

    monkeypatch.setattr(seam, "set_issue_labels", failing_edit)
    caplog.set_level("ERROR")
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    ) is None
    assert "failure reporting failed" in caplog.text


def test_pick_resumable_delivery_scene_failure_carries_marker_when_present(
    monkeypatch, tmp_path,
):
    """When the malformed comment still carries a valid run marker, the
    failure comment reuses it — the same run id, never a new one."""
    calls = []
    comments: list[str] = []
    fake = make_pick_fake(
        issue_payload(),
        gh_comments_payload([corrupted_scene(marker_run_id=FAKE_RUN_ID)]),
        comments=comments,
    )

    def counting(command, **kwargs):
        calls.append(command)
        return fake(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", counting)
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    ) is None
    assert f"<!-- orbi:run={FAKE_RUN_ID} -->" in comments[0]


def test_pick_resumable_delivery_scene_failure_skips_bodyless_comments(
    monkeypatch, tmp_path,
):
    """Trusted comments without a string body are skipped while looking
    for the run marker (never crash the recovery scan)."""
    comments: list[str] = []
    fake = make_pick_fake(
        issue_payload(),
        json.dumps({"comments": [
            {
                "body": corrupted_scene(marker_run_id=FAKE_RUN_ID),
                "authorAssociation": "OWNER",
                "author": {"login": "maintainer"},
            },
            {"authorAssociation": "OWNER",
             "author": {"login": "maintainer"}},
            {"body": None, "authorAssociation": "OWNER",
             "author": {"login": "maintainer"}},
        ]}),
        comments=comments,
    )
    monkeypatch.setattr(seam, "run_command", fake)
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    ) is None
    assert f"<!-- orbi:run={FAKE_RUN_ID} -->" in comments[0]


def test_pick_resumable_delivery_scene_failure_logs_reporting_failure(
    monkeypatch, caplog, tmp_path,
):
    """When the blocked transition itself cannot be reported (Issue
    #672), the failure is logged and the scan still returns None: the
    Issue stays in its opened-PR state so the next tick retries, and the
    runner never stalls on it."""

    fake = make_pick_fake(
        issue_payload(),
        gh_comments_payload(["only a human comment here"]),
    )

    def fake_run(command, **kwargs):
        if command[1] == "api" and any(
                part.endswith("/labels") for part in command):
            raise RuntimeError("github label write failed")
        return fake(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)
    with caplog.at_level("ERROR"):
        assert claim.pick_resumable_delivery(
            "owner/repo", tmp_path / "slots", 1,
            hooks=resume_deps(), language_code="en",
        ) is None
    assert "failure reporting failed" in caplog.text
    # The fake's edit/comment branches are reachable without capture
    # lists too (edits=None / comments=None): they simply do not record.
    assert fake(["gh", "issue", "edit", "9", "--repo", "owner/repo"]) == ""
    assert fake([
        "gh", "issue", "comment", "9", "--repo", "owner/repo",
        "--body", "x",
    ]) == ""


def test_pick_next_delivery_continues_after_scene_failure(
    monkeypatch, tmp_path,
):
    """Issue #672: a corrupted resumable Issue is blocked and the scan
    falls through to the ready queue in the SAME tick (never stops the
    tick ahead of a valid delivery)."""
    edits: list[list[str]] = []
    comments: list[str] = []
    ready = {"number": 10, "title": "new"}
    calls = []

    def fake_run(command, **kwargs):
        if (command[0] == "gh" and command[1] == "api" and "/comments" in command[2]
                and "--method" not in command):
            return gh_comments_payload(["only a human comment here"])
        if command[:2] == ["gh", "api"]:
            if any(part.endswith("/labels") for part in command):
                # Issue #2426: capture the ONE whole-set write.
                edits.append([
                    argument.split("=", 1)[1] for argument in command
                    if argument.startswith("labels[]=")
                ])
            return "[]"
        if command[:3] == ["gh", "issue", "list"]:
            return issue_payload(labels=["ai-pr-opened"])
        if command[:3] == ["gh", "issue", "view"]:
            if command[-1] == "labels":
                return json.dumps(
                    {"labels": [{"name": "ai-pr-opened"}]})
            return gh_comments_payload(["only a human comment here"])
        if command[:3] == ["gh", "issue", "edit"]:
            edits.append(command)
            return ""
        if command[:3] == ["gh", "issue", "comment"]:
            comments.append(command[-1])
            return ""
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(seam, "run_command", fake_run)
    monkeypatch.setattr(
        claim, "pick_issue",
        lambda repo, active_milestone=None, **_kwargs: (
            calls.append(("ready", repo)) or ready
        ),
    )
    result = claim.pick_next_delivery(
        ["owner/repo"], tmp_path / "slots", 1,
        hooks=resume_deps(),
    )
    # The ready queue was consulted in the same tick: the corrupted
    # Issue was scoped to a single-ticket block, not a tick stop.
    assert result == ("owner/repo", ready, None)
    assert calls == [("ready", "owner/repo")]
    # Issue #2426: the blocked terminal is ONE whole-set replacement that
    # ends on ai-blocked alone.
    assert edits == [["ai-blocked"]]
    assert len(comments) == 1
    assert "Orbi failed:" in comments[0]
    # The fake rejects anything but its own traffic (same guard pattern
    # as `make_pick_fake`).
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run(["gh", "pr", "list"])


def test_pick_next_delivery_prefers_resumable_delivery_over_ready(
    monkeypatch, tmp_path,
):
    resumable = {"number": 9, "title": "ship"}
    ready = {"number": 10, "title": "new"}
    calls = []
    monkeypatch.setattr(
        claim, "pick_resumable_delivery",
        lambda repo, slot_dir, max_concurrency, **_kwargs: (
            calls.append(("resume", repo))
            or (resumable, config_domain.RunnerConfig(run_id=FAKE_RUN_ID))
        ),
    )
    monkeypatch.setattr(
        claim, "pick_issue",
        lambda repo, active_milestone=None, **_kwargs: calls.append(("ready", repo)) or ready,
    )
    result = claim.pick_next_delivery(
        ["owner/repo"], tmp_path / "slots", 1,
        hooks=resume_deps(),
    )
    assert result == ("owner/repo", resumable, config_domain.RunnerConfig(run_id=FAKE_RUN_ID))
    assert calls == [("resume", "owner/repo")]


def test_pick_next_delivery_falls_back_to_ready_when_no_resumable(
    monkeypatch, tmp_path,
):
    ready = {"number": 10, "title": "new"}
    calls = []
    monkeypatch.setattr(
        claim, "pick_resumable_delivery",
        lambda repo, slot_dir, max_concurrency, **_kwargs: (
            calls.append(("resume", repo)) or None
        ),
    )
    monkeypatch.setattr(
        claim, "pick_in_progress_issue",
        lambda repo, slot_dir, max_concurrency, **_kwargs: (
            calls.append(("in_progress", repo)) or None
        ),
    )
    monkeypatch.setattr(
        claim, "pick_issue",
        lambda repo, active_milestone=None, **_kwargs: calls.append(("ready", repo)) or ready,
    )
    result = claim.pick_next_delivery(
        ["owner/repo"], tmp_path / "slots", 1,
        hooks=resume_deps(),
    )
    assert result == ("owner/repo", ready, None)
    assert calls == [
        ("resume", "owner/repo"),
        ("in_progress", "owner/repo"),
        ("ready", "owner/repo"),
    ]


def test_pick_next_delivery_scans_sources_in_order(monkeypatch, tmp_path):
    resumable = {"number": 9, "title": "ship"}
    scene = config_domain.RunnerConfig(run_id=FAKE_RUN_ID)
    ready = {"number": 10, "title": "new"}
    calls = []
    monkeypatch.setattr(
        claim, "pick_resumable_delivery",
        lambda repo, slot_dir, max_concurrency, **_kwargs: (
            calls.append(("resume", repo))
            or ((resumable, scene) if repo == "owner/second" else None)
        ),
    )
    monkeypatch.setattr(
        claim, "pick_issue",
        lambda repo, active_milestone=None, **_kwargs: calls.append(("ready", repo)) or ready,
    )
    result = claim.pick_next_delivery(
        ["owner/first", "owner/second"], tmp_path / "slots", 1,
        hooks=resume_deps(),
    )
    assert result == ("owner/second", resumable, scene)
    assert calls == [
        ("resume", "owner/first"), ("resume", "owner/second"),
    ]


def test_pick_next_delivery_returns_none_when_nothing_to_do(
    monkeypatch, tmp_path,
):
    """All FOUR scans empty (Issue #1745 added the last one: the deferred
    `ai-awaiting-merge` re-check, which runs only after the other three
    found nothing and here finds nothing either)."""
    monkeypatch.setattr(
        claim, "pick_resumable_delivery",
        lambda repo, slot_dir, max_concurrency, **_kwargs: None,
    )
    monkeypatch.setattr(
        claim, "pick_in_progress_issue",
        lambda repo, slot_dir, max_concurrency, **_kwargs: None,
    )
    monkeypatch.setattr(claim, "pick_issue", lambda repo, active_milestone=None, **_kwargs: None)
    monkeypatch.setattr(seam, "run_command", lambda *args, **kwargs: "[]")
    assert claim.pick_next_delivery(
        ["owner/repo"], tmp_path / "slots", 1,
        hooks=resume_deps(),
    ) is None


# ---------------------- CI-pending candidates are skipped (Issue #1473)


# The head commit the CI-pending fakes report: Issue #2304's waiting line
# names it, and Issue #2305's single head + rollup read carries it.
PENDING_HEAD = "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b"


def _pending_rollup(pr_url, repo):
    return ("OPEN", PENDING_HEAD, [
        {"name": "tests", "status": "IN_PROGRESS", "conclusion": None},
    ])


def _success_rollup(pr_url, repo):
    return ("OPEN", PENDING_HEAD, [
        {"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"},
    ])


def test_pick_resumable_delivery_skips_ci_pending_candidate(
    monkeypatch, caplog, tmp_path,
):
    """Issue #1473: an OPEN delivery whose PR checks have not concluded is
    not resumed. The scan emits the existing `delivery_ci_pending` event and
    skips the candidate, so the tick falls through to the fresh-claim scan
    instead of ending on a delivery the pre-review gate would only defer.

    Issue #2304: the skip also says so on the Issue — the run's progress
    comment names the head commit whose checks Orbi waits for and that the
    merge follows automatically once they pass."""
    api_calls: list[list[str]] = []
    monkeypatch.setattr(seam, "run_command", make_pick_fake(
        issue_payload(), gh_comments_payload([opened_pr_comment()]),
        api_comments=[{
            "id": 7, "body": progress_comment_body(FAKE_RUN_ID),
        }],
        api_calls=api_calls,
    ))
    monkeypatch.setattr(seam, "pr_delivery_head_rollup", _pending_rollup)
    caplog.set_level("INFO")
    assert claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    ) is None
    assert "delivery_ci_pending" in caplog.text
    bodies = patched_comment_bodies(api_calls)
    assert len(bodies) == 1
    assert PENDING_HEAD[:12] in bodies[0]
    assert "automatically once they pass" in bodies[0]
    # The line is an edit of the existing record: its documented prefix and
    # the step the scan found stay exactly as they were.
    assert bodies[0].startswith(f"<!-- orbi:run={FAKE_RUN_ID} -->")
    assert "- step: checks" in bodies[0]


def test_pick_resumable_delivery_skips_pending_and_returns_next_candidate(
    monkeypatch, tmp_path,
):
    """Issue #1473: the first candidate is CI-pending; the scan continues
    and returns the next candidate whose rollup is completed/success."""
    issues = [
        {"number": 9, "title": "pending", "state": "OPEN",
         "url": "https://github.com/owner/repo/issues/9",
         "labels": [{"name": "ai-pr-opened"}]},
        {"number": 10, "title": "green", "state": "OPEN",
         "url": "https://github.com/owner/repo/issues/10",
         "labels": [{"name": "ai-pr-opened"}]},
    ]

    def view_for(number):
        return gh_comments_payload([
            opened_pr_comment(
                run_id="b2c3d4e5" if number == "10" else FAKE_RUN_ID,
                pr_url=f"https://github.com/owner/repo/pull/{number}",
            ),
        ])

    monkeypatch.setattr(seam, "run_command", make_pick_fake(
        json.dumps(issues), view_for,
    ))
    monkeypatch.setattr(
        seam, "pr_delivery_head_rollup",
        lambda pr_url, repo: (
            _pending_rollup(pr_url, repo)
            if pr_url.endswith("/pull/9")
            else _success_rollup(pr_url, repo)
        ),
    )
    issue, scene = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 2,
        hooks=resume_deps(), language_code="en",
    )
    assert issue["number"] == 10
    assert scene.parsed.run_id == "b2c3d4e5"


def test_pick_resumable_delivery_returns_completed_success_candidate(
    monkeypatch, tmp_path,
):
    """Issue #1473: the normal branch — a completed/success rollup is
    returned (never confused with the read-failure fallback)."""
    monkeypatch.setattr(seam, "run_command", make_pick_fake(
        issue_payload(), gh_comments_payload([opened_pr_comment()]),
    ))
    monkeypatch.setattr(seam, "pr_delivery_head_rollup", _success_rollup)
    issue, _scene = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    )
    assert issue["number"] == 9


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_pick_resumable_delivery_never_skips_terminal_pr(
    monkeypatch, tmp_path, state,
):
    """Issue #1473: a MERGED/CLOSED PR is returned even with pending
    checks — the runner's terminal handling must still see it, or the
    delivery would be stranded forever."""
    monkeypatch.setattr(seam, "run_command", make_pick_fake(
        issue_payload(), gh_comments_payload([opened_pr_comment()]),
    ))
    monkeypatch.setattr(
        seam, "pr_delivery_head_rollup",
        lambda pr_url, repo: (state, PENDING_HEAD, [
            {"name": "tests", "status": "IN_PROGRESS", "conclusion": None},
        ]),
    )
    issue, _scene = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    )
    assert issue["number"] == 9


def test_pick_resumable_delivery_returns_candidate_when_rollup_read_raises(
    monkeypatch, tmp_path,
):
    """Issue #1473: a rollup read failure must never hide a delivery — the
    candidate is returned and the runner's own gate handles it."""
    monkeypatch.setattr(seam, "run_command", make_pick_fake(
        issue_payload(), gh_comments_payload([opened_pr_comment()]),
    ))

    def boom(pr_url, repo):
        raise RuntimeError("gh down")

    monkeypatch.setattr(seam, "pr_delivery_head_rollup", boom)
    issue, _scene = claim.pick_resumable_delivery(
        "owner/repo", tmp_path / "slots", 1,
        hooks=resume_deps(), language_code="en",
    )
    assert issue["number"] == 9


def test_pick_next_delivery_falls_through_when_resumable_ci_pending(
    monkeypatch, tmp_path,
):
    """Issue #1473: a CI-pending resumable candidate no longer consumes the
    tick — `pick_next_delivery` continues to the fresh-claim scan and returns
    the `ai-ready` Issue instead of None."""
    ready = {"number": 10, "title": "new"}
    monkeypatch.setattr(seam, "run_command", make_pick_fake(
        issue_payload(labels=["ai-pr-opened"]),
        gh_comments_payload([opened_pr_comment()]),
    ))
    monkeypatch.setattr(seam, "pr_delivery_head_rollup", _pending_rollup)
    monkeypatch.setitem(claim.__dict__, "reconcile_open_epics", lambda *a, **k: [])
    monkeypatch.setitem(
        claim.milestone_bookkeeping.__dict__, "milestone_reconcile_due",
        lambda *a, **k: False,
    )
    monkeypatch.setitem(claim.__dict__, "reconcile_orphan_prs", lambda *a, **k: [])
    monkeypatch.setitem(claim.__dict__, "pick_in_progress_issue", lambda *a, **k: None)
    monkeypatch.setitem(claim.__dict__, "pick_issue", lambda *a, **k: ready)
    result = claim.pick_next_delivery(
        ["owner/repo"], tmp_path / "slots", 1,
        hooks=resume_deps(),
    )
    assert result == ("owner/repo", ready, None)




# ---------------------------------------------------------------- run_pi




def test_run_pi_fresh_context_has_no_existing_pr(monkeypatch, tmp_path):
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("SYSTEM", encoding="utf-8")
    calls = []
    monkeypatch.setattr(
        pi_session, "stream_pi",
        lambda command, **kwargs: calls.append((command, kwargs)) or "done",
    )
    config = config_domain.RunnerConfig(prompt=prompt_path, repo_dir=tmp_path, source_repos=("owner/repo",), workspace_root=tmp_path, context_files=(), skills=(), base_branch="main", base_sha="abc123def456", run_id=FAKE_RUN_ID)
    pi_session.run_pi({"number": 9, "title": "t", "body": "b"}, RunContext(run_id=config.run_id, issue={"number": 9, "title": "t", "body": "b"}["number"], branch=FAKE_BRANCH, worktree=tmp_path, source_repo="owner/repo"), config)
    context = calls[0][0][-1]
    assert "Existing PR:" not in context




# -------------------------------------------------------------------- main




def test_main_resumes_resumable_delivery_before_claiming_new(monkeypatch, tmp_path):
    """A resumable opened-PR delivery goes straight to the delivery wait
    (Issue #82: no cold-start fixer — the review session fixes findings
    in the same session); it is never re-claimed as a new task.
    Issue #89: the wait receives the URL that verify_pr VERIFIED, never
    the raw comment string (a comment must not steer the runner into
    the wrong PR, Issue #45)."""
    issue = {"number": 9, "title": "ship", "body": ""}
    scene = make_resume_scene()
    verified_url = "https://github.com/owner/repo/pull/98"
    processed = []
    waits = []
    (tmp_path / "prompts").mkdir()
    for name in ("prompts/prompt.md", "prompts/prompt_review.md"):
        (tmp_path / name).write_text("prompt", encoding="utf-8")
    config = tmp_path / "orbi.toml"
    config.write_text("source_repos = [\"owner/repo\"]\n", encoding="utf-8")
    monkeypatch.setattr(
        claim, "pick_next_delivery",
        lambda repos, slot_dir, max_concurrency, active_milestone=None, **_kwargs: (
            "owner/repo", issue, scene
        ),
    )
    monkeypatch.setattr(
        runner, "process_issue",
        lambda *args, **kwargs: processed.append(args) or runner.IssueResult("pr", FAKE_PR_URL),
    )
    # The resume pre-validation (Issue #89) is stubbed: it returns a
    # verified URL that differs from the scene's comment string, so the
    # test proves the wait never sees the comment string.
    monkeypatch.setattr(
        resume_verification, "verify_resumed_pr",
        lambda *a, **k: verified_url,
    )
    # The dispatch test must not run the real delivery-wait loop (it would
    # call `gh` against the real PR number of the verified URL).
    monkeypatch.setattr(
        runner, "delivery_step",
        lambda *a, **k: waits.append((a, k)) or None,
    )
    assert runner.main(["--config", str(config)]) == 0
    # The resumable delivery is resumed, not re-claimed as a new task.
    assert processed == []
    assert len(waits) == 1
    assert waits[0][0][:2] == (verified_url, issue)
    # The comment string itself never reached the wait.
    assert waits[0][0][0] != scene.parsed.pr_url
    # The resumed review runs under the scene's run id.
    assert runner.current_run_id() == FAKE_RUN_ID


def test_main_still_claims_new_issue_when_no_resumable(monkeypatch, tmp_path):
    issue = {"number": 10, "title": "new", "body": ""}
    processed = []
    (tmp_path / "prompts").mkdir()
    for name in ("prompts/prompt.md", "prompts/prompt_review.md"):
        (tmp_path / name).write_text("prompt", encoding="utf-8")
    config = tmp_path / "orbi.toml"
    config.write_text("source_repos = [\"owner/repo\"]\n", encoding="utf-8")
    monkeypatch.setattr(
        claim, "pick_next_delivery",
        lambda repos, slot_dir, max_concurrency, active_milestone=None, **_kwargs: (
            "owner/repo", issue, None
        ),
    )
    monkeypatch.setattr(
        runner, "process_issue",
        lambda *args, **kwargs: processed.append(args) or runner.IssueResult("pr", FAKE_PR_URL),
    )
    # The dispatch test must not run the real delivery-wait loop (it would
    # call `gh` against the real PR number of FAKE_PR_URL).
    monkeypatch.setattr(runner, "delivery_step", lambda *a, **k: None)
    assert runner.main(["--config", str(config)]) == 0
    assert len(processed) == 1
    assert processed[0][0] is issue
    assert processed[0][2] == "owner/repo"


def test_main_continues_to_ready_delivery_after_scene_failure(
    monkeypatch, tmp_path,
):
    """Issue #672 acceptance (real dispatch): one corrupted resumable
    Issue (`ai-pr-opened`, no trusted scene) is marked `ai-blocked` with
    a reason, the SAME tick delivers the next ready Issue, and `main()`
    returns 0 — the runner no longer dies with status=1 on it."""
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "prompt.md").write_text("prompt", encoding="utf-8")
    (prompts / "prompt_review.md").write_text("review", encoding="utf-8")
    config = tmp_path / "orbi.toml"
    config.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    ready = {"number": 10, "title": "new", "body": ""}
    edits: list[list[str]] = []
    comments: list[str] = []
    processed = []

    def fake_run(command, **kwargs):
        if (command[0] == "gh" and command[1] == "api" and "/comments" in command[2]
                and "--method" not in command):
            return gh_comments_payload(["only a human comment here"])
        if command[:2] == ["gh", "api"]:
            if any(part.endswith("/labels") for part in command):
                # Issue #2426: capture the ONE whole-set write.
                edits.append([
                    argument.split("=", 1)[1] for argument in command
                    if argument.startswith("labels[]=")
                ])
            return "[]"
        if command[:3] == ["gh", "issue", "list"]:
            return issue_payload(labels=["ai-pr-opened"])
        if command[:3] == ["gh", "issue", "view"]:
            if command[-1] == "labels":
                return json.dumps(
                    {"labels": [{"name": "ai-pr-opened"}]})
            return gh_comments_payload(["only a human comment here"])
        if command[:3] == ["gh", "issue", "edit"]:
            edits.append(command)
            return ""
        if command[:3] == ["gh", "issue", "comment"]:
            comments.append(command[-1])
            return ""
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(seam, "run_command", fake_run)
    # The held slot is a real file: `main` names the selected delivery in
    # it right after selection (Issue #809).
    slot_file = tmp_path / "slot-1"
    mark_fd = os.open(slot_file, os.O_RDWR | os.O_CREAT, 0o644)
    monkeypatch.setattr(runner, "acquire_slot", lambda *a, **k: type(
        "Slot", (), {
            "fd": mark_fd,
            "release": lambda self: os.close(mark_fd),
        },
    )())
    monkeypatch.setattr(
        claim, "pick_issue",
        lambda repo, active_milestone=None, **_kwargs: ready,
    )
    monkeypatch.setattr(
        runner, "process_issue",
        lambda *args, **kwargs: processed.append(args)
        or runner.IssueResult("pr", FAKE_PR_URL),
    )
    monkeypatch.setattr(runner, "delivery_step", lambda *a, **k: None)
    assert runner.main(["--config", str(config)]) == 0
    # The corrupted Issue was scoped to a single-ticket block...
    # Issue #2426: the blocked terminal is ONE whole-set replacement that
    # ends on ai-blocked alone.
    assert edits == [["ai-blocked"]]
    assert len(comments) == 1
    assert "Orbi failed:" in comments[0]
    # ...and the same tick delivered the next ready Issue.
    assert processed[0][0] is ready
    assert processed[0][2] == "owner/repo"
    # The selected delivery (the fresh claim of issue 10) was named in
    # the held slot file for the other runners' resume scans (Issue
    # #809).
    assert slot_file.read_text(encoding="utf-8").splitlines()[1] == (
        "owner/repo#10"
    )
    # The fake rejects anything but its own traffic.
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run(["gh", "pr", "list"])


# --------------------------- resume PR verification (Issue #89)


@pytest.mark.parametrize(
    "verification_error",
    [
        pr_verification.ReportedMissingFixesError(
            "PR body is missing `Fixes #9`; the keyword must point at the "
            "source Issue so GitHub closes it natively"
        ),
        pr_verification.ResumeVerificationError("reported terminal resume failure"),
    ],
)
def test_main_ends_cleanly_after_reported_resume_failure(
    monkeypatch, tmp_path, verification_error,
):
    """Issue #1219: a reported per-ticket failure does not kill the tick."""
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    (prompts / "prompt.md").write_text("prompt", encoding="utf-8")
    (prompts / "prompt_review.md").write_text("review", encoding="utf-8")
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    issue = {"number": 9, "title": "ship", "body": ""}
    released = []

    monkeypatch.setattr(seam, "refresh_cli_install", lambda *a, **k: None)
    monkeypatch.setattr(runner, "check_unit_drift", lambda *a, **k: None)
    monkeypatch.setattr(runner, "check_transport", lambda *a, **k: {})
    monkeypatch.setattr(runner.runner_health, "run_health_check", lambda *a, **k: None)
    # The held slot is a real file: `main` names the resumed delivery in
    # it right after selection, BEFORE any verification work (Issue
    # #809) — asserted below even though the scene turns out stale.
    slot_file = tmp_path / "slot-1"
    mark_fd = os.open(slot_file, os.O_RDWR | os.O_CREAT, 0o644)

    def release_slot(self):
        os.close(mark_fd)
        released.append(True)

    monkeypatch.setattr(runner, "acquire_slot", lambda *a, **k: type(
        "Slot", (), {"fd": mark_fd, "release": release_slot},
    )())
    monkeypatch.setattr(
        claim, "pick_next_delivery",
        lambda *a, **k: ("owner/repo", issue, make_resume_scene()),
    )
    monkeypatch.setattr(
        resume_verification, "verify_resumed_pr",
        lambda *a, **k: (_ for _ in ()).throw(verification_error),
    )
    monkeypatch.setattr(
        runner, "delivery_step",
        lambda *a, **k: pytest.fail("stale resume must not enter delivery wait"),
    )
    assert runner.main(["--config", str(config_path)]) == 0
    assert released == [True]
    # The resumed delivery was named in the held slot file (Issue #809).
    assert slot_file.read_text(encoding="utf-8").splitlines()[1] == (
        "owner/repo#9"
    )


def make_resume_config(tmp_path, *, message_language: str = "en") -> dict:
    return config_domain.RunnerConfig(
        repo_dir=tmp_path, base_branch="main",
        message_language=message_language,
    )


def make_resume_scene(
    pr_url: str = FAKE_PR_URL, *, scene_at: str | None = None, **overrides,
) -> run_state.ResumeScene:
    """The recovered scene the resume path receives (Issue #2053: one
    `Scene` value plus the comment's `createdAt`)."""
    return run_state.ResumeScene(
        parsed=scene_for(pr_url=pr_url, **overrides), scene_at=scene_at,
    )


def make_resume_issue() -> dict:
    return {"number": 9, "title": "ship", "body": ""}


def expected_resume_worktree(tmp_path) -> Path:
    return runner.worktree_path(
        tmp_path, "owner/repo", 9, FAKE_RUN_ID,
    )


@pytest.mark.parametrize(
    ("open_prs", "scene_state", "expected", "error_type"),
    [
        ([], "CLOSED", "scene_pr_state=CLOSED", runner.UnrecoverableDeliveryError),
        ([], "MERGED", "scene_pr_state=MERGED", runner.UnrecoverableDeliveryError),
        ([{"url": "https://github.com/owner/repo/pull/10"},
         {"url": "https://github.com/owner/repo/pull/11"}],
         "OPEN", "open_pr_count=2", pr_verification.ResumeVerificationError),
    ],
)
def test_verify_pr_resume_rejects_stale_or_ambiguous_scene_with_evidence(
    monkeypatch, tmp_path, open_prs, scene_state, expected, error_type,
):
    """Issue #494: resume classifies closed and ambiguous PR scenes."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        if command[:3] == ["git", "branch", "--show-current"]:
            return FAKE_BRANCH
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return "head"
        if command[:3] == ["gh", "pr", "list"]:
            return json.dumps(open_prs)
        if command[:3] == ["gh", "pr", "view"]:
            return json.dumps({"state": scene_state,
                               "mergedAt": "2024-01-01" if scene_state == "MERGED" else None})
        raise AssertionError(command)

    with pytest.raises(AssertionError):
        fake_run(["unexpected"])
    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(error_type) as excinfo:
        pr_verification.verify_pr(RunContext(run_id=FAKE_RUN_ID, issue=9, branch=FAKE_BRANCH, worktree=worktree, source_repo="owner/repo"), "main", repo_dir=tmp_path, pr_repo="owner/repo", expected_url=FAKE_PR_URL, require_latest_base=False)
    message = str(excinfo.value)
    assert expected in message
    assert "open_prs=" in message
    assert FAKE_PR_URL in message
    assert any(command[:3] == ["gh", "pr", "view"] for command in commands)


def test_verify_pr_resume_rejects_pr_based_on_wrong_branch_with_evidence(
    monkeypatch, tmp_path,
):
    """Issue #291: the shared base check covers the non-resume path via
    _single_open_pr; the resume keeps its typed failure with the run
    evidence."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    def fake_run(command, **kwargs):
        if command[:3] == ["git", "branch", "--show-current"]:
            return FAKE_BRANCH
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return "head"
        if command[:3] == ["gh", "pr", "list"]:
            return json.dumps([{
                "url": FAKE_PR_URL,
                "baseRefName": "develop",
                "headRepository": {"name": "repo"},
                "headRepositoryOwner": {"login": "owner"},
            }])
        raise AssertionError(command)

    with pytest.raises(AssertionError):
        fake_run(["unexpected"])
    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(
        pr_verification.ResumeVerificationError,
        match="PR base is develop, expected main",
    ) as excinfo:
        pr_verification.verify_pr(RunContext(run_id=FAKE_RUN_ID, issue=9, branch=FAKE_BRANCH, worktree=worktree, source_repo="owner/repo"), "main", repo_dir=tmp_path, pr_repo="owner/repo", expected_url=FAKE_PR_URL, require_latest_base=False)
    message = str(excinfo.value)
    assert "resume PR validation:" in message
    assert "open_pr_count=1" in message
    assert FAKE_PR_URL in message


def test_verify_pr_non_resume_rejects_multiple_open_prs(
    monkeypatch, tmp_path,
):
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    def fake_run(command, **kwargs):
        if command[:3] == ["git", "branch", "--show-current"]:
            return FAKE_BRANCH
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return "head"
        if command[:3] == ["gh", "pr", "list"]:
            return json.dumps([{"url": FAKE_PR_URL}, {"url": FAKE_PR_URL}])
        raise AssertionError(command)

    with pytest.raises(AssertionError):
        fake_run(["unexpected"])
    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(RuntimeError, match="multiple open PRs"):
        pr_verification.verify_pr(RunContext(run_id=FAKE_RUN_ID, issue=9, branch=FAKE_BRANCH, worktree=worktree, source_repo="owner/repo"), "main", repo_dir=tmp_path, require_latest_base=False)


def test_verify_pr_resume_keeps_unknown_state_for_non_object_scene_lookup(
    monkeypatch, tmp_path,
):
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    def fake_run(command, **kwargs):
        if command[:3] == ["git", "branch", "--show-current"]:
            return FAKE_BRANCH
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return "head"
        if command[:3] == ["gh", "pr", "list"]:
            return "[]"
        if command[:3] == ["gh", "pr", "view"]:
            return "[]"
        raise AssertionError(command)

    with pytest.raises(AssertionError):
        fake_run(["unexpected"])
    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(pr_verification.ResumeVerificationError, match="scene_pr_state=unknown"):
        pr_verification.verify_pr(RunContext(run_id=FAKE_RUN_ID, issue=9, branch=FAKE_BRANCH, worktree=worktree, source_repo="owner/repo"), "main", repo_dir=tmp_path, pr_repo="owner/repo", expected_url=FAKE_PR_URL, require_latest_base=False)


def test_verify_pr_resume_keeps_failure_evidence_when_scene_lookup_fails(
    monkeypatch, tmp_path, caplog,
):
    """A failed scene lookup is logged without replacing PR evidence."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()

    def fake_run(command, **kwargs):
        if command[:3] == ["git", "branch", "--show-current"]:
            return FAKE_BRANCH
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return "head"
        if command[:3] == ["gh", "pr", "list"]:
            return "[]"
        if command[:3] == ["gh", "pr", "view"]:
            raise RuntimeError("lookup unavailable")
        raise AssertionError(command)

    with pytest.raises(AssertionError):
        fake_run(["unexpected"])
    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(pr_verification.ResumeVerificationError, match="scene_pr_state=unknown"):
        pr_verification.verify_pr(RunContext(run_id=FAKE_RUN_ID, issue=9, branch=FAKE_BRANCH, worktree=worktree, source_repo="owner/repo"), "main", repo_dir=tmp_path, pr_repo="owner/repo", expected_url=FAKE_PR_URL, require_latest_base=False)
    assert "resume_scene_pr_state_lookup_failed" in caplog.text


def test_verify_resumed_pr_verifies_scene_pr_and_returns_verified_url(
    monkeypatch, tmp_path,
):
    """Issue #89: the resume verifies the open PR BEFORE any git/Pi
    mutation: exactly one open PR of the DERIVED branch (derived from
    the configured repo_dir, source repo, Issue number and run id —
    never read from the comment), in the configured source repo, on the
    configured base, carrying the run marker and the `Fixes` keyword,
    with the EXACT URL of the recovered scene. The latest-base check is
    skipped (`require_latest_base=False`): being behind the base is the
    expected state the review session absorbs in-session (Issue #82),
    so the base merge never returns to the runner. The returned URL is
    the one verify_pr verified, never the comment string."""
    calls = []
    verified_url = "https://github.com/owner/repo/pull/9"

    def fake_verify_pr(ctx, base_branch, *, repo_dir=None, pr_repo=None,
                       expected_url=None, require_latest_base=True,
                       external_pr=False):
        calls.append({
            "worktree": ctx.worktree, "branch": ctx.branch,
            "base_branch": base_branch, "run_id": ctx.run_id,
            "issue": ctx.issue,
            "repo_dir": repo_dir,
            "pr_repo": pr_repo, "expected_url": expected_url,
            "require_latest_base": require_latest_base,
        })
        return verified_url

    edits = []

    def fake_edit(number, *, repo, add=None, remove=None):
        edits.append((number, repo, add, remove))

    monkeypatch.setattr(pr_verification, "verify_pr", fake_verify_pr)
    monkeypatch.setattr(seam, "edit_issue", fake_edit)
    # The derived worktree exists (a real delivery always has one).
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    url = resume_verification.verify_resumed_pr(
        make_resume_scene(), make_resume_issue(),
        make_resume_config(tmp_path), "owner/repo",
    )
    # The verified URL is returned, not the comment string.
    assert url == verified_url
    assert len(calls) == 1
    # Issue #2357: a resumed round writes no ai-in-progress; the
    # opened-PR state label carries the round.
    assert edits == []
    call = calls[0]
    # Branch and worktree are DERIVED from config + Issue + run id.
    assert call["worktree"] == expected_resume_worktree(tmp_path)
    assert call["branch"] == FAKE_BRANCH
    # The configured base is verified (the scene base equals it here).
    assert call["base_branch"] == "main"
    assert call["run_id"] == FAKE_RUN_ID
    assert call["issue"] == 9
    # The resume pre-validation contract (Issue #45, pre-#82
    # resume_delivery): head repo, exact URL, no latest-base check.
    assert call["pr_repo"] == "owner/repo"
    assert call["expected_url"] == FAKE_PR_URL
    assert call["require_latest_base"] is False
    # Issue #171: the verify fetch's lock location is the configured
    # deployment checkout (the shared state dir), never the worktree.
    assert call["repo_dir"] == tmp_path



def make_resume_failure_fake(monkeypatch, *, progress_comments=None,
                             labels=None, history=None):
    """Shared `run_command` fake of the resume verification failure
    tests (Issue #89).

    Answers exactly the failure-scene reporting: the progress API
    (GET comment list / POST create / PATCH update), the Issue label
    read (the leftover `ai-fix-needed` check), the comment-history
    read (the completed review rounds — empty unless `history` seeds
    an Issue history) and the PR failure comment (Issue #50: the failure
    comment is written to the Issue AND the PR). Anything else is
    rejected. `progress_comments` is the GET payload (an existing
    tracked progress comment makes the blocked/fix-needed scene PATCH it
    in place; empty makes it POST a new one), `labels` the label read.
    Captures the gh api calls, the failure comments and the one whole-set
    label replacement each transition writes (Issue #2426: a delivery-label
    change is all-or-nothing, never a removal plus an add);
    monkeypatches `set_issue_labels` / `comment_issue` accordingly.
    Returns `(captured, fake_run)` where `captured` is
    `{"api": [...], "edits": [...], "comments": [...],
    "pr_comments": [...]}`.
    """
    if progress_comments is None:
        progress_comments = []
    if labels is None:
        labels = ["ai-pr-opened"]
    # The PR-side failure comment carries the hidden runner marker
    # (Issue #526); pin the fingerprint for a deterministic assertion.
    monkeypatch.setattr(progress, "runner_fingerprint", lambda: "8a12fb1c")
    captured = {"api": [], "edits": [], "comments": [], "pr_comments": []}

    def fake_run(command, **kwargs):
        if command[:2] == ["gh", "api"]:
            captured["api"].append(command)
            if "--method" not in command:
                return json.dumps([[*progress_comments, *(history or ())]])
            method = command[command.index("--method") + 1]
            if method == "POST":
                body = command[command.index("--field") + 1]
                return json.dumps({"id": 78, "body": body[len("body="):],
                                   "url": "https://x/78"})
            return ""
        if command[:3] == ["gh", "pr", "comment"]:
            # Issue #50: the failure comment is written to the PR too.
            captured["pr_comments"].append(command[command.index("--body") + 1])
            return ""
        if command[-1] == "labels":
            return json.dumps({
                "labels": [{"name": name} for name in labels],
            })
        raise AssertionError(f"unexpected command: {command}")

    def fake_edit(number, *, repo, labels):
        captured["edits"].append(list(labels))

    def fake_comment(*args, **kwargs):
        captured["comments"].append((args, kwargs))

    monkeypatch.setattr(seam, "set_issue_labels", fake_edit)
    monkeypatch.setattr(seam, "comment_issue", fake_comment)
    monkeypatch.setattr(seam, "run_command", fake_run)
    return captured, fake_run


def test_resume_failure_fake_answers_blocked_scene_and_rejects_other(
    monkeypatch,
):
    """Every branch of the shared fake is exercised (the repo's
    fake-coverage convention): the GET/POST/PATCH answers, the
    labels/comments reads and the rejection of anything else."""
    existing = {
        "id": 77,
        "body": (
            f"{run_marker_body()}\n\n"
            "**Orbi progress**\n\nawaiting review"
        ),
    }
    captured, fake_run = make_resume_failure_fake(
        monkeypatch, progress_comments=[existing],
        labels=["ai-pr-opened", "ai-fix-needed"],
    )
    # GET: the tracked progress comment exists (the blocked scene
    # PATCHes it in place instead of POSTing a second comment).
    assert json.loads(fake_run([
        "gh", "api", "repos/owner/repo/issues/9/comments",
    ])) == [[existing]]
    # POST: a new comment (milestone, blocked scene without a tracked
    # comment) answers with the full comment object.
    posted = json.loads(fake_run([
        "gh", "api", "repos/owner/repo/issues/9/comments",
        "--method", "POST", "--field", "body=x",
    ]))
    assert posted == {"id": 78, "body": "x", "url": "https://x/78"}
    # PATCH: the update route answers empty.
    assert fake_run([
        "gh", "api", "repos/owner/repo/issues/comments/77",
        "--method", "PATCH", "--field", "body=x",
    ]) == ""
    # The label read carries the served labels ...
    labels = json.loads(fake_run([
        "gh", "issue", "view", "9", "--repo", "owner/repo",
        "--json", "labels",
    ]))
    assert [item["name"] for item in labels["labels"]] == [
        "ai-pr-opened", "ai-fix-needed",
    ]
    # ... and the one comment read serves the progress lookup and the
    # review-round history (no rounds in this scene).
    comments = json.loads(fake_run([
        "gh", "api", "repos/owner/repo/issues/9/comments",
        "--paginate", "--slurp",
    ]))
    assert comments == [[existing]]
    # Anything else is rejected (no git, no other gh route).
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run(["git", "status"])
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run(["gh", "release", "list"])
    # The captures hold the api calls (the edits/comments captures are
    # filled by the monkeypatched writers, not by the fake itself).
    assert len(captured["api"]) == 4
    assert captured["edits"] == []
    assert captured["comments"] == []


def test_verify_resumed_pr_backfills_in_progress_label_before_continuing(
    monkeypatch, tmp_path,
):
    """Issue #178: the resumed delivery is in flight from the verified
    PR on — the Runner holds the slot and continues the review/merge
    work — so the Issue must carry `ai-in-progress` BEFORE the work
    continues. The backfill is an idempotent label projection repair:
    the run, worktree and PR are the ones verify_pr verified — nothing
    is recreated, and the opened-PR state label is untouched (the
    transitions into `ai-pr-opened`/`ai-fix-needed`/`ai-merged`/
    `ai-blocked` keep their existing add/remove pairs)."""
    calls = []
    edits = []

    def fake_verify_pr(ctx, base_branch, *, repo_dir=None, pr_repo=None,
                       expected_url=None, require_latest_base=True,
                       external_pr=False):
        calls.append(1)
        return FAKE_PR_URL

    def fake_edit(number, *, repo, add=None, remove=None):
        edits.append((number, repo, add, remove))

    monkeypatch.setattr(pr_verification, "verify_pr", fake_verify_pr)
    monkeypatch.setattr(seam, "edit_issue", fake_edit)
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    url = resume_verification.verify_resumed_pr(
        make_resume_scene(), make_resume_issue(),
        make_resume_config(tmp_path), "owner/repo",
    )
    assert url == FAKE_PR_URL
    assert len(calls) == 1
    # Issue #2357: no ai-in-progress write; the opened-PR label stays.
    assert edits == []


def test_verify_resumed_pr_repeated_resume_backfill_is_idempotent(
    monkeypatch, tmp_path,
):
    """Issue #178: a repeated resume (two ticks, same scene) re-adds
    the SAME single label edit each time and repairs the label
    projection only — no new run id, no new worktree, no new PR. The
    run, branch and worktree of the scene are the ones that continue."""
    edits = []
    verify_calls = []

    def fake_verify_pr(ctx, base_branch, *, repo_dir=None, pr_repo=None,
                       expected_url=None, require_latest_base=True,
                       external_pr=False):
        verify_calls.append((ctx.worktree, ctx.branch, ctx.run_id))
        return FAKE_PR_URL

    def fake_edit(number, *, repo, add=None, remove=None):
        edits.append((number, repo, add, remove))

    monkeypatch.setattr(pr_verification, "verify_pr", fake_verify_pr)
    monkeypatch.setattr(seam, "edit_issue", fake_edit)
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    # Two consecutive ticks resume the same scene.
    for _ in range(2):
        url = resume_verification.verify_resumed_pr(
            make_resume_scene(), make_resume_issue(),
            make_resume_config(tmp_path), "owner/repo",
        )
        assert url == FAKE_PR_URL
    # Issue #2357: neither tick writes a label.
    assert edits == []
    # Nothing was recreated: both ticks verified the SAME derived
    # worktree, branch and run id of the scene — no new run, no new
    # worktree, no new PR.
    assert verify_calls == [
        (expected_resume_worktree(tmp_path), FAKE_BRANCH, FAKE_RUN_ID),
        (expected_resume_worktree(tmp_path), FAKE_BRANCH, FAKE_RUN_ID),
    ]


def test_verify_resumed_pr_external_scene_reads_branch_from_worktree(
    monkeypatch, tmp_path,
):
    """Issue #608: an external takeover scene resumes the contributor's
    own PR — the delivery branch is read from the derived takeover
    worktree, and verify_pr runs in external mode (no run-marker /
    Fixes body checks) with every other check intact."""
    verify_calls = []
    edits = []

    def fake_verify_pr(ctx, base_branch, *, repo_dir=None, pr_repo=None,
                       expected_url=None, require_latest_base=True,
                       external_pr=False):
        verify_calls.append(
            (ctx.worktree, ctx.branch, expected_url, require_latest_base,
             external_pr),
        )
        return "https://github.com/owner.invalid/repo/pull/592"

    def fake_edit(number, *, repo, add=None, remove=None):
        edits.append((number, repo, add, remove))

    # verify_pr is mocked, so the only command the flow issues is the
    # worktree branch read.
    monkeypatch.setattr(seam, "run_command",
        lambda command, **kwargs: "fix/outer",
    )
    monkeypatch.setattr(pr_verification, "verify_pr", fake_verify_pr)
    monkeypatch.setattr(seam, "edit_issue", fake_edit)
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    scene = make_resume_scene(
        "https://github.com/owner.invalid/repo/pull/592", external="true",
    )
    url = resume_verification.verify_resumed_pr(
        scene, make_resume_issue(),
        make_resume_config(tmp_path), "owner/repo",
    )
    assert url == "https://github.com/owner.invalid/repo/pull/592"
    worktree, branch, expected_url, require_latest_base, external_pr = (
        verify_calls[0]
    )
    # The branch is the contributor's head branch (read from the derived
    # worktree), the scene PR URL is the exact anchor, and the body
    # checks are off for the takeover PR.
    assert branch == "fix/outer"
    assert expected_url == "https://github.com/owner.invalid/repo/pull/592"
    assert require_latest_base is False
    assert external_pr is True
    # Issue #2357: the external takeover resume writes no label either.
    assert edits == []


def test_verify_resumed_pr_recreates_missing_worktree_from_remote_branch(
    monkeypatch, tmp_path,
):
    """Issue #807: the worktree is a local cache of the remote delivery
    state (the branch and the PR live on GitHub), so a missing
    directory is recreated from the remote branch and the resume
    continues — the recovery the #90/#50 comment promised but the code
    never performed (the beta incident: every tick re-emitted the
    identical `worktree missing` failure and the delivery never
    advanced). The REAL verify_pr runs on the rebuilt worktree."""
    fake_git = FakeGit(tmp_path, base_branch="main")
    fake_gh = FakeGh("owner/repo")
    fake_gh.add_issue(9, title="ship", labels=("ai-pr-opened",))
    local_head = fake_git.commit([fake_git.base_sha])
    remote_head = fake_git.commit([local_head])
    # Reclamation removed the worktree but deliberately left the local
    # delivery branch behind. The remote advanced while that cache was gone.
    fake_git.branch(FAKE_BRANCH, local_head)
    fake_git.origin[FAKE_BRANCH] = remote_head
    fake_gh.add_pr(
        9, head=FAKE_BRANCH, base="main", oid=remote_head, url=FAKE_PR_URL,
        body=f"{run_marker_body()}\n\nFixes #9\n\nPlan",
    )

    def fake_run(command, **kwargs):
        if command[0] == "git":
            return fake_git(command, **kwargs)
        return fake_gh(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)
    url = resume_verification.verify_resumed_pr(
        make_resume_scene(), make_resume_issue(),
        make_resume_config(tmp_path), "owner/repo",
    )
    assert url == FAKE_PR_URL
    # The worktree was REBUILT from the remote branch: the derived path
    # exists again, carries the branch and sits at the origin head.
    worktree = expected_resume_worktree(tmp_path)
    assert worktree.is_dir()
    assert fake_git.worktrees[str(worktree)]["branch"] == FAKE_BRANCH
    assert fake_git.worktrees[str(worktree)]["head"] == remote_head
    assert fake_git.local[FAKE_BRANCH] == remote_head
    # The REAL verify_pr compared this rebuilt HEAD to the PR head, so the
    # successful return proves the resumed user path no longer diverges.
    # Issue #2357: the resumed round writes no ai-in-progress.
    assert "ai-in-progress" not in fake_gh.issues[9]["labels"]
    assert "ai-pr-opened" in fake_gh.issues[9]["labels"]


def test_verify_resumed_pr_continues_from_a_diverged_local_branch(
    monkeypatch, tmp_path,
):
    """Issue #2273: a rejected push left the local delivery branch carrying
    a commit the pushed head lacks, while the pushed head carries one the
    local branch lacks. The resume rebuilds the worktree from that leftover
    branch and merges the PR head in — both sides kept, nothing reset,
    nothing force-pushed — instead of blocking every later run of the Issue
    on the leftover branch. The delivery returns to the review loop."""
    fake_git = FakeGit(tmp_path, base_branch="main")
    fake_gh = FakeGh("owner/repo")
    fake_gh.add_issue(9, title="ship", labels=("ai-pr-opened",))
    local_head = fake_git.commit([fake_git.base_sha])
    remote_head = fake_git.commit([fake_git.base_sha])
    fake_git.branch(FAKE_BRANCH, local_head)
    fake_git.origin[FAKE_BRANCH] = remote_head
    fake_gh.add_pr(
        9, head=FAKE_BRANCH, base="main", oid=remote_head, url=FAKE_PR_URL,
        body=f"{run_marker_body()}\n\nFixes #9\n\nPlan",
    )

    def fake_run(command, **kwargs):
        if command[0] == "git":
            return fake_git(command, **kwargs)
        return fake_gh(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)
    url = resume_verification.verify_resumed_pr(
        make_resume_scene(), make_resume_issue(),
        make_resume_config(tmp_path), "owner/repo",
    )

    assert url == FAKE_PR_URL
    # The worktree was rebuilt from the LEFTOVER branch (not reset to the
    # pushed head), and the pushed head was merged into it.
    worktree = expected_resume_worktree(tmp_path)
    assert worktree.is_dir()
    assert fake_git.worktrees[str(worktree)]["branch"] == FAKE_BRANCH
    merged = fake_git.worktrees[str(worktree)]["head"]
    assert fake_git.parents[merged] == [local_head, remote_head]
    assert fake_git.local[FAKE_BRANCH] == merged
    # The resumed delivery stays on its opened-PR label (no ai-blocked,
    # no failure comment for the maintainer to act on, Issue #2357).
    assert "ai-in-progress" not in fake_gh.issues[9]["labels"]
    assert "ai-pr-opened" in fake_gh.issues[9]["labels"]


def test_verify_resumed_pr_branch_gone_from_origin_is_terminal(
    monkeypatch, tmp_path,
):
    """Issue #807: when the delivery branch is gone from the remote
    there is nothing to recreate the worktree from — an external
    precondition (the remote delivery state itself is destroyed): the
    Issue is ai-blocked ALONE with the explicit reason, never the fix
    loop that used to re-emit the identical failure every tick."""
    fake_git = FakeGit(tmp_path, base_branch="main")
    fake_gh = FakeGh("owner/repo")
    fake_gh.add_issue(9, title="ship", labels=("ai-pr-opened",))
    # No delivery branch on origin and no worktree: nothing to resume.

    def fake_run(command, **kwargs):
        if command[0] == "git":
            return fake_git(command, **kwargs)
        return fake_gh(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(
        runner.UnrecoverableDeliveryError,
        match="no longer exists on origin",
    ) as excinfo:
        resume_verification.verify_resumed_pr(
            make_resume_scene(), make_resume_issue(),
            make_resume_config(tmp_path), "owner/repo",
        )
    assert type(excinfo.value) is pr_verification.ResumeBranchGoneError
    labels = fake_gh.issues[9]["labels"]
    assert "ai-blocked" in labels
    assert "ai-pr-opened" not in labels
    body = fake_gh.issues[9]["comments"][-1]["body"]
    assert "Orbi failed:" in body
    assert f"delivery branch {FAKE_BRANCH} no longer exists" in body
    assert "worktree: `local runner worktree`" in body
    # The blocked comment states why automatic recovery is impossible.
    assert "cannot be recovered automatically" in body
    # Nothing is left to preserve: the preserved-objects suffix of the
    # other blocked scenes would contradict the reason.
    assert "are preserved" not in body


def test_verify_resumed_pr_external_scene_recreates_worktree_from_scene_pr(
    monkeypatch, tmp_path,
):
    """Issue #807 + #608: an external takeover resumes the contributor's
    own head branch — a fact the gone worktree can no longer carry, so
    the scene PR is the remaining authority (headRefName) and the
    worktree is rebuilt from that branch on origin."""
    fake_git = FakeGit(tmp_path, base_branch="main")
    fake_gh = FakeGh("owner/repo")
    fake_gh.add_issue(9, title="ship")
    external_head = fake_git.commit([fake_git.base_sha])
    fake_git.pull_heads["592"] = external_head
    external_url = "https://github.com/owner.invalid/repo/pull/592"
    fake_gh.add_pr(
        592, head="fix/outer", base="main", oid=external_head,
        url=external_url,
    )

    def fake_run(command, **kwargs):
        if command[0] == "git":
            return fake_git(command, **kwargs)
        return fake_gh(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)
    scene = make_resume_scene(external_url, external="true")
    url = resume_verification.verify_resumed_pr(
        scene, make_resume_issue(),
        make_resume_config(tmp_path), "owner/repo",
    )
    assert url == external_url
    # The rebuilt worktree carries the contributor's head branch (read
    # from the scene PR) at the fetched origin head.
    worktree = expected_resume_worktree(tmp_path)
    assert worktree.is_dir()
    assert fake_git.worktrees[str(worktree)]["branch"] == "fix/outer"
    assert fake_git.worktrees[str(worktree)]["head"] == external_head


def test_verify_resumed_pr_writes_no_label_after_verification(
    monkeypatch, tmp_path,
):
    """Issue #2357: the resume verification writes NO label — the round
    keeps its opened-PR state (ai-pr-opened, or ai-fix-needed until the
    review round normalizes it) instead of a backfilled ai-in-progress."""
    captured, _ = make_resume_failure_fake(monkeypatch)
    monkeypatch.setattr(pr_verification, "verify_pr",
                        lambda *a, **kw: FAKE_PR_URL)
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    url = resume_verification.verify_resumed_pr(
        make_resume_scene(), make_resume_issue(),
        make_resume_config(tmp_path), "owner/repo",
    )
    assert url == FAKE_PR_URL
    assert captured["edits"] == []

def test_verify_resumed_pr_missing_fixes_stays_fix_needed(
    monkeypatch, tmp_path, caplog, bind_run_id,
):
    """Issue #1219 + #50: a staged PR body without `Fixes #N` is
    recoverably reported with an actionable repair. The Issue remains
    `ai-fix-needed`, the error is re-raised for the tick boundary, and
    the runner process can continue with other deliveries."""
    existing = {
        "id": 77,
        "body": (
            f"{run_marker_body()}\n\n"
            "**Orbi progress**\n\nawaiting review"
        ),
    }
    captured, _ = make_resume_failure_fake(
        monkeypatch, progress_comments=[existing],
    )

    def fake_verify_pr(*args, **kwargs):
        raise pr_verification.MissingFixesError(
            "PR body is missing `Fixes #9`; the keyword must point at the "
            "source Issue so GitHub closes it natively when the PR merges"
        )

    reviews: list = []
    monkeypatch.setattr(pr_verification, "verify_pr", fake_verify_pr)
    monkeypatch.setattr(
        review_merge, "review_and_merge_if_clean",
        lambda *args, **kwargs: reviews.append((args, kwargs)) or False,
    )
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    bind_run_id(FAKE_RUN_ID)
    caplog.set_level("INFO")
    with pytest.raises(
        pr_verification.ReportedMissingFixesError,
        match="missing `Fixes #9`",
    ):
        resume_verification.verify_resumed_pr(
            make_resume_scene(pr_url="https://github.com/owner/repo/pull/99"),
            make_resume_issue(), make_resume_config(tmp_path), "owner/repo",
        )
    # No review Pi was started and nothing was merged.
    assert reviews == []
    # The Issue is marked ai-fix-needed (ai-pr-opened removed) — never
    # ai-blocked (Issue #50: the next tick resumes the same PR) ...
    assert captured["edits"] == [["ai-fix-needed"]]
    # ... with a run-marked failure comment that names the reason ...
    assert len(captured["comments"]) == 1
    body = captured["comments"][0][1]["body"]
    assert "Orbi needs a fix:" in body
    assert run_marker_body() in body
    assert "missing `Fixes #9`" in body
    assert "Update PR https://github.com/owner/repo/pull/99" in body
    assert "split the remaining phases into child Issues" in body
    # ... written to the Issue AND the PR (Issue #50); the PR copy is
    # the same formatted comment and additionally carries the hidden
    # runner fingerprint (Issue #526) ...
    assert len(captured["pr_comments"]) == 1
    assert captured["pr_comments"][0].startswith(run_marker_body())
    assert captured["pr_comments"][0].endswith("<!-- runner=8a12fb1c -->")
    # ... and the fix-needed milestone.
    posted = [
        command[command.index("--field") + 1][len("body="):]
        for command in captured["api"]
        if "--method" in command and "POST" in command
    ]
    assert any("Orbi: fix needed" in body for body in posted)
    assert any("missing `Fixes #9`" in body for body in posted)
    # The tracked progress comment becomes the fix-needed scene in
    # place.
    patches = [
        command for command in captured["api"]
        if command[:2] == ["gh", "api"]
        and command[2] == "repos/owner/repo/issues/comments/77"
        and "PATCH" in command
    ]
    assert patches, "the tracked progress comment was not updated"
    fix_needed = patches[-1][patches[-1].index("--field") + 1][len("body="):]
    assert "Orbi fix needed" in fix_needed
    assert "What you need to do: Update PR" in fix_needed
    assert "resume_pr_verification_failed" in caplog.text


@pytest.mark.parametrize(
    ("message_language", "action", "reason"),
    [
        ("en", "Update PR ", "The resume verification of PR "),
        ("zh", "请更新 PR ", "的恢复校验失败："),
    ],
)
def test_verify_resumed_pr_missing_fixes_comment_follows_the_language(
    monkeypatch, tmp_path, message_language, action, reason,
):
    """Issue #1702: the resume blocked report's action and reason are
    catalog text rendered with the run's language; the exception detail
    stays raw. Neither language prints a local path."""
    captured, _ = make_resume_failure_fake(monkeypatch)

    def fake_verify_pr(*args, **kwargs):
        raise pr_verification.MissingFixesError("PR body is missing `Fixes #9`")

    monkeypatch.setitem(pr_verification.__dict__, "verify_pr", fake_verify_pr)
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    journal.set_run_id(FAKE_RUN_ID)
    with pytest.raises(pr_verification.ReportedMissingFixesError):
        resume_verification.verify_resumed_pr(
            make_resume_scene(pr_url="https://github.com/owner/repo/pull/99"),
            make_resume_issue(),
            make_resume_config(tmp_path, message_language=message_language),
            "owner/repo",
        )
    body = captured["comments"][0][1]["body"]
    assert action in body
    assert "https://github.com/owner/repo/pull/99" in body
    assert reason in body
    assert "PR body is missing `Fixes #9`" in body
    assert str(tmp_path) not in body
    assert str(expected_resume_worktree(tmp_path)) not in body


@pytest.mark.parametrize(
    ("message_language", "action", "reason", "note"),
    [
        (
            "en",
            "Review the preserved PR and decide how to repair or replace "
            "its delivery state.",
            "The resume verification of PR ",
            "the PR, branch orbi/owner-repo-issue-9 and local runner "
            "worktree are preserved",
        ),
        (
            "zh",
            "请查看保留下来的 PR，并决定如何修复或替换它的交付状态。",
            "的恢复校验失败：",
            "PR、分支 orbi/owner-repo-issue-9 和本机 Runner 工作树均已保留",
        ),
    ],
)
def test_verify_resumed_pr_blocked_comment_follows_the_language_without_path(
    monkeypatch, tmp_path, message_language, action, reason, note,
):
    """Issue #1702: the blocked resume report's action, reason framework
    and preserved note follow the language, and the note names the
    worktree with its catalog label instead of the local path."""
    captured, _ = make_resume_failure_fake(monkeypatch)

    def fake_verify_pr(*args, **kwargs):
        raise runner.UnrecoverableDeliveryError("boom")

    monkeypatch.setitem(pr_verification.__dict__, "verify_pr", fake_verify_pr)
    worktree = expected_resume_worktree(tmp_path)
    worktree.mkdir(parents=True)
    journal.set_run_id(FAKE_RUN_ID)
    with pytest.raises(runner.UnrecoverableDeliveryError):
        resume_verification.verify_resumed_pr(
            make_resume_scene(pr_url="https://github.com/owner/repo/pull/99"),
            make_resume_issue(),
            make_resume_config(tmp_path, message_language=message_language),
            "owner/repo",
        )
    body = captured["comments"][0][1]["body"]
    assert action in body
    assert reason in body
    assert "boom" in body
    assert note in body
    # The note names the worktree through the EXISTING catalog label
    # (failure.scene.local_worktree), so its wording cannot drift.
    assert language.text(
        message_language, "failure.scene.local_worktree",
    ) in body
    assert str(tmp_path) not in body
    assert str(worktree) not in body


def _closed_scene_gh(monkeypatch, *, issue_close_fails: bool = False):
    """The FakeGh wired into the ONE subprocess seam beside the two
    local git reads the resume verification makes (the branch and HEAD
    of the derived worktree). The git dispatch indexes single argv
    elements — no argv-shape asserts (Issue #789).

    `issue_close_fails` makes the merged scene's `gh issue close` fail
    as a real 5xx does (Issue #1895's #1801 failure path)."""
    fake = FakeGh("owner/repo")
    git_reads = {"branch": FAKE_BRANCH, "rev-parse": "head"}

    def run(command, **kwargs):
        if command[0] == "git":
            return git_reads[command[1]]
        if issue_close_fails and command[1:3] == ["issue", "close"]:
            raise subprocess.CalledProcessError(
                1, command, output="", stderr="gh: HTTP 502",
            )
        return fake(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", run)
    return fake


def _closed_scene(
    external: bool, pr_url: str = FAKE_PR_URL,
) -> run_state.ResumeScene:
    return make_resume_scene(
        pr_url=pr_url, external="true" if external else "",
    )


def test_verify_pr_zero_open_prs_raises_typed_closed_scene_error(
    monkeypatch, tmp_path,
):
    """Issue #788: the zero-open-PR scene carries the scene PR's GitHub
    state on a TYPED error (`ResumePrClosedError`, still an
    `UnrecoverableDeliveryError`), so the resume handler can route the
    already-decided fact (delivered / withdrawn) instead of blocking
    every closed or merged scene alike."""
    fake = _closed_scene_gh(monkeypatch)
    fake.add_issue(9, labels=("ai-pr-opened",))
    fake.add_pr(9, head=FAKE_BRANCH, state="MERGED",
                merged_at="2026-09-13T00:00:00Z")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    with pytest.raises(pr_verification.ResumePrClosedError) as excinfo:
        pr_verification.verify_pr(RunContext(run_id=FAKE_RUN_ID, issue=9, branch=FAKE_BRANCH, worktree=worktree, source_repo="owner/repo"), "main", repo_dir=tmp_path, pr_repo="owner/repo", expected_url=FAKE_PR_URL, require_latest_base=False)
    assert excinfo.value.scene_pr_state == "MERGED"
    assert isinstance(excinfo.value, runner.UnrecoverableDeliveryError)
    assert "scene_pr_state=MERGED" in str(excinfo.value)


def test_verify_resumed_pr_scene_pr_merged_between_ticks_does_not_block(
    monkeypatch, tmp_path, caplog, bind_run_id,
):
    """Issue #788 + #1895: the resumed path IS the path, so a scene PR
    merged between ticks is a NORMAL state, not a crash leftover — the
    delivery is recorded exactly like a normal merge closeout and the
    tick ends handled (never `ai-blocked`, which would make a DELIVERED
    Issue a human decision).

    GitHub only applies the `Fixes #N` keyword when the PR merge is
    made by a person or an App: a merge made with a workflow's
    `GITHUB_TOKEN` leaves the Issue open, the resume scan re-selected
    the same Issue every tick and the queue stopped for 108 minutes
    (production, 2026-10-23). So the resume closes it itself: `ai-merged`
    (the opened-PR state label and the resolved ready label cleared) and
    the source Issue closed through `close_issue_after_landed_merge`
    with the PR's merge commit (Issue #1801's closeout, reached from the
    resume path)."""
    fake = _closed_scene_gh(monkeypatch)
    fake.add_issue(9, labels=("ai-fix-needed", READY_LABEL))
    fake.add_pr(9, head=FAKE_BRANCH, state="MERGED",
                merged_at="2026-09-13T00:00:00Z",
                merge_commit=MERGED_COMMIT)
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    bind_run_id(FAKE_RUN_ID)
    caplog.set_level("INFO")
    with pytest.raises(pr_verification.ResumePrClosedError):
        resume_verification.verify_resumed_pr(
            _closed_scene(external=False), make_resume_issue(),
            make_resume_config(tmp_path), "owner/repo",
        )
    # The terminal state a normal merge produces: `ai-merged` alone, and
    # no comment — nothing is left for a human to read on a decided fact.
    assert fake.issues[9]["labels"] == ["ai-merged"]
    assert fake.issues[9]["state"] == "closed"
    assert fake.issues[9]["comments"] == []
    assert fake.prs[9]["comments"] == []
    assert "delivery_merged" in caplog.text
    # The close carries the PR's merge commit, the same fact the normal
    # merge closeout journals.
    assert "issue_closed_after_landed_merge" in caplog.text
    assert MERGED_COMMIT in caplog.text


def test_verify_resumed_pr_merged_scene_close_failure_still_lands_merged(
    monkeypatch, tmp_path, caplog, bind_run_id,
):
    """Issue #1801 failure semantics reached from the resume path
    (#1895): the merge already landed, so a failed `gh issue close` is
    bookkeeping. `ai-merged` is applied anyway, the failure is journaled
    as `issue_close_failed` with the merge commit, and the scene stays
    the SAME handled resume outcome (`ResumePrClosedError`, exit 0) —
    never a failed delivery and never `ai-blocked`."""
    fake = _closed_scene_gh(monkeypatch, issue_close_fails=True)
    fake.add_issue(9, labels=("ai-pr-opened",))
    fake.add_pr(9, head=FAKE_BRANCH, state="MERGED",
                merged_at="2026-09-13T00:00:00Z",
                merge_commit=MERGED_COMMIT)
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    bind_run_id(FAKE_RUN_ID)
    caplog.set_level("INFO")
    with pytest.raises(pr_verification.ResumePrClosedError):
        resume_verification.verify_resumed_pr(
            _closed_scene(external=False), make_resume_issue(),
            make_resume_config(tmp_path), "owner/repo",
        )
    assert fake.issues[9]["labels"] == ["ai-merged"]
    assert fake.issues[9]["state"] == "open"
    assert "issue_close_failed" in caplog.text
    assert MERGED_COMMIT in caplog.text
    # Nothing reported the delivery as failed: no failure comment.
    assert fake.issues[9]["comments"] == []


def test_verify_resumed_pr_external_pr_closed_between_ticks_requeues(
    monkeypatch, tmp_path, bind_run_id,
):
    """Issue #608 + #788: the takeover delivery's PR was closed without
    a merge between ticks (the contributor withdrew it). The requeue —
    `ai-ready` for an internal redo, the supersession explained on the
    closed PR thread — was the old wait loop's in-process branch; the
    resume path is now the ONLY path, so the verify seam must keep it
    reachable instead of blocking the triage Issue."""
    fake = _closed_scene_gh(monkeypatch)
    fake.add_issue(9, labels=("ai-pr-opened",))
    fake.add_pr(592, head=FAKE_BRANCH, state="CLOSED")
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    bind_run_id(FAKE_RUN_ID)
    external_url = "https://github.com/owner/repo/pull/592"
    with pytest.raises(pr_verification.ResumePrClosedError):
        resume_verification.verify_resumed_pr(
            _closed_scene(external=True, pr_url=external_url),
            make_resume_issue(),
            make_resume_config(tmp_path), "owner/repo",
        )
    # The requeue: the triage Issue returns to the ready queue.
    assert fake.issues[9]["labels"] == ["ai-ready"]
    # The supersession story on the triage Issue ...
    assert len(fake.issues[9]["comments"]) == 1
    body = fake.issues[9]["comments"][0]["body"]
    assert "closed without" in body and "internal" in body
    assert run_marker_body() in body
    # ... and on the closed PR thread the contributor watches.
    assert len(fake.prs[592]["comments"]) == 1
    assert "closed without" in fake.prs[592]["comments"][0]["body"]


def test_verify_resumed_pr_external_pr_merged_between_ticks_closes_triage(
    monkeypatch, tmp_path, bind_run_id,
):
    """Issue #608/#726 + #788: the takeover delivery's PR was MERGED
    between ticks (a maintainer clicked merge). The contribution
    delivered the fix — the triage Issue closes as delivered, exactly
    like the merged-poll branch; blocking it as `ai-blocked` would deny
    a landed contribution."""
    fake = _closed_scene_gh(monkeypatch)
    fake.add_issue(9, labels=("ai-pr-opened",))
    fake.add_pr(592, head=FAKE_BRANCH, state="MERGED",
                merged_at="2026-09-13T00:00:00Z")
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    bind_run_id(FAKE_RUN_ID)
    external_url = "https://github.com/owner/repo/pull/592"
    with pytest.raises(pr_verification.ResumePrClosedError):
        resume_verification.verify_resumed_pr(
            _closed_scene(external=True, pr_url=external_url),
            make_resume_issue(),
            make_resume_config(tmp_path), "owner/repo",
        )
    # The triage Issue closes as delivered — never requeued, never
    # blocked.
    assert fake.issues[9]["labels"] == ["ai-pr-opened"]
    assert fake.issues[9]["state"] == "closed"
    assert len(fake.issues[9]["comments"]) == 1
    assert "closing" in fake.issues[9]["comments"][0]["body"]
    assert "triage Issue" in fake.issues[9]["comments"][0]["body"]


def test_verify_resumed_pr_scene_pr_closed_between_ticks_still_blocks(
    monkeypatch, tmp_path, caplog, bind_run_id,
):
    """Issue #494 + #788: an INTERNAL delivery whose PR was closed
    without a merge between ticks keeps its terminal contract —
    `ai-blocked` ALONE with the explicit reason (a human decides
    whether to reopen or start a fresh delivery)."""
    captured, reporting_fake = make_resume_failure_fake(monkeypatch)
    git_reads = {"branch": FAKE_BRANCH, "rev-parse": "head"}
    pr_reads = {
        "list": "[]",
        "view": json.dumps({"state": "CLOSED", "mergedAt": None}),
    }

    def fake_run(command, **kwargs):
        if command[0] == "git":
            return git_reads[command[1]]
        if command[1] == "pr":
            return pr_reads[command[2]]
        return reporting_fake(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    bind_run_id(FAKE_RUN_ID)
    caplog.set_level("INFO")
    with pytest.raises(runner.UnrecoverableDeliveryError):
        resume_verification.verify_resumed_pr(
            _closed_scene(external=False), make_resume_issue(),
            make_resume_config(tmp_path), "owner/repo",
        )
    assert captured["edits"] == [["ai-blocked"]]
    assert len(captured["comments"]) == 1
    assert "Orbi failed:" in captured["comments"][0][1]["body"]
    assert "scene_pr_state=CLOSED" in captured["comments"][0][1]["body"]
    assert "resume_pr_verification_failed" in caplog.text


def test_verify_resumed_pr_pr_repo_mismatch_stays_fix_needed(
    monkeypatch, tmp_path, caplog, bind_run_id,
):
    """Issue #89 + #50: the PR head repo is not the configured source
    repo -> the same fail-fast, but RECOVERABLE: `ai-fix-needed` (the
    next tick resumes the same PR), never `ai-blocked` (the pre-#82
    `pr_repo_mismatch` resume test, restored)."""
    captured, _ = make_resume_failure_fake(monkeypatch)

    def fake_verify_pr(*args, **kwargs):
        raise RuntimeError(
            "PR head repo is fork/repo, expected owner/repo; the resume "
            "must keep the PR of the configured source repo"
        )

    monkeypatch.setattr(pr_verification, "verify_pr", fake_verify_pr)
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    bind_run_id(FAKE_RUN_ID)
    caplog.set_level("INFO")
    with pytest.raises(RuntimeError, match="PR head repo is fork/repo"):
        resume_verification.verify_resumed_pr(
            make_resume_scene(), make_resume_issue(),
            make_resume_config(tmp_path), "owner/repo",
        )
    assert captured["edits"] == [["ai-fix-needed"]]
    body = captured["comments"][0][1]["body"]
    assert "Orbi needs a fix:" in body
    assert run_marker_body() in body
    assert "fork/repo" in body
    assert len(captured["pr_comments"]) == 1
    assert "resume_pr_verification_failed" in caplog.text


def test_verify_resumed_pr_recoverable_failure_keeps_fix_needed_label(
    monkeypatch, tmp_path, bind_run_id,
):
    """Issue #50: a RECOVERABLE resume failure while the Issue awaits
    the next review session (`ai-fix-needed`) keeps the `ai-fix-needed`
    label (the opened-PR state label is removed, the fix-needed label
    is the one the next tick scans for — Issue #82 routes both
    opened-PR states into the same resume)."""
    captured, _ = make_resume_failure_fake(
        monkeypatch, labels=["ai-fix-needed"],
    )

    def fake_verify_pr(*args, **kwargs):
        raise RuntimeError("expected exactly one open PR for the task branch")

    monkeypatch.setattr(pr_verification, "verify_pr", fake_verify_pr)
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    bind_run_id(FAKE_RUN_ID)
    issue = make_resume_issue()
    issue["labels"] = [{"name": "ai-fix-needed"}]
    with pytest.raises(RuntimeError, match="exactly one open PR"):
        resume_verification.verify_resumed_pr(
            make_resume_scene(), issue, make_resume_config(tmp_path), "owner/repo",
        )
    # The current label set already carries ai-fix-needed, so the change
    # is a no-op: no label write at all (Issue #2426).
    assert captured["edits"] == []


def test_verify_resumed_pr_reraises_when_failure_reporting_fails(
    monkeypatch, caplog, tmp_path, bind_run_id,
):
    """When the blocked transition itself cannot be reported, the
    original verification error is still re-raised (the tick still
    stops)."""

    def fake_verify_pr(*args, **kwargs):
        raise pr_verification.MissingFixesError("the original verification failure")

    monkeypatch.setattr(pr_verification, "verify_pr", fake_verify_pr)
    make_resume_failure_fake(monkeypatch)

    def broken_edit(*args, **kwargs):
        raise RuntimeError("github label write failed")

    monkeypatch.setattr(seam, "set_issue_labels", broken_edit)
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    bind_run_id(FAKE_RUN_ID)
    with caplog.at_level("ERROR"), pytest.raises(
        RuntimeError, match="the original verification failure",
    ) as excinfo:
        resume_verification.verify_resumed_pr(
            make_resume_scene(), make_resume_issue(),
            make_resume_config(tmp_path), "owner/repo",
        )
    assert type(excinfo.value) is pr_verification.MissingFixesError
    assert "failure reporting failed" in caplog.text


def test_verify_resumed_pr_without_bound_run_id_still_fix_needed(
    monkeypatch, tmp_path, caplog,
):
    """Issue #50: a RECOVERABLE resume verification failure with no
    bound run id (the caller must bind the scene's run id first; this
    is the defensive branch) still marks the Issue ai-fix-needed: the
    failure comment simply carries no run marker, and the milestone /
    progress scene are skipped (no run id to bind them to)."""
    captured, _ = make_resume_failure_fake(monkeypatch)

    def fake_verify_pr(*args, **kwargs):
        raise RuntimeError("the verification failure")

    monkeypatch.setattr(pr_verification, "verify_pr", fake_verify_pr)
    expected_resume_worktree(tmp_path).mkdir(parents=True)
    # The autouse fixture resets the run id to None; do not re-bind it.
    assert runner.current_run_id() is None
    caplog.set_level("INFO")
    with pytest.raises(RuntimeError, match="the verification failure"):
        resume_verification.verify_resumed_pr(
            make_resume_scene(), make_resume_issue(),
            make_resume_config(tmp_path), "owner/repo",
        )
    assert captured["edits"] == [["ai-fix-needed"]]
    body = captured["comments"][0][1]["body"]
    assert "Orbi needs a fix:" in body
    # No run id: no marker, no milestone, no fix-needed progress scene
    # — the only gh traffic is the label read of the leftover-label
    # check and the PR failure comment (no progress API at all).
    assert run_marker_body() not in body
    assert captured["api"] == []
    assert len(captured["pr_comments"]) == 1
    assert "resume_pr_verification_failed" in caplog.text


def run_marker_body() -> str:
    return f"<!-- orbi:run={FAKE_RUN_ID} -->"


# ------------------------------------------------- delivery-line markers (#825)

CREATING_RUN_ID = "0e4b1923"
RESUME_RUN_ID = "be3c1434"
FOREIGN_RUN_ID = "deadbeef"


def _resume_line_gh(monkeypatch, *, issue_comments, pr_body):
    """FakeGh wired for the resume-mode `verify_pr`: one open PR whose
    body is `pr_body`, the Issue comment history `issue_comments`, and
    the three local git reads the verification makes (branch, HEAD and
    the ancestor probe). Returns `(fake, run)` — the FakeGh state and
    the dispatch (the fake-coverage convention: the rejecting branch is
    exercisable)."""
    fake = FakeGh("owner/repo")
    fake.add_issue(9, labels=("ai-fix-needed",))
    for body in issue_comments:
        fake.comment(9, body)
    fake.add_pr(9, head=FAKE_BRANCH, body=pr_body, url=FAKE_PR_URL)

    def run(command, **kwargs):
        if command[0] == "git":
            if command[1] == "branch":
                return FAKE_BRANCH
            if command[1] == "rev-parse":
                return "head"
            if command[1] == "merge-base":
                return ""
            if command[1] == "cat-file":
                # The PR head is in the local object store (Issue #2261:
                # the probe only decides whether a fetch precedes the
                # head comparison).
                return subprocess.CompletedProcess(command, 0)
            raise AssertionError(command)
        return fake(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", run)
    return fake, run


def test_verify_pr_resume_accepts_a_marker_of_the_delivery_line(
        monkeypatch, tmp_path):
    """Issue #825 (defect 1, the root cause): the PR body is written
    ONCE, by the run that created the PR. A resume binds a NEW run id
    (one GitHub 502 is enough), so requiring the body to carry the
    CURRENT attempt's marker made every later tick of the line fail
    with `resume_pr_verification_failed` forever — the orbi-cloud#360
    scene (82 identical failures). The resume path accepts ANY run
    marker of the delivery line: the marker set is read from the
    Issue's TRUSTED comment history when the current marker misses."""
    _resume_line_gh(
        monkeypatch,
        issue_comments=[
            (
                f"<!-- orbi:run={CREATING_RUN_ID} -->\n"
                f"Orbi opened PR: {FAKE_PR_URL}"
            ),
        ],
        pr_body=(
            f"<!-- orbi:run={CREATING_RUN_ID} -->\n\n"
            "Fixes #9\n\nPlan"
        ),
    )
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    url = pr_verification.verify_pr(
        RunContext(run_id=RESUME_RUN_ID, issue=9, branch=FAKE_BRANCH,
               worktree=worktree, source_repo="owner/repo"),
        "main", repo_dir=tmp_path, pr_repo="owner/repo",
        expected_url=FAKE_PR_URL, require_latest_base=False,
    )
    assert url == FAKE_PR_URL


def test_verify_resumed_pr_resume_under_a_new_run_id_continues(
        monkeypatch, tmp_path, bind_run_id):
    """Issue #825: the full user path — a delivery line whose scene
    carries the NEW run id (the re-delivery wrote a new opened-PR scene
    for the SAME PR) resumes successfully: the PR body carries the
    creating run's marker, the trusted comments carry both, and the
    review continues instead of dead-looping."""
    fake = FakeGh("owner/repo")
    fake.add_issue(9, labels=("ai-fix-needed",))
    fake.comment(
        9,
        f"<!-- orbi:run={CREATING_RUN_ID} -->\n"
        f"Orbi opened PR: {FAKE_PR_URL} (base_branch=main "
        f"base_sha=abc123def456 run_id={CREATING_RUN_ID})",
    )
    fake.comment(
        9,
        f"<!-- orbi:run={RESUME_RUN_ID} -->\n"
        f"Orbi opened PR: {FAKE_PR_URL} (base_branch=main "
        f"base_sha=abc123def456 run_id={RESUME_RUN_ID})",
    )
    fake.add_pr(
        9, head=FAKE_BRANCH,
        body=(
            f"<!-- orbi:run={CREATING_RUN_ID} -->\n\n"
            "Fixes #9\n\nPlan"
        ),
        url=FAKE_PR_URL,
    )

    def run(command, **kwargs):
        if command[0] == "git":
            if command[1] == "branch":
                return FAKE_BRANCH
            if command[1] == "rev-parse":
                return "head"
            if command[1] == "merge-base":
                return ""
            if command[1] == "cat-file":
                # The PR head is in the local object store (Issue #2261:
                # the probe only decides whether a fetch precedes the
                # head comparison).
                return subprocess.CompletedProcess(command, 0)
            raise AssertionError(command)
        return fake(command, **kwargs)

    # The rejecting branch of the dispatch is reachable (the
    # fake-coverage convention).
    with pytest.raises(AssertionError):
        run(["git", "status"])
    monkeypatch.setattr(seam, "run_command", run)
    edits = []
    monkeypatch.setattr(seam, "edit_issue",
                        lambda *args, **kwargs: edits.append((args, kwargs)))
    # The worktree is derived from the SCENE's (new) run id.
    runner.worktree_path(
        tmp_path, "owner/repo", 9, RESUME_RUN_ID,
    ).mkdir(parents=True)
    scene = make_resume_scene(run_id=RESUME_RUN_ID)
    bind_run_id(RESUME_RUN_ID)
    url = resume_verification.verify_resumed_pr(
        scene, make_resume_issue(), make_resume_config(tmp_path),
        "owner/repo",
    )
    assert url == FAKE_PR_URL
    # Issue #2357: the verification writes no label.
    assert edits == []


def test_verify_pr_resume_still_rejects_a_foreign_line_marker(
        monkeypatch, tmp_path):
    """Issue #825 security regression (#45/#89): a PR body carrying
    ONLY another delivery line's marker stays rejected — acceptance of
    the creating run's marker never widens to markers the Issue's
    trusted history does not know."""
    _resume_line_gh(
        monkeypatch,
        issue_comments=[
            (
                f"<!-- orbi:run={CREATING_RUN_ID} -->\n"
                f"Orbi opened PR: {FAKE_PR_URL}"
            ),
        ],
        pr_body=(
            f"<!-- orbi:run={FOREIGN_RUN_ID} -->\n\n"
            "Fixes #9\n\nPlan"
        ),
    )
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    with pytest.raises(RuntimeError, match="stable run marker"):
        pr_verification.verify_pr(
            RunContext(run_id=RESUME_RUN_ID, issue=9, branch=FAKE_BRANCH,
                   worktree=worktree, source_repo="owner/repo"),
            "main", repo_dir=tmp_path, pr_repo="owner/repo",
            expected_url=FAKE_PR_URL, require_latest_base=False,
        )


def test_verify_pr_resume_ignores_public_comment_markers(
        monkeypatch, tmp_path):
    """Issue #825 security regression (#45/#89): the line marker set is
    built from TRUSTED comments only — a public comment claiming a run
    marker (with a PR body prepared to match it) must not steer the
    resume into an unverified PR."""
    fake, run = _resume_line_gh(
        monkeypatch,
        issue_comments=[
            (
                f"<!-- orbi:run={CREATING_RUN_ID} -->\n"
                f"Orbi opened PR: {FAKE_PR_URL}"
            ),
        ],
        pr_body=(
            f"<!-- orbi:run={FOREIGN_RUN_ID} -->\n\n"
            "Fixes #9\n\nPlan"
        ),
    )
    # The rejecting branch of the dispatch is reachable (the
    # fake-coverage convention).
    with pytest.raises(AssertionError):
        run(["git", "status"])
    fake.issues[9]["comments"].append({
        "author": {"login": "stranger"},
        "authorAssociation": "NONE",
        "createdAt": "2026-09-13T00:00:00Z",
        "body": f"<!-- orbi:run={FOREIGN_RUN_ID} --> resume here please",
    })
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    with pytest.raises(RuntimeError, match="stable run marker"):
        pr_verification.verify_pr(
            RunContext(run_id=RESUME_RUN_ID, issue=9, branch=FAKE_BRANCH,
                   worktree=worktree, source_repo="owner/repo"),
            "main", repo_dir=tmp_path, pr_repo="owner/repo",
            expected_url=FAKE_PR_URL, require_latest_base=False,
        )


CREATING_RUN_ID = "675f38a0"
RECLAIM_RUN_ID = "f70987dd"


def _deliver_scene_gh(monkeypatch):
    """FakeGh at the ONE subprocess seam, beside the two local git reads
    the deliver-path verification makes. The git dispatch indexes single
    argv elements — no argv-shape asserts (Issue #789)."""
    fake = FakeGh("owner/repo")
    git_reads = {"branch": FAKE_BRANCH, "rev-parse": "head"}

    def run(command, **kwargs):
        if command[0] == "git":
            return git_reads[command[1]]
        return fake(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", run)
    return fake


def _deliver_verify(worktree, tmp_path):
    """The REAL deliver-path call (runner.py `deliver_pr`'s closeout).

    `deliver_pr` passes neither `pr_repo` nor `expected_url`, so the
    marker source cannot depend on `pr_repo` — the repo the delivery
    already knows is its own source repo. A test that hands `pr_repo`
    in verifies a call shape production never makes (Issue #1300).
    """
    return pr_verification.verify_pr(
        RunContext(run_id=RECLAIM_RUN_ID, issue=9, branch=FAKE_BRANCH,
                   worktree=worktree, source_repo="owner/repo"),
        "main", repo_dir=tmp_path, require_latest_base=False,
    )


def test_deliver_path_accepts_the_creating_runs_marker_on_an_existing_pr(
    monkeypatch, tmp_path,
):
    """Issue #1300: a re-claim must not reject the PR it already owns.

    The deliver path creates a PR only when none is open, but verifies
    UNCONDITIONALLY. When an earlier run of the SAME Issue already opened the
    PR, its body carries the CREATING run's marker while the current run has a
    new id, so the strict current-attempt check rejected a healthy delivery and
    the Issue fell to `ai-blocked`. Production #914: the PR body carried
    `orbi:run=675f38a0` while the re-claim ran as `f70987dd`.

    The delivery line's identity is the SET of run ids the Issue's trusted
    comments carry (Issue #825) — the same source the resume path already
    consults.
    """
    fake = _deliver_scene_gh(monkeypatch)
    fake.add_issue(9, labels=("ai-ready",))
    fake.add_pr(9, head=FAKE_BRANCH, oid="head", body=(
        f"{runner.run_marker(CREATING_RUN_ID)}\n\nFixes #9\n"
    ))
    fake.comment(9, f"Orbi opened PR: {runner.run_marker(CREATING_RUN_ID)}")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    assert _deliver_verify(worktree, tmp_path) == FAKE_PR_URL


def test_deliver_path_still_rejects_a_marker_no_trusted_comment_knows(
    monkeypatch, tmp_path,
):
    """Issue #1300: widening to the delivery line must not accept ANY PR.

    A body whose marker belongs to no run of this Issue's trusted history is
    still a foreign PR — otherwise the check would degrade into "any
    marker-shaped string passes".
    """
    fake = _deliver_scene_gh(monkeypatch)
    fake.add_issue(9, labels=("ai-ready",))
    fake.add_pr(9, head=FAKE_BRANCH, oid="head", body=(
        f"{runner.run_marker('deadbeef')}\n\nFixes #9\n"
    ))
    fake.comment(9, f"Orbi opened PR: {runner.run_marker(CREATING_RUN_ID)}")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    with pytest.raises(RuntimeError, match="missing the stable run marker"):
        _deliver_verify(worktree, tmp_path)


def test_deliver_path_rejects_a_marker_only_an_untrusted_comment_carries(
    monkeypatch, tmp_path,
):
    """Issue #1300: the #45/#89 posture holds — a copied marker in a public
    comment widens nothing, on the deliver path too."""
    fake = _deliver_scene_gh(monkeypatch)
    fake.add_issue(9, labels=("ai-ready",))
    fake.add_pr(9, head=FAKE_BRANCH, oid="head", body=(
        f"{runner.run_marker('deadbeef')}\n\nFixes #9\n"
    ))
    fake.comment(9, f"Orbi opened PR: {runner.run_marker('deadbeef')}",
                 login="drive-by", association="NONE")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    with pytest.raises(RuntimeError, match="missing the stable run marker"):
        _deliver_verify(worktree, tmp_path)


def test_deliver_closeout_continues_on_the_creating_runs_existing_pr(
    monkeypatch, tmp_path,
):
    """Issue #1300, the real user path: the `deliver_pr` closeout finds
    the open PR an EARLIER run of this Issue created, skips creation and
    returns the verified URL — the delivery continues to review instead
    of stopping at `ai-blocked` with
    "PR body is missing the stable run marker ...".

    The closeout is driven for real (one FakeGh at the subprocess seam
    plus the local git reads it makes); only `verify_pr`'s own call
    shape is what production uses — no `pr_repo`, no `expected_url`.
    """
    fake = FakeGh("owner/repo")
    fake.add_issue(9, labels=("ai-ready",), state="open")
    fake.add_pr(9, head=FAKE_BRANCH, oid="head", body=(
        f"{runner.run_marker(CREATING_RUN_ID)}\n\nFixes #9\n"
    ))
    fake.comment(9, f"Orbi opened PR: {runner.run_marker(CREATING_RUN_ID)}")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    git_reads = {
        "status": "", "rev-parse": "head", "fetch": "",
        "merge-base": "", "push": "", "branch": FAKE_BRANCH,
        # Issue #898: the pushed head is resolved with ls-remote.
        "ls-remote": f"head\trefs/heads/{FAKE_BRANCH}\n",
    }

    def run(command, **kwargs):
        if command[0] == "git":
            # Issue #1581: the commit-boundary tree probes get their own
            # ref back, so the delivered tree differs from the base tree.
            if command[1] == "rev-parse" and command[2].endswith("^{tree}"):
                return command[2]
            return git_reads[command[1]]
        return fake(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", run)
    ctx = RunContext(run_id=RECLAIM_RUN_ID, issue=9, branch=FAKE_BRANCH,
                     worktree=worktree, source_repo="owner/repo")
    assert runner.deliver_pr(
        ctx, "main", "c0000", issue_title="t", repo_dir=tmp_path, language_code="en",
    ) == FAKE_PR_URL
