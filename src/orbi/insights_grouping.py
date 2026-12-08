"""Group the delivery-insights verdicts into recurring causes (Issue #2608).

One review-role model session per `orbi insights` run reads every
`spec_gap` and `delivery_defect` verdict of the last 4 weeks plus the
proposal Issues the runner already filed, says which verdicts share ONE
cause, whether an existing proposal already covers it, and writes one
"why" sentence per group. The structured answer rides the shipped
`insights_groups` tool, the same tool-answer pattern as the verdict
session (`orbi.insights_judge`): the engine builds the evidence and the
strict reading, the session only decides.

The model never decides the delivery count: `orbi.insights_proposal`
reads the group's verdicts back into their deliveries, so "a cause in 2
different deliveries" is a fact of the evidence, never a model claim.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from orbi import issue_material
from orbi.journal import new_run_id, set_run_id
from orbi.pi_command import ROLE_REVIEW
from orbi.pi_session import run_ticket_agent

INSIGHTS_GROUPS_EXTENSION = Path(__file__).resolve().parent.joinpath(
    "extensions", "insights_groups.ts",
)
INSIGHTS_GROUPS_ENV = "ORBI_INSIGHTS_GROUPS_OUT"
GROUPING_TIMEOUT_SECONDS = 600
GROUPING_TITLE = "Insights grouping"

# The two categories that can become a proposal; the other three verdicts
# never do (the design of Issue #2605).
PROPOSAL_CATEGORIES = ("spec_gap", "delivery_defect")

# A cause name is display text the engine also sorts by, so it is one flat
# machine token and never prose.
_CAUSE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")

_ZH = "Write every prose value in Simplified Chinese."
_EN = "Write every prose value in English."

GROUPING_SYSTEM_PROMPT = """You are Orbi's delivery-insights grouper.

An Orbi delivery is a pull request Orbi opened and merged for an Issue. A
later change on the base branch reworked it, and a judge has already said
why (the verdicts in the evidence). Several verdicts often share ONE
cause: the same ticket gap or the same delivery mistake, seen again in
another delivery.

Answer with the insights_groups tool, never in prose:
- Every verdict id in the evidence belongs to exactly one group.
- cause: a short kebab-case name of the shared cause.
- category: the category every verdict of the group carries. Never mix
  spec_gap and delivery_defect in one group: they become different
  proposals.
- why: one sentence naming the shared cause, the reason a person reads.
- covered_by: the number of an existing proposal from the evidence that
  already asks for the same change, omitted when none does.

An empty group list is the right answer when no two verdicts share a
cause. Never invent a verdict id and never repeat one. Call the
insights_groups tool exactly once; it is the only tool in this session
and the run ends with that call.
"""


def render_system_prompt(language_code: str) -> str:
    return f"{GROUPING_SYSTEM_PROMPT}\n{_ZH if language_code == 'zh' else _EN}\n"


class GroupingSessionError(RuntimeError):
    """The grouping session produced no usable answer (nothing is filed)."""


def _text(item: dict, key: str) -> str | None:
    value = item.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else None


def parse_groups(payload: object, verdict_ids: list[str],
                 proposal_numbers: tuple[int, ...]) -> list[dict] | None:
    """Read the tool's file into groups, or None when the answer is unusable.

    An empty group list is a usable answer (no two verdicts share a cause).
    Anything the engine cannot act on — an unknown or repeated verdict, a
    category that is not a proposal category, a missing "why", a
    `covered_by` naming no existing proposal — fails the whole answer:
    a half-read grouping is never filed.
    """
    if not isinstance(payload, dict):
        return None
    raw = payload.get("groups")
    if not isinstance(raw, list):
        return None
    known = set(verdict_ids)
    seen: set[str] = set()
    groups: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        cause = _text(item, "cause")
        category = item.get("category")
        why = _text(item, "why")
        verdicts = item.get("verdicts")
        covered_by = item.get("covered_by")
        if (cause is None or _CAUSE_RE.match(cause) is None
                or category not in PROPOSAL_CATEGORIES or why is None
                or not isinstance(verdicts, list) or not verdicts):
            return None
        if covered_by is not None and (
                isinstance(covered_by, bool) or not isinstance(covered_by, int)
                or covered_by not in proposal_numbers):
            return None
        for verdict_id in verdicts:
            if (not isinstance(verdict_id, str) or verdict_id not in known
                    or verdict_id in seen):
                return None
            seen.add(verdict_id)
        groups.append({
            "cause": cause, "category": category,
            "verdicts": list(verdicts), "why": why,
            "covered_by": covered_by,
        })
    return groups


def group_verdicts(evidence: str, verdict_ids: list[str],
                   proposal_numbers: tuple[int, ...], *,
                   language_code: str, config, repo: str,
                   session_root: Path) -> list[dict]:
    """Run one review-role session and return its groups.

    The out file is removed first, so an answer from an earlier attempt is
    never read as this session's answer. The session mints and binds its
    own run id, exactly like the verdict session: a model session is a
    run-scoped attempt whose journal lines carry the `[run_id]` prefix.
    """
    session_dir = Path(session_root) / "grouping"
    session_dir.mkdir(parents=True, exist_ok=True)
    out_path = session_dir / "groups.json"
    out_path.unlink(missing_ok=True)
    run_id = new_run_id()
    set_run_id(run_id)
    run_ticket_agent(
        {"number": issue_material.NOT_CREATED, "title": GROUPING_TITLE,
         "body": ""},
        config, repo,
        run_id=run_id,
        role=ROLE_REVIEW,
        session_dir=session_dir,
        system_prompt=render_system_prompt(language_code),
        context=evidence,
        timeout=GROUPING_TIMEOUT_SECONDS,
        extension=INSIGHTS_GROUPS_EXTENSION,
        env={INSIGHTS_GROUPS_ENV: str(out_path)},
    )
    if not out_path.is_file():
        raise GroupingSessionError(
            "the grouping session ended without calling insights_groups"
        )
    try:
        payload = json.loads(out_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GroupingSessionError(
            f"the insights grouping file is unreadable: {exc}"
        ) from exc
    groups = parse_groups(payload, verdict_ids, proposal_numbers)
    if groups is None:
        raise GroupingSessionError(
            "the insights grouping does not answer the evidence"
        )
    return groups


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}\n[truncated]"


def grouping_evidence(verdicts: list[dict], proposals: list[dict]) -> str:
    """The evidence one grouping session receives.

    Each verdict names its delivery, its later change (both with permanent
    links) and the judge's sentence, so a shared cause is readable without
    another GitHub read. The proposals the runner already filed follow,
    with the body that says what they ask for: that text is what the
    session compares a cause against.
    """
    lines = ["# Verdicts of the last 4 weeks", ""]
    for verdict in verdicts:
        lines.extend((
            f"- id={verdict['id']} category={verdict['category']}",
            f"  delivery: {verdict['delivery']}",
            f"  change: {verdict['url']}",
            f"  why: {verdict['reason']}",
            f"  root_cause: {verdict['root_cause'] or '-'}",
            f"  ticket_quote: {verdict['ticket_quote'] or '-'}",
            f"  rule: {verdict['rule_suggestion'] or '-'}",
        ))
    lines.extend(("", "# Proposals the runner already filed", ""))
    if not proposals:
        lines.append("- none")
    for proposal in proposals:
        lines.extend((
            f"- number={proposal['number']} title={proposal['title']} "
            f"state={proposal['state']}",
            f"  body: {_cut(proposal.get('body') or '', 1200)}",
        ))
    return "\n".join(lines)
