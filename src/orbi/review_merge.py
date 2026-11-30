"""Review and merge: the delivery's independent review loop and merge gate.

This module owns the domain that closed the delivery in `runner.py`: the
independent review round (`_run_review_round`, `review_and_merge_if_clean`)
and the round comment (`review_round_comment_body`,
`_review_findings_markdown`), all moved here unchanged (Article 3.2: an
extraction changes no behaviour).

The merge execution and closeout — the gate, its three exception types, the
merge-method selection, the merge record metrics, the deployment-checkout
sync and the human-review checklist — is `orbi.merge_exec` (Issue #1857).
This module calls it and catches the exception types from it; `runner`
reaches `human_review_checklist` through `merge_exec` directly.

The machine-readable verdict protocol is not part of this orchestration
(Issue #1644): `orbi.review_verdict` owns the parser, its validation and
`review_has_findings`, and this module imports the two names the review
round calls. Binding a clean verdict to the exact PR head stays in the
merge gate, not in the parser.

It imports nothing from `orbi.runner` (Article 3.3). The review loop pulls
in the helpers it cannot travel without — the PR freeze, the
base-freshness assessment, the run-state push record the merge metrics
read, the live progress throttle and the scene resume — as its own
definitions or as imports from the leaf module that owns them.
"""
from __future__ import annotations

import functools
import logging
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path

from orbi import answer as answer_domain
from orbi import base_absorb, base_branch_change
from orbi import config as config_domain
from orbi import failure_report, merge_exec, pi_session, review_wait, run_state
from orbi.blocked_comment import post_blocked_comment
from orbi.checks import test_status
from orbi.delivery_labels import EVENT_FIX_NEEDED, EVENT_HUMAN_REVIEW_WAITING, EVENT_MERGED, EVENT_PR_OPENED, is_resumable, needs_human_intervention
from orbi import delivery_labels
from orbi.delivery_scene import RunContext
from orbi.review_ci_status import log_recovery_ci_status  # noqa: F401
from orbi.failure import classify, failure_detail
from orbi.failure_report import (
    GateCIFailure,
    HumanDecisionRequired,
    ReviewRoundsExhausted,
    UnrecoverableDeliveryError,
)
from orbi.github import (
    RESUME_PR_STATE_TIMEOUT_SECONDS,
    apply_label_patch,
    comment_issue,
    issue_comments,
    issue_labels,
    issue_priority,
)
from orbi.github_feedback import check_summaries, pr_delivery_rollup
from orbi import gh_rate_limit
from orbi import base_ci_red, language, question, user_summary, waiting_checks
from orbi import review_base_ci_red
from orbi.delivery_comment import merged_pr_comment_body  # noqa: F401
from orbi.gitops import (
    is_ancestor,
    task_branch,
    worktree_path,
)
from orbi.journal import (
    LOGGER,
    current_run_id,
    event,
    run_command,
)
from orbi.merge_exec import (
    DeliveryDeferred,
    MergeBlockedByIssueLabel,
    RecoverableMergeGateError,
)
from orbi.merge_handoff import (
    MergeHandoffRequired,
    handle_merge_handoff,
)
from orbi.pi_command import ROLE_REVIEW
from orbi.comment_kind import (
    COMMENT_KIND_FAILURE,
    COMMENT_KIND_MERGED,
    COMMENT_KIND_REVIEW_ROUND,
    comment_kind_marker,
)
from orbi.progress import (
    LiveProgressThrottle,
    ProgressPublisher,
    progress_body_with_outcome,
    progress_state,
    run_marker,
    safe_publish,
    step_publisher,
)
from orbi.review_rounds import (
    MAX_REVIEW_ROUNDS,
    RoundReport,
    effective_review_round,
    failure_scene_block,
    review_round_comment_body,
    round_scene_block,
)
from orbi.review_verdict import parse_review_verdict, review_has_findings
# The bounded size of the review/fix loop (review_rounds.MAX_REVIEW_ROUNDS,
# the same value the reported round caps at — Issue #1779).
MAX_BASE_ADVANCE_ROUNDS = 5


read_pushed_head = run_state.read_pushed_head
read_pushed_base = run_state.read_pushed_base


def freeze_pr(
    worktree: Path,
    branch: str,
    base_branch: str,
    *,
    external_pr_url: str | None = None,
    source_repo: str | None = None,
) -> dict:
    """Freeze the exact base/head SHA of the one open PR for a task branch."""
    pr = run_state._single_open_pr(
        worktree, branch, base_branch, scene="freeze_pr",
        external_pr_url=external_pr_url, source_repo=source_repo,
    )
    return {
        "number": pr["number"],
        "url": pr["url"],
        "base_ref": pr.get("baseRefName"),
        "base_oid": pr["baseRefOid"],
        "head_ref": pr["headRefName"],
        "head_oid": pr["headRefOid"],
    }


def _wait_for_checks(work: _Round, head: str | None) -> None:
    """Say on the Issue which commit's checks this deferred merge waits for.

    Issue #2304: a delivery that passed review but was not merged because
    its checks are still running says so on its existing progress comment —
    the head commit Orbi waits for and that the merge follows automatically
    once they pass. The journal already carries the deferral itself; this is
    the reader-facing line, so it is a pure bypass (Issue #79) and a
    deferral for another reason (UNKNOWN mergeability) names no head and
    publishes nothing.
    """
    if not head:
        return
    config = work.config
    work.publish(action=lambda: waiting_checks.publish(
        issue=work.number, source_repo=work.source_repo,
        run_id=config.run_id, language_code=language.of(config),
        head=head, status_url=config.status_url,
    ))


def review_and_merge_if_clean(worktree: Path, branch: str, base_branch: str,
                              config: config_domain.RunnerConfig, source_repo: str,
                              number: int, title: str, priority: str,
                              *, scene: run_state.ResumeScene,
                              report: RoundReport | None = None,
                              previous_comments: list[dict] | None = None,
                              merge_only: bool = False,
                              checks: list | None = None,
                              review_record: tuple[str, str] | None = None,
                              issue_body_sha256: str | None = None) -> bool:
    """Run one independent review round; merge when the verdict is clean.

    Issue #1626: the review record (reviewed_head plus the hash of the
    Issue body the session rendered) authorizes later merge-only ticks.
    The clean verdict records it BEFORE the re-freeze read, so a read
    that fails afterwards still leaves the pass for the next tick
    (Issue #2482). Every exit drops it except a deferral (pending CI,
    UNKNOWN mergeability, a head pushed in this tick), a policy handoff
    that retries the merge (Issue #2333) or a primary GitHub rate limit
    that ended the tick after the pass (Issue #2482): findings, a
    malformed verdict, any other exception, a gate failure, the
    ai-blocked skip and the completed merge all clear it, so a stale
    pass can never authorize a later merge.
    """
    keep_review_record: list[bool] = []
    try:
        return _review_and_merge_round(
            worktree, branch, base_branch, config, source_repo, number,
            title, priority, scene=scene,
            report=RoundReport() if report is None else report,
            previous_comments=previous_comments, merge_only=merge_only,
            checks=checks, review_record=review_record,
            issue_body_sha256=issue_body_sha256,
            keep_review_record=keep_review_record,
        )
    except gh_rate_limit.GitHubRateLimited:
        # Issue #2482: keep the pass for the next tick's merge-only resume.
        keep_review_record.append(True)
        raise
    finally:
        if not keep_review_record:
            review_wait.clear_reviewed(worktree)


@dataclass
class _Round:
    """One review round: the entry point's inputs plus the state its
    phases derive. Each phase fills the fields it owns, so the phases
    share one typed record instead of a dozen positional parameters."""
    worktree: Path
    branch: str
    base_branch: str
    config: config_domain.RunnerConfig
    source_repo: str
    number: int
    title: str
    priority: str
    scene: run_state.ResumeScene
    report: RoundReport
    previous_comments: list[dict] | None
    merge_only: bool
    checks: list | None
    review_record: tuple[str, str] | None
    issue_body_sha256: str | None
    keep_review_record: list[bool]
    marker: str = ""
    ready_label: str = field(
        default_factory=lambda: delivery_labels.READY_LABEL)
    round: int = 0
    base_advance_rounds: int = 0
    external_pr_url: str | None = None
    pr: dict = field(default_factory=dict)
    merge_only_from_record: bool = False
    absorb_required: bool = False
    absorbed_head: str | None = None
    publisher: ProgressPublisher | None = None
    publish: Callable[..., None] | None = None
    round_update: Callable[..., None] | None = None
    verdict: dict = field(default_factory=dict)
    review_summary: str = ""
    reviewed_body_sha256: str | None = None
    session_output: str | None = None
    refrozen: dict = field(default_factory=dict)


def _round_preflight_phase(work: _Round) -> bool:
    """Open the round: budget, PR freeze, absorb arms, push adoption.

    The budget is the scene's count of COMPLETED rounds with a maintainer's
    blocked -> ai-fix-needed recovery reset applied, owned by
    review_rounds (Issue #1779), so the round in progress and the failure
    reports share one number; an exhausted budget is a human decision and
    fails fast. A recorded pass whose head and Issue-body hash still match
    authorizes this tick to merge without a session (Issue #1626), the
    absorb arm needs GitHub's CONFLICTING read (Issue #877), a red,
    behind-only head is absorbed before any session (Issue #2423), a red head
    whose failing check also fails on the base it contains stops as
    `base_ci_red` before any session (Issue #2442), and a remote head this
    worktree's own session pushed is adopted into the push history so the
    merge record never counts it as external (Issue #833).
    True means the tick ends here: a red, behind-only head was absorbed, its
    merge conflicted, or the base is red / still running (no session).
    """
    worktree, branch = work.worktree, work.branch
    config, scene = work.config, work.scene
    number, source_repo = work.number, work.source_repo
    work.marker = run_marker(config.run_id)
    work.ready_label = delivery_labels.queue_label(config.dispatch_label)
    scene_round = scene.parsed.review_round
    rounds = effective_review_round(scene, number=number, repo=source_repo)
    recovered = rounds != scene_round
    work.base_advance_rounds = (
        0 if recovered else scene.parsed.base_advance_round
    )
    if rounds >= MAX_REVIEW_ROUNDS:
        event(
            "review_rounds_exhausted", level=logging.ERROR, issue=number,
            rounds=rounds, terminal="expected_human_decision",
        )
        raise ReviewRoundsExhausted(
            f"review/fix loop exhausted after {MAX_REVIEW_ROUNDS} rounds "
            "without a clean verdict; the bounded loop is a human "
            "decision, so the AI cannot safely continue this PR"
        )
    # Issue #2333: a clearance reports the round the pass ran in, so the
    # budget governs it like any other round.
    work.round = rounds + 1
    work.report.review_round = work.round  # the failure report's source
    work.external_pr_url = (
        scene.parsed.pr_url if scene.parsed.external else None
    )
    work.pr = pr = freeze_pr(
        worktree, branch, work.base_branch,
        external_pr_url=work.external_pr_url, source_repo=source_repo,
    )
    work.merge_only_from_record = (
        work.review_record is not None
        and not scene.parsed.external
        and work.issue_body_sha256 == work.review_record[1]
        and pr["head_oid"] == work.review_record[0]
    )
    if work.merge_only and not work.merge_only_from_record:
        # Issue #2333: the label retries the merge, it is not proof.
        work.merge_only = False
    if (not work.merge_only and not work.merge_only_from_record
            and not scene.parsed.external):
        try:
            absorbed = base_absorb.absorb_red_behind_head(
                worktree, pr, work.base_branch, repo_dir=config.repo_dir,
                review_round=work.round,
            )
        except base_absorb.BaseMergeConflict as exc:
            # Rolled back, unpushed, no session: the #877 text would lie.
            _round_gate_failure_phase(work, str(exc), ci_failure=False)
            return True
        work.absorbed_head, work.absorb_required = (
            absorbed.head, absorbed.conflicting)
        if absorbed.head is None and review_base_ci_red.stop_before_session(
                pr, work.base_branch, source_repo=source_repo,
                failed=absorbed.failed, base_tip=absorbed.base_tip):
            return True
    if (not scene.parsed.external
            and read_pushed_head(worktree) != pr["head_oid"]
            and pr["head_oid"] == run_command(
                ["git", "rev-parse", "HEAD"], cwd=worktree)):
        run_state.record_pushed_head(worktree, pr["head_oid"])
        event(
            "pushed_head_recorded", pr=pr["number"],
            head=pr["head_oid"], round=work.round,
        )
    if recovered:
        # Check the latest PR CI before spending the granted budget.
        log_recovery_ci_status(pr, source_repo)
    return work.absorbed_head is not None


def _round_verdict_phase(work: _Round) -> bool:
    """Acquire the verdict, then apply it; True when the round ends here.

    A recorded pass on this head and Issue body synthesizes a clean
    verdict on the frozen head and starts no session; the
    ai-awaiting-merge label reuses that record only, never alone
    (#2333). Every other round clears any stale record, runs the
    independent review session and parses its machine-readable verdict. A
    blocked_on_human_decision verdict raises HumanDecisionRequired with the
    finding note and fix direction; unfixed Blocker/Major findings are
    commented to the Issue and the PR and move the Issue to ai-fix-needed,
    so the next tick resumes the same PR with the next round.
    """
    worktree = work.worktree
    config, pr, marker = work.config, work.pr, work.marker
    number, source_repo = work.number, work.source_repo
    round = work.round
    work.publisher = ProgressPublisher(
        number, source_repo, config.run_id, run_command=run_command,
        language_code=language.of(config), status_url=config.status_url,
    )
    work.publish = functools.partial(
        safe_publish, run_id=config.run_id, issue=number,
        source_repo=source_repo, role=ROLE_REVIEW,
    )
    started = time.monotonic()
    ctx = RunContext(
        run_id=config.run_id, issue=number, branch=work.branch,
        worktree=worktree, source_repo=source_repo,
    )
    # Publishing is a bypass: a 404 must not stop the review.
    work.round_update = step_publisher(
        work.publisher, ctx, role=ROLE_REVIEW, title=work.title,
        started=started, priority=work.priority, checks=work.checks,
    )
    work.publish(action=lambda: work.round_update(pr["url"], round))
    if work.merge_only or work.merge_only_from_record:
        work.verdict = {
            "verdict": "pass", "head": pr["head_oid"], "findings": [],
            "blockers": 0, "majors": 0,
        }
        work.review_summary = (
            language.text(
                language.of(config), "review.summary_human_action",
            ) if work.merge_only else language.text(
                language.of(config), "review.summary_pass_recorded",
                head=pr["head_oid"],
            )
        )
        work.reviewed_body_sha256 = None
        return False
    # The record must never outlive the session that replaces it (#1626).
    review_wait.clear_reviewed(worktree)
    result = pi_session.run_review(
        ctx, pr, config, round,
        progress=LiveProgressThrottle(
            ctx, work.publisher, title=work.title, role=ROLE_REVIEW,
            started=started, pr_url=pr["url"], review_round=round,
            priority=work.priority, checks=work.checks,
        ),
    )
    review_wait.clear_reviewed(worktree)
    work.session_output = result.output
    work.reviewed_body_sha256 = result.issue_body_sha256
    work.verdict = parse_review_verdict(work.session_output)
    fixed_findings = len(work.verdict["findings"])
    work.review_summary = (
        language.text(language.of(config), "review.summary_pass_clean")
        if fixed_findings == 0
        else language.text(
            language.of(config), "review.summary_pass_fixed",
            findings=fixed_findings,
        )
    )
    event(
        "review", pr=pr["number"], round=round,
        verdict=work.verdict["verdict"],
        blockers=work.verdict["blockers"], majors=work.verdict["majors"],
    )
    verdict = work.verdict
    if verdict["verdict"] == "blocked_on_human_decision":
        # No fix: the handler supplies the catalog action (Issue #1701).
        # The reviewer's question rides the exception into the stop report,
        # which renders it and may answer it once (Issue #2220).
        message, actions, stop = question.review_stop(
            verdict, comments=question.question_history(number, source_repo))
        raise HumanDecisionRequired(message, action=actions, question=stop)
    if not review_has_findings(verdict):
        # Issue #2482: keep the pass before the re-freeze read.
        review_wait.record_reviewed(
            worktree, work.verdict["head"], work.reviewed_body_sha256)
        return False
    event("review_findings_unfixed", pr=pr["number"], round=round)
    body = review_round_comment_body(
        marker, round, pr["number"], verdict["blockers"],
        verdict["majors"], verdict["findings"],
        round_scene_block(
            work.scene, pr["url"], round, verdict_head_unknown_round=0,
        ),
        repo=source_repo, previous_comments=work.previous_comments,
        language_code=language.of(config), status_url=config.status_url,
        issue=number, title=work.title,
    )
    comment_issue(number, repo=source_repo, body=body)
    failure_report.comment_pr(pr["number"], repo=source_repo, body=body)
    work.publish(
        action=lambda: work.publisher.milestone(
            language.text(
                language.of(config), "review.findings_milestone",
                round=round, blockers=verdict["blockers"],
                majors=verdict["majors"], pr_number=pr["number"],
            )
        ),
    )
    work.publish(action=lambda: work.round_update(
        pr["url"], round, outcome=language.text(
            language.of(config), "review.findings_outcome",
            round=round, blockers=verdict["blockers"],
            majors=verdict["majors"],
        ),
    ))
    apply_label_patch(
        number, repo=source_repo, event=EVENT_FIX_NEEDED,
        ready_label=work.ready_label,
    )
    return True


def _round_refreeze_phase(work: _Round) -> bool:
    """Re-freeze the PR and bind the clean verdict to the reviewed head.

    The reviewer fixes findings in the same session and pushes the task
    branch, so the head the verdict covers may be NEWER than the frozen
    head; the gate merges exactly this head. A verdict naming another head
    (forged, replayed or stale) never merges: a real alternate commit is a
    recoverable branch race, an object that is not a commit is terminal
    after three attempts (Issue #988). A head pushed in this tick is
    recorded and deferred, never merged in the tick that pushed it (#1626).
    """
    worktree, branch = work.worktree, work.branch
    scene, pr = work.scene, work.pr
    source_repo = work.source_repo
    round = work.round
    work.refrozen = refrozen = freeze_pr(
        worktree, branch, work.base_branch,
        external_pr_url=work.external_pr_url, source_repo=source_repo,
    )
    if refrozen["head_oid"] != pr["head_oid"]:
        event(
            "review_head_advanced", pr=pr["number"], round=round,
            frozen=pr["head_oid"], reviewed=refrozen["head_oid"],
        )
    if work.verdict["head"] != refrozen["head_oid"]:
        object_probe = run_command(
            ["git", "cat-file", "-e", f"{work.verdict['head']}^{{commit}}"],
            cwd=worktree, check=False, timeout=10,
        )
        if object_probe.returncode != 0:
            unknown_round = scene.parsed.verdict_head_unknown_round + 1
            work.report.verdict_head_unknown_round = unknown_round
            event(
                "review_verdict_head_unknown", level=logging.WARNING,
                pr=pr["number"], verdict_head=work.verdict["head"],
                round=unknown_round)
            if unknown_round >= 3:
                raise UnrecoverableDeliveryError(
                    f"review verdict points to unknown object "
                    f"{work.verdict['head']} on attempt {unknown_round}; the "
                    "verdict head is not a commit in the delivery "
                    "repository; human intervention is required"
                )
            raise ValueError(
                f"review verdict points to unknown object "
                f"{work.verdict['head']} "
                f"(unknown-head attempt {unknown_round}/3); retrying review"
            )
        raise ValueError(
            f"review verdict head {work.verdict['head']} does not match the "
            f"PR head {refrozen['head_oid']}; the merge gate only merges "
            "the head the verdict covers"
        )
    if refrozen["head_oid"] != pr["head_oid"]:
        # The advanced head is this round's own review/fix output.
        run_state.record_pushed_head(worktree, refrozen["head_oid"])
    if (not scene.parsed.external
            and not work.merge_only and not work.merge_only_from_record
            and refrozen["head_oid"] != pr["head_oid"]):
        review_wait.record_reviewed(
            worktree, refrozen["head_oid"], work.reviewed_body_sha256,
        )
        work.keep_review_record.append(True)
        event(
            "review_merge_deferred", pr=refrozen["number"], round=round,
            reason=(
                f"the review session pushed head {refrozen['head_oid']}; "
                "its CI is not read in this tick"
            ),
        )
        _wait_for_checks(work, refrozen["head_oid"])
        return True
    return False


def _round_external_phase(work: _Round) -> bool:
    """Stop an external contribution's clean verdict at the triage point.

    D2 (Issue #842): an external contribution's clean verdict is the
    engine's FINAL output — the PR is NEVER auto-merged and no Milestone is
    ever written. The review conclusion stays on the Issue and the ticket
    stops at ai-blocked: quality is the engine's judgment, but accepting
    the contribution and picking its version is the maintainer's.
    """
    if not work.scene.parsed.external:
        return False
    config, pr = work.config, work.pr
    number, source_repo = work.number, work.source_repo
    round = work.round
    state, rollup = pr_delivery_rollup(pr["url"], source_repo)
    checks = ", ".join(check_summaries(rollup)) or "none"
    bound = language.of(config)
    body = (
        f"{work.marker}\n"
        + language.text(
            bound, "review.external_pr_round", round=round,
            pr_number=pr["number"], verdict=work.verdict["verdict"],
            blockers=work.verdict["blockers"],
            majors=work.verdict["majors"],
            minors=work.verdict["minors"], state=state, checks=checks,
        ) + "\n"
        + user_summary.summary_text(
            status_url=config.status_url, issue=number, title=work.title,
            language_code=bound,
        ) + "\n"
        + language.text(bound, "review.review_report_open")
        + "````\n" + work.session_output.rstrip("\n")
        + "\n````\n\n</details>\n\n"
        + language.text(
            bound, "review.external_conclusion", run_id=config.run_id,
        )
        + "\n\n"
        # Issue #2220: the stop carries the maintainer's own question; the
        # engine fixes its class and options whatever the reviewer wrote.
        + question.external_pr_stop(
            number=number, source_repo=source_repo, pr_url=pr["url"],
            language_code=bound,
        )
    )
    post_blocked_comment(
        number, repo=source_repo, body=body,
        language_code=bound, ready_label=work.ready_label,
    )
    event(
        "external_takeover_triage", pr=pr["number"], round=round,
        verdict=work.verdict["verdict"],
    )
    return True


def _round_gate_failure_phase(work: _Round, message: str, *,
                              ci_failure: bool,
                              absorb_abandoned: bool = False) -> None:
    """Hand a gate failure to the next review session (ai-fix-needed).

    The counted round comment names the failure — the CI block for a red
    check, the base-advance block for a behind/conflicting head — the Issue
    moves to ai-fix-needed, and the base-advance budget is spent one round
    at a time (a retry reuses the SAME scene, Issue #1659). An absorb
    violation rides the comment (#877); an exhausted budget fails fast.
    """
    config, pr, marker = work.config, work.pr, work.marker
    number, source_repo = work.number, work.source_repo
    round = work.round
    bound = language.of(config)
    violation = ""
    if absorb_abandoned:
        violation = language.text(
            bound, "review.absorb_violation",
            base_branch=work.base_branch,
        )
    next_base_advance_round = work.base_advance_rounds + (
        0 if ci_failure else 1
    )
    base_advance_exhausted = (
        not ci_failure
        and next_base_advance_round > MAX_BASE_ADVANCE_ROUNDS
    )
    if ci_failure:
        gate_messages = [
            language.text(
                bound, "review.gate_ci_blocked",
                message=message, run_id=config.run_id,
            ),
            language.text(
                bound, "review.gate_next_step",
                base_branch=work.base_branch,
            ),
        ]
    else:
        gate_messages = [
            language.text(
                bound, "review.gate_blocked",
                message=message, run_id=config.run_id,
            ),
            (language.text(bound, "review.gate_exhausted",
                           ) if base_advance_exhausted else language.text(
                               bound, "review.gate_next_step",
                               base_branch=work.base_branch,
                           )),
        ]
    if violation:
        gate_messages.append(violation.strip())
    body = review_round_comment_body(
        marker, round, pr["number"], 0, 0, [],
        round_scene_block(
            work.scene, pr["url"],
            round if ci_failure else work.scene.parsed.review_round,
            base_advance_round=(
                work.scene.parsed.base_advance_round
                if ci_failure else min(
                    next_base_advance_round, MAX_BASE_ADVANCE_ROUNDS,
                )
            ),
            verdict_head_unknown_round=0,
        ),
        messages=gate_messages, repo=source_repo,
        heading=(None if ci_failure else language.text(
            bound, "review.base_advance_heading",
            round=next_base_advance_round, pr_number=pr["number"],
        )),
        kind=(COMMENT_KIND_REVIEW_ROUND if ci_failure
              else COMMENT_KIND_FAILURE),
        language_code=bound, status_url=config.status_url,
        issue=number, title=work.title,
    )
    try:
        comment_issue(number, repo=source_repo, body=body)
        failure_report.comment_pr(pr["number"], repo=source_repo, body=body)
    except Exception:
        LOGGER.exception(
            "delivery_ci_evidence_publish_failed pr=%s run_id=%s",
            pr["number"], config.run_id,
        )
    apply_label_patch(
        number, repo=source_repo, event=EVENT_FIX_NEEDED,
        ready_label=work.ready_label,
    )
    if not base_advance_exhausted:
        return
    event(
        "base_advance_rounds_exhausted", level=logging.ERROR, issue=number,
        rounds=next_base_advance_round, terminal="expected_human_decision",
    )
    raise UnrecoverableDeliveryError(
        "base-advance retry loop exhausted after "
        f"{MAX_BASE_ADVANCE_ROUNDS} base advances; the bounded loop "
        "is a human decision, so the AI cannot safely continue this PR"
    )


def _round_merge_phase(work: _Round) -> dict | None:
    """Run the merge gate; the merged PR record, or None when it stops.

    The pass is recorded before the gate, so the gate's own base absorb can
    point the record at the pushed head and defer (Issue #1626). A policy
    blocker is a resumable handoff, a pending check or UNKNOWN mergeability
    writes nothing, an ai-blocked label or an uncarried answer (Issue #2221)
    stops the merge, and a recoverable failure hands over the next session.
    """
    worktree = work.worktree
    config, pr = work.config, work.pr
    number, source_repo = work.number, work.source_repo
    round = work.round
    refrozen = work.refrozen
    if not work.merge_only and not work.merge_only_from_record:
        review_wait.record_reviewed(
            worktree, refrozen["head_oid"], work.reviewed_body_sha256,
        )
    work.publish(action=lambda: work.round_update(
        pr["url"], round, step="checks"))
    try:
        return merge_exec.merge_gate(
            worktree,
            {**refrozen, "_source_repo": source_repo},
            work.base_branch, repo_dir=config.repo_dir,
            issue_number=number, run_id=config.run_id,
            language_code=language.of(config),
        )
    except MergeHandoffRequired as exc:
        # Issue #2333: the wait pauses the merge, not the review.
        work.keep_review_record.append(True)
        handle_merge_handoff(
            number=number, repo=source_repo,
            pr_number=refrozen["number"], head=refrozen["head_oid"],
            preflight=exc.preflight, marker=work.marker,
            language_code=language.of(config), ready_label=work.ready_label,
            status_url=config.status_url, title=work.title,
        )
        return None
    except DeliveryDeferred as exc:
        # An intermediate state, not a failure: the next tick re-reads it.
        event("review_merge_deferred", pr=refrozen["number"], round=round,
              reason=str(exc))
        work.keep_review_record.append(True)
        _wait_for_checks(work, exc.head)
        return None
    except answer_domain.AnswerSupersedesVerdict as exc:
        answer_domain.stop_for_fix_round(
            number, repo=source_repo, pr_number=refrozen["number"],
            reason=str(exc), marker=work.marker,
            language_code=language.of(config), ready_label=work.ready_label,
        )
        return None
    except MergeBlockedByIssueLabel as exc:
        # Issue #1504: the gate posted its skip comment; the PR stays open.
        event(
            "review_merge_skipped_issue_blocked",
            pr=refrozen["number"], round=round, reason=str(exc),
        )
        return None
    except RecoverableMergeGateError as exc:
        absorb_abandoned = False
        if work.absorb_required:
            try:
                absorb_abandoned = not is_ancestor(
                    f"origin/{work.base_branch}", refrozen["head_oid"],
                    cwd=worktree,
                )
            except subprocess.CalledProcessError:
                absorb_abandoned = False
        if absorb_abandoned:
            event(
                "review_absorb_abandoned", level=logging.ERROR,
                pr=pr["number"], round=round,
                head=refrozen["head_oid"], base_branch=work.base_branch,
            )
        _round_gate_failure_phase(
            work, str(exc), ci_failure=False, absorb_abandoned=absorb_abandoned,
        )
        return None
    except GateCIFailure as exc:  # Issue #906: the TYPE decides, not text
        _round_gate_failure_phase(work, str(exc), ci_failure=True)
        return None


def _round_closeout_phase(work: _Round, merged: dict) -> None:
    """Close a landed merge: record, labels, receipt, checkout sync.

    Issue #1802: the gate's confirmation wins; a success confirms the merge
    itself. The counts degrade to unknown instead of failing a landed merge
    (Issue #833), the labels land before the deployment checkout is touched
    (a checkout that cannot fast-forward is runner ops), a landed-but-
    unmerged PR closes its Issue (Issue #1801), and the sync is skipped for
    a locked engine channel or a split layout (Issue #535).
    """
    config = work.config
    number, source_repo = work.number, work.source_repo
    round = work.round
    confirmed = merged.get("confirmation") or merge_exec.confirm_merged(
        work.worktree, merged, work.base_branch, repo_dir=config.repo_dir,
    )
    external_commits, pr_commits = merge_exec.merge_commit_metrics(
        work.worktree, confirmed["merge_commit"],
        read_pushed_head(work.worktree), read_pushed_base(work.worktree),
        merge_method=merged.get("merge_method", "--merge"),
    )
    work.publish(
        action=lambda: work.publisher.milestone(
            f"merged: {merged['url']} "
            f"(merge_commit={confirmed['merge_commit']} "
            f"review_rounds={round} "
            f"external_commits={external_commits} "
            f"commits={pr_commits})"
        ),
    )
    work.publish(action=lambda: work.round_update(
        merged["url"], round, step="merge", review=work.review_summary,
        outcome=language.text(
            language.of(config), "review.delivered_outcome",
            pr_url=merged["url"],
            merge_commit=confirmed["merge_commit"], round=round,
        ),
    ))
    apply_label_patch(
        number, repo=source_repo, event=EVENT_MERGED,
        ready_label=work.ready_label,
    )
    base_ci_red.post_merged(
        number, source_repo, merged_pr_comment_body(
            config.run_id, merged["url"], confirmed["merge_commit"],
            round, external_commits, pr_commits, work.base_branch,
            work.review_summary,
            language_code=language.of(config), status_url=config.status_url,
            issue=number, title=work.title,
        ),
        language_code=language.of(config))
    if confirmed["state"] != "MERGED":  # Issue #1801: nothing else closes it
        run_state.close_issue_after_landed_merge(
            number, repo=source_repo,
            merge_commit=confirmed["merge_commit"])
    try:
        if (
            # Path(".") is the placeholder on hand-built partial configs;
            # only load_config's resolved path is a split deployment.
            config.deploy_home != Path(".")
            and config.repo_dir != config.deploy_home
        ):
            event(
                "base_checkout_sync_skipped", repo_dir=config.repo_dir,
                base_branch=work.base_branch,
                reason="repo_dir_is_not_deploy_home",
            )
        elif (
            config.engine_source_track is not None
            and config.deploy_home is not None
            and config.repo_dir == config.deploy_home
            and config.engine_source_track != "main"
        ):
            # Fast-forwarding a locked engine checkout would break the
            # lock; the next tick's ExecStartPre engine sync owns it.
            event(
                "base_checkout_sync_skipped", repo_dir=config.repo_dir,
                engine_source_track=config.engine_source_track,
                base_branch=work.base_branch,
            )
        else:
            merge_exec.sync_base_checkout(
                config.repo_dir, work.base_branch,
            )
    except RuntimeError:
        LOGGER.exception(
            "base_checkout_sync_failed after merge pr=%s repo_dir=%s; "
            "the delivery already landed on origin/%s",
            merged["url"], config.repo_dir, work.base_branch,
        )


def _review_and_merge_round(worktree: Path, branch: str, base_branch: str,
                            config: config_domain.RunnerConfig, source_repo: str,
                            number: int, title: str, priority: str,
                            *, scene: run_state.ResumeScene,
                            report: RoundReport,
                            previous_comments: list[dict] | None = None,
                            merge_only: bool = False,
                            checks: list | None = None,
                            review_record: tuple[str, str] | None = None,
                            issue_body_sha256: str | None = None,
                            keep_review_record: list[bool]) -> bool:
    """Run one independent review round; merge when the verdict is clean.

    The delivery step calls this while the PR is open and the Issue awaits
    review (ai-pr-opened) or the next review session (ai-fix-needed). The
    phases run in one fixed order, each owning one decision: the preflight
    (budget, PR freeze, absorb arm, push adoption), the verdict and its
    decision, the verdict/head binding, the external-takeover stop, the
    merge gate with its handoffs (or the gate-failure handoff), and the
    merged closeout. True only when the PR merged; every other stop returns
    False, and a failure raises the exception type its phase documents.
    """
    work = _Round(
        worktree=worktree, branch=branch, base_branch=base_branch,
        config=config, source_repo=source_repo, number=number, title=title,
        priority=priority, scene=scene, report=report,
        previous_comments=previous_comments,
        merge_only=merge_only, checks=checks, review_record=review_record,
        issue_body_sha256=issue_body_sha256,
        keep_review_record=keep_review_record,
    )
    if _round_preflight_phase(work):
        return False
    if _round_verdict_phase(work):
        return False
    if _round_refreeze_phase(work):
        return False
    if _round_external_phase(work):
        return False
    merged = _round_merge_phase(work)
    if merged is None:
        return False
    _round_closeout_phase(work, merged)
    return True


def _run_review_round(
    pr_url: str, issue: dict, config: config_domain.RunnerConfig, source_repo: str,
    *, checks: list | None = None,
) -> bool | None:
    """Run ONE review round of an open-PR delivery.

    The delivery step's round body: read the delivery labels ONCE per
    round, repair a stale `ai-in-progress` / `ai-fix-needed` into
    `ai-pr-opened`, gate on the resumable opened-PR states, then recover
    the trusted scene, validate the frozen base, derive the
    worktree/branch, run the independent review and classify any failure.

    Returns True when this round merged the PR (terminal success);
    False when the delivery stays open for a LATER TICK (`ai-fix-needed`
    after findings or a failed gate, a deferred merge — the label
    transition happens inside the review itself, a defer writes none — or
    a label repair a GitHub temporary error interrupted, Issue #2426);
    and None when a terminal state was already handled and the caller
    must release the slot and return: an unrecoverable precondition
    (`ai-blocked`), a recoverable failure's full `ai-fix-needed` scene
    (the next tick resumes the same run, branch, worktree and PR), a
    failed `ai-in-progress` label repair, or an open PR without a
    resumable delivery label (both `ai-blocked`).
    """
    number = int(issue["number"])
    title = issue["title"]
    run_id = current_run_id()
    marker = run_marker(run_id) if run_id else ""
    priority = issue_priority(issue)
    ready_label = delivery_labels.queue_label(config.dispatch_label)

    def block_label_inconsistency(reason: str) -> None:
        event(
            "delivery_label_inconsistent", level=logging.ERROR,
            issue=number, pr=pr_url, reason=reason,
        )
        body = language.text(
            language.of(config), "review.label_repair_failed",
            pr_url=pr_url, reason=reason,
        )
        if marker:
            body = f"{marker}\n{body}"
        # The blocked scene carries the readable summary before the
        # implementation diagnostics (Issue #1826).
        body = user_summary.append_summary(
            body, status_url=config.status_url, issue=number, title=title,
            language_code=language.of(config),
        )
        post_blocked_comment(
            number, repo=source_repo, body=body,
            language_code=language.of(config), ready_label=ready_label,
        )

    labels = issue_labels(number, source_repo)
    stale = [l for l in (delivery_labels.IN_PROGRESS_LABEL,
                         delivery_labels.FIX_NEEDED_LABEL) if l in labels]
    if (stale and not needs_human_intervention(labels)
            and delivery_labels.MERGED_LABEL not in labels):
        try:
            # ONE whole-set replacement, and its result — the Issue's real
            # labels (Issue #2426) — replaces this round's guess.
            labels = apply_label_patch(
                number, repo=source_repo, event=EVENT_PR_OPENED,
                ready_label=ready_label,
            ) or labels
        except Exception as exc:
            # A GitHub temporary error interrupted the repair. The write is
            # all-or-nothing, so the Issue still holds the labels this round
            # read: it waits for GitHub under the same #2202 rating that
            # keeps a transient failure unblocked, and the next tick repairs
            # it (Issue #2426).
            if classify(failure_detail(exc), error=exc).reason_code == (
                    "github_transient"):
                event("delivery_label_repair_failed", level=logging.WARNING,
                      issue=number, pr=pr_url, reason=str(exc))
                return False
            LOGGER.exception(
                "issue=%s delivery_label_repair_failed pr=%s", number, pr_url,
            )
            block_label_inconsistency(str(exc))
            return None
        event(
            "delivery_label_repaired", issue=number, pr=pr_url,
            **{"from": ",".join(stale), "to": delivery_labels.PR_OPENED_LABEL},
        )
    if not (is_resumable(labels)
            and not needs_human_intervention(labels)
            and delivery_labels.MERGED_LABEL not in labels):
        block_label_inconsistency(
            "open PR has no resumable delivery label",
        )
        return None
    # The human acceptance gate, checked BEFORE the scene, the worktree or
    # any review session: with the gate on, no `ai-human-review` label and
    # a non-empty column 2, the wait clears the in-flight and queue labels
    # (the opened-PR anchor stays, so the resume scan keeps finding it) and
    # a tick costs no review round. An empty column 2 falls through, and so
    # does a missing worktree (its recovery stays).
    if config.human_review_gate and delivery_labels.HUMAN_REVIEW_LABEL not in labels:
        gate_worktree = worktree_path(
            config.repo_dir, source_repo, number, run_id,
        )
        # Issue #2336: the PR-open checklist write is a bypass, so a
        # transient failure would leave this wait asking a person to confirm
        # an artifact the Issue never received. The same writer reconciles
        # it here: once, only when a complete read shows it absent (#2338).
        if gate_worktree.is_dir() and run_id and (
            merge_exec.publish_human_review_checklist(
                gate_worktree, config, run_id=run_id, pr_url=pr_url,
                repo=source_repo, issue=number, title=title,
                test_status=test_status(checks),
            )
        ):
            # The wait writes ONLY when it changes a label (Issue
            # #2309): a stale in-flight or queue label is cleared and
            # nothing is added, so a steady waiting tick writes no label.
            if delivery_labels.IN_PROGRESS_LABEL in labels or ready_label in labels:
                apply_label_patch(
                    number, repo=source_repo,
                    event=EVENT_HUMAN_REVIEW_WAITING,
                    ready_label=ready_label,
                )
            event(
                "human_review_waiting", issue=number, pr=pr_url,
            )
            return None
    # The PR is in an opened-PR review state: run the
    # independent review of the frozen PR on the same run
    # `ai-pr-opened` awaits review; `ai-fix-needed`
    # awaits the next review session after a finding or a base
    # conflict (the review session fixes findings in
    # the same session, so both states run the same review). A
    # clean verdict re-freezes the head, merges and returns
    # True (terminal); unfixed findings or a behind/conflict
    # gate label the Issue `ai-fix-needed` and the next
    # iteration re-runs the same independent review. A review
    # that cannot run is classified: a RECOVERABLE
    # failure (Pi execution failure, model wait, runner
    # exception, missing/malformed verdict, missing worktree,
    # unpushed local commit) keeps the Issue in the automatic
    # fix loop — `ai-fix-needed` with the full scene (run_id,
    # PR, branch, worktree, session, phase, last activity,
    # concrete error) on Issue AND PR, and the next timer
    # resumes the same run, branch, worktree and PR. Only an
    # explicit `UnrecoverableDeliveryError` (an external
    # precondition the AI cannot safely judge or fix: an
    # unrecoverable scene, exhausted rounds) is terminal: the Issue is
    # marked
    # `ai-blocked` ALONE (the opened-PR state label,
    # `ai-pr-opened` or `ai-fix-needed`, is removed) with the reason.
    worktree = branch = scene = None
    # Round-scoped values the failure report needs from INSIDE the round
    # (not part of the recovered scene, Issue #2053).
    report = RoundReport()
    try:
        try:
            comments = issue_comments(number, repo=source_repo)
            scene = run_state.resume_scene(comments, repo=source_repo)
        except ValueError as scene_exc:
            # Without the trusted scene the runner
            # cannot derive run_id, branch, worktree or PR and
            # cannot start a review session — an external
            # precondition the AI cannot fix by itself (the
            # same terminal state as the scan-time
            # `block_scene_failure`), so the handler below
            # marks the Issue ai-blocked with the explicit
            # reason.
            # The reason names the condition and the ONE missing
            # precondition; the resume step itself lives only in the
            # catalog (Issue #1724: a second copy here once offered the
            # reader a non-working alternative).
            raise UnrecoverableDeliveryError(
                f"the resume scene is unrecoverable "
                f"({scene_exc}); the runner cannot derive "
                "run_id, branch, worktree or PR without the "
                "trusted 'Orbi opened PR' comment, so "
                "it cannot start a review session; a human "
                "must restore the trusted 'Orbi opened PR' "
                "scene comment"
            ) from scene_exc
        worktree = worktree_path(
            config.repo_dir, source_repo, number,
            scene.parsed.run_id,
        )
        # The worktree is derived from the
        # configured repo_dir, source repo, Issue number and run id
        # (never read from a comment). A missing directory is a
        # RECOVERABLE failure: the branch still exists on the
        # remote and the worktree can be recreated (git worktree
        # add) on the next resume, so the handler below keeps the
        # Issue in the automatic fix loop (ai-fix-needed) with the
        # PR and branch preserved.
        if not worktree.is_dir():
            # The failure comment must carry the full scene
            # including the branch: the stable
            # derivation is the best available guess when the
            # worktree is gone.
            branch = task_branch(
                source_repo, number, scene.parsed.run_id,
            )
            raise RuntimeError(f"worktree missing: {worktree}")
        # The delivery branch is a local git fact of the derived
        # worktree — the stable naming for the Runner's own
        # deliveries, the contributor's head branch for an
        # external takeover. Deriving it from the
        # worktree keeps the whole review/merge loop
        # branch-identity agnostic while the worktree path itself
        # stays comment-independent.
        branch = run_command(
            ["git", "branch", "--show-current"], cwd=worktree,
        ) or task_branch(source_repo, number, scene.parsed.run_id)
        # A base branch the repository moved on from is followed, not
        # decided (Issue #2465): the PR moves to the configured base and
        # that base is brought into its branch BEFORE the round freezes the
        # PR, whose base validation then sees the configured base.
        base_branch_change.adopt_configured_base(
            worktree, branch=branch, source_repo=source_repo,
            frozen=scene.parsed, configured_base_branch=config.base_branch,
            repo_dir=config.repo_dir,
        )
        review_config = replace(
            config,
            base_sha=scene.parsed.base_sha,
            run_id=scene.parsed.run_id,
        )
        review_kwargs = {}
        if scene.parsed.review_round > 0:
            review_kwargs["previous_comments"] = comments
        if delivery_labels.AWAITING_MERGE_LABEL in labels:
            # #2333/#1216: the label asks for a merge retry, not a session.
            review_kwargs["merge_only"] = True
        if not scene.parsed.external:
            # Issue #1626: a recorded pass on this head and body lets this
            # round merge without a session; #2333's policy clearance reads
            # the SAME record, so an edited body re-reviews.
            review_record = review_wait.read_reviewed(worktree)
            if review_record is not None:
                review_kwargs["review_record"] = review_record
                review_kwargs["issue_body_sha256"] = (
                    pi_session.rendered_issue_body_sha256(
                        config.prompt_review, issue.get("body") or "",
                    )
                )
        merged = review_and_merge_if_clean(
            worktree, branch, config.base_branch,
            review_config, source_repo, number,
            title=title, priority=priority, scene=scene, report=report,
            checks=checks,
            **review_kwargs,
        )
    except gh_rate_limit.GitHubRateLimited:
        # Issue #2482: end the tick silently; a recorded pass still merges.
        return None
    except Exception as exc:
        detail = failure_detail(exc)
        if isinstance(exc, (ReviewRoundsExhausted, HumanDecisionRequired)):
            # These are intentional human decision points, not Runner
            # bugs. Keep structured evidence without a traceback.
            event(
                "review_human_decision_required"
                if isinstance(exc, HumanDecisionRequired)
                else "review_rounds_exhausted_expected_terminal",
                level=logging.ERROR, issue=number, pr=pr_url,
                reason=detail,
            )
        else:
            # Real delivery failures retain traceback evidence for
            # health monitoring and diagnosis.
            LOGGER.exception(
                "issue=%s delivery_review_failed pr=%s", number, pr_url,
            )
        # The blocked comment says why and how to resume (Issue #1701).
        language_code = language.of(config)
        text = functools.partial(language.text, language_code, pr_url=pr_url)
        action = ""
        if isinstance(exc, ReviewRoundsExhausted):
            reason, action = (text("review.blocked_rounds_reason"),
                              text("review.blocked_rounds_action"))
        elif isinstance(exc, HumanDecisionRequired):
            reason = question.stop_reason(exc.question, text("review.blocked_human_reason"))
            if exc.action:
                fix = exc.action.strip().rstrip(".。;")
                action = text("review.blocked_human_action", fix=fix)
        else:
            reason = text("review.blocked_failed_reason", detail=detail)
        if not action and failure_report.is_unrecoverable_failure(exc):
            action = failure_report.blocked_action(exc, text)
        # The shared classified reporter: recoverable ->
        # `ai-fix-needed` with the full scene on Issue AND PR,
        # unrecoverable -> `ai-blocked` ALONE. No wrapper: a reporting
        # failure here fails the tick fast (the slot is released by
        # `main`'s `finally`), exactly like any other Runner bug.
        failure_report.report_delivery_failure(
            exc, issue=issue, source_repo=source_repo,
            run_id=run_id, pr_url=pr_url,
            worktree=worktree, branch=branch, role=ROLE_REVIEW,
            language_code=language_code, ready_label=ready_label,
            status_url=config.status_url, milestone=config.active_milestone,
            action=action,
            reason=reason,
            diagnosis=detail, evidence=True,
            review_round=report.review_round,
            review_scene_block=failure_scene_block(scene, pr_url, report),
        )
        return None
    if merged:
        event(
            "delivery_auto_merged", issue=number, pr=pr_url,
        )
        return True
    return False
