#!/usr/bin/env python3
"""Bounded remote delivery-branch reclamation (Issue #1479).

A merged delivery leaves its `orbi/<owner>-<repo>-issue-<n>` branch on the
remote forever; on 2026-09-28 `orbi-build/orbi` carried 255 such branches.
Issue #1478 stops NEW ones at merge time; this tick-start pass drains the
BACKLOG. It lives in its own module (not `runner.py`) because the source
size ratchet froze `runner.py`'s line count (Article 3): `runner` imports
`reclaim_merged_delivery_branches` and calls it beside
`reclaim_released_worktrees`. `delete_remote_branch` is the single
`gh api -X DELETE` helper the merge-time cleanup (#1478) shares.

The pass is a pure bypass: a read failure deletes nothing and a single
delete failure warns and continues — it never fails the tick.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from orbi import gh_rate_limit, gh_response, gitops
from orbi.journal import GIT_NETWORK_TIMEOUT_SECONDS, event, run_command

if TYPE_CHECKING:
    from collections.abc import Callable

    # Annotation-only: the release values moved into `orbi.config`
    # (#2576), which no longer reaches `notify` — no cycle is possible
    # and the config type is all this module needs (#1674 scan).
    from orbi import config as config_domain

# Remote delivery-branch reclamation: the tick-start pass deletes at most
# this many merged-PR `orbi/*` branches per tick, so a large backlog (255
# branches on 2026-09-28) drains over ticks and one tick never spends
# unbounded time on `gh api` deletes. The same bound as the worktree pass.
BRANCH_RECLAIM_MAX_PER_TICK = 25

# The one merged-PR read the notification scan uses (Issue #1674). The
# repository connection, not the search API: a just-merged PR is visible
# at once, while the search index can lag and a lagged PR older than the
# watermark would then be skipped forever. A merge updates the PR, so
# recent merges come first; 100 is GitHub's page maximum.
MERGED_PULL_REQUESTS_QUERY = """query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(
      states: MERGED, first: 100,
      orderBy: {field: UPDATED_AT, direction: DESC}
    ) {
      nodes { number title url headRefName mergedAt }
    }
  }
}"""


def delete_remote_branch(source_repo: str, branch: str) -> None:
    """Delete one remote branch through the GitHub REST API.

    `gh api -X DELETE repos/<repo>/git/refs/heads/<ref>` is the single
    delete call shared with the merge-time cleanup (#1478); the helper
    exists so the endpoint never drifts between the two passes. A failed
    DELETE raises so the caller can warn and continue with the others;
    a delete failure is always a warning, never a failed delivery.
    """
    endpoint = (
        f"repos/{source_repo}/git/refs/heads/{quote(branch, safe='/')}"
    )
    run_command(
        ["gh", "api", "-X", "DELETE", endpoint],
        timeout=GIT_NETWORK_TIMEOUT_SECONDS,
        failure_log_level=logging.WARNING,
    )


def _reference_missing(exc: subprocess.CalledProcessError) -> bool:
    """Whether a failed DELETE means the ref is already gone (404/422).

    GitHub's own "Automatically delete head branches" can remove the head
    before this call, and GitHub then answers 404 or 422 ("Reference does
    not exist") — the desired end state, not a failure. The 404 half is the
    shared rule (#2394); a 422 that does not say so is a protected-branch or
    ruleset refusal, and that branch is still there (#2524).
    """
    text = " ".join(str(part or "") for part in (exc.stderr, exc.stdout))
    return (gh_response.not_found(exc) or re.search(
        r"reference does not exist", text, re.IGNORECASE) is not None)


def require_delivery_branch_deleted(source_repo: str, branch: str, pr_number: int | None = None) -> bool:
    """Delete this repo's OWN delivery branch and CONFIRM it is gone (#2337).

    The strict half of the delete contract: the ownership check
    (`gitops.is_delivery_branch`, Issue #1788) and the "already gone" answer
    (404, or 422 "Reference does not exist") are shared with the merge
    cleanup, but a protected-branch or ruleset 422 RAISES, because a caller
    closes its ticket on this cleanup. False for a branch not ours.
    """
    if not gitops.is_delivery_branch(source_repo, branch):
        return False
    try:
        delete_remote_branch(source_repo, branch)
    except subprocess.CalledProcessError as exc:
        if not _reference_missing(exc):
            raise
    event("delivery_branch_deleted", pr=pr_number or "-", branch=branch)
    return True


def delete_merged_delivery_branch(source_repo: str, pr_number: int, branch: str) -> None:
    """Delete a MERGED delivery PR's remote head branch (Issue #1478).

    Right after `gh pr merge`: the ownership and already-gone rules are the
    strict helper's; any failure warns and returns, because the merge
    already landed (#2337).
    """
    try:
        require_delivery_branch_deleted(source_repo, branch, pr_number)
    except Exception as exc:
        detail = getattr(exc, "stderr", None) or getattr(exc, "stdout", None) or exc
        event("delivery_branch_delete_failed", level=logging.WARNING,
              pr=pr_number, branch=branch, error=str(detail).strip())


def _parse_remote_heads(raw: str) -> dict[str, str]:
    """Map `git ls-remote --heads` output to {branch: oid}."""
    heads: dict[str, str] = {}
    for line in raw.splitlines():
        oid, tab, ref = line.partition("\t")
        if not tab or not ref.startswith("refs/heads/"):
            continue
        heads[ref.removeprefix("refs/heads/")] = oid
    return heads


def _merged_pr_heads(prs: list[dict]) -> dict[str, set[str]]:
    """Map a merged-PR `gh pr list` payload to {headRefName: {headRefOid}}.

    A merged PR keeps reporting its head ref after the branch is gone, and
    one branch name can belong to several merged PRs (an Issue reopened and
    merged again), so the oids are a set.
    """
    heads: dict[str, set[str]] = {}
    for pr in prs:
        head = pr.get("headRefName")
        oid = pr.get("headRefOid")
        if isinstance(head, str) and isinstance(oid, str):
            heads.setdefault(head, set()).add(oid)
    return heads


def read_merged_pull_requests(source_repo: str) -> list[dict]:
    """Read the most recently updated MERGED PRs (one GraphQL page).

    The read the notification scan uses (Issue #1674). A malformed
    payload (a failed read, an unexpected shape) raises so the caller
    records one ``notify_failed reason=merged_check_failed`` and leaves
    its watermark unchanged; a malformed node is skipped, never guessed
    into a merge.
    """
    owner, _, name = source_repo.partition("/")
    raw = run_command(
        [
            "gh", "api", "graphql",
            "-f", f"query={MERGED_PULL_REQUESTS_QUERY}",
            "-f", f"owner={owner}", "-f", f"name={name}",
        ],
        timeout=GIT_NETWORK_TIMEOUT_SECONDS,
        log_command=["gh", "api", "graphql", "merged_pull_requests"],
    )
    nodes = json.loads(raw)["data"]["repository"]["pullRequests"]["nodes"]
    if not isinstance(nodes, list):
        raise ValueError("malformed merged-pull-request read")
    return [node for node in nodes if isinstance(node, dict)]


def reclaim_merged_delivery_branches(
    config: config_domain.RunnerConfig, *,
    list_prs: Callable[..., list[dict]],
) -> None:
    """Delete this repo's remote delivery branches whose PR has MERGED.

    A merged delivery leaves its `orbi/<slug>-issue-<n>` branch on the
    remote forever; #1478 stops NEW ones, this pass drains the BACKLOG.
    Called at the tick start beside `reclaim_released_worktrees`:
    idempotent, bounded (at most `BRANCH_RECLAIM_MAX_PER_TICK` deletes)
    and never fatal.

    Only a branch this source repo OWNS (`gitops.is_delivery_branch`,
    Issue #1788: `orbi/<owner>-<repo>-issue-<n>`, never an `orbi/`
    prefix alone) whose CURRENT remote oid equals the `headRefOid` a
    MERGED PR reports is deleted. The delivery branch name is fixed per
    Issue, so a reopened Issue's new attempt pushes to the same name
    while the old merged PR still reports it: without the oid match the
    pass would delete the live branch and GitHub would close its PR. A
    branch whose only PR is OPEN, CLOSED-unmerged or absent is never in
    the merged map and is never touched. A read failure deletes nothing;
    one delete failure is a warning and the pass continues. `list_prs` is
    `github.list_pull_requests`, handed in by `runner`: the one `gh pr
    list` query lives in the github module (Issue #2394).
    """
    repo_dir = Path(config.repo_dir)
    source_repo = config.source_repos[0]
    pr_read = False
    try:
        raw = run_command(
            ["git", "ls-remote", "--heads", "origin", "orbi/*"],
            cwd=repo_dir, timeout=GIT_NETWORK_TIMEOUT_SECONDS)
        heads = {
            branch: oid for branch, oid in _parse_remote_heads(raw).items()
            if gitops.is_delivery_branch(source_repo, branch)
        }
        if not heads:
            return
        pr_read = True
        merged = _merged_pr_heads([
            pr for branch in sorted(heads)
            for pr in list_prs(source_repo, state="merged", head=branch,
                limit=100, json_fields="number,headRefName,headRefOid")])
    except Exception as exc:
        if pr_read and isinstance(exc, gh_rate_limit.GitHubRateLimited):
            raise
        event("branch_reclaim_failed", level=logging.WARNING,
              reason=f"{exc} (deleting nothing)")
        return
    reclaimable = sorted(
        branch for branch, oid in heads.items()
        if oid in merged.get(branch, ())
    )
    deleted = 0
    for branch in reclaimable[:BRANCH_RECLAIM_MAX_PER_TICK]:
        try:
            delete_remote_branch(source_repo, branch)
        except Exception as exc:
            event(
                "branch_reclaim_failed", level=logging.WARNING,
                branch=branch, reason=exc,
            )
            continue
        deleted += 1
    if deleted:
        event("branches_reclaimed", count=deleted)
