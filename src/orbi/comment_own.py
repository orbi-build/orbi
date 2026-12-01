"""Whether a comment is Orbi's own output, and which kind it is (Issue #2409).

Every consumer that must tell engine output from a person's uses this one
decision. The author is never read: a self-hosted install may run and
maintain from one GitHub account, so only the body's own markers identify
engine output.

The official shapes (docs/public-contracts.mdx), all read from the body:

- the run marker on the first line (``<!-- orbi:run=<run_id> -->``) makes the
  comment run-scoped; a kind marker right below it names the five kinded
  comments (started, failure, review-round, merged, requeued);
- the progress comment's prefix is the run marker followed immediately by
  the ``orbi:progress:v1`` block;
- a clarification stop may put an optional ``@author`` mention line before
  its run marker and then its ``orbi:clarify-stop:<digest>`` marker;
- a command receipt's hidden marker is the comment's last content line;
- every comment the shared writer posts ends with the hidden runner footer
  (``<!-- runner=<fingerprint> -->``).

A marker-shaped string quoted anywhere else — prose, a raw log, a code
fence, or a person's ``/orbi`` command that quotes a log line — is not
official metadata, so a maintainer's command is still the person's command.
That is why the decision reads the anchored prefixes and the trailing lines,
never a substring.

The module is a leaf: it imports only the run-id pattern from the journal
kernel and the progress block's version, so the command layer, the steering
poll, the answer gate and the progress/clarification locators all share it
without a business dependency.
"""
from __future__ import annotations

import re

from orbi.journal import RUN_ID_PATTERN
from orbi.progress_summary import PROGRESS_BLOCK_VERSION

COMMENT_KIND_STARTED = "started"
COMMENT_KIND_FAILURE = "failure"
COMMENT_KIND_REVIEW_ROUND = "review-round"
COMMENT_KIND_MERGED = "merged"
# The kind marker IS the record that the Issue was re-queued once (#2202).
COMMENT_KIND_REQUEUED = "requeued"
COMMENT_KINDS = (
    COMMENT_KIND_STARTED, COMMENT_KIND_FAILURE,
    COMMENT_KIND_REVIEW_ROUND, COMMENT_KIND_MERGED, COMMENT_KIND_REQUEUED,
)
COMMENT_KIND_TEMPLATE = "<!-- orbi:comment={kind} -->"

# The run-id pattern belongs to the journal kernel; the marker below
# interpolates it instead of spelling the id out.
RUN_MARKER_TEMPLATE = "<!-- orbi:run={run_id} -->"
RUN_MARKER_PATTERN = re.compile(
    rf"<!-- orbi:run=({RUN_ID_PATTERN.pattern}) -->")

# The progress comment's documented formal prefix: the run marker on the
# first line followed immediately by the versioned summary block.
PROGRESS_PREFIX = f"<!-- {PROGRESS_BLOCK_VERSION} "

# Own kinds beyond the five canonical kind markers: the run's other
# run-scoped comments, its progress comment, the clarification stop, a
# command receipt and a comment whose only marker is the runner footer.
OWN_KIND_RUN = "run"
OWN_KIND_PROGRESS = "progress"
OWN_KIND_CLARIFY_STOP = "clarify-stop"
OWN_KIND_RECEIPT = "receipt"
OWN_KIND_FOOTER = "footer"
OWN_KINDS = (
    *COMMENT_KINDS, OWN_KIND_RUN, OWN_KIND_PROGRESS,
    OWN_KIND_CLARIFY_STOP, OWN_KIND_RECEIPT, OWN_KIND_FOOTER,
)

# The clarification stop's formal prefix (Issue #1908): the optional
# `@author` mention line, the run marker and then the stop digest.
CLARIFY_STOP_MARKER = "orbi:clarify-stop"
_CLARIFY_STOP_RE = re.compile(
    r"\A(?:@[^\s\n]+\n)?"
    + RUN_MARKER_PATTERN.pattern
    + r"\n<!-- " + re.escape(CLARIFY_STOP_MARKER)
    + r":(?P<digest>[0-9a-f]{64}) -->"
)

# The official metadata prefix of a kinded comment, anchored at the body's
# start: the run marker on the first line and the kind marker on the next.
_KIND_PREFIX_RE = re.compile(
    r"\A<!-- orbi:run=" + RUN_ID_PATTERN.pattern
    + r" -->\r?\n<!-- orbi:comment=([a-z-]+) -->")

# The runner footer every posted comment ends with (Issue #2407), and the
# trailing marker of a command receipt (docs/public-contracts.mdx).
RUNNER_FOOTER_RE = re.compile(r"^<!-- runner=[^>]+ -->$")
_RECEIPT_RE = re.compile(r"^<!-- orbi-[A-Za-z0-9_-]+-command[^>]*-->$")


def comment_kind_marker(kind: str) -> str:
    """Render the hidden canonical kind marker for one comment kind."""
    if kind not in COMMENT_KINDS:
        raise ValueError(f"unknown comment kind: {kind!r}")
    return COMMENT_KIND_TEMPLATE.format(kind=kind)


def comment_kind(body: object) -> str | None:
    """The canonical kind from the body's official metadata prefix.

    None means the body carries no kind marker in that prefix: a
    historical comment (read through the existing English fallback) or a
    kindless comment (progress, opened PR, short milestone). The kind is
    read only from the anchored prefix, so a marker-shaped string inside
    a raw log, a details fold or a code fence is never official metadata.
    """
    if not isinstance(body, str):
        return None
    match = _KIND_PREFIX_RE.match(body)
    return match.group(1) if match is not None else None


def run_marker_id(body: object) -> str | None:
    """The run id of the official run-marker prefix, or None.

    Only the body's FIRST line counts: a run marker quoted in prose, a raw
    log or a code fence is not the comment's own metadata.
    """
    if not isinstance(body, str):
        return None
    match = RUN_MARKER_PATTERN.match(body)
    return match.group(1) if match is not None else None


def opens_with_run_marker(body: object) -> bool:
    """True when a body opens with the engine's run marker."""
    return run_marker_id(body) is not None


def carries_run_marker(comment: object) -> bool:
    """True when a comment body OPENS with the engine's run marker."""
    if not isinstance(comment, dict):
        return False
    return opens_with_run_marker(comment.get("body"))


def clarify_stop_digest(body: object) -> str | None:
    """The judged-text digest of a clarification stop's formal prefix.

    Only the prefix `clarify_stop.render_comment` writes counts (Issue
    #1908): the optional `@author` mention line, the run marker and then
    the stop marker. Marker-shaped text quoted deeper in a comment is not
    official metadata.
    """
    if not isinstance(body, str):
        return None
    match = _CLARIFY_STOP_RE.match(body)
    return match.group("digest") if match is not None else None


def _content_lines(body: str) -> list[str]:
    """The body's non-blank lines, stripped, in order."""
    return [line.strip() for line in body.splitlines() if line.strip()]


def _without_footers(lines: list[str]) -> list[str]:
    """Drop the trailing runner footers the writer appends."""
    while lines and RUNNER_FOOTER_RE.match(lines[-1]):
        lines.pop()
    return lines


def command_receipt_line(body: object) -> str | None:
    """The body's trailing command receipt marker, or None.

    Only the last content line counts, below the runner footer: a person's
    longer comment that quotes a receipt is still a person's comment.
    """
    if not isinstance(body, str):
        return None
    lines = _without_footers(_content_lines(body))
    if not lines or _RECEIPT_RE.match(lines[-1]) is None:
        return None
    return lines[-1]


def carries_command_receipt(comment: object, marker: str) -> bool:
    """True when a comment body ends with one command receipt's marker.

    The receipt quotes the occurrence it answers; reading it back would
    make the engine answer its own receipt on every tick (Issue #2295).
    Only that official trailing line counts, so a person's longer comment
    quoting a receipt is still a person's comment.
    """
    if not isinstance(comment, dict):
        return False
    body = comment.get("body")
    if not isinstance(body, str):
        return False
    lines = _without_footers(_content_lines(body))
    if not lines:
        return False
    last_line = lines[-1]
    return (
        last_line.startswith(f"<!-- {marker}")
        and last_line.endswith("-->")
    )


def ends_with_runner_footer(body: object) -> bool:
    """True when a body's last content line is the runner footer."""
    if not isinstance(body, str):
        return False
    lines = _content_lines(body)
    return bool(lines) and RUNNER_FOOTER_RE.match(lines[-1]) is not None


def own_comment_kind(body: object) -> str | None:
    """The kind of Orbi's own comment, or None when a person wrote it.

    A canonical kind is returned when the body carries its kind marker;
    otherwise one of the own kinds names the official shape it has.
    """
    if not isinstance(body, str) or not body:
        return None
    kind = comment_kind(body)
    if kind is not None:
        return kind
    if clarify_stop_digest(body) is not None:
        return OWN_KIND_CLARIFY_STOP
    marker = RUN_MARKER_PATTERN.match(body)
    if marker is not None:
        if body.startswith(f"{marker.group(0)}\n{PROGRESS_PREFIX}"):
            return OWN_KIND_PROGRESS
        return OWN_KIND_RUN
    if command_receipt_line(body) is not None:
        return OWN_KIND_RECEIPT
    if ends_with_runner_footer(body):
        return OWN_KIND_FOOTER
    return None


def is_own_comment(comment: object) -> bool:
    """True when the comment is Orbi's own output, whatever its kind."""
    if not isinstance(comment, dict):
        return False
    return own_comment_kind(comment.get("body")) is not None
