"""The insights proposals and the week's report Epic (Issue #2608).

`orbi insights` turns a cause the verdicts share across at least 2
different deliveries into ONE proposal Issue under the week's report
Epic, so a maintainer accepts the improvement by adding the dispatch
label. This module owns the deterministic half: the ISO week key, the
markers that make a re-run find its own report and proposals, the reading
of a model group back into its deliveries, the drafting request handed to
`orbi draft` (`draft.run_round`), the filing and the report body.

Filing deliberately does NOT ride `orbi draft`'s creation path
(`draft._queue_positions` -> `split_apply.process_child`): that path adds
the dispatch label, which would start the proposal as a delivery. A
proposal is one `create_ticket` with no label, NO Milestone (an unhandled
proposal must not hold a Milestone's release open) and the report
attachment.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta
from pathlib import Path

from orbi import (
    acceptance_section, clarify, delivery_labels, draft, draft_marker,
    effective_config, github, issue_material, language, split_apply,
    split_command, ticket_command,
)
from orbi.insights_grouping import (
    PROPOSAL_CATEGORIES, GroupingSessionError, group_verdicts,
    grouping_evidence,
)
from orbi.insights_judge import INSIGHTS_SESSION_ERRORS
from orbi.journal import event, new_run_id, set_run_id

REPORT_PREFIX = "insights-report"
PROPOSAL_PREFIX = "insights-proposal"
MAX_PROPOSALS_PER_WEEK = 3
RECENT_WEEKS = 4
SEARCH_LIMIT = 200
# `gh issue list --json state` answers the uppercase GitHub states.
CLOSED_STATE = "CLOSED"
# The AGENTS.md section each category writes its rule into: a spec_gap
# proposes a rule for writing requirements, a delivery_defect one for the
# delivery itself.
SECTIONS = {
    "spec_gap": "Writing requirements",
    "delivery_defect": "Delivery rules",
}
STATUS_COUNTED = "counted"
STATUS_FILED = "filed"
STATUS_GIVEN_UP = "given_up"
STATUS_COVERED = "covered"
STATUS_SINGLE = "single"
# Why a counted group filed nothing, in the report's own vocabulary.
REASON_WEEKLY_LIMIT = "weekly_limit"
REASON_CHECK_NOT_PASSED = "check_not_passed"


# --- the week key and the markers ---------------------------------------

def week_key(when: datetime) -> str:
    """The ISO week of one moment, e.g. `2026w53` for 2027-01-01.

    The ISO YEAR names the week: 2027-01-01 is the last day of ISO week 53
    of 2026, and a calendar-year key would file it as `2027w01`.
    """
    iso = when.isocalendar()
    return f"{iso.year}w{iso.week:02d}"


def previous_week_key(when: datetime) -> str:
    return week_key(when - timedelta(weeks=1))


def recent_weeks(when: datetime) -> tuple[str, ...]:
    """The week keys of the 4-week window, newest first."""
    return tuple(
        week_key(when - timedelta(weeks=index))
        for index in range(RECENT_WEEKS)
    )


def report_key(week: str) -> str:
    return f"{REPORT_PREFIX}-{week}"


def proposal_key(week: str, verdict_ids: list[str]) -> str:
    """The marker key of one cause's proposal.

    The digest covers the cause's verdict ids, so a re-run that regroups the
    same verdicts looks for the same Issue instead of filing a second one.
    """
    digest = hashlib.sha256(
        "|".join(sorted(verdict_ids)).encode("utf-8")
    ).hexdigest()[:12]
    return f"{PROPOSAL_PREFIX}-{week}-{digest}"


# --- what the runner already filed --------------------------------------

def _key_week(key: str, prefix: str) -> str:
    return key.removeprefix(f"{prefix}-").split("-", 1)[0]


def _runner_rows(repo: str, needle: str, prefix: str,
                 runner: str) -> list[dict]:
    """The Issues THIS runner created carrying one marker prefix.

    The marker is public text, so only an Issue this runner authored counts,
    exactly like the split-child adoption rule; the week and the digest come
    from the marker, never from a title.
    """
    found: list[dict] = []
    for issue in github.list_issues(
        repo, state="all", search=f'"{needle}" in:body',
        json_fields="number,title,state,body,author", limit=SEARCH_LIMIT,
    ):
        if ticket_command.author_login_key(issue) != runner:
            continue
        mark = draft_marker.parse_draft_marker(issue.get("body"))
        if mark is None or not mark.key.startswith(f"{prefix}-"):
            continue
        found.append({
            "kind": ("report" if prefix == REPORT_PREFIX else "proposal"),
            "key": mark.key,
            "week": _key_week(mark.key, prefix),
            "number": int(issue["number"]),
            "title": str(issue.get("title") or ""),
            "state": str(issue.get("state") or ""),
            "body": (issue.get("body")
                     if isinstance(issue.get("body"), str) else ""),
        })
    return found


def tracked_issues(repo: str) -> list[dict]:
    """Every report and proposal this runner filed, whatever the week."""
    runner = ticket_command.runner_login()
    return (_runner_rows(repo, REPORT_PREFIX, REPORT_PREFIX, runner)
            + _runner_rows(repo, PROPOSAL_PREFIX, PROPOSAL_PREFIX, runner))


def _week_rows(rows: list[dict], kind: str, week: str) -> list[dict]:
    return [row for row in rows if row["kind"] == kind and row["week"] == week]


def _one_week_row(rows: list[dict], kind: str, week: str) -> dict | None:
    found = _week_rows(rows, kind, week)
    return found[0] if found else None


# --- the verdicts of one window -----------------------------------------

def proposal_verdicts(reports: list[dict]) -> list[dict]:
    """Every `spec_gap`/`delivery_defect` verdict of one run, as grouping input.

    The id is `<delivery PR>:<change>` and is the one name the grouping
    session and the engine both use; the delivery and change links are the
    permanent evidence the report and the drafting request carry.
    """
    verdicts: list[dict] = []
    for report in reports:
        for change in report["changes"]:
            if change["category"] not in PROPOSAL_CATEGORIES:
                continue
            verdicts.append({
                "id": f"{report['pr']}:{change['change']}",
                "pr": report["pr"],
                "delivery": report["url"],
                "change": change["change"],
                "url": change["url"],
                "category": change["category"],
                "reason": change["reason"],
                "root_cause": change["root_cause"],
                "ticket_quote": change["ticket_quote"],
                "rule_suggestion": change["rule_suggestion"],
            })
    return verdicts


# --- grouping the verdicts into causes ----------------------------------

def classify(groups: list[dict], verdicts: list[dict]) -> list[dict]:
    """One decision per group, plus one per verdict no group named.

    A group counts only when it spans 2 or more DIFFERENT deliveries: the
    engine counts them from the evidence, never from the model's answer. A
    covered cause and a single occurrence are decided here too, so the
    report states every verdict's outcome.
    """
    by_id = {verdict["id"]: verdict for verdict in verdicts}
    named: set[str] = set()
    decisions: list[dict] = []
    for group in groups:
        items = [by_id[verdict_id] for verdict_id in group["verdicts"]]
        named.update(group["verdicts"])
        deliveries = sorted({item["pr"] for item in items})
        if group["covered_by"] is not None:
            status = STATUS_COVERED
        elif len(deliveries) < 2:
            status = STATUS_SINGLE
        else:
            status = STATUS_COUNTED
        decisions.append({
            **group, "verdicts": items, "deliveries": deliveries,
            "status": status, "issue": None, "reason": None,
        })
    for verdict in verdicts:
        if verdict["id"] not in named:
            decisions.append(_single(verdict))
    return decisions


def _single(verdict: dict) -> dict:
    """One occurrence no group named: listed, never proposed."""
    return {
        "cause": None, "category": verdict["category"],
        "verdicts": [verdict], "why": None, "covered_by": None,
        "deliveries": [verdict["pr"]], "status": STATUS_SINGLE,
        "issue": None, "reason": None,
    }


def counted(decisions: list[dict]) -> list[dict]:
    """The counted causes, most deliveries first (the weekly cap order)."""
    return sorted(
        (item for item in decisions if item["status"] == STATUS_COUNTED),
        key=lambda item: (-len(item["deliveries"]), item["cause"] or ""),
    )


def _already_filed(decision: dict, week_rows: list[dict]) -> bool:
    """Point a cause at the proposal this week already files for it.

    The marker key is the cause's identity (`proposal_key`), so a re-run
    that regroups the same verdicts finds its own Issue instead of filing a
    second one for one cause — the same rule `draft._existing_positions`
    applies to its own draft key.
    """
    for row in week_rows:
        if row["key"] == decision["key"]:
            decision.update(status=STATUS_COVERED, covered_by=row["number"])
            return True
    return False


def group_summaries(decisions: list[dict]) -> list[dict]:
    """The decisions as the command's output carries them."""
    return [{
        "cause": item["cause"], "category": item["category"],
        "verdicts": [verdict["id"] for verdict in item["verdicts"]],
        "deliveries": item["deliveries"], "status": item["status"],
        "issue": item["issue"], "covered_by": item["covered_by"],
        "reason": item["reason"],
    } for item in decisions]


# --- drafting one proposal ----------------------------------------------

def _language_name(language_code: str) -> str:
    return ("Simplified Chinese" if language_code == language.LANGUAGE_ZH
            else "English")


def proposal_request(decision: dict, *, language_code: str) -> str:
    """The one request handed to the drafting session.

    It names the cause, the AGENTS.md section the rule belongs to, the rules
    the evidence suggests and every piece of evidence with its links, and it
    asks for exactly ONE Issue in the repository's message language.
    """
    section = SECTIONS[decision["category"]]
    rules: list[str] = []
    for verdict in decision["verdicts"]:
        rule = verdict["rule_suggestion"]
        if rule not in rules:
            rules.append(rule)
    lines = [
        "Draft exactly ONE Issue that adds a rule to this repository's "
        "AGENTS.md.",
        "",
        f"Cause: {decision['why']}",
        f"AGENTS.md section: ## {section}",
        "",
        "Rules the delivery evidence suggests:",
        *(f"- {rule}" for rule in rules),
        "",
        f"Evidence ({len(decision['deliveries'])} deliveries):",
        *(
            f"- delivery {verdict['delivery']} -> change {verdict['url']}: "
            f"{verdict['reason']}"
            for verdict in decision["verdicts"]
        ),
        "",
        "The Issue asks one delivery to write that rule into AGENTS.md "
        f"under the ## {section} section, with the evidence above as its "
        "acceptance. Do not ask a question and do not answer without a "
        f"draft. Write the Issue title and body in "
        f"{_language_name(language_code)}.",
    ]
    return "\n".join(lines)


def draft_proposal(config, repo: str, decision: dict, *,
                   language_code: str, session_root: Path,
                   run_id: str) -> tuple[object | None, str | None]:
    """Run one drafting round; a draft, or the reason the group gave up.

    Only a round that comes back as exactly ONE Issue continues, and only
    its own check decides the filing (:func:`check_passed`). A round that
    asks the person a question and a round that drafted several Issues file
    nothing, exactly like a failed session.
    """
    session_dir = Path(session_root) / decision["key"]
    try:
        round_ = draft.run_round(
            config, repo, session_dir=session_dir,
            payload={"message": proposal_request(
                decision, language_code=language_code,
            )},
            run_id=run_id,
        )
    except INSIGHTS_SESSION_ERRORS as exc:
        # A `DraftError` carries the stable code the drafting engine already
        # reports (`timeout`, `no_answer`, `invalid_draft`); any other
        # failure is named by its type.
        return None, f"draft_failed:{getattr(exc, 'code', type(exc).__name__)}"
    if round_.questions:
        return None, "asked_a_question"
    if len(round_.issues) != 1:
        return None, f"drafted_{len(round_.issues)}_issues"
    if round_.check != "passed":
        # The round's own check judged this draft and it did not pass, so
        # this is the draft `orbi draft` shows a person to submit: a
        # proposal the engine files by itself needs a check that passed.
        return None, REASON_CHECK_NOT_PASSED
    return round_.issues[0], None


def check_passed(config, repo: str, drafted, *, run_id: str) -> bool:
    """True only when the pre-work judgment EXPLICITLY passed the draft.

    `draft.check_draft` fails OPEN: an unavailable judgment (`None`) counts
    as passed, which is right for a draft a person then submits and wrong
    for a proposal the engine files by itself (Issue #2608). So the round's
    own result is not enough, and the judgment is read strictly through the
    ONE function the check calls (`clarify.judge_issue_body`): only a
    verdict that passed counts.
    """
    verdict = clarify.judge_issue_body(
        {"number": issue_material.NOT_CREATED, "title": drafted.title,
         "body": drafted.body},
        config, repo, run_id,
    )
    return verdict is not None and verdict.passed


# --- the report and the filing ------------------------------------------

def ensure_report(repo: str, week: str, *, row: dict | None,
                  language_code: str) -> int:
    """The week's report Epic, reopened when reconciliation closed it.

    `row` is the report this runner already filed for the week (or None): a
    closed one is reopened first, so a new proposal of the same week lands
    under a report a person can read.
    """
    if row is not None:
        number = int(row["number"])
        if row["state"] == CLOSED_STATE:
            github.reopen_issue(number, repo=repo)
        return number
    return split_command.create_ticket(
        repo,
        title=language.text(language_code, "insights.report_title", week=week),
        body=draft_marker.with_marker(
            language.text(language_code, "insights.report_intro", week=week),
            key=report_key(week), position=1,
        ),
        labels=[delivery_labels.EPIC_LABEL],
        step="create the insights report",
    )


def _hand_over_context(config, repo: str) -> tuple[str, str | None]:
    """The repository's effective dispatch label and active milestone.

    A repository's `.github/orbi.toml` renames the queue label
    (`dispatch_label`) and may land its Milestone, and the claim reads
    THOSE values: the hand-over line names the label that actually queues
    the proposal and, when there is one, the Milestone to set with it. The
    one resolver (`effective_config.resolve_repo_context`, Issue #2396)
    answers both, so a broken repository policy falls back to the `queue`
    role and journals the reason instead of costing the run.
    """
    milestone, label, _ = effective_config.resolve_repo_context(
        config, repo, config.active_milestone,
    )
    return label, milestone


def file_proposal(decision: dict, drafted, *, report: int, repo: str,
                  language_code: str, label: str,
                  milestone: str | None) -> int:
    """Create one proposal Issue and attach it to the week's report.

    No label and no Milestone: an unhandled proposal is not queued, not
    dispatched and never holds a Milestone's release open. Its first line
    links the report, names the dispatch label that queues it, the
    Milestone to set with that label, and the option to close it instead.
    """
    header = language.text(
        language_code,
        "insights.proposal_handover_milestone" if milestone
        else "insights.proposal_handover",
        report=report, url=f"https://github.com/{repo}/issues/{report}",
        label=label, milestone=milestone,
    )
    number = split_command.create_ticket(
        repo, title=drafted.title,
        body=draft_marker.with_marker(
            f"{header}\n\n{drafted.body}", key=decision["key"], position=1,
        ),
        step="create the insights proposal",
    )
    split_apply.attach_sub_issue(number, parent=report, repo=repo)
    return number


def _link(text: str, url: str) -> str:
    return f"[{text}]({url})"


def _evidence_line(verdict: dict, key: str, language_code: str) -> str:
    return language.text(
        language_code, key,
        delivery=_link(f"#{verdict['pr']}", verdict["delivery"]),
        change=_link(str(verdict["change"]), verdict["url"]),
        reason=verdict["reason"],
    )


def _decision_lines(decision: dict, language_code: str) -> list[str]:
    """One cause as the report states it: its why, its evidence, its end."""
    if decision["status"] == STATUS_COVERED:
        return [language.text(
            language_code, "insights.report_covered",
            why=decision["why"], proposal=decision["covered_by"],
        )]
    lines = [language.text(
        language_code, "insights.report_cause", why=decision["why"],
    )]
    lines.extend(
        _evidence_line(verdict, "insights.report_evidence", language_code)
        for verdict in decision["verdicts"]
    )
    if decision["status"] == STATUS_GIVEN_UP:
        lines.append(language.text(
            language_code, "insights.report_not_filed",
            reason=decision["reason"],
        ))
    return lines


def report_body(week: str, *, counts: dict, decisions: list[dict],
                proposals: list[dict], last_week: list[dict],
                language_code: str) -> str:
    """The week's report text, in the repository's message language.

    It states the counts per category, every proposal of the week, each
    cause with its delivery -> change evidence, the causes no proposal came
    from, every single occurrence and how last week's proposals ended. The
    caller adds the report marker, so the body is recognised after an edit.
    """
    text = language.text
    counts_text = " ".join(
        f"{category}={value}" for category, value in counts.items()
    )
    lines = [
        text(language_code, "insights.report_title", week=week), "",
        text(language_code, "insights.report_intro", week=week), "",
        text(language_code, "insights.report_counts", counts=counts_text), "",
        text(language_code, "insights.report_proposals"),
    ]
    if proposals:
        lines.extend(
            text(language_code, "insights.report_proposal",
                 number=proposal["number"], title=proposal["title"])
            for proposal in proposals
        )
    else:
        lines.append(text(language_code, "insights.report_placeholder"))
    lines.extend(("", text(language_code, "insights.report_causes")))
    for decision in decisions:
        if decision["status"] != STATUS_SINGLE:
            lines.extend(_decision_lines(decision, language_code))
    lines.extend(("", text(language_code, "insights.report_single")))
    singles = [
        decision for decision in decisions
        if decision["status"] == STATUS_SINGLE
    ]
    if singles:
        for decision in singles:
            lines.extend(
                _evidence_line(
                    verdict, "insights.report_single_item", language_code,
                )
                for verdict in decision["verdicts"]
            )
    else:
        lines.append(text(language_code, "insights.report_placeholder"))
    lines.extend(("", text(language_code, "insights.report_last_week")))
    if last_week:
        lines.extend(
            text(language_code, "insights.report_last_week_item",
                 number=row["number"], title=row["title"], state=row["state"])
            for row in last_week
        )
    else:
        lines.append(text(language_code, "insights.report_placeholder"))
    return "\n".join(lines)


def _draft_one(config, repo: str, decision: dict, *, language_code: str,
               session_root: Path, sessions: list[str]) -> tuple[object | None,
                                                                  str | None]:
    """Draft one counted cause and prove its check explicitly passed.

    The drafting round is its own run-scoped attempt (like `orbi draft`
    itself): it mints and binds a run id, so its journal lines carry the
    `[run_id]` prefix and can be correlated with the proposal it produced.
    """
    run_id = new_run_id()
    set_run_id(run_id)
    drafted, reason = draft_proposal(
        config, repo, decision, language_code=language_code,
        session_root=session_root, run_id=run_id,
    )
    sessions.append(str(Path(session_root) / decision["key"]))
    if drafted is None:
        return None, reason
    if not check_passed(config, repo, drafted, run_id=run_id):
        return None, REASON_CHECK_NOT_PASSED
    return drafted, None


def run_proposals(config, repo: str, *, now: datetime, verdicts: list[dict],
                  counts: dict, language_code: str, session_root: Path,
                  sessions: list[str]) -> tuple[int | None, list[dict],
                                               list[dict]]:
    """Group, draft, file and update the week's report.

    Returns the report number (None when no report exists for the week), the
    proposals this run filed and the per-cause decisions. Every GitHub write
    happens only for a group whose draft passed the check, so a failed or
    unrunnable check, a question and a multi-Issue draft all file nothing
    and are listed in the report instead.
    """
    week = week_key(now)
    weeks = set(recent_weeks(now))
    tracked = tracked_issues(repo)
    known = [
        row for row in tracked
        if row["kind"] == "proposal" and row["week"] in weeks
    ]
    sessions.append(str(Path(session_root) / "grouping"))
    try:
        groups = group_verdicts(
            grouping_evidence(verdicts, known),
            [verdict["id"] for verdict in verdicts],
            tuple(row["number"] for row in known),
            language_code=language_code, config=config, repo=repo,
            session_root=session_root,
        )
    except GroupingSessionError as exc:
        event("insights_grouping_failed", level=logging.WARNING, repo=repo,
              error=str(exc))
        return None, [], []
    decisions = classify(groups, verdicts)
    report_row = _one_week_row(tracked, "report", week)
    report: int | None = (
        int(report_row["number"]) if report_row is not None else None
    )
    week_rows = _week_rows(tracked, "proposal", week)
    budget = MAX_PROPOSALS_PER_WEEK - len(week_rows)
    label, milestone = _hand_over_context(config, repo)
    proposals: list[dict] = []
    report_ready = False
    for decision in counted(decisions):
        decision["key"] = proposal_key(
            week, [verdict["id"] for verdict in decision["verdicts"]],
        )
        if _already_filed(decision, week_rows):
            continue
        if len(proposals) >= budget:
            decision.update(status=STATUS_GIVEN_UP,
                            reason=REASON_WEEKLY_LIMIT)
            continue
        drafted, reason = _draft_one(
            config, repo, decision, language_code=language_code,
            session_root=session_root, sessions=sessions,
        )
        if drafted is None:
            decision.update(status=STATUS_GIVEN_UP, reason=reason)
            continue
        if not report_ready:
            # Reopen a report reconciliation closed BEFORE the first new
            # proposal of the week is attached: the row is the state read
            # at the start of this run, so the reopen happens once.
            report = ensure_report(
                repo, week, row=report_row, language_code=language_code,
            )
            report_ready = True
        number = file_proposal(
            decision, drafted, report=report, repo=repo,
            language_code=language_code, label=label, milestone=milestone,
        )
        proposals.append({
            "issue": number, "title": drafted.title, "why": decision["why"],
        })
        decision.update(status=STATUS_FILED, issue=number)
    if proposals or report is not None:
        entries = [
            {"number": row["number"], "title": row["title"]}
            for row in week_rows
        ]
        entries.extend(
            {"number": proposal["issue"], "title": proposal["title"]}
            for proposal in proposals
        )
        acceptance_section.write_body(
            report, repo=repo,
            body=draft_marker.with_marker(
                report_body(
                    week, counts=counts, decisions=decisions,
                    proposals=entries,
                    last_week=_week_rows(
                        tracked, "proposal", previous_week_key(now),
                    ),
                    language_code=language_code,
                ),
                key=report_key(week), position=1,
            ),
        )
    return report, proposals, decisions

