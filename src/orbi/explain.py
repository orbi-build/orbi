"""`orbi explain <issue>`: whether a fresh claim could take one Issue.

The answer is the claim's own decision: the query-level exclusions and
per-Issue guards come from `orbi.claim_decision`, the active Milestone and
queue label from `effective_config.resolve_repo_context`, and the slot
holder from the same `pilot_slots.slot_states` observation `orbi status`
reads (#2669). Every reason that applies is listed in the documented order.
"""
from __future__ import annotations

import argparse
import sys

from orbi import (
    claim_decision, delivery_history, delivery_labels, effective_config,
    failure, github, json_output, pilot_slots, pi_activity, release,
    resume_decision, status_observe,
)
from orbi import config as config_domain
from orbi import repo_config
from orbi.delivery_labels import label_name_set
from orbi.journal import redact_secrets

EXPLAIN_VERSION = 3  # bumped whenever this document's shape changes.
ISSUE_FIELDS = "number,title,url,state,labels,milestone,blockedBy,body"
READ_TIMEOUT_SECONDS = 30


def _positive_int(text: str) -> int:
    """argparse type for the positional Issue number (argument error if not)."""
    try:
        value = int(text)
    except ValueError:
        value = None
    if value is None or value < 1:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a positive integer"
        )
    return value


def register_cli(subparsers, common) -> None:
    """Register `orbi explain <issue>`."""
    parser = subparsers.add_parser(
        "explain", parents=[common],
        help="say whether a fresh claim could take one Issue and every "
             "reason it cannot",
    )
    parser.add_argument(
        "issue", type=_positive_int,
        help="the Issue number, like `gh issue view 47`",
    )
    parser.add_argument(
        "--repo", default=None,
        help="the Issue's configured source repository (required when "
             "several repositories are configured)",
    )
    json_output.register_json_argument(parser)


def _live_slot_holding(
    config: config_domain.RunnerConfig, repo: str, number: int,
) -> int | None:
    """The slot number holding this Issue, read like #2669 reads slots."""
    if config.slot_dir is None:
        return None
    for slot in pilot_slots.slot_states(
        config.slot_dir, config.max_concurrency,
    ):
        if slot.held and slot.repo == repo and slot.issue == number:
            return slot.index
    return None


def _claim_reasons(
    issue: dict, delivery: status_observe.Delivery, *, repo: str,
    active_milestone: str | None, queue_label: str,
    config: config_domain.RunnerConfig,
) -> list[dict]:
    """Every reason the claim cannot take this Issue, in table order."""
    reasons: list[dict] = []
    labels = label_name_set(issue)
    if delivery.state != "open":
        reasons.append({"code": "closed"})
    if queue_label not in labels:
        not_queued = {"code": "not_queued", "queue": queue_label}
        if delivery_labels.NEEDS_DETAIL_LABEL in labels:
            not_queued["needs_detail"] = delivery_labels.NEEDS_DETAIL_LABEL
        reasons.append(not_queued)
    delivery_label = claim_decision.delivery_label_present(issue)
    if delivery_label is not None:
        reasons.append({"code": "in_delivery", "label": delivery_label})
    issue_milestone = release.release_target_milestone(issue, None)
    if (
        active_milestone
        and issue_milestone != active_milestone
        and not claim_decision.external_takeover_candidate(issue)
    ):
        reasons.append({
            "code": "outside_active_milestone",
            "milestone": issue_milestone,
            "active": active_milestone,
        })
    slot = _live_slot_holding(config, repo, delivery.number)
    if slot is not None:
        reasons.append({"code": "held_by_live_runner", "slot": slot})
    if claim_decision.is_epic(issue):
        reasons.append({"code": "epic_not_claimed"})
    if claim_decision.is_release(issue):
        gate = claim_decision.read_release_milestone(
            issue, repo, active_milestone,
        )
        if gate is not None and gate.incomplete:
            reasons.append({
                "code": "release_milestone_incomplete",
                "milestone": gate.milestone,
                "open_issues": gate.open_issues,
            })
    blockers = github.open_blocker_numbers(issue)
    if blockers:
        reasons.append({"code": "blocked_by", "issues": blockers})
    return reasons


def _policy_invalid(config: config_domain.RunnerConfig, repo: str) -> bool:
    """Whether the repository policy was READ and rejected (Issue #2691).

    A rejected policy file is a delivery answer (`repo_config_invalid` at
    dispatch); a failed read is not one — it fails the whole answer as
    `explain_failed`, the same rule the claim path follows. A path that is
    not a file reads as an absent policy, exactly as the strict reader
    treats it.
    """
    read = repo_config.load_repo_policy_state(config, repo, strict=True)
    if read.state == "invalid":
        return True
    if read.state == "read_failed" and read.strict_raises:
        raise repo_config.RepoConfigError(
            read.reason or "repository policy read failed"
        )
    return False


def explain_issue(
    config: config_domain.RunnerConfig, repo: str, number: int,
) -> dict:
    """Build one Issue's explanation document (the public JSON shape)."""
    issue = github.issue_view(
        number, ISSUE_FIELDS, repo=repo, timeout=READ_TIMEOUT_SECONDS,
    )
    delivery = status_observe.delivery_from_issue(repo, issue)
    labels = label_name_set(issue)
    in_delivery = bool(labels & set(status_observe.ACTIVE_DELIVERY_LABELS))
    claim = None
    resume = None
    if in_delivery:
        policy_invalid = _policy_invalid(config, repo)
        comments = github.issue_comments(number, repo=repo)
        resume = resume_decision.preview_resume(
            config, repo, delivery.number, issue, comments,
            policy_invalid=policy_invalid,
        )
    else:
        active_milestone, queue_label, _policy = (
            effective_config.resolve_repo_context(
                config, repo, config.active_milestone, strict_policy=True,
            )
        )
        reasons = _claim_reasons(
            issue, delivery, repo=repo, active_milestone=active_milestone,
            queue_label=queue_label, config=config,
        )
        claim = {"claimable": not reasons, "reasons": reasons}
        comments = github.issue_comments(number, repo=repo)
    attempts = delivery_history.delivery_attempts(comments, repo=repo)
    return {
        "version": EXPLAIN_VERSION,
        "repo": repo,
        "issue": {
            "number": delivery.number,
            "title": delivery.title,
            "url": delivery.url,
            "state": delivery.state,
            "labels": list(delivery.labels),
        },
        "claim": claim,
        "resume": resume,
        "attempts": attempts,
    }


def _format_value(value: object) -> str:
    return "null" if value is None else str(value)


def _format_reason(reason: dict, indent: str = "  ") -> str:
    code = reason["code"]
    if code == "blocked_by":
        detail = ", ".join(f"#{number}" for number in reason["issues"])
    else:
        detail = " ".join(
            f"{key}={_format_value(value)}"
            for key, value in reason.items()
            if key != "code"
        )
    return f"{indent}{code}: {detail}" if detail else f"{indent}{code}"


def _format_attempt(attempt: dict) -> str:
    line = (
        f"    by={attempt['by']} run={attempt['run_id'] or '-'} "
        f"started={attempt['started_at'] or '-'} "
        f"ended={attempt['ended'] or '-'}"
    )
    if attempt["reason_code"] is not None:
        line += f" reason={attempt['reason_code']}"
    if attempt["pr_url"] is not None:
        line += f" pr={attempt['pr_url']}"
    if attempt["review_rounds"] is not None:
        line += f" review_rounds={attempt['review_rounds']}"
    return line


def render_text(document: dict) -> str:
    """Render the text view from the same explanation document."""
    issue = document["issue"]
    line = (
        f"issue: {document['repo']}#{issue['number']} {issue['title']}"
    )
    if issue["url"]:
        line += f" {issue['url']}"
    line += (
        f" state={issue['state']} labels={','.join(issue['labels'])}"
    )
    lines = [line]
    resume = document.get("resume")
    claim = document.get("claim")
    if resume is not None:
        lines.append(f"  resume: {resume['state']}")
        lines.extend(
            _format_reason(reason, indent="    ")
            for reason in resume["reasons"]
        )
        keep = resume["keep"]
        worktree = "present" if keep["worktree"] else "absent"
        pr_url = keep["pr_url"] if keep["pr_url"] is not None else "-"
        lines.append(f"  keep: worktree={worktree} pr={pr_url}")
    else:
        if claim["claimable"]:
            lines.append("claim: claimable")
        else:
            lines.append("claim: not claimable")
            lines.extend(_format_reason(reason) for reason in claim["reasons"])
    attempts = document.get("attempts") or []
    if attempts:
        lines.append("  attempts:")
        lines.extend(_format_attempt(attempt) for attempt in attempts)
    return "\n".join(lines)


def _safe_reason(exc: BaseException) -> str:
    stderr = getattr(exc, "stderr", None)
    detail = (
        stderr.strip()
        if isinstance(stderr, str) and stderr.strip()
        else failure.failure_detail(exc)
    )
    return (
        pi_activity.sanitize(redact_secrets(detail))
        or exc.__class__.__name__
    )


def command_explain(config, args, parser) -> int:
    """Run `orbi explain <issue>` (argument errors exit before any read)."""
    try:
        scope = status_observe.parse_scope(
            config.source_repos, args.repo, args.issue,
        )
    except status_observe.StatusSelectorError as exc:
        parser.error(str(exc))
    repo = scope.repos[0]
    try:
        document = explain_issue(config, repo, scope.issue)
    except status_observe.READ_ERRORS as exc:
        return json_output.fail(
            "explain", _safe_reason(exc),
            fields={"repo": repo, "issue": scope.issue},
        )
    if args.json:
        json_output.print_document(EXPLAIN_VERSION, document)
    else:
        print(render_text(document))
    return 0
