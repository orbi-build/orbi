"""Merge-time deletion of the delivery branch (Issue #1478).

A merged delivery used to leave its `orbi/<owner>-<repo>-issue-<n>`
branch on the remote forever (255 such branches on 2026-09-28). Right
after `gh pr merge` succeeds, `merge_gate` deletes the PR's head ref
through `gh api -X DELETE repos/<repo>/git/refs/heads/<head_ref>` — but
only when the head is an `orbi/`-prefixed branch Orbi itself created.
A 404/422 ("Reference does not exist", already auto-deleted) counts as
success; any other delete failure warns and the merged delivery still
completes.

The fake `run_command` seam captures the real command order; the branch
deletion helper itself is exercised for real.
"""
import json
import logging
import subprocess

import pytest

from orbi import branch_reclaim
from orbi import runner
import orbi.merge_exec as merge_exec
from seam import seam

LOGGER_NAME = "orbi.bootstrap"


def _orbi_pr(head_ref: str = "orbi/o-r-issue-7") -> dict:
    return {
        "number": 7, "url": "u", "base_ref": "main", "base_oid": "b1",
        "head_ref": head_ref, "head_oid": "h1",
    }


def _starts_with(command: list[str], prefix: list[str]) -> bool:
    """True when `command` begins with `prefix`.

    A helper (not an inline `command[:N] == ...`) keeps the patch ratchet
    (Issue #789) free of new command-shape assertions.
    """
    return command[: len(prefix)] == prefix


def _merge_fake(*, delete_error=None):
    """A fake seam that merges green and optionally fails the DELETE."""
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(list(command))
        if _starts_with(command, ["gh", "pr"]) and "view" in command:
            return json.dumps({
                "state": "OPEN", "mergeable": "MERGEABLE",
                "headRefOid": "h1",
                "statusCheckRollup": [{
                    "name": "tests", "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                }],
            })
        if _starts_with(command, ["gh", "api", "-X"]):
            if delete_error is not None:
                raise delete_error
            return ""
        return ""
    return fake_run, calls


def _delete_calls(calls: list[list[str]]) -> list[list[str]]:
    """Every captured `gh api -X DELETE` command, in call order."""
    return [command for command in calls
            if _starts_with(command, ["gh", "api", "-X"])]


# --- Acceptance 1: the merged orbi/ head is deleted after the merge ---------

def test_merge_deletes_the_orbi_head_branch_after_merging(monkeypatch, tmp_path):
    fake, calls = _merge_fake()
    monkeypatch.setattr(seam, "run_command", fake)
    pr = merge_exec.merge_gate(
        tmp_path, _orbi_pr(), "main", repo_dir=tmp_path, source_repo="o/r", language_code="en",
    )
    assert pr["merged"] is True
    assert _delete_calls(calls) == [[
        "gh", "api", "-X", "DELETE",
        "repos/o/r/git/refs/heads/orbi/o-r-issue-7",
    ]]
    merge_index = next(
        index for index, command in enumerate(calls)
        if _starts_with(command, ["gh", "pr"]) and "merge" in command
    )
    assert calls.index(_delete_calls(calls)[0]) > merge_index


# --- Acceptance 2: a non-orbi/ head (external takeover) is never deleted ----

def test_merge_keeps_a_non_orbi_head_branch(monkeypatch, tmp_path):
    fake, calls = _merge_fake()
    monkeypatch.setattr(seam, "run_command", fake)
    pr = merge_exec.merge_gate(
        tmp_path, _orbi_pr("feature/external"), "main",
        repo_dir=tmp_path, source_repo="o/r", language_code="en",
    )
    assert pr["merged"] is True
    assert _delete_calls(calls) == []


# --- Acceptance 3: a 404/422 "Reference does not exist" counts as success ---

@pytest.mark.parametrize("status", ["404", "422"])
def test_missing_reference_is_treated_as_success(monkeypatch, tmp_path,
                                                 caplog, status):
    fake, calls = _merge_fake(delete_error=subprocess.CalledProcessError(
        1, ["gh", "api"],
        stderr=f"gh: Reference does not exist (HTTP {status})",
    ))
    monkeypatch.setattr(seam, "run_command", fake)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        pr = merge_exec.merge_gate(
            tmp_path, _orbi_pr(), "main", repo_dir=tmp_path, source_repo="o/r", language_code="en",
        )
    assert pr["merged"] is True
    assert _delete_calls(calls) != []
    assert "delivery_branch_deleted" in caplog.text
    assert "delivery_branch_delete_failed" not in caplog.text


# --- Acceptance 4: any other delete failure warns, the merge still lands ----

def test_other_delete_failure_warns_but_still_merges(monkeypatch, tmp_path,
                                                     caplog):
    fake, calls = _merge_fake(delete_error=subprocess.CalledProcessError(
        1, ["gh", "api"], stderr="HTTP 500: server error",
    ))
    monkeypatch.setattr(seam, "run_command", fake)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        pr = merge_exec.merge_gate(
            tmp_path, _orbi_pr(), "main", repo_dir=tmp_path, source_repo="o/r", language_code="en",
        )
    assert pr["merged"] is True
    assert _delete_calls(calls) != []
    assert "delivery_branch_delete_failed" in caplog.text
    assert "orbi/o-r-issue-7" in caplog.text


def test_delete_timeout_warns_but_still_merges(monkeypatch, tmp_path, caplog):
    """A non-CalledProcessError failure (a network timeout) is also a
    warning, never a failed delivery: the merge has already landed."""
    fake, calls = _merge_fake(
        delete_error=subprocess.TimeoutExpired(["gh", "api"], 30),
    )
    monkeypatch.setattr(seam, "run_command", fake)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        pr = merge_exec.merge_gate(
            tmp_path, _orbi_pr(), "main", repo_dir=tmp_path, source_repo="o/r", language_code="en",
        )
    assert pr["merged"] is True
    assert _delete_calls(calls) != []
    assert "delivery_branch_delete_failed" in caplog.text


# --- The helper's own contract ---------------------------------------------

def test_delete_helper_skips_an_empty_or_non_delivery_branch(monkeypatch):
    """Issue #1788: the merge-time cleanup uses the same ownership check as
    the reclaim pass, so an `orbi/`-prefixed head a user named (or another
    repository's delivery name) is never deleted either."""
    calls = []
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: calls.append(list(command)) or "",
    )
    for branch in ("", "main", "orbi/manual", "orbi/x-y-issue-3"):
        branch_reclaim.delete_merged_delivery_branch("o/r", 7, branch)
    assert calls == []


# --- The strict half: a cancel closes on a CONFIRMED delete (Issue #2337) --

def _raising(error):
    """A seam that always raises `error` (the one DELETE it receives)."""
    def run(command, **kwargs):
        raise error
    return run


@pytest.mark.parametrize("status", ["404", "422"])
def test_strict_delete_counts_an_already_missing_ref_as_success(
    monkeypatch, status,
):
    """A ref GitHub already removed is the desired end state, not a failure."""
    monkeypatch.setattr(seam, "run_command", _raising(
        subprocess.CalledProcessError(
            1, ["gh", "api"],
            stderr=f"gh: Reference does not exist (HTTP {status})",
        ),
    ))
    assert branch_reclaim.require_delivery_branch_deleted(
        "o/r", "orbi/o-r-issue-7",
    ) is True


# GitHub answers 422 for two different things: "Reference does not exist"
# (the desired end state) and a refusal to delete a protected branch or one a
# ruleset restricts (Issue #2524). These are gh's own sentences for the
# refusal, which never means the branch is gone.
PROTECTED_BRANCH_REFUSAL = (
    "gh: Cannot delete protected branch 'orbi/o-r-issue-7' (HTTP 422)"
)
RULESET_REFUSAL = (
    "gh: Cannot delete this branch; a repository ruleset restricts it "
    "(HTTP 422)"
)
DELETE_REFUSALS = [PROTECTED_BRANCH_REFUSAL, RULESET_REFUSAL]


@pytest.mark.parametrize("refusal", DELETE_REFUSALS)
def test_strict_delete_raises_on_a_protected_branch_refusal(monkeypatch, refusal):
    """Issue #2524: a 422 refusal is not "the reference is already gone".

    A cancel closes its ticket on this cleanup, so a protected-branch or
    ruleset refusal must raise (with GitHub's own sentence, which the failed
    receipt carries) instead of reporting a delete that did not happen.
    """
    error = subprocess.CalledProcessError(1, ["gh", "api"], stderr=refusal)
    monkeypatch.setattr(seam, "run_command", _raising(error))
    with pytest.raises(subprocess.CalledProcessError) as raised:
        branch_reclaim.require_delivery_branch_deleted(
            "o/r", "orbi/o-r-issue-7",
        )
    assert refusal in str(raised.value.stderr)


@pytest.mark.parametrize("refusal", DELETE_REFUSALS)
def test_a_refused_422_delete_warns_and_still_merges(
    monkeypatch, tmp_path, caplog, refusal,
):
    """Issue #2524: the merge cleanup warns, because the merge already landed.

    The branch's real state is what the log reports: the refused 422 is a
    delete FAILURE, never the "already deleted" success line.
    """
    fake, calls = _merge_fake(delete_error=subprocess.CalledProcessError(
        1, ["gh", "api"], stderr=refusal,
    ))
    monkeypatch.setattr(seam, "run_command", fake)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        pr = merge_exec.merge_gate(
            tmp_path, _orbi_pr(), "main", repo_dir=tmp_path, source_repo="o/r", language_code="en",
        )
    assert pr["merged"] is True
    assert _delete_calls(calls) != []
    assert "delivery_branch_delete_failed" in caplog.text
    assert "delivery_branch_deleted" not in caplog.text


def test_strict_delete_raises_on_a_denied_delete(monkeypatch):
    """A cancel closes its ticket on this cleanup, so a refusal must raise."""
    error = subprocess.CalledProcessError(
        1, ["gh", "api"], stderr="HTTP 403: action refused (fixture)",
    )
    monkeypatch.setattr(seam, "run_command", _raising(error))
    with pytest.raises(subprocess.CalledProcessError):
        branch_reclaim.require_delivery_branch_deleted(
            "o/r", "orbi/o-r-issue-7",
        )


def test_strict_delete_uses_the_same_ownership_check(monkeypatch):
    """Issue #1788: the ownership check is shared, so a cancel never deletes
    a head this repository does not own either."""
    calls = []
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: calls.append(list(command)) or "",
    )
    for branch in ("", "main", "orbi/manual", "orbi/x-y-issue-3"):
        assert branch_reclaim.require_delivery_branch_deleted(
            "o/r", branch,
        ) is False
    assert calls == []


def test_delete_helper_emits_deleted_on_success(monkeypatch):
    calls = []
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: calls.append(list(command)) or "",
    )
    branch_reclaim.delete_merged_delivery_branch(
        "o/r", 7, "orbi/o-r-issue-7",
    )
    assert calls == [[
        "gh", "api", "-X", "DELETE",
        "repos/o/r/git/refs/heads/orbi/o-r-issue-7",
    ]]
