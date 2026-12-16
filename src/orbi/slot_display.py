"""One renderer for held slot lines (`orbi status`, `orbi doctor`).

Issue #2669 established the shared slot format; Issue #2689 adds other
deployments' held slots in that same form.
"""
from __future__ import annotations

from orbi.pilot_slots import SlotState


def held_slot_lines(slots: list[SlotState]) -> list[str]:
    """Return one `slot-N: pid=... issue=...` line per held slot."""
    lines: list[str] = []
    for slot in slots:
        if not slot.held:
            continue
        pid = "unknown (held)" if slot.pid is None else str(slot.pid)
        issue = f"{slot.repo}#{slot.issue}" if slot.repo is not None else "-"
        lines.append(f"slot-{slot.index}: pid={pid} issue={issue}")
    return lines


def format_slot_lines(slots: list[SlotState]) -> list[str]:
    """Format the status-style slot header and its held slot lines."""
    lines = [f"slots: {sum(1 for slot in slots if slot.held)}/{len(slots)}"]
    lines.extend(f"  {line}" for line in held_slot_lines(slots))
    return lines
