"""Storage checkout incident: one comment and a safe re-queue (Issue #2759).

A checkout that hit ENOSPC/EDQUOT is an infrastructure condition, never
ticket blame: the Issue returns to the dispatch queue through the one label
transition table (EVENT_REQUEUE) and one incident comment carries the
redacted fatal line plus the recovery instructions. The capacity gate at
the next claim keeps the queue paused until the filesystem is healthy.
"""
from __future__ import annotations

import logging

from orbi import (
    delivery_labels, failure, language, storage_capacity, user_summary,
)
from orbi.comment_kind import COMMENT_KIND_FAILURE, comment_kind_marker
from orbi.comment_write import comment_issue
from orbi.github import apply_label_patch
from orbi.journal import LOGGER, event
from orbi.progress import run_marker

# Re-exported for the implementation dispatch's one import.
from orbi.storage_capacity import StorageExhaustedError, is_storage_exhaustion  # noqa: F401


def _incident_body(*, config, issue: dict, issue_number: int, run_id: str,
                   fatal_line: str) -> str:
    language_code = language.of(config)
    action_code, retry_safe = failure.DISPOSITIONS["storage_exhausted"]
    record = failure.Failure(
        reason_code="storage_exhausted", action_code=action_code,
        retry_safe=retry_safe, outcome="fix_needed",
    )
    lines = [
        run_marker(run_id),
        comment_kind_marker(COMMENT_KIND_FAILURE),
        failure.render(record),
        language.text(language_code, "failure.storage_exhausted_headline"),
        "",
        *user_summary.summary_lines(
            status_url=config.status_url, issue=issue_number,
            title=issue.get("title"), language_code=language_code,
        ),
        "",
        language.text(
            language_code, "failure.storage_exhausted_reason",
            fatal_line=fatal_line,
        ),
        "",
        language.text(language_code, "failure.storage_exhausted_recovery"),
    ]
    return "\n".join(lines)


def handle_storage_failure(attempt, exc: BaseException) -> None:
    """Record a checkout storage failure, re-queue the Issue, never blame it.

    The Issue returns to the dispatch queue through the one transition table
    (EVENT_REQUEUE, ending on the queue label); one incident comment carries
    the redacted fatal line and the recovery instructions. No ai-blocked, no
    fix_ticket. The next claim waits at the capacity gate until the
    filesystem is healthy, then picks the Issue again.
    """
    issue = attempt.issue
    number = int(issue["number"])
    config = attempt.config
    source_repo = attempt.source_repo
    run_id = attempt.run_id
    error = (
        exc if isinstance(exc, StorageExhaustedError)
        else StorageExhaustedError.from_exception(exc)
    )
    fatal_line = failure.redact_local_paths(error.fatal_line)
    event(
        "storage_checkout_failed", level=logging.ERROR,
        issue=number, run_id=run_id, worktree=attempt.worktree,
        reason=fatal_line,
    )
    try:
        apply_label_patch(
            number, repo=source_repo, event=delivery_labels.EVENT_REQUEUE,
            ready_label=attempt.facts.dispatch_label,
        )
    except Exception:
        LOGGER.exception("issue=%s storage requeue label failed", number)
    try:
        body = _incident_body(
            config=config, issue=issue, issue_number=number,
            run_id=run_id, fatal_line=fatal_line,
        )
        comment_issue(number, repo=source_repo, body=body)
    except Exception:
        LOGGER.exception("issue=%s storage incident comment failed", number)
