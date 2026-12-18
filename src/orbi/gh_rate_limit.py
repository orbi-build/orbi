"""GitHub's primary rate limit: detection, reset and the dedicated failure.

Issue #2482: the `gh` read retry used to treat a rate limit as transient and
back off 1 s, 2 s. The PRIMARY limit — an hourly window — cannot reset inside
that budget, so the retries only turned a completed review pass into a
`delivery_review_failed`. This module owns the one distinction: a primary
limit is never retried, it raises `GitHubRateLimited` carrying the reset
time, and the tick ends without labels or a failure comment.

`x-ratelimit-reset` arrives only on `gh api --include`; a GraphQL read such
as `gh pr list` prints no headers, so the exempt `rate_limit` endpoint
(GitHub documents that it does not count against the limit) supplies it.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Callable

from orbi import gh_response
from orbi.journal import event, single_line

#: GitHub's primary limit when gh printed no response status (a GraphQL
#: read): GitHub's own sentence decides, the same fallback gh_response
#: uses for its status-less rules.
PRIMARY_RATE_LIMIT_RE = re.compile(
    r"api rate limit (?:already )?exceeded", re.IGNORECASE)
#: GitHub's explicit GraphQL primary-limit sentence (Issue #2718). A
#: GraphQL refusal reports the GraphQL resource's reset, never core's.
GRAPHQL_PRIMARY_RATE_LIMIT_RE = re.compile(
    r"graphql\b.*api rate limit (?:already )?exceeded", re.IGNORECASE)
RESET_HEADER_RE = re.compile(
    r"^x-ratelimit-reset:\s*(\d+)\s*$", re.IGNORECASE)
#: The documented endpoint exempt from the primary rate limit.
RATE_LIMIT_ENDPOINT = ["gh", "api", "rate_limit"]
RESET_PROBE_TIMEOUT_SECONDS = 30


class GitHubRateLimited(gh_response.GitHubRequestFailed):
    """GitHub's primary rate limit: no retry succeeds before the reset.

    `reset` is the epoch second the limit resets, from `x-ratelimit-reset`
    or the `rate_limit` endpoint; None when neither answered.
    """

    def __init__(self, *args, reset: int | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.reset = reset

    @classmethod
    def from_failure(
        cls, failure: gh_response.GitHubRequestFailed, *,
        reset: int | None,
    ) -> GitHubRateLimited:
        """The same structured response as the dedicated rate-limit type."""
        return cls(
            failure.returncode, failure.cmd, output=failure.output,
            stderr=failure.stderr, status=failure.status,
            ratelimit_remaining=failure.ratelimit_remaining, reset=reset,
        )


def _failure_detail(failure: gh_response.GitHubRequestFailed) -> str:
    return " ".join(
        str(part or "") for part in (failure.stderr, failure.stdout))


def primary_rate_limited(
    failure: gh_response.GitHubRequestFailed,
) -> bool:
    """Whether this is GitHub's PRIMARY limit (no retry can succeed).

    Primary: a 403/429 with `x-ratelimit-remaining: 0`, or GitHub's GraphQL
    sentence when the gh subcommand printed no response headers. A secondary
    rate limit and every other transient failure stay retryable.
    """
    if failure.status in (403, 429) and failure.ratelimit_remaining == 0:
        return True
    return PRIMARY_RATE_LIMIT_RE.search(_failure_detail(failure)) is not None


def graphql_primary_rate_limited(
    failure: gh_response.GitHubRequestFailed,
) -> bool:
    """Whether the failure is GitHub's explicit GraphQL primary-limit error."""
    return (
        GRAPHQL_PRIMARY_RATE_LIMIT_RE.search(_failure_detail(failure))
        is not None
    )


def ratelimit_reset_header(output: str | None) -> int | None:
    """The LAST `x-ratelimit-reset` epoch second in gh's header blocks."""
    reset: int | None = None
    for line in str(output or "").splitlines():
        match = RESET_HEADER_RE.match(line)
        if match:
            reset = int(match.group(1))
    return reset


def _reset_epoch(candidate: object) -> int | None:
    if not isinstance(candidate, dict):
        return None
    reset = candidate.get("reset")
    if isinstance(reset, int) and not isinstance(reset, bool):
        return reset
    return None


def rate_limit_reset_payload(payload: object) -> int | None:
    """The REST primary limit's reset from the `rate_limit` body."""
    if not isinstance(payload, dict):
        return None
    resources = payload.get("resources")
    candidates = [
        resources.get("core") if isinstance(resources, dict) else None,
        payload.get("rate"),
    ]
    for candidate in candidates:
        reset = _reset_epoch(candidate)
        if reset is not None:
            return reset
    return None


def graphql_rate_limit_reset_payload(payload: object) -> int | None:
    """The GraphQL primary limit's reset from the `rate_limit` body.

    Only `resources.graphql` counts: another resource's deadline is never
    substituted when the GraphQL field is absent or invalid (Issue #2718).
    """
    if not isinstance(payload, dict):
        return None
    resources = payload.get("resources")
    if not isinstance(resources, dict):
        return None
    return _reset_epoch(resources.get("graphql"))


def primary_rate_limit_reset(
    execute: Callable[..., str], failure: gh_response.GitHubRequestFailed,
) -> int | None:
    """The primary limit's reset epoch second, when GitHub reports one.

    A valid response header wins. Otherwise an explicit GraphQL refusal reads
    the GraphQL resource from the exempt probe; a REST refusal keeps core.
    A failed or unreadable `rate_limit` probe leaves the reset unknown
    instead of failing the tick twice.
    """
    reset = ratelimit_reset_header(failure.stdout)
    if reset is not None:
        return reset
    graphql = graphql_primary_rate_limited(failure)
    try:
        output = execute(
            list(RATE_LIMIT_ENDPOINT), timeout=RESET_PROBE_TIMEOUT_SECONDS,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    try:
        payload = json.loads(output)
    except (TypeError, ValueError):
        return None
    if graphql:
        return graphql_rate_limit_reset_payload(payload)
    return rate_limit_reset_payload(payload)


def rate_limit_failure(
    execute: Callable[..., str], failure: gh_response.GitHubRequestFailed,
    command: list[str],
) -> GitHubRateLimited:
    """Log the primary limit once and return the dedicated failure."""
    reset = primary_rate_limit_reset(execute, failure)
    event(
        "github_rate_limited", level=logging.WARNING,
        command=single_line(" ".join(command)), status=failure.status,
        reset=reset, stderr=single_line((failure.stderr or "").strip()),
    )
    return GitHubRateLimited.from_failure(failure, reset=reset)
