"""The shared --json output entry point (Issue #2701).

Every command that offers --json registers the option, prints its
document and reports a handled failure through this module, so the
format, the version field and the failure line cannot drift between
commands. The command still decides the fields and the version number
of its own document.
"""
from __future__ import annotations

import json
import sys

JSON_HELP = "print the result as one JSON document on stdout"


def register_json_argument(parser, *, effect: str | None = None) -> None:
    """Register --json with the one shared help sentence.

    `effect` names the command-specific side effect, if any, in a
    parenthesized suffix (for example "writes nothing").
    """
    help_text = JSON_HELP if effect is None else f"{JSON_HELP} ({effect})"
    parser.add_argument("--json", action="store_true", help=help_text)


def render_document(version: int, document: dict) -> str:
    """Render one versioned document in the one --json format."""
    if isinstance(version, bool) or not isinstance(version, int):
        raise TypeError(f"document version must be an integer, got {version!r}")
    if "version" in document:
        payload = dict(document)
        payload["version"] = version
    else:
        payload = {"version": version, **document}
    return json.dumps(payload, indent=2, ensure_ascii=False)


def print_document(version: int, document: dict, *, stream=None) -> None:
    """Print one versioned document on stdout (or the given stream)."""
    stream = sys.stdout if stream is None else stream
    print(render_document(version, document), file=stream)


def fail(command: str, reason: object, *, fields: dict | None = None) -> int:
    """Print one `<command>_failed` line on stderr and return exit 1."""
    parts = [f"{command}_failed"]
    for key, value in (fields or {}).items():
        parts.append(f"{key}={value}")
    parts.append(f"reason={' '.join(str(reason).splitlines())}")
    print(" ".join(parts), file=sys.stderr)
    return 1
