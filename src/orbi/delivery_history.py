"""Delivery attempt history reconstructed from one Issue's trusted comments.

The claim race already decides which started comment is still an open run
(`orbi.claim_race`); this module owns that ONE scan over the comment list
and reads the attempt history from it, so `orbi explain` and the claim race
never disagree about whether an account's run has ended (Issue #2690).

Facts come from the public comment markers in `docs/public-contracts.mdx`:
the run marker, the five canonical kinds, the `orbi:failure:v1` block with
its `reason_code`, the `orbi:scene:v1` block with its PR URL, and the
merged receipt rows. Historical English headings without a kind marker keep
the existing fallback; markers inside quoted or fenced text are not metadata.
"""
from __future__ import annotations

import dataclasses
import re

from orbi import failure, scene
from orbi.comment_kind import (
    COMMENT_KIND_FAILURE,
    COMMENT_KIND_MERGED,
    COMMENT_KIND_REQUEUED,
    COMMENT_KIND_REVIEW_ROUND,
    COMMENT_KIND_STARTED,
    comment_kind,
)
from orbi.comment_own import (
    COMMENT_KINDS, OWN_KIND_PROGRESS, own_comment_kind, run_marker_id,
)
from orbi.comment_trust import trusted_comments
from orbi.github import normalize_login
from orbi.progress import PROGRESS_HEADER, STARTED_HEADER

# The kinds that END an account's own started run (paired by ACCOUNT, never
# by run marker — the claim race's own rule, orbi.claim_race).
RUN_END_KINDS = frozenset({
    COMMENT_KIND_FAILURE, COMMENT_KIND_MERGED, COMMENT_KIND_REQUEUED,
})
_ENDING_NAMES = {
    COMMENT_KIND_FAILURE: "failed",
    COMMENT_KIND_MERGED: "merged",
    COMMENT_KIND_REQUEUED: "requeued",
}
_KIND_ONLY_RE = re.compile(r"\A<!-- orbi:comment=([a-z-]+) -->")
_FAILURE_HEADINGS = (
    "<!-- orbi:failure:v1 ",
    "Orbi: blocked",
    "Orbi: fix needed",
    "Orbi failed",
    "**Orbi: blocked",
    "**Orbi: fix needed",
)
_DETAILS_RE = re.compile(r"<details\b[^>]*>(.*?)</details>", re.DOTALL)
_ROW_RE = re.compile(r"^- ([A-Za-z_][A-Za-z0-9_]*)=(.+)$", re.MULTILINE)
_LEGACY_MERGED_RE = re.compile(r"^Orbi merged PR:\s+(\S+)", re.MULTILINE)
_LEGACY_ROUNDS_RE = re.compile(r"review_rounds=(\d+)")


@dataclasses.dataclass
class StartedRun:
    """One trusted started comment with its paired ending and liveness."""

    comment: dict
    account: str
    yielded: bool = False
    ending: dict | None = None
    live: bool = False
    window: list[dict] = dataclasses.field(default_factory=list)


def _with_comment_author(comment: dict) -> dict:
    if "author" in comment or not isinstance(comment.get("user"), dict):
        return comment
    return {**comment, "author": comment["user"]}


def _author_login(comment: dict) -> str | None:
    author = comment.get("author")
    login = author.get("login") if isinstance(author, dict) else None
    return login if isinstance(login, str) else None


def _comment_account(comment: dict) -> str:
    return normalize_login(comment["author"]["login"])


def run_comment_kind(body: object) -> str | None:
    """The run-scoped kind of one comment, with the English fallbacks.

    An unknown or malformed kind marker is never reinterpreted through the
    prose beside it; quoted or fenced markers do not open a run or end one.
    """
    if not isinstance(body, str) or not body.strip():
        return None
    kind = comment_kind(body)
    if kind is not None:
        return kind if kind in COMMENT_KINDS else None
    match = _KIND_ONLY_RE.match(body)
    if match is not None:
        kind = match.group(1)
        return kind if kind in COMMENT_KINDS else None
    if own_comment_kind(body) == OWN_KIND_PROGRESS:
        return None
    if run_marker_id(body) is None:
        first = body.strip().splitlines()[0]
        if first.startswith(_FAILURE_HEADINGS):
            return COMMENT_KIND_FAILURE
        return None
    if PROGRESS_HEADER in body:
        return None
    if STARTED_HEADER in body:
        return COMMENT_KIND_STARTED
    lines = body.splitlines()
    if any(line.startswith("Orbi review round ") for line in lines):
        return COMMENT_KIND_REVIEW_ROUND
    if any(line.startswith(_FAILURE_HEADINGS) for line in lines):
        return COMMENT_KIND_FAILURE
    if any(line.startswith("Orbi merged PR:") for line in lines):
        return COMMENT_KIND_MERGED
    if any(line.startswith("Orbi re-queued this Issue automatically")
           for line in lines):
        return COMMENT_KIND_REQUEUED
    return None


def scan_started_runs(
    comments: list[dict], *, repo: str, require_trust: bool = True,
) -> list[StartedRun]:
    """Every started run in order, paired with its same-account ending.

    The scan is the claim race's ONE rule: a later ending kind of the same
    account ends its preceding started run, another account's ending never
    does, a start posted while another account's run is live is yielded
    (never live), and `live` marks the run the claim race still holds open
    at the end of the list.
    """
    normalized = [_with_comment_author(comment) for comment in comments]
    accounts = (
        trusted_comments(normalized, repo=repo) if require_trust
        else [comment for comment in normalized
              if _author_login(comment) is not None]
    )
    runs: list[StartedRun] = []
    live: dict[str, int] = {}
    latest: dict[str, int] = {}
    for comment in accounts:
        body = comment.get("body")
        kind = run_comment_kind(body)
        account = _comment_account(comment)
        if kind == COMMENT_KIND_STARTED:
            yielded = any(account != other for other in live)
            run = StartedRun(
                comment=comment, account=account, yielded=yielded,
            )
            run.window.append(comment)
            index = len(runs)
            runs.append(run)
            latest[account] = index
            if not yielded:
                live[account] = index
            continue
        if kind in RUN_END_KINDS:
            live.pop(account, None)
        index = latest.get(account)
        if index is None:
            continue
        runs[index].window.append(comment)
        if kind in RUN_END_KINDS:
            runs[index].ending = comment
    for index in live.values():
        runs[index].live = True
    return runs


def _merged_facts(body: str) -> tuple[str | None, int | None]:
    """The merged receipt's PR URL and review rounds, or None facts."""
    if comment_kind(body) is None:
        url = _LEGACY_MERGED_RE.search(body)
        rounds = _LEGACY_ROUNDS_RE.search(body)
        return (
            url.group(1) if url else None,
            int(rounds.group(1)) if rounds else None,
        )
    blocks = _DETAILS_RE.findall(body)
    if len(blocks) != 1:
        return None, None
    rows: dict[str, str] = {}
    for key, value in _ROW_RE.findall(blocks[0]):
        if key in rows:
            return None, None
        rows[key] = value
    raw_rounds = rows.get("review_rounds")
    return (
        rows.get("pr_url"),
        int(raw_rounds) if raw_rounds is not None else None,
    )


def _latest_scene_pr(window: list[dict]) -> str | None:
    """The latest scene block's PR URL within one attempt."""
    pr_url = None
    for comment in window:
        parsed = scene.parse(comment.get("body"))
        if parsed is not None:
            pr_url = parsed.pr_url
    return pr_url


def delivery_attempts(comments: list[dict], *, repo: str) -> list[dict]:
    """The Issue's delivery attempts, oldest first (the public JSON list)."""
    attempts: list[dict] = []
    for run in scan_started_runs(comments, repo=repo, require_trust=True):
        body = run.comment.get("body")
        reason_code = None
        pr_url = None
        review_rounds = None
        if run.yielded:
            ended = "yielded"
        elif run.ending is None:
            ended = None
        else:
            ending_body = run.ending.get("body")
            ending_kind = run_comment_kind(ending_body)
            ended = _ENDING_NAMES[ending_kind]
            if ending_kind == COMMENT_KIND_FAILURE:
                record = failure.parse(ending_body)
                reason_code = None if record is None else record.reason_code
            elif ending_kind == COMMENT_KIND_MERGED:
                pr_url, review_rounds = _merged_facts(ending_body)
        if not run.yielded and pr_url is None:
            pr_url = _latest_scene_pr(run.window)
        attempts.append({
            "by": run.account,
            "run_id": run_marker_id(body),
            "started_at": run.comment.get("createdAt"),
            "ended": ended,
            "reason_code": reason_code,
            "pr_url": pr_url,
            "review_rounds": review_rounds,
        })
    return attempts
