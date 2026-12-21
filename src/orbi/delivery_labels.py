#!/usr/bin/env python3
"""Delivery label lifecycle and scheduling policy.

The single source of truth for the delivery label states, the event ->
label patch transition rules, and the pickup/resume/human-intervention
decisions. GitHub Issues/labels are the only state store; the GitHub
adapter (`orbi.github.apply_label_patch`) reads and applies the patches.

The module is pure: every function is a deterministic function of its
inputs, with no I/O. The same current labels and event always produce
the same idempotent label patch.

No label NAME is written here (Issue #2347): every state constant below
is a `role` key resolved through `orbi.labels`, the role -> name table
read from the engine's `labels.toml` (with the repository's queue
override applied) at call time. A release that renames a label in that
file changes these answers with no code change.
"""
from __future__ import annotations

from orbi import labels as label_data

# Role constants (one key per platform label) -> the labels.toml role.
_ROLE_ATTRIBUTES = {
    "READY_LABEL": "queue",
    "IN_PROGRESS_LABEL": "in_progress",
    "PR_OPENED_LABEL": "pr_opened",
    "FIX_NEEDED_LABEL": "fix_needed",
    "MERGED_LABEL": "merged",
    "BLOCKED_LABEL": "blocked",
    "AWAITING_MERGE_LABEL": "awaiting_merge",
    "NEEDS_DETAIL_LABEL": "needs_detail",
    "EPIC_LABEL": "epic",
    "RELEASE_LABEL": "release",
    "P0_LABEL": "priority",
    "BUG_LABEL": "bug",
    "CONTENT_ONLY_LABEL": "content_only",
    "OPS_LABEL": "ops_only",
    "HUMAN_REVIEW_LABEL": "human_review",
}


def __getattr__(name: str):
    """Resolve a label constant from the active role -> name table.

    A function, not a module-level value, is what makes the table the one
    answer: the name is read when the engine asks, never frozen at import.
    """
    role = _ROLE_ATTRIBUTES.get(name)
    if role is not None:
        return label_data.active().name(role)
    if name == "LIFECYCLE_STATES":
        return label_data.active().lifecycle_states()
    if name == "NON_LIFECYCLE_LABELS":
        return label_data.active().non_lifecycle_labels()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# --- Reading an Issue's label names ---
def label_names(issue: dict) -> list[str]:
    """The Issue's label names, in the order the Issue carries them.

    The one label-name parser (Issue #1853): every Issue-dict call site
    reads its labels through it, so the label-payload rule lives in one
    place. The scans fetch `labels` as an array of `{name, ...}` nodes.
    A missing or malformed `labels` field — and any entry that is not a
    named label — yields no label: a shape the payload cannot have is
    an unlabelled Issue, never a crash.
    """
    labels = issue.get("labels")
    if not isinstance(labels, list):
        return []
    return [
        label["name"] for label in labels
        if isinstance(label, dict) and isinstance(label.get("name"), str)
    ]


def label_name_set(issue: dict) -> frozenset[str]:
    """The Issue's label names as a set (the label-state comparisons)."""
    return frozenset(label_names(issue))


def queue_label(ready_label: str | None = None) -> str:
    """The queue name this decision uses: the repository's resolved one."""
    return label_data.active().with_queue(ready_label).name("queue")


def delivery_state_exclusions() -> tuple[str, ...]:
    """The five delivery-state labels the ready scans exclude."""
    table = label_data.active()
    return tuple(table.name(role) for role in (
        "in_progress", "pr_opened", "fix_needed", "merged", "blocked",
    ))


# --- Events that drive label transitions ---
EVENT_CLAIM = "claim"
EVENT_PR_OPENED = "pr_opened"
EVENT_FIX_NEEDED = "fix_needed"
EVENT_MERGED = "merged"
EVENT_RELEASE_WAITING = "release_waiting"
EVENT_HUMAN_REVIEW_WAITING = "human_review_waiting"
EVENT_REQUEUE = "requeue"
EVENT_BLOCKED = "blocked"
EVENT_AWAITING_MERGE = "awaiting_merge"
# Queue a ticket only while nothing has started (draft, amend, suggest).
EVENT_QUEUE = "queue"
# Queue it and clear a stale thin-ticket stop in the same write.
EVENT_READY = "ready"
# Clear the scan label after the success receipt (amend, split).
EVENT_CLEAR_NEEDS_DETAIL = "clear_needs_detail"
# The thin-ticket stop: needs-detail alone.
EVENT_NEEDS_DETAIL = "needs_detail"
# The two recoveries from ai-blocked, ending on the PR or queue stage.
EVENT_UNBLOCK_FIX_NEEDED = "unblock_fix_needed"
EVENT_UNBLOCK_QUEUE = "unblock_queue"
# A split parent becomes an Epic without any delivery stage.
EVENT_EPIC = "epic"
# A delivery that closes its Issue without a PR leaves no stage label.
EVENT_CLOSED_WITHOUT_PR = "closed_without_pr"


def _delivery_state_labels(table) -> tuple[str, ...]:
    """The delivery-state labels a terminal event must clear."""
    return (table.name("in_progress"), table.name("pr_opened"),
            table.name("fix_needed"))


def label_patch(event: str, current_labels,
                ready_label: str | None = None) -> tuple[list[str], list[str]]:
    """Return the (to_add, to_remove) label patch for one event.

    A pure, deterministic function of the event and the Issue's real
    labels. `ready_label` is the repository's RESOLVED queue entry.

    - claim / pr_opened / fix_needed / human_review_waiting /
      release_waiting / requeue / merged / blocked / awaiting_merge keep
      their documented transitions (Issues #1526, #1775, #1786, #2309).
    - queue: add the queue label ONLY while no other lifecycle stage is
      present, so a started ticket is never queued twice.
    - ready: queue an idle ticket and clear a stale needs-detail stop in
      the same write; a started ticket keeps its stage and only drops the
      stale stop and a stale queue entry (it must never read as queued).
    - clear_needs_detail: remove only the scan label, the last step after
      a success receipt.
    - needs_detail: the thin-ticket stop, ending needs-detail ALONE.
    - unblock_fix_needed / unblock_queue: recover from ai-blocked (and any
      other stale stage) onto exactly the PR or ready stage.
    - epic: a split parent leaves every delivery stage and takes ai-epic.
    - closed_without_pr: a closed delivery leaves no stage label at all.

    An unknown event raises `ValueError` (fail fast — never a guessed patch).
    """
    table = label_data.active()
    queue = queue_label(ready_label)
    in_progress = table.name("in_progress")
    pr_opened = table.name("pr_opened")
    fix_needed = table.name("fix_needed")
    merged = table.name("merged")
    blocked = table.name("blocked")
    awaiting_merge = table.name("awaiting_merge")
    needs_detail = table.name("needs_detail")
    current = set(current_labels)
    states = set(table.lifecycle_states())
    states.discard(table.name("queue"))
    states.add(queue)
    ordered = (*_delivery_state_labels(table), awaiting_merge,
               table.name("merged"), blocked, queue, needs_detail)

    def cleared(*, keep: tuple[str, ...] = ()) -> list[str]:
        """Every lifecycle label not in `keep`, in one stable order."""
        return [label for label in ordered
                if label in current and label not in keep]

    if event == EVENT_CLAIM:
        return ([in_progress], [
            label for label in (fix_needed, needs_detail, queue)
            if label in current])
    if event == EVENT_PR_OPENED:
        return ([pr_opened], [
            label for label in (in_progress, fix_needed, queue)
            if label in current])
    if event == EVENT_FIX_NEEDED:
        # An automatic path never resumes a person's terminal block.
        if merged in current or blocked in current:
            return ([], [])
        return ([fix_needed], [
            label for label in (in_progress, pr_opened, awaiting_merge, queue)
            if label in current])
    if event == EVENT_RELEASE_WAITING:
        return ([queue], [in_progress] if in_progress in current else [])
    if event == EVENT_HUMAN_REVIEW_WAITING:
        # Nothing is added: a waiting ticket is not queued, while the
        # opened-PR anchor stays for the resume scan (Issue #2309).
        return ([], [label for label in (in_progress, queue)
                      if label in current])
    if event == EVENT_REQUEUE:
        return ([queue], [label for label in _delivery_state_labels(table)
                          if label in current])
    if event == EVENT_MERGED:
        return ([merged], cleared(keep=(merged,)))
    if event == EVENT_BLOCKED:
        return ([blocked], cleared(keep=(blocked,)))
    if event == EVENT_AWAITING_MERGE:
        return ([awaiting_merge], cleared(keep=(awaiting_merge,)))
    if event == EVENT_QUEUE:
        if current & (states - {queue}):
            return ([], [])
        return ([queue], [])
    if event == EVENT_READY:
        stale = [needs_detail] if needs_detail in current else []
        started = current & (states - {queue})
        if started:
            return ([], stale + ([queue] if queue in current else []))
        return ([queue], stale)
    if event == EVENT_CLEAR_NEEDS_DETAIL:
        return ([], [needs_detail] if needs_detail in current else [])
    if event == EVENT_NEEDS_DETAIL:
        return ([needs_detail], cleared(keep=(needs_detail,)))
    if event == EVENT_UNBLOCK_FIX_NEEDED:
        return ([fix_needed], cleared(keep=(fix_needed,)))
    if event == EVENT_UNBLOCK_QUEUE:
        return ([queue], cleared(keep=(queue,)))
    if event == EVENT_EPIC:
        # The scan label is the receipt's retry marker: it goes LAST.
        return ([table.name("epic")], cleared(keep=(needs_detail,)))
    if event == EVENT_CLOSED_WITHOUT_PR:
        return ([], cleared())
    raise ValueError(f"unknown delivery event: {event!r}")


def has_delivery_state(current_labels,
                       ready_label: str | None = None) -> bool:
    """True when the labels carry a delivery state, not just the queue
    entry: any lifecycle state other than the queue label, terminals
    included. The CI triage's `Fixes #N` ownership lookup (Issue #1786).
    """
    table = label_data.active()
    return bool(
        set(current_labels)
        & (table.lifecycle_states() - {queue_label(ready_label)})
    )


def is_pickup_eligible(current_labels,
                       ready_label: str | None = None) -> bool:
    """True when the Issue is fresh-ready: in the queue label's role and in
    no OTHER delivery state (the ready scan's code-layer guard, Issue
    #93/#101). The queue name is the repository's resolved one (data,
    never a constant) and the "other delivery state" answer is
    `has_delivery_state`'s single decision (Issue #1795), never a second
    set expression here.
    """
    current = set(current_labels)
    if queue_label(ready_label) not in current:
        return False
    return not has_delivery_state(current, ready_label)


def is_resumable(current_labels) -> bool:
    """True when the Issue is in an opened-PR state awaiting review or the
    next review session. The in-progress label alone is NOT resumable: an
    implement-phase Issue has neither opened-PR label (the in-flight
    restart scan handles it separately).
    """
    table = label_data.active()
    current = set(current_labels)
    return (
        table.name("pr_opened") in current
        or table.name("fix_needed") in current
        or table.name("awaiting_merge") in current
    )


def needs_human_intervention(current_labels) -> bool:
    """True when the Issue is terminally blocked (the blocked role): it
    needs a human decision before any automatic resume."""
    return label_data.active().name("blocked") in set(current_labels)
