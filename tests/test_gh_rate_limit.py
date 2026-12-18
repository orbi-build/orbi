"""GitHub's primary rate limit: detection, reset and the dedicated failure.

Issue #2482: a primary limit cannot reset inside the `gh` read backoff, so it
is not retried. These tests pin the status/sentence rule, the reset sources
(`x-ratelimit-reset` then the exempt `rate_limit` endpoint) and the failure
that carries the reset to the tick.
"""
import subprocess

import pytest

from orbi import gh_rate_limit, gh_response


@pytest.mark.parametrize("failure, expected", [
    # The primary limit: 403 or 429 with no quota left.
    (gh_response.GitHubRequestFailed(
        1, ["gh", "api"], status=403, ratelimit_remaining=0,
    ), True),
    (gh_response.GitHubRequestFailed(
        1, ["gh", "api"], status=429, ratelimit_remaining=0,
    ), True),
    # A secondary limit and a permission 403 keep their quota: retryable.
    (gh_response.GitHubRequestFailed(
        1, ["gh", "api"], status=429, ratelimit_remaining=10,
    ), False),
    (gh_response.GitHubRequestFailed(
        1, ["gh", "api"], status=403, ratelimit_remaining=10,
    ), False),
    # A GraphQL read prints no response headers; GitHub's sentence decides.
    (gh_response.GitHubRequestFailed(
        1, ["gh", "pr", "list"],
        stderr="GraphQL: API rate limit already exceeded for user ID 1.",
    ), True),
    (gh_response.GitHubRequestFailed(
        1, ["gh", "issue", "view", "1"],
        stderr="gh: Bad credentials (HTTP 401)",
    ), False),
])
def test_primary_rate_limited_reads_the_status_or_the_graphql_sentence(
    failure, expected,
):
    assert gh_rate_limit.primary_rate_limited(failure) is expected


def test_ratelimit_reset_header_reads_the_last_header_block():
    response = (
        "HTTP/2.0 403 Forbidden\r\n"
        "X-Ratelimit-Remaining: 0\r\n"
        "X-Ratelimit-Reset: 1900000000\r\n\r\n"
        '{"message": "API rate limit exceeded"}'
    )
    assert gh_rate_limit.ratelimit_reset_header(response) == 1900000000
    # The last block of a paginated read wins, like the status/quota parse.
    assert gh_rate_limit.ratelimit_reset_header(
        "HTTP/1.1 200 OK\r\nX-Ratelimit-Reset: 1\r\n\r\n[]\r\n"
        "HTTP/1.1 200 OK\r\nX-Ratelimit-Reset: 2\r\n\r\n[]"
    ) == 2
    assert gh_rate_limit.ratelimit_reset_header(None) is None


def test_rate_limit_reset_payload_reads_core_and_rate():
    assert gh_rate_limit.rate_limit_reset_payload(
        {"resources": {"core": {"reset": 1900000000}}},
    ) == 1900000000
    assert gh_rate_limit.rate_limit_reset_payload(
        {"rate": {"reset": 1900000001}},
    ) == 1900000001
    assert gh_rate_limit.rate_limit_reset_payload(
        {"resources": {"core": {"reset": True}}},
    ) is None
    assert gh_rate_limit.rate_limit_reset_payload({"resources": "x"}) is None
    assert gh_rate_limit.rate_limit_reset_payload({}) is None
    assert gh_rate_limit.rate_limit_reset_payload("nope") is None


def test_primary_rate_limit_reset_prefers_the_header_then_the_endpoint():
    """Issue #2482: the header when gh printed it; otherwise the exempt
    `rate_limit` endpoint, whose failure or odd shape leaves it unknown."""
    with_header = gh_response.GitHubRequestFailed(
        1, ["gh"],
        output=(
            "HTTP/2.0 403 Forbidden\r\n"
            "X-Ratelimit-Reset: 1900000000\r\n\r\n{}"
        ),
    )
    assert gh_rate_limit.primary_rate_limit_reset(
        lambda *a, **k: pytest.fail("header already answered"), with_header,
    ) == 1900000000

    without_header = gh_response.GitHubRequestFailed(1, ["gh"])
    assert gh_rate_limit.primary_rate_limit_reset(
        lambda *a, **k: '{"resources": {"core": {"reset": 1900000001}}}',
        without_header,
    ) == 1900000001
    assert gh_rate_limit.primary_rate_limit_reset(
        lambda *a, **k: '{"rate": {"reset": 1900000002}}', without_header,
    ) == 1900000002
    assert gh_rate_limit.primary_rate_limit_reset(
        lambda *a, **k: "not json", without_header,
    ) is None
    assert gh_rate_limit.primary_rate_limit_reset(
        lambda *a, **k: "[]", without_header,
    ) is None

    def unreachable(*args, **kwargs):
        raise OSError("network down")

    assert gh_rate_limit.primary_rate_limit_reset(
        unreachable, without_header,
    ) is None


def test_graphql_rate_limit_reset_uses_only_the_graphql_field():
    """Issue #2718: a headerless GraphQL refusal reports the GraphQL reset;
    another resource's deadline is never substituted."""
    graphql_failure = gh_response.GitHubRequestFailed(
        1, ["gh", "issue", "list"],
        stderr="GraphQL: API rate limit already exceeded for user ID 1.",
    )
    payload = (
        '{"resources": {'
        '"core": {"reset": 1900000000}, '
        '"graphql": {"reset": 1900000600}}}'
    )
    assert gh_rate_limit.primary_rate_limit_reset(
        lambda *a, **k: payload, graphql_failure,
    ) == 1900000600

    # A valid header stays the first choice, even for a GraphQL refusal.
    with_header = gh_response.GitHubRequestFailed(
        1, ["gh", "issue", "list"],
        output=(
            "HTTP/2.0 403 Forbidden\r\n"
            "X-Ratelimit-Reset: 1900000700\r\n\r\n{}"
        ),
        stderr="GraphQL: API rate limit already exceeded for user ID 1.",
    )
    assert gh_rate_limit.primary_rate_limit_reset(
        lambda *a, **k: pytest.fail("header already answered"), with_header,
    ) == 1900000700

    # Absent or invalid GraphQL fields leave the reset unknown.
    for payload in (
        '{"resources": {"core": {"reset": 1900000000}}}',
        '{"rate": {"reset": 1900000000}}',
        '{"resources": {"graphql": {"reset": true}}}',
        '{"resources": {"graphql": {"reset": "soon"}}}',
        '{"resources": "x"}',
        '{"resources": {}}',
        "[]",
    ):
        assert gh_rate_limit.primary_rate_limit_reset(
            lambda *a, **k: payload, graphql_failure,
        ) is None

    def unreachable(*args, **kwargs):
        raise OSError("network down")

    assert gh_rate_limit.primary_rate_limit_reset(
        unreachable, graphql_failure,
    ) is None


def test_rest_rate_limit_reset_keeps_the_core_and_legacy_rate_fields():
    """Issue #2718: the existing REST path stays on core/rate."""
    rest_failure = gh_response.GitHubRequestFailed(
        1, ["gh", "api"], status=403, ratelimit_remaining=0,
        stderr="gh: API rate limit exceeded (HTTP 403)",
    )
    payload = (
        '{"resources": {'
        '"core": {"reset": 1900000000}, '
        '"graphql": {"reset": 1900000600}}}'
    )
    assert gh_rate_limit.primary_rate_limit_reset(
        lambda *a, **k: payload, rest_failure,
    ) == 1900000000
    assert gh_rate_limit.primary_rate_limit_reset(
        lambda *a, **k: '{"resources": {"graphql": {"reset": 1900000600}}}',
        rest_failure,
    ) is None


def test_rate_limit_failure_carries_the_reset_and_logs_one_event(caplog):
    failure = gh_response.GitHubRequestFailed(
        1, ["gh", "pr", "list"], status=403, ratelimit_remaining=0,
        stderr="gh: API rate limit exceeded (HTTP 403)",
    )
    with caplog.at_level("WARNING"):
        raised = gh_rate_limit.rate_limit_failure(
            lambda *a, **k: '{"rate": {"reset": 1900000003}}',
            failure, ["gh", "pr", "list"],
        )
    assert isinstance(raised, gh_rate_limit.GitHubRateLimited)
    assert raised.reset == 1900000003
    assert "github_rate_limited" in caplog.text
    assert "reset=1900000003" in caplog.text

    graphql_failure = gh_response.GitHubRequestFailed(
        1, ["gh", "issue", "list"],
        stderr="GraphQL: API rate limit already exceeded for user ID 1.",
    )
    with caplog.at_level("WARNING"):
        raised = gh_rate_limit.rate_limit_failure(
            lambda *a, **k: (
                '{"resources": {'
                '"core": {"reset": 1900000000}, '
                '"graphql": {"reset": 1900000600}}}'
            ),
            graphql_failure, ["gh", "issue", "list"],
        )
    assert raised.reset == 1900000600
    assert "reset=1900000600" in caplog.text
