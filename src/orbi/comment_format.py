"""The rendering every posted or edited comment shares.

Secret redaction and the hidden runner footer are the two cross-cutting
steps of one comment body. They live in this leaf (Issue #2406) so the
low-level GitHub module can format its writes without importing the
progress publisher; `orbi.progress` keeps the public
`format_status_comment` / `runner_fingerprint` reading points its callers
and tests use. A caller that patches the progress fingerprint keeps it by
calling the progress wrapper; the GitHub write path uses this leaf's
fingerprint.
"""
from __future__ import annotations

import re

from orbi.journal import redact_secrets
from orbi.runner_marker import runner_fingerprint

RUNNER_MARKER_TEMPLATE = "<!-- runner={fingerprint} -->"
RUNNER_MARKER_PATTERN = re.compile(r"<!-- runner=[^>]+ -->")


def with_runner_marker(body: str, fingerprint: str | None = None) -> str:
    """Append the runner identity as a hidden, machine-readable marker."""
    body = RUNNER_MARKER_PATTERN.sub("", body).rstrip()
    marker = RUNNER_MARKER_TEMPLATE.format(
        fingerprint=fingerprint or runner_fingerprint(),
    )
    return body + "\n\n" + marker


def format_status_comment(body: str, fingerprint: str | None = None) -> str:
    """Prepare one comment for posting, exactly as its writer rendered it.

    The two cross-cutting steps every posted or edited comment shares live
    here: secret redaction and the runner footer. Nothing else — a body is
    never re-rendered, so both languages keep the line structure (and the
    single headline) their writer produced (Issue #2054).
    """
    if not isinstance(body, str):
        return body
    return with_runner_marker(redact_secrets(body), fingerprint)
