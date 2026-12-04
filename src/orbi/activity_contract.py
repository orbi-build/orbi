#!/usr/bin/env python3
"""The published activity vocabulary for one Pi session record (Issue #2577).

The progress comment's activity — `read` / `edit` / `command` /
`analysis` with an optional target — is the documented contract
(`docs/public-contracts.mdx`). Two readers fold the SAME session JSONL
record into it: the live progress writer (`pi_activity.SessionWatcher`)
and `orbi status`'s observation (`status_observe.activity_of`). The
classification lives here once, so both report the same kind and target
for one record — no second fold with its own rule for unknown items.
"""
from __future__ import annotations

# The publication whitelist: a tool name maps to one documented activity
# kind (read/edit/command/analysis). A name the whitelist does not carry
# publishes NO activity at all — never a guessed kind and never the
# arguments. "codemode" is the sandbox's code-execution tool of the
# reviewed deployment (observed in the session JSONL); its code argument
# is never carried.
ACTIVITY_KIND_BY_TOOL = {
    "read": "read",
    "edit": "edit",
    "write": "edit",
    "bash": "command",
    "codemode": "command",
}


def activity_kind_for(
    name: str, arguments: dict,
) -> tuple[str | None, str | None]:
    """The (kind, raw target) a tool call publishes; (None, None) unknown.

    The whitelist decides the kind; only read/edit carry a target, and
    only from their path argument. The raw target is the model's own
    value here — the publication boundary (repository-relative,
    inside-worktree, not a runtime path) is applied by the progress
    writer, which owns the documented summary contract.
    """
    kind = ACTIVITY_KIND_BY_TOOL.get(name)
    if kind is None:
        return None, None
    if kind in ("read", "edit"):
        for key in ("path", "file_path"):
            value = arguments.get(key)
            if isinstance(value, str) and value:
                return kind, value
    return kind, None


def content_activity(
    content: object,
) -> tuple[str | None, str | None] | None:
    """Fold one assistant record's content items into its activity.

    `None` means the record carries no activity-bearing item (only
    text-less content, e.g. `content: []`) and the previous activity is
    kept. Otherwise the newest activity-bearing item decides: a
    whitelisted tool call or the assistant's own text/thinking sets that
    activity, and a tool outside the whitelist clears it with
    `(None, None)` — the public contract publishes no activity then.
    """
    if not isinstance(content, list):
        return None
    activity = None
    for item in content:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "toolCall":
            name = item.get("name")
            arguments = item.get("arguments")
            activity = activity_kind_for(
                name if isinstance(name, str) else "",
                arguments if isinstance(arguments, dict) else {},
            )
        elif item_type in ("text", "thinking"):
            activity = ("analysis", None)
    return activity
