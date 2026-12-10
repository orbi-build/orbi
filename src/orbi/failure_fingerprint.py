"""The conservative "same pit" identity of one failure (Issue #2663).

A pure leaf: exception class + first non-empty line of the message, with
volatile tokens replaced, so two failures share a fingerprint only when
their normalized text is identical. The health history records it per run
(the repeated-failure check) and the failure-comment dead-loop guard dedupes
on it.

It lives here, not in `orbi.runner_health`, because BOTH readers need it and
the health check itself now reads the claim domain: the stale-pickup check
asks the claim's ready decision whether a ticket is claimable (Issue #2663),
while `orbi.failure_report` needs the fingerprint without importing the
health checks. Keeping it in `runner_health` closed the
`claim -> resume_scan -> human_review_gate -> merge_exec -> failure_report ->
runner_health -> claim` import cycle the import graph forbids.
`orbi.runner_health` re-exports the name for its existing callers.
"""
from __future__ import annotations

import hashlib
import re

# Volatile tokens stripped before fingerprinting: 8-40 hex runs (run ids,
# SHAs), ISO-ish timestamps, duration shapes ("30m", "6s", "1h5m",
# "200ms" — the format_duration output the model_wait /
# idle-recovery failures embed; the duration drifts by one poll interval for
# the same pit), and the address a connection was attempted to: GitHub
# answers the same outage from a different IP between two rounds, and a host
# from a different port (`dial tcp 140.82.121.6:443: i/o timeout` vs
# `dial tcp 140.82.112.5:443: i/o timeout`), which is the same pit too
# (Issue #2443). Only errors whose normalized text is IDENTICAL share a
# fingerprint — the conservative "same pit" rule.
VOLATILE_TOKEN_RE = re.compile(
    r"\b[0-9a-f]{8,40}\b"
    r"|\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"
    r"|\b(?:\d+(?:ms|[smh]))+(?![0-9a-z])"
    r"|\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"
    r"|\[[0-9a-fA-F:]+\](?::\d+)?"
    r"|\bport \d+\b",
)


def failure_fingerprint(exc: BaseException) -> str:
    """Return the conservative failure fingerprint of one run failure.

    Exception class + first non-empty line of the message, with volatile
    tokens (hex run ids/SHAs, timestamps) replaced. Two failures share a
    fingerprint only when their normalized text is identical.
    """
    detail = str(exc)
    first_line = next(
        (line for line in detail.splitlines() if line.strip()), "",
    )
    normalized = VOLATILE_TOKEN_RE.sub("<x>", first_line)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    scene = f"{type(exc).__name__}|{normalized}"
    return hashlib.sha256(scene.encode("utf-8")).hexdigest()[:16]
