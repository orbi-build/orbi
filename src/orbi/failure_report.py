"""The delivery failure report: classification, label, body, comment.

Every failure the Runner reports goes through `report_delivery_failure`
here: classify the exception (`_classify_failure`,
`is_unrecoverable_failure`), transition the label (`ai-blocked` alone for
an external precondition, `ai-fix-needed` for everything recoverable),
assemble the body (fixed phrase + run scene + bounded evidence), comment
the Issue and, on the recoverable branch, the PR, then publish the
milestone and the terminal progress scene as a pure bypass.

A verbatim extraction out of `orbi.runner` (Issue #1260, Constitution
Article 3.2: an extraction never changes behaviour), so it imports
nothing from `orbi.runner` back (Article 3.3) and the runner reaches it
as `failure_report.<name>`. The bounded evidence rendering moved one
level further into `orbi.failure_evidence` (Issue #2202, Article 3.5)
and is re-exported here for its existing callers. `comment_pr` moved here
too: the frozen `orbi.github` size ceiling (github.py at 1146 lines
against 1162) forbids the +58 lines the preferred home would need. The
review-round accounting (`current_review_round`) lives in the
`review_rounds` sibling, which this module imports and re-exports for its
existing callers.
"""
from __future__ import annotations

import functools
import logging
from pathlib import Path

from orbi import (
    base_ci_fix, base_ci_red, failure, failure_evidence, language,
    provider_balance, question, requeue, scene, user_summary,
)
from orbi.blocked_comment import post_blocked_comment
from orbi.comment_kind import (
    COMMENT_KIND_FAILURE,
    comment_kind_marker,
)
from orbi.comment_rest_id import rest_comment_id
from orbi.comment_trust import latest_run_marker, trusted_comments
from orbi.delivery_labels import EVENT_FIX_NEEDED
from orbi import delivery_labels
from orbi import failure_stop
from orbi.failure import (
    failure_comment_body, failure_detail, failure_summary,
    redact_local_paths, terminal_action,
)
# The bounded evidence rendering moved to its own module (Article 3.5,
# Issue #2202). It is re-exported here for the existing callers and
# tests that reach it as `failure_report.<name>`.
from orbi.failure_evidence import (
    FAILURE_COMMENT_MAX_CHARS, SESSION_SUMMARY_LIMIT, _failure_evidence,
    _latest_session_file, _session_summary, _tail_text,
)
# The failure fingerprint lives in its own leaf (Issue #2663): the health
# check reads the claim domain now, so importing `runner_health` here closed
# an import cycle (claim -> ... -> failure_report -> runner_health -> claim).
from orbi.failure_fingerprint import failure_fingerprint
from orbi.comment_write import comment_issue, update_issue_comment
from orbi.github import (
    pr_number, apply_label_patch, issue_comments,
    issue_priority, pr_comments, run_gh_write_command,
)
from orbi.issue_images import Unreadable
from orbi.journal import LOGGER, event, issue_context, run_command
from orbi.pi_activity import activity_snapshot
from orbi.pi_process import RateLimitExhaustedError
from orbi.pr_head_sync import DeliveryBranchChangedError
from orbi.progress import (
    FAILURE_MARKER_PATTERN, RUN_MARKER_PATTERN, ProgressPublisher,
    bump_failure_repeat, failure_marker, failure_repeat_count,
    finish_progress_body, format_status_comment, run_marker, safe_publish,
)
from orbi.review_rounds import current_review_round, review_rounds_so_far


class UnrecoverableDeliveryError(RuntimeError):
    """A delivery failure that is an EXTERNAL precondition the AI cannot
    safely judge or fix.

    `ai-blocked` is not the result of "one run failed": it is the
    terminal state the Runner reaches only after reading the full task
    context (code, logs, existing artifacts) and deciding that it cannot
    safely continue. The message carries the explicit reason why
    automatic recovery is impossible (missing external resource/permission/
    credential, a human decision, or a bounded loop the AI may not exceed);
    the failure comment renders it so a human sees exactly what to do.
    Every other delivery failure is recoverable and stays in the automatic
    fix loop (`ai-fix-needed`, the next timer resumes the same run, branch,
    worktree and PR).
    """


class PreExistingCIFailure(UnrecoverableDeliveryError):
    """A failed delivery check is already failing on the PR's base.

    No review round can change a failure the PR did not introduce, so the
    record is decided HERE (Issue #1825): `base_ci_red`/`checks` carry
    what the comment and `/orbi fix-base` read. `reviewed` says whether
    a review `pass` preceded the stop (the merge gate) or the review tick
    stopped BEFORE its session (Issue #2442), so the comment never claims a
    review that did not run.
    """

    def __init__(self, message: str, *,
                 record: "base_ci_red.BaseCIRed | None" = None,
                 checks: "list[base_ci_red.FailingCheck] | None" = None,
                 reviewed: bool = True):
        super().__init__(message)
        self.base_ci_red = record
        self.checks = list(checks or [])
        self.reviewed = reviewed
        self.failure_record = failure.Failure(
            "base_ci_red", *failure.DISPOSITIONS["base_ci_red"],
        )


class GateCIFailure(RuntimeError):
    """A failed CI check on the reviewed PR head itself.

    Unlike `PreExistingCIFailure` this is recoverable: the review/fix
    loop repairs the head until the check passes or the round budget
    exhausts. Routing to that recoverable path is by THIS type, never by
    matching text inside the message — rewording the message must not
    change control flow (the rule at `RecoverableMergeGateError`).
    """


class ReviewRoundsExhausted(UnrecoverableDeliveryError):
    """Expected terminal stop after the bounded review/fix budget.

    This remains an exception internally so the existing delivery cleanup
    path performs the terminal label/comment transition, but it is not a
    Runner failure and must not be logged with a traceback.
    """


class HumanDecisionRequired(UnrecoverableDeliveryError):
    """The reviewer found a decision that only a maintainer can make.

    'question' is the stop's structured question when the reviewer wrote a
    readable one (Issue #2220): it rides the stop report, which renders it,
    and — when its class is not 'authority' and one option is recommended —
    answers it once instead of blocking.
    """

    def __init__(self, message: str, *, action: str,
                 question=None) -> None:
        super().__init__(message)
        self.action = action
        self.question = question


def is_unrecoverable_failure(exc: BaseException) -> bool:
    """Classify one delivery failure.

    True for an explicit `UnrecoverableDeliveryError` (an external
    precondition the AI cannot safely judge or fix) and for the #698
    provider-quota exhaustion (`RateLimitExhaustedError`): the backoff
    budget of the delivery attempt is spent on an external condition,
    and a recoverable classification would resume the open-PR review
    with the persisted counter already at the limit — one 429 exit per
    tick, forever, the unbounded loop the issue bans. So does an
    unreadable attachment (`issue_images.Unreadable`, Issue #2364): the
    same file cannot become readable by itself, so a retry only repeats
    the stop. Every other
    failure — Pi execution failure (pi exit, upstream dead, idle
    recovery), timeout, runner exception, missing/malformed verdict,
    missing worktree, unpushed local commit, gate failure — is
    recoverable: the Issue goes to `ai-fix-needed` and the next timer
    resumes the same run, branch, worktree and PR. A single failure
    must never permanently stop an Issue.
    """
    return isinstance(exc, (
        UnrecoverableDeliveryError, RateLimitExhaustedError, Unreadable,
    ))


# The delivery exception hierarchy is OURS; the closed code set and its
# markers live in `orbi.failure` (Issue #1229 keeps this module small).
def _classify_failure(exc: BaseException, *, outcome: str) -> failure.Failure:
    """Map one delivery exception to the machine-readable failure record."""
    carried = getattr(exc, "failure_record", None)
    if isinstance(carried, failure.Failure):  # decided at the source (#1756)
        return carried.with_outcome(outcome)
    return failure.classify(
        failure_detail(exc),
        provider_quota=isinstance(exc, RateLimitExhaustedError),
        review_budget=isinstance(exc, ReviewRoundsExhausted),
        human_decision=isinstance(exc, HumanDecisionRequired),
        unrecoverable=isinstance(exc, UnrecoverableDeliveryError),
        error=exc,
        outcome=outcome,
    )


def comment_pr(number: int, *, repo: str, body: str) -> None:
    """Comment on a PR in the configured source repository.

    The same `format_status_comment` rendering as `comment_issue`: the
    PR-side copy of a round / finding / blocked comment carries the run
    marker and the runner fingerprint like its Issue twin.
    """
    rendered = format_status_comment(body)
    run_gh_write_command(
        ["gh", "pr", "comment", str(number), "--repo", repo,
         "--body", rendered],
        command_runner=run_command,
        already_applied=lambda: any(
            comment.get("body") == rendered
            for comment in pr_comments(number, repo=repo)
        ),
    )


def _failure_scene(snapshot: dict, *, run_id: str, issue: str, role: str,
                   branch: str, worktree: str, pr_url: str | None = None,
                   language_code: str) -> str:
    """Render run facts as wrapping Markdown, never as a host-path dump.

    The field labels are human prose and follow the run's message
    language. The ONE correlation row closes the fold with the stable
    journal lookup shape (`run= branch= session= phase= last_activity=`),
    built here from the SAME run facts the field rows render — no reader
    re-parses the localized labels, and no second row repeats them
    (Issue #2057).
    """
    def message(key: str, **fields: object) -> str:
        return language.text(language_code, key, **fields)

    def field(name: str, value: object) -> str:
        label = message(f"failure.scene.{name}")
        return f"- {label}: `{redact_local_paths(str(value))}`"

    session_log = (
        message("failure.scene.local_session_log")
        if snapshot.get("session_file")
        else message("failure.scene.unavailable")
    )
    # ONE set of run facts for the field rows AND the correlation row, so
    # a placeholder scene can never disagree with itself (#2057).
    session_id = snapshot.get("session_id") or "-"
    phase = snapshot.get("phase") or "-"
    last_activity = snapshot.get("last_activity") or "-"
    rendered_fields = [
        field("run", run_id), field("issue", issue), field("role", role),
        field("branch", branch),
        field("worktree", message("failure.scene.local_worktree")),
        field("session", session_id),
        field("session_log", session_log),
        field("phase", phase),
        field("last_activity", last_activity),
        field("action", snapshot.get("action") or "-"),
        field("result", snapshot.get("result") or "-"),
    ]
    if pr_url:
        rendered_fields.insert(1, f"- PR: [{pr_url}]({pr_url})")
    rendered = "\n".join(rendered_fields)
    correlation = redact_local_paths(
        f"run={run_id} branch={branch} session={session_id} "
        f"phase={phase} last_activity={last_activity}",
    )
    return rendered + "\n" + message(
        "failure.correlation_row", correlation=correlation,
    )


# The failure-scene snapshot placeholder — the fields a
# failure comment shows when no session file exists yet (the Pi never
# started or the session dir is gone). One constant for every reporter.
_SNAPSHOT_PLACEHOLDER: dict = {
    "session_id": None, "session_file": None,
    "phase": "starting",
    "last_activity": None, "action": None,
    "result": None,
}


def _snapshot_or_placeholder(session_dir: Path, *, number: int) -> dict:
    """Best-effort activity snapshot for a failure scene.

    The watcher state when a session file exists, the placeholder scene
    when none does yet, and the placeholder again — with the read
    failure logged — when the snapshot itself fails: best-effort
    observability, never a second failure.
    """
    try:
        snapshot = activity_snapshot(session_dir)
    except Exception:
        LOGGER.exception("issue=%s activity scene failed", number)
        return dict(_SNAPSHOT_PLACEHOLDER)
    return snapshot if snapshot is not None else dict(_SNAPSHOT_PLACEHOLDER)


# The fixed phrases of the two failure templates: the
# classified blocked branch names WHY automatic recovery is impossible,
# the recoverable branch names the automatic next step.
_BLOCKED_PRECONDITION_PHRASE_KEY = "failure.blocked_precondition"


# The dead-loop limit (Issue #825): the same (run_id, failure
# fingerprint) recurring to this many CONSECUTIVE failures escalates the
# recoverable classification to `ai-blocked` — the premises never
# changed, so the next tick would only repeat the same failure (the
# orbi-cloud#360 scene: 82 identical failures, one slot pinned all day).
FAILURE_STREAK_LIMIT = 3


def _is_line_failure_comment(body: str, run_id: str,
                             fingerprint: str) -> bool:
    """True when one comment is the failure record of this exact
    (run_id, fingerprint) pair — the hidden `orbi:fail` marker plus the
    run marker (Issue #825)."""
    fail = FAILURE_MARKER_PATTERN.search(body)
    return (
        fail is not None
        and fail.group(1) == fingerprint
        and run_id in set(RUN_MARKER_PATTERN.findall(body))
    )


def _reported_failure_comment(comments: list, run_id: str,
                              fingerprint: str, *, repo: str) -> dict | None:
    """The trusted comment already reporting this exact
    (run_id, fingerprint) failure, or None — the #825 dedup key. A pure
    scan over the already-fetched comment list."""
    for comment in trusted_comments(comments, repo=repo):
        body = comment.get("body")
        if isinstance(body, str) and _is_line_failure_comment(
                body, run_id, fingerprint):
            return comment
    return None


def _failure_streak(comments: list, run_id: str,
                    fingerprint: str, *, repo: str) -> int:
    """The number of CONSECUTIVE identical failures at the tail of the
    trusted comment history (Issue #825). A pure scan over the
    already-fetched comment list.

    A matching failure comment adds its repeat count — the dedup keeps
    ONE comment per (run_id, fingerprint) and bumps its counter in
    place, so the counter IS the occurrence count. A DIFFERENT failure
    ends the streak; a scene block (an opened PR, a completed review
    round) ends it too — the delivery line advanced, the premises
    changed. Publisher milestones and human chatter in between are
    skipped: they change no premise."""
    streak = 0
    for comment in reversed(trusted_comments(comments, repo=repo)):
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        if _is_line_failure_comment(body, run_id, fingerprint):
            streak += failure_repeat_count(body)
            continue
        if FAILURE_MARKER_PATTERN.search(body) or scene.carries_scene_block(
                body):
            break
    return streak


def _summary_scene(key: str, *, language_code: str, status_url: str | None,
                   number: int, **fields: object) -> str:
    """One short blocked scene plus the readable summary (Issue #1826)."""
    return user_summary.append_summary(
        language.text(language_code, key, **fields), status_url=status_url,
        issue=number, title=fields.get("title"), language_code=language_code,
    )


def block_scene_failure(issue: dict, error: ValueError, repo: str,
                        comments: list[dict], *,
                        language_code: str, ready_label: str | None = None,
                        status_url: str | None = None) -> None:
    """Mark an opened-PR Issue `ai-blocked` when its scene is malformed.

    The blocked transition is scoped to this one Issue: the
    caller continues the tick, so a malformed scene never crashes the
    whole runner. The failure comment carries the run marker recovered
    from a trusted comment when it is present — the same run id, never a
    new or guessed one. The PR, branch and worktree stay intact. A
    failure of the reporting itself is logged, never raised: the Issue
    then stays in its opened-PR state and the next tick retries the
    block.
    """
    ready_label = delivery_labels.queue_label(ready_label)
    number = int(issue["number"])
    LOGGER.error("issue=%s resume scene is malformed: %s", number, error)
    marker = latest_run_marker(comments, repo=repo)
    try:
        # A scene that cannot be recovered is an external
        # precondition the AI cannot fix by itself (the runner cannot
        # derive run_id, branch, worktree or PR without the trusted
        # scene comment, so it cannot start a review session): the
        # comment states the EXPLICIT reason why automatic recovery is
        # impossible plus the human next step (restore the scene comment,
        # then the ONE shared unblock step of the catalog, Issue #1724).
        post_blocked_comment(
            number, repo=repo,
            body=(
                (f"{marker}\n"
                 f"{comment_kind_marker(COMMENT_KIND_FAILURE)}\n")
                if marker else ""
            ) + _summary_scene(
                "failure.scene_blocked", language_code=language_code,
                status_url=status_url, number=number, error=error,
                title=issue.get("title"),
            ),
            language_code=language_code, ready_label=ready_label,
        )
    except Exception:
        LOGGER.exception("issue=%s failure reporting failed", number)


def block_repo_config_failure(number: int, source_repo: str,
                              error: ValueError, run_id: str, *,
                              language_code: str, ready_label: str | None = None,
                              status_url: str | None = None,
                              ) -> None:
    """Mark an Issue `ai-blocked` when its repo config is invalid (#527).

    The strict repository schema is a fail-fast precondition: a file that
    exists on the default branch but carries an unknown/host-only key, a
    wrong type or invalid TOML blocks the claim with the concrete reason
    and the offending key names. The failure is scoped to this repository
    only (a sibling pool's valid config is unaffected). A failure of the
    reporting itself is logged, never raised, so the tick still ends
    cleanly (`main` releases the slot in its `finally`).
    """
    ready_label = delivery_labels.queue_label(ready_label)
    try:
        post_blocked_comment(
            number, repo=source_repo,
            body=(
                f"{run_marker(run_id)}\n"
                f"{comment_kind_marker(COMMENT_KIND_FAILURE)}\n"
                + _summary_scene(
                    "failure.repo_config_blocked", language_code=language_code,
                    status_url=status_url, number=number, error=error,
                )
            ),
            language_code=language_code, ready_label=ready_label,
        )
    except Exception:
        LOGGER.exception("issue=%s repo_config_failure_report_failed", number)


def _raise_if_preexisting_ci_failure(
        repo: str, failed_names: list[str], base_commit: str | None,
        *, base_branch: str, pr_number: int, reviewed: bool = True) -> None:
    """Raise the fast base-branch-red failure (Issue #1825).

    The CONFIGURED base branch and every failed base check with its run
    link: one source for the comment and the recovery scan. `reviewed` is
    the caller's own fact: the merge gate stops after a review `pass`, the
    review tick's pre-session stop does not (Issue #2442).
    """
    detected = base_ci_red.detect(
        repo, failed_names, base_commit, base_branch=base_branch,
        pr=pr_number)
    if detected is None:
        return
    record, checks = detected
    triage_url = base_ci_red.triage_url(repo, base_branch)
    suffix = f"; triage: {triage_url}" if triage_url else ""
    raise PreExistingCIFailure(
        f"delivery gate: {base_branch} is already red on check "
        f"'{checks[0].name}' — fix {base_branch} first{suffix}",
        record=record, checks=checks, reviewed=reviewed)


def _report_resume_failure(*, number: int, source_repo: str, run_id: str,
                           error: Exception,
                           language_code: str, ready_label: str | None = None,
                           status_url: str | None = None) -> None:
    """Report a failed resume decision through the terminal path.

    The worktree of this issue exists but its run state cannot be
    verified: continuing on a guessed identity risks a
    silent fresh redo on top of unknown work, and a fresh run would
    lose the existing work. The Issue goes `ai-blocked` ALONE (the
    claim label removed) with the exact reason — a human decides (restore
    or remove the worktree, relabel).
    """
    ready_label = delivery_labels.queue_label(ready_label)
    post_blocked_comment(
        number, repo=source_repo,
        body=(
            f"{run_marker(run_id)}\n"
            f"{comment_kind_marker(COMMENT_KIND_FAILURE)}\n"
            + user_summary.append_summary(
                language.text(
                    language_code, "failure.resume_blocked",
                    detail=redact_local_paths(failure_detail(error)),
                    run_id=run_id,
                ),
                status_url=status_url, issue=number,
                language_code=language_code,
            )
        ),
        language_code=language_code, ready_label=ready_label,
    )


def _update_reported_failure(*, number: int, source_repo: str,
                             run_id: str | None, fingerprint: str,
                             reported_failure: dict, body: str) -> bool:
    """Report this occurrence by updating its existing comment (Issue #825).

    Returns whether a NEW comment must be posted. The one comment read
    (Issue #2406) hands each record its numeric REST id — the value the
    PATCH route takes — and the comment permalink carries the same number,
    so no second API request is made.
    """
    comment_rest_id = rest_comment_id(reported_failure)
    if comment_rest_id is None:
        # A malformed or missing URL is data loss in the dedup metadata,
        # not a delivery failure. Preserve the pre-#825 behavior so the
        # current failure is still recorded and the tick continues.
        unavailable_reason = "comment URL has no #issuecomment-<digits> suffix"
        LOGGER.warning(
            "issue=%s failure comment id unavailable: %s",
            number, unavailable_reason,
        )
        event(
            "failure_comment_id_unavailable", level=logging.ERROR,
            issue=number, run_id=run_id, reason=unavailable_reason,
        )
        return True
    # A resolved existing comment owns this occurrence even if its PATCH
    # fails. Preserve the existing update-failure behavior: log the
    # failure without attempting a second ordinary comment.
    try:
        update_issue_comment(
            comment_rest_id, repo=source_repo,
            # Apply the increment to the newly assembled body, not the
            # stale first report. This preserves scene/retry fields added
            # by this attempt while retaining the dedup counter.
            body=bump_failure_repeat(body, fingerprint),
        )
    except Exception:
        LOGGER.exception("issue=%s failure comment update failed", number)
        event(
            "failure_comment_update_failed", level=logging.ERROR,
            issue=number, run_id=run_id,
        )
    else:
        event(
            "failure_comment_deduplicated", issue=number,
            run_id=run_id, fingerprint=fingerprint,
        )
    return False


def blocked_action(exc: BaseException, text) -> str:
    """The blocked review stop's Action sentence.

    An unreadable attachment is repaired by the FILE (upload it again or
    remove it), never by editing the Issue body, so the review comment reuses
    the delivery comment's ONE sentence instead of a review-specific copy of
    it (Issue #2364). Every other failure keeps the review loop's generic
    resume sentence.
    """
    if isinstance(exc, Unreadable):
        return text("failure.terminal_attachment_unavailable")
    return text("review.blocked_generic_action")


def _typed_failure_wording(
    exc: BaseException, *, pr_url: str | None, branch: str | None,
    language_code: str,
) -> tuple[bool, bool, tuple[str, str] | None]:
    """The reader-facing Action/Reason of a typed failure (#1651, #2273).

    Three failures answer the reader themselves instead of with the generic
    wording: the GitHub App Actions-workflow refusal (an authorization only
    a human can grant, so the repair path names the permission), the
    delivery branch changed outside this run (Git answers with a "Note
    about fast-forwards" hint that names neither the cause nor the next
    step) and the model provider's balance refusal (its exit's stderr is the
    provider's `insufficient_balance_error` payload, not a reason a person
    can act on, Issue #2278). Returns
    `(terminal, milestone_shows_the_action, (action, reason))`, or
    `(False, False, None)` for a failure that keeps the generic wording.
    Only the two external authorizations are terminal; the balance stop
    keeps the recovery its exit already had.
    """
    if failure.workflow_permission_refused(failure_detail(exc)):
        return True, True, (
            failure.workflow_permission_action(
                pr_url, language_code=language_code),
            failure.workflow_permission_cause(language_code),
        )
    if isinstance(exc, DeliveryBranchChangedError):
        cause = language.text(
            language_code, "failure.delivery_branch_changed_cause",
            branch=branch or "-",
        )
        return True, False, (
            language.text(
                language_code, "failure.delivery_branch_changed_action",
                cause=cause,
            ),
            cause,
        )
    if provider_balance.is_stop(failure_detail(exc)):
        return False, False, (
            provider_balance.action(language_code),
            provider_balance.cause(language_code),
        )
    return False, False, None


def _stop_headline(record: failure.Failure, language_code: str,
                   outcome: str, red: object) -> str | None:
    """The stop headline the failure comment carries, or None.

    Issue #2351: the terminal progress comment shows the SAME sentence as the
    failure comment, through the ONE wording function of the record. A
    recoverable (`fix_needed`) outcome keeps the progress comment's own
    retry headline, and the base-branch-red scene renders its own body (a
    ready line and its paused scene), so both keep their own text.
    """
    if outcome != "blocked" or red is not None:
        return None
    return failure_stop.stop_wording(record, language_code)[0]


def report_delivery_failure(
    exc: BaseException, *, issue: dict, source_repo: str,
    run_id: str | None, pr_url: str | None, worktree: Path | None,
    branch: str | None, role: str, cause: str | None = None,
    action: str = "", reason: str | None = None,
    diagnosis: str | None = None, evidence: bool = False,
    classify: bool = True,
    blocked_suffix: str = "", review_round: int | None = None,
    review_scene_block: str | None = None,
    finish: bool = True, publisher: ProgressPublisher | None = None,
    language_code: str, ready_label: str | None = None,
    status_url: str | None = None,  # Issue #1826: the fixed project link
    milestone: str | None = None,  # the active Milestone title (#2203)
) -> str:
    """Report one delivery failure through the classified-failure flow.

    The single implementation of the flow previously hand-copied in
    `verify_resumed_pr`, `_run_review_round` and `process_issue`:
    classify the exception, transition the label (`ai-blocked` ALONE
    for an explicit `UnrecoverableDeliveryError`, `ai-fix-needed` for
    every recoverable failure), assemble the failure body (fixed
    phrase + `cause` + run scene + evidence), prefix the run marker, comment
    the Issue (the PR too on the recoverable branch — the terminal blocked
    state is Issue-only), then publish the milestone and the terminal
    progress scene as a pure bypass. The carried failure is named `action`,
    `reason`, and `diagnosis`; the milestone uses the reason, or the action
    for its own #1651 repair path. Returns `"blocked"` or `"fix_needed"`.

    `classify=False` forces the terminal branch (the implement-phase
    handler: every failure reaching it is terminal by design — the
    recoverable Pi failures have their own handler); the body is then
    the plain `Orbi failed:` template and the run scene is
    space-joined to the FIRST body line, where `format_status_comment`
    lifts its fields into the structured-alert field block.
    `blocked_suffix` extends the classified
    blocked body (the resume verification's preserved-PR note).
    `review_round` pins the terminal scene's round (the implement phase has
    none); None reads the round the current PR's review is on — the review
    loop's own value, recovery reset included (Issue #1779) — in the finish
    publish; a read failure is bypass, never a second failure.
    `finish=False` skips the progress scene (no tracked comment yet: the
    milestone alone notifies). `publisher` is the run's LIVE progress
    publisher when the caller holds one: its `finish` then
    PATCHes the tracked comment directly instead of relocating it by
    the run marker. `evidence` appends the bounded
    `_failure_evidence` block after the scene.

    The implement-phase terminal report (`classify=False`) re-queues a
    `github_transient` failure ONCE instead of blocking the Issue
    (`orbi.requeue`, Issue #2202): the Issue gets its dispatch label back
    and one `requeued` comment, and no failure block is written. The second
    occurrence, `provider_quota` and every other reason end terminal exactly
    as before.

    Label and ordinary comment failures retain their existing caller
    semantics: a malformed deduplicated comment URL posts a fresh failure
    comment (`failure_comment_id_unavailable`) and an update failure is
    logged (`failure_comment_update_failed`); neither escapes here.

    The #825 dead-loop guard (classified recoverable failures only): the
    same (run_id, failure fingerprint) recurring to `FAILURE_STREAK_LIMIT`
    consecutive failures escalates to the terminal `ai-blocked` outcome,
    and an identical failure already reported bumps the hidden repeat
    counter of its existing comment (the streak scan reads that counter as
    the occurrence count) instead of posting a second one; the history
    read fails open, never as a second failure of the reporting path.
    """
    ready_label = delivery_labels.queue_label(ready_label)
    number = int(issue["number"])
    title = issue["title"]
    priority = issue_priority(issue)
    # `cause` stays a compatibility input; new callers name the parts.
    if reason is None:
        reason = cause or failure_detail(exc)
    if diagnosis is None:
        diagnosis = cause or failure_detail(exc)
    blocked = not classify or is_unrecoverable_failure(exc)
    # A typed failure carries its own cause and repair; the two external
    # authorizations are terminal (`ai-blocked`) whichever path caught them
    # (Issues #1651, #2273).
    typed_terminal, milestone_shows_action, wording = _typed_failure_wording(
        exc, pr_url=pr_url, branch=branch, language_code=language_code,
    )
    if typed_terminal:
        blocked = True
    if wording is not None:
        action, reason = wording
    # Issue #2220: a stop that carries one structured question shows its
    # one-sentence summary as the visible Reason and — when the class is not
    # 'authority' and one recommended option is executable in place — answers
    # it HERE, once, instead of blocking (the #2202 re-queue's place and
    # rule: a returned outcome means nothing was posted on the blocked path).
    stop_question = getattr(exc, "question", None)
    if blocked and stop_question is not None:
        reason = question.stop_reason(stop_question, reason)
        if run_id:
            taken = question.report_once(
                stop_question, issue=issue, source_repo=source_repo,
                run_id=run_id, language_code=language_code,
                status_url=status_url, pr_url=pr_url,
                ready_label=ready_label,
            )
            if taken is not None:
                return taken
    # The #825 dead-loop guard, recoverable failures only (blocked is
    # already terminal; `classify=False` is the implement handler's
    # terminal template): the same (run_id, failure fingerprint)
    # recurring to `FAILURE_STREAK_LIMIT` consecutive failures is a
    # dead loop, not a transient error — the escalation turns it
    # `ai-blocked`, the human decision point. The history read fails
    # open: the guard must never break the failure report itself.
    fingerprint = failure_fingerprint(exc)
    reported_failure: dict | None = None
    if classify and not blocked and run_id:
        try:
            history = issue_comments(number, repo=source_repo)
        except Exception:
            LOGGER.exception("issue=%s failure history read failed", number)
            event("failure_history_read_failed", issue=number, run_id=run_id)
        else:
            reported_failure = _reported_failure_comment(
                history, run_id, fingerprint, repo=source_repo,
            )
            streak = _failure_streak(history, run_id, fingerprint, repo=source_repo)
            if streak + 1 >= FAILURE_STREAK_LIMIT:
                blocked = True
                # A typed failure already answered the reader (#2278).
                if wording is None:
                    reason += language.text(
                        language_code,
                        "delivery.failure_streak_escalation",
                        count=streak + 1, run_id=run_id,
                        fingerprint=fingerprint,
                    )
                event(
                    "failure_streak_escalated", level=logging.ERROR,
                    issue=number, run_id=run_id, streak=streak + 1,
                    fingerprint=fingerprint,
                )

    # The machine-readable record travels with every failure comment:
    # a status reader parses the block, a human reads the hierarchy.
    # `failure_record` is computed once here so the block and the
    # reader-facing Action / Reason cannot disagree.
    failure_record = _classify_failure(
        exc, outcome="blocked" if blocked else "fix_needed",
    )
    # Issue #2202: before any PR exists, a transient GitHub failure is a
    # condition the engine retries itself (`DISPOSITIONS` rates it
    # `requeue`), so the implement-phase terminal report puts the Issue back
    # in the queue ONCE instead of waiting for a person to relabel it. The
    # re-queue comment is the whole counter: a marker already on the Issue
    # keeps this same failure terminal as before.
    if not classify and run_id:
        requeued = requeue.report_once(
            failure_record, issue=issue, source_repo=source_repo,
            run_id=run_id, reason=reason,
            ready_label=ready_label, language_code=language_code,
            status_url=status_url,
        )
        if requeued is not None:
            return requeued

    def scene_line() -> str | None:
        """The run scene for the body, or None when omitted.

        The classified reporters degrade a failed snapshot read to the
        '-' placeholder (the debug entry still carries worktree and
        branch); the implement-phase first-line scene is
        omitted entirely on a failed read — the structured-alert field
        block then shows only the failure's own fields (the pinned
        #256 isolation).
        """
        if classify:
            snapshot = (
                _snapshot_or_placeholder(worktree / ".pi-session", number=number)
                if worktree is not None else dict(_SNAPSHOT_PLACEHOLDER)
            )
        else:
            if worktree is None:
                return None
            try:
                snapshot = activity_snapshot(worktree / ".pi-session")
            except Exception:
                LOGGER.exception("issue=%s activity scene failed", number)
                return None
            if snapshot is None:
                snapshot = dict(_SNAPSHOT_PLACEHOLDER)
        return _failure_scene(
            snapshot, run_id=run_id or "-",
            issue=issue_context(source_repo, number), role=role,
            branch=branch or "-", worktree=str(worktree), pr_url=pr_url,
            language_code=language_code,
        )

    # Base-branch-red (Issue #1825) owns its body: no evidence segment.
    red = getattr(exc, "base_ci_red", None)
    evidence_detail = "" if red is not None or not evidence else (
        _failure_evidence(worktree, exc, language_code=language_code))
    # The milestone is a short mobile notification: for the workflow
    # refusal it must carry the same cause AND repair path as the
    # detailed comment, so it shows the reader-facing action instead of
    # the bare cause. Computed here, after the #825 guard may have
    # extended `reason`.
    milestone_summary = (
        action if milestone_shows_action and action
        else failure_summary(reason, language_code)
    )
    scene = scene_line() or "- run: `-`"
    if blocked:
        outcome = "blocked"
    else:
        # The recoverable scene is the only one that rewrites labels here:
        # the blocked exit owns its own patch (Issue #1730).
        apply_label_patch(
            number, repo=source_repo, event=EVENT_FIX_NEEDED,
            ready_label=ready_label,
        )
        if review_scene_block is not None:
            scene += f"\n{redact_local_paths(review_scene_block)}"
        outcome = "fix_needed"
    if isinstance(red, base_ci_red.BaseCIRed):
        # Issue #2203: recording the scene opens its fix Issue itself.
        body = base_ci_fix.scene_comment(
            source_repo, issue, red, getattr(exc, "checks", []),
            failure_record=failure_record, language_code=language_code,
            status_url=status_url, milestone=milestone, dispatch_label=ready_label,
            reviewed=getattr(exc, "reviewed", True),
        )
    else:
        body = failure_comment_body(
            outcome="blocked" if blocked else "fix_needed",
            action=action, reason=reason, diagnosis=diagnosis, scene=scene,
            evidence=evidence_detail, pr_url=pr_url,
            issue=issue_context(source_repo, number), run_id=run_id or "-",
            failure_record=failure_record, language_code=language_code,
            issue_number=number, issue_title=title, status_url=status_url,
        )
    if blocked and classify:
        body = body.replace(
            "</details>",
            f"\n{language.text(language_code, _BLOCKED_PRECONDITION_PHRASE_KEY)}\n</details>",
            1,
        )
    if blocked and blocked_suffix:
        body = body.replace(
            "</details>",
            f"\n{blocked_suffix.lstrip('; ')}\n</details>", 1,
        )
    # An oversized comment shrinks ONLY its evidence segments, never its
    # structure: a cut lands inside the last fence, so the closer and the
    # help line render as code in the collapsed block (Issue #1711). The
    # help line the blocked exit appends is inside that budget too (#1730).
    help_suffix = (
        f"\n\n{language.text(language_code, 'help.community')}" if blocked else ""
    )
    body = failure_evidence.fit_to_limit(
        body, worktree, exc, evidence=evidence_detail, tail=help_suffix,
        language_code=language_code,
    )
    if blocked and stop_question is not None:
        # The visible question and its one hidden block close the comment,
        # after the evidence fold and before the blocked exit's help line:
        # a person reads the options, a caller reads the block.
        body = f"{body}\n\n{question.render_stop(stop_question, language_code)}"
    if run_id:
        # The hidden fingerprint marker rides under the run marker on
        # the recoverable path only: a blocked Issue is terminal, so
        # its comment never joins a future streak scan (a human's
        # blocked -> ai-fix-needed recovery starts a fresh streak).
        fail_marker_line = "" if blocked else (
            f"{failure_marker(fingerprint)}\n"
        )
        # A complete diagnostic/action comment: the canonical failure
        # kind follows the run marker so a reader never has to parse the
        # translatable headline (Issue #1659). The short milestone and
        # the live progress echo do NOT carry it.
        body = (
            f"{run_marker(run_id)}\n"
            f"{comment_kind_marker(COMMENT_KIND_FAILURE)}\n"
            f"{fail_marker_line}{body}"
        )
    post_new_comment = True
    if run_id and reported_failure is not None and not blocked:
        post_new_comment = _update_reported_failure(
            number=number, source_repo=source_repo, run_id=run_id,
            fingerprint=fingerprint, reported_failure=reported_failure,
            body=body,
        )
    if post_new_comment and blocked:
        # The blocked exit owns the label patch and the help line (Issue
        # #1730): the label lands first, the comment second.
        post_blocked_comment(
            number, repo=source_repo, body=body,
            language_code=language_code, ready_label=ready_label)
    elif post_new_comment:
        comment_issue(number, repo=source_repo, body=body)
        if pr_url:
            # The recoverable scene is written to the PR too:
            # the next review session and any human watcher see it where
            # the delivery lives. A blocked Issue is terminal — Issue only.
            comment_pr(pr_number(pr_url), repo=source_repo, body=body)
    if run_id:
        # One publisher for the milestone and the terminal scene: the
        # run's LIVE publisher when the caller holds one (its `finish`
        # PATCHes the tracked comment directly, comment id already
        # known), a fresh one otherwise (`finish` then locates-or-
        # creates the tracked comment by the run marker).
        target = (
            publisher if publisher is not None
            else ProgressPublisher(
                number, source_repo, run_id, run_command=run_command,
                language_code=language_code, status_url=status_url,
            )
        )
        publish = functools.partial(
            safe_publish, run_id=run_id, issue=number,
            source_repo=source_repo, role=role,
        )
        if outcome == "blocked":
            publish(action=lambda: target.milestone(
                language.text(
                    language_code, "failure.milestone_blocked",
                    summary=milestone_summary,
                ),
                block=failure.render(failure_record),
            ))
            finish_failure = reason
            next_step = language.text(
                language_code,
                "failure.next_step_blocked_classified" if classify
                else "failure.next_step_blocked_terminal",
            )
            finish_outcome = "blocked"
        else:
            publish(action=lambda: target.milestone(
                language.text(
                    language_code, "failure.milestone_fix_needed",
                    summary=milestone_summary,
                ),
                block=failure.render(failure_record),
            ))
            finish_failure = reason
            next_step = language.text(language_code, "failure.next_step_fix_needed")
            finish_outcome = "fix_needed"
        if finish:
            publish(action=lambda: target.finish(finish_progress_body(
                number=number, title=title, run_id=run_id, role=role,
                branch=branch, worktree=worktree, pr_url=pr_url,
                review_round=(
                    review_round if review_round is not None
                    else current_review_round(
                        issue_comments(number, repo=source_repo),
                        number=number, repo=source_repo)
                ),
                priority=priority, detail=finish_failure,
                next_step=next_step, outcome=finish_outcome,
                source_repo=source_repo, action=action, reason=reason,
                diagnosis=diagnosis, language_code=language_code,
                status_url=status_url, headline=_stop_headline(failure_record, language_code, outcome, red),
            )))
    return outcome
