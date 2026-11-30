"""The engine's comment writes: one core, the transports its callers need.

Every path that posts or edits an Orbi Issue comment — the status writers,
the progress publisher, the runner health escalation, the slash-command
receipt — comes through this module, so each one gets the same rendering
(`comment_format.format_status_comment`: secret redaction and the runner
fingerprint), the same bounded write retry and the same duplicate check
(Issue #2407). `_write_comment` is that ONE write core; the entry points
below differ only in the transport their caller needs:

- `comment_issue` posts with `gh issue comment` and answers the permalink
  the delivery-record callers print or link (gh prints it on stdout);
- `post_issue_comment` posts on the documented REST create route and
  answers the created comment's record, which the progress publisher needs:
  it owns one comment for the whole run and resumes it by its numeric id,
  and that route returns the comment object itself;
- `update_issue_comment` patches one comment in place, the edit route the
  repeat-counter, recovery and progress writers share.

The module sits beside the low-level GitHub module, which owns the `gh`
reads/writes it composes (`run_gh_write_command`, `issue_comments`), and
beside the rendering leaf: `github` is the leaf every caller depends on, so
the runtime import graph stays one-way (`tools/size_ratchet.py` keeps each
module under its ceiling, which is why the writers live here rather than
inside `github`).
"""
from __future__ import annotations

import json
from collections.abc import Callable

from orbi.comment_format import format_status_comment
from orbi.comment_rest_id import rest_comment_id
from orbi.github import issue_comments, run_gh_write_command


def _write_comment(
    command: list[str], *, rendered: str, number: int, repo: str,
    command_runner: Callable[..., str] | None = None,
    timeout: int | None = None,
) -> str:
    """Run ONE comment write: retried, and idempotent against the body.

    The duplicate check settles a write whose response was lost: a failed
    request may have reached GitHub, so the retry first asks whether the
    comment this body renders is already on the Issue (Issue #2287).
    """
    def already_posted() -> bool:
        return any(
            isinstance(comment, dict) and comment.get("body") == rendered
            for comment in issue_comments(
                number, repo=repo, command_runner=command_runner)
        )

    return run_gh_write_command(
        command, timeout=timeout, command_runner=command_runner,
        already_applied=already_posted,
    )


def comment_issue(number: int, *, repo: str, body: str,
                  command_runner: Callable[..., str] | None = None,
                  timeout: int | None = None) -> str:
    """Post one comment; return the permalink `gh issue comment` printed.

    The ONE Issue-comment post of the delivery-record paths (Issue #2407).
    `command_runner` is a caller's own gh seam; `timeout` bounds each
    attempt. gh 2.100.0 prints the created comment's URL on stdout; the
    idempotency retry prints nothing, so "" means "posted, permalink
    unknown" (#2287).
    """
    rendered = format_status_comment(body)
    return _write_comment(
        ["gh", "issue", "comment", str(number), "--repo", repo,
         "--body", rendered],
        rendered=rendered, number=number, repo=repo,
        command_runner=command_runner, timeout=timeout,
    ).strip()


def post_issue_comment(number: int, *, repo: str, body: str,
                       command_runner: Callable[..., str] | None = None,
                       timeout: int | None = None) -> dict:
    """Create one comment on the REST route; return GitHub's record of it.

    The progress publisher's post: it resumes the same comment for the whole
    run, so it needs the created record (its numeric id), which the create
    route returns as the full comment object.
    """
    rendered = format_status_comment(body)
    raw = _write_comment(
        ["gh", "api", f"repos/{repo}/issues/{number}/comments",
         "--method", "POST", "--field", f"body={rendered}"],
        rendered=rendered, number=number, repo=repo,
        command_runner=command_runner, timeout=timeout,
    )
    return _posted_record(
        raw, number=number, repo=repo, rendered=rendered,
        command_runner=command_runner,
    )


def _posted_record(raw: str, *, number: int, repo: str, rendered: str,
                   command_runner: Callable[..., str] | None) -> dict:
    """The created comment's record, or the one the duplicate check settled.

    The create route answers the record itself (numeric REST id); the
    duplicate check reads `gh issue view --json comments`, whose `id` is
    the GraphQL node id — a shape no REST route accepts — next to the
    permalink that carries the REST id, so the listed record's id comes
    from `orbi.comment_rest_id.rest_comment_id` (Issue #2004), never from
    its `id` field.
    """
    if raw.strip():
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("id"), int):
            return data
        raise ValueError(
            "comment post response must be an object with an integer id",
        )
    for comment in issue_comments(
            number, repo=repo, command_runner=command_runner):
        if not isinstance(comment, dict) or comment.get("body") != rendered:
            continue
        comment_id = rest_comment_id(comment)
        if comment_id is None:
            raise ValueError(
                "the listed comment carries no REST id to resume",
            )
        return {**comment, "id": comment_id}
    raise ValueError(
        "the comment post returned no record and the Issue does not list it",
    )


def update_issue_comment(comment_id: int, *, repo: str, body: str,
                         command_runner: Callable[..., str] | None = None,
                         ) -> None:
    """Patch one Issue comment in place (the ONE comment edit, Issue #2407).

    The documented PATCH route for one comment, rendered like every posted
    comment and retried under the bounded write retry; a PATCH is
    idempotent, so a retried edit cannot duplicate the comment.
    """
    run_gh_write_command([
        "gh", "api", f"repos/{repo}/issues/comments/{comment_id}",
        "--method", "PATCH", "--field", f"body={format_status_comment(body)}",
    ], command_runner=command_runner)
