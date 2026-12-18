"""The resume scans' decision, shared by the scans and `orbi explain`.

The claim tick resumes four delivery states: an `ai-in-progress` restart
(the in-flight scan), an `ai-pr-opened` / `ai-fix-needed` opened-PR resume,
and the deferred `ai-awaiting-merge` re-check. `orbi explain` (Issue #2691)
shows what THIS deployment would do with one such Issue without doing any
of it. To keep the preview and the scans one decision, the read-only steps
every skip is made of live here:

- the other-executor liveness lookup (`claim_race.other_executor_live_run`);
- the external-PR route probe (shared with `runner._route_external_pr_ticket`);
- the missing-scene recovery probe (shared with the runner's recovery
  hooks, without posting the rewritten scene comment);
- the opened-PR candidate loop body (`opened_pr_candidate`), which the
  resume scan calls and which keeps its writes through `ResumeHooks`;
- the preview answer (`preview_resume`) built from the same primitives.

This module never imports `orbi.runner` (runner imports the claim domain,
whose scans import this module): the preview asks the same leaf lookups
the runner's hooks wrap, so the import graph stays acyclic.
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path

from orbi import (
    blocked_comment, claim_race, comment_trust, delivery_labels,
    delivery_scene, github, gitops, human_review_gate, journal, pilot_slots,
    restart_scan, review_wait, run_state, scene, user_summary,
)
from orbi.comment_own import run_marker_id
from orbi.delivery_labels import label_name_set
from orbi.delivery_scene import DeliveryScene, body_markers, classify


@dataclasses.dataclass(frozen=True)
class OpenedPrCandidate:
    """One opened-PR candidate outcome of the resume scan."""

    selected: bool
    issue: dict | None = None
    scene: object | None = None


_SKIP = OpenedPrCandidate(False)


@dataclasses.dataclass(frozen=True)
class MissingSceneProbe:
    """The read-only missing-scene recovery status.

    `kind` is `would_recover` (local run state plus a usable open PR: the
    runner would rewrite the scene comment), `recoverable_pending` (a
    local run state and an open PR exist but the probe or the PR fields
    are not enough to rewrite it yet — the scan defers) or `none` (no
    local run state: the scan blocks). `error` carries an open-PR probe
    failure so the runner's existing warning still logs it.
    """

    kind: str
    run_id: str | None = None
    worktree: Path | None = None
    state: dict | None = None
    pr: dict | None = None
    error: Exception | None = None


def external_pr_route_state(
    issue: dict, repo: str, *, read_command=None,
) -> str | None:
    """The state of an Issue body's external PR, or None (shared probe).

    One read-only probe behind `runner._route_external_pr_ticket` and the
    preview: no marker, a failed probe, or a non-string answer is None.
    """
    body = issue.get("body")
    match = (
        delivery_scene.EXTERNAL_PR_RE.search(body)
        if isinstance(body, str) else None
    )
    if match is None:
        return None
    pr_number = int(match.group(1))
    read = read_command or github.run_gh_read_command
    try:
        raw = read([
            "gh", "pr", "view", str(pr_number), "--repo", repo,
            "--json", "state",
        ])
        state = (json.loads(raw) or {}).get("state")
    except Exception:
        journal.LOGGER.exception(
            "issue=%s external_pr_state_probe_failed pr=#%s",
            int(issue["number"]), pr_number,
        )
        return None
    return state if isinstance(state, str) else None


def probe_missing_pr_scene(
    number: int, repo: str, repo_dir: Path, *, worktree_resume_scene,
    read_run_state, open_pr_for_branch,
) -> MissingSceneProbe:
    """The read-only recovery probe behind the runner's recovery hooks."""
    try:
        resume = worktree_resume_scene(repo_dir, repo, number)
        if resume is None:
            return MissingSceneProbe("none")
        run_id, worktree = resume
        state = read_run_state(worktree)
        if state is None:
            return MissingSceneProbe("none")
        try:
            pr = open_pr_for_branch(repo_dir, state["branch"])
        except Exception as exc:
            return MissingSceneProbe(
                "recoverable_pending", run_id=run_id, worktree=worktree,
                state=state, error=exc,
            )
        if pr is None:
            return MissingSceneProbe("none")
        base_branch = pr.get("baseRefName")
        base_sha = pr.get("baseRefOid")
        url = pr.get("url")
        if not all(isinstance(value, str) and value for value in
                   (base_branch, base_sha, url)):
            return MissingSceneProbe(
                "recoverable_pending", run_id=run_id, worktree=worktree,
                state=state, pr=pr,
            )
        return MissingSceneProbe(
            "would_recover", run_id=run_id, worktree=worktree,
            state=state, pr=pr,
        )
    except Exception:
        return MissingSceneProbe("none")


def _missing_scene_candidate(
    issue: dict, *, repo: str, repo_dir: Path | None, hooks, exc,
    comments: list[dict], language_code: str, ready_label: str | None,
    status_url: str | None,
) -> tuple[OpenedPrCandidate | None, object | None]:
    """The SceneMissingError branch of the opened-PR scan.

    Returns `(takeover_candidate, recovered_scene)`: a fresh-claim
    takeover selects the Issue (`takeover_candidate` set), a successful
    scene retry returns `recovered_scene`, and the remaining paths skip
    (both None).
    """
    number = int(issue["number"])
    # The original #726 incident was exactly this shape, so the external
    # route is probed first.
    if hooks.route_external_pr_ticket(
            issue, repo, language_code=language_code,
            ready_label=ready_label):
        return None, None
    # Issue #1216: `awaiting_merge` can deliberately remove the queue
    # label before the delivery returns to `ai-fix-needed`. An open PR on
    # the stable internal branch is enough durable identity to route this
    # through the ordinary fresh-claim takeover, which writes a new
    # trusted scene before review.
    current_labels = label_name_set(issue)
    if (repo_dir is not None
            and delivery_labels.FIX_NEEDED_LABEL in current_labels
            and github.open_pr_for_branch(
                repo_dir, gitops.task_branch(repo, number),
            ) is not None):
        found_scene = classify(
            labels=current_labels, scene=None, pr_state="OPEN",
            body_markers=body_markers(issue.get("body")),
        )
        if found_scene is DeliveryScene.FRESH_CLAIM:
            return OpenedPrCandidate(True, issue, None), None
        journal.event(
            "claim_yield", issue=number,
            reason=f"scene_{found_scene.value}",
        )
        return None, None
    # A runner may have created the PR and label, then lost the scene
    # comment write. Retry it from the durable local run state; keep
    # ai-pr-opened for another tick if the retry fails.
    recovered = (
        hooks.recover_missing_pr_scene(
            issue, repo, repo_dir, language_code=language_code,
            status_url=status_url)
        if repo_dir is not None else None
    )
    if recovered is not None:
        return None, recovered
    if repo_dir is not None and hooks.has_recoverable_pr_scene(
            issue, repo, repo_dir):
        journal.LOGGER.warning(
            "issue=%s resume scene recovery pending: %s",
            issue["number"], exc,
        )
        return None, None
    journal.LOGGER.error("issue=%s resume scene is missing: %s", number, exc)
    marker = comment_trust.latest_run_marker(comments, repo=repo)
    try:
        blocked_comment.post_blocked_comment(
            number, repo=repo,
            body=user_summary.notice(
                marker, "claim.scene_missing", error=exc,
                language_code=language_code,
                status_url=status_url, issue=number,
                title=issue.get("title"),
            ),
            language_code=language_code, ready_label=ready_label,
        )
    except Exception:
        journal.LOGGER.exception("issue=%s failure reporting failed", number)
    return None, None


def opened_pr_candidate(
    issue: dict, *, repo: str, repo_dir: Path | None, hooks,
    language_code: str, ready_label: str | None,
    status_url: str | None, review_waiting: list[dict] | None,
    config, comment_cache: dict[int, list[dict]] | None = None,
) -> OpenedPrCandidate:
    """Run one opened-PR candidate through the scan's decision (Issue #2691).

    Extracted unchanged from `resume_scan._pick_opened_pr_delivery` so the
    preview can share the same primitives and the scan stays within its
    size-ratchet ceiling. Every write still goes through the scan hooks.
    """
    number = int(issue["number"])
    if comment_cache is not None and number in comment_cache:
        comments = comment_cache[number]
    else:
        comments = github.issue_comments(number, repo=repo)
        if comment_cache is not None:
            comment_cache[number] = comments
    # Issue #2299: another executor's live run owns this delivery.
    if claim_race.resume_yields_to_another_executor(
            issue=number, source_repo=repo, comments=comments):
        return _SKIP
    try:
        found = hooks.resume_scene(comments, repo=repo)
    except scene.SceneError as exc:
        # A trusted scene comment is corrupted: probe the #726 external
        # route first; otherwise `block_scene_failure` fires — a
        # present-but-broken scene is a writer bug or tampering.
        if hooks.route_external_pr_ticket(
                issue, repo, language_code=language_code,
                ready_label=ready_label):
            return _SKIP
        hooks.block_scene_failure(
            issue, exc, repo, comments, language_code=language_code,
            ready_label=ready_label, status_url=status_url)
        return _SKIP
    except scene.SceneMissingError as exc:
        candidate, recovered = _missing_scene_candidate(
            issue, repo=repo, repo_dir=repo_dir, hooks=hooks, exc=exc,
            comments=comments, language_code=language_code,
            ready_label=ready_label, status_url=status_url,
        )
        if candidate is not None:
            return candidate
        if recovered is None:
            return _SKIP
        found = recovered
    # The scan and the dispatch classify with the same pure function.
    current_labels = label_name_set(issue)
    if current_labels:
        found_scene = classify(
            labels=current_labels, scene=found, pr_state=None,
            body_markers=body_markers(issue.get("body")),
        )
        if found_scene is not DeliveryScene.RESUME_REVIEW:
            journal.event(
                "claim_yield", issue=number,
                reason=f"scene_{found_scene.value}",
            )
            return _SKIP
    # Issue #2335: a known human wait must not take the tick (the restart
    # and ready scans still run; the dispatch gate still enforces it).
    if human_review_gate.skip(
            config, repo, issue, found, comments=comments):
        return _SKIP
    # Issue #1473's CI-pending skip (a failure still returns it),
    # Issue #2305's wait report and Issue #2304's note in one call.
    if review_wait.skip_pending_candidate(
            review_waiting, repo_dir, repo, issue, found, language_code,
            status_url,
    ):
        return _SKIP
    return OpenedPrCandidate(True, issue, found)

# --------------------------------------------------------------------------
# The read-only preview answer (Issue #2691)
# --------------------------------------------------------------------------

# The table's fixed order: the first reason decides the state and every
# applicable reason is listed in this order.
_REASON_RANK = {
    "held_by_live_runner": 1,
    "closed": 2,
    "no_local_run_state": 3,
    "terminally_retained": 3,
    "other_executor_live": 4,
    "waiting_for_idle_runner": 6,
    "checks_pending": 7,
    "scene_human_review_wait": 8,
    "scene_pending": 9,
    "no_valid_run_state": 10,
    "repo_config_invalid": 11,
    "scene_invalid": 12,
}
_STATE_FOR_CODE = {
    "held_by_live_runner": "running",
    "closed": "not_resumable",
    "no_local_run_state": "not_resumable",
    "terminally_retained": "not_resumable",
    "other_executor_live": "not_resumable",
    "waiting_for_idle_runner": "waiting",
    "checks_pending": "waiting",
    "scene_human_review_wait": "waiting",
    "scene_pending": "waiting",
    "no_valid_run_state": "to_dispatch_blocked",
    "repo_config_invalid": "to_dispatch_blocked",
    "scene_invalid": "to_dispatch_blocked",
}


def _reason_rank(reason: dict) -> int:
    code = reason["code"]
    if code in _REASON_RANK:
        return _REASON_RANK[code]
    return 5  # a scene_<scene> skip reason


def _state_for(reason: dict) -> str:
    return _STATE_FOR_CODE.get(reason["code"], "not_resumable")


def _pr_url(pr: object) -> str | None:
    if not isinstance(pr, dict):
        return None
    url = pr.get("url")
    return url if isinstance(url, str) and url else None


def _preview_recovery_probe(
    number: int, repo: str, repo_dir: Path,
) -> MissingSceneProbe:
    """The same read-only recovery lookup the runner's hook performs."""
    return probe_missing_pr_scene(
        number, repo, repo_dir,
        worktree_resume_scene=restart_scan.worktree_resume_scene,
        read_run_state=run_state.read_run_state,
        open_pr_for_branch=github.open_pr_for_branch,
    )


def _restored_scene(probe: MissingSceneProbe):
    pr = probe.pr or {}
    parsed = scene.Scene(
        run_id=probe.run_id,
        base_branch=pr["baseRefName"],
        base_sha=pr["baseRefOid"],
        pr_url=pr["url"],
    )
    return run_state.ResumeScene(parsed=parsed, scene_at=None)


def _open_pr_url(repo_dir: Path, repo: str, number: int) -> str | None:
    pr = github.open_pr_for_branch(
        repo_dir, gitops.task_branch(repo, number),
    )
    return _pr_url(pr)


def _opened_pr_reasons(
    config, repo: str, number: int, issue: dict, comments: list[dict],
) -> tuple[list[dict], str | None]:
    reasons: list[dict] = []
    labels = label_name_set(issue)
    markers = body_markers(issue.get("body"))
    pr_url: str | None = None
    live_run = claim_race.other_executor_live_run(
        comments, repo=repo, require_trust=False,
    )
    if live_run is not None:
        reasons.append({
            "code": "other_executor_live",
            "by": live_run.account,
            "run": run_marker_id(live_run.comment.get("body")),
        })
    # Both opened-PR scans query open, unblocked, unmerged Issues: a
    # terminal label set is no scan's candidate whatever the scene says,
    # so its scene is the label classification (never the scene repair).
    if labels & {
        delivery_labels.BLOCKED_LABEL, delivery_labels.MERGED_LABEL,
    }:
        label_scene = classify(
            labels=labels, scene=None, pr_state=None, body_markers=markers,
        )
        reasons.append({"code": f"scene_{label_scene.value}"})
        return reasons, pr_url
    found = None
    parse_error = None
    try:
        found = run_state.resume_scene(comments, repo=repo)
        pr_url = found.parsed.pr_url
    except scene.SceneError:
        parse_error = "corrupt"
    except scene.SceneMissingError:
        parse_error = "missing"
    if live_run is not None:
        # The scan yields to the live other executor before touching the
        # scene or the PR: keep only the open PR fact this preview names.
        if pr_url is None and config.repo_dir is not None:
            pr_url = _open_pr_url(config.repo_dir, repo, number)
        return reasons, pr_url
    if parse_error:
        route_state = external_pr_route_state(issue, repo)
        if route_state in ("MERGED", "OPEN", "CLOSED"):
            reasons.append({"code": "scene_invalid", "branch": "external_route"})
            return reasons, pr_url
        if parse_error == "corrupt":
            reasons.append({"code": "scene_invalid", "branch": "blocked"})
            return reasons, pr_url
        if (config.repo_dir is not None
                and delivery_labels.FIX_NEEDED_LABEL in labels):
            open_pr = github.open_pr_for_branch(
                config.repo_dir, gitops.task_branch(repo, number),
            )
            if open_pr is not None:
                pr_url = _pr_url(open_pr) or pr_url
                found_scene = classify(
                    labels=labels, scene=None, pr_state="OPEN",
                    body_markers=markers,
                )
                if found_scene is DeliveryScene.FRESH_CLAIM:
                    return reasons, pr_url  # taken_over: resumable
                reasons.append({"code": f"scene_{found_scene.value}"})
                return reasons, pr_url
        if config.repo_dir is not None:
            probe = _preview_recovery_probe(number, repo, config.repo_dir)
            if probe.kind == "would_recover":
                found = _restored_scene(probe)
                pr_url = _pr_url(probe.pr) or pr_url
            elif probe.kind == "recoverable_pending":
                pr_url = _pr_url(probe.pr) or pr_url
                reasons.append({"code": "scene_pending"})
                return reasons, pr_url
            else:
                reasons.append({"code": "scene_invalid", "branch": "blocked"})
                return reasons, pr_url
        else:
            reasons.append({"code": "scene_invalid", "branch": "blocked"})
            return reasons, pr_url
    if labels:
        found_scene = classify(
            labels=labels, scene=found, pr_state=None,
            body_markers=markers,
        )
        if found_scene is not DeliveryScene.RESUME_REVIEW:
            reasons.append({"code": f"scene_{found_scene.value}"})
            return reasons, pr_url
    # The awaiting-merge scan carries no host config, so it never asks
    # the gate; an Issue carrying that label is still selected by it when
    # it is the only candidate.
    if (delivery_labels.AWAITING_MERGE_LABEL not in labels
            and human_review_gate.wait_holds(
                config, repo, issue, found, publish=False, comments=comments,
            )):
        reasons.append({"code": "scene_human_review_wait"})
        return reasons, pr_url
    if review_wait.pending_checks(found, repo) is not None:
        reasons.append({"code": "checks_pending"})
    return reasons, pr_url


def _implementation_reasons(
    issue: dict, worktree_status: str, other_slots,
) -> list[dict]:
    reasons: list[dict] = []
    labels = label_name_set(issue)
    if labels:
        scene_value = classify(
            labels=labels, scene=None, pr_state=None,
            body_markers=body_markers(issue.get("body")),
        )
        if scene_value not in restart_scan.SCAN_CLAIMABLE_SCENES:
            reasons.append({"code": f"scene_{scene_value.value}"})
    if worktree_status == "invalid":
        reasons.append({"code": "no_valid_run_state"})
    elif worktree_status == "retained":
        reasons.append({"code": "terminally_retained"})
    elif worktree_status == "absent":
        reasons.append({"code": "no_local_run_state"})
    for slot in other_slots:
        reasons.append({"code": "waiting_for_idle_runner", "slot": slot.index})
    return reasons


def preview_resume(
    config, repo: str, number: int, issue: dict, comments: list[dict], *,
    policy_invalid: bool,
) -> dict:
    """Build one delivery-state Issue's preview answer (the JSON shape)."""
    labels = label_name_set(issue)
    slot_states = (
        pilot_slots.slot_states(config.slot_dir, config.max_concurrency)
        if config.slot_dir is not None else []
    )
    held_slots = [slot for slot in slot_states if slot.held]
    reasons = [
        {"code": "held_by_live_runner", "slot": slot.index}
        for slot in held_slots if slot.repo == repo and slot.issue == number
    ]
    # Every scan reads open Issues only: a closed Issue still carrying a
    # delivery label is never resumed.
    state = issue.get("state")
    if isinstance(state, str) and state.lower() == "closed":
        reasons.append({"code": "closed"})
    other_slots = [
        slot for slot in held_slots
        if not (slot.repo == repo and slot.issue == number)
    ]
    worktree_status = "absent"
    if config.repo_dir is not None:
        worktree_status, _scene = restart_scan.worktree_resume_status(
            config.repo_dir, repo, number,
        )
    opened_pr = bool(labels & {
        delivery_labels.PR_OPENED_LABEL,
        delivery_labels.FIX_NEEDED_LABEL,
        delivery_labels.AWAITING_MERGE_LABEL,
    })
    pr_url: str | None = None
    if opened_pr:
        stage_reasons, pr_url = _opened_pr_reasons(
            config, repo, number, issue, comments,
        )
    else:
        stage_reasons = _implementation_reasons(
            issue, worktree_status, other_slots,
        )
    reasons.extend(stage_reasons)
    if policy_invalid:
        reasons.append({"code": "repo_config_invalid"})
    reasons.sort(key=_reason_rank)
    state = _state_for(reasons[0]) if reasons else "resumable"
    return {
        "state": state,
        "reasons": reasons,
        "keep": {
            "pr_url": pr_url,
            "worktree": worktree_status != "absent",
        },
    }
