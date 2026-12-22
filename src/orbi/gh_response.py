"""The response a failed `gh` request received, read from gh's own output.

A failure is classified from the HTTP status, never the error text (the
detail also holds argv, #1760). `gh api --include` prints the status line
and headers in front of the body, for a failed request too (gh 2.100.0):
`X-Ratelimit-Remaining` separates the rate limit (403, `0` left) from a
permission failure. JSON escapes newlines, so a line starting with a status
line is gh's header block, never body text.
"""
from __future__ import annotations

import re
import subprocess

from orbi import transient_failure

# gh's documented exit code for "requires authentication".
GITHUB_AUTH_EXIT_CODE = 4
INCLUDE_FLAG = "--include"

_STATUS_LINE_RE = re.compile(r"HTTP/\d+(?:\.\d+)? (\d{3})\b")
# RFC 9110 header field name followed by ":". Deliberately strict: a block
# only counts when every line up to the blank line is a header, so body
# text cannot be mistaken for response metadata.
_HEADER_LINE_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+:")
_RATELIMIT_RE = re.compile(r"^x-ratelimit-remaining:\s*(\d+)\s*$", re.IGNORECASE)
# Only a status 404, or GitHub's own 404 marker in the message of a
# status-less `gh` subcommand: a 403/5xx sentence says "not found" too.
_NOT_FOUND_RE = re.compile(r'"status"\s*:\s*"?404|(?:http|status) ?404',
                           re.IGNORECASE)
# Both status-less `gh issue view` wordings for "this Issue does not
# exist" (Issue #2751): "Could not resolve to an Issue" and "Could not
# resolve to an issue or pull request ... (repository.issue)".
_MISSING_ISSUE_PHRASE = "could not resolve to an issue"


class GitHubRequestFailed(subprocess.CalledProcessError):
    """A failed gh request carrying the HTTP response it received.

    `status` is the status the response itself reported, or None when the
    request produced no response (a connection failure). A
    `CalledProcessError` subclass, so every existing handler keeps its
    behaviour.
    """

    def __init__(self, returncode: int, cmd: list[str],
                 output: str | None = None, stderr: str | None = None, *,
                 status: int | None = None,
                 ratelimit_remaining: int | None = None) -> None:
        super().__init__(returncode, cmd, output=output, stderr=stderr)
        self.status = status
        self.ratelimit_remaining = ratelimit_remaining

    @property
    def rate_limited(self) -> bool:
        """GitHub's rate limit is a 403 with no quota left."""
        return self.status == 403 and self.ratelimit_remaining == 0

    @property
    def authentication_required(self) -> bool:
        """A rejected credential: an HTTP 401, or gh's auth exit code."""
        return self.status == 401 or self.returncode == GITHUB_AUTH_EXIT_CODE


def include_headers(command: list[str]) -> list[str]:
    """Return `command` asking `gh api` to print the response status line.

    Only `gh api` prints response headers; every other gh subcommand keeps
    its argv.
    """
    if command[:2] != ["gh", "api"]:
        return command
    if INCLUDE_FLAG in command or "-i" in command:
        return command
    return [*command, INCLUDE_FLAG]


def _header_block_end(lines: list[str], start: int) -> int | None:
    """Index of the first line after a header block, or None if not one.

    A block also ends at the end of the output: gh prints no body line when
    the response body is empty, so a status line followed by headers and
    nothing else is still gh's block, never body text (`_header_block_end`
    mirrors it for the caller; Issue #1760).
    """
    index = start + 1
    if index >= len(lines) or not (
        _HEADER_LINE_RE.match(lines[index]) or lines[index][:1] in " \t"
    ):
        return None
    while index < len(lines):
        line = lines[index]
        if not line:
            return index + 1
        if not (_HEADER_LINE_RE.match(line) or line[:1] in " \t"):
            return None
        index += 1
    return len(lines)


def response_parts(output: str | None) -> tuple[int | None, int | None, str]:
    """Split gh's output into (status, x-ratelimit-remaining, body).

    Every header block is removed (also between `--paginate` pages); the
    LAST block wins, so a failed paginated request ends on its failed response.
    """
    lines = str(output or "").splitlines()
    statuses: list[int] = []
    remaining: int | None = None
    body: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        prefix = ""
        candidate = line
        if candidate[:1] in "[,":
            prefix, candidate = candidate[:1], candidate[1:]
        match = _STATUS_LINE_RE.match(candidate)
        end = _header_block_end(lines, index) if match else None
        if match is not None and end is not None:
            statuses.append(int(match.group(1)))
            for header in lines[index + 1:end]:
                header_match = _RATELIMIT_RE.match(header)
                if header_match:
                    remaining = int(header_match.group(1))
            body.append(prefix)
            index = end
            continue
        body.append(line)
        index += 1
    return statuses[-1] if statuses else None, remaining, "\n".join(body).strip()


def failed_request(exc: subprocess.CalledProcessError) -> GitHubRequestFailed:
    """Return `exc` carrying the status of the response it received.

    An already structured error is returned unchanged.
    """
    if isinstance(exc, GitHubRequestFailed):
        return exc
    status, remaining, _ = response_parts(exc.stdout)
    return GitHubRequestFailed(
        exc.returncode, exc.cmd,
        output=exc.output, stderr=exc.stderr,
        # A 2xx status next to a non-zero exit is an incomplete read, not a
        # failed request: it carries no failure status.
        status=status if status is not None and status >= 400 else None,
        ratelimit_remaining=remaining,
    )


def transient_command(failure: GitHubRequestFailed) -> bool:
    """Whether a failed gh command is worth retrying.

    A response status always wins; a status-less `gh` subcommand and a
    transport failure keep the ONE `transient_failure` rule (Issue #2443).
    A retried mutation stays guarded by the caller's `already_applied` check.
    """
    if failure.status is not None or failure.authentication_required:
        return transient(failure)
    detail = " ".join(
        str(part or "") for part in (failure.stderr, failure.stdout))
    return transient_failure.is_transient(detail, timeout_source=True)


def status_of(exc: BaseException | None) -> int | None:
    """The HTTP status a failed gh request carried, or None."""
    return exc.status if isinstance(exc, GitHubRequestFailed) else None


def _detail(exc: BaseException | None) -> str:
    return " ".join(
        str(getattr(exc, name, "") or "") for name in ("stderr", "stdout"))


def not_found(exc: BaseException | None) -> bool:
    """Whether a failed request is GitHub's 404 (the ONE missing-path rule).

    The response status decides whenever the request carried one; only a
    status-less `gh` subcommand falls back to GitHub's own 404 wording.
    """
    status = status_of(exc) or response_parts(
        getattr(exc, "stdout", None))[0]
    if status is not None:
        return status == 404
    return _NOT_FOUND_RE.search(_detail(exc)) is not None


def issue_missing(exc: BaseException | None) -> bool:
    """Whether a failed Issue read means this Issue does not exist.

    The ONE rule shared by worktree cleanup and release scope verification:
    a present response status decides (404 yes, any other status no), and a
    status-less `gh issue view` matches both GitHub resolution wordings.
    """
    if not_found(exc):
        return True
    status = status_of(exc) or response_parts(
        getattr(exc, "stdout", None))[0]
    return status is None and _MISSING_ISSUE_PHRASE in _detail(exc).lower()


def authentication_required(exc: BaseException) -> bool:
    """Whether the failed request was refused for its credential."""
    return isinstance(exc, GitHubRequestFailed) and exc.authentication_required


def transient(exc: BaseException) -> bool:
    """Whether the failed request is worth retrying.

    Transient: a rate limit (403 with no quota left), 429 and every 5xx.
    A rejected credential (401 / gh's auth exit code) and every other
    client failure are not — retrying them cannot succeed.
    """
    if not isinstance(exc, GitHubRequestFailed):
        return False
    if exc.rate_limited:
        return True
    status = exc.status
    return status is not None and (status == 429 or 500 <= status <= 599)
