"""Unit tests for the auto review/fix/merge orchestration (Issues #34, #82).

The Runner (not Pi) closes the delivery loop: after the implementer opens a PR
it freezes the exact PR base/head SHA, runs one independent review session
that fixes Blocker/Major findings IN THE SAME SESSION (Issue #82: no
cold-start fixer, no third review), re-freezes the head after a clean
verdict (the reviewer may have pushed a fix), re-checks the merge gate
against the latest origin/main, and merges via `gh pr merge
--match-head-commit`. Pi never pushes main.
"""
from orbi import config as config_domain
import fcntl
import inspect
import json
import logging
import os
import re
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
import dataclasses

import orbi.checks as checks
import orbi.failure_report as failure_report
import orbi.journal as journal
import orbi.runner as runner
import orbi.merge_exec as merge_exec
import orbi.review_merge as review_merge
import orbi.review_wait as review_wait
import orbi.run_state as run_state
import orbi.gitops as gitops
import orbi.pi_session as pi_session
from orbi import gh_rate_limit, progress, scene
from tests.fakes.gitops import remote_head_answer
from tests.fakes import policy_wait
from tests.test_progress_wiring import make_fake_gh
from tests.fakes.progress import (
    patched_comment_bodies, progress_comment_body,
)
from tests.test_git_merge_smoke import git
from seam import seam
from orbi.delivery_scene import RunContext
from conftest import rendered_prompt


@pytest.fixture(autouse=True)
def _current_delivery_labels(monkeypatch):
    """Provide the live label read used by review transitions."""
    monkeypatch.setattr(seam, "issue_labels", lambda *a, **k: ["ai-pr-opened"],
    )
    # Issue #1806: these scenarios' trusted comments are written by a
    # repository maintainer (`maintainer`); a non-writer names an
    # outsider. The read is answered here so each inline `gh` fake keeps
    # modelling only the command it exists for.
    monkeypatch.setattr(
        seam, "repository_permission",
        lambda login, *, repo: (
            "none" if login in {"drive-by", "stranger", "outsider", "reader"}
            else "admin"
        ),
    )
    monkeypatch.setattr(
        seam, "authenticated_github_login", lambda: "orbi-bot[bot]",
    )


# ---------------------------------------------------------------------------
# review round comment formatting
# ---------------------------------------------------------------------------

def test_review_round_comment_body_renders_findings_and_shortens_sha():
    marker = "<!-- orbi:run=abc12345 -->"
    full_sha = "809534c9a4d39802b16cc0c66bb440e8cc1270a6"
    body = review_merge.review_round_comment_body(
        marker, 2, 477, 0, 1,
        [{"level": "Major", "location": "PR round comments",
          "note": "same failure", "fix": f"absorb {full_sha}"}],
        "<!-- orbi:scene:v1 {} -->", language_code="en", repo="owner/repo",
    )
    # The canonical kind marker sits right after the run marker; the
    # readable review-round line follows it (Issue #1659).
    assert body.splitlines()[1] == "<!-- orbi:comment=review-round -->"
    assert body.splitlines()[2].startswith("Orbi review round ")
    assert "### Findings" in body
    assert "**Level:** Major" in body
    assert full_sha not in body
    assert full_sha[:10] in body
    assert "json.dumps" not in body


def _round_scene_block(round_no, pr_number=477, run_id="abc12345"):
    """A valid review-round scene block for the canonical identity."""
    return scene.render(scene.Scene(
        run_id=run_id, base_branch="main", base_sha="abc123",
        pr_url=f"https://github.com/owner/repo/pull/{pr_number}",
        review_round=round_no,
    ))


def test_review_round_comment_body_marks_identical_previous_findings():
    marker = "<!-- orbi:run=abc12345 -->"
    finding = {"level": "Major", "location": "comments",
               "note": "repeat", "fix": "repair"}
    first = review_merge.review_round_comment_body(
        marker, 1, 477, 0, 1, [finding], _round_scene_block(1), language_code="en", repo="owner/repo",
    )
    second = review_merge.review_round_comment_body(
        marker, 2, 477, 0, 1, [finding], _round_scene_block(2),
        previous_comments=[{"author": {"login": "maintainer"},
                            "body": first}],
        language_code="en", repo="owner/repo",
    )
    assert "Findings are the same as round 1." in second
    trusted = {"author": {"login": "maintainer"}}
    assert failure_report.review_rounds_so_far(
        [{**trusted, "body": first}, {**trusted, "body": second}],
        pr_number=477, repo="owner/repo",
    ) == 2
    # A REVIEW FAILURE that reuses the previous scene is not a round
    # record, even though it carries a scene and the review-round prose.
    gate_failure = review_merge.review_round_comment_body(
        marker, 2, 477, 0, 0, [], _round_scene_block(1),
        heading="Orbi base advance retry 2 for PR #477:",
        kind="failure", language_code="en", repo="owner/repo",
    )
    assert gate_failure.splitlines()[1] == "<!-- orbi:comment=failure -->"
    assert failure_report.review_rounds_so_far(
        [{**trusted, "body": gate_failure}], pr_number=477, repo="owner/repo",
    ) == 0


def test_review_round_comment_body_ignores_untrusted_or_nonmatching_comments():
    marker = "<!-- orbi:run=abc12345 -->"
    finding = {"level": "Major", "location": "comments",
               "note": "repeat", "fix": "repair"}
    body = review_merge.review_round_comment_body(
        marker, 2, 477, 0, 1, [finding], "scene",
        previous_comments=[
            {"authorAssociation": "NONE", "body": "quoted"},
            {"authorAssociation": "MEMBER", "body": "unrelated"},
        ], language_code="en", repo="owner/repo",
    )
    assert "Findings are the same" not in body


def test_review_round_comment_body_separates_gate_messages():
    body = review_merge.review_round_comment_body(
        "<!-- orbi:run=abc12345 -->", 3, 477, 0, 0, [], "scene",
        messages=["merge gate blocked: behind", "reruns the full test suite",
                  "Absorb contract violated: reason"], language_code="en", repo="owner/repo",
    )
    assert "behind\n\nreruns" in body
    assert "suite\n\nAbsorb" in body


def test_review_round_comment_body_golden_bytes_issue_and_pr():
    """The round comment's bytes are frozen (Issue #1263 acceptance).

    The exact same body is posted to the Issue and to the PR, and the
    canonical kind, the round counter and the resumable scene are read
    back from it. Issue #1659 inserted the kind line right after the run
    marker; everything else is unchanged.
    """
    marker = "<!-- orbi:run=abc12345 -->"
    scene_block = "<!-- orbi:scene:v1 fixed -->"
    findings = [{"level": "Blocker", "location": "merge gate",
                 "note": "base behind", "fix": "absorb origin/main"}]
    assert review_merge.review_round_comment_body(
        marker, 2, 477, 1, 1, findings, scene_block,
        messages=["merge gate blocked: behind"], language_code="en", repo="owner/repo",
    ) == (
        "<!-- orbi:run=abc12345 -->\n"
        "<!-- orbi:comment=review-round -->\n"
        "Orbi review round 2 for PR #477: 1 blocker(s), 1 major(s).\n"
        "\n"
        "merge gate blocked: behind\n"
        "\n"
        "### Findings\n"
        "\n"
        "- **Level:** Blocker\n"
        "  **Location:** merge gate\n"
        "  **Note:** base behind\n"
        "  **Fix:** absorb origin/main\n"
        "<!-- orbi:scene:v1 fixed -->"
    )
    # A gate failure that reuses the previous scene is kinded `failure`,
    # not `review-round` (Issue #1659).
    assert review_merge.review_round_comment_body(
        marker, 3, 477, 0, 0, [], scene_block,
        messages=["merge gate blocked: behind"],
        heading="Orbi base advance retry 3 for PR #477:",
        kind="failure", language_code="en", repo="owner/repo",
    ) == (
        "<!-- orbi:run=abc12345 -->\n"
        "<!-- orbi:comment=failure -->\n"
        "Orbi base advance retry 3 for PR #477:\n"
        "\n"
        "merge gate blocked: behind\n"
        "<!-- orbi:scene:v1 fixed -->"
    )


# ---------------------------------------------------------------------------
# single open PR query contract (Issue #291)
# ---------------------------------------------------------------------------

UNIFIED_PR_LIST_COMMAND = [
    "gh", "pr", "list", "--state", "open", "--head",
    "orbi/owner-repo-issue-4",
    "--json", (
        "number,url,baseRefName,baseRefOid,"
        "headRefName,headRefOid,headRepository,headRepositoryOwner,"
        "isCrossRepository,body"
    ),
    "--limit", "100",
]


def test_query_open_prs_owns_the_shared_query_contract(monkeypatch, tmp_path):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return json.dumps([{"number": 4, "url": "u4"}])

    monkeypatch.setattr(seam, "run_command", fake_run)
    prs = run_state._query_open_prs(tmp_path, "orbi/owner-repo-issue-4")
    assert prs == [{"number": 4, "url": "u4"}]
    assert calls == [UNIFIED_PR_LIST_COMMAND]


def test_query_open_prs_ignores_cross_repository_prs(monkeypatch, tmp_path):
    foreign = {"number": 6, "url": "https://example.test/foreign/6",
               "isCrossRepository": True}
    local = {"number": 4, "url": "https://example.test/local/4",
             "isCrossRepository": False}
    monkeypatch.setattr(seam, "run_command", lambda *a, **k:
                        json.dumps([foreign, local]))
    assert run_state._query_open_prs(tmp_path, "orbi/owner-repo-issue-4") == [local]


def test_query_open_prs_rejects_non_array_payload(monkeypatch, tmp_path):
    """The shape check is the shared PR-listing rule (Issue #2394): one
    broken payload raises the same error for every caller."""
    monkeypatch.setattr(seam, "run_command", lambda *a, **k: "{}")
    with pytest.raises(ValueError, match="non-array payload"):
        run_state._query_open_prs(tmp_path, "orbi/owner-repo-issue-4")


def test_single_open_pr_returns_the_raw_pr_dict(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "run_command", lambda *a, **k: _pr_json(),
    )
    pr = run_state._single_open_pr(
        tmp_path, "orbi/owner-repo-issue-4", "main", scene="freeze_pr",
    )
    assert pr["number"] == 4
    assert pr["baseRefName"] == "main"


def test_single_open_pr_names_the_scene_when_no_pr_is_open(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(seam, "run_command", lambda *a, **k: "[]")
    with pytest.raises(
        RuntimeError, match="freeze_pr: no open PR for the task branch",
    ):
        run_state._single_open_pr(
            tmp_path, "orbi/owner-repo-issue-4", "main", scene="freeze_pr",
        )


def test_single_open_pr_names_the_scene_when_multiple_are_open(
    monkeypatch, tmp_path,
):
    two = json.dumps([
        {"number": 4, "url": "u4", "baseRefName": "main",
         "baseRefOid": "b1", "headRefName": "h", "headRefOid": "h1"},
        {"number": 5, "url": "u5", "baseRefName": "main",
         "baseRefOid": "b1", "headRefName": "h", "headRefOid": "h2"},
    ])
    monkeypatch.setattr(seam, "run_command", lambda *a, **k: two)
    with pytest.raises(
        RuntimeError,
        match="verify_pr: multiple open PRs for the task branch",
    ):
        run_state._single_open_pr(
            tmp_path, "orbi/owner-repo-issue-4", "main", scene="verify_pr",
        )


def test_single_open_pr_rejects_wrong_base_and_names_the_scene_in_the_log(
    monkeypatch, tmp_path, caplog,
):
    monkeypatch.setattr(seam, "run_command",
        lambda *a, **k: _pr_json(base="develop"),
    )
    with caplog.at_level("ERROR"), pytest.raises(
        RuntimeError, match="freeze_pr: PR base is develop, expected main",
    ):
        run_state._single_open_pr(
            tmp_path, "orbi/owner-repo-issue-4", "main", scene="freeze_pr",
        )
    assert (
        "pr_base_mismatch scene=freeze_pr expected=main actual=develop"
        in caplog.text
    )


# ---------------------------------------------------------------------------
# freeze_pr
# ---------------------------------------------------------------------------

def _pr_json(number=4, base="main", base_oid="b1", head="h1"):
    return json.dumps([{
        "number": number,
        "url": f"https://github.com/owner/repo/pull/{number}",
        "baseRefName": base,
        "baseRefOid": base_oid,
        "headRefName": "orbi/owner-repo-issue-4",
        "headRefOid": head,
    }])


def test_freeze_pr_returns_frozen_base_and_head(monkeypatch, tmp_path):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return _pr_json()

    monkeypatch.setattr(seam, "run_command", fake_run)
    pr = review_merge.freeze_pr(
        tmp_path, "orbi/owner-repo-issue-4", "main",
    )
    assert pr["number"] == 4
    assert pr["base_ref"] == "main"
    assert pr["base_oid"] == "b1"
    assert pr["head_oid"] == "h1"
    assert pr["url"].endswith("/pull/4")
    # Issue #291: freeze_pr issues the ONE shared PR query contract.
    assert calls == [UNIFIED_PR_LIST_COMMAND]


def test_freeze_external_pr_uses_its_marker_number(monkeypatch, tmp_path):
    """Fork takeovers are frozen by PR number, never by branch lookup."""
    calls = []
    payload = {
        "number": 592,
        "url": "https://github.com/owner/repo/pull/592",
        "state": "OPEN",
        "baseRefName": "main",
        "baseRefOid": "b1",
        "headRefName": "fix/outer",
        "headRefOid": "h1",
        "headRepository": {"name": "repo-fork"},
        "headRepositoryOwner": {"login": "contributor"},
        "body": "external contribution",
    }

    def fake_run(command, **kwargs):
        calls.append(command)
        return json.dumps(payload)

    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(ValueError, match="requires source_repo"):
        review_merge.freeze_pr(
            tmp_path, "fix/outer", "main", external_pr_url=payload["url"],
        )
    pr = review_merge.freeze_pr(
        tmp_path, "fix/outer", "main",
        external_pr_url=payload["url"], source_repo="owner/repo",
    )
    assert pr["number"] == 592
    assert calls == [[
        "gh", "pr", "view", "592", "--repo", "owner/repo", "--json",
        (
            "number,url,state,baseRefName,baseRefOid,headRefName,"
            "headRefOid,headRepository,headRepositoryOwner,body"
        ),
    ]]
    payload["state"] = "CLOSED"
    with pytest.raises(RuntimeError, match="no open PR"):
        review_merge.freeze_pr(
            tmp_path, "fix/outer", "main",
            external_pr_url=payload["url"], source_repo="owner/repo",
        )


def test_freeze_pr_rejects_wrong_base(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: _pr_json(base="develop"),
    )
    with pytest.raises(RuntimeError, match="PR base is develop, expected main"):
        review_merge.freeze_pr(tmp_path, "orbi/owner-repo-issue-4", "main")


def test_freeze_pr_rejects_no_open_pr(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: "[]")
    with pytest.raises(RuntimeError, match="exactly one open PR"):
        review_merge.freeze_pr(tmp_path, "orbi/owner-repo-issue-4", "main")


def test_freeze_pr_rejects_multiple_open_prs(monkeypatch, tmp_path):
    two = json.dumps([
        {"number": 4, "url": "u4", "baseRefName": "main",
         "baseRefOid": "b1", "headRefName": "h", "headRefOid": "h1"},
        {"number": 5, "url": "u5", "baseRefName": "main",
         "baseRefOid": "b1", "headRefName": "h", "headRefOid": "h2"},
    ])
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: two)
    with pytest.raises(RuntimeError, match="exactly one open PR"):
        review_merge.freeze_pr(tmp_path, "orbi/owner-repo-issue-4", "main")


# ---------------------------------------------------------------------------
# run_review command construction (streamed, role=review)
# ---------------------------------------------------------------------------

def _review_config(tmp_path, prompt_name="prompt_review.md"):
    prompt = tmp_path / prompt_name
    prompt.write_text("REVIEW PROMPT {{PR_NUMBER}} {{BASE_SHA}} {{HEAD_SHA}}",
                      encoding="utf-8")
    return config_domain.RunnerConfig(prompt_review=prompt, repo_dir=tmp_path, source_repos=("owner/repo",), workspace_root=tmp_path, context_files=(), skills=(tmp_path / "code-review.md",), base_branch="main", base_sha="b1", run_id="run1")


def test_run_review_launches_independent_readonly_pi_session(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(
        pi_session, "stream_pi",
        lambda command, **kwargs: calls.append((command, kwargs)) or "done",
    )
    pr = {"number": 4, "url": "u", "base_ref": "main", "base_oid": "b1",
          "head_ref": "h", "head_oid": "h1"}
    out = pi_session.run_review(RunContext(run_id=_review_config(tmp_path).run_id, issue=4, branch="orbi/owner-repo-issue-4", worktree=tmp_path, source_repo="owner/repo"), pr, _review_config(tmp_path), 1)
    assert out.output == "done"
    command, kwargs = calls[0]
    # Review skill, shared flat session dir (so the same live activity
    # pipeline can follow the new JSONL), redacted log.
    assert command[0] == "pi"
    assert "--skill" in command
    assert str(tmp_path / "code-review.md") in command
    session_dir = command[command.index("--session-dir") + 1]
    assert session_dir == str(tmp_path / ".pi-session")
    # Reviewer system prompt carries the frozen PR number and base/head SHA.
    system_prompt = rendered_prompt(command)
    assert " 4 " in system_prompt
    assert "b1" in system_prompt
    assert "h1" in system_prompt
    # The review streams through the same pipeline as implement/fix with
    # its own role (Issue #41: one run, many roles).
    assert kwargs["cwd"] == tmp_path
    assert kwargs["role"] == runner.ROLE_REVIEW
    assert kwargs["ctx"].run_id == "run1"
    assert kwargs["ctx"].issue == 4
    assert kwargs["ctx"].branch == "orbi/owner-repo-issue-4"
    assert kwargs["ctx"].source_repo == "owner/repo"
    assert kwargs["log_command"][-2:] == [
        "<redacted>", "<review-context-redacted>",
    ]


def test_run_review_hands_an_oversized_prompt_to_pi_as_a_file(
    monkeypatch, tmp_path,
):
    """Issue #1634: a long-lived Issue's rendered review prompt (template
    + Issue body + the {{ISSUE_COMMENTS}} block) passes Linux's
    MAX_ARG_STRLEN, and the spawn then fails with
    `OSError: [Errno 7] Argument list too long` before Pi starts. The
    argv the Pi subprocess receives must carry a path, never the text."""
    prompt_path = tmp_path / "prompt_review.md"
    prompt_path.write_text(
        "REVIEW {{ISSUE_BODY}} {{ISSUE_COMMENTS}}", encoding="utf-8",
    )
    oversized_comment = "C" * 140_000
    monkeypatch.setitem(
        pi_session.__dict__, "issue_view",
        lambda number, fields, *, repo: {"body": "Issue body"},
    )
    monkeypatch.setattr(seam, "issue_comments", lambda number, *, repo: [
        {"author": {"login": "orbi-build[bot]"},
         "authorAssociation": "OWNER",
         "createdAt": "2026-10-12T12:31:13Z", "body": oversized_comment},
    ])
    monkeypatch.setattr(seam, "pr_comments", lambda number, *, repo: [])
    monkeypatch.setattr(seam, "pr_reviews", lambda number, *, repo: [])
    monkeypatch.setattr(seam, "pr_review_comments", lambda number, *, repo: [])
    calls = []
    monkeypatch.setitem(
        pi_session.__dict__, "stream_pi",
        lambda command, **kwargs: calls.append(command) or "ok",
    )
    config = config_domain.RunnerConfig(
        prompt_review=prompt_path, repo_dir=tmp_path / "checkout",
        source_repos=("owner/repo",), base_branch="main", run_id="a1b2c3d4",
        skills=(),
    )
    ctx = RunContext(run_id=config.run_id, issue=4, branch="branch",
                     worktree=tmp_path, source_repo="owner/repo")
    pr = {"number": 9, "url": "https://x/pull/9", "base_oid": "b1",
          "head_oid": "h1", "head_ref": "h"}
    pi_session.run_review(ctx, pr, config, 1)
    command = calls[0]
    # No argv element reaches the kernel's per-string limit (on the
    # unfixed argv this assertion IS the red failure: the 140 KB comment
    # sits in the --system-prompt element).
    assert max(len(item.encode("utf-8")) for item in command) < 131072
    # The scene is real: the rendered prompt is over the argv limit, so
    # this test cannot pass on a trivially small prompt.
    prompt_file = Path(command[command.index("--system-prompt") + 1])
    rendered = prompt_file.read_text(encoding="utf-8")
    assert len(rendered.encode("utf-8")) >= 131072
    assert oversized_comment in rendered


# ---------------------------------------------------------------------------
# merge gate
# ---------------------------------------------------------------------------


def test_assess_base_freshness_has_one_typed_three_state_contract(monkeypatch,
                                                                  tmp_path):
    outcomes = iter([True, False, False])
    monkeypatch.setattr(seam, "is_ancestor", lambda *args, **kwargs: next(outcomes))

    assert run_state.assess_base_freshness(tmp_path, "main") is run_state.BaseFreshness.FRESH
    assert run_state.assess_base_freshness(
        tmp_path, "main", mergeable="MERGEABLE",
    ) is run_state.BaseFreshness.ABSORBABLE
    assert run_state.assess_base_freshness(
        tmp_path, "main", mergeable="DIRTY",
    ) is run_state.BaseFreshness.CONFLICTED


def test_assess_base_freshness_moved_reviewed_head_is_conflicted(
        monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "is_ancestor", lambda *args, **kwargs: True)
    assert run_state.assess_base_freshness(
        tmp_path, "main", head="new", reviewed_head="reviewed",
    ) is run_state.BaseFreshness.CONFLICTED


def _merge_gate_fake(pr_state="MERGEABLE", head_oid="h1",
                     check_runs=None, base_check_runs=None):
    def fake_run(command, **kwargs):
        if command[0] == "gh" and command[1] == "pr" and "view" in command:
            return json.dumps({
                "number": 4, "url": "u", "state": "OPEN",
                "mergeable": pr_state, "headRefOid": head_oid,
                "statusCheckRollup": ([{
                    "name": "tests", "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                }] if check_runs is None else check_runs),
                "mergedAt": None, "mergeCommit": None,
            })
        if (command[0] == "gh" and command[1] == "api"
                and command[2].endswith("/comments")):
            # The ONE paginated Issue-comment read (Issue #2406).
            return json.dumps([[]])
        if command[:2] == ["gh", "api"] and "check-runs" in command[2]:
            # Issue #1993: the reader paginates, so gh answers the
            # `--paginate --slurp` shape — one array of page objects
            # `{total_count, check_runs}`.
            runs = [] if base_check_runs is None else base_check_runs
            return json.dumps([{"total_count": len(runs), "check_runs": runs}])
        if command[0] == "gh" and command[1] == "issue" and "view" in command:
            # Issue #2221: the gate also reads the ticket's answers, so the
            # fake answers a ticket that carries none.
            return json.dumps({"comments": [], "labels": []})
        return ""
    return fake_run


def test_merge_gate_fake_answers_the_one_comment_read():
    """The gate's fake answers the paginated Issue-comment read too."""
    assert json.loads(_merge_gate_fake()([
        "gh", "api", "repos/o/r/issues/4/comments",
    ])) == [[]]


def test_merge_gate_rejects_failed_github_ci(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "run_command",
        _merge_gate_fake(check_runs=[{
            "name": "tests", "status": "COMPLETED", "conclusion": "FAILURE",
        }]),
    )
    # Issue #906: the recoverable CI failure is identified by TYPE
    # (GateCIFailure), never by matching text inside the message.
    with pytest.raises(runner.GateCIFailure,
                       match="delivery gate: CI check 'tests'"):
        merge_exec.merge_gate(tmp_path, {"number": 4, "url": "u",
                                     "base_ref": "main", "base_oid": "b1",
                                     "head_ref": "h", "head_oid": "h1"},
                          "main", repo_dir=tmp_path, source_repo="owner/repo", language_code="en")


def test_merge_gate_rejects_preexisting_failed_ci_as_unrecoverable(
        monkeypatch, tmp_path):
    def fake_run(command, **kwargs):
        if command[0] == "gh" and command[1] == "pr" and "view" in command:
            return json.dumps({
                "state": "OPEN", "mergeable": "MERGEABLE", "headRefOid": "h1",
                "statusCheckRollup": [{
                    "name": "tests", "status": "COMPLETED",
                    "conclusion": "FAILURE",
                }],
            })
        if command[:2] == ["gh", "api"] and "check-runs" in command[2]:
            return json.dumps([{"total_count": 1, "check_runs": [{
                "name": "tests", "status": "completed",
                "conclusion": "failure",
            }]}])
        if command[:3] == ["gh", "issue", "list"]:
            return json.dumps([{"title": "CI failure on branch main",
                                "url": "https://github.com/o/r/issues/402"}])
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(failure_report.PreExistingCIFailure, match="main is already red"):
        merge_exec.merge_gate(
            tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                       "base_oid": "b1", "head_ref": "h", "head_oid": "h1"},
            "main", repo_dir=tmp_path, source_repo="owner/repo", language_code="en",
        )


def test_merge_gate_preexisting_failure_matches_apostrophe_name(
        monkeypatch, tmp_path):
    """Issue #906: the failed check name comes from structured data, never
    from re-parsing the rendered message — an apostrophe in the name must
    still match the same failing check on base and fail fast. The old
    rendered-string round trip split the name on the apostrophe and
    compared 'Bob' against main's 'Bob's lint'."""
    monkeypatch.setattr(seam, "run_command", _merge_gate_fake(
        check_runs=[{
            "name": "Bob's lint", "status": "COMPLETED",
            "conclusion": "FAILURE",
        }],
        base_check_runs=[{
            "name": "Bob's lint", "status": "completed",
            "conclusion": "failure",
        }],
    ))
    with pytest.raises(failure_report.PreExistingCIFailure,
                       match="main is already red on check 'Bob's lint'"):
        merge_exec.merge_gate(
            tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                       "base_oid": "b1", "head_ref": "h", "head_oid": "h1"},
            "main", repo_dir=tmp_path, source_repo="owner/repo", language_code="en",
        )


def test_merge_gate_rejects_failed_status_context(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "run_command",
        _merge_gate_fake(check_runs=[{
            "context": "status", "state": "FAILURE",
        }]),
    )
    with pytest.raises(runner.GateCIFailure, match="CI check 'status'"):
        merge_exec.merge_gate(
            tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                       "base_oid": "b1", "head_ref": "h", "head_oid": "h1"},
            "main", repo_dir=tmp_path, language_code="en",
        )


def test_classify_checks_sorts_pending_failed_and_passed_checks():
    """Issue #788: one pure classifier serves the pre-review CI gate and
    the merge gate — a non-final status is pending, a completed check
    with a non-passing conclusion (or a legacy FAILURE/ERROR context)
    is failed. Issue #906: the classifier returns structured entries
    carrying name, status and conclusion — rendering is derived from the
    data, never the source of it. Issue #1889: the same function also
    reports the passed checks and is the only classifier the merge and
    release gates use."""
    pending, failed, passed = checks.classify_checks([
        {"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"},
        {"name": "docs", "status": "COMPLETED", "conclusion": "neutral"},
        {"name": "deploy", "status": "COMPLETED", "conclusion": "skipped"},
        {"name": "build", "status": "IN_PROGRESS", "conclusion": None},
        {"name": "lint", "status": "QUEUED", "conclusion": None},
        {"name": "e2e", "status": "COMPLETED", "conclusion": "FAILURE"},
        {"context": "status", "state": "ERROR"},
        {"context": "legacy", "state": "SUCCESS"},
    ])
    assert pending == [
        {"name": "build", "status": "IN_PROGRESS", "conclusion": None},
        {"name": "lint", "status": "QUEUED", "conclusion": None},
    ]
    assert failed == [
        {"name": "e2e", "status": "COMPLETED", "conclusion": "FAILURE"},
        {"name": "status", "status": "ERROR", "conclusion": None},
    ]
    assert passed == [
        {"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"},
        {"name": "docs", "status": "COMPLETED", "conclusion": "neutral"},
        {"name": "deploy", "status": "COMPLETED", "conclusion": "skipped"},
        # A legacy status context reports its conclusion as `state`.
        {"name": "legacy", "status": "SUCCESS", "conclusion": None},
    ]


def test_classify_checks_reads_a_missing_status_as_pending():
    pending, failed, _passed = checks.classify_checks([
        {"name": "ghost", "status": "", "conclusion": ""},
    ])
    assert pending == [
        {"name": "ghost", "status": "", "conclusion": ""},
    ]
    assert failed == []


def test_classify_checks_keeps_apostrophe_names_intact():
    """Issue #906: the structured entry carries the check name verbatim —
    an apostrophe can never corrupt it (the old rendered-string round
    trip split on the apostrophe)."""
    _pending, failed, _passed = checks.classify_checks([
        {"name": "Bob's lint", "status": "COMPLETED", "conclusion": "FAILURE"},
    ])
    assert failed == [
        {"name": "Bob's lint", "status": "COMPLETED", "conclusion": "FAILURE"},
    ]


def test_classify_checks_reads_both_github_shapes_identically():
    """Issue #1889: the merge gate reads a PR status check rollup
    (uppercase `COMPLETED`/`SUCCESS`/`NEUTRAL`/`SKIPPED`, a legacy
    status context carrying `state`) and the release gate reads commit
    check runs (lowercase `completed`/`success`). One classifier, so the
    two gates cannot drift: the same checks in either casing land in the
    same buckets, and the entry keeps the reported fields verbatim."""
    rollup_shape = [
        {"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"},
        {"name": "docs", "status": "COMPLETED", "conclusion": "NEUTRAL"},
        {"name": "deploy", "status": "COMPLETED", "conclusion": "SKIPPED"},
        {"name": "build", "status": "IN_PROGRESS", "conclusion": None},
        {"name": "lint", "status": "QUEUED", "conclusion": None},
        {"name": "e2e", "status": "COMPLETED", "conclusion": "FAILURE"},
        {"name": "regress", "status": "COMPLETED", "conclusion": "TIMED_OUT"},
        {"context": "legacy", "state": "ERROR"},
    ]
    check_run_shape = [
        {"name": "tests", "status": "completed", "conclusion": "success"},
        {"name": "docs", "status": "completed", "conclusion": "neutral"},
        {"name": "deploy", "status": "completed", "conclusion": "skipped"},
        {"name": "build", "status": "in_progress", "conclusion": None},
        {"name": "lint", "status": "queued", "conclusion": None},
        {"name": "e2e", "status": "completed", "conclusion": "failure"},
        {"name": "regress", "status": "completed", "conclusion": "timed_out"},
        {"name": "legacy", "status": "error", "conclusion": None},
    ]

    def names(buckets):
        return tuple(
            tuple(entry["name"] for entry in bucket) for bucket in buckets
        )

    rollup_buckets = names(checks.classify_checks(rollup_shape))
    assert rollup_buckets == names(checks.classify_checks(check_run_shape))
    assert rollup_buckets == (
        ("build", "lint"),
        ("e2e", "regress", "legacy"),
        ("tests", "docs", "deploy"),
    )
    # Presentation reads the reported fields, never the normalized form.
    assert checks.classify_checks(check_run_shape)[0] == [
        {"name": "build", "status": "in_progress", "conclusion": None},
        {"name": "lint", "status": "queued", "conclusion": None},
    ]


def test_merge_gate_merges_after_green_ci(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "run_command", _merge_gate_fake(check_runs=[{
        "name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS",
    }]))
    result = merge_exec.merge_gate(tmp_path, {"number": 4, "url": "u",
                                          "base_ref": "main", "base_oid": "b1",
                                          "head_ref": "h", "head_oid": "h1"},
                               "main", repo_dir=tmp_path, language_code="en")
    assert result["merged"] is True


def test_preexisting_ci_check_skips_base_lookup_without_base(monkeypatch):
    monkeypatch.setattr(seam, "run_command", lambda *_args, **_kwargs: "unused")
    failure_report._raise_if_preexisting_ci_failure(
        "owner/repo", ["tests"], None, base_branch="main", pr_number=7,
    )


def test_merge_gate_reads_the_state_once(monkeypatch, tmp_path):
    """Issue #788: a pending rollup is never re-read (Issue #1736 only
    re-reads a CI-concluded UNKNOWN mergeability), so the gate defers
    (DeliveryDeferred) instead of polling and no merge command runs
    against an unconcluded head."""
    views = []

    def fake_run(command, **kwargs):
        if command[0] == "gh" and command[1] == "pr" and "view" in command:
            views.append(command)
            return json.dumps({
                "state": "OPEN", "mergeable": "MERGEABLE", "headRefOid": "h1",
                "statusCheckRollup": [{
                    "name": "tests", "status": "IN_PROGRESS",
                    "conclusion": None,
                }],
            })
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(merge_exec.DeliveryDeferred):
        merge_exec.merge_gate(tmp_path, {"number": 4, "url": "u",
                                     "base_ref": "main", "base_oid": "b1",
                                     "head_ref": "h", "head_oid": "h1"},
                          "main", repo_dir=tmp_path, language_code="en")
    assert len(views) == 1


def _absorb_merge_command_fake(states, remote_head="h2"):
    """Provide command results for the post-review base-absorb branches."""
    views = iter(states)

    def fake_run(command, **kwargs):
        if command[0:3] == ["gh", "pr", "view"]:
            return json.dumps(next(views))
        if command[0:3] == ["git", "merge-base", "--is-ancestor"]:
            raise subprocess.CalledProcessError(1, command, stderr="behind")
        if command[0:3] == ["git", "rev-parse", "origin/main"]:
            return "base-2"
        if command[0:3] == ["git", "merge", "origin/main"]:
            return ""
        if command[0:3] == ["git", "rev-parse", "HEAD"]:
            return "h2"
        if command[0:2] == ["git", "push"]:
            return ""
        # Issue #898: the pushed head is read from the remote itself.
        answer = remote_head_answer(command, remote_head)
        if answer is not None:
            return answer
        return ""
    return fake_run


def _absorb_pr_state(head, mergeable="MERGEABLE"):
    return {"state": "OPEN", "mergeable": mergeable, "headRefOid": head,
            "statusCheckRollup": []}


def test_absorb_fake_dispatch_covers_command_results():
    fake = _absorb_merge_command_fake([_absorb_pr_state("h1")])
    assert json.loads(fake(["gh", "pr", "view"]))["headRefOid"] == "h1"
    with pytest.raises(subprocess.CalledProcessError):
        fake(["git", "merge-base", "--is-ancestor"])
    assert fake(["git", "rev-parse", "origin/main"]) == "base-2"
    assert fake(["git", "merge", "origin/main"]) == ""
    assert fake(["git", "rev-parse", "HEAD"]) == "h2"
    assert fake(["git", "push"]) == ""
    assert remote_head_answer(
        ["git", "ls-remote", "--heads", "origin", "refs/heads/h"], "h2",
    ) == "h2\trefs/heads/h\n"
    assert fake(["git", "status"]) == ""


def test_merge_gate_absorb_remote_head_mismatch_is_fail_fast(monkeypatch, tmp_path):
    monkeypatch.setattr("orbi.runner.fetch_base_ref", lambda *args, **kwargs: None)
    monkeypatch.setattr("orbi.run_state.assess_base_freshness",
                        lambda _w, _b, *, head, **_k:
                        run_state.BaseFreshness.ABSORBABLE if head == "h1"
                        else run_state.BaseFreshness.FRESH)
    monkeypatch.setattr(seam, "run_command",
                        _absorb_merge_command_fake([_absorb_pr_state("h1")],
                                                    remote_head="other"))
    with pytest.raises(RuntimeError, match="does not match absorbed head"):
        merge_exec.merge_gate(tmp_path, {"number": 4, "head_oid": "h1",
                                     "head_ref": "h", "base_oid": "b1"},
                          "main", repo_dir=tmp_path, language_code="en")


def test_merge_gate_absorb_detects_head_moved_after_push(monkeypatch, tmp_path):
    monkeypatch.setattr("orbi.runner.fetch_base_ref", lambda *args, **kwargs: None)
    monkeypatch.setattr("orbi.run_state.assess_base_freshness",
                        lambda _w, _b, *, head, **_k:
                        run_state.BaseFreshness.ABSORBABLE if head == "h1"
                        else run_state.BaseFreshness.FRESH)
    monkeypatch.setattr(seam, "run_command",
                        _absorb_merge_command_fake([
                            _absorb_pr_state("h1"), _absorb_pr_state("other"),
                        ]))
    with pytest.raises(RuntimeError, match="head moved after base absorb"):
        merge_exec.merge_gate(tmp_path, {"number": 4, "head_oid": "h1",
                                     "head_ref": "h", "base_oid": "b1"},
                          "main", repo_dir=tmp_path, language_code="en")


def _recording_absorb_fake(states, views):
    """The absorb fake plus a record of every PR-view read."""
    fake = _absorb_merge_command_fake(states)

    def recording(command, **kwargs):
        if command[0:3] == ["gh", "pr", "view"]:
            views.append(command)
        return fake(command, **kwargs)
    return recording


def test_merge_gate_absorb_waits_for_the_pr_view_to_catch_up(
        monkeypatch, tmp_path):
    """Issue #2017: the `git ls-remote` read proves the absorb push landed
    (it is read-after-write consistent) while GitHub's PR view still reports
    the pre-absorb head for a few seconds. That is staleness, not a finding:
    the gate re-reads it bounded and takes the mergeable/rollup facts from
    the read that saw the absorbed head, instead of failing the round."""
    views = []
    monkeypatch.setattr(seam, "run_command", _recording_absorb_fake([
        _absorb_pr_state("h1"),
        # The stale view would fail the round if its facts were used.
        _absorb_pr_state("h1", mergeable="DIRTY"),
        _absorb_pr_state("h2"),
    ], views))
    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    with pytest.raises(merge_exec.DeliveryDeferred) as deferred:
        merge_exec.merge_gate(tmp_path, {"number": 4, "head_oid": "h1",
                                     "head_ref": "h", "base_oid": "b1"},
                          "main", repo_dir=tmp_path, language_code="en")
    assert "and pushed h2" in str(deferred.value)
    assert len(views) == 3
    assert sleeps == [merge_exec.HEAD_REF_CATCHUP_DELAYS[0]]


def test_merge_gate_absorb_fails_when_the_view_never_catches_up(
        monkeypatch, tmp_path):
    """Issue #2017: a PR view still on the pre-absorb head after the bounded
    re-read is a real failure and keeps the existing message."""
    views = []
    monkeypatch.setattr(seam, "run_command", _recording_absorb_fake([
        _absorb_pr_state("h1")
        for _ in range(2 + len(merge_exec.HEAD_REF_CATCHUP_DELAYS))
    ], views))
    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    with pytest.raises(RuntimeError, match="head moved after base absorb"):
        merge_exec.merge_gate(tmp_path, {"number": 4, "head_oid": "h1",
                                     "head_ref": "h", "base_oid": "b1"},
                          "main", repo_dir=tmp_path, language_code="en")
    assert len(views) == 2 + len(merge_exec.HEAD_REF_CATCHUP_DELAYS)
    assert sleeps == list(merge_exec.HEAD_REF_CATCHUP_DELAYS)


def test_merge_gate_absorb_fails_without_waiting_on_a_third_commit(
        monkeypatch, tmp_path):
    """Issue #2017: a head that is neither the absorbed nor the pre-absorb
    head is someone else's push — fail at once with the existing message."""
    views = []
    monkeypatch.setattr(seam, "run_command", _recording_absorb_fake([
        _absorb_pr_state("h1"), _absorb_pr_state("other"),
    ], views))
    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    with pytest.raises(RuntimeError, match="head moved after base absorb"):
        merge_exec.merge_gate(tmp_path, {"number": 4, "head_oid": "h1",
                                     "head_ref": "h", "base_oid": "b1"},
                          "main", repo_dir=tmp_path, language_code="en")
    assert len(views) == 2
    assert sleeps == []


def test_merge_gate_absorb_rejects_newly_dirty_pr(monkeypatch, tmp_path):
    monkeypatch.setattr("orbi.runner.fetch_base_ref", lambda *args, **kwargs: None)
    monkeypatch.setattr("orbi.run_state.assess_base_freshness",
                        lambda _w, _b, *, head, **_k:
                        run_state.BaseFreshness.ABSORBABLE if head == "h1"
                        else run_state.BaseFreshness.FRESH)
    monkeypatch.setattr(seam, "run_command",
                        _absorb_merge_command_fake([
                            _absorb_pr_state("h1"),
                            _absorb_pr_state("h2", mergeable="DIRTY"),
                        ]))
    with pytest.raises(merge_exec.RecoverableMergeGateError, match="not mergeable"):
        merge_exec.merge_gate(tmp_path, {"number": 4, "head_oid": "h1",
                                     "head_ref": "h", "base_oid": "b1"},
                          "main", repo_dir=tmp_path, language_code="en")


def test_merge_gate_without_ci_proceeds_to_mergeable_gate(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "run_command",
        _merge_gate_fake(check_runs=[]),
    )
    result = merge_exec.merge_gate(tmp_path, {"number": 4, "url": "u",
                                          "base_ref": "main", "base_oid": "b1",
                                          "head_ref": "h", "head_oid": "h1"},
                               "main", repo_dir=tmp_path, language_code="en")
    assert result["merged"] is True


def test_merge_gate_merges_reviewed_head_with_match_head_commit(monkeypatch, tmp_path):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return _merge_gate_fake()(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)
    pr = merge_exec.merge_gate(tmp_path, {"number": 4, "url": "u",
                                      "base_ref": "main", "base_oid": "b1",
                                      "head_ref": "h", "head_oid": "h1"},
                           "main", repo_dir=tmp_path, language_code="en")
    assert pr["merged"] is True
    # The merge must use --match-head-commit with the reviewed head SHA.
    merge_cmd = [c for c in calls if c[:2] == ["gh", "pr"] and "merge" in c][0]
    assert "--match-head-commit" in merge_cmd
    assert merge_cmd[merge_cmd.index("--match-head-commit") + 1] == "h1"
    assert "--merge" in merge_cmd


def test_merge_gate_skips_merge_when_issue_is_blocked(monkeypatch, tmp_path):
    """Issue #1504: a maintainer's `ai-blocked` label added while the PR
    was in review must stop the merge at the gate — the merge command is
    never invoked, `ai-merged` is never added, and exactly one skip
    comment names the reviewed head with the run marker."""
    calls = []
    comments = []
    monkeypatch.setattr(seam, "issue_labels", lambda *a, **k: [
        "ai-ready", "ai-pr-opened", "ai-blocked",
    ])
    monkeypatch.setattr(seam, "comment_issue",
                        lambda *a, **k: comments.append(k))
    monkeypatch.setattr(seam, "set_issue_labels",
                        lambda number, *, repo, labels: calls.append(("labels", list(labels))))

    def fake_run(command, **kwargs):
        calls.append(command)
        return _merge_gate_fake()(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(merge_exec.MergeBlockedByIssueLabel, match="ai-blocked"):
        merge_exec.merge_gate(
            tmp_path,
            {"number": 4, "url": "u", "base_ref": "main", "base_oid": "b1",
             "head_ref": "h", "head_oid": "h1"},
            "main", repo_dir=tmp_path, source_repo="owner/repo",
            issue_number=4, run_id="a1b2c3d4", language_code="en",
        )
    # The merge command is never invoked...
    assert not [c for c in calls
                if isinstance(c, list) and c[:2] == ["gh", "pr"]
                and "merge" in c]
    # ...no label is added (the human's labels stay as they are)...
    # Issue #1857: the label transition after the move is byte-identical
    # to the pre-move golden — for the blocked path that means NO edit.
    assert json.dumps(
        [c[1] for c in calls if isinstance(c, tuple)], indent=2,
    ) == closeout_golden()["blocked-labels"]
    # ...and exactly one skip comment names the reviewed head, with the
    # exact pre-move body (Issue #1857).
    assert len(comments) == 1
    assert comments[0]["repo"] == "owner/repo"
    body = comments[0]["body"]
    assert body == closeout_golden()["blocked-comment"]
    assert "<!-- orbi:run=a1b2c3d4 -->" in body
    assert "ai-blocked" in body
    assert "h1" in body


def test_merge_gate_issue_blocked_skip_comment_follows_the_language(
        monkeypatch, tmp_path,
):
    """Issue #1660: the merge-skip notice is a Runner-owned merge handoff,
    so its prose follows the bound message language; the run marker, the
    `ai-blocked` label and the reviewed head stay verbatim."""
    calls = []
    comments = []
    monkeypatch.setattr(seam, "issue_labels", lambda *a, **k: [
        "ai-ready", "ai-pr-opened", "ai-blocked",
    ])
    monkeypatch.setattr(seam, "comment_issue",
                        lambda *a, **k: comments.append(k))
    monkeypatch.setattr(seam, "set_issue_labels",
                        lambda number, *, repo, labels: calls.append(("labels", list(labels))))

    def fake_run(command, **kwargs):
        calls.append(command)
        return _merge_gate_fake()(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(merge_exec.MergeBlockedByIssueLabel, match="ai-blocked"):
        merge_exec.merge_gate(
            tmp_path,
            {"number": 4, "url": "u", "base_ref": "main", "base_oid": "b1",
             "head_ref": "h", "head_oid": "h1"},
            "main", repo_dir=tmp_path, source_repo="owner/repo",
            issue_number=4, run_id="a1b2c3d4", language_code="zh",
        )
    assert [c for c in calls if isinstance(c, tuple)] == []
    assert len(comments) == 1
    body = comments[0]["body"]
    assert "Orbi 跳过 PR #4 的合并" in body
    assert "ai-blocked" in body
    assert "h1" in body
    assert "<!-- orbi:run=a1b2c3d4 -->" in body


def test_merge_gate_issue_blocked_comment_failure_is_bypass(
        monkeypatch, tmp_path):
    """Issue #1504/#79: the skip comment is a bypass — a publishing
    failure must neither merge nor change the human's labels; the gate
    still refuses the merge for the `ai-blocked` Issue."""
    calls = []
    monkeypatch.setattr(seam, "issue_labels", lambda *a, **k: [
        "ai-ready", "ai-pr-opened", "ai-blocked",
    ])

    def failing_comment(*a, **k):
        raise RuntimeError("comment endpoint down")

    monkeypatch.setattr(seam, "comment_issue", failing_comment)
    monkeypatch.setattr(seam, "set_issue_labels",
                        lambda number, *, repo, labels: calls.append(("labels", list(labels))))

    def fake_run(command, **kwargs):
        calls.append(command)
        return _merge_gate_fake()(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(merge_exec.MergeBlockedByIssueLabel, match="ai-blocked"):
        merge_exec.merge_gate(
            tmp_path,
            {"number": 4, "url": "u", "base_ref": "main", "base_oid": "b1",
             "head_ref": "h", "head_oid": "h1"},
            "main", repo_dir=tmp_path, source_repo="owner/repo",
            issue_number=4, run_id="a1b2c3d4", language_code="en",
        )
    assert not [c for c in calls
                if isinstance(c, list) and c[:2] == ["gh", "pr"]
                and "merge" in c]
    assert [c for c in calls if isinstance(c, tuple)] == []


def test_merge_gate_merges_when_issue_is_not_blocked(monkeypatch, tmp_path):
    """Issue #1504: labels without `ai-blocked` keep the existing merge
    path — the gate merges the reviewed head as before."""
    calls = []
    comments = []
    monkeypatch.setattr(seam, "issue_labels", lambda *a, **k: [
        "ai-ready", "ai-pr-opened",
    ])
    monkeypatch.setattr(seam, "comment_issue",
                        lambda *a, **k: comments.append(k))

    def fake_run(command, **kwargs):
        calls.append(command)
        return _merge_gate_fake()(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)
    pr = merge_exec.merge_gate(
        tmp_path,
        {"number": 4, "url": "u", "base_ref": "main", "base_oid": "b1",
         "head_ref": "h", "head_oid": "h1"},
        "main", repo_dir=tmp_path, source_repo="owner/repo",
        issue_number=4, run_id="a1b2c3d4", language_code="en",
    )
    assert pr["merged"] is True
    assert [c for c in calls
            if isinstance(c, list) and c[:2] == ["gh", "pr"]
            and "merge" in c]
    assert comments == []


@pytest.mark.parametrize("settings, expected", [
    ({"allow_merge_commit": True, "allow_squash_merge": True,
      "allow_rebase_merge": True}, "--merge"),
    ({"allow_merge_commit": False, "allow_squash_merge": True,
      "allow_rebase_merge": True}, "--squash"),
    ({"allow_merge_commit": False, "allow_squash_merge": False,
      "allow_rebase_merge": True}, "--rebase"),
])
def test_select_merge_method_reads_the_repository_settings(
        monkeypatch, settings, expected):
    """Issue #1480: the repository's GitHub settings are the only source
    of the merge method, read from the documented `gh api repos/<repo>`
    endpoint in GitHub's own precedence order."""
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return json.dumps(settings)

    monkeypatch.setattr(seam, "run_command", fake_run)
    assert merge_exec.select_merge_method("owner/repo") == expected
    assert calls == [["gh", "api", "repos/owner/repo"]]


def test_select_merge_method_falls_back_and_warns_on_a_failed_read(
        monkeypatch, caplog):
    """Issue #1480: an unreadable settings payload keeps today's `--merge`
    behavior and names the degradation in the journal."""
    def boom(command, **kwargs):
        raise subprocess.CalledProcessError(1, command, stderr="HTTP 403")

    monkeypatch.setattr(seam, "run_command", boom)
    with caplog.at_level("WARNING"):
        assert merge_exec.select_merge_method("owner/repo") == "--merge"
    assert "merge_method_unknown" in caplog.text


def test_select_merge_method_falls_back_when_no_field_is_boolean(
        monkeypatch, caplog):
    """Issue #1480: a payload where none of the three fields is an enabled
    boolean is unknown, not a guess."""
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: json.dumps({"allow_merge_commit": "yes"}),
    )
    with caplog.at_level("WARNING"):
        assert merge_exec.select_merge_method("owner/repo") == "--merge"
    assert "merge_method_unknown" in caplog.text


def test_merge_gate_requires_the_repo_dir_lock_location(
    monkeypatch, tmp_path,
):
    # Issue #171: the gate fetch updates the shared remote-tracking
    # ref, so the lock location (the deployment checkout's shared state
    # dir) must be explicit — there is no bypass path.
    monkeypatch.setattr(seam, "run_command", _merge_gate_fake())
    with pytest.raises(TypeError):
        merge_exec.merge_gate(tmp_path, {"number": 4, "url": "u",
                                     "base_ref": "main", "base_oid": "b1",
                                     "head_ref": "h", "head_oid": "h1"},
                         "main", language_code="en")


def test_merge_gate_fetches_under_the_base_sync_lock(
    monkeypatch, tmp_path,
):
    # Issue #171: the gate's base freshness fetch runs under the SAME
    # base-sync lock (a concurrent probe must not acquire it while the
    # fetch is in flight).
    spy, held = _lock_held_during_fetch(
        tmp_path, inner=lambda command, **kwargs: "",
    )

    def fake_run(command, **kwargs):
        if command[:3] == ["git", "fetch", "origin"]:
            return spy(command, **kwargs)
        return _merge_gate_fake()(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)
    merge_exec.merge_gate(tmp_path, {"number": 4, "url": "u",
                                 "base_ref": "main", "base_oid": "b1",
                                 "head_ref": "h", "head_oid": "h1"},
                      "main", repo_dir=tmp_path, language_code="en")
    assert held == [True]
    _lock_free(tmp_path)


def test_merge_gate_reraises_merge_base_errors(monkeypatch, tmp_path):
    def fake_run(command, **kwargs):
        if command[:3] == ["git", "merge-base", "--is-ancestor"]:
            raise subprocess.CalledProcessError(128, command, stderr="bad ref")
        if command[0] == "gh" and command[1] == "pr" and "view" in command:
            return json.dumps({
                "state": "OPEN", "mergeable": "MERGEABLE",
                "headRefOid": "h1", "statusCheckRollup": [],
            })
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        merge_exec.merge_gate(
            tmp_path, {"number": 4, "head_oid": "h1"}, "main",
            repo_dir=tmp_path, language_code="en",
        )
    assert excinfo.value.returncode == 128


def test_merge_gate_behind_conflicted_pr_remains_recoverable(
        monkeypatch, tmp_path, caplog):
    def fake_run(command, **kwargs):
        if command[:3] == ["git", "merge-base", "--is-ancestor"]:
            raise subprocess.CalledProcessError(1, command, stderr="not ancestor")
        if command[0] == "gh" and command[1] == "pr" and "view" in command:
            return json.dumps({
                "state": "OPEN", "mergeable": "DIRTY", "headRefOid": "h1",
                "statusCheckRollup": [],
            })
        return ""
    monkeypatch.setattr(seam, "run_command", fake_run)
    with caplog.at_level("ERROR"), pytest.raises(
        merge_exec.RecoverableMergeGateError, match="not mergeable",
    ):
        merge_exec.merge_gate(tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                                     "base_oid": "b1", "head_ref": "h",
                                     "head_oid": "h1"}, "main",
                          repo_dir=tmp_path, language_code="en")
    assert "merge_gate_not_mergeable" in caplog.text


def test_merge_gate_defers_when_ci_pending(monkeypatch, tmp_path, caplog):
    """Issue #788: pending checks on the reviewed head are an intermediate
    state, never a failure — the gate raises `DeliveryDeferred`, merges
    nothing, and the caller returns so the next tick re-reads."""
    monkeypatch.setattr(seam, "run_command", _merge_gate_fake(check_runs=[{
        "name": "tests", "status": "QUEUED", "conclusion": None,
    }]))
    with caplog.at_level("INFO"), pytest.raises(
        merge_exec.DeliveryDeferred,
    ) as deferred:
        merge_exec.merge_gate(
            tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                       "base_oid": "b1", "head_ref": "h", "head_oid": "h1"},
            "main", repo_dir=tmp_path, language_code="en",
        )
    assert "merge_gate_ci_pending" in caplog.text
    # Issue #2304: the deferral names the commit the checks belong to, so
    # the Issue can say which one Orbi waits for.
    assert deferred.value.head == "h1"


_GREEN_CHECK = {"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"}


def _pr_state(mergeable, *, head="h1", rollup=None):
    return {"state": "OPEN", "mergeable": mergeable, "headRefOid": head,
            "statusCheckRollup": ([_GREEN_CHECK] if rollup is None
                                  else rollup)}


def _mergeable_sequence(states, views):
    """Per-read PR states, recording every state read the gate performs."""
    pending = iter(states)

    def fake_run(command, **kwargs):
        if command[0] == "gh" and command[1] == "pr" and "view" in command:
            views.append(command)
            return json.dumps(next(pending))
        return ""
    return fake_run


def test_merge_gate_rereads_a_transient_unknown_mergeability(
        monkeypatch, tmp_path):
    """Issue #1736: GitHub computes mergeability asynchronously. A first
    read that is UNKNOWN on a CI-concluded head is re-read seconds later
    in the SAME gate pass, and a MERGEABLE answer merges in that call
    instead of costing a whole timer interval."""
    views = []
    monkeypatch.setattr(seam, "run_command", _mergeable_sequence(
        [_pr_state("UNKNOWN"), _pr_state("MERGEABLE")], views,
    ))
    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    result = merge_exec.merge_gate(
        tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                   "base_oid": "b1", "head_ref": "h", "head_oid": "h1"},
        "main", repo_dir=tmp_path, language_code="en",
    )
    assert result["merged"] is True
    assert len(views) == 2
    assert sleeps == [merge_exec.MERGEABLE_UNKNOWN_RETRY_DELAYS[0]]


def test_merge_gate_reread_uses_the_whole_last_state_for_a_stale_head(
        monkeypatch, tmp_path, caplog):
    """Issue #1736: the retried read replaces the WHOLE state, so an
    UNKNOWN -> MERGEABLE head behind the base still absorbs the base and
    defers with `base_absorbed_deferred` — never a merge on the older
    read's facts."""
    monkeypatch.setattr(seam, "fetch_base_ref", lambda *a, **k: None)
    # The fake's `git merge-base --is-ancestor` answers "behind", so the
    # REAL `assess_base_freshness` classifies the reread head as absorbable
    # (the patch ratchet, Issue #789: no run_state patch needed).
    monkeypatch.setattr(
        seam, "run_command",
        _absorb_merge_command_fake([
            _absorb_pr_state("h1", mergeable="UNKNOWN"),
            _absorb_pr_state("h1"),
            _absorb_pr_state("h2"),
        ]),
    )
    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    with caplog.at_level("INFO"), pytest.raises(
        merge_exec.DeliveryDeferred,
    ) as deferred:
        merge_exec.merge_gate(
            tmp_path, {"number": 4, "head_oid": "h1", "head_ref": "h",
                       "base_oid": "b1"},
            "main", repo_dir=tmp_path, language_code="en",
        )
    assert "base_absorbed_deferred" in caplog.text
    assert len(sleeps) == 1
    # Issue #2304: the wait is for the head THIS gate pushed.
    assert deferred.value.head == "h2"


def test_merge_gate_defers_when_mergeable_unknown(monkeypatch, tmp_path, caplog):
    """Issue #788/#1736: when every bounded re-read still says UNKNOWN
    (GitHub recomputes it asynchronously), the merge defers to the next
    tick with the existing event — no poll, no failure, one journal line."""
    views = []
    monkeypatch.setattr(seam, "run_command", _mergeable_sequence(
        [_pr_state("UNKNOWN") for _ in range(
            1 + len(merge_exec.MERGEABLE_UNKNOWN_RETRY_DELAYS))], views,
    ))
    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    with caplog.at_level("INFO"), pytest.raises(
        merge_exec.DeliveryDeferred, match="mergeable state is UNKNOWN",
    ):
        merge_exec.merge_gate(
            tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                       "base_oid": "b1", "head_ref": "h", "head_oid": "h1"},
            "main", repo_dir=tmp_path, language_code="en",
        )
    assert len(views) == 1 + len(merge_exec.MERGEABLE_UNKNOWN_RETRY_DELAYS)
    assert sleeps == list(merge_exec.MERGEABLE_UNKNOWN_RETRY_DELAYS)
    assert "merge_gate_mergeable_unknown" in caplog.text


def test_delivery_deferred_keeps_its_head_optional():
    """Issue #2304: only a CI wait carries a head. A deferral for another
    reason (UNKNOWN mergeability) names none, so no waiting line promises
    a merge the gate did not defer to the checks."""
    assert merge_exec.DeliveryDeferred("wait").head is None
    assert merge_exec.DeliveryDeferred("wait", head="h1").head == "h1"


def test_merge_gate_does_not_reread_while_ci_is_pending(
        monkeypatch, tmp_path, caplog):
    """Issue #1736: the re-read covers only a CI-concluded PR. A pending
    rollup still defers with `merge_gate_ci_pending` after ONE read —
    the #788 waiting primitive is unchanged for real waits."""
    views = []
    monkeypatch.setattr(seam, "run_command", _mergeable_sequence(
        [_pr_state("UNKNOWN", rollup=[{
            "name": "tests", "status": "IN_PROGRESS", "conclusion": None,
        }])], views,
    ))
    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    with caplog.at_level("INFO"), pytest.raises(
        merge_exec.DeliveryDeferred, match="CI is still running",
    ):
        merge_exec.merge_gate(
            tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                       "base_oid": "b1", "head_ref": "h", "head_oid": "h1"},
            "main", repo_dir=tmp_path, language_code="en",
        )
    assert len(views) == 1
    assert sleeps == []
    assert "merge_gate_ci_pending" in caplog.text


def test_merge_gate_rejects_non_mergeable_pr(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "run_command", _merge_gate_fake(pr_state="DIRTY"))
    with pytest.raises(merge_exec.RecoverableMergeGateError, match="not mergeable"):
        merge_exec.merge_gate(tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                                     "base_oid": "b1", "head_ref": "h",
                                     "head_oid": "h1"}, "main",
                          repo_dir=tmp_path, language_code="en")


def test_merge_gate_rejects_head_that_moved_since_review(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "run_command", _merge_gate_fake(head_oid="moved"),
    )
    with pytest.raises(RuntimeError, match="head moved since review"):
        merge_exec.merge_gate(tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                                     "base_oid": "b1", "head_ref": "h",
                                     "head_oid": "h1"}, "main",
                          repo_dir=tmp_path, language_code="en")


@pytest.mark.parametrize("failed_line", [
    "merge_gate: FAILED classic protection requires 1 approving review(s)",
    "merge_gate: FAILED classic protection enforces admins; repair: disable it",
    "merge_gate: FAILED release-rules requires 2 approving review(s)",
])
def test_merge_gate_hands_off_each_actionable_policy_rejection(
        monkeypatch, tmp_path, failed_line):
    """Every known policy blocker is a normal delivered handoff."""
    def fake_run(command, **kwargs):
        if command[0] == "gh" and command[1] == "pr" and "view" in command:
            return json.dumps({
                "state": "OPEN", "mergeable": "MERGEABLE", "headRefOid": "h1",
                "statusCheckRollup": [],
            })
        if command[0] == "gh" and command[1] == "pr" and "merge" in command:
            raise subprocess.CalledProcessError(
                1, command, stderr="the base branch policy prohibits the merge",
            )
        if command[0] == "git" and command[1] == "merge-base":
            # The head contains the base, but the base does NOT contain
            # the reviewed head: this merge did not land (Issue #1798 asks
            # the ancestry question before treating the error as final).
            if command[3] == "origin/main":
                return ""
            raise subprocess.CalledProcessError(1, command, stderr="no")
        return ""
    monkeypatch.setattr(seam, "run_command", fake_run)
    monkeypatch.setattr(runner.github, "merge_gate_preflight", lambda *a: [
        failed_line,
        "merge_gate: UNKNOWN unrelated unreadable protection",
    ])
    with pytest.raises(runner.MergeHandoffRequired) as raised:
        merge_exec.merge_gate(
            tmp_path, {"number": 4, "head_oid": "h1", "head_ref": "h",
                       "base_oid": "b1", "_source_repo": "owner/repo"},
            "main", repo_dir=tmp_path, language_code="en",
        )
    assert raised.value.preflight == [failed_line]


@pytest.mark.parametrize("preflight", [
    ["merge_gate: PASS protection readable"],
    ["merge_gate: UNKNOWN protection unreadable"],
])
def test_merge_gate_does_not_hand_off_without_failed_preflight(
        monkeypatch, tmp_path, preflight):
    def fake_run(command, **kwargs):
        if command[0] == "gh" and command[1] == "pr" and "merge" in command:
            raise subprocess.CalledProcessError(
                1, command, stderr="the base branch policy prohibits the merge",
            )
        if command[0] == "gh" and command[1] == "pr" and "view" in command:
            return json.dumps({
                "state": "OPEN", "mergeable": "MERGEABLE", "headRefOid": "h1",
                "statusCheckRollup": [],
            })
        if command[0] == "git" and command[1] == "merge-base":
            # The head contains the base, but the base does NOT contain the
            # reviewed head: the failed merge did not land (Issue #1798).
            if command[3] == "origin/main":
                return ""
            raise subprocess.CalledProcessError(1, command, stderr="no")
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run)
    monkeypatch.setattr(
        runner.github, "merge_gate_preflight", lambda *a: preflight,
    )
    with pytest.raises(subprocess.CalledProcessError):
        merge_exec.merge_gate(
            tmp_path, {"number": 4, "head_oid": "h1", "head_ref": "h",
                       "base_oid": "b1", "_source_repo": "owner/repo"},
            "main", repo_dir=tmp_path, language_code="en",
        )


def test_review_handoff_marks_issue_awaiting_merge(monkeypatch, tmp_path):
    """Issue #1216/#2333: a recorded pass that the policy blocks becomes
    the awaiting-merge handoff without another session."""
    calls = []
    _seed_run_state(tmp_path)
    review_wait.record_reviewed(tmp_path, "h1", _REVIEW_BODY_SHA)
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    from unittest.mock import patch
    with patch.object(review_merge, "freeze_pr", lambda *a, **k: _pr()), \
            patch.object(
                pi_session, "run_review",
                side_effect=AssertionError("merge retry must not start review"),
            ), patch.object(
                merge_exec, "merge_gate",
                lambda *a, **k: (_ for _ in ()).throw(
                    runner.MergeHandoffRequired(
                        "approval required",
                        preflight=["merge_gate: FAILED exact repair action"],
                    ),
                ),
            ):
        monkeypatch.setattr(seam, "comment_issue",
                            lambda *a, **k: calls.append(k.get("body")))
        monkeypatch.setattr(
            seam, "set_issue_labels",
            lambda number, *, repo, labels: calls.append(list(labels)),
        )
        make_fake_gh(monkeypatch)
        assert review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=_scene(), merge_only=True,
            review_record=review_wait.read_reviewed(tmp_path),
            issue_body_sha256=_REVIEW_BODY_SHA,
        ) is False
        assert any(
            isinstance(call, str) and "maintainer action" in call
            and "PR #4" in call and "merge_gate: FAILED exact repair action" in call
            and "maintainer merge" not in call and "merge it" not in call
            for call in calls
        )
        assert ["ai-awaiting-merge"] in calls


def _drive_merge_handoff(monkeypatch, tmp_path, state, *, preflight=None,
                         head="h1"):
    """Drive one `ai-awaiting-merge` retry through the handoff handler.

    `state` holds the GitHub truth the handler reads (`labels`,
    `comments`) and records its writes (`comments_posted`,
    `label_patches`), so the same state can be retried across calls
    (Issue #1422).
    """
    from unittest.mock import patch
    blocker = preflight or ["merge_gate: FAILED exact repair action"]

    def fake_comment_issue(number, *, repo, body):
        state["comments_posted"].append(body)
        state["comments"].append(
            {"body": body, "authorAssociation": "MEMBER",
             "author": {"login": "maintainer"}},
        )

    monkeypatch.setattr(seam, "issue_labels", lambda *a, **k: state["labels"])
    monkeypatch.setattr(
        seam, "issue_comments", lambda *a, **k: state["comments"],
    )
    monkeypatch.setattr(seam, "comment_issue", fake_comment_issue)
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: state["label_patches"].append(
            list(labels)),
    )
    make_fake_gh(monkeypatch)
    # Issue #2333: the clearance reuses the recorded pass of this head and
    # Issue body; it never starts a session here.
    _seed_run_state(tmp_path)
    review_wait.record_reviewed(tmp_path, head, _REVIEW_BODY_SHA)
    with patch.object(
                review_merge, "freeze_pr",
                lambda *a, **k: {**_pr(), "head_oid": head},
            ), patch.object(
                pi_session, "run_review",
                side_effect=AssertionError("merge retry must not start review"),
            ), patch.object(
                merge_exec, "merge_gate",
                lambda *a, **k: (_ for _ in ()).throw(
                    runner.MergeHandoffRequired(
                        "approval required", preflight=blocker,
                    ),
                ),
            ):
        return review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=_scene(), merge_only=True,
            review_record=(head, _REVIEW_BODY_SHA),
            issue_body_sha256=_REVIEW_BODY_SHA,
        )


def _handoff_state(labels):
    return {
        "labels": list(labels), "comments": [],
        "comments_posted": [], "label_patches": [],
    }


def test_awaiting_merge_retry_does_not_repost_the_same_wait(
        monkeypatch, tmp_path, caplog):
    """Issue #1422: the same head + blocker announces once, then only
    journals; the retry posts no comment and writes no label.

    Issue #2426: the label change is one whole-set replacement, so an
    `ai-awaiting-merge` Issue it would not change gets no write at all —
    where the pre-#2426 sequence issued an idempotent add on the first
    call."""
    state = _handoff_state(["ai-awaiting-merge"])
    with caplog.at_level("INFO", logger="orbi.bootstrap"):
        assert _drive_merge_handoff(monkeypatch, tmp_path, state) is False
        assert _drive_merge_handoff(monkeypatch, tmp_path, state) is False
    assert len(state["comments_posted"]) == 1
    assert state["label_patches"] == []
    assert "delivery_awaiting_human_merge " in caplog.text
    assert "delivery_awaiting_human_merge_unchanged" in caplog.text


def test_awaiting_merge_retry_posts_again_when_the_head_changes(
        monkeypatch, tmp_path):
    state = _handoff_state(["ai-awaiting-merge"])
    assert _drive_merge_handoff(monkeypatch, tmp_path, state, head="h1") is False
    assert _drive_merge_handoff(monkeypatch, tmp_path, state, head="h2") is False
    assert len(state["comments_posted"]) == 2
    assert "- head: `h2`" in state["comments_posted"][1]


def test_awaiting_merge_retry_posts_again_when_the_blocker_changes(
        monkeypatch, tmp_path):
    state = _handoff_state(["ai-awaiting-merge"])
    assert _drive_merge_handoff(
        monkeypatch, tmp_path, state,
        preflight=["merge_gate: FAILED action one"],
    ) is False
    assert _drive_merge_handoff(
        monkeypatch, tmp_path, state,
        preflight=["merge_gate: FAILED action two"],
    ) is False
    assert len(state["comments_posted"]) == 2
    assert "merge_gate: FAILED action two" in state["comments_posted"][1]


def test_awaiting_merge_first_entry_still_posts_and_labels(
        monkeypatch, tmp_path):
    """First entry (not yet labelled) keeps today's behavior."""
    state = _handoff_state(["ai-pr-opened"])
    assert _drive_merge_handoff(monkeypatch, tmp_path, state) is False
    assert len(state["comments_posted"]) == 1
    assert state["label_patches"] == [["ai-awaiting-merge"]]


def test_awaiting_merge_retry_ignores_a_public_comment_copy(
        monkeypatch, tmp_path):
    """Only the runner's own trusted handoff announces the wait."""
    state = _handoff_state(["ai-awaiting-merge"])
    state["comments"] = [{
        "authorAssociation": "NONE",
        "body": (
            "Orbi: PR #4 is delivered and waiting for a maintainer action.\n\n"
            "PR #4 at head `h1` is blocked by this repository policy:\n"
            "````\nmerge_gate: FAILED exact repair action\n````\n"
        ),
    }]
    assert _drive_merge_handoff(monkeypatch, tmp_path, state) is False
    assert len(state["comments_posted"]) == 1


def test_awaiting_merge_retry_scans_past_unrelated_trusted_comments(
        monkeypatch, tmp_path):
    """A trusted non-handoff (or bodyless) comment is not the anchor."""
    state = _handoff_state(["ai-awaiting-merge"])
    state["comments"] = [
        {"authorAssociation": "MEMBER", "body": "unrelated note"},
        {"authorAssociation": "MEMBER", "body": None},
    ]
    assert _drive_merge_handoff(monkeypatch, tmp_path, state) is False
    assert len(state["comments_posted"]) == 1


def test_awaiting_merge_retry_reannounces_a_malformed_handoff(
        monkeypatch, tmp_path):
    """A handoff comment missing the head/blocker frame is not the anchor."""
    state = _handoff_state(["ai-awaiting-merge"])
    state["comments"] = [{
        "authorAssociation": "MEMBER",
        "body": (
            "Orbi: PR #4 is delivered and waiting for a maintainer "
            "action.\n\nPR #4 at head `h1` is blocked."
        ),
    }]
    assert _drive_merge_handoff(monkeypatch, tmp_path, state) is False
    assert len(state["comments_posted"]) == 1


def test_resumed_awaiting_merge_succeeds_without_review(monkeypatch, tmp_path):
    """Issue #1216/#2333: a recorded pass for this head and Issue body is
    the clearance's proof, so no session runs."""
    calls = []
    _seed_run_state(tmp_path)
    review_wait.record_reviewed(tmp_path, "h1", _REVIEW_BODY_SHA)
    monkeypatch.setattr(
        seam, "issue_labels", lambda *a, **k: ["ai-awaiting-merge"],
    )
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(list(labels)),
    )
    monkeypatch.setattr(seam, "comment_issue", lambda *a, **k: None)
    make_fake_gh(monkeypatch)

    from unittest.mock import patch
    with patch.object(review_merge, "freeze_pr", lambda *a, **k: _pr()), \
            patch.object(
                pi_session, "run_review",
                side_effect=AssertionError("merge retry must not start review"),
            ), patch.object(
                merge_exec, "merge_gate", lambda *a, **k: {**_pr(), "merged": True},
            ), patch.object(
                merge_exec, "confirm_merged",
                lambda *a, **k: {"state": "MERGED", "merge_commit": "m1"},
            ), patch.object(
                merge_exec, "sync_base_checkout", lambda *a, **k: None,
            ):
        assert review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=_scene(), merge_only=True,
            review_record=review_wait.read_reviewed(tmp_path),
            issue_body_sha256=_REVIEW_BODY_SHA,
        ) is True
    # Issue #2426: the terminal is ONE whole-set replacement that ends on
    # ai-merged alone.
    assert calls == [["ai-merged"]]


# ---------------------------------------------------------------------------
# confirm_merged
# ---------------------------------------------------------------------------

def test_confirm_merged_accepts_merged_pr_on_origin_main(monkeypatch, tmp_path):
    def fake_run(command, **kwargs):
        if command[0] == "gh" and command[1] == "pr" and "view" in command:
            return json.dumps({
                "number": 4, "url": "u", "state": "MERGED",
                "mergedAt": "2026-08-25T00:00:00Z",
                "mergeCommit": {"oid": "m1"},
            })
        return ""
    monkeypatch.setattr(seam, "run_command", fake_run)
    result = merge_exec.confirm_merged(
        tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                   "base_oid": "b1", "head_ref": "h", "head_oid": "h1"}, "main",
        repo_dir=tmp_path,
    )
    assert result["state"] == "MERGED"
    assert result["merge_commit"] == "m1"


def test_confirm_merged_requires_the_repo_dir_lock_location(
    monkeypatch, tmp_path,
):
    # Issue #171: the confirm fetch updates the shared remote-tracking
    # ref, so the lock location must be explicit — no bypass path.
    monkeypatch.setattr(seam, "run_command", _merge_gate_fake())
    with pytest.raises(TypeError):
        merge_exec.confirm_merged(
            tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                       "base_oid": "b1", "head_ref": "h", "head_oid": "h1"},
            "main",
        )


def test_confirm_merged_fetches_under_the_base_sync_lock(
    monkeypatch, tmp_path,
):
    # Issue #171: the confirm fetch runs under the SAME base-sync lock
    # (a concurrent probe must not acquire it while the fetch is in
    # flight).
    spy, held = _lock_held_during_fetch(
        tmp_path, inner=lambda command, **kwargs: "",
    )

    def fake_run(command, **kwargs):
        if command[:3] == ["git", "fetch", "origin"]:
            return spy(command, **kwargs)
        if command[0] == "gh" and command[1] == "pr" and "view" in command:
            return json.dumps({
                "number": 4, "url": "u", "state": "MERGED",
                "mergedAt": "2026-08-25T00:00:00Z",
                "mergeCommit": {"oid": "m1"},
            })
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run)
    merge_exec.confirm_merged(
        tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                   "base_oid": "b1", "head_ref": "h", "head_oid": "h1"},
        "main", repo_dir=tmp_path,
    )
    assert held == [True]
    _lock_free(tmp_path)


def test_confirm_merged_rejects_unmerged_pr(monkeypatch, tmp_path):
    """Issue #1798: an unmerged PR whose reviewed head is NOT on
    origin/<base> is still a failed confirm — the head's ancestry is the
    fact that decides it, so this fixture answers it (the reviewed head is
    not reachable from origin/main)."""
    def fake_run(command, **kwargs):
        if command[0] == "gh" and command[1] == "pr" and "view" in command:
            return json.dumps({
                "number": 4, "url": "u", "state": "OPEN",
                "mergedAt": None, "mergeCommit": None,
            })
        if command[0] == "git" and command[1] == "merge-base":
            raise subprocess.CalledProcessError(1, command, stderr="not ancestor")
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(RuntimeError, match="not merged"):
        merge_exec.confirm_merged(
            tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                       "base_oid": "b1", "head_ref": "h", "head_oid": "h1"},
            "main", repo_dir=tmp_path,
        )


def test_confirm_merged_accepts_a_reviewed_head_that_landed_on_base(
        monkeypatch, tmp_path, caplog):
    """Issue #1798: GitHub creates the merge commit and the merge call
    still fails, so the PR reads OPEN with `mergedAt: null` and no merge
    commit. The reviewed head being reachable from origin/<base> is that
    landed merge; the commit that landed it is the answer.

    `--topo-order --reverse` lists parents before children on the
    ancestry path, so the first commit is the one that landed the head —
    verified against a real repository in test_git_merge_smoke.py."""
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        if command[0] == "gh" and command[1] == "pr" and "view" in command:
            return json.dumps({
                "number": 4, "url": "u", "state": "OPEN",
                "mergedAt": None, "mergeCommit": None,
            })
        if command[0] == "git" and command[1] == "rev-list":
            return "m1\nlater\n"
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run)
    with caplog.at_level("INFO"):
        result = merge_exec.confirm_merged(
            tmp_path, {"number": 4, "head_oid": "h1"}, "main",
            repo_dir=tmp_path,
        )
    # Issue #1801: the answer carries the state the PR actually read —
    # OPEN, because GitHub never marked this merge — so nothing but the
    # engine itself closes the Issue.
    assert result == {"state": "OPEN", "merge_commit": "m1"}
    rev_list = [c for c in commands if c[1:2] == ["rev-list"]][0]
    assert rev_list[2:] == [
        "--ancestry-path", "--topo-order", "--reverse", "h1..origin/main",
    ]
    assert "confirm_merged_landed_on_base" in caplog.text


def test_confirm_merged_needs_a_landing_commit_for_an_open_pr(
        monkeypatch, tmp_path, caplog):
    """Issue #1798: a head that is an ancestor of origin/<base> with no
    commit between them names no merge commit, so the confirm stays a
    rejection instead of inventing one."""
    def fake_run(command, **kwargs):
        if command[0] == "gh" and command[1] == "pr" and "view" in command:
            return json.dumps({
                "number": 4, "url": "u", "state": "OPEN",
                "mergedAt": None, "mergeCommit": None,
            })
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run)
    with caplog.at_level("ERROR"), pytest.raises(
        RuntimeError, match="not merged",
    ):
        merge_exec.confirm_merged(
            tmp_path, {"number": 4, "head_oid": "h1"}, "main",
            repo_dir=tmp_path,
        )
    assert "confirm_merged_not_merged" in caplog.text
    assert "confirm_merged_landed_on_base" not in caplog.text


def test_confirm_merged_rejects_merge_commit_missing_from_origin_main(
        monkeypatch, tmp_path, caplog):
    def fake_run(command, **kwargs):
        if command[:3] == ["git", "merge-base", "--is-ancestor"]:
            raise subprocess.CalledProcessError(1, command, stderr="not ancestor")
        if command[0] == "gh" and command[1] == "pr" and "view" in command:
            return json.dumps({
                "number": 4, "url": "u", "state": "MERGED",
                "mergedAt": "2026-08-25T00:00:00Z",
                "mergeCommit": {"oid": "m1"},
            })
        return ""
    monkeypatch.setattr(seam, "run_command", fake_run)
    with caplog.at_level("ERROR"), pytest.raises(
        RuntimeError, match="not on origin/main",
    ):
        merge_exec.confirm_merged(
            tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                       "base_oid": "b1", "head_ref": "h", "head_oid": "h1"},
            "main", repo_dir=tmp_path,
        )
    assert "merge_commit=m1" in caplog.text


def test_confirm_merged_rejects_merged_pr_without_commit_oid(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "run_command",
        lambda command, **kwargs: json.dumps({
            "number": 4, "url": "u", "state": "MERGED",
            "mergedAt": "2026-08-25T00:00:00Z", "mergeCommit": None,
        }),
    )
    with pytest.raises(RuntimeError, match="no merge commit oid"):
        merge_exec.confirm_merged(
            tmp_path, {"number": 4, "url": "u", "base_ref": "main",
                       "base_oid": "b1", "head_ref": "h", "head_oid": "h1"},
            "main", repo_dir=tmp_path,
        )


# ---------------------------------------------------------------------------
# comment_pr
# ---------------------------------------------------------------------------

def test_comment_pr_runs_gh_pr_comment_from_unrelated_cwd(
        monkeypatch, tmp_path,
):
    calls = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(progress, "runner_fingerprint", lambda: "8a12fb1c")
    monkeypatch.setattr(seam, "run_command",
        lambda command, **kwargs: calls.append(command),
    )
    failure_report.comment_pr(
        4, repo="owner/repo",
        body=(
            "<!-- orbi:run=abc12345 -->\n"
            "Orbi review round 1 for PR #4: findings"
        ),
    )
    assert calls[0][:7] == [
        "gh", "pr", "comment", "4", "--repo", "owner/repo", "--body",
    ]
    body = calls[0][7]
    # The PR-side copy of a round/finding comment carries the same
    # markers as its Issue twin (Issue #526): run marker first, the
    # hidden runner fingerprint last.
    assert body.startswith("<!-- orbi:run=abc12345 -->\n")
    assert body.endswith("<!-- runner=8a12fb1c -->")


# ---------------------------------------------------------------------------
# review_rounds_so_far
# ---------------------------------------------------------------------------

def _round_comment(round_no, pr_number=4, association="OWNER",
                  author="maintainer"):
    """One review-round comment; `author` is the trust identity the
    reader checks (Issue #1806), the association is what GitHub returns."""
    return {
        "body": (
            "<!-- orbi:run=run1 -->\n"
            f"Orbi review round {round_no} for PR #{pr_number}: "
            "1 blocker(s), 0 major(s). Findings: []"
        ),
        "authorAssociation": association,
        "author": {"login": author},
    }


def test_review_rounds_so_far_counts_recorded_rounds():
    comments = [
        {"body": "Orbi opened PR: https://x",
         "authorAssociation": "OWNER", "author": {"login": "maintainer"}},
        _round_comment(1),
        {"body": "Orbi fixed PR: https://x",
         "authorAssociation": "OWNER", "author": {"login": "maintainer"}},
        _round_comment(2),
        {"body": None, "authorAssociation": "OWNER",
         "author": {"login": "maintainer"}},
    ]
    assert failure_report.review_rounds_so_far(comments, repo="owner/repo",) == 2


def test_review_rounds_so_far_ignores_comments_without_round_line():
    assert failure_report.review_rounds_so_far([
        {"body": "Orbi started Pi: ...", "authorAssociation": "OWNER",
         "author": {"login": "maintainer"}},
        {"body": "some public comment", "authorAssociation": "OWNER",
         "author": {"login": "maintainer"}},
    ], repo="owner/repo",) == 0


def test_review_rounds_so_far_ignores_untrusted_comments():
    # Non-writer comments must not exhaust the 5-round budget (same trust
    # rule as resume_scene, Issue #1806). Five of them still count as 0,
    # and neither MEMBER nor COLLABORATOR makes a round count.
    untrusted = [_round_comment(i, association="NONE", author="drive-by")
                 for i in range(1, 6)]
    assert failure_report.review_rounds_so_far(untrusted, repo="owner/repo",) == 0
    trusted = [_round_comment(i, association="OWNER") for i in range(1, 6)]
    assert failure_report.review_rounds_so_far(trusted, repo="owner/repo",) == 5
    mixed = untrusted + [_round_comment(1, association="MEMBER")]
    assert failure_report.review_rounds_so_far(mixed, repo="owner/repo",) == 1
    read_only = [_round_comment(1, association="MEMBER", author="reader")]
    assert failure_report.review_rounds_so_far(read_only, repo="owner/repo",) == 0


def test_review_rounds_so_far_scopes_new_attempt_away_from_closed_pr_history():
    old = _round_comment(5, pr_number=47)
    current = _round_comment(1, pr_number=49)
    current["body"] = current["body"].replace(
        "run=run1", "run=deadbeef",
    )
    assert failure_report.review_rounds_so_far(
        [old, current], run_id="deadbeef", pr_number=49, repo="owner/repo",
    ) == 1


def test_review_rounds_so_far_keeps_budget_for_same_attempt_and_pr():
    comments = [_round_comment(1), _round_comment(2)]
    for comment in comments:
        comment["body"] = comment["body"].replace(
            "run=run1", "run=a1b2c3d4",
        )
    assert failure_report.review_rounds_so_far(
        comments, run_id="a1b2c3d4", pr_number=4, repo="owner/repo",
    ) == 2


# ---------------------------------------------------------------------------
# sync_base_checkout (F1: the deployment checkout systemd executes)
# ---------------------------------------------------------------------------

def _clone_origin(origin: Path, name: str) -> Path:
    path = origin.parent / name
    path.mkdir()
    runner.run_command(["git", "clone", str(origin), "."], cwd=path)
    runner.run_command(["git", "config", "user.email", "pilot@test.local"],
                       cwd=path)
    runner.run_command(["git", "config", "user.name", "Pilot"], cwd=path)
    return path


def test_sync_base_checkout_fast_forwards_and_verifies(tmp_path):
    # A bare origin plus the deployment checkout (repo_dir) that systemd
    # executes from, plus an independent merge actor that advances the
    # remote base first.
    origin = tmp_path / "origin.git"
    origin.mkdir()
    runner.run_command(["git", "init", "--bare", "-b", "main", "."], cwd=origin)
    actor = _clone_origin(origin, "actor")
    runner.run_command(["git", "commit", "--allow-empty", "-m", "base"],
                       cwd=actor)
    runner.run_command(["git", "push", "origin", "HEAD:main"], cwd=actor)
    checkout = _clone_origin(origin, "checkout")
    # The independent merge actor lands a merge on origin/main while the
    # deployment checkout is still on the old base.
    runner.run_command(["git", "commit", "--allow-empty", "-m", "merged"],
                       cwd=actor)
    runner.run_command(["git", "push", "origin", "HEAD:main"], cwd=actor)
    old_head = runner.run_command(["git", "rev-parse", "HEAD"], cwd=checkout)

    merge_exec.sync_base_checkout(checkout, "main")

    new_head = runner.run_command(["git", "rev-parse", "HEAD"], cwd=checkout)
    remote = runner.run_command(
        ["git", "rev-parse", "origin/main"], cwd=checkout,
    )
    assert old_head != new_head
    assert new_head == remote


def test_sync_base_checkout_is_a_noop_when_already_at_remote(
        monkeypatch, tmp_path):
    origin = tmp_path / "origin.git"
    origin.mkdir()
    runner.run_command(["git", "init", "--bare", "-b", "main", "."], cwd=origin)
    actor = _clone_origin(origin, "actor")
    runner.run_command(["git", "commit", "--allow-empty", "-m", "base"],
                       cwd=actor)
    runner.run_command(["git", "push", "origin", "HEAD:main"], cwd=actor)
    checkout = _clone_origin(origin, "checkout")

    calls = []
    real = runner.run_command

    def spy(command, **kwargs):
        calls.append(command)
        return real(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", spy)
    merge_exec.sync_base_checkout(checkout, "main")
    # Only fetch + rev-parse; no merge is issued when already current.
    assert not any(c[:2] == ["git", "merge"] for c in calls)


def test_sync_base_checkout_fails_fast_when_not_fast_forwardable(tmp_path):
    origin = tmp_path / "origin.git"
    origin.mkdir()
    runner.run_command(["git", "init", "--bare", "-b", "main", "."], cwd=origin)
    actor = _clone_origin(origin, "actor")
    runner.run_command(["git", "commit", "--allow-empty", "-m", "base"],
                       cwd=actor)
    runner.run_command(["git", "push", "origin", "HEAD:main"], cwd=actor)
    checkout = _clone_origin(origin, "checkout")
    # Local drift: the checkout has its own commit, the remote advanced
    # independently -> --ff-only cannot apply.
    runner.run_command(["git", "commit", "--allow-empty", "-m", "drift"],
                       cwd=checkout)
    runner.run_command(["git", "commit", "--allow-empty", "-m", "ahead"],
                       cwd=actor)
    runner.run_command(["git", "push", "origin", "HEAD:main"], cwd=actor)

    with pytest.raises(
        RuntimeError, match="cannot fast-forward",
    ):
        merge_exec.sync_base_checkout(checkout, "main")


def test_sync_base_checkout_fails_fast_when_synced_head_mismatches(
        monkeypatch, tmp_path):
    heads = iter(["a" * 40, "b" * 40])

    def fake_run(command, **kwargs):
        if command[:2] == ["git", "rev-parse"] and command[2] == "HEAD":
            return next(heads)
        if command[:2] == ["git", "rev-parse"]:
            return "c" * 40
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(RuntimeError, match="after the sync"):
        merge_exec.sync_base_checkout(tmp_path, "main")


def test_sync_base_checkout_lock_path_is_the_shared_state_dir_file(
    tmp_path,
):
    # Issue #149: the SAME lock file the ExecStartPre flock in the
    # service template uses (the shared state dir, never a per-process
    # temp file).
    assert gitops.base_sync_lock_path(tmp_path) == (
        tmp_path / ".orbi" / "base-sync.lock"
    )


def test_sync_base_checkout_fails_fast_while_the_lock_is_held(
    tmp_path,
):
    # Issue #149: two instances may start in the same tick; the
    # Python-side sync must not run git while the ExecStartPre flock
    # (or another Runner's sync) holds the lock — it fails fast with a
    # useful error instead of racing the main worktree.
    lock_path = gitops.base_sync_lock_path(tmp_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(
            RuntimeError, match="base-sync.lock",
        ):
            merge_exec.sync_base_checkout(
                tmp_path, "main", lock_timeout_seconds=0.5,
            )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_sync_base_checkout_releases_the_lock_after_sync(
    monkeypatch, tmp_path,
):
    # Issue #149: the lock is short-lived — released when the sync
    # finishes (success or failure), so the next tick / instance can
    # proceed; no daemon holds it.
    origin = tmp_path / "origin.git"
    origin.mkdir()
    runner.run_command(["git", "init", "--bare", "-b", "main", "."],
                       cwd=origin)
    actor = _clone_origin(origin, "actor")
    runner.run_command(["git", "commit", "--allow-empty", "-m", "base"],
                       cwd=actor)
    runner.run_command(["git", "push", "origin", "HEAD:main"], cwd=actor)
    checkout = _clone_origin(origin, "checkout")
    runner.run_command(["git", "commit", "--allow-empty", "-m", "merged"],
                       cwd=actor)
    runner.run_command(["git", "push", "origin", "HEAD:main"], cwd=actor)

    merge_exec.sync_base_checkout(checkout, "main")

    # After the sync the lock is free: a non-blocking probe acquires
    # and releases it immediately.
    lock_path = gitops.base_sync_lock_path(checkout)
    probe = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        fcntl.flock(probe, fcntl.LOCK_UN)
        os.close(probe)


def test_sync_base_checkout_releases_the_lock_on_failure(
    monkeypatch, tmp_path,
):
    # Issue #149: a failed sync (not fast-forwardable) must still
    # release the lock — the kernel releases it on process exit, but
    # the Runner stays alive and the next tick must not inherit a
    # stuck lock.
    origin = tmp_path / "origin.git"
    origin.mkdir()
    runner.run_command(["git", "init", "--bare", "-b", "main", "."],
                       cwd=origin)
    actor = _clone_origin(origin, "actor")
    runner.run_command(["git", "commit", "--allow-empty", "-m", "base"],
                       cwd=actor)
    runner.run_command(["git", "push", "origin", "HEAD:main"], cwd=actor)
    checkout = _clone_origin(origin, "checkout")
    runner.run_command(["git", "commit", "--allow-empty", "-m", "drift"],
                       cwd=checkout)
    runner.run_command(["git", "commit", "--allow-empty", "-m", "ahead"],
                       cwd=actor)
    runner.run_command(["git", "push", "origin", "HEAD:main"], cwd=actor)

    with pytest.raises(RuntimeError, match="cannot fast-forward"):
        merge_exec.sync_base_checkout(checkout, "main")

    lock_path = gitops.base_sync_lock_path(checkout)
    probe = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        fcntl.flock(probe, fcntl.LOCK_UN)
        os.close(probe)


# ---------------------------------------------------------------------------
# fetch_base_ref (Issue #171: every shared-ref fetch under one lock)
# ---------------------------------------------------------------------------

def _lock_held_during_fetch(checkout: Path, inner=None) -> list[bool]:
    """Spy on run_command: while the fetch runs, probe whether the
    base-sync lock is held (a non-blocking acquire must fail).

    ``inner`` is what the fetch resolves to after the probe: the real
    ``run_command`` by default (real-git tests), or a no-op fake for
    the non-git tmp_path tests.
    """
    held: list[bool] = []
    if inner is None:
        inner = runner.run_command

    def spy(command, **kwargs):
        if command[:3] == ["git", "fetch", "origin"]:
            held.append(_probe_held(checkout))
        return inner(command, **kwargs)

    return spy, held


def _probe_held(checkout: Path) -> bool:
    """True while the base-sync lock is held: a non-blocking probe
    acquire fails; False (and the probe releases) when it is free."""
    lock_path = gitops.base_sync_lock_path(checkout)
    probe = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        fcntl.flock(probe, fcntl.LOCK_UN)
        os.close(probe)


def _lock_free(checkout: Path) -> None:
    """A non-blocking probe acquires and releases the lock immediately."""
    assert _probe_held(checkout) is False


def test_fetch_base_ref_updates_the_remote_tracking_ref(monkeypatch, tmp_path):
    # Issue #171: the shared fetch helper updates origin/<base> ...
    origin = tmp_path / "origin.git"
    origin.mkdir()
    runner.run_command(["git", "init", "--bare", "-b", "main", "."],
                       cwd=origin)
    actor = _clone_origin(origin, "actor")
    runner.run_command(["git", "commit", "--allow-empty", "-m", "base"],
                       cwd=actor)
    runner.run_command(["git", "push", "origin", "HEAD:main"], cwd=actor)
    checkout = _clone_origin(origin, "checkout")
    runner.run_command(["git", "commit", "--allow-empty", "-m", "ahead"],
                       cwd=actor)
    runner.run_command(["git", "push", "origin", "HEAD:main"], cwd=actor)
    remote_head = runner.run_command(
        ["git", "rev-parse", "HEAD"], cwd=actor,
    )

    runner.fetch_base_ref(checkout, "main")

    assert runner.run_command(
        ["git", "rev-parse", "origin/main"], cwd=checkout,
    ) == remote_head


def test_fetch_base_ref_holds_the_base_sync_lock_while_fetching(
    monkeypatch, tmp_path,
):
    # Issue #171: the fetch runs UNDER the same base-sync lock the
    # ExecStartPre flock and sync_base_checkout use — a concurrent
    # probe must not acquire it while the fetch is in flight.
    origin = tmp_path / "origin.git"
    origin.mkdir()
    runner.run_command(["git", "init", "--bare", "-b", "main", "."],
                       cwd=origin)
    actor = _clone_origin(origin, "actor")
    runner.run_command(["git", "commit", "--allow-empty", "-m", "base"],
                       cwd=actor)
    runner.run_command(["git", "push", "origin", "HEAD:main"], cwd=actor)
    checkout = _clone_origin(origin, "checkout")

    spy, held = _lock_held_during_fetch(checkout)
    monkeypatch.setattr(seam, "run_command", spy)
    runner.fetch_base_ref(checkout, "main")

    assert held == [True]
    _lock_free(checkout)


def test_fetch_base_ref_fetches_in_the_given_worktree(
    monkeypatch, tmp_path,
):
    # Issue #171: the Runner verifies from the TASK WORKTREE (a
    # different worktree sharing the same common dir); the fetch runs
    # there (updating the shared refs/remotes/origin/<base>) while the
    # lock is still the deployment checkout's shared-state-dir lock.
    origin = tmp_path / "origin.git"
    origin.mkdir()
    runner.run_command(["git", "init", "--bare", "-b", "main", "."],
                       cwd=origin)
    actor = _clone_origin(origin, "actor")
    runner.run_command(["git", "commit", "--allow-empty", "-m", "base"],
                       cwd=actor)
    runner.run_command(["git", "push", "origin", "HEAD:main"], cwd=actor)
    checkout = _clone_origin(origin, "checkout")
    worktree = tmp_path / "worktree"
    runner.run_command(
        ["git", "worktree", "add", str(worktree), "--detach",
         "origin/main"],
        cwd=checkout,
    )
    runner.run_command(["git", "commit", "--allow-empty", "-m", "ahead"],
                       cwd=actor)
    runner.run_command(["git", "push", "origin", "HEAD:main"], cwd=actor)
    remote_head = runner.run_command(
        ["git", "rev-parse", "HEAD"], cwd=actor,
    )

    spy, held = _lock_held_during_fetch(checkout)
    monkeypatch.setattr(seam, "run_command", spy)
    runner.fetch_base_ref(checkout, "main", cwd=worktree)

    assert held == [True]
    # The fetch ran in the worktree: ITS view of the shared ref moved.
    assert runner.run_command(
        ["git", "rev-parse", "origin/main"], cwd=worktree,
    ) == remote_head
    _lock_free(checkout)


def test_fetch_base_ref_fails_fast_while_the_lock_is_held(tmp_path):
    # Issue #171: a lock timeout is a fail-fast error with the scene
    # (lock path, timeout) — never a silent skip or a lock bypass.
    lock_path = gitops.base_sync_lock_path(tmp_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(
            RuntimeError, match="base-sync.lock",
        ):
            runner.fetch_base_ref(
                tmp_path, "main", lock_timeout_seconds=0.5,
            )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_fetch_base_ref_propagates_fetch_errors_unchanged(
    monkeypatch, tmp_path,
):
    # Issue #171: a real fetch/network/ref error must propagate
    # fail-fast (the CalledProcessError with its stderr), never be
    # swallowed or retried silently.
    error = subprocess.CalledProcessError(
        128, ["git", "fetch", "origin", "main"],
        stderr="fatal: cannot lock ref 'refs/remotes/origin/main'",
    )

    def fake_run(command, **kwargs):
        raise error

    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(subprocess.CalledProcessError):
        runner.fetch_base_ref(tmp_path, "main")


def test_fetch_base_ref_releases_the_lock_on_fetch_failure(
    monkeypatch, tmp_path,
):
    # Issue #171: a failed fetch must still release the lock — the
    # next fetch (any Runner, any Pi session) must not inherit a stuck
    # lock.
    def fake_run(command, **kwargs):
        raise subprocess.CalledProcessError(
            128, command, stderr="fatal: unable to access",
        )

    monkeypatch.setattr(seam, "run_command", fake_run)
    with pytest.raises(subprocess.CalledProcessError):
        runner.fetch_base_ref(tmp_path, "main")

    _lock_free(tmp_path)


# ---------------------------------------------------------------------------
# review_and_merge_if_clean (the delivery step's review round)
# ---------------------------------------------------------------------------

def _pass_verdict_text(head="h1"):
    return "REVIEW_VERDICT " + json.dumps({
        "verdict": "pass", "head": head, "blockers": 0, "majors": 0,
        "minors": 0, "findings": [],
    })


def _findings_verdict_text(head="h1"):
    return "REVIEW_VERDICT " + json.dumps({
        "verdict": "findings", "head": head, "blockers": 1, "majors": 0,
        "minors": 0,
        "findings": [{"level": "Blocker", "location": "a.py:1", "note": "x"}],
    })


def _pr():
    return {"number": 4, "url": "u", "base_ref": "main", "base_oid": "b1",
            "head_ref": "h", "head_oid": "h1"}


_REVIEW_BODY_SHA = "0" * 64


def _review_session(text, body_sha=_REVIEW_BODY_SHA):
    """The review session result (Issue #1626): stdout plus body hash."""
    return pi_session.ReviewSessionResult(
        output=text, issue_body_sha256=body_sha,
    )


def _review_merge_config(tmp_path):
    return config_domain.RunnerConfig(
        repo_dir=tmp_path, deploy_home=tmp_path, base_branch="main",
        base_sha="b1", run_id="a1b2c3d4",
    )


def _seed_run_state(worktree: Path, **extra) -> None:
    """A valid run state file (the claim-time write every real
    delivery carries before the review loop runs)."""
    state = {
        "run_id": "a1b2c3d4",
        "issue": 4,
        "repo": "owner/repo",
        "branch": "branch",
        "worktree": str(worktree),
    }
    state.update(extra)
    (worktree / ".orbi").mkdir(parents=True, exist_ok=True)
    (worktree / ".orbi" / "run-state.json").write_text(
        json.dumps(state) + "\n", encoding="utf-8",
    )


def _scene(**overrides):
    """The recovered resume scene the round budget reads (Issue #788).

    The recovered value is the parsed `Scene` plus the comment's
    `createdAt` beside it (Issue #2053): `review_round` counts the
    COMPLETED rounds and `scene_at` is the scene comment's
    `createdAt` the #483 human-recovery reset compares.
    """
    scene_at = overrides.pop("scene_at", "2026-09-13T00:00:00Z")
    fields = {
        "run_id": "a1b2c3d4", "base_branch": "main", "base_sha": "b1",
        "pr_url": "u", "external": "", "review_round": 0,
        "base_advance_round": 0,
    }
    fields.update(overrides)
    return run_state.ResumeScene(
        parsed=scene.Scene(**fields), scene_at=scene_at,
    )


def _next_tick_scene(recovered, report):
    """The scene the NEXT tick reads back from the failure comment.

    The bumped unknown-verdict-head counter is not a key on the scene, so
    the failure comment's scene block is its only record (Issue #2053).
    """
    block = review_merge.failure_scene_block(recovered, _pr()["url"], report)
    return run_state.ResumeScene(
        parsed=scene.parse(block), scene_at=recovered.scene_at,
    )


def test_failure_scene_block_matches_the_pre_2053_block():
    """Issue #2053: the failure comment's scene block is byte-identical to
    the one before the change, so nothing a reader derives from it moves.

    A failure that does NOT bump the unknown-verdict-head counter still
    re-states the counter the recovered scene already carried: that block
    is what ends the #825 identical-failure streak and what stamps the
    scene comment's `createdAt` the #483 recovery reset compares. A bump
    this tick wins over the recovered value; zero everywhere writes no
    block at all.
    """
    url = _pr()["url"]
    recovered = _scene(verdict_head_unknown_round=1)
    assert review_merge.failure_scene_block(
        recovered, url, review_merge.RoundReport(review_round=3),
    ) == scene.render(dataclasses.replace(recovered.parsed, pr_url=url))
    assert scene.parse(review_merge.failure_scene_block(
        _scene(verdict_head_unknown_round=2), url,
        review_merge.RoundReport(verdict_head_unknown_round=3),
    )).verdict_head_unknown_round == 3
    assert review_merge.failure_scene_block(
        _scene(), url, review_merge.RoundReport(review_round=3),
    ) is None


@pytest.fixture()
def budget_review_env(monkeypatch):
    """freeze/run_review stubs shared by the scene-budget tests (Issue
    #788): one patch site, a mutable cell per test — tests set
    `env["verdict"]` before acting.

    `env["live"]` is the activity frame the fake review session feeds
    through its progress callback (None: no callback), and `env["calls"]`
    carries the fake gh commands, so a test can read what the round
    published (Issue #1613: the progress comment's `tests` field).
    """
    env = {"frozen": _pr(), "verdict": _pass_verdict_text(), "live": None,
           "calls": []}
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: env["frozen"])

    def fake_run_review(*args, **kwargs):
        callback = kwargs.get("progress")
        if env["live"] is not None and callback is not None:
            callback(env["live"])
        return _review_session(env["verdict"])

    monkeypatch.setattr(pi_session, "run_review", fake_run_review)
    env["calls"] = make_fake_gh(monkeypatch)[0]
    return env


def test_review_and_merge_human_decision_stops_without_fix_round(
        budget_review_env, monkeypatch, tmp_path,
):
    calls = []
    verdict = "REVIEW_VERDICT " + json.dumps({
        "verdict": "blocked_on_human_decision", "head": "h1",
        "blockers": 0, "majors": 1, "minors": 0,
        "findings": [{"level": "Major", "location": "PR round comments",
                      "note": "same failure repeated in 2 consecutive rounds",
                      "fix": "decide which address source is authoritative"}],
    })
    budget_review_env["verdict"] = verdict
    monkeypatch.setattr(seam, "comment_issue",
                        lambda *a, **k: calls.append(("issue", k["body"])))
    with pytest.raises(runner.HumanDecisionRequired) as raised:
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=_scene(),
        )
    assert calls == []
    assert "same failure repeated" in str(raised.value)
    assert "decide which address source is authoritative" in str(raised.value)


def test_review_round_live_progress_keeps_the_ci_check_status(
        budget_review_env, tmp_path,
):
    """Issue #1613: the review round's LIVE progress PATCHes keep the
    round's PR CI test status — the field the user watches while the
    session runs must not fall back to `-`, dropping the `passed` the
    round's own ensure just published."""
    budget_review_env["live"] = {"phase": "test", "action": "bash",
                                 "result": None, "model_wait": False}
    budget_review_env["verdict"] = "REVIEW_VERDICT " + json.dumps({
        "verdict": "blocked_on_human_decision", "head": "h1",
        "blockers": 0, "majors": 1, "minors": 0,
        "findings": [{"level": "Major", "location": "PR round comments",
                      "note": "decide", "fix": "decide it"}],
    })

    with pytest.raises(runner.HumanDecisionRequired):
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=_scene(),
            checks=[{"name": "tests", "status": "COMPLETED",
                     "conclusion": "SUCCESS"}],
        )

    # The round's ensure (POST) and its live heartbeat (PATCH) are the
    # only body-carrying gh writes on this path.
    bodies = [
        command[command.index("--field") + 1][len("body="):]
        for command in budget_review_env["calls"]
        if "--method" in command
    ]
    assert len(bodies) == 2, bodies
    assert all("- tests: passed" in body for body in bodies)
    assert not any("- tests: -" in body for body in bodies)


def test_review_and_merge_skips_ai_merged_when_issue_blocked(
        budget_review_env, monkeypatch, tmp_path):
    """Issue #1504: when the gate refuses because the Issue carries
    `ai-blocked`, the caller stops the round without adding `ai-merged`
    (or any other label) and without touching the PR."""
    calls = []

    def blocked_gate(*a, **k):
        raise merge_exec.MergeBlockedByIssueLabel(
            "Issue #4 is labelled ai-blocked; not merged"
        )

    monkeypatch.setattr(seam, "merge_gate", blocked_gate)
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(list(labels)),
    )
    monkeypatch.setattr(seam, "comment_issue", lambda *a, **k: None)
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
    )
    assert merged is False
    assert calls == []


def test_review_and_merge_clean_verdict_merges_and_labels_merged(
        monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(seam, "issue_labels", lambda *a, **k: [
            "ai-ready", "ai-pr-opened",
        ],
    )
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [],
    )
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(pi_session, "run_review", lambda *a, **k: _review_session(_pass_verdict_text()))
    monkeypatch.setattr(
        merge_exec, "merge_gate", lambda *a, **k: {**_pr(), "merged": True},
    )
    monkeypatch.setattr(
        merge_exec, "confirm_merged",
        lambda *a, **k: {"state": "MERGED", "merge_commit": "m1"},
    )
    monkeypatch.setattr(merge_exec, "sync_base_checkout",
                        lambda *a, **k: calls.append("sync"))
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(
            ("labels", list(labels))),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("comment", k.get("body"))),
    )
    _gh_calls, posted = make_fake_gh(monkeypatch)
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task",
        priority="normal",
        scene=_scene(),
    )
    assert merged is True
    assert "sync" in calls
    # Issue #2426: the terminal is ONE whole-set replacement that clears
    # the opened-PR state and the ready queue entry (#1526), so the Issue
    # ends `ai-merged` ALONE.
    assert [c[1] for c in calls if c[0] == "labels"] == [["ai-merged"]]
    comments = [c[1] for c in calls if c[0] == "comment"]
    receipts = [body for body in comments if "Orbi merged PR: u" in body]
    assert len(receipts) == 1, comments
    comment = receipts[0]
    # Issue #1857: the merged receipt and the label transition it makes
    # are byte-identical to the pre-move golden — a moved merge execution
    # must not reword a comment or reorder a label patch.
    assert comment == closeout_golden()["merged-comment"]
    assert json.dumps(
        [c[1] for c in calls if c[0] == "labels"], indent=2,
    ) == closeout_golden()["merged-labels"]
    assert "merge_commit=m1" in comment
    assert "review_rounds=1" in comment
    # Issue #833: the merge record carries the merged-as-is fact — the
    # external commit count and the PR's total commit count.
    assert "external_commits=" in comment
    assert "commits=" in comment
    assert "<!-- orbi:run=a1b2c3d4 -->" in comment
    # Issue #1858: the merged milestone folds into the run's LIVE progress
    # comment as `key: value` rows, and `progress_display` renders a known
    # key under its localised label (`review_rounds` -> 评审轮次). The round
    # count keeps that row: a renamed raw `rounds` row would silently drop
    # the field from the progress comment (the golden trace skips the
    # progress writes, so the milestone is asserted here).
    milestone = [body for body in posted if "Orbi: merged" in body]
    assert len(milestone) == 1
    assert "- review_rounds: 1\n" in milestone[0]
    # Delivery labels land before the local checkout sync: a sync
    # failure must not rewrite a landed merge as ai-blocked.
    assert calls.index(("labels", ["ai-merged"])) < calls.index("sync")
    # Issue #1660: the review/merge phase PATCHes the run's LIVE progress
    # comment, so the round's context and publisher carry the bound
    # message language: a zh-bound delivery renders the header and the
    # field labels in Chinese, while the hidden block that identifies the
    # comment stays verbatim.
    posted.clear()
    zh_config = config_domain.RunnerConfig(
        repo_dir=tmp_path, deploy_home=tmp_path, base_branch="main",
        base_sha="b1", run_id="a1b2c3d4", message_language="zh",
    )
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", zh_config, "owner/repo", 4,
        title="Review task", priority="normal", scene=_scene(),
    ) is True
    zh_progress = [body for body in posted if "orbi:progress:v1" in body]
    assert zh_progress, "the round published its live progress comment"
    for body in zh_progress:
        assert "**Orbi 进度**" in body
        assert "- 角色: 评审" in body
        assert "**Orbi progress**" not in body
        assert body.startswith("<!-- orbi:run=a1b2c3d4 -->")


def _merged_round(monkeypatch, tmp_path, *, gate, state="MERGED",
                  close=None, verdict=None):
    """Drive one round whose merge result is `gate` (Issues #1801, #1858).

    Returns the round's answer and ONE ordered list of every write the
    round made — the gh commands, the label edits and the Issue
    comments — so their order is assertable. Every patch goes through the
    `seam` fan-out, which adds no per-module patch site (Issue #789).
    `verdict` is the review session's verdict text (a clean pass when
    omitted), so a findings or human-decision round reuses the same world.
    """
    monkeypatch.setattr(seam, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(
        seam, "run_review",
        lambda *a, **k: _review_session(
            _pass_verdict_text() if verdict is None else verdict,
        ),
    )
    monkeypatch.setattr(seam, "merge_gate", gate)
    monkeypatch.setattr(
        seam, "confirm_merged",
        lambda *a, **k: {"state": state, "merge_commit": "m1"},
    )
    monkeypatch.setattr(seam, "sync_base_checkout", lambda *a, **k: None)
    if close is not None:
        monkeypatch.setattr(seam, "close_issue", close)
    # The fake gh call list IS the event list: the close command lands in
    # it, so the label, the record and the close need one shared order.
    events, _posted = make_fake_gh(monkeypatch)
    # Issue #2426: a label change is ONE whole-set replacement, so the
    # event list carries the set the transition wrote.
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: events.append(
            ("labels", list(labels))),
    )
    monkeypatch.setattr(
        seam, "comment_issue",
        lambda *a, **k: events.append(("comment", k.get("body"))),
    )
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
    )
    return merged, events


def _close_calls(events):
    return [
        index for index, call in enumerate(events)
        if isinstance(call, list)
        and call[0] == "gh" and call[1] == "issue" and call[2] == "close"
    ]


def test_review_and_merge_closes_the_issue_of_a_landed_unmerged_merge(
        monkeypatch, tmp_path):
    """Issue #1801 (orbi-cloud PR #2652): `gh pr merge` fails with a 5xx
    and the reviewed head still landed on origin/<base>, so the PR reads
    OPEN with `mergedAt: null` — GitHub never closes the Issue through the
    PR's closing keyword. The merged path closes it itself, after the
    `ai-merged` label and the merged record naming the commit that landed.
    """
    merged, events = _merged_round(
        monkeypatch, tmp_path, state="OPEN",
        gate=lambda *a, **k: {**_pr(), "merged": True},
    )
    assert merged is True
    close_at = _close_calls(events)
    assert len(close_at) == 1
    assert events[close_at[0]] == [
        "gh", "issue", "close", "4", "--repo", "owner/repo",
    ]
    # The label and the merged record name the landed commit, and both
    # land BEFORE the close: the merge is recorded first, its bookkeeping
    # second.
    labelled_at = [
        index for index, call in enumerate(events)
        if isinstance(call, tuple)
        and call[0] == "labels" and call[1] == ["ai-merged"]
    ]
    assert len(labelled_at) == 1
    commented_at = [
        index for index, call in enumerate(events)
        if isinstance(call, tuple) and call[0] == "comment"
    ]
    assert len(commented_at) == 1
    record = events[commented_at[0]][1]
    assert record.splitlines()[0] == "<!-- orbi:run=a1b2c3d4 -->"
    assert "merge_commit=m1" in record
    assert labelled_at[0] < commented_at[0] < close_at[0]


def test_review_and_merge_keeps_the_merged_fact_when_the_close_fails(
        monkeypatch, tmp_path, caplog):
    """Issue #1801: the close is bookkeeping of an already landed merge —
    a failing `gh issue close` is journaled and never rewrites the merged
    fact (the `ai-merged` label, the merged record and the round's merged
    answer all stay)."""
    def failing_close(*args, **kwargs):
        raise subprocess.CalledProcessError(
            1, ["gh", "issue", "close"], stderr="HTTP 502: Bad Gateway",
        )

    with caplog.at_level("ERROR"):
        merged, events = _merged_round(
            monkeypatch, tmp_path, state="OPEN",
            gate=lambda *a, **k: {**_pr(), "merged": True},
            close=failing_close,
        )
    assert merged is True
    assert any(
        isinstance(call, tuple) and call[0] == "labels"
        and call[1] == ["ai-merged"]
        for call in events
    )
    record = [
        call[1] for call in events
        if isinstance(call, tuple) and call[0] == "comment"
    ][0]
    assert "merge_commit=m1" in record
    assert "issue_close_failed" in caplog.text


def test_review_and_merge_normal_merge_leaves_the_close_to_github(
        monkeypatch, tmp_path):
    """Issue #1801 acceptance 2: a PR GitHub marks MERGED keeps today's
    path — the `Fixes #N` keyword closes the Issue, so the engine issues
    no extra close call."""
    merged, events = _merged_round(
        monkeypatch, tmp_path,
        gate=lambda *a, **k: {**_pr(), "merged": True},
    )
    assert merged is True
    assert _close_calls(events) == []


def test_review_and_merge_skips_checkout_sync_for_a_locked_engine_source(
        monkeypatch, tmp_path):
    """Issue #535: when the delivery checkout IS the engine source (the
    dogfood layout, repo_dir == deploy_home) and the engine channel is
    locked (not the plain main track), the post-merge fast-forward to
    origin/<base_branch> must not break the lock — the next tick's
    ExecStartPre engine sync owns that checkout instead."""
    calls = []
    monkeypatch.setattr(seam, "issue_labels", lambda *a, **k: [
            "ai-ready", "ai-pr-opened",
        ],
    )
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [],
    )
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(pi_session, "run_review", lambda *a, **k: _review_session(_pass_verdict_text()))
    monkeypatch.setattr(
        merge_exec, "merge_gate", lambda *a, **k: {**_pr(), "merged": True},
    )
    monkeypatch.setattr(
        merge_exec, "confirm_merged",
        lambda *a, **k: {"state": "MERGED", "merge_commit": "m1"},
    )
    monkeypatch.setattr(merge_exec, "sync_base_checkout",
                        lambda *a, **k: calls.append("sync"))
    monkeypatch.setattr(seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(("labels", list(labels))),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("comment", k.get("body"))),
    )
    make_fake_gh(monkeypatch)
    config = _review_merge_config(tmp_path)
    config = dataclasses.replace(config, deploy_home=config.repo_dir)
    config = dataclasses.replace(config, engine_source_track="tag:v0.4.2")
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", config,
        "owner/repo", 4, title="Review task",
        priority="normal",
        scene=_scene(),
    )
    assert merged is True
    assert "sync" not in calls


def test_review_and_merge_skips_checkout_sync_for_split_deployment(
        monkeypatch, tmp_path, caplog):
    """A delivery checkout separate from deploy_home is not the checkout
    loaded by the next timer tick, so merge closeout must not sync it."""
    calls = []
    caplog.set_level("INFO")
    monkeypatch.setattr(seam, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(seam, "run_review", lambda *a, **k: _review_session(_pass_verdict_text()))
    monkeypatch.setattr(
        seam, "merge_gate", lambda *a, **k: {**_pr(), "merged": True},
    )
    monkeypatch.setattr(
        seam, "confirm_merged",
        lambda *a, **k: {"state": "MERGED", "merge_commit": "m1"},
    )
    monkeypatch.setattr(
        seam, "sync_base_checkout", lambda *a, **k: calls.append("sync"),
    )
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    monkeypatch.setattr(seam, "comment_issue", lambda *a, **k: None)
    make_fake_gh(monkeypatch)
    config = dataclasses.replace(
        _review_merge_config(tmp_path), deploy_home=tmp_path / "deploy",
    )

    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", config, "owner/repo", 4,
        title="Review task", priority="normal", scene=_scene(),
    ) is True
    assert calls == []
    assert "base_checkout_sync_skipped" in caplog.text
    assert "reason=repo_dir_is_not_deploy_home" in caplog.text


def test_review_and_merge_fix_round_clears_live_delivery_labels(
        monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(seam, "issue_labels", lambda *a, **k: [
        "ai-ready", "ai-in-progress", "ai-fix-needed",
    ])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(pi_session, "run_review", lambda *a, **k: _review_session(_pass_verdict_text()))
    monkeypatch.setattr(
        merge_exec, "merge_gate", lambda *a, **k: {**_pr(), "merged": True},
    )
    monkeypatch.setattr(
        merge_exec, "confirm_merged",
        lambda *a, **k: {"state": "MERGED", "merge_commit": "m1"},
    )
    monkeypatch.setattr(merge_exec, "sync_base_checkout", lambda *a, **k: None)
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(list(labels)),
    )
    monkeypatch.setattr(seam, "comment_issue", lambda *a, **k: None)
    make_fake_gh(monkeypatch)

    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
    scene=_scene(),
    ) is True
    # Issue #2426: every state label goes in ONE whole-set replacement, so
    # the Issue carries ai-merged alone.
    assert calls == [["ai-merged"]]


def test_review_and_merge_defers_a_head_pushed_in_the_same_tick(
        monkeypatch, tmp_path, caplog):
    """Issue #82/#1626: the review session fixes findings in the same
    session and pushes the task branch, so the head the verdict covers is
    NEWER than the frozen head. The PR is RE-FROZEN before the gate, but a
    head pushed in this tick is never merged in this tick: the round
    records the pass (verdict-covered re-frozen head) and defers. The next
    tick with the same head and Issue body merges without a session."""
    calls = []
    frozen = _pr()
    fixed = {**_pr(), "head_oid": "h2"}
    # Round 1: freeze h1 (start), re-freeze h2 (the pushed fix).
    # Round 2: freeze h2 (start), re-freeze h2 (merge-only resume).
    heads = iter([frozen, fixed, fixed, fixed])
    review_calls = []
    _seed_run_state(tmp_path)

    def fake_freeze(*a, **k):
        return next(heads)

    monkeypatch.setattr(review_merge, "freeze_pr", fake_freeze)
    monkeypatch.setattr(
        seam, "issue_comments", lambda *a, **k: [{
            "id": 7, "body": progress_comment_body("a1b2c3d4"),
        }],
    )

    # The verdict carries the FIXED head (the reviewer re-emits it for
    # the pushed fix, Issue #591): the merge binds it to the re-frozen
    # head, not the frozen one.
    def fake_review(*a, **k):
        review_calls.append(1)
        return _review_session(_pass_verdict_text(head="h2"))

    monkeypatch.setattr(pi_session, "run_review", fake_review)

    def fake_gate(worktree, pr, base_branch, *, repo_dir, **_kwargs):
        calls.append(("gate", pr["head_oid"], repo_dir))
        return {**pr, "merged": True}

    monkeypatch.setattr(merge_exec, "merge_gate", fake_gate)
    monkeypatch.setattr(
        merge_exec, "confirm_merged",
        lambda *a, **k: {"state": "MERGED", "merge_commit": "m1"},
    )
    monkeypatch.setattr(merge_exec, "sync_base_checkout", lambda *a, **k: None)
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    monkeypatch.setattr(seam, "comment_issue", lambda *a, **k: None)
    caplog.set_level("INFO")
    # Issue #2304: the run's progress comment exists, so the deferral can
    # say which commit's checks it waits for.
    api_calls = make_fake_gh(monkeypatch, comments=[{
        "id": 7, "body": progress_comment_body("a1b2c3d4"),
    }])[0]
    config = _review_merge_config(tmp_path)
    deferred = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", config, "owner/repo", 4,
        title="Review task", priority="normal", scene=_scene(),
    )
    assert deferred is False
    # A head pushed in this tick is never merged in this tick: the gate
    # did not run and the pass is recorded for a later merge-only tick.
    assert calls == []
    # The pushed head — whose CI has not even registered yet — is what the
    # Issue says Orbi waits for.
    waiting = [body for body in patched_comment_bodies(api_calls)
               if "waiting-checks" in body]
    assert len(waiting) == 1
    assert "Waiting for checks on commit h2:" in waiting[0]
    assert "automatically once they pass" in waiting[0]
    assert "next tick" not in waiting[0].lower()
    assert review_wait.read_reviewed(tmp_path) == ("h2", _REVIEW_BODY_SHA)
    # ...and the head advance is logged for the journal.
    assert "review_head_advanced" in caplog.text
    assert "frozen=h1" in caplog.text
    assert "reviewed=h2" in caplog.text
    # The verdict-covered fix head is the engine's own push (Issue
    # #833): it is recorded as such for the merge record.
    assert review_merge.read_pushed_head(tmp_path) == "h2"

    # The next tick (same head, same Issue body) is a merge-only resume:
    # no session, and the gate runs against the pushed head.
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", config, "owner/repo", 4,
        title="Review task", priority="normal", scene=_scene(),
        review_record=review_wait.read_reviewed(tmp_path),
        issue_body_sha256=_REVIEW_BODY_SHA,
    )
    assert merged is True
    assert len(review_calls) == 1
    assert calls == [("gate", "h2", tmp_path)]


def test_review_and_merge_verdict_head_mismatch_real_commit_is_recoverable(
        monkeypatch, tmp_path):
    """A mismatched head that is a real commit represents a branch race."""
    gate = Mock()
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(
        pi_session, "run_review",
        lambda *a, **k: _review_session(_pass_verdict_text(head="other-real-commit")),
    )
    monkeypatch.setattr(merge_exec, "merge_gate", gate)
    make_fake_gh(monkeypatch)
    monkeypatch.setattr(
        seam, "run_command",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0),
    )
    alternate_scene = _scene()
    report = review_merge.RoundReport()
    with pytest.raises(ValueError, match="head"):
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=alternate_scene, report=report,
        )
    assert alternate_scene.parsed.verdict_head_unknown_round == 0
    assert report.verdict_head_unknown_round == 0
    assert gate.called is False


def test_review_and_merge_unknown_verdict_head_retries_then_is_terminal(
        monkeypatch, tmp_path, caplog):
    """A model-invented object gets two recovery attempts per review run."""
    gate = Mock()
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(seam, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(
        seam, "run_review",
        lambda *a, **k: _review_session(_pass_verdict_text(head="unknown-object")),
    )
    monkeypatch.setattr(seam, "merge_gate", gate)
    make_fake_gh(monkeypatch)
    monkeypatch.setattr(
        seam, "run_command",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1),
    )
    caplog.set_level("WARNING")
    recovered_scene = _scene()
    report = review_merge.RoundReport()
    with pytest.raises(ValueError, match="unknown-head attempt 1/3"):
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=recovered_scene, report=report,
        )
    assert report.verdict_head_unknown_round == 1
    recovered_scene = _next_tick_scene(recovered_scene, report)
    report = review_merge.RoundReport()
    with pytest.raises(ValueError, match="unknown-head attempt 2/3"):
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=recovered_scene, report=report,
        )
    assert report.verdict_head_unknown_round == 2
    recovered_scene = _next_tick_scene(recovered_scene, report)
    report = review_merge.RoundReport()
    with pytest.raises(runner.UnrecoverableDeliveryError, match="unknown object"):
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=recovered_scene, report=report,
        )
    assert report.verdict_head_unknown_round == 3
    assert "review_verdict_head_unknown" in caplog.text
    assert "verdict_head=unknown-object" in caplog.text
    assert gate.called is False


def test_unknown_verdict_head_budget_resets_after_clean_review_round(
        monkeypatch, tmp_path):
    """A later unknown head starts a fresh budget after findings recover."""
    calls = []
    verdict = {"text": _pass_verdict_text(head="unknown-object")}
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(seam, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(
        seam, "run_review", lambda *a, **k: _review_session(verdict["text"]),
    )
    monkeypatch.setattr(
        seam, "run_command",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 1),
    )
    monkeypatch.setattr(seam, "comment_issue",
                        lambda *a, **k: calls.append(k["body"]))
    monkeypatch.setattr(failure_report, "comment_pr", lambda *a, **k: None)
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    make_fake_gh(monkeypatch)
    # Keep the GitHub fake while making the repository object probe fail.
    gh_run_command = runner.run_command
    def fake_run_command(command, **kwargs):
        if "cat-file" in command:
            return subprocess.CompletedProcess(command, 1)
        return gh_run_command(command, **kwargs)
    monkeypatch.setattr(seam, "run_command", fake_run_command)
    config = _review_merge_config(tmp_path)
    recovered_scene = _scene()
    report = review_merge.RoundReport()

    with pytest.raises(ValueError, match="unknown-head attempt 1/3"):
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", config, "owner/repo", 4,
            title="Review task", priority="normal", scene=recovered_scene,
            report=report,
        )
    assert report.verdict_head_unknown_round == 1

    verdict["text"] = _findings_verdict_text()
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", config, "owner/repo", 4,
        title="Review task", priority="normal",
        scene=_next_tick_scene(recovered_scene, report),
    ) is False
    # The next tick reads the completed round's scene, which resets the
    # per-review-run unknown-head budget.
    next_scene = run_state.parse_pr_comment(calls[-1])
    assert next_scene.verdict_head_unknown_round == 0

    verdict["text"] = _pass_verdict_text(head="unknown-object")
    retry_report = review_merge.RoundReport()
    with pytest.raises(ValueError, match="unknown-head attempt 1/3"):
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", config, "owner/repo", 4,
            title="Review task", priority="normal",
            scene=run_state.ResumeScene(parsed=next_scene),
            report=retry_report,
        )
    assert retry_report.verdict_head_unknown_round == 1


def test_review_and_merge_clean_verdict_without_head_advance_keeps_frozen_head(
        monkeypatch, tmp_path, caplog):
    """Issue #82: when the review session did not push (clean PR,
    nothing to fix), the re-freeze returns the same head and the merge
    gate runs against it unchanged (no head-advance log)."""
    calls = []
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [],
    )
    monkeypatch.setattr(pi_session, "run_review", lambda *a, **k: _review_session(_pass_verdict_text()))

    def fake_gate(worktree, pr, base_branch, *, repo_dir, **_kwargs):
        calls.append(("gate", pr["head_oid"], repo_dir))
        return {**pr, "merged": True}

    monkeypatch.setattr(merge_exec, "merge_gate", fake_gate)
    monkeypatch.setattr(
        merge_exec, "confirm_merged",
        lambda *a, **k: {"state": "MERGED", "merge_commit": "m1"},
    )
    monkeypatch.setattr(merge_exec, "sync_base_checkout", lambda *a, **k: None)
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    monkeypatch.setattr(seam, "comment_issue", lambda *a, **k: None)
    caplog.set_level("INFO")
    make_fake_gh(monkeypatch)
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task",
        priority="normal",
        scene=_scene(),
    )
    assert merged is True
    # ...with the deployment checkout as the lock location (Issue #171).
    assert calls == [("gate", "h1", tmp_path)]
    assert "review_head_advanced" not in caplog.text


def test_review_and_merge_keeps_merged_when_checkout_sync_fails(
        monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(pi_session, "run_review", lambda *a, **k: _review_session(_pass_verdict_text()))
    monkeypatch.setattr(
        merge_exec, "merge_gate", lambda *a, **k: {**_pr(), "merged": True},
    )
    monkeypatch.setattr(
        merge_exec, "confirm_merged",
        lambda *a, **k: {"state": "MERGED", "merge_commit": "m1"},
    )

    def boom(*a, **k):
        raise RuntimeError("deployment checkout cannot fast-forward")

    monkeypatch.setattr(merge_exec, "sync_base_checkout", boom)
    monkeypatch.setattr(seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(("labels", list(labels))),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("comment", k.get("body"))),
    )
    make_fake_gh(monkeypatch)
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task",
        priority="normal",
        scene=_scene(),
    )
    assert merged is True
    assert ("labels", ["ai-merged"]) in calls
    assert any(
        c[0] == "comment" and "Orbi merged PR:" in (c[1] or "")
        for c in calls
    )
    assert not any(
        isinstance(c, tuple) and c[0] == "labels" and c[1] == ["ai-blocked"]
        for c in calls
    )


def test_review_and_merge_findings_labels_fix_needed_and_comments(
        monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(
        pi_session, "run_review", lambda *a, **k: _review_session(_findings_verdict_text()),
    )
    monkeypatch.setattr(merge_exec, "merge_gate", lambda *a, **k:
                        (_ for _ in ()).throw(AssertionError("no merge")))
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("issue", k.get("body"))),
    )
    monkeypatch.setattr(
        failure_report, "comment_pr", lambda *a, **k: calls.append(("pr", k.get("body"))),
    )
    monkeypatch.setattr(seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(("labels", list(labels))),
    )
    make_fake_gh(monkeypatch)
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task",
        priority="normal",
        scene=_scene(),
    )
    assert merged is False
    # The findings are recorded on Issue and PR with the run marker...
    assert calls[0][0] == "issue"
    assert "a.py:1" in calls[0][1]
    assert "<!-- orbi:run=a1b2c3d4 -->" in calls[0][1]
    assert "Orbi review round 1 for PR #4" in calls[0][1]
    assert calls[1][0] == "pr"
    assert "a.py:1" in calls[1][1]
    # Issue #1263: the same round comment is posted to the Issue and the
    # PR, byte for byte (the round counter is read back from it).
    assert calls[0][1] == calls[1][1]
    # ...and the Issue moves to the explicit fix state (the #45 fix loop
    # repairs the same PR; a clean PR is never sent to the Fixer).
    assert calls[2] == ("labels", ["ai-fix-needed"])


def test_review_and_merge_behind_base_labels_fix_needed(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(pi_session, "run_review", lambda *a, **k: _review_session(_pass_verdict_text()))
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            merge_exec.RecoverableMergeGateError(
                "PR #4 head h1 is behind latest remote base origin/main "
                "(b2); absorb the latest base, rerun tests and review, "
                "then retry"
            ),
        ),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("issue", k.get("body"))),
    )
    monkeypatch.setattr(
        failure_report, "comment_pr", lambda *a, **k: calls.append(("pr", k.get("body"))),
    )
    monkeypatch.setattr(seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(("labels", list(labels))),
    )
    make_fake_gh(monkeypatch)
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task",
        priority="normal",
        scene=_scene(),
    )
    assert merged is False
    # A behind head is never merged: the fixer absorbs the latest base.
    # Issue #879: the comment carries the exception's specific cause (the
    # behind-base fact with the origin/<base> SHA) instead of the shared
    # ambiguous sentence, so behind-base is distinguishable from a
    # merge conflict.
    assert "behind latest remote base origin/main (b2)" in calls[0][1]
    assert "behind the latest base or has a merge conflict" not in calls[0][1]
    assert calls[2] == ("labels", ["ai-fix-needed"])

def test_review_gate_comment_outage_never_blocks_fix_needed(
        monkeypatch, tmp_path, caplog):
    """A GitHub comment outage is bypass (Issue #79): the gate still
    moves the Issue to ai-fix-needed. Issue #1263 coverage of the
    publish-failure path."""
    edits = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(
        pi_session, "run_review", lambda *a, **k: _review_session(_pass_verdict_text()))
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            merge_exec.RecoverableMergeGateError(
                "PR #4 head h1 is behind latest remote base origin/main "
                "(b2); absorb the latest base, rerun tests and review, "
                "then retry"
            ),
        ),
    )
    monkeypatch.setattr(
        seam, "comment_issue",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("comments down")),
    )
    monkeypatch.setattr(failure_report, "comment_pr", lambda *a, **k: None)
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: edits.append(list(labels)),
    )
    make_fake_gh(monkeypatch)
    with caplog.at_level("ERROR"):
        merged = review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task",
            priority="normal",
            scene=_scene(),
        )
    assert merged is False
    assert "delivery_ci_evidence_publish_failed" in caplog.text
    assert edits[-1] == ["ai-fix-needed"]


def _install_base_probe(monkeypatch, ancestor: list, *,
                        pr_mergeable: str = "CONFLICTING") -> None:
    """Answer the absorb arm and the gate-time merge-base re-read.

    Issue #1626: the round-start absorb arm reads GitHub's mergeability
    (`gh pr view --json mergeable`), so `pr_mergeable` answers that read.
    `ancestor` is a per-read queue for the gate-time
    `git merge-base --is-ancestor` re-read: one entry per call. True = the
    base is contained; an int is the exit code (1 = behind — real git's
    normal negative, 128 = unreadable — the non-answer `is_ancestor`
    re-raises). The runner's `is_ancestor` resolves the command through
    the same seam, so this drives the REAL gitops check with no
    runner-module patch (the patch ratchet, Issue #789)."""
    make_fake_gh(monkeypatch)
    gh_fake = seam.run_command

    def fake_run(command, **kwargs):
        if (command[0] == "gh" and command[1] == "pr"
                and command[2] == "view"):
            return json.dumps({"mergeable": pr_mergeable})
        if command[0] == "git" and command[1] == "merge-base":
            answer = ancestor.pop(0)
            if answer is True:
                return ""
            raise subprocess.CalledProcessError(
                answer, command, output="", stderr="",
            )
        return gh_fake(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)


def test_review_and_merge_absorb_abandon_is_machine_named(
        monkeypatch, tmp_path, caplog):
    """Issue #877: a round that STARTS behind the base is under the absorb
    contract — it must end with the branch containing origin/<base> or with
    findings reporting the abandoned absorb. A `pass` whose head still lacks
    the base is the silent abandon the gate must NAME in the counted round
    comment (machine-checked), not a generic retry sentence."""
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(seam, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(seam, "run_review",
                        lambda *a, **k: _review_session(_pass_verdict_text()))
    # CONFLICTING at round start (the arm) and still behind at gate time.
    _install_base_probe(monkeypatch, [1])
    monkeypatch.setattr(
        seam, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            merge_exec.RecoverableMergeGateError(
                "PR #4 head h1 is behind latest remote base origin/main "
                "(b2); absorb the latest base, rerun tests and review, "
                "then retry"
            ),
        ),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("issue", k.get("body"))),
    )
    monkeypatch.setattr(
        failure_report, "comment_pr", lambda *a, **k: calls.append(("pr", k.get("body"))),
    )
    monkeypatch.setattr(seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(("labels", list(labels))),
    )
    with caplog.at_level("ERROR"):
        merged = review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task",
            priority="normal",
            scene=_scene(),
        )
    assert merged is False
    # The counted round comment names the machine-checked violation: the
    # session neither merged the base nor reported the abandonment.
    assert "Absorb contract violated (machine-checked)" in calls[0][1]
    assert ("neither merged the base in-session nor reported the abandoned "
            "absorb as findings") in calls[0][1]
    # The next session gets the concrete two-way instruction (Issue #877
    # Expected 1): absorb, or findings stating the attempted-and-abandoned
    # absorb with the reason.
    assert "attempted-and-abandoned absorb" in calls[0][1]
    assert "review_absorb_abandoned" in caplog.text
    assert calls[2] == ("labels", ["ai-fix-needed"])


def test_review_and_merge_unreadable_mergeability_leaves_round_unarmed(
        monkeypatch, tmp_path):
    """Issue #877/#1626: an unreadable mergeability read degrades the arm,
    never invents a violation — the round keeps today's plain recoverable
    comment and the gate's own fresh-fetch ancestor check still guards the
    merge."""
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(seam, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(seam, "run_review",
                        lambda *a, **k: _review_session(_pass_verdict_text()))
    make_fake_gh(monkeypatch)
    gh_fake = seam.run_command

    def fake_run(command, **kwargs):
        if (command[0] == "gh" and command[1] == "pr"
                and command[2] == "view"):
            raise subprocess.CalledProcessError(
                1, command, output="", stderr="gh: not found",
            )
        return gh_fake(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)
    monkeypatch.setattr(
        seam, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            merge_exec.RecoverableMergeGateError(
                "PR #4 head h1 is behind latest remote base origin/main "
                "(b2); absorb the latest base, rerun tests and review, "
                "then retry"
            ),
        ),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("issue", k.get("body"))),
    )
    monkeypatch.setattr(
        failure_report, "comment_pr", lambda *a, **k: calls.append(("pr", k.get("body"))),
    )
    monkeypatch.setattr(seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(("labels", list(labels))),
    )
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task",
        priority="normal",
        scene=_scene(),
    )
    assert merged is False
    assert "behind latest remote base origin/main (b2)" in calls[0][1]
    assert "Absorb contract violated" not in calls[0][1]


def test_review_and_merge_gate_time_probe_unreadable_keeps_plain_comment(
        monkeypatch, tmp_path):
    """Issue #877: an armed round whose gate-time re-read cannot answer
    (exit 128, the non-answer `is_ancestor` re-raises) never invents a
    violation either — the comment stays the plain recoverable sentence."""
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(seam, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(seam, "run_review",
                        lambda *a, **k: _review_session(_pass_verdict_text()))
    # Armed at round start (CONFLICTING); the gate-time re-read is
    # unreadable (exit 128).
    _install_base_probe(monkeypatch, [128])
    monkeypatch.setattr(
        seam, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            merge_exec.RecoverableMergeGateError(
                "PR #4 head h1 is behind latest remote base origin/main "
                "(b2); absorb the latest base, rerun tests and review, "
                "then retry"
            ),
        ),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("issue", k.get("body"))),
    )
    monkeypatch.setattr(
        failure_report, "comment_pr", lambda *a, **k: calls.append(("pr", k.get("body"))),
    )
    monkeypatch.setattr(seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(("labels", list(labels))),
    )
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task",
        priority="normal",
        scene=_scene(),
    )
    assert merged is False
    assert "behind latest remote base origin/main (b2)" in calls[0][1]
    assert "Absorb contract violated" not in calls[0][1]


def test_review_and_merge_midround_base_advance_is_not_a_violation(
        monkeypatch, tmp_path):
    """Issue #877 control: the innocent race — the head contained the base
    at round start and the base advanced mid-round — keeps today's plain
    recoverable comment. The session could not have known; the arm never
    engages and no violation is named."""
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(seam, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(seam, "run_review",
                        lambda *a, **k: _review_session(_pass_verdict_text()))
    # Behind but MERGEABLE at round start: the round is not armed, so the
    # gate-time probe is never issued (the gate itself is a stub).
    _install_base_probe(monkeypatch, [], pr_mergeable="MERGEABLE")
    monkeypatch.setattr(
        seam, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            merge_exec.RecoverableMergeGateError(
                "PR #4 head h1 is behind latest remote base origin/main "
                "(b2); absorb the latest base, rerun tests and review, "
                "then retry"
            ),
        ),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("issue", k.get("body"))),
    )
    monkeypatch.setattr(
        failure_report, "comment_pr", lambda *a, **k: calls.append(("pr", k.get("body"))),
    )
    monkeypatch.setattr(seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(("labels", list(labels))),
    )
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task",
        priority="normal",
        scene=_scene(),
    )
    assert merged is False
    assert "behind latest remote base origin/main (b2)" in calls[0][1]
    assert "Orbi base advance retry 1 for PR #4" in calls[0][1]
    assert "Orbi review round" not in calls[0][1]
    assert '"review_round": 0' in calls[0][1]
    assert '"base_advance_round": 1' in calls[0][1]
    assert failure_report.review_rounds_so_far(
        [{"body": calls[0][1], "authorAssociation": "OWNER", "author": {"login": "maintainer"}}],
        run_id="a1b2c3d4", repo="owner/repo",
    ) == 0
    assert "Absorb contract violated" not in calls[0][1]


def test_review_and_merge_absorbed_head_is_not_a_violation(
        monkeypatch, tmp_path):
    """Issue #877 control: an armed round whose session DID absorb the base
    (the head contains it at gate time) is never named — the gate fails for
    some other reason, but the absorb contract is satisfied."""
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(seam, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(seam, "run_review",
                        lambda *a, **k: _review_session(_pass_verdict_text()))
    # CONFLICTING at round start (the arm), contains the base at gate time.
    _install_base_probe(monkeypatch, [True])
    monkeypatch.setattr(
        seam, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            merge_exec.RecoverableMergeGateError(
                "PR #4 is not mergeable (mergeable=DIRTY); "
                "resolve conflicts and retry"
            ),
        ),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("issue", k.get("body"))),
    )
    monkeypatch.setattr(
        failure_report, "comment_pr", lambda *a, **k: calls.append(("pr", k.get("body"))),
    )
    monkeypatch.setattr(seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(("labels", list(labels))),
    )
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task",
        priority="normal",
        scene=_scene(),
    )
    assert merged is False
    assert "not mergeable (mergeable=DIRTY)" in calls[0][1]
    assert "Absorb contract violated" not in calls[0][1]


def test_review_and_merge_ci_failure_labels_fix_needed(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(pi_session, "run_review", lambda *a, **k: _review_session(_pass_verdict_text()))
    # Issue #788: the merge gate's one-shot CI read is the only gate.
    # Issue #906: a red check raises the typed GateCIFailure and the
    # message is REWORDED here — control flow must follow the type,
    # never the old "delivery gate: CI" literal.
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            runner.GateCIFailure(
                "check 'tests' failed on PR #4 "
                "(https://github.com/owner/repo/actions/runs/42)"
            ),
        ),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("issue", k.get("body"))),
    )
    monkeypatch.setattr(
        failure_report, "comment_pr", lambda *a, **k: calls.append(("pr", k.get("body"))),
    )
    monkeypatch.setattr(seam, "set_issue_labels", lambda number, *, repo, labels: calls.append(("labels", list(labels))),
    )
    make_fake_gh(monkeypatch)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
    ) is False
    assert "CI merge gate blocked" in calls[0][1]
    assert "actions/runs/42" in calls[0][1]
    assert calls[2] == ("labels", ["ai-fix-needed"])


def test_review_and_merge_ci_failure_comment_counts_toward_round_budget(
        monkeypatch, tmp_path,
):
    """Issue #588: a clean verdict + a red CI must consume review budget.

    The gate-blocked comment carries the `Orbi review round N for PR #M:`
    prefix AND the updated scene block (Issue #788) — the scene is the
    budget's counter — so a persistently red CI exhausts MAX_REVIEW_ROUNDS
    and escalates to a human (`ReviewRoundsExhausted` -> ai-blocked)
    instead of re-running review sessions forever.
    """
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(pi_session, "run_review", lambda *a, **k: _review_session(_pass_verdict_text()))
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            runner.GateCIFailure(
                "check 'tests' failed on PR #4 "
                "(https://github.com/owner/repo/actions/runs/42)"
            ),
        ),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("issue", k.get("body"))),
    )
    monkeypatch.setattr(
        failure_report, "comment_pr", lambda *a, **k: calls.append(("pr", k.get("body"))),
    )
    monkeypatch.setattr(seam, "set_issue_labels", lambda number, *, repo, labels: calls.append(("labels", list(labels))),
    )
    make_fake_gh(monkeypatch)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
    ) is False
    # The evidence keeps the CI scene (Issue #79 bypass semantics unchanged)
    # and now opens with the counted round prefix.
    assert "Orbi review round 1 for PR #4:" in calls[0][1]
    assert "CI merge gate blocked" in calls[0][1]
    # The emitted comment is exactly the counting carrier: a trusted
    # comment with this run's marker is counted as one round.
    assert failure_report.review_rounds_so_far(
        [{"body": calls[0][1], "authorAssociation": "OWNER", "author": {"login": "maintainer"}}],
        run_id="a1b2c3d4", repo="owner/repo",
    ) == 1
    # ...and the comment carries the updated scene: the next resume
    # reads review_round=1 from it (the budget's new carrier, #788).
    assert "orbi:scene:v1" in calls[0][1]
    assert '"review_round": 1' in calls[0][1]
    assert calls[2] == ("labels", ["ai-fix-needed"])


def test_review_and_merge_preexisting_ci_failure_is_not_swallowed(
        monkeypatch, tmp_path):
    """Issue #906: routing is by exception type. A PreExistingCIFailure
    whose message happens to contain the old 'delivery gate: CI' literal
    must still fail fast — the wording of the message can never route an
    unrecoverable failure into the recoverable CI path."""
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(seam, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(seam, "run_review", lambda *a, **k: _review_session(_pass_verdict_text()))
    monkeypatch.setattr(
        seam, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            failure_report.PreExistingCIFailure(
                "delivery gate: CI main is already red on check 'tests' "
                "— fix main first"
            ),
        ),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("issue", k.get("body"))),
    )
    monkeypatch.setattr(
        failure_report, "comment_pr", lambda *a, **k: calls.append(("pr", k.get("body"))),
    )
    monkeypatch.setattr(seam, "set_issue_labels", lambda number, *, repo, labels: calls.append(("labels", list(labels))),
    )
    make_fake_gh(monkeypatch)
    with pytest.raises(failure_report.PreExistingCIFailure):
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=_scene(),
        )
    # No recoverable transition happened: no comment, no label change.
    assert calls == []


def test_review_and_merge_deferred_gate_writes_no_comment_and_no_label(
        budget_review_env, monkeypatch, tmp_path):
    """Issue #788: an intermediate gate state (pending CI / UNKNOWN
    mergeability) defers the delivery — no comment, no label change,
    no round consumed. The next tick re-reads the state.

    Issue #2304: a CI deferral ALSO says on the Issue which commit's
    checks it waits for (an edit of the run's existing progress comment,
    never a new comment), while a deferral that is not a checks wait
    (UNKNOWN mergeability) names no head and publishes nothing."""
    calls = []
    deferred = {"exception": merge_exec.DeliveryDeferred(
        "PR #4 CI is still running; the merge is deferred")}
    monkeypatch.setattr(
        seam, "issue_comments", lambda *a, **k: [{
            "id": 7, "body": progress_comment_body("a1b2c3d4"),
        }],
    )
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(deferred["exception"]),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("issue", k.get("body"))),
    )
    monkeypatch.setattr(seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(("labels", list(labels))),
    )
    api_calls = make_fake_gh(monkeypatch, comments=[{
        "id": 7, "body": progress_comment_body("a1b2c3d4"),
    }])[0]
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
    ) is False
    assert calls == []
    # The UNKNOWN-mergeability shape: no head, so no waiting line.
    assert [body for body in patched_comment_bodies(api_calls)
            if "waiting-checks" in body] == []

    # The CI shape names the head whose checks the gate waits for.
    deferred["exception"] = merge_exec.DeliveryDeferred(
        "PR #4 CI is still running; the merge is deferred", head="h1")
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
    ) is False
    assert calls == []
    waiting = [body for body in patched_comment_bodies(api_calls)
               if "waiting-checks" in body]
    assert len(waiting) == 1
    assert "h1" in waiting[0]
    assert "automatically once they pass" in waiting[0]

def test_review_record_records_the_reviewed_head_and_body_hash_on_deferral(
        monkeypatch, tmp_path):
    """Issue #1626: a pass whose merge is deferred records the re-frozen
    head and the hash of the Issue body the session was rendered against,
    so the next tick can merge without another session."""
    _seed_run_state(tmp_path)
    body_sha = "b" * 64
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(
        pi_session, "run_review",
        lambda *a, **k: _review_session(_pass_verdict_text(), body_sha),
    )
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            merge_exec.DeliveryDeferred("CI pending"),
        ),
    )
    make_fake_gh(monkeypatch)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
    ) is False
    assert review_wait.read_reviewed(tmp_path) == ("h1", body_sha)


def test_review_record_is_dropped_on_findings_even_if_the_session_wrote_one(
        monkeypatch, tmp_path):
    """Issue #1626: only a pass may authorize a merge; a findings round
    deletes the record even when the session wrote one."""
    _seed_run_state(tmp_path)
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())

    def forged_session(*a, **k):
        review_wait.record_reviewed(tmp_path, "h1", "f" * 64)
        return _review_session(_findings_verdict_text())

    monkeypatch.setattr(pi_session, "run_review", forged_session)
    monkeypatch.setattr(seam, "comment_issue", lambda *a, **k: None)
    monkeypatch.setattr(failure_report, "comment_pr", lambda *a, **k: None)
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    make_fake_gh(monkeypatch)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
    ) is False
    assert review_wait.read_reviewed(tmp_path) is None


def test_review_record_is_dropped_on_a_malformed_verdict(
        monkeypatch, tmp_path):
    """Issue #1626: a raise (here a malformed verdict) deletes the record
    even when the session wrote one."""
    _seed_run_state(tmp_path)
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())

    def forged_session(*a, **k):
        review_wait.record_reviewed(tmp_path, "h1", "f" * 64)
        return _review_session("review without a verdict")

    monkeypatch.setattr(pi_session, "run_review", forged_session)
    make_fake_gh(monkeypatch)
    with pytest.raises(ValueError, match="no REVIEW_VERDICT"):
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=_scene(),
        )
    assert review_wait.read_reviewed(tmp_path) is None


def test_review_record_is_dropped_when_the_gate_skips_ai_blocked(
        monkeypatch, tmp_path):
    """Issue #1626: the ai-blocked gate skip deletes the record; a human
    decision never inherits a stale pass."""
    _seed_run_state(tmp_path)
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(
        pi_session, "run_review",
        lambda *a, **k: _review_session(_pass_verdict_text()),
    )
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            merge_exec.MergeBlockedByIssueLabel("issue is ai-blocked"),
        ),
    )
    make_fake_gh(monkeypatch)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
    ) is False
    assert review_wait.read_reviewed(tmp_path) is None


def test_rate_limited_read_after_a_pass_keeps_the_record_and_next_tick_merges(
        monkeypatch, tmp_path):
    """Issue #2482 acceptance 2: the pass is recorded BEFORE the re-freeze
    read. A primary rate limit there ends the tick without a failure and
    without discarding the verdict; the next tick merges the unchanged
    head from the record and runs no review session."""
    from tests.fakes.rate_limit import (
        bind_merge_only_tick, bind_rate_limited_refreeze,
    )
    _seed_run_state(tmp_path)
    pr = _pr()
    state = bind_rate_limited_refreeze(
        monkeypatch, pr=pr, pass_output=_pass_verdict_text(),
        body_sha=_REVIEW_BODY_SHA,
    )
    make_fake_gh(monkeypatch)
    with pytest.raises(gh_rate_limit.GitHubRateLimited) as caught:
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=_scene(),
        )
    assert caught.value.reset == 1900000000
    assert state["sessions"] == [1]
    # The pass survived the failed read (Issue #1626 record semantics).
    assert review_wait.read_reviewed(tmp_path) == ("h1", _REVIEW_BODY_SHA)

    # Next tick: the unchanged head and body merge without a session.
    next_tick = bind_merge_only_tick(monkeypatch, pr=pr)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
        review_record=review_wait.read_reviewed(tmp_path),
        issue_body_sha256=_REVIEW_BODY_SHA,
    ) is True
    assert next_tick["gates"] == [1]


def test_merge_only_resume_merges_without_a_session_and_new_summary(
        monkeypatch, tmp_path):
    """Issue #1626: green CI on the recorded head with the same Issue body
    merges without a review session and reports the deferred pass round."""
    _seed_run_state(tmp_path)
    review_wait.record_reviewed(tmp_path, "h1", _REVIEW_BODY_SHA)
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())

    monkeypatch.setattr(
        pi_session, "run_review",
        lambda *a, **k: pytest.fail("no session for a recorded pass"),
    )
    gates = []
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda *a, **k: gates.append("gate") or {**_pr(), "merged": True},
    )
    monkeypatch.setattr(
        merge_exec, "confirm_merged",
        lambda *a, **k: {"state": "MERGED", "merge_commit": "m1"},
    )
    monkeypatch.setattr(merge_exec, "sync_base_checkout", lambda *a, **k: None)
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    comment = {}
    monkeypatch.setattr(
        seam, "comment_issue",
        lambda number, *, repo, body: comment.update(body=body),
    )
    make_fake_gh(monkeypatch)
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
        review_record=review_wait.read_reviewed(tmp_path),
        issue_body_sha256=_REVIEW_BODY_SHA,
    )
    assert merged is True
    assert gates == ["gate"]
    assert "pass recorded on h1; merged after CI" in comment["body"]
    # Issue #1626: the merge record reports the deferred pass round
    # (rounds + 1), not the previous count.
    assert "review_rounds=1" in comment["body"]
    assert review_wait.read_reviewed(tmp_path) is None


def test_merge_only_from_record_requires_the_recorded_head(
        monkeypatch, tmp_path):
    """Issue #1626: a moved head is not the reviewed one, so a session runs."""
    _seed_run_state(tmp_path)
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    sessions = []
    monkeypatch.setattr(
        pi_session, "run_review",
        lambda *a, **k: sessions.append(1) or _review_session(_pass_verdict_text()),
    )
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda *a, **k: {**_pr(), "merged": True},
    )
    monkeypatch.setattr(
        merge_exec, "confirm_merged",
        lambda *a, **k: {"state": "MERGED", "merge_commit": "m1"},
    )
    monkeypatch.setattr(merge_exec, "sync_base_checkout", lambda *a, **k: None)
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    monkeypatch.setattr(seam, "comment_issue", lambda *a, **k: None)
    make_fake_gh(monkeypatch)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
        review_record=("other-head", _REVIEW_BODY_SHA),
        issue_body_sha256=_REVIEW_BODY_SHA,
    ) is True
    assert sessions == [1]


def test_merge_only_from_record_requires_the_rendered_issue_body(
        monkeypatch, tmp_path):
    """Issue #1626: an edited Issue body is a new review input; the record
    no longer authorizes a merge-only resume."""
    _seed_run_state(tmp_path)
    review_wait.record_reviewed(tmp_path, "h1", "b" * 64)
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    sessions = []
    monkeypatch.setattr(
        pi_session, "run_review",
        lambda *a, **k: sessions.append(1) or _review_session(_pass_verdict_text()),
    )
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda *a, **k: {**_pr(), "merged": True},
    )
    monkeypatch.setattr(
        merge_exec, "confirm_merged",
        lambda *a, **k: {"state": "MERGED", "merge_commit": "m1"},
    )
    monkeypatch.setattr(merge_exec, "sync_base_checkout", lambda *a, **k: None)
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    monkeypatch.setattr(seam, "comment_issue", lambda *a, **k: None)
    make_fake_gh(monkeypatch)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
        review_record=review_wait.read_reviewed(tmp_path),
        issue_body_sha256="c" * 64,
    ) is True
    assert sessions == [1]


def test_external_takeover_never_uses_a_record_for_merge_only(
        monkeypatch, tmp_path):
    """Issue #1626: an external takeover is never merge-only; the session
    runs and the triage stop is reached, never the merge gate."""
    _seed_run_state(tmp_path)
    review_wait.record_reviewed(tmp_path, "def", _REVIEW_BODY_SHA)
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(seam, "freeze_pr", lambda *a, **k: {
        "number": 4, "url": "u", "base_ref": "main", "base_oid": "b1",
        "head_ref": "contributor", "head_oid": "def",
    })
    sessions = []
    monkeypatch.setattr(
        pi_session, "run_review",
        lambda *a, **k: sessions.append(1) or _review_session(
            _pass_verdict_text(head="def"),
        ),
    )
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("external must not merge"),
        ),
    )
    monkeypatch.setattr(seam, "pr_delivery_rollup", lambda *a, **k: ("OPEN", []))
    monkeypatch.setattr(seam, "comment_issue", lambda *a, **k: None)
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    make_fake_gh(monkeypatch)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(external="true", pr_url="u"),
        review_record=review_wait.read_reviewed(tmp_path),
        issue_body_sha256=_REVIEW_BODY_SHA,
    ) is False
    assert sessions == [1]


def test_merge_only_gate_failure_clears_the_record_for_the_next_review(
        monkeypatch, tmp_path):
    """Issue #1626: a merge-only round that hits red CI still labels
    ai-fix-needed and clears the record, so the next round reviews rather
    than merge-only retrying forever."""
    _seed_run_state(tmp_path)
    review_wait.record_reviewed(tmp_path, "h1", _REVIEW_BODY_SHA)
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(
        pi_session, "run_review",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("a merge-only round must not run a session"),
        ),
    )
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            runner.GateCIFailure("check 'tests' failed on PR #4"),
        ),
    )
    edits = []
    monkeypatch.setattr(seam, "comment_issue", lambda *a, **k: None)
    monkeypatch.setattr(failure_report, "comment_pr", lambda *a, **k: None)
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: edits.append(list(labels)),
    )
    make_fake_gh(monkeypatch)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
        review_record=review_wait.read_reviewed(tmp_path),
        issue_body_sha256=_REVIEW_BODY_SHA,
    ) is False
    assert ["ai-fix-needed"] in edits
    assert review_wait.read_reviewed(tmp_path) is None


def test_policy_handoff_keeps_the_recorded_pass(monkeypatch, tmp_path):
    """Issue #2333: the policy wait is permission to retry the merge, not
    proof the review applies, so the clean-pass checkpoint survives the
    handoff (it used to be dropped, leaving the label as the only proof)."""
    state = policy_wait.bind_clearance(
        monkeypatch, tmp_path,
        session=lambda: _review_session(_pass_verdict_text()),
        fake_gh=make_fake_gh,
        gate=lambda pr: (_ for _ in ()).throw(
            review_merge.MergeHandoffRequired(
                "approval required",
                preflight=["merge_gate: FAILED approval required"],
            ),
        ),
    )
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
    ) is False
    assert state.sessions == [1]
    assert review_wait.read_reviewed(tmp_path) == ("h1", _REVIEW_BODY_SHA)


def test_policy_clearance_merges_on_an_unchanged_recorded_pass(
        monkeypatch, tmp_path):
    """Issue #2333 acceptance 2: unchanged reviewed inputs still merge on
    clearance without a second model session, and the receipt reports the
    round the pass actually ran (never 0)."""
    state = policy_wait.bind_clearance(
        monkeypatch, tmp_path,
        session=lambda: pytest.fail("unchanged inputs must not re-review"),
        fake_gh=make_fake_gh,
    )
    review_wait.record_reviewed(tmp_path, "h1", _REVIEW_BODY_SHA)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(), merge_only=True,
        review_record=review_wait.read_reviewed(tmp_path),
        issue_body_sha256=_REVIEW_BODY_SHA,
    ) is True
    assert state.sessions == []
    assert state.gates == ["h1"]
    assert "- review_rounds=1" in state.receipt["body"].splitlines()


def test_policy_clearance_reviews_an_edited_issue_body(monkeypatch, tmp_path):
    """Issue #2333 acceptance 1: an edit between the handoff and the policy
    clearance reaches a new independent review before the merge."""
    state = policy_wait.bind_clearance(
        monkeypatch, tmp_path,
        session=lambda: _review_session(_pass_verdict_text()),
        fake_gh=make_fake_gh,
    )
    review_wait.record_reviewed(tmp_path, "h1", "b" * 64)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(), merge_only=True,
        review_record=("h1", "b" * 64),
        issue_body_sha256=_REVIEW_BODY_SHA,
    ) is True
    assert state.sessions == [1]
    assert state.gates == ["h1"]


def test_policy_clearance_finding_blocks_the_merge(monkeypatch, tmp_path):
    """Issue #2333 acceptance 1: a finding in the review of the edited
    ticket prevents completion; the gate never runs."""
    state = policy_wait.bind_clearance(
        monkeypatch, tmp_path,
        session=lambda: _review_session(_findings_verdict_text()),
        fake_gh=make_fake_gh,
    )
    review_wait.record_reviewed(tmp_path, "h1", "b" * 64)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(), merge_only=True,
        review_record=("h1", "b" * 64),
        issue_body_sha256=_REVIEW_BODY_SHA,
    ) is False
    assert state.sessions == [1]
    assert state.gates == []
    assert ["ai-fix-needed"] in state.labels


def test_policy_clearance_without_a_record_reviews(monkeypatch, tmp_path):
    """Issue #2333: the waiting label alone is not proof — a lost or
    legacy record (a handoff before this rule) runs the ordinary review."""
    state = policy_wait.bind_clearance(
        monkeypatch, tmp_path,
        session=lambda: _review_session(_pass_verdict_text()),
        fake_gh=make_fake_gh,
    )
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(), merge_only=True,
    ) is True
    assert state.sessions == [1]
    assert state.gates == ["h1"]


def test_policy_clearance_reports_a_preceding_completed_round(
        monkeypatch, tmp_path):
    """Issue #2333: a completed fix round before the pass is included, so
    the receipt of the clearance merge reports both rounds."""
    state = policy_wait.bind_clearance(
        monkeypatch, tmp_path,
        session=lambda: pytest.fail("unchanged inputs must not re-review"),
        fake_gh=make_fake_gh,
    )
    review_wait.record_reviewed(tmp_path, "h1", _REVIEW_BODY_SHA)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(review_round=1), merge_only=True,
        review_record=review_wait.read_reviewed(tmp_path),
        issue_body_sha256=_REVIEW_BODY_SHA,
    ) is True
    assert state.sessions == []
    assert "- review_rounds=2" in state.receipt["body"].splitlines()


def test_policy_clearance_polls_do_not_add_rounds(monkeypatch, tmp_path):
    """Issue #2333: approval polling is not a review round — every retry
    of the same wait reports the one round the pass ran."""
    reports = []
    for _attempt in range(2):
        state = policy_wait.bind_clearance(
            monkeypatch, tmp_path,
            session=lambda: pytest.fail("no session on a poll"),
            fake_gh=make_fake_gh,
        )
        review_wait.record_reviewed(tmp_path, "h1", _REVIEW_BODY_SHA)
        assert review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=_scene(), merge_only=True,
            review_record=review_wait.read_reviewed(tmp_path),
            issue_body_sha256=_REVIEW_BODY_SHA,
        ) is True
        assert state.sessions == []
        reports.append([
            line for line in state.receipt["body"].splitlines()
            if line.startswith("- review_rounds=")
        ])
    assert reports == [["- review_rounds=1"], ["- review_rounds=1"]]



@pytest.mark.parametrize(
    "mergeable,expect_violation",
    [("CONFLICTING", True), ("MERGEABLE", False), ("UNKNOWN", False)],
)
def test_absorb_contract_arms_only_on_a_conflicting_pr(
        monkeypatch, tmp_path, mergeable, expect_violation):
    """Issue #1626: the absorb contract is armed only when the PR is
    CONFLICTING at round start; a behind-only head is absorbed by the
    Runner's gate and must not be reported as a violation."""
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(seam, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(
        pi_session, "run_review",
        lambda *a, **k: _review_session(_pass_verdict_text()),
    )
    # The gate-time ancestor re-read says the head is behind.
    _install_base_probe(monkeypatch, [1], pr_mergeable=mergeable)
    monkeypatch.setattr(
        seam, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            merge_exec.RecoverableMergeGateError(
                "PR #4 head h1 is behind latest remote base origin/main (b2)",
            ),
        ),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("issue", k.get("body"))),
    )
    monkeypatch.setattr(failure_report, "comment_pr",
        lambda *a, **k: calls.append(("pr", k.get("body"))),
    )
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(),
    ) is False
    assert ("Absorb contract violated" in calls[0][1]) is expect_violation


def test_merge_gate_absorb_records_the_absorbed_head_and_defers(
        monkeypatch, tmp_path):
    """Issue #1626: the gate's own base absorb updates an existing record
    to the absorbed head and defers instead of reading the new CI."""
    _seed_run_state(tmp_path)
    review_wait.record_reviewed(tmp_path, "h1", _REVIEW_BODY_SHA)
    monkeypatch.setattr(seam, "fetch_base_ref", lambda *a, **k: None)
    monkeypatch.setattr(
        "orbi.run_state.assess_base_freshness",
        lambda _w, _b, *, head, **_k: (
            run_state.BaseFreshness.ABSORBABLE if head == "h1"
            else run_state.BaseFreshness.FRESH
        ),
    )
    monkeypatch.setattr(
        seam, "run_command",
        _absorb_merge_command_fake([
            _absorb_pr_state("h1"), _absorb_pr_state("h2"),
        ]),
    )
    with pytest.raises(merge_exec.DeliveryDeferred):
        merge_exec.merge_gate(
            tmp_path, {"number": 4, "head_oid": "h1",
                       "head_ref": "h", "base_oid": "b1"},
            "main", repo_dir=tmp_path, language_code="en",
        )
    assert review_wait.read_reviewed(tmp_path) == ("h2", _REVIEW_BODY_SHA)


def test_pending_ci_tick_leaves_the_review_record_untouched(
        monkeypatch, tmp_path, bind_run_id):
    """Issue #1626: the pre-review CI gate's pending early return never
    reaches the review round, so the record survives for the merge tick."""
    _seed_run_state(tmp_path)
    review_wait.record_reviewed(tmp_path, "h2", _REVIEW_BODY_SHA)
    monkeypatch.setattr(
        seam, "pr_delivery_rollup",
        lambda *a, **k: ("OPEN", [{
            "name": "tests", "status": "IN_PROGRESS", "conclusion": None,
        }]),
    )
    rounds = []
    monkeypatch.setattr(review_merge, "_run_review_round",
                        lambda *a, **k: rounds.append(1))
    monkeypatch.setattr(seam, "safe_publish", lambda **k: None)
    bind_run_id("a1b2c3d4")
    runner.delivery_step(
        PR_URL, {"number": 4, "title": "task"},
        _review_merge_config(tmp_path), "owner/repo",
    )
    assert rounds == []
    assert review_wait.read_reviewed(tmp_path) == ("h2", _REVIEW_BODY_SHA)


def test_review_budget_reads_the_scene_round(
        budget_review_env, monkeypatch, tmp_path, caplog):
    """Issue #788: the budget counter lives in the scene, not in the
    comment lines. review_round=2 runs round 3; review_round=5 exhausts
    WITHOUT reading any comment or freezing anything."""
    calls = []
    budget_review_env["verdict"] = _findings_verdict_text()
    monkeypatch.setattr(seam, "issue_comments",
        lambda *a, **k: calls.append("comments") or [],
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("issue", k.get("body"))),
    )
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    # Two completed rounds: the next round is 3.
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(review_round=2),
    ) is False
    issue_comment = next(
        c for c in calls if isinstance(c, tuple) and c[0] == "issue"
    )
    assert "Orbi review round 3 for PR #4" in issue_comment[1]
    # ...and the scene in the comment advances to 3.
    assert '"review_round": 3' in issue_comment[1]
    # Five completed rounds: exhausted BEFORE any comment read or freeze.
    with caplog.at_level("ERROR"), pytest.raises(
        RuntimeError, match="exhausted after",
    ):
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=_scene(review_round=review_merge.MAX_REVIEW_ROUNDS),
        )
    assert "review_rounds_exhausted" in caplog.text
    # The budget came from the scene, not from a history read: the only
    # comment read is the progress publisher's OWN tracked comment, which
    # now shares the one reader (Issue #2406).
    assert calls.count("comments") == 1


def test_human_recovery_after_the_scene_resets_the_budget(
        budget_review_env, monkeypatch, tmp_path):
    """Issue #483 on the scene budget: a maintainer's explicit
    blocked -> fix-needed transition AFTER the recovered scene starts a
    fresh budget; a transition BEFORE it does not (the scene already
    carries the post-recovery count, and the exhaustion stands)."""
    budget_review_env["verdict"] = _findings_verdict_text()
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(seam, "comment_issue", lambda *a, **k: None)
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    # Recovery AFTER the scene: fresh budget, the round runs. One
    # mutable-cell patch serves all three recovery scenes below.
    recovery = {"at": "2026-09-13T01:00:00Z"}
    monkeypatch.setattr(
        seam, "human_review_recovery_at", lambda *a, **k: recovery["at"],
    )
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(review_round=review_merge.MAX_REVIEW_ROUNDS),
    ) is False
    # Recovery BEFORE the scene: the scene's count is the authority and
    # the budget stays exhausted.
    recovery["at"] = "2026-09-12T23:00:00Z"
    with pytest.raises(RuntimeError, match="exhausted after"):
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=_scene(review_round=review_merge.MAX_REVIEW_ROUNDS),
        )
    # A scene with NO timestamp stamp (a hand-built projection): the
    # recovery still wins — fresh budget, the round runs.
    recovery["at"] = "2026-09-13T01:00:00Z"
    assert review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(review_round=review_merge.MAX_REVIEW_ROUNDS, scene_at=None),
    ) is False


def test_recovery_read_failure_is_not_a_hidden_exhausted_verdict(
        budget_review_env, monkeypatch, tmp_path, caplog):
    """Issue #1779: the recovery read DECIDES the budget, so its failure
    fails the delivery recoverably instead of being swallowed into the
    terminal "exhausted" verdict (which only a human could undo)."""
    def boom(*args, **kwargs):
        raise RuntimeError("gh: API rate limit exceeded")

    monkeypatch.setattr(seam, "human_review_recovery_at", boom)
    with caplog.at_level("ERROR"), pytest.raises(
        RuntimeError, match="API rate limit",
    ) as raised:
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=_scene(review_round=review_merge.MAX_REVIEW_ROUNDS),
        )
    assert not isinstance(raised.value, review_merge.ReviewRoundsExhausted)
    assert "review_rounds_exhausted" not in caplog.text


def test_base_advance_budget_exhausts_separately(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(seam, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(seam, "run_review", lambda *a, **k: _review_session(_pass_verdict_text()))
    monkeypatch.setattr(
        seam, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            merge_exec.RecoverableMergeGateError(
                "PR #4 head h1 is behind latest remote base origin/main (b2)"
            ),
        ),
    )
    monkeypatch.setattr(seam, "comment_issue",
                        lambda *a, **k: calls.append(k.get("body")))
    monkeypatch.setattr(failure_report, "comment_pr", lambda *a, **k: None)
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    make_fake_gh(monkeypatch)
    with pytest.raises(runner.UnrecoverableDeliveryError, match="base-advance retry loop exhausted"):
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task", priority="normal",
            scene=_scene(base_advance_round=review_merge.MAX_BASE_ADVANCE_ROUNDS),
        )
    assert calls
    assert "base-advance retry budget exhausted" in calls[0]
    assert '"review_round": 0' in calls[0]
    assert '"base_advance_round": 5' in calls[0]


def test_review_and_merge_conflict_labels_fix_needed(monkeypatch, tmp_path):
    """A CONFLICTING/DIRTY PR is a fixer job, never a terminal block.

    Issue #34: behind or conflict -> absorb latest main, resolve, retest,
    re-review. ai-blocked is only for unrecoverable failures.
    """
    calls = []
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(pi_session, "run_review", lambda *a, **k: _review_session(_pass_verdict_text()))
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            merge_exec.RecoverableMergeGateError(
                "PR #4 is not mergeable (mergeable=CONFLICTING); "
                "resolve conflicts and retry"
            ),
        ),
    )
    monkeypatch.setattr(seam, "comment_issue",
        lambda *a, **k: calls.append(("issue", k.get("body"))),
    )
    monkeypatch.setattr(
        failure_report, "comment_pr", lambda *a, **k: calls.append(("pr", k.get("body"))),
    )
    monkeypatch.setattr(seam, "set_issue_labels",
        lambda number, *, repo, labels: calls.append(("labels", list(labels))),
    )
    make_fake_gh(monkeypatch)
    merged = review_merge.review_and_merge_if_clean(
        tmp_path, "branch", "main", _review_merge_config(tmp_path),
        "owner/repo", 4, title="Review task",
        priority="normal",
        scene=_scene(),
    )
    assert merged is False
    assert "merge conflict" in calls[0][1] or "not mergeable" in calls[0][1]
    # Issue #879: the conflict scene states the actual mergeable value
    # and never claims the PR is behind the base.
    assert "mergeable=CONFLICTING" in calls[0][1]
    assert "behind" not in calls[0][1]
    assert calls[2] == ("labels", ["ai-fix-needed"])


def test_review_and_merge_reraises_non_fixable_gate_error(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(pi_session, "run_review", lambda *a, **k: _review_session(_pass_verdict_text()))
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError(
                "PR #4 head moved since review "
                "(reviewed=h1 remote=moved); re-review before merging"
            ),
        ),
    )
    with pytest.raises(RuntimeError, match="head moved since review"):
        make_fake_gh(monkeypatch)
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task",
            priority="normal",
            scene=_scene(),
        )


def test_review_and_merge_missing_verdict_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: _pr())
    monkeypatch.setattr(
        pi_session, "run_review", lambda *a, **k: _review_session("review without a verdict"),
    )
    with pytest.raises(ValueError, match="no REVIEW_VERDICT"):
        make_fake_gh(monkeypatch)
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task",
            priority="normal",
            scene=_scene(),
        )


def test_review_and_merge_exhausted_rounds_raises(monkeypatch, tmp_path, caplog):
    """The exhausted budget is judged from the scene's round counter
    (Issue #788): review_round=5 raises before any freeze or review."""
    with caplog.at_level("ERROR"), pytest.raises(
        RuntimeError,
        match=f"exhausted after {review_merge.MAX_REVIEW_ROUNDS} rounds",
    ):
        make_fake_gh(monkeypatch)
        review_merge.review_and_merge_if_clean(
            tmp_path, "branch", "main", _review_merge_config(tmp_path),
            "owner/repo", 4, title="Review task",
            priority="normal",
            scene=_scene(review_round=review_merge.MAX_REVIEW_ROUNDS),
        )
    assert "review_rounds_exhausted" in caplog.text


# ---------------------------------------------------------------------------
# Issue #833: the merge record's external_commits / commits fields —
# three contrast groups on a REAL local git repo (bare origin + clone;
# `gh` is faked at the seam and the review session at `stream_pi`, so
# the real freeze_pr, review loop, merge gate, confirm and metric all
# run — no real GitHub).
# ---------------------------------------------------------------------------

TASK_BRANCH = "orbi/owner-repo-issue-4"
PR_URL = "https://github.com/owner/repo/pull/4"


@pytest.fixture()
def merge_clone(tmp_path: Path) -> Path:
    """Bare origin plus a clone whose main carries one commit."""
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
    git(clone, "add", "a.txt")
    git(clone, "commit", "-m", "first")
    git(clone, "push", "origin", "main")
    return clone


def _delivery_commit(clone: Path, name: str, message: str) -> str:
    """One commit on the task branch (created from origin/main), pushed."""
    git(clone, "checkout", "-b", TASK_BRANCH, "origin/main")
    (clone / name).write_text(message, encoding="utf-8")
    git(clone, "add", name)
    git(clone, "commit", "-m", message)
    git(clone, "push", "origin", TASK_BRANCH)
    return git(clone, "rev-parse", "HEAD")


def _install_merge_record_gh(monkeypatch, clone: Path, *, repo_settings=None,
                             merge_style: str = "merge",
                             calls_out: list | None = None,
                             mergeable: str = "MERGEABLE") -> dict:
    """Stateful `gh` fake: `gh pr list` answers the ONE open PR of the
    task branch with the CURRENT remote head (the real freeze_pr reads
    it); `gh pr view` answers per stage (merge gate vs confirm);
    `gh pr merge` performs a REAL local merge pushed to origin, so the
    merge commit is a genuine git object on origin/main; `gh api`
    (progress comment, label writes) is answered minimally. Real git
    runs for everything else.

    `repo_settings` is the `gh api repos/<repo>` payload the merge method
    selection reads (Issue #1480); `merge_style="squash"` performs a real
    squash merge so the landed commit has a single parent.
    """
    real_run = runner.run_command
    commands: list = calls_out if calls_out is not None else []

    def fake_run(command, **kwargs):
        commands.append(command)
        if command[0] == "gh" and command[1] == "pr" \
                and command[2] == "list":
            return json.dumps([{
                "number": 4, "url": PR_URL,
                "baseRefName": "main",
                "baseRefOid": git(clone, "rev-parse", "origin/main"),
                "headRefName": TASK_BRANCH,
                "headRefOid": git(clone, "rev-parse",
                                  f"origin/{TASK_BRANCH}"),
            }])
        if command[0] == "gh" and command[1] == "pr" \
                and command[2] == "view":
            if "baseRefName" in command[-1]:
                return json.dumps({
                    "number": 4, "url": PR_URL, "state": "OPEN",
                    "baseRefName": "main",
                    "baseRefOid": git(clone, "rev-parse", "origin/main"),
                    "headRefName": TASK_BRANCH,
                    "headRefOid": git(
                        clone, "rev-parse", f"origin/{TASK_BRANCH}",
                    ),
                    "headRepository": {"name": "repo-fork"},
                    "headRepositoryOwner": {"login": "contributor"},
                    "body": "external contribution",
                })
            if "mergeable" in command[-1]:
                return json.dumps({
                    "number": 4, "state": "OPEN",
                    "mergeable": mergeable,
                    "headRefOid": git(clone, "rev-parse",
                                      f"origin/{TASK_BRANCH}"),
                    "statusCheckRollup": [],
                })
            return json.dumps({
                "number": 4, "state": "MERGED", "mergedAt": "now",
                "mergeCommit": {"oid": git(clone, "rev-parse",
                                           "origin/main")},
            })
        if command[0] == "gh" and command[1] == "pr" \
                and command[2] == "merge":
            head = command[command.index("--match-head-commit") + 1]
            git(clone, "checkout", "main")
            if merge_style == "squash":
                git(clone, "merge", "--squash", head)
                git(clone, "commit", "-m", "squash merge")
            else:
                git(clone, "merge", "--no-ff", head)
            git(clone, "push", "origin", "main")
            git(clone, "checkout", TASK_BRANCH)
            return ""
        if command[0] == "gh" and command[1] == "api":
            if command[2] == "repos/owner/repo":
                return json.dumps(repo_settings if repo_settings is not None
                                  else {"allow_merge_commit": True,
                                        "allow_squash_merge": True,
                                        "allow_rebase_merge": True})
            if "--method" not in command:
                return json.dumps([])
            if command[command.index("--method") + 1] == "POST":
                body = command[command.index("--field") + 1]
                return json.dumps({"id": 77, "body": body[len("body="):],
                                   "url": "https://x/77"})
            return ""
        return real_run(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)


def _remote_head(clone: Path) -> str:
    return git(clone, "rev-parse", f"origin/{TASK_BRANCH}")


def _run_merge_round(monkeypatch, clone: Path, *, session=None,
                     scene_review_round: int = 0, external: bool = False,
                     comments_out: list | None = None,
                     pr_comments_out: list | None = None,
                     repo_settings: dict | None = None,
                     merge_style: str = "merge",
                     calls_out: list | None = None,
                     mergeable: str = "MERGEABLE",
                     language_code: str = "en"):
    """One review/merge call against the real git clone; returns the
    `Orbi merged PR:` comment body (None when the round does not
    merge). The review session ends at the `stream_pi` seam: `session`
    is the session's stand-in — it may perform the session's own work
    (the fix push, exactly between the round-start freeze and the
    re-freeze) and returns the REVIEW_VERDICT text; the default reviews
    the current remote head as-is. `external` runs the round as an
    external-takeover resume (the scene's `external` field).
    `comments_out`, when given, receives every Issue comment body the
    round posted (the D2 triage conclusion reads it); `pr_comments_out`
    receives the PR-side copies. `mergeable` is what the fake GitHub
    answers for the gate's state read, and `language_code` is the
    message language the round publishes in."""
    if session is None:
        session = lambda: _pass_verdict_text(head=_remote_head(clone))
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(seam, "stream_pi",
                        lambda command, **kwargs: session())

    def fake_pr_comment(number, *, repo, body):
        if pr_comments_out is not None:
            pr_comments_out.append(body)

    monkeypatch.setattr(seam, "comment_issue", lambda *a, **k: None)
    monkeypatch.setattr(failure_report, "comment_pr", fake_pr_comment)
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    _install_merge_record_gh(
        monkeypatch, clone, repo_settings=repo_settings,
        merge_style=merge_style, calls_out=calls_out, mergeable=mergeable,
    )
    comments: list = []

    def fake_comment(number, *, repo, body):
        comments.append(body)
        if comments_out is not None:
            comments_out.append(body)

    monkeypatch.setattr(seam, "comment_issue", fake_comment)
    prompt_file = clone.parent / "prompt_review.md"
    prompt_file.write_text("Review the delivery.", encoding="utf-8")
    # repo_dir IS the clone (a real checkout): the gate's locked base
    # fetch runs for real; the post-merge checkout sync hits the task
    # branch's fast-forward guard and degrades to a logged, non-fatal
    # failure — the merged record is already published by then.
    config = dataclasses.replace(
        _review_merge_config(clone),
        prompt_review=prompt_file,
        message_language=language_code,
    )
    # Issue #1626: a recorded pass on the same head and rendered body
    # (this fixture's prompt has no ISSUE_BODY placeholder, so the rendered
    # body is empty) drives the merge-only resume, exactly like the next
    # tick's _run_review_round.
    merged = review_merge.review_and_merge_if_clean(
        clone, TASK_BRANCH, "main", config,
        "owner/repo", 4, title="Review task", priority="normal",
        scene=_scene(
            review_round=scene_review_round,
            external="true" if external else "",
            pr_url=PR_URL if external else "u",
        ),
        review_record=review_wait.read_reviewed(clone),
        issue_body_sha256=pi_session.issue_body_sha256(""),
    )
    if not merged:
        return None
    return [body for body in comments if "Orbi merged PR:" in body][0]


def test_merge_record_zero_external_for_a_clean_engine_delivery(
        merge_clone, monkeypatch):
    """Contrast group 1 (Issue #833): the engine opens the PR and merges
    its own delivery — merged as-is: external_commits=0 commits=1."""
    delivery = _delivery_commit(merge_clone, "fix.txt", "delivery")
    run_state.write_run_state(RunContext(
        run_id="a1b2c3d4", issue=4, branch=TASK_BRANCH,
        worktree=merge_clone, source_repo="owner/repo",
    ))
    run_state.record_pushed_head(merge_clone, delivery)
    body = _run_merge_round(monkeypatch, merge_clone)
    assert "external_commits=0" in body
    assert "commits=1" in body


def test_squash_merged_delivery_completes_with_unknown_metrics(
        merge_clone, monkeypatch, caplog):
    """Issue #1480: a repository that disallows merge commits delivers via
    `--squash`. The single squashed commit on main is the PR's `mergeCommit`,
    so `confirm_merged` still resolves it, and the merge record skips the
    non-existent `M^1..M^2` window (metrics `unknown`) instead of failing."""
    delivery = _delivery_commit(merge_clone, "fix.txt", "delivery")
    run_state.write_run_state(RunContext(
        run_id="a1b2c3d4", issue=4, branch=TASK_BRANCH,
        worktree=merge_clone, source_repo="owner/repo",
    ))
    run_state.record_pushed_head(merge_clone, delivery)
    calls: list = []
    with caplog.at_level("INFO"):
        body = _run_merge_round(
            monkeypatch, merge_clone,
            repo_settings={"allow_merge_commit": False,
                           "allow_squash_merge": True,
                           "allow_rebase_merge": False},
            merge_style="squash", calls_out=calls,
        )
    assert body is not None
    assert "commits=unknown" in body
    assert "external_commits=unknown" in body
    merge_cmd = [c for c in calls if c[:3] == ["gh", "pr", "merge"]][0]
    assert merge_cmd[-1] == "--squash"
    assert merge_cmd[merge_cmd.index("--match-head-commit") + 1] == delivery
    assert "merged " in caplog.text and "method=--squash" in caplog.text


# ---------------------------------------------------------------------------
# Issue #2268: the gate's conflict sentence follows the message language
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("language_code, conflict, retry", [
    ("zh", "无法合并", "请解决冲突并重试"),
    ("en", "is not mergeable", "resolve conflicts and retry"),
])
def test_conflict_gate_comment_follows_the_message_language(
        merge_clone, monkeypatch, language_code, conflict, retry):
    """Issue #2268: the conflict sentence is Runner-authored prose, so the
    gate renders it in the run's message language. The SAME body goes to the
    Issue and to the PR, and both carry the sentence with the PR number and
    the raw `mergeable` value literal."""
    delivery = _delivery_commit(merge_clone, "fix.txt", "delivery")
    run_state.write_run_state(RunContext(
        run_id="a1b2c3d4", issue=4, branch=TASK_BRANCH,
        worktree=merge_clone, source_repo="owner/repo",
    ))
    run_state.record_pushed_head(merge_clone, delivery)
    issue_bodies: list[str] = []
    pr_bodies: list[str] = []
    assert _run_merge_round(
        monkeypatch, merge_clone, language_code=language_code,
        mergeable="CONFLICTING", comments_out=issue_bodies,
        pr_comments_out=pr_bodies,
    ) is None
    assert issue_bodies and pr_bodies
    for body in (issue_bodies[0], pr_bodies[0]):
        assert "PR #4" in body
        assert "mergeable=CONFLICTING" in body
        assert conflict in body
        assert retry in body
        # The run marker and the scene block survive the translation.
        assert "<!-- orbi:run=a1b2c3d4 -->" in body
        assert "<!-- orbi:scene:v1" in body
    # Only one language's prose is present: the sentence is rendered once.
    other = ("resolve conflicts and retry" if language_code == "zh"
             else "请解决冲突并重试")
    assert other not in issue_bodies[0]
    assert other not in pr_bodies[0]


def test_merge_record_counts_an_external_push_before_the_merge(
        merge_clone, monkeypatch, tmp_path):
    """Contrast group 2 (Issue #833): an external commit lands on the
    delivery branch, the engine re-reviews it as-is and merges —
    external_commits=1; the recorded engine head stays the delivery."""
    delivery = _delivery_commit(merge_clone, "fix.txt", "delivery")
    run_state.write_run_state(RunContext(
        run_id="a1b2c3d4", issue=4, branch=TASK_BRANCH,
        worktree=merge_clone, source_repo="owner/repo",
    ))
    run_state.record_pushed_head(merge_clone, delivery)
    # A second clone plays the external pusher.
    other = tmp_path / "external"
    subprocess.run(
        ["git", "clone", str(merge_clone.parent / "origin.git"), str(other)],
        capture_output=True, text=True, check=True,
    )
    git(other, "config", "user.email", "human@test.local")
    git(other, "config", "user.name", "Human")
    git(other, "checkout", TASK_BRANCH)
    (other / "external.txt").write_text("human line", encoding="utf-8")
    git(other, "add", "external.txt")
    git(other, "commit", "-m", "external commit")
    git(other, "push", "origin", TASK_BRANCH)
    # The engine's worktree learns the external head (the review session
    # fetches the branch it reviews) and freezes it as-is.
    git(merge_clone, "fetch", "origin", TASK_BRANCH)
    body = _run_merge_round(monkeypatch, merge_clone)
    assert "external_commits=1" in body
    assert "commits=2" in body


def test_merge_record_two_engine_fix_rounds_stay_external_zero(
        merge_clone, monkeypatch):
    """Contrast group 3 (Issue #833): both fix pushes are the engine's
    own (round 1 findings, round 2 fixes in-session and merges) —
    external_commits=0 with review_rounds=2."""
    delivery = _delivery_commit(merge_clone, "fix.txt", "delivery")
    run_state.write_run_state(RunContext(
        run_id="a1b2c3d4", issue=4, branch=TASK_BRANCH,
        worktree=merge_clone, source_repo="owner/repo",
    ))
    run_state.record_pushed_head(merge_clone, delivery)
    # Round 1: findings the session could not verify — ai-fix-needed.
    def findings_session():
        return _findings_verdict_text()

    assert _run_merge_round(
        monkeypatch, merge_clone, session=findings_session,
    ) is None

    # Round 2 (next tick, same worktree): the session pushes its fix
    # DURING the round (between the two freezes), the verdict covers
    # the pushed head, the merge lands.
    def fix_session():
        git(merge_clone, "checkout", TASK_BRANCH)
        (merge_clone / "fix2.txt").write_text("engine fix",
                                              encoding="utf-8")
        # Only the fix file: the run artifacts under .orbi/ are
        # excluded state, never part of a delivery commit (the runner
        # pins the local exclude in production).
        git(merge_clone, "add", "fix2.txt")
        git(merge_clone, "commit", "-m", "engine fix")
        git(merge_clone, "push", "origin", TASK_BRANCH)
        return _pass_verdict_text(head=_remote_head(merge_clone))

    # Issue #1626: the pushed fix is never merged in the tick that pushed
    # it — the round records the pass and defers.
    assert _run_merge_round(
        monkeypatch, merge_clone, session=fix_session,
        scene_review_round=1,
    ) is None
    assert review_wait.read_reviewed(merge_clone) == (
        _remote_head(merge_clone), pi_session.issue_body_sha256(""),
    )

    # Round 3 (next tick): the merge-only resume on the recorded head — no
    # session; both fix pushes are the engine's own.
    body = _run_merge_round(
        monkeypatch, merge_clone, scene_review_round=1,
    )
    assert body is not None
    assert "external_commits=0" in body
    assert "commits=2" in body
    assert "review_rounds=2" in body


def test_merge_record_survives_a_run_state_refresh_to_a_new_run_id(
        merge_clone, monkeypatch):
    """Resume (Issue #833): the interrupted run's push history survives
    the claim-time refresh — here under a NEW run id on the same
    worktree — so the contrast group's result is unchanged."""
    delivery = _delivery_commit(merge_clone, "fix.txt", "delivery")
    run_state.write_run_state(RunContext(
        run_id="a1b2c3d4", issue=4, branch=TASK_BRANCH,
        worktree=merge_clone, source_repo="owner/repo",
    ))
    run_state.record_pushed_head(merge_clone, delivery)
    run_state.write_run_state(RunContext(
        run_id="99fe00db", issue=4, branch=TASK_BRANCH,
        worktree=merge_clone, source_repo="owner/repo",
    ))
    assert review_merge.read_pushed_head(merge_clone) == delivery
    body = _run_merge_round(monkeypatch, merge_clone)
    assert "external_commits=0" in body


def test_merge_record_writes_unknown_when_the_push_history_is_lost(
        merge_clone, monkeypatch):
    """A recreated worktree (or any lost record) must degrade the
    metric to `unknown` — never a fabricated 0 (Issue #833)."""
    delivery = _delivery_commit(merge_clone, "fix.txt", "delivery")
    body = _run_merge_round(monkeypatch, merge_clone)
    assert "external_commits=unknown" in body
    assert "external_commits=0" not in body
    # The denominator is still computable from the merge commit alone.
    assert "commits=1" in body


def test_merge_commit_metrics_degrades_on_a_corrupt_or_foreign_record(
        merge_clone):
    """Unit contract of the metric: a corrupt state file and a recorded
    head that is not an ancestor of the merged head both read
    `unknown`; the merged delivery is never re-failed by its record."""
    delivery = _delivery_commit(merge_clone, "fix.txt", "delivery")
    git(merge_clone, "checkout", "main")
    (merge_clone / "b.txt").write_text("b", encoding="utf-8")
    git(merge_clone, "add", "b.txt")
    git(merge_clone, "commit", "-m", "second")
    base_tip = git(merge_clone, "rev-parse", "main")
    git(merge_clone, "merge", "--no-ff", delivery, "-m", "merge")
    merge_commit = git(merge_clone, "rev-parse", "HEAD")
    # Corrupt record.
    (merge_clone / ".orbi").mkdir(parents=True, exist_ok=True)
    (merge_clone / ".orbi" / "run-state.json").write_text(
        "{not json", encoding="utf-8")
    assert merge_exec.merge_commit_metrics(
        merge_clone, merge_commit, review_merge.read_pushed_head(merge_clone),
        review_merge.read_pushed_base(merge_clone),
    ) == ("unknown", "1")
    # A foreign head (the base tip is not a commit of the PR branch).
    assert merge_exec.merge_commit_metrics(
        merge_clone, merge_commit, base_tip, None,
    ) == ("unknown", "1")
    # A foreign base (a takeover record whose base the merged head does
    # not contain) degrades the same way.
    assert merge_exec.merge_commit_metrics(
        merge_clone, merge_commit, delivery, base_tip,
    ) == ("unknown", "1")
    # The honest record subtracts exactly the delivery commit.
    _seed_run_state(merge_clone)
    run_state.record_pushed_head(merge_clone, delivery)
    assert merge_exec.merge_commit_metrics(
        merge_clone, merge_commit, review_merge.read_pushed_head(merge_clone),
        review_merge.read_pushed_base(merge_clone),
    ) == ("0", "1")

def test_merge_commit_metrics_excludes_the_takeover_base(merge_clone):
    """Issue #833: a recorded `pushed_base` (the foreign head the
    engine's push line started from) is excluded from the engine count,
    so the taken-over commits stay external. Issue #1263 coverage of the
    ancestor-base branch."""
    contrib = _delivery_commit(merge_clone, "contrib.txt", "contributor work")
    (merge_clone / "engine.txt").write_text("e", encoding="utf-8")
    git(merge_clone, "add", "engine.txt")
    git(merge_clone, "commit", "-m", "engine work")
    engine = git(merge_clone, "rev-parse", "HEAD")
    git(merge_clone, "push", "origin", TASK_BRANCH)
    git(merge_clone, "checkout", "main")
    git(merge_clone, "merge", "--no-ff", TASK_BRANCH, "-m", "merge")
    merge_commit = git(merge_clone, "rev-parse", "HEAD")
    # commits = contrib + engine; engine = only the engine's own commit.
    assert merge_exec.merge_commit_metrics(
        merge_clone, merge_commit, engine, contrib,
    ) == ("1", "2")


def test_takeover_clean_verdict_never_merges_stops_at_triage(
        merge_clone, monkeypatch):
    """Issue #842 (D2): an external takeover's clean verdict is the
    engine's FINAL output — the merge gate never runs against the
    contributor's PR (origin/main is untouched; the fake's real local
    merge would have landed there), no `Orbi merged PR` record exists,
    and the triage conclusion (verdict, CI, report) stays on the Issue
    with the ticket at ai-blocked: a maintainer decides acceptance and
    the version. The verdict still covers the session's pushed fix
    head, so the conclusion is bound to the head it describes."""
    _delivery_commit(merge_clone, "contrib.txt", "contributor work")
    _seed_run_state(merge_clone)
    base_before = git(merge_clone, "rev-parse", "origin/main")

    # The takeover review session fixes on top of the contributor's
    # head and pushes; the verdict covers the pushed head.
    def takeover_fix():
        git(merge_clone, "checkout", TASK_BRANCH)
        (merge_clone / "reviewer-fix.txt").write_text(
            "x", encoding="utf-8")
        git(merge_clone, "add", "reviewer-fix.txt")
        git(merge_clone, "commit", "-m", "reviewer fix")
        git(merge_clone, "push", "origin", TASK_BRANCH)
        return _pass_verdict_text(head=_remote_head(merge_clone))

    comments: list = []
    assert _run_merge_round(
        monkeypatch, merge_clone, session=takeover_fix, external=True,
        comments_out=comments,
    ) is None
    assert git(merge_clone, "rev-parse", "origin/main") == base_before
    assert not [body for body in comments if "Orbi merged PR:" in body]
    conclusion = [body for body in comments if "external PR review" in body]
    assert len(conclusion) == 1
    assert "verdict=pass" in conclusion[0]
    assert "ai-blocked" in conclusion[0]
    assert "REVIEW_VERDICT" in conclusion[0]


def test_takeover_findings_then_clean_still_stops_at_triage(
        merge_clone, monkeypatch):
    """Issue #842 (D2): the takeover fix loop is unchanged — round 1
    pushes its fix and still emits findings (the ai-fix-needed round
    comment is posted) — but the round-2 clean verdict does not flip
    into a merge either: it stops at the triage state. The engine never
    merges the contributor's PR."""
    _delivery_commit(merge_clone, "contrib.txt", "contributor work")
    _seed_run_state(merge_clone)
    base_before = git(merge_clone, "rev-parse", "origin/main")

    # Round 1: the takeover session pushes its fix and still emits
    # findings — the round ends before the re-freeze record.
    def takeover_push_and_findings():
        git(merge_clone, "checkout", TASK_BRANCH)
        (merge_clone / "reviewer-fix.txt").write_text(
            "x", encoding="utf-8")
        git(merge_clone, "add", "reviewer-fix.txt")
        git(merge_clone, "commit", "-m", "reviewer fix")
        git(merge_clone, "push", "origin", TASK_BRANCH)
        return _findings_verdict_text(head=_remote_head(merge_clone))

    comments: list = []
    assert _run_merge_round(
        monkeypatch, merge_clone, session=takeover_push_and_findings,
        external=True, comments_out=comments,
    ) is None
    findings = [body for body in comments if "review round 1" in body]
    assert len(findings) == 1

    # Round 2 (next tick): clean pass over the same pushed head — the
    # D2 triage stop, never a merge.
    assert _run_merge_round(
        monkeypatch, merge_clone, scene_review_round=1, external=True,
        comments_out=comments,
    ) is None
    assert git(merge_clone, "rev-parse", "origin/main") == base_before
    conclusion = [body for body in comments if "external PR review" in body]
    assert len(conclusion) == 1
    assert "verdict=pass" in conclusion[0]


def test_merge_record_engine_fix_push_across_rounds_stays_external_zero(
        merge_clone, monkeypatch):
    """A fix push whose round ended without the re-freeze record (the
    session pushed its fix and still emitted findings, prompt_review's
    fix-then-findings path) is still the engine's own work: the next
    round adopts the frozen head — identical to the worktree's
    checked-out head — into the push history (Issue #833)."""
    delivery = _delivery_commit(merge_clone, "fix.txt", "delivery")
    _seed_run_state(merge_clone)
    run_state.record_pushed_head(merge_clone, delivery)

    def push_and_findings():
        git(merge_clone, "checkout", TASK_BRANCH)
        (merge_clone / "fix2.txt").write_text(
            "engine fix round1", encoding="utf-8")
        git(merge_clone, "add", "fix2.txt")
        git(merge_clone, "commit", "-m", "engine fix round1")
        git(merge_clone, "push", "origin", TASK_BRANCH)
        return _findings_verdict_text(head=_remote_head(merge_clone))

    assert _run_merge_round(
        monkeypatch, merge_clone, session=push_and_findings,
    ) is None

    # Round 2 (next tick): clean pass over the SAME pushed head — both
    # commits are the engine's own.
    body = _run_merge_round(
        monkeypatch, merge_clone, scene_review_round=1,
    )
    assert body is not None
    assert "external_commits=0" in body
    assert "commits=2" in body


def test_record_pushed_head_degrades_without_the_run_state(
        tmp_path, caplog):
    """Recording is bypass-safe (Issue #73): the fields only feed the
    merge record, so a recreated worktree's missing state file logs
    `pushed_head_unrecorded` and continues — the merge record degrades
    to `unknown` and the delivery is never re-failed by its own
    observability input (Issue #833)."""
    caplog.set_level("WARNING")
    run_state.record_pushed_head(tmp_path, "a" * 40)
    run_state.record_pushed_base(tmp_path, "b" * 40)
    assert review_merge.read_pushed_head(tmp_path) is None
    assert review_merge.read_pushed_base(tmp_path) is None
    assert "pushed_head_unrecorded" in caplog.text


def test_rendered_issue_body_hash_follows_the_template(tmp_path):
    """Issue #1626: the hash a session records and a merge-only tick
    compares comes from the same template rule — a prompt that does not
    consume the Issue body renders an empty one. Issue #2333: a hand-built
    config carries the `Path(".")` placeholder instead of a template, so
    the stock prompt is assumed and the body is the reviewed input."""
    body = "the issue body"
    template = tmp_path / "prompt_review.md"
    template.write_text("Review.\n{{ISSUE_BODY}}\n", encoding="utf-8")
    assert pi_session.rendered_issue_body_sha256(template, body) == (
        pi_session.issue_body_sha256(body)
    )
    template.write_text("Review only.\n", encoding="utf-8")
    assert pi_session.rendered_issue_body_sha256(template, body) == (
        pi_session.issue_body_sha256("")
    )
    assert pi_session.rendered_issue_body_sha256(Path("."), body) == (
        pi_session.issue_body_sha256(body)
    )


def test_run_state_review_record_lifecycle(tmp_path):
    """Issue #1626: the review record lives in the run state; it is only
    readable when both fields are non-empty and a corrupt or missing file
    authorizes nothing."""
    # No state file: nothing to record, clear, update or read.
    review_wait.record_reviewed(tmp_path, "h1", "b" * 64)
    review_wait.clear_reviewed(tmp_path)
    review_wait.update_reviewed_head(tmp_path, "h2")
    assert review_wait.read_reviewed(tmp_path) is None

    # A valid state with no record: clear/update are no-ops.
    _seed_run_state(tmp_path)
    review_wait.clear_reviewed(tmp_path)
    review_wait.update_reviewed_head(tmp_path, "h2")
    assert review_wait.read_reviewed(tmp_path) is None

    # A record with both fields reads back and updates.
    review_wait.record_reviewed(tmp_path, "h1", "b" * 64)
    assert review_wait.read_reviewed(tmp_path) == ("h1", "b" * 64)
    review_wait.update_reviewed_head(tmp_path, "h2")
    assert review_wait.read_reviewed(tmp_path) == ("h2", "b" * 64)

    # A partial record authorizes nothing (and update is a no-op).
    state_path = tmp_path / ".orbi" / "run-state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state.pop("reviewed_issue_body_sha256")
    state_path.write_text(json.dumps(state), encoding="utf-8")
    assert review_wait.read_reviewed(tmp_path) is None
    review_wait.update_reviewed_head(tmp_path, "h3")
    assert review_wait.read_reviewed(tmp_path) is None

    # clear_reviewed removes both fields.
    review_wait.record_reviewed(tmp_path, "h1", "b" * 64)
    review_wait.clear_reviewed(tmp_path)
    assert review_wait.read_reviewed(tmp_path) is None

    # A corrupt state file authorizes nothing and never fails the record
    # lifecycle (the resume readers fail the run separately).
    state_path.write_text("{bad", encoding="utf-8")
    assert review_wait.read_reviewed(tmp_path) is None
    review_wait.clear_reviewed(tmp_path)
    review_wait.record_reviewed(tmp_path, "h1", "x")
    review_wait.update_reviewed_head(tmp_path, "h2")
    assert review_wait.read_reviewed(tmp_path) is None


def test_write_run_state_preserves_the_review_record(tmp_path):
    """Issue #1626: a run-state refresh keeps the recorded pass and body
    hash, like the push history."""
    _seed_run_state(tmp_path)
    review_wait.record_reviewed(tmp_path, "h1", "b" * 64)
    run_state.write_run_state(RunContext(
        run_id="99fe00db", issue=4, branch="branch",
        worktree=tmp_path, source_repo="owner/repo",
    ))
    assert review_wait.read_reviewed(tmp_path) == ("h1", "b" * 64)


# ---------------------------------------------------------------------------
# the round's behavior golden (Issue #1858)
# ---------------------------------------------------------------------------

_TRACE_GOLDEN = (
    Path(__file__).resolve().parent / "golden" / "review-round-trace.txt"
)
_TRACE_SCENARIOS = (
    "clean-merge", "findings", "gate-failure", "handoff", "deferred",
)
# Values that legitimately differ between two runs of the same code: the
# engine checkout's own HEAD (the runner fingerprint every comment
# carries). The round's worktree path is normalised in _render_trace.
_TRACE_NORMALISERS = (
    (re.compile(r"<!-- runner=[^>]* -->"), "<!-- runner=<fingerprint> -->"),
)


def _scenario_gate(scenario, calls):
    """The faked merge gate of one trace scenario, recording its call.

    `clean-merge` answers a landed merge; `gate-failure`, `handoff`
    and `deferred` raise the three gate outcomes the round handles
    itself; a `findings` round never reaches the gate.
    """
    def gate(worktree, pr, base_branch, **kwargs):
        calls.append({
            "pr": pr["number"], "head": pr["head_oid"],
            "base": base_branch, "repo_dir": str(kwargs["repo_dir"]),
            "issue": kwargs["issue_number"], "run_id": kwargs["run_id"],
            "language": kwargs["language_code"],
        })
        if scenario == "gate-failure":
            raise review_merge.RecoverableMergeGateError(
                "PR #4 head h1 is behind latest remote base origin/main "
                "(b2); absorb the latest base, rerun tests and review, "
                "then retry"
            )
        if scenario == "handoff":
            raise runner.MergeHandoffRequired(
                "approval required",
                preflight=["merge_gate: FAILED exact repair action"],
            )
        if scenario == "deferred":
            raise review_merge.DeliveryDeferred(
                "PR #4 CI is still running (tests); the merge is deferred "
                "to the next tick"
            )
        return {**_pr(), "merged": True}
    return gate


def _journal_lines(caplog) -> list[str]:
    """The round's journal events, in order, as `LEVEL kind=...` lines.

    A record counts as an event when its first field is a registered kind
    (`journal.JOURNAL_EVENTS`), so `run_command`'s own context lines
    stay out of the trace.
    """
    return [
        f"{record.levelname} {record.getMessage()}"
        for record in caplog.records
        if record.name == journal.LOGGER.name
        and record.getMessage().split(" ", 1)[0] in journal.JOURNAL_EVENTS
    ]


def _render_trace(answer, events, gate_calls, journal_lines,
                  worktree: Path) -> str:
    """One scenario's externally visible record, normalised to text.

    `events` is `_merged_round`'s ordered write list: a gh command, a
    label edit or an Issue comment body. Progress-comment writes
    (`gh api`) are bypass observability with their own tests, so the
    trace keeps the round's own effects only.
    """
    lines = [f"answer: {answer}"]
    for event in events:
        if isinstance(event, list):
            if event[:2] == ["gh", "api"]:
                continue
            lines.append("command " + json.dumps(event))
        elif event[0] == "comment":
            lines.append("comment")
            lines.extend("  " + line for line in event[1].splitlines())
        else:
            lines.append("label " + json.dumps(event[1], sort_keys=True))
    lines.append(
        "merge_gate: " + json.dumps(gate_calls, sort_keys=True)
        if gate_calls else "merge_gate: not called"
    )
    lines.append("journal:")
    lines.extend("  " + line for line in journal_lines)
    text = "\n".join(lines) + "\n"
    for pattern, replacement in _TRACE_NORMALISERS:
        text = pattern.sub(replacement, text)
    return text.replace(str(worktree), "<worktree>")


def test_review_round_behavior_golden(monkeypatch, tmp_path, caplog):
    """Issue #1858: the round's behavior is pinned byte for byte.

    `_review_and_merge_round` was split into named phase helpers with no
    behavior change. `tests/golden/review-round-trace.txt` was captured
    from the unmodified source (the base commit) and records, per round
    outcome, the exact round comment bodies, label transitions, merge
    gate call (the merge call) and maintainer-handoff comment, plus the
    journal events in order. A reworded comment, a reordered label
    transition, a changed merge call or a skipped/added journal event
    fails here — no manual diff.

    Set `ORBI_UPDATE_REVIEW_ROUND_GOLDEN=1` only when the behavior is
    meant to change.
    """
    traces = []
    for scenario in _TRACE_SCENARIOS:
        caplog.clear()
        gate_calls: list = []
        verdict = (
            _findings_verdict_text() if scenario == "findings"
            else _pass_verdict_text()
        )
        with caplog.at_level(logging.INFO, logger=journal.LOGGER.name):
            answer, events = _merged_round(
                monkeypatch, tmp_path,
                gate=_scenario_gate(scenario, gate_calls), verdict=verdict,
            )
        traces.append(
            f"## scenario: {scenario}\n"
            + _render_trace(
                answer, events, gate_calls, _journal_lines(caplog), tmp_path,
            )
        )
    _check_golden("\n".join(traces), _TRACE_GOLDEN)


def _check_golden(trace: str, path: Path) -> None:
    """Freeze the trace on demand, then require the file to match it."""
    if os.environ.get("ORBI_UPDATE_REVIEW_ROUND_GOLDEN") == "1":
        path.write_text(trace, encoding="utf-8")
    assert trace == path.read_text(encoding="utf-8")


def test_review_round_trace_golden_regeneration_writes_the_file(
        monkeypatch, tmp_path):
    """The regeneration switch is a write + compare, nothing else."""
    monkeypatch.setenv("ORBI_UPDATE_REVIEW_ROUND_GOLDEN", "1")
    target = tmp_path / "review-round-trace.txt"
    _check_golden("## scenario: clean-merge\n", target)
    assert target.read_text(encoding="utf-8") == "## scenario: clean-merge\n"


def test_review_round_is_a_thin_orchestration_of_named_phases():
    """Issue #1858 acceptance: the round reads as an orchestration.

    `_review_and_merge_round` stays under 100 lines and each extracted
    phase stays under 150, so the split cannot silently regress into one
    long function again.
    """
    round_lines, _ = inspect.getsourcelines(
        review_merge._review_and_merge_round,
    )
    assert len(round_lines) < 100, len(round_lines)
    phases = [
        name for name in vars(review_merge)
        if name.startswith("_round_") and name.endswith("_phase")
    ]
    assert phases, "the round names its phases"
    for name in sorted(phases):
        lines, _ = inspect.getsourcelines(getattr(review_merge, name))
        assert len(lines) < 150, (name, len(lines))


# ---------------------------------------------------------------------------
# closeout golden: the merge execution posts the same bytes (Issue #1857)
#
# `merge_gate`, `confirm_merged`, `merge_commit_metrics`,
# `sync_base_checkout` and the human-review checklist moved out of this
# module into `orbi.merge_exec`. The behaviour they own is user-visible:
# the merged receipt comment with its `ai-merged` label transition, and
# the `ai-blocked` merge-skip comment that changes NO label. Both are
# pinned byte for byte against `tests/golden/merge-closeout.txt`, which
# was captured from the unmodified base tree BEFORE the move, so the
# extraction is proven behaviour-preserving instead of diffed by hand.
# The two outcome tests that already drive these paths assert it:
# `test_review_and_merge_clean_verdict_merges_and_labels_merged` and
# `test_merge_gate_skips_merge_when_issue_is_blocked`.
# ---------------------------------------------------------------------------

CLOSEOUT_GOLDEN = Path(__file__).resolve().parent / "golden" / "merge-closeout.txt"
_CLOSEOUT_SECTION = re.compile(r"^<<<golden:([a-z-]+)>>>$", re.MULTILINE)


def closeout_golden() -> dict:
    """The recorded closeout sections, keyed by their `<<<golden:...>>>` name."""
    text = CLOSEOUT_GOLDEN.read_text(encoding="utf-8")
    matches = list(_CLOSEOUT_SECTION.finditer(text))
    assert matches, f"the closeout golden has no sections: {CLOSEOUT_GOLDEN}"
    sections = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections[match.group(1)] = text[match.end():end].strip("\n")
    return sections
