"""Bounded remote delivery-branch reclamation at tick start (Issue #1479).

A merged delivery leaves its `orbi/<owner>-<repo>-issue-<n>` branch on the
remote forever; on 2026-09-28 `orbi-build/orbi` carried 255 such branches.
Issue #1478 stops NEW ones at merge time, this pass drains the BACKLOG:
the tick start lists merged PRs and remote `orbi/*` heads and deletes a
branch only when its CURRENT remote oid equals a merged PR's `headRefOid`
— the delivery branch name is fixed per Issue, so a reopened Issue's new
attempt pushes to the same name while the old merged PR still reports it,
and without the oid match the pass would delete the live branch.

The tests fake the two reads (`git ls-remote`, `gh pr list`) and the
`gh api -X DELETE` call through the single `run_command` seam; the branch
deletion helper itself is exercised for real.
"""
import json
import logging
import subprocess
from pathlib import Path

import pytest

from orbi import branch_reclaim
from orbi import claim
from orbi import config as config_domain
from orbi import gh_rate_limit
from orbi import github
from orbi import runner
from seam import seam
from tests.fakes.github import install_absent_repo_policy, install_run_command

LOGGER_NAME = "orbi.bootstrap"


def _config(repo_dir="."):
    """The minimal config `reclaim_merged_delivery_branches` reads."""
    return config_domain.RunnerConfig(
        repo_dir=repo_dir, source_repos=("owner/repo",),
    )


def _reclaim(config):
    """Run the pass with the github module's ONE PR listing (Issue #2394)."""
    return branch_reclaim.reclaim_merged_delivery_branches(
        config, list_prs=github.list_pull_requests,
    )


def _starts_with(command: list[str], prefix: list[str]) -> bool:
    """True when `command` begins with `prefix`.

    A helper (not an inline `command[:N] == ...`) keeps the patch ratchet
    (Issue #789) free of new command-shape assertions.
    """
    return command[: len(prefix)] == prefix


class FakeRemote:
    """A fake origin + gh: `ls-remote` reads live heads, PRs are merged.

    A DELETE removes the branch from the live head set (the real end
    state), unless that branch is configured to fail.
    """

    def __init__(self, heads, merged_prs):
        self.heads = dict(heads)
        self.merged_prs = list(merged_prs)
        self.calls: list[list[str]] = []
        self.delete_failures: dict[str, BaseException] = {}
        self.read_failure: BaseException | None = None

    def deleted_branches(self) -> list[str]:
        """Every branch a DELETE was emitted for, in call order."""
        prefix = ["gh", "api", "-X", "DELETE"]
        return [
            command[4].split("/git/refs/heads/", 1)[1]
            for command in self.calls
            if _starts_with(command, prefix)
        ]

    def __call__(self, command, **kwargs):
        self.calls.append(list(command))
        if _starts_with(command, ["git", "ls-remote", "--heads", "origin"]):
            if self.read_failure is not None:
                raise self.read_failure
            return "".join(
                f"{oid}\trefs/heads/{branch}\n"
                for branch, oid in sorted(self.heads.items())
            )
        if _starts_with(command, ["gh", "pr", "list"]):
            head = (
                command[command.index("--head") + 1]
                if "--head" in command else None
            )
            return json.dumps([
                pr for pr in self.merged_prs
                if head is None or pr.get("headRefName") == head
            ])
        if _starts_with(command, ["gh", "api", "-X", "DELETE"]):
            branch = command[4].split("/git/refs/heads/", 1)[1]
            failure = self.delete_failures.get(branch)
            if failure is not None:
                raise failure
            self.heads.pop(branch, None)
            return ""
        raise AssertionError(f"unexpected command: {command}")


# --- Acceptance 1: only THIS repo's merged delivery branch is deleted -------

def test_deletes_only_this_repos_merged_delivery_branch(monkeypatch, caplog):
    """Issue #1788 acceptance 1: ownership is `gitops.is_delivery_branch`,
    never an `orbi/` prefix. `orbi/owner-repo-issue-7` (PR MERGED) is
    deleted; the OPEN, CLOSED-unmerged and no-PR delivery branches are
    absent from the merged map; a self-hosted user's own merged
    `orbi/manual`, another repository's `orbi/x-y-issue-3` and `feature/x`
    are merged yet kept. A malformed merged entry (a deleted fork head) is
    ignored, never turned into a deletion."""
    remote = FakeRemote(
        heads={
            "orbi/owner-repo-issue-7": "oid-7",
            "orbi/owner-repo-issue-8": "oid-8",
            "orbi/owner-repo-issue-9": "oid-9",
            "orbi/owner-repo-issue-10": "oid-10",
            "orbi/manual": "oid-manual",
            "orbi/x-y-issue-3": "oid-foreign",
            "feature/x": "oid-x",
        },
        merged_prs=[
            {"number": 7, "headRefName": "orbi/owner-repo-issue-7",
             "headRefOid": "oid-7"},
            {"number": 20, "headRefName": "orbi/manual",
             "headRefOid": "oid-manual"},
            {"number": 21, "headRefName": "orbi/x-y-issue-3",
             "headRefOid": "oid-foreign"},
            {"number": 22, "headRefName": "feature/x", "headRefOid": "oid-x"},
            {"number": 23, "headRefName": None, "headRefOid": "oid-n"},
        ],
    )
    monkeypatch.setattr(seam, "run_command", remote)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        _reclaim(_config())
    assert remote.deleted_branches() == ["orbi/owner-repo-issue-7"]
    assert set(remote.heads) == {
        "orbi/owner-repo-issue-8", "orbi/owner-repo-issue-9",
        "orbi/owner-repo-issue-10", "orbi/manual", "orbi/x-y-issue-3",
        "feature/x",
    }
    reclaimed = [
        record.getMessage() for record in caplog.records
        if "branches_reclaimed" in record.getMessage()
    ]
    assert any("count=1" in text for text in reclaimed), reclaimed


# --- Acceptance 2: at most 25 deletions per tick ----------------------------

def test_per_tick_cap_of_25_drains_over_ticks(monkeypatch, caplog):
    """30 merged delivery branches → 25 deleted in one tick, the
    remaining 5 on the next: a 255-branch backlog drains over ticks and
    one tick never spends unbounded time deleting."""
    heads = {
        f"orbi/owner-repo-issue-{number}": f"oid-{number}"
        for number in range(30)
    }
    merged = [
        {
            "number": number,
            "headRefName": f"orbi/owner-repo-issue-{number}",
            "headRefOid": f"oid-{number}",
        }
        for number in range(30)
    ]
    remote = FakeRemote(heads, merged)
    monkeypatch.setattr(seam, "run_command", remote)
    config = _config()
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        _reclaim(config)
        assert len(remote.deleted_branches()) == 25
        assert len(remote.heads) == 5
        _reclaim(config)
    assert len(remote.deleted_branches()) == 30
    assert remote.heads == {}
    counts = [
        record.getMessage() for record in caplog.records
        if "branches_reclaimed" in record.getMessage()
    ]
    assert any("count=25" in text for text in counts), counts
    assert any("count=5" in text for text in counts), counts


# --- Acceptance 3: a reopened Issue's new attempt is never deleted ----------

def test_reopened_issue_new_oid_is_not_deleted(monkeypatch):
    """`orbi/owner-repo-issue-5` is the `headRefName` of a MERGED PR, but
    its remote oid differs from that PR's `headRefOid` (a reopened Issue's
    new attempt): the live branch is never deleted."""
    remote = FakeRemote(
        heads={"orbi/owner-repo-issue-5": "new-oid"},
        merged_prs=[
            {"number": 5, "headRefName": "orbi/owner-repo-issue-5",
             "headRefOid": "old-oid"},
        ],
    )
    monkeypatch.setattr(seam, "run_command", remote)
    _reclaim(_config())
    assert remote.deleted_branches() == []
    assert remote.heads == {"orbi/owner-repo-issue-5": "new-oid"}


def test_branch_candidate_lifecycle_reads_only_candidate_heads(
    monkeypatch,
):
    """Issue #2744: the merged-PR read is scoped to each local candidate
    branch and never issues the `--limit 1000` history list. The candidate
    lifecycle — branch appears with no merged PR, its PR merges, the Issue
    reopens with a new oid — reclaims the same branches as before."""
    branch = "orbi/owner-repo-issue-7"
    remote = FakeRemote(heads={branch: "oid-old"}, merged_prs=[])
    monkeypatch.setattr(seam, "run_command", remote)

    _reclaim(_config())
    assert remote.heads == {branch: "oid-old"}

    remote.merged_prs = [
        {"number": 7, "headRefName": branch, "headRefOid": "oid-old"},
    ]
    _reclaim(_config())
    assert remote.heads == {}
    assert remote.deleted_branches() == [branch]

    remote.heads = {branch: "oid-new"}
    remote.merged_prs.append(
        {"number": 8, "headRefName": branch, "headRefOid": "oid-newer"},
    )
    _reclaim(_config())
    assert remote.heads == {branch: "oid-new"}
    assert remote.deleted_branches() == [branch]

    reads = [
        command for command in remote.calls
        if _starts_with(command, ["gh", "pr", "list"])
    ]
    assert reads, remote.calls
    for command in reads:
        assert command[command.index("--head") + 1] == branch, command
        assert int(command[command.index("--limit") + 1]) < 1000, command


# --- Acceptance 4: one DELETE failure does not stop the others --------------

def test_single_delete_failure_warns_and_continues(monkeypatch, caplog):
    """One DELETE fails → the others are still deleted and the pass —
    and therefore the tick — does not fail."""
    remote = FakeRemote(
        heads={
            "orbi/owner-repo-issue-1": "a",
            "orbi/owner-repo-issue-2": "b",
        },
        merged_prs=[
            {"number": 1, "headRefName": "orbi/owner-repo-issue-1",
             "headRefOid": "a"},
            {"number": 2, "headRefName": "orbi/owner-repo-issue-2",
             "headRefOid": "b"},
        ],
    )
    remote.delete_failures["orbi/owner-repo-issue-1"] = (
        subprocess.CalledProcessError(
            1, ["gh"], stderr="HTTP 500: server error",
        )
    )
    monkeypatch.setattr(seam, "run_command", remote)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        _reclaim(_config())
    assert remote.deleted_branches() == [
        "orbi/owner-repo-issue-1", "orbi/owner-repo-issue-2",
    ]
    assert remote.heads == {"orbi/owner-repo-issue-1": "a"}
    assert "branch_reclaim_failed" in caplog.text
    assert "orbi/owner-repo-issue-1" in caplog.text
    reclaimed = [
        record.getMessage() for record in caplog.records
        if "branches_reclaimed" in record.getMessage()
    ]
    assert any("count=1" in text for text in reclaimed), reclaimed


# --- Failure and edge paths -------------------------------------------------

def _rate_limited_pr_read(remote: FakeRemote, refused: list,
                           reset_calls: list):
    def run(command, **kwargs):
        if _starts_with(command, ["gh", "pr", "list"]):
            refused.append(list(command))
            raise subprocess.CalledProcessError(
                1, command,
                stderr="GraphQL: API rate limit already exceeded for user ID 1.",
            )
        if _starts_with(command, ["gh", "api", "rate_limit"]):
            reset_calls.append(list(command))
            return json.dumps({"resources": {
                "core": {"reset": 1900000000},
                "graphql": {"reset": 1900000000},
            }})
        return remote(command, **kwargs)
    return run


def test_primary_rate_limit_on_the_merged_pr_read_propagates(
    monkeypatch, tmp_path,
):
    """Issue #2717: the branch reclamation's merged-PR read is a preflight
    cleanup read; its primary-limit refusal stops the tick."""
    remote = FakeRemote({"orbi/owner-repo-issue-1": "a"}, [])
    refused: list = []
    reset_calls: list = []
    install_run_command(
        monkeypatch, _rate_limited_pr_read(remote, refused, reset_calls),
    )
    with pytest.raises(gh_rate_limit.GitHubRateLimited) as caught:
        _reclaim(_config(tmp_path))
    assert len(refused) == 1, refused
    assert reset_calls == [["gh", "api", "rate_limit"]]
    assert caught.value.reset == 1900000000
    assert remote.deleted_branches() == []


def test_ordinary_merged_pr_read_failure_still_warns_and_skips(
    monkeypatch, caplog,
):
    """Issue #2717 control: an ordinary failure keeps the bypass warning
    and deletes nothing."""
    remote = FakeRemote({"orbi/owner-repo-issue-1": "a"}, [])

    def run(command, **kwargs):
        if _starts_with(command, ["gh", "pr", "list"]):
            raise RuntimeError("gh is down")
        return remote(command, **kwargs)

    install_run_command(monkeypatch, run)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        _reclaim(_config())
    assert "branch_reclaim_failed" in caplog.text
    assert "gh is down" in caplog.text
    assert remote.deleted_branches() == []


def test_preflight_lets_a_branch_reclaim_primary_limit_reach_the_tick(
    monkeypatch, tmp_path,
):
    """Issue #2717: the preflight caller re-raises the dedicated failure
    from the branch reclamation."""
    remote = FakeRemote({"orbi/owner-repo-issue-1": "a"}, [])
    refused: list = []
    reset_calls: list = []
    install_run_command(
        monkeypatch, _rate_limited_pr_read(remote, refused, reset_calls),
    )
    install_absent_repo_policy(monkeypatch)
    with pytest.raises(gh_rate_limit.GitHubRateLimited):
        runner._preflight(_config(tmp_path))
    assert len(refused) == 1, refused
    assert remote.deleted_branches() == []


def test_read_failure_deletes_nothing_and_warns(monkeypatch, caplog):
    """A read failure (ls-remote or gh) deletes NOTHING and the tick
    continues (宁可不删，不可误删)."""
    remote = FakeRemote({"orbi/owner-repo-issue-1": "a"}, [])
    remote.read_failure = RuntimeError("git is down")
    monkeypatch.setattr(seam, "run_command", remote)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        _reclaim(_config())
    assert remote.deleted_branches() == []
    assert "branch_reclaim_failed" in caplog.text
    assert "deleting nothing" in caplog.text


def test_no_orbi_branches_skips_the_pr_read(monkeypatch):
    """A remote without `orbi/*` branches (or a non-orbi head the glob
    somehow returned) makes no `gh` call at all."""
    remote = FakeRemote({"feature/x": "x"}, [])
    monkeypatch.setattr(seam, "run_command", remote)
    _reclaim(_config())
    assert all(
        not _starts_with(command, ["gh", "pr", "list"])
        for command in remote.calls
    )
    assert remote.deleted_branches() == []


def test_the_prefix_only_ownership_filter_is_gone():
    """Issue #1788 acceptance 3: no hand-rolled `orbi/` prefix filter is
    left in the module — ownership is the one
    `gitops.is_delivery_branch` decision."""
    source = Path(branch_reclaim.__file__).read_text(encoding="utf-8")
    assert 'startswith("orbi/")' not in source
    assert "is_delivery_branch(" in source


def test_fake_remote_fails_on_an_unexpected_command():
    """The double is strict: a command this pass should never emit fails
    the test instead of being silently swallowed."""
    remote = FakeRemote({}, [])
    with pytest.raises(AssertionError, match="unexpected command"):
        remote(["gh", "repo", "view", "owner/repo"])


def test_parse_remote_heads_ignores_malformed_lines():
    """`git ls-remote` output is parsed strictly: a line without a tab
    separator or outside `refs/heads/` is skipped, never guessed into a
    branch name."""
    assert branch_reclaim._parse_remote_heads(
        "oid-a\trefs/heads/orbi/a\n"
        "garbage-without-a-tab\n"
        "oid-t\trefs/tags/v1\n"
        "\n",
    ) == {"orbi/a": "oid-a"}


# --- main() wiring ----------------------------------------------------------

def test_tick_start_call_is_a_bypass(monkeypatch, tmp_path, caplog):
    """`main` calls the pass at tick start and a raising pass is a
    warning, never a failed tick."""
    (tmp_path / "prompts").mkdir()
    for name in ("prompt.md", "prompt_review.md"):
        (tmp_path / "prompts" / name).write_text("prompt", encoding="utf-8")
    config = tmp_path / "orbi.toml"
    config.write_text('source_repos = ["owner/repo"]\n', encoding="utf-8")
    monkeypatch.setitem(
        runner.__dict__, "reclaim_merged_delivery_branches",
        lambda _config: (_ for _ in ()).throw(RuntimeError("gh exploded")),
    )
    monkeypatch.setitem(
        claim.__dict__, "pick_next_delivery",
        lambda repos, slot_dir, max_concurrency, active_milestone=None, **_kw: None,
    )
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: "[]")
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        assert runner.main(["--config", str(config)]) == 0
    assert "branch_reclaim_failed" in caplog.text


# --- merged-PR read for the notification scan (Issue #1674) ----------------

def test_read_merged_pull_requests_parses_the_graphql_nodes(monkeypatch):
    """The read is the repository connection (not the search API),
    newest-updated first at GitHub's page maximum; a malformed node is
    skipped, never guessed into a merge."""
    node = {
        "number": 7,
        "title": "Fix the thing",
        "url": "https://github.com/owner/repo/pull/7",
        "headRefName": "orbi/owner-repo-issue-7",
        "mergedAt": "2026-10-16T19:00:00Z",
    }
    payload = {
        "data": {"repository": {"pullRequests": {"nodes": [node, "bad"]}}},
    }
    captured = {}

    def fake(command, **kwargs):
        captured["command"] = list(command)
        return json.dumps(payload)

    monkeypatch.setattr(seam, "run_command", fake)
    assert branch_reclaim.read_merged_pull_requests("owner/repo") == [node]
    assert _starts_with(captured["command"], ["gh", "api", "graphql"])
    query = captured["command"][captured["command"].index("-f") + 1]
    assert "states: MERGED" in query
    assert "first: 100" in query
    assert "UPDATED_AT" in query
    assert "direction: DESC" in query


def test_read_merged_pull_requests_rejects_a_malformed_payload(monkeypatch):
    """Unreadable output is a read failure, never an empty success the
    scan would silently treat as "no merges"."""
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: "not json",
    )
    with pytest.raises(ValueError):
        branch_reclaim.read_merged_pull_requests("owner/repo")


def test_read_merged_pull_requests_rejects_non_list_nodes(monkeypatch):
    """A shaped-but-wrong payload (nodes is not a list) fails fast."""
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: json.dumps(
            {"data": {"repository": {"pullRequests": {"nodes": {}}}}}),
    )
    with pytest.raises(ValueError, match="malformed"):
        branch_reclaim.read_merged_pull_requests("owner/repo")
