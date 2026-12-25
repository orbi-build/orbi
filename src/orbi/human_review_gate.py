"""The human acceptance gate's wait, decided before a tick is spent (Issue #2335).

Issue #763's gate stops a delivery whose acceptance checklist column 2 is
non-empty (an item only a person can close) before any review session: the
wait clears the in-flight and queue labels, adds nothing, keeps the
opened-PR anchor and returns. Until Issue #2335 that decision was reached
only at DISPATCH — after `claim.pick_next_delivery` had already returned the
delivery — so with one slot a single unconfirmed wait took the tick on every
scan iteration: the in-flight restart and fresh-claim scans never ran, and
another person's approved PR was never reviewed.

`holds` is the ONE decision, asked by both layers: the opened-PR scan skips
a KNOWN wait (`skip`, so the tick reaches the other scans) and the review
round still enforces it at execution (`orbi.review_merge`). Being skipped
is never a confirmation — only the human-only `ai-human-review` label is —
and the decision is re-read from the CURRENT evidence on every scan, so a
delivery whose column 2 emptied when its checks passed (a green docs-only
change, for example) is eligible again immediately.

Issue #2756: a KNOWN wait is re-decided from cheap signals only — the
tick's one open-Issue read (`updatedAt` + labels), this deployment's
worktree and one open-PR list read (`headRefOid` + `statusCheckRollup`).
The last decided wait's fingerprint lives in `.orbi/human-review-waits.json`;
when it still matches, the scan re-emits `claim_yield
reason=scene_human_review_wait` with no per-candidate GitHub read, and a
changed wait takes the full read in the same tick. A read failure is not a
known wait (the candidate proceeds and the dispatch gate decides).

Issue #2522: the two layers are handed DIFFERENT configs. The dispatch
resolves the repository's effective base branch (its `[[repositories]]`
entry, then its `.github/orbi.toml` policy) before the review round, while
the scan is handed the host config. The checklist diffs the worktree
against `config.base_sha or config.base_branch`, so a per-repository base
branch made the scan's diff fail: the missing evidence landed in column 2
and the scan skipped a delivery the review round would have reviewed.
`skip` therefore resolves the repository's effective config with the SAME
one implementation the dispatch uses (`effective_config`) before asking
`holds`, so both layers judge the same delivery.

Imports: this module reaches `orbi.merge_exec` for the checklist build and
its one writer (the gate's own evidence, reconciled on every wait — Issue
#2336), `orbi.review_wait` for the shared PR head + rollup read,
`orbi.repo_config` for the policy read and `orbi.effective_config` for the
fusion the dispatch applies.
Nothing imports this module back (CONSTITUTION Article 3.3), and the scan
asks `skip` before its own CI-pending skip, so a candidate that is not a
known wait costs one extra `gh pr view` only while the gate is on.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

from orbi import effective_config, github, merge_exec, repo_config, review_wait
from orbi.delivery_labels import HUMAN_REVIEW_LABEL, label_name_set
from orbi.gitops import worktree_path
from orbi.journal import LOGGER, event

if TYPE_CHECKING:
    # Annotation-only: the host configuration the gate is read from.
    from orbi.config import RunnerConfig


def holds(
    config: "RunnerConfig | None", source_repo: str, number: int,
    run_id: str, labels, *, pr_url: str, title: str | None,
    rollup: list | None, publish: bool = True,
    comments: list[dict] | None = None,
) -> bool:
    """Whether the human acceptance gate holds this delivery (ONE decision).

    The gate is on, the delivery carries no `ai-human-review` label (a
    person has not confirmed) and its checklist column 2 is non-empty. An
    empty column 2, or a worktree this deployment does not hold (the
    checklist cannot be read at all), is NOT a wait: the delivery's review
    or its worktree recovery keeps its turn, and the dispatch layer decides
    again. `rollup` is the PR head's own check rollup (Issue #1613: only
    the head's checks are evidence), so a missing or pending result lands
    in column 2 exactly as it does at dispatch (Issue #2339: column 1
    reports the checks the rollup names, never a test layer).

    A wait also RECONCILES the artifact it is waiting on (Issue #2336): the
    PR-open write is a bypass, and a transient failure there would leave a
    person asked to confirm a checklist the Issue never received. The one
    checklist writer (`merge_exec.publish_human_review_checklist`) posts it
    when a complete read shows it absent and appends nothing otherwise, so
    every layer that reaches this decision repairs the same wait.
    """
    if config is None or not config.human_review_gate:
        return False
    if HUMAN_REVIEW_LABEL in labels:
        return False
    worktree = worktree_path(config.repo_dir, source_repo, number, run_id)
    if not worktree.is_dir():
        return False
    return merge_exec.publish_human_review_checklist(
        worktree, config, run_id=run_id, pr_url=pr_url, repo=source_repo,
        issue=number, title=title, rollup=rollup, publish=publish,
        comments=comments,
    )


def _repository_config(
    config: "RunnerConfig", source_repo: str,
) -> "RunnerConfig | None":
    """The config the review round will decide with (Issue #2522).

    The dispatch resolves the source repo's effective base branch before the
    round (`runner.main`), so the scan asks the same question here with the
    same implementation: the `[[repositories]]` entry fallback, then the
    repository policy. `None` when the policy file violates the schema: the
    scan then fails open and the dispatch blocks the delivery with the
    readable reason, exactly as the scan keys already do.
    """
    try:
        policy = repo_config.load_repo_policy(config, source_repo)
    except repo_config.RepoConfigError:
        return None
    return effective_config.resolve_source_base_branch(
        config, source_repo, policy,
    )


# The local fingerprint of the last decided human-review wait (Issue #2756):
# a known wait is re-decided from cheap signals until the Issue or its PR
# changes, so an unchanged wait costs no per-candidate GitHub reads.
_WAIT_STATE_FILENAME = "human-review-waits.json"


def _wait_key(source_repo: str, number: int) -> str:
    return f"{source_repo}#{number}"


def _wait_state_path(config: "RunnerConfig") -> Path:
    base = (config.slot_dir.parent if config.slot_dir is not None
            else config.repo_dir / ".orbi")
    return base / _WAIT_STATE_FILENAME


def _load_waits(path: Path) -> dict:
    """The persisted wait fingerprints; a missing or corrupt file is empty
    (local state is an optimization bypass, never a delivery decision)."""
    try:
        return dict(json.loads(path.read_text(encoding="utf-8"))["waits"])
    except Exception:
        return {}


def _save_waits(path: Path, waits: dict) -> None:
    """Write the wait fingerprints atomically; a write failure costs only
    the optimization, never the tick."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"waits": waits}, sort_keys=True),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        # Prose, not a journal event line: the local fingerprint is a
        # bypass, so a write failure costs the optimization and nothing
        # else (the one emission point is `orbi.journal.event`).
        LOGGER.warning("human_review_wait_state_failed (%s)", path,
                       exc_info=True)


def _rollup_fingerprint(rollup: object) -> str:
    """Stable digest of a PR check rollup, so a finished check is a change."""
    payload = json.dumps(rollup, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _same_issue_signal(
    config: "RunnerConfig", source_repo: str, issue: dict, record: dict,
) -> bool:
    number = int(issue["number"])
    run_id = record.get("run_id")
    run_id_text = run_id if isinstance(run_id, str) else ""
    return (
        issue.get("updatedAt") == record.get("updated_at")
        and sorted(label_name_set(issue)) == record.get("labels")
        and bool(run_id_text)
        and worktree_path(
            config.repo_dir, source_repo, number, run_id_text,
        ).is_dir()
    )


def _pr_signal_matches(record: dict, pr: object) -> bool:
    if not isinstance(pr, dict):
        return False
    return (
        pr.get("headRefOid") == record.get("head")
        and _rollup_fingerprint(pr.get("statusCheckRollup"))
        == record.get("rollup")
    )


def _open_pr_signals(source_repo: str) -> dict:
    """One open-PR list read: number -> head + rollup for every candidate."""
    try:
        prs = github.list_pull_requests(
            source_repo, state="open",
            json_fields="number,headRefOid,statusCheckRollup",
            limit=200, timeout=30,
        )
        return {pr["number"]: pr for pr in prs}
    except Exception:
        return {}


def unchanged_wait_issues(
    config: "RunnerConfig | None", source_repo: str, issues: list[dict],
) -> set[int]:
    """Opened-PR candidates proven unchanged since their last decided wait.

    The cheap signals are the tick's own Issue read (`updatedAt` + labels),
    the local worktree held by this deployment, and one open-PR list read
    covering every candidate (`headRefOid` + `statusCheckRollup`). Any
    unreadable or different signal leaves the candidate out, so it takes
    the full per-candidate path exactly as before.
    """
    if config is None or not config.human_review_gate or not issues:
        return set()
    waits = _load_waits(_wait_state_path(config))
    matching: list[tuple[int, dict]] = []
    for issue in issues:
        number = int(issue["number"])
        record = waits.get(_wait_key(source_repo, number))
        if not isinstance(record, dict):
            continue
        if not _same_issue_signal(config, source_repo, issue, record):
            continue
        matching.append((number, record))
    if not matching:
        return set()
    prs = _open_pr_signals(source_repo)
    unchanged: set[int] = set()
    for number, record in matching:
        if _pr_signal_matches(record, prs.get(record.get("pr"))):
            unchanged.add(number)
    return unchanged


def _remember_wait(
    config: "RunnerConfig", source_repo: str, issue: dict, found,
    head: str | None, rollup: list,
) -> None:
    path = _wait_state_path(config)
    waits = _load_waits(path)
    number = int(issue["number"])
    waits[_wait_key(source_repo, number)] = {
        "updated_at": issue.get("updatedAt"),
        "labels": sorted(label_name_set(issue)),
        "run_id": found.parsed.run_id,
        "pr": github.pr_number(found.parsed.pr_url),
        "head": head,
        "rollup": _rollup_fingerprint(rollup),
    }
    _save_waits(path, waits)


def _forget_wait(
    config: "RunnerConfig | None", source_repo: str, number: int,
) -> None:
    if config is None or not config.human_review_gate:
        return
    path = _wait_state_path(config)
    waits = _load_waits(path)
    key = _wait_key(source_repo, number)
    if key not in waits:
        return
    waits.pop(key)
    _save_waits(path, waits)


def _wait_decision(
    config: "RunnerConfig | None", source_repo: str, issue: dict, found,
    *, publish: bool, comments: list[dict] | None,
) -> tuple[bool, str | None, list] | None:
    """`(held, head, rollup)` for an OPEN candidate, or None when it is not
    a readable gate decision (off, no policy, unreadable or terminal PR)."""
    if config is None or not config.human_review_gate:
        return None
    config = _repository_config(config, source_repo)
    if config is None:
        return None
    number = int(issue["number"])
    try:
        pr_state, head, rollup = review_wait.pr_delivery_head_rollup(
            found.parsed.pr_url, source_repo,
        )
    except Exception:
        return None
    if pr_state != "OPEN":
        return None
    return holds(
        config, source_repo, number, found.parsed.run_id,
        label_name_set(issue), pr_url=found.parsed.pr_url,
        title=issue.get("title"), rollup=rollup, publish=publish,
        comments=comments,
    ), head, rollup


def wait_holds(
    config: "RunnerConfig | None", source_repo: str, issue: dict, found,
    *, publish: bool = True, comments: list[dict] | None = None,
) -> bool:
    """Whether the human acceptance gate holds this opened-PR candidate.

    The ONE decision behind `skip` and the read-only `orbi explain`
    preview (Issue #2691): `publish=False` decides the wait without
    posting the checklist.
    """
    decision = _wait_decision(
        config, source_repo, issue, found,
        publish=publish, comments=comments,
    )
    return bool(decision and decision[0])


def yield_wait(number: int) -> None:
    """Journal a known wait's claim yield (the ONE place both paths emit it).

    Issue #2335's scan skip and Issue #2756's unchanged-wait skip yield the
    same claim with the same reason; one helper keeps the line identical.
    """
    event("claim_yield", issue=number, reason="scene_human_review_wait")


def skip(
    config: "RunnerConfig | None", source_repo: str, issue: dict, found,
    *, comments: list[dict] | None = None,
) -> bool:
    """Whether the opened-PR scan must skip this candidate as a known wait.

    Issue #2335: the scan asks this BEFORE its CI-pending skip, so a
    delivery waiting for a person is neither returned to the dispatch (which
    would spend the whole tick on it) nor reported as a delivery waiting for
    its checks (#2305 would then hold the last free slot for a merge only a
    person can release). An unreadable PR is not a known wait: the candidate
    proceeds and the dispatch gate decides, so a failed read never confirms
    a delivery and never hides it.

    Issue #2522: the decision is made with the source repo's effective
    config, so the checklist diffs against the base branch the review round
    would use (see `_repository_config`). An unreadable policy is not a
    known wait either — the candidate proceeds and the dispatch blocks it.
    """
    decision = _wait_decision(
        config, source_repo, issue, found,
        publish=True, comments=comments,
    )
    number = int(issue["number"])
    if decision is None or not decision[0]:
        _forget_wait(config, source_repo, number)
        return False
    _remember_wait(
        config, source_repo, issue, found, decision[1], decision[2],
    )
    yield_wait(number)
    return True
