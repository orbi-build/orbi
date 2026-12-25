"""Delivery insights: find reworked Orbi deliveries and judge why (Issues #2603, #2608).

`orbi insights --dry-run` is a read-only maintainer command. It considers
Orbi deliveries merged in the last 4 weeks and at least 14 days old,
detects later first-parent changes that rework the delivery's lines with
git only (`orbi.insights_diff`), then has the review model judge every
reworked delivery once (`orbi.insights_judge`). Verdicts are cached under
`<deploy_home>/.orbi/insights/`; a second run does not start a session for
a delivery already judged.

Without `--dry-run` the judged verdicts continue into the proposal path
(`orbi.insights_proposal`): one grouping session per run, one drafted
proposal Issue per cause that reworked at least 2 different deliveries
across at least 2 different later changes, and the week's report Epic
they are attached to. `--dry-run` stops after judging, so it records no
GitHub write at all.

`--json` only changes the output format: it adds `week`, `report`,
`proposals`, `session_dirs` and `groups` (the per-cause decision the
report is rendered from, so a run that filed nothing still says why) to
the judgment result and its `counts`.

The merged-PR list deliberately does NOT ask for `--json commits`: one
per-PR commit connection multiplies into GitHub's 500,000-node GraphQL
budget, and `gh pr list --limit 50 --json commits` already fails on
orbi-build/orbi with "requesting up to 505,050 possible nodes". A
delivery's commits are resolved per delivery instead (`delivery_shas`).
"""
from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from orbi import (
    gh_rate_limit, github, insights_cache, insights_proposal,
    issue_material, json_output, timestamps,
)
from orbi.closing_references import local_closing_issue
from orbi.gitops import fetch_base_ref, is_delivery_branch
from orbi.insights_diff import delivery_diff, find_rework
from orbi.insights_judge import (
    INSIGHTS_CATEGORIES,
    INSIGHTS_FAILURE_LIMIT,
    INSIGHTS_SESSION_ERRORS,
    insights_session_name,
    judge_delivery,
    parse_verdicts,
)
from orbi.journal import event, run_command
from orbi.repo_config import merged_repo_language

INSIGHTS_VERSION = 1  # bumped whenever this document's shape changes.
WINDOW_DAYS = 28
MIN_AGE_DAYS = 14
MAX_EVIDENCE_CHARS = 60_000
PULL_REQUEST_LIMIT = 500
DELIVERY_PR_FIELDS = (
    "number,title,body,url,headRefName,baseRefName,mergedAt,mergeCommit,"
    "closingIssuesReferences"
)


@dataclass(frozen=True)
class Delivery:
    number: int
    issue_number: int
    title: str
    body: str
    url: str
    merged_at: datetime
    merge_commit: str


def _time(value: object, what: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError(f"delivery {what} is missing")
    parsed = timestamps.parse(value)
    if parsed is None:
        raise ValueError(f"delivery {what} is malformed: {value!r}")
    return parsed


def _json_items(raw: str) -> list:
    """Parse one JSON array or the pages `gh api --paginate` prints."""
    decoder = json.JSONDecoder()
    items: list = []
    index = 0
    while index < len(raw):
        while index < len(raw) and raw[index].isspace():
            index += 1
        if index >= len(raw):
            break
        value, index = decoder.raw_decode(raw, index)
        if isinstance(value, list):
            items.extend(value)
        else:
            items.append(value)
    return items


def list_pull_requests(repo: str) -> list[dict]:
    items = github.list_pull_requests(
        repo, state="merged", json_fields=DELIVERY_PR_FIELDS,
        limit=PULL_REQUEST_LIMIT,
    )
    if not all(isinstance(item, dict) for item in items):
        raise ValueError("merged pull-request list must be JSON objects")
    return items


def _closing_issue(pr: dict, repo: str) -> int:
    references = pr.get("closingIssuesReferences")
    if references is None:
        return int(pr["number"])
    if not isinstance(references, list):
        raise ValueError("delivery closingIssuesReferences is malformed")
    for reference in references:
        try:
            number = local_closing_issue(repo, reference)
        except ValueError:
            continue
        if number is not None:
            return number
    return int(pr["number"])


def _merge_sha(pr: dict) -> str:
    merge = pr.get("mergeCommit")
    merge_sha = merge.get("oid") if isinstance(merge, dict) else None
    if not isinstance(merge_sha, str) or not merge_sha:
        raise ValueError(f"delivery PR #{pr.get('number')} has no merge commit")
    return merge_sha


def _commit_shas(commits: object, merge_sha: str) -> frozenset[str]:
    """The delivery's SHAs from one PR's `gh pr view --json commits` list."""
    if not isinstance(commits, list):
        raise ValueError("delivery pull request has no commit list")
    shas = {merge_sha}
    for commit in commits:
        oid = commit.get("oid") if isinstance(commit, dict) else None
        if not isinstance(oid, str) or not oid:
            raise ValueError("delivery commit list is malformed")
        shas.add(oid)
    return frozenset(shas)


def delivery_from_pr(pr: dict, repo: str) -> Delivery:
    number = pr.get("number")
    if not isinstance(number, int):
        raise ValueError("delivery pull request has no number")
    title = pr.get("title")
    body = pr.get("body")
    url = pr.get("url")
    return Delivery(
        number=number,
        issue_number=_closing_issue(pr, repo),
        title=title if isinstance(title, str) else "",
        body=body if isinstance(body, str) else "",
        url=url if isinstance(url, str) else
        f"https://github.com/{repo}/pull/{number}",
        merged_at=_time(pr.get("mergedAt"), "mergedAt"),
        merge_commit=_merge_sha(pr),
    )


def select_deliveries(pull_requests: list[dict], repo: str,
                      now: datetime) -> list[Delivery]:
    """Deliveries merged in the last 4 weeks and at least 14 days old."""
    oldest = now - timedelta(days=WINDOW_DAYS)
    newest = now - timedelta(days=MIN_AGE_DAYS)
    kept: list[Delivery] = []
    for pr in pull_requests:
        head = pr.get("headRefName")
        if not isinstance(head, str) or not is_delivery_branch(repo, head):
            continue
        delivery = delivery_from_pr(pr, repo)
        if oldest <= delivery.merged_at <= newest:
            kept.append(delivery)
    return sorted(kept, key=lambda item: item.merged_at)


def delivery_shas(repo_dir: Path, repo: str,
                  delivery: Delivery) -> frozenset[str]:
    """Every commit that is part of one delivery, for `git blame`.

    A merge merge's branch commits are exactly `merge^1..merge`, so git
    answers without a GitHub read. A squash or rebase merge puts them on
    the first-parent line, where only the PR's own commit list can name
    them. The delivery always includes its merge commit.
    """
    parents = run_command(
        ["git", "rev-list", "--parents", "-n", "1", delivery.merge_commit],
        cwd=repo_dir,
    ).split()[1:]
    if len(parents) > 1:
        branch = run_command(
            ["git", "rev-list",
             f"{delivery.merge_commit}^1..{delivery.merge_commit}"],
            cwd=repo_dir,
        ).split()
        return frozenset({delivery.merge_commit, *branch})
    # `github.pr_view` owns the shape check (a non-object fails fast there).
    pr = github.pr_view(delivery.number, "number,commits", repo=repo)
    return _commit_shas(pr.get("commits"), delivery.merge_commit)


def base_reference(repo_dir: Path, base_branch: str) -> str:
    """The local ref the insights window is read from."""
    for ref in (f"origin/{base_branch}", base_branch):
        result = run_command(
            ["git", "rev-parse", "--verify", "--quiet", ref],
            cwd=repo_dir, check=False,
        )
        if getattr(result, "returncode", 1) == 0:
            return ref
    raise ValueError(f"base branch not found: {base_branch}")


def delivery_issue(delivery: Delivery, repo: str) -> dict:
    if delivery.issue_number == delivery.number:
        return {
            "number": delivery.number, "title": delivery.title,
            "body": delivery.body, "url": delivery.url,
        }
    issue = github.issue_view(
        delivery.issue_number, "number,title,body,url", repo=repo,
    )
    if not isinstance(issue, dict) or issue.get("number") != \
            delivery.issue_number:
        raise ValueError("delivery Issue evidence is malformed")
    return issue


def _later_change_issue_text(repo: str, number: int) -> str:
    """The Issue a later change was made for, as judge evidence (#2649).

    The judge could not tell why a later change was made: an Orbi PR
    description is one line ("Fixes #N ... Built by Orbi from Issue #N"),
    so later changes made for a different goal were labelled ticket
    defects and became proposal Issues. The closing reference is read with
    the same rule a delivery uses (`_closing_issue`) and the Issue is
    rendered by the one Issue text renderer.

    A failed read is no evidence, never a failed judgment: the change
    keeps the PR title and description it has always carried. A primary
    rate limit is not a failed read of the evidence, it is a refused
    read: no retry succeeds before the reset, so it ends the run at that
    read instead of continuing and caching judgments without the Issue
    (Issue #2757).
    """
    try:
        closing = github.pr_view(
            number, "closingIssuesReferences", repo=repo,
        )
        issue_number = _closing_issue({"number": number, **closing}, repo)
        if issue_number == number:
            return ""
        issue = github.issue_view(
            issue_number, "number,title,body", repo=repo,
        )
        if issue.get("number") != issue_number:
            raise ValueError("later change Issue evidence is malformed")
    except gh_rate_limit.GitHubRateLimited:
        raise
    except (subprocess.CalledProcessError, ValueError) as exc:
        event(
            "insights_change_issue_unreadable", level=logging.WARNING,
            repo=repo, pr=number, error=str(exc),
        )
        return ""
    return issue_material.text(issue)


def _change_text(repo_dir: Path, repo: str, item: dict) -> dict:
    commit = item["commit"]
    raw = github.run_gh_read_command([
        "gh", "api", f"repos/{repo}/commits/{commit}/pulls", "--paginate",
    ])
    pull_requests = [
        pr for pr in _json_items(raw)
        if isinstance(pr, dict) and isinstance(pr.get("number"), int)
    ]
    if pull_requests:
        pr = pull_requests[0]
        number = pr["number"]
        title = pr.get("title") if isinstance(pr.get("title"), str) else ""
        body = pr.get("body") if isinstance(pr.get("body"), str) else ""
        text = f"Pull request #{number}: {title}"
        if body:
            text = f"{text}\n\n{body}"
        issue_text = _later_change_issue_text(repo, number)
        if issue_text:
            text = (
                f"{text}\n\nIssue this later change was made for:\n\n"
                f"{issue_text}"
            )
        return {
            **item, "change_id": str(number), "text": text,
            "url": f"https://github.com/{repo}/pull/{number}",
        }
    message = run_command(
        ["git", "show", "-s", "--format=%B", commit], cwd=repo_dir,
    ).strip()
    change_id = commit[:8]
    return {
        **item, "change_id": change_id,
        "text": f"Commit {change_id}: {message}",
        "url": f"https://github.com/{repo}/commit/{commit}",
    }


_TRUNCATION_MARKER = "\n[truncated]\n"


def _cut(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[:max(0, limit - len(_TRUNCATION_MARKER))] + _TRUNCATION_MARKER


def _full_evidence(issue_text: str, delivery_patch: str,
                   changes: list[dict]) -> str:
    """The evidence when every piece fits one judgment session."""
    blocks = [
        f"# Delivery Issue\n\n{issue_text}",
        f"# Delivery diff on the base branch\n\n{delivery_patch}",
    ]
    for change in changes:
        blocks.append(
            f"# Later change {change['change_id']}\n\n{change['text']}\n\n"
            f"## Diff on the delivery's files\n\n{change['diff']}"
        )
    return "\n\n".join(blocks)


def build_evidence(issue_text: str, delivery_patch: str, changes: list[dict],
                   max_chars: int = MAX_EVIDENCE_CHARS) -> str:
    """The evidence a judgment session receives.

    A small case carries the whole delivery diff and every later change.
    An oversized case keeps the hunks that touch delivery lines first
    (one block per change), then spends the remaining budget on the
    delivery diff, so the one piece that explains the judgment is never
    the piece truncation removes. The Issue text is only background: it
    gets at most a third of the budget, so a very long ticket can never
    crowd the hunks out of the evidence entirely.
    """
    full = _full_evidence(issue_text, delivery_patch, changes)
    if len(full) <= max_chars:
        return full
    separator = "\n\n"
    issue_share = max(1, max_chars // 3)
    parts = [f"# Delivery Issue\n\n{_cut(issue_text, issue_share)}"]
    remaining = max_chars - len(parts[0])
    for change in changes:
        # The hunk leads its block: a long later-change text (a PR body or
        # the Issue it was made for) must never truncate the one piece
        # that explains the judgment (#2649).
        block = (
            f"# Later change {change['change_id']}\n\n"
            f"## Diff on the delivery's files\n\n{change['touched_diff']}\n\n"
            f"{change['text']}"
        )
        # The separator is spent too: the joined evidence must stay
        # within the budget, and _cut needs room for its marker.
        if remaining <= len(separator) + len(_TRUNCATION_MARKER):
            break
        kept = _cut(block, remaining - len(separator))
        parts.append(kept)
        remaining -= len(kept) + len(separator)
    if remaining > 80:
        header = "# Delivery diff on the base branch\n\n"
        parts.append(
            f"{header}"
            f"{_cut(delivery_patch, remaining - len(separator) - len(header))}"
        )
    return separator.join(parts)


def evidence_batches(issue_text: str, delivery_patch: str,
                     changes: list[dict],
                     max_chars: int = MAX_EVIDENCE_CHARS,
                     ) -> list[tuple[list[dict], str]]:
    """Split the later changes into session-sized evidence (Issue #2645).

    Changes stay in order. A batch grows while its untouched evidence fits
    the budget; the change that no longer fits starts the next batch. So
    only a change that cannot fit a session even alone reaches
    `build_evidence`'s truncation, which keeps its id and touched hunk
    and cuts its text first.
    """
    batches: list[list[dict]] = []
    current: list[dict] = []
    for change in changes:
        candidate = [*current, change]
        if current and len(
                _full_evidence(issue_text, delivery_patch, candidate)
        ) > max_chars:
            batches.append(current)
            current = [change]
        else:
            current = candidate
    if current:
        batches.append(current)
    return [
        (batch, build_evidence(issue_text, delivery_patch, batch,
                               max_chars=max_chars))
        for batch in batches
    ]


def _cached_verdicts(entry: object, change_ids: list[str]) -> list[dict] | None:
    if not isinstance(entry, dict) or entry.get("status") not in (
            "judged", "unclear"):
        return None
    return parse_verdicts(
        {"verdicts": entry.get("verdicts")}, change_ids, cached=True,
    )


def _unclear_verdicts(change_ids: list[str], reason: str) -> list[dict]:
    return [{
        "change": change_id, "category": "unclear", "reason": reason,
        "root_cause": None, "ticket_quote": None, "rule_suggestion": None,
    } for change_id in change_ids]


def _report_change(change: dict, verdict: dict | None) -> dict:
    item = {
        "change": change["change_id"], "commit": change["commit"],
        "url": change["url"],
        "category": None, "reason": None, "root_cause": None,
        "ticket_quote": None, "rule_suggestion": None,
    }
    if verdict is not None:
        item.update({key: verdict.get(key) for key in (
            "category", "reason", "root_cause", "ticket_quote",
            "rule_suggestion",
        )})
    return item


def _judgment_entry(config, repo, delivery, changes, raw_patch, *,
                    language_code, session_root, cached,
                    max_evidence_chars,
                    sessions: list[str]) -> tuple[dict, list[dict] | None]:
    """The cached or fresh judgment of one reworked delivery."""
    change_ids = [change["change_id"] for change in changes]
    entry = cached.get(str(delivery.number))
    verdicts = _cached_verdicts(entry, change_ids)
    if verdicts is not None:
        return entry, verdicts
    issue = delivery_issue(delivery, repo)
    batches = evidence_batches(
        issue_material.text(issue), raw_patch, changes,
        max_chars=max_evidence_chars,
    )
    try:
        verdicts: list[dict] = []
        for part, (batch, evidence) in enumerate(batches, start=1):
            sessions.append(str(
                Path(session_root) / insights_session_name(
                    delivery.issue_number, part,
                )
            ))
            verdicts.extend(judge_delivery(
                issue, [change["change_id"] for change in batch], evidence,
                language_code=language_code, config=config,
                repo=repo, session_root=session_root, part=part,
            ))
        return {"status": "judged", "failures": 0, "verdicts": verdicts}, verdicts
    except INSIGHTS_SESSION_ERRORS as exc:
        failures = (
            int(entry.get("failures") or 0) if isinstance(entry, dict) else 0
        ) + 1
        event(
            "insights_judgment_failed", level=logging.WARNING,
            repo=repo, pr=delivery.number, failures=failures, error=str(exc),
        )
        if failures >= INSIGHTS_FAILURE_LIMIT:
            verdicts = _unclear_verdicts(
                change_ids,
                "judgment failed three times; recorded as unclear",
            )
            return {
                "status": "unclear", "failures": failures,
                "verdicts": verdicts,
            }, verdicts
        return {"status": "failed", "failures": failures, "verdicts": []}, None


def run_insights(config, *, repo: str,
                 now: datetime | None = None,
                 max_evidence_chars: int = MAX_EVIDENCE_CHARS,
                 dry_run: bool = False) -> dict:
    """Find reworked deliveries, judge them once, and return the result.

    `dry_run` stops after the judgment: grouping and drafting exist only to
    file a proposal, so a dry run starts no grouping or drafting session
    and records no GitHub write.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    cache_file = insights_cache.cache_path(config.deploy_home, repo)
    cache = insights_cache.load(cache_file)
    cached = cache["deliveries"]
    session_root = insights_cache.session_dir(config.deploy_home, repo)
    language_code = merged_repo_language(config, repo)
    # Read the base branch as GitHub has it NOW (Issue #2616). Only a
    # delivery or a merge fetches the deployment checkout, so on an idle
    # repository `origin/<base>` is as old as the last one and a change
    # merged since would never be found. Fetching is a read, so
    # `--dry-run` fetches too; a failed fetch fails the run instead of
    # judging a stale branch.
    fetch_base_ref(config.repo_dir, config.base_branch)
    base = base_reference(config.repo_dir, config.base_branch)
    reports: list[dict] = []
    sessions: list[str] = []
    for delivery in select_deliveries(list_pull_requests(repo), repo, now):
        shas = set(delivery_shas(config.repo_dir, repo, delivery))
        raw_patch, _ = delivery_diff(
            config.repo_dir, delivery.merge_commit, shas,
        )
        changes = [
            _change_text(config.repo_dir, repo, item)
            for item in find_rework(
                config.repo_dir, delivery.merge_commit,
                shas, delivery.merged_at, base,
            )
        ]
        report = {
            "pr": delivery.number, "issue": delivery.issue_number,
            "title": delivery.title, "url": delivery.url,
            "merged_at": delivery.merged_at.isoformat(),
            "reworked": bool(changes), "changes": [],
            "judgment": "not_reworked",
        }
        if changes:
            entry, verdicts = _judgment_entry(
                config, repo, delivery, changes, raw_patch,
                language_code=language_code, session_root=session_root,
                cached=cached, max_evidence_chars=max_evidence_chars,
                sessions=sessions,
            )
            cached[str(delivery.number)] = entry
            by_change = {
                verdict["change"]: verdict for verdict in verdicts or []
            }
            report["changes"] = [
                _report_change(change, by_change.get(change["change_id"]))
                for change in changes
            ]
            report["judgment"] = (
                "unclear" if entry.get("status") == "unclear"
                else "judged" if verdicts is not None else "failed"
            )
        reports.append(report)
    insights_cache.save(cache_file, cache)
    counts = {category: 0 for category in INSIGHTS_CATEGORIES}
    for report in reports:
        for change in report["changes"]:
            if change["category"] in counts:
                counts[change["category"]] += 1
    result = {
        "repo": repo, "generated_at": now.isoformat(),
        "week": insights_proposal.week_key(now),
        "deliveries": reports, "counts": counts,
        "report": None, "proposals": [], "groups": [],
        "session_dirs": sessions,
    }
    if dry_run:
        return result
    verdicts = insights_proposal.proposal_verdicts(reports)
    if not verdicts:
        return result
    report, proposals, decisions = insights_proposal.run_proposals(
        config, repo, now=now, verdicts=verdicts, counts=counts,
        deliveries=len(reports),
        reworked=sum(1 for item in reports if item["reworked"]),
        language_code=language_code, session_root=session_root,
        sessions=sessions,
    )
    result.update(
        report=report, proposals=proposals,
        groups=insights_proposal.group_summaries(decisions),
    )
    return result


def render_text(result: dict) -> str:
    counts = result["counts"]
    lines = [
        f"repo={result['repo']}",
        f"deliveries={len(result['deliveries'])}",
        f"reworked={sum(1 for item in result['deliveries'] if item['reworked'])}",
    ]
    for item in result["deliveries"]:
        lines.append(
            f"PR #{item['pr']} (Issue #{item['issue']}) merged="
            f"{item['merged_at']} reworked={str(item['reworked']).lower()}"
        )
        for change in item["changes"]:
            if change["category"] is None:
                lines.append(
                    f"  {change['change']} judgment failed; retried on the "
                    "next run"
                )
                continue
            lines.append(
                f"  {change['change']} {change['category']}: "
                f"{change['reason']}"
            )
            for key in ("root_cause", "ticket_quote", "rule_suggestion"):
                if change[key]:
                    lines.append(f"    {key}: {change[key]}")
    lines.append(
        "counts " + " ".join(
            f"{category}={counts[category]}"
            for category in INSIGHTS_CATEGORIES
        )
    )
    lines.append(f"week={result['week']}")
    lines.append(
        "report=" + (
            "-" if result["report"] is None else f"#{result['report']}"
        )
    )
    for proposal in result["proposals"]:
        lines.append(
            f"proposal=#{proposal['issue']} {proposal['title']}: "
            f"{proposal['why']}"
        )
    for group in result["groups"]:
        issue = "-" if group["issue"] is None else f"#{group['issue']}"
        lines.append(
            f"group={group['status']} verdicts={len(group['verdicts'])} "
            f"deliveries={len(group['deliveries'])} proposal={issue} "
            f"reason={group['reason'] or '-'}"
        )
    return "\n".join(lines)


def render_json(result: dict) -> str:
    """The result document in the shared --json format."""
    return json_output.render_document(INSIGHTS_VERSION, result)


def register_cli(subparsers, common) -> None:
    """Register `orbi insights` (kept here so cli_parser stays a dispatcher)."""
    parser = subparsers.add_parser(
        "insights", parents=[common],
        help="delivery insights: find Orbi deliveries later changes "
             "reworked, judge why and file a proposal under the week's "
             "report Epic",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="only read and judge: no GitHub write, no grouping session "
             "and no proposal",
    )
    json_output.register_json_argument(parser)
    parser.add_argument(
        "--repo", default=None,
        help="source repo (default: first configured source)",
    )
