"""One open-Issue read per tick, partitioned in memory (Issue #2743).

An idle tick used to issue thirteen `gh issue list` reads over the same
open-Issue set: four label lists, eight searches and the open-Epic sweep.
This module is the ONE read. It lists the open Issues carrying any delivery
label (windowed 200/400/800/1000 as Issue #2488 established) and exposes
in-memory partitions with the same labels, exclusions, Milestone scope,
candidate order and per-scan limit each former query had.

The read is cached per repository and tick through `orbi.tick_reads`. Any
failed window poisons the whole read: every later partition raises the same
failure instead of returning a half-built list, so pickup can never claim
from a partial read (the claim's existing fail-open / rate-limit path then
decides the tick).
"""
from __future__ import annotations

from collections.abc import Callable, Iterator

from orbi import delivery_labels, delivery_scene, tick_reads
from orbi import github

# The historical windowed read (Issue #2488): one window is the first
# `--limit 200` read; a full window widens 400 -> 800 -> 1000, GitHub's
# search ceiling.
SCAN_WINDOW = 200
SCAN_CEILING = 1000

# Superset of every field the former per-scan reads requested.
ISSUE_FIELDS = (
    "number,title,body,labels,blockedBy,author,milestone,state,url,updatedAt"
)


def delivery_label_names(dispatch_label: str | None = None) -> tuple[str, ...]:
    """Every platform label name that may make an open Issue a candidate.

    The resolved queue label is included (a repository may override it),
    together with every lifecycle state and routing marker. One read
    carrying any of these covers every partition. The priority (`p0`) and
    reserved `bug` labels are NOT query labels: an Issue carrying only one
    of them is in no partition, and including them would let unqueued
    Issues fill the 1,000 ceiling and push newer queued tickets out
    (Issue #2750). The ready tiers select those labels in memory on the
    queued Issues the read returns.
    """
    names = (
        delivery_labels.queue_label(dispatch_label),
        delivery_labels.IN_PROGRESS_LABEL,
        delivery_labels.PR_OPENED_LABEL,
        delivery_labels.FIX_NEEDED_LABEL,
        delivery_labels.MERGED_LABEL,
        delivery_labels.BLOCKED_LABEL,
        delivery_labels.AWAITING_MERGE_LABEL,
        delivery_labels.NEEDS_DETAIL_LABEL,
        delivery_labels.EPIC_LABEL,
        delivery_labels.RELEASE_LABEL,
        delivery_labels.CONTENT_ONLY_LABEL,
        delivery_labels.OPS_LABEL,
        delivery_labels.HUMAN_REVIEW_LABEL,
    )
    return tuple(dict.fromkeys(names))


def _scan_windows(fetch: Callable[[int], list[dict]]) -> Iterator[list[dict]]:
    """Yield one list query's candidates, one window at a time.

    A window carries only the candidates no earlier window returned
    (matched by `number`, a malformed item by itself), so a caller
    processing candidates as they arrive never handles one twice — not even
    when a wider window re-reads the same query in a different order, or
    after the caller closed one of them.
    """
    limit = SCAN_WINDOW
    seen: set = set()
    while True:
        items = fetch(limit)
        keys = [item.get("number") if isinstance(item, dict) else item
                for item in items]
        yield [item for item, key in zip(items, keys) if key not in seen]
        seen.update(keys)
        if len(items) < limit or limit >= SCAN_CEILING:
            return
        limit = min(limit * 2, SCAN_CEILING)


def _labels(issue: dict) -> frozenset[str]:
    return delivery_labels.label_name_set(issue)


def _milestone_title(issue: dict) -> str | None:
    milestone = issue.get("milestone")
    if not isinstance(milestone, dict):
        return None
    title = milestone.get("title")
    return title if isinstance(title, str) else None


class OpenIssueRead:
    """One repository's open delivery-labelled Issues, read once on demand."""

    def __init__(
        self, repo: str, *, dispatch_label: str | None = None,
        timeout: int | None = None,
    ) -> None:
        self.repo = repo
        self.dispatch_label = delivery_labels.queue_label(dispatch_label)
        self.timeout = timeout
        names = delivery_label_names(dispatch_label)
        self._search = f"label:{','.join(names)} sort:created-asc"
        self._issues: list[dict] = []
        self._seen: set = set()
        self._limit = SCAN_WINDOW
        self._complete = False
        self._error: Exception | None = None

    def _raise_if_failed(self) -> None:
        if self._error is not None:
            raise self._error

    def _load_next_window(self) -> None:
        self._raise_if_failed()
        try:
            items = github.list_issues(
                self.repo, state="open", search=self._search,
                json_fields=ISSUE_FIELDS, limit=self._limit,
                timeout=self.timeout,
            )
        except Exception as exc:
            self._error = exc
            raise
        keys = [
            item.get("number") if isinstance(item, dict) else item
            for item in items
        ]
        self._issues.extend(
            item for item, key in zip(items, keys)
            if not (key in self._seen)
        )
        self._seen.update(keys)
        if len(items) < self._limit or self._limit >= SCAN_CEILING:
            self._complete = True
        else:
            self._limit = min(self._limit * 2, SCAN_CEILING)

    def _all(self) -> list[dict]:
        """The complete read, oldest-created first (the query's sort)."""
        self._raise_if_failed()
        while not self._complete:
            self._load_next_window()
        return [issue for issue in self._issues if isinstance(issue, dict)]

    def _oldest_matching(
        self, predicate: Callable[[dict], bool], limit: int | None = None,
    ) -> list[dict]:
        matches: list[dict] = []
        for issue in self._all():
            if not predicate(issue):
                continue
            matches.append(issue)
            if limit is not None and len(matches) >= limit:
                break
        return matches

    def _newest_matching(
        self, predicate: Callable[[dict], bool], limit: int | None = None,
    ) -> list[dict]:
        matches = [
            issue for issue in reversed(self._all())
            if predicate(issue)
        ]
        return matches if limit is None else matches[:limit]

    # --- the thirteen former-list partitions -----------------------------

    def labelled(self, label: str, *, limit: int = 200) -> list[dict]:
        """Open Issues carrying `label`, newest first (label lists)."""
        return self._newest_matching(
            lambda issue: label in _labels(issue), limit=limit,
        )

    def epics(self) -> list[dict]:
        """Every open `ai-epic` Issue, newest first (the Epic sweep)."""
        return self._newest_matching(
            lambda issue: delivery_labels.EPIC_LABEL in _labels(issue),
        )

    def opened_pr_candidates(self, limit: int = 100) -> list[dict]:
        """The opened-PR resume scan: oldest first, first `limit`."""
        opened = {
            delivery_labels.FIX_NEEDED_LABEL,
            delivery_labels.PR_OPENED_LABEL,
        }
        excluded = {
            delivery_labels.BLOCKED_LABEL, delivery_labels.MERGED_LABEL,
        }
        return self._oldest_matching(
            lambda issue: bool(_labels(issue) & opened)
            and not (_labels(issue) & excluded),
            limit=limit,
        )

    def awaiting_merge_candidates(self, limit: int = 100) -> list[dict]:
        """The `ai-awaiting-merge` re-check: oldest first, first `limit`."""
        excluded = {
            delivery_labels.BLOCKED_LABEL, delivery_labels.MERGED_LABEL,
        }
        return self._oldest_matching(
            lambda issue: delivery_labels.AWAITING_MERGE_LABEL
            in _labels(issue)
            and not (_labels(issue) & excluded),
            limit=limit,
        )

    def in_progress_candidates(self, limit: int = 100) -> list[dict]:
        """The in-flight restart scan: newest first, first `limit`."""
        excluded = {
            delivery_labels.PR_OPENED_LABEL,
            delivery_labels.FIX_NEEDED_LABEL,
            delivery_labels.MERGED_LABEL,
            delivery_labels.BLOCKED_LABEL,
            delivery_labels.EPIC_LABEL,
        }
        return self._newest_matching(
            lambda issue: delivery_labels.IN_PROGRESS_LABEL
            in _labels(issue)
            and not (_labels(issue) & excluded),
            limit=limit,
        )

    def _ready_matches(
        self, *, extra_label: str | None = None,
        active_milestone: str | None = None, require_external_marker: bool = False,
        apply_milestone: bool = True,
    ) -> list[dict]:
        excluded = set(delivery_labels.delivery_state_exclusions())
        queue = self.dispatch_label

        def matches(issue: dict) -> bool:
            labels = _labels(issue)
            if queue not in labels or labels & excluded:
                return False
            if extra_label is not None and extra_label not in labels:
                return False
            if require_external_marker:
                body = issue.get("body")
                if not isinstance(body, str) or (
                    delivery_scene.EXTERNAL_PR_MARKER not in body
                ):
                    return False
            if (
                apply_milestone
                and active_milestone is not None
                and _milestone_title(issue) != active_milestone
            ):
                return False
            return True

        # The former ready queries never requested `url`; dropping it keeps
        # the exact Issue payload consumers (the status line) saw before.
        return [
            {key: value for key, value in issue.items() if key != "url"}
            for issue in self._oldest_matching(matches)
        ]

    def ready_candidates(
        self, active_milestone: str | None = None, *,
        tier_label: str | None = None,
    ) -> list[dict]:
        """One ordinary ready tier (p0, bug, plain), oldest first."""
        return self._ready_matches(
            extra_label=tier_label, active_milestone=active_milestone,
        )

    def release_candidates(
        self, active_milestone: str | None = None,
    ) -> list[dict]:
        """The release fallback candidates, oldest first."""
        return self._ready_matches(
            extra_label=delivery_labels.RELEASE_LABEL,
            active_milestone=active_milestone,
        )

    def external_candidates(self) -> list[dict]:
        """The milestone-free external-takeover candidates, oldest first."""
        return self._ready_matches(
            require_external_marker=True, apply_milestone=False,
        )

    def queue_candidates(self, *, limit: int = 1000) -> list[dict]:
        """Open Issues carrying the queue label (the idle diagnostic)."""
        return self.labelled(self.dispatch_label, limit=limit)


def open_issues(
    repo: str, *, dispatch_label: str | None = None,
    timeout: int | None = None,
) -> OpenIssueRead:
    """The tick's ONE open-Issue reader for `repo`."""
    queue = delivery_labels.queue_label(dispatch_label)
    return tick_reads.once(
        ("open_issues", repo, queue),
        lambda: OpenIssueRead(
            repo, dispatch_label=dispatch_label, timeout=timeout,
        ),
    )
