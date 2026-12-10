"""Model judgment of one reworked delivery (Issue #2603).

The engine builds the evidence itself and asks the review model one
structured question through the shipped `insights_verdict` tool, the same
answer path the clarification gate uses. This module owns the prompt, the
session call and the strict reading of the tool's file; the pure rework
evidence stays in `orbi.insights`.

The session reuses `orbi.pi_session.run_ticket_agent`, gains no new
launcher, and runs with the review role's model and its own persistent
session directory (under the insights cache) so usage can be counted
later. A timeout, a failed start, a missing answer or an unusable answer
is `InsightsSessionError`; the caller counts it and retries later.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from orbi.journal import new_run_id, set_run_id
from orbi.pi_command import ROLE_REVIEW
from orbi.pi_session import run_ticket_agent

INSIGHTS_EXTENSION = Path(__file__).resolve().parent.joinpath(
    "extensions", "insights_verdict.ts",
)
INSIGHTS_VERDICT_ENV = "ORBI_INSIGHTS_OUT"
INSIGHTS_TIMEOUT_SECONDS = 600
# A session that fails three times is recorded as unclear and not retried.
INSIGHTS_FAILURE_LIMIT = 3

INSIGHTS_CATEGORIES = (
    "spec_gap", "delivery_defect", "evolution", "unclear",
)
# Issue #2655 merged `requirement_change` into `evolution`: a verdict an
# earlier version wrote into the cache keeps the old name, so reading the
# cache accepts it as `evolution`. The judge itself never offers it.
LEGACY_CATEGORIES = {"requirement_change": "evolution"}
# The categories that must explain the ticket itself.
TICKET_CATEGORIES = frozenset({"spec_gap", "delivery_defect"})

INSIGHTS_SESSION_ERRORS = (
    subprocess.SubprocessError, OSError, ValueError, RuntimeError,
)

_ZH = "Write every prose value in Simplified Chinese."
_EN = "Write every prose value in English."

INSIGHTS_SYSTEM_PROMPT = """You are Orbi's delivery-insights judge.

An Orbi delivery is a pull request Orbi opened and merged for an Issue.
Later changes on the base branch have touched lines that delivery wrote.
For every later change in the evidence, decide WHY the later change
reworked the delivery, and answer with exactly one verdict per change.

Categories:
- spec_gap: the delivery's Issue was missing or wrong, and the delivery
  followed it. The later change repairs a defect of the ticket.
- delivery_defect: the delivery's Issue was clear, and the delivery
  missed what it asked for.
- evolution: a refactor, consolidation or ordinary improvement, or a
  requirement that changed after the delivery. The later change follows a
  new decision or tidies the code; it repairs no ticket or delivery
  mistake.
- unclear: the evidence does not support any other category.

For spec_gap and delivery_defect you must also provide:
- root_cause: the kind of ticket defect, for example ticket_wrong or
  edge_case;
- ticket_quote: a sentence reproduced VERBATIM from the delivery's
  Issue (never translate it);
- rule_suggestion: one rule a future ticket should state to prevent the
  same gap.

Use the `change` id exactly as printed in the evidence. Do not invent a
change, omit one, or answer in prose. Call the insights_verdict tool
exactly once; it is the only tool in this session and the run ends with
that call.
"""


def render_system_prompt(language_code: str) -> str:
    return f"{INSIGHTS_SYSTEM_PROMPT}\n{_ZH if language_code == 'zh' else _EN}\n"


class InsightsSessionError(RuntimeError):
    """One session produced no usable verdict (counted, retried)."""


def _text(verdict: dict, key: str) -> str | None:
    value = verdict.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else None


def parse_verdicts(payload: object, change_ids: list[str], *,
                   cached: bool = False) -> list[dict] | None:
    """Read the tool's file into one ordered verdict per later change.

    `None` means the answer is unusable (one session failure), never a
    partial judgment. A model that answers `unclear` is a usable answer.

    `cached` reads a verdict an earlier version wrote into the cache,
    which may still name the category #2655 merged into `evolution`.
    """
    if not isinstance(payload, dict):
        return None
    raw = payload.get("verdicts")
    if not isinstance(raw, list) or len(raw) != len(change_ids):
        return None
    wanted = set(change_ids)
    by_change: dict[str, dict] = {}
    for item in raw:
        if not isinstance(item, dict):
            return None
        change = item.get("change")
        category = item.get("category")
        reason = _text(item, "reason")
        if cached and isinstance(category, str):
            category = LEGACY_CATEGORIES.get(category, category)
        if (not isinstance(change, str) or change not in wanted
                or change in by_change
                or category not in INSIGHTS_CATEGORIES or reason is None):
            return None
        verdict = {
            "change": change, "category": category, "reason": reason,
            "root_cause": None, "ticket_quote": None,
            "rule_suggestion": None,
        }
        if category in TICKET_CATEGORIES:
            for key in ("root_cause", "ticket_quote", "rule_suggestion"):
                value = _text(item, key)
                if value is None:
                    return None
                verdict[key] = value
        by_change[change] = verdict
    return [by_change[change] for change in change_ids]


def insights_session_name(issue_number: int, part: int = 1) -> str:
    """The session directory name of one judgment session (Issue #2645).

    A delivery whose evidence does not fit one session is judged in
    several, so each part keeps its own directory and its own answer file;
    the first part keeps the name a single-session judgment has always
    used.
    """
    if part <= 1:
        return f"pr-{issue_number}"
    return f"pr-{issue_number}-part-{part}"


def judge_delivery(issue: dict, change_ids: list[str], evidence: str, *,
                   language_code: str, config, repo: str,
                   session_root: Path, part: int = 1) -> list[dict]:
    """Run one review-role session and return its verdicts.

    `part` names the judgment session of an evidence split across several
    sessions (Issue #2645); a delivery that fits one session uses part 1.

    The out file is removed first: a stale answer from an earlier attempt
    must never be read as this session's answer. A missing file means the
    model ended without calling the tool.

    The session mints its own run id and binds it, exactly like the
    sibling maintainer-run session (`orbi suggest`): a model session is a
    run-scoped attempt, so its journal lines carry the `[run_id]` prefix
    and can be correlated with the `insights_judgment_failed` line the
    caller writes.
    """
    session_dir = session_root / insights_session_name(issue["number"], part)
    session_dir.mkdir(parents=True, exist_ok=True)
    out_path = session_dir / "verdict.json"
    if out_path.exists():
        out_path.unlink()
    run_id = new_run_id()
    set_run_id(run_id)
    run_ticket_agent(
        issue, config, repo,
        run_id=run_id,
        role=ROLE_REVIEW,
        session_dir=session_dir,
        system_prompt=render_system_prompt(language_code),
        context=evidence,
        timeout=INSIGHTS_TIMEOUT_SECONDS,
        extension=INSIGHTS_EXTENSION,
        env={INSIGHTS_VERDICT_ENV: str(out_path)},
    )
    if not out_path.is_file():
        raise InsightsSessionError(
            "the insights session ended without calling insights_verdict"
        )
    try:
        payload = json.loads(out_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise InsightsSessionError(
            f"the insights verdict file is unreadable: {exc}"
        ) from exc
    verdicts = parse_verdicts(payload, change_ids)
    if verdicts is None:
        raise InsightsSessionError(
            "the insights verdict does not answer every later change"
        )
    return verdicts
