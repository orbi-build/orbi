"""Issue #763: the human acceptance gate.

The carrier of the gate is the human-only label `ai-human-review`; the
waiting reuses the release-waiting shape (ticket back to `ai-ready`,
opened-PR anchor kept, slot released, no review session); the checklist
is the readable face posted once per delivery when the PR opens. The
gate short-circuits BEFORE the scene, the worktree or any Pi session —
one label read plus local evidence reads decide.

`orbi.human_review` is the pure half (classification, rendering); the
runner tests below cover the wiring in `_run_review_round`.
"""
from orbi import config as config_domain
import json
from unittest.mock import Mock

import pytest

from orbi import delivery_labels as dl
from orbi import human_review
from orbi import scene

import orbi.failure_report as failure_report
import orbi.runner as runner
import orbi.merge_exec as merge_exec
import orbi.review_merge as review_merge
from seam import seam

REPO = "owner/repo"
PR_URL = f"https://github.com/{REPO}/pull/46"
RUN_ID = "a1b2c3d4"
BRANCH = "orbi/owner-repo-issue-39"
BASE_SHA = "abc123def456"


# ------------------------------------------------------- pure: classification


@pytest.fixture(autouse=True)
def _repository_permissions(monkeypatch):
    """Issue #1806: the trusted comments in these scenarios are written
    by a repository maintainer (`maintainer`); a non-writer names an
    outsider. The read is answered here so each inline `gh` fake keeps
    modelling only the command it exists for.
    """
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


PASSING = [{"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"}]


def test_build_checklists_column1_carries_the_observed_checks():
    # Issue #1613: only a passing PR CI result is evidence the run
    # verified; column 1 carries it. Issue #2339: it carries the checks
    # the rollup reported, never a test layer it did not establish.
    checklist = human_review.build_checklist(
        rollup=PASSING,
        changed_files=["src/orbi/runner.py"], language_code="en",
        pr_url=PR_URL,
    )
    shown = "\n".join(checklist["column1"])
    assert "reported no failing check" in shown
    assert "observed: tests=SUCCESS" in shown
    assert "automated assertions cover" not in shown
    assert "code and interface layers" not in shown
    # The count is evidence only because the diff was read here.
    assert "Changed files: 1" in shown
    # The business-intent item fires: a non-test source file changed.
    assert len(checklist["column2"]) == 1
    assert "Intent judgment" in checklist["column2"][0]


@pytest.mark.parametrize("rollup,files", [
    # Issue #2339, manifestation 1: a formatter-only rollup.
    ([{"name": "docs-format", "status": "COMPLETED",
       "conclusion": "SUCCESS"}], ["README.md"]),
    # Issue #2339, manifestation 2: an entirely skipped rollup and a
    # changed-file list that could not be read.
    ([{"name": "integration", "status": "COMPLETED",
       "conclusion": "SKIPPED"}], None),
])
def test_checklist_never_claims_a_test_layer(rollup, files):
    """The audit fixture (Issue #2339): neither a formatter-only nor an
    entirely skipped rollup measures a test layer, and an unreadable diff
    must never be reported as a numeric count."""
    checklist = human_review.build_checklist(
        rollup=rollup, changed_files=files, language_code="en",
        pr_url=PR_URL,
    )
    shown = "\n".join(checklist["column1"])
    observed = rollup[0]
    assert f"{observed['name']}={observed['conclusion']}" in shown
    assert "automated assertions cover" not in shown
    if files is None:
        assert "Changed files" not in shown
        assert "0 files changed" not in shown
        assert any("Unreadable changed-file" in item
                   for item in checklist["column2"])


def test_build_checklists_column2_adds_ui_and_deploy_dimensions():
    checklist = human_review.build_checklist(
        rollup=PASSING,
        changed_files=[
            "src/orbi/runner.py",
            "templates/index.html",
            ".github/workflows/ci.yml",
        ], language_code="en", pr_url=PR_URL,
    )
    joined = "\n".join(checklist["column2"])
    assert "Intent judgment" in joined
    assert "UI" in joined
    assert "External-environment verification" in joined


def test_build_checklists_docs_changes_do_not_trigger_the_intent_item():
    """Docs changes are not source changes: they carry no business-intent
    item (the classifier stays data-driven; the issue's column-2
    dimensions are intent, UI, external environment)."""
    checklist = human_review.build_checklist(
        rollup=PASSING,
        changed_files=["docs/workflow.mdx", "README.md"], language_code="en",
        pr_url=PR_URL,
    )
    assert checklist["column2"] == []


def test_build_checklists_tests_only_delivery_has_an_empty_column2():
    """A tests-only delivery changed no machine-unverifiable dimension:
    the empty column 2 is the target state and must be expressible."""
    checklist = human_review.build_checklist(
        rollup=PASSING,
        changed_files=["tests/test_new.py", "tests/conftest.py"],
        language_code="en", pr_url=PR_URL,
    )
    assert checklist["column1"]
    assert checklist["column2"] == []


def test_build_checklists_missing_check_status_lands_in_column2():
    """A head with no checks (or none yet) has no test evidence: the
    item stays in column 2 and the gate holds (Issue #1613)."""
    for rollup in (
        None,
        [],
        [{"name": "tests", "status": "IN_PROGRESS"}],
        [{"name": "tests", "status": "COMPLETED", "conclusion": "FAILURE"}],
    ):
        checklist = human_review.build_checklist(
            rollup=rollup,
            changed_files=["tests/test_new.py"], language_code="en",
            pr_url=PR_URL,
        )
        assert any("Missing test evidence" in item for item in checklist["column2"])
        assert not checklist["column1"]


def test_build_checklists_unreadable_diff_lands_in_column2():
    checklist = human_review.build_checklist(
        rollup=PASSING,
        changed_files=None, language_code="en", pr_url=PR_URL,
    )
    assert any("Unreadable changed-file" in item for item in checklist["column2"])
    # Issue #2339: an unread diff establishes no count.
    assert not any("Changed files" in item for item in checklist["column1"])


def test_build_checklists_degenerate_paths_never_crash_the_classifier():
    """A degenerate changed path (an empty string) classifies as nothing
    test/docs/UI/deploy-shaped — the conservative intent item still
    fires (garbage in holds the gate, it never passes it)."""
    checklist = human_review.build_checklist(
        rollup=PASSING,
        changed_files=["", "//"], language_code="en", pr_url=PR_URL,
    )
    assert any("Intent judgment" in item for item in checklist["column2"])
    assert not any("UI" in item for item in checklist["column2"])
    assert not any("External-environment verification" in item for item in checklist["column2"])


# ------------------------------------------------------- pure: rendering

def _render(**overrides):
    kwargs = dict(
        run_id=RUN_ID,
        pr_url=PR_URL,
        checklist={"column1": ["测试结果：10 passed"], "column2": ["Intent judgment"]},
        language_code="en",
    )
    kwargs.update(overrides)
    return human_review.render_checklist_comment(**kwargs)


def test_rendered_checklist_carries_the_run_marker_and_machine_block():
    body = _render()
    assert body.startswith(f"<!-- orbi:run={RUN_ID} -->")
    assert "run_id=" in body
    start = body.index("<!-- orbi:human-review\n")
    payload = body[start + len("<!-- orbi:human-review\n"):]
    data = json.loads(payload.split("-->")[0])
    assert data["schema"] == 1
    assert data["run_id"] == RUN_ID
    assert data["column1"] == ["测试结果：10 passed"]
    assert data["column2"] == ["Intent judgment"]


def test_rendered_checklist_never_counts_as_a_review_round():
    """The hard constraint: the checklist must not start any line with
    `Orbi review round ` — `review_rounds_so_far` counts such lines and
    a checklist would burn the bounded review budget."""
    body = _render()
    assert failure_report.review_rounds_so_far([
        {"body": body, "authorAssociation": "OWNER",
         "author": {"login": "maintainer"}},
    ], repo="owner/repo") == 0
    assert not any(
        line.startswith("Orbi review round ") for line in body.splitlines()
    )


def test_rendered_checklist_names_both_columns_and_the_pr():
    body = _render()
    assert "Column 1" in body and "Column 2" in body
    assert PR_URL in body
    # Issue #805: no declared test command — the review instruction
    # names the repository's own test suite.
    assert "repository's own test suite" in body
    # Copy discipline (website#128): the checklist never claims a
    # guarantee of correctness/direction.
    assert "guarantee" not in body.lower()


def test_rendered_checklist_empty_column2_says_no_human_intervention():
    body = _render(checklist={"column1": ["x"], "column2": []})
    assert "no human intervention needed" in body
    assert "ai-human-review" in body


# ------------------------------------------------------- runner: the config

def test_load_config_human_review_gate_defaults_off_and_validates(tmp_path):
    """Issue #763 section 6: the switch is a HOST config key (the gate is
    the deployment operator's trust decision, like `allow_stale_runner`
    — never a repository-writable delivery policy), default OFF = the
    exact pre-#763 behavior."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text('source_repos = ["owner/repo"]\n',
                           encoding="utf-8")
    config = config_domain.load_config(config_path)
    assert config.human_review_gate is False
    config_path.write_text(
        'source_repos = ["owner/repo"]\nhuman_review_gate = true\n',
        encoding="utf-8",
    )
    assert config_domain.load_config(config_path).human_review_gate is True
    config_path.write_text(
        'source_repos = ["owner/repo"]\nhuman_review_gate = "yes"\n',
        encoding="utf-8",
    )
    with pytest.raises(
        ValueError, match="human_review_gate must be a boolean",
    ):
        config_domain.load_config(config_path)


# ------------------------------------------------------- runner: the gate

def _scene_comments():
    return [
        {
            "body": (
                f"<!-- orbi:run={RUN_ID} -->\n"
                + scene.render(scene.Scene(
                    run_id=RUN_ID, base_branch="main",
                    base_sha=BASE_SHA, pr_url=PR_URL,
                ))
                + f"\nOrbi opened PR: {PR_URL}"
            ),
            "authorAssociation": "OWNER",
            "author": {"login": "maintainer"},
        },
    ]


def _gate_config(tmp_path, *, gate=True, dispatch_label=None):
    return config_domain.RunnerConfig(
        repo_dir=tmp_path, base_branch="main", base_sha=BASE_SHA,
        human_review_gate=gate, dispatch_label=dispatch_label,
    )


@pytest.fixture()
def gate_env(tmp_path, monkeypatch, bind_run_id):
    """A delivered worktree plus the label/scene/diff fakes
    `_run_review_round` reads. Issue #1613: only the PR head's CI check
    status is test evidence, so the fixture writes no local test log. The
    review session is a Mock: the gate must start none."""
    worktree = runner.worktree_path(tmp_path, REPO, 39, RUN_ID)
    (worktree / ".orbi").mkdir(parents=True)
    calls = {"labels": [], "comments": 0, "diff": 0, "posted": [],
             "served": _scene_comments(), "read_fails": False}

    def fake_run(command, **kwargs):
        if command[:2] == ["git", "diff"]:
            calls["diff"] += 1
            return "src/orbi/runner.py\n"
        if command[:3] == ["git", "branch", "--show-current"]:
            return BRANCH
        if command[:2] == ["gh", "api"]:
            # Progress reads/writes of the failure-classification path
            # (a bypass; the shape only needs to be JSON).
            return json.dumps([
                {"id": 77, "body": "x"},
            ])
        if command[:3] in (["gh", "issue", "comment"],
                           ["gh", "pr", "comment"]):
            # A posted comment joins the history the next read serves.
            calls["posted"].append(command[-1])
            calls["served"].append({"body": command[-1]})
            return json.dumps({"id": 78, "body": "x"})
        raise AssertionError(f"unexpected command: {command}")

    reviews = []

    def fake_review(worktree, branch, base_branch, config, repo, number,
                    **kwargs):
        reviews.append((worktree, branch, config))
        return False

    monkeypatch.setattr(seam, "run_command", fake_run)
    monkeypatch.setattr(seam, "issue_labels",
                        lambda *a, **k: ["ai-pr-opened"])
    def fake_comments(*args, **kwargs):
        calls["comments"] += 1
        # Issue #2336: an unknown outcome is a read that fails.
        if calls["read_fails"]:
            raise RuntimeError("github read outage")
        return calls["served"]

    monkeypatch.setattr(seam, "issue_comments", fake_comments)
    # Issue #2426: a delivery-label change is ONE whole-set replacement,
    # so the fixture records the set it wrote.
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: calls["labels"].append(list(labels)),
    )
    monkeypatch.setattr(review_merge, "review_and_merge_if_clean", fake_review)
    bind_run_id(RUN_ID)
    return {"worktree": worktree, "calls": calls, "reviews": reviews}


def _round(config):
    # Issue #1613: the PR head's checks are the test evidence; a passing
    # rollup is what the gate needs to treat the delivery as verified.
    return review_merge._run_review_round(
        PR_URL, {"number": 39, "title": "task"}, config, REPO,
        checks=[{"name": "tests", "status": "COMPLETED",
                 "conclusion": "SUCCESS"}],
    )


def test_gate_off_runs_the_review_exactly_like_today(gate_env, tmp_path):
    outcome = _round(_gate_config(tmp_path, gate=False))
    assert outcome is False
    assert gate_env["reviews"]
    assert gate_env["calls"]["labels"] == []
    # The fixture fake is strict: anything outside the recorded gh/git
    # surface fails the test loudly instead of answering garbage.
    with pytest.raises(AssertionError, match="unexpected command"):
        runner.run_command(["definitely", "not", "a", "known", "command"])


def test_gate_on_with_column2_holds_without_any_session(gate_env, tmp_path):
    """The core acceptance: the gate fires before the scene, the
    worktree or any review session. Issue #2309: a waiting ticket is NOT
    queued — the wait adds no label, so the ticket keeps only its
    opened-PR anchor and this tick writes nothing."""
    outcome = _round(_gate_config(tmp_path))
    assert outcome is None
    assert gate_env["reviews"] == []
    # One comment read — the checklist reconciliation (Issue #2336) — and
    # no scene read: the wait still costs no review budget.
    assert gate_env["calls"]["comments"] == 1
    assert gate_env["calls"]["labels"] == []


@pytest.mark.parametrize(("waiting_labels", "expected_labels"), [
    # The steady wait: the anchor alone is the waiting state, so the tick
    # writes nothing at all (Issue #2309).
    (["ai-pr-opened"], []),
    # A ticket claimed before the upgrade still carries the queue label:
    # the wait removes it in the same ONE whole-set write (Issue #2426).
    (["ai-ready", "ai-pr-opened"], [["ai-pr-opened"]]),
])
def test_gate_on_waiting_tick_writes_only_a_label_change(
    gate_env, tmp_path, monkeypatch, waiting_labels, expected_labels,
):
    """Issue #2309: a waiting ticket keeps its opened-PR anchor and is NOT
    queued — the wait patch fires only when a label would change, so a
    second tick ends with the same label set and no write."""
    monkeypatch.setattr(seam, "issue_labels",
        lambda *a, **k: waiting_labels,
    )
    outcome = _round(_gate_config(tmp_path))
    assert outcome is None
    assert gate_env["calls"]["labels"] == expected_labels
    assert gate_env["reviews"] == []


def test_gate_wait_reconciles_the_missing_checklist_once(
    gate_env, tmp_path,
):
    """Issue #2336: the PR-open checklist write is a bypass, so a transient
    failure used to leave the gate waiting for an artifact the Issue never
    received. The wait reconciles from a complete read — absent publishes
    it once (the PR link and the `ai-human-review` instruction ride in the
    body), present appends nothing."""
    assert _round(_gate_config(tmp_path)) is None
    checklists = [
        body for body in gate_env["calls"]["posted"]
        if human_review.CHECKLIST_MARKER in body
    ]
    assert len(checklists) == 1
    assert PR_URL in checklists[0]
    assert dl.HUMAN_REVIEW_LABEL in checklists[0]

    assert _round(_gate_config(tmp_path)) is None
    assert [
        body for body in gate_env["calls"]["posted"]
        if human_review.CHECKLIST_MARKER in body
    ] == checklists
    assert gate_env["reviews"] == []
    assert gate_env["calls"]["labels"] == []


def test_gate_wait_publishes_nothing_on_an_unknown_read(
    gate_env, tmp_path, caplog,
):
    """Issue #2336/#2338: a failed read is an UNKNOWN outcome, and a
    duplicate is the one thing the recovery must never add — so nothing is
    published, the wait holds, the failure is journaled, and the next
    healthy tick publishes the checklist once."""
    gate_env["calls"]["read_fails"] = True
    caplog.set_level("INFO")
    assert _round(_gate_config(tmp_path)) is None
    assert gate_env["calls"]["posted"] == []
    assert "human_review_checklist_failed" in caplog.text
    assert gate_env["reviews"] == []

    gate_env["calls"]["read_fails"] = False
    assert _round(_gate_config(tmp_path)) is None
    assert len([
        body for body in gate_env["calls"]["posted"]
        if human_review.CHECKLIST_MARKER in body
    ]) == 1


def test_gate_on_clears_the_resolved_queue_label_of_a_custom_dispatch(
    gate_env, tmp_path, monkeypatch,
):
    """Issue #1775/#2309: the guard reads the repository's RESOLVED claim
    label, so a `ship` repository's pre-upgrade residue is the label the
    wait clears — never the host default."""
    monkeypatch.setattr(seam, "issue_labels",
        lambda *a, **k: ["ship", "ai-pr-opened"],
    )
    outcome = _round(_gate_config(tmp_path, dispatch_label="ship"))
    assert outcome is None
    assert gate_env["calls"]["labels"] == [["ai-pr-opened"]]
    assert gate_env["reviews"] == []


def test_gate_on_with_the_human_label_runs_the_review(gate_env, tmp_path,
                                                      monkeypatch):
    monkeypatch.setattr(seam, "issue_labels",
        lambda *a, **k: ["ai-pr-opened", dl.HUMAN_REVIEW_LABEL],
    )
    outcome = _round(_gate_config(tmp_path))
    assert outcome is False
    assert gate_env["reviews"]
    assert gate_env["calls"]["labels"] == []


def test_gate_on_with_empty_column2_passes_without_the_label(
    gate_env, tmp_path, monkeypatch,
):
    monkeypatch.setattr(seam, "issue_labels",
        lambda *a, **k: ["ai-pr-opened"],
    )
    monkeypatch.setattr(seam, "run_command",
        lambda command, **kwargs: "tests/test_new.py\n",
    )
    outcome = _round(_gate_config(tmp_path))
    assert outcome is False
    assert gate_env["reviews"]
    assert gate_env["calls"]["labels"] == []


def test_gate_on_without_checks_holds_on_the_missing_evidence(
    gate_env, tmp_path, monkeypatch,
):
    """Issue #1613: the test evidence is the PR head's CI status — a head
    with no checks has none, so the evidence item stays in column 2 and
    the gate holds even for a tests-only delivery (it never fell back to
    a local test log)."""
    monkeypatch.setattr(seam, "issue_labels",
        lambda *a, **k: ["ai-pr-opened"],
    )
    monkeypatch.setattr(seam, "run_command",
        lambda command, **kwargs: "tests/test_new.py\n",
    )
    outcome = review_merge._run_review_round(
        PR_URL, {"number": 39, "title": "task"}, _gate_config(tmp_path), REPO,
        checks=[],
    )
    assert outcome is None
    assert gate_env["reviews"] == []
    assert gate_env["calls"]["labels"] == []


def test_gate_on_with_missing_worktree_falls_through_to_recovery(
    gate_env, tmp_path,
):
    """A missing worktree keeps the existing resume-recovery semantics:
    the gate must not swallow the recoverable-failure path, so it only
    decides when the evidence directory exists."""
    import shutil

    shutil.rmtree(gate_env["worktree"])
    outcome = _round(_gate_config(tmp_path))
    # The scene path ran (the gate holds read no comments) and the
    # existing recoverable classification applied (ai-fix-needed).
    assert outcome is None
    assert gate_env["calls"]["comments"] >= 1
    assert ["ai-fix-needed"] in gate_env["calls"]["labels"]
    assert gate_env["reviews"] == []


def test_gate_hold_does_not_consume_the_review_round_budget(gate_env,
                                                           tmp_path):
    """The waiting primitive never touches `ai-fix-needed` and never
    posts a review-round comment: the budget a later human-labeled
    review finds is the budget the delivery had before the wait."""
    _round(_gate_config(tmp_path))
    comments = _scene_comments()
    assert failure_report.review_rounds_so_far(
        comments, run_id=RUN_ID, repo="owner/repo",
    ) == 0


def test_delivered_changed_files_failure_is_missing_evidence(
    tmp_path, monkeypatch,
):
    worktree = tmp_path / "wt"
    worktree.mkdir()

    def boom(command, **kwargs):
        raise RuntimeError("git down")

    monkeypatch.setattr(seam, "run_command", boom)
    assert merge_exec.delivered_changed_files(worktree, "main") is None
    # Missing evidence lands in column 2 (the gate holds).
    checklist = human_review.build_checklist(
        rollup=PASSING, changed_files=None, language_code="en",
        pr_url=PR_URL,
    )
    assert any("Unreadable changed-file" in item for item in checklist["column2"])
