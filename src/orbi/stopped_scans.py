"""The scans that read a STOPPED ticket's comments (Issues #1927, #2221).

A ticket outside every delivery label is read by no claim scan: the
clarification gate leaves a ticket `ai-needs-detail`, and the three
delivery stops leave it `ai-blocked`, `ai-pr-opened` or `ai-fix-needed`.
One tick runs these scans once per repository, as a bypass (a per-ticket
failure is logged by the caller and never fails the tick), and each label
names the commands read on it: the registered `/orbi` commands on the
clarification stop, and the record command `answer` on the delivery stops.

Why the answer scan is here rather than in each caller: the same ticket
carries the same answer comment through all three delivery stops, and the
LABEL it carries at that moment IS the stage the answer is read at
(`answer.decide`) — so the stage can never be a guess a caller made.
"""
from __future__ import annotations

from orbi import blocked_scan, ticket_command, ticket_command_registry
from orbi.answer import ANSWER_COMMAND
from orbi import delivery_labels

# The delivery stops whose comments carry an answer (Issue #2221).
def answer_labels() -> tuple[str, ...]:
    """The stop labels whose comments carry an answer (Issue #2221)."""
    return (
        delivery_labels.BLOCKED_LABEL, delivery_labels.PR_OPENED_LABEL,
        delivery_labels.FIX_NEEDED_LABEL,
    )


def run(
    repo: str, *, language_code: str, dispatch_label: str | None = None,
    limit: int = 200,
    comment_cache: dict[int, list[dict]] | None = None,
    skip_issues: set[int] | None = None,
) -> None:
    """Run every stopped-ticket scan for one repository."""
    dispatch_label = delivery_labels.queue_label(dispatch_label)
    ticket_command.process_labeled_commands(
        repo, delivery_labels.NEEDS_DETAIL_LABEL,
        commands=ticket_command_registry.ticket_commands(),
        dispatch_label=dispatch_label, language_code=language_code,
        limit=limit,
    )
    for label in answer_labels():
        if label != delivery_labels.BLOCKED_LABEL:
            ticket_command.process_labeled_commands(
                repo, label, commands=(ANSWER_COMMAND,),
                answer_stage=label, dispatch_label=dispatch_label,
                language_code=language_code, limit=limit,
                comment_cache=comment_cache, skip_issues=skip_issues,
            )
            continue
        # `ai-blocked` is the tick's ONE read (Issue #2218): the permission
        # and base-branch-red scans already read this label and every
        # blocked Issue's comments, so the answer scan walks that same state
        # instead of listing the label and reading the comments again.
        reads = blocked_scan.blocked_reads(
            repo, dispatch_label=dispatch_label,
        )
        for issue in reads.blocked_issues():
            ticket_command.execute_command(
                repo, int(issue["number"]), ANSWER_COMMAND,
                comments=reads.comments(int(issue["number"])),
                answer_stage=label, dispatch_label=dispatch_label,
                language_code=language_code,
            )

