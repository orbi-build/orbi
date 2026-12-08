#!/usr/bin/env python3
r"""One structured question per stop, and the one answer the engine gives itself.

A stop that needs a decision — a review deadlock, an external PR that passed
review — carries ONE machine-readable question in a hidden
'<!-- orbi:question:v1 ... -->' block beside the unchanged
'orbi:failure:v1' record (Issue #2220). The shape is a superset of the
drafting question in 'docs/public-contracts.mdx' ('question', optional
'header' and 2-4 'options'), so every question 'orbi draft' returns today
stays valid, plus what a stop needs. 'orbi draft' reads its own questions
with this same parser and this same recommendation rule (Issue #2228), so a
question means the same thing wherever it appears:

- 'id' — unique per Issue, so a later stop never reuses an earlier id.
  The engine assigns it (`next_id`) from the questions already stored on
  the Issue: the reviewer's verdict question arrives without one, so the
  model cannot pick an id another stop already wrote (Issue #2227);
- 'kind' — 'choice', 'confirm' or 'text'; absent reads as 'choice' when
  'options' is present and 'text' otherwise, exactly like drafting;
- 'summary' — one plain sentence with the real cause, which is also the
  visible Reason line;
- per option a 'label', a 'description', the 'action' a reader performs and,
  on at most one option, 'recommended: true' with a one-line 'reason'.

The action set is closed: 'amend_requeue' (append the description as an
acceptance criterion, then re-queue), 'link' (with a 'url'; a person acts on
GitHub), 'close_external_pr' and 'close_all'.

A question the engine may answer itself is a review deadlock whose
'decision_class' is not 'authority' and whose recommended option performs
'amend_requeue'. That answer happens ONCE, in place, at the moment the stop
report is written ('report_once', the same place and the same rule as the one
automatic transient re-queue of Issue #2202): append the criterion, post ONE
'requeued' comment carrying the question and an 'orbi:answer:v1' record, and
relabel the Issue for delivery instead of 'ai-blocked'. That comment IS the
counter — an Issue gets at most one automatic resume over its life, the #2202
re-queue included (the 'base_ci_red' and 'checks_permission_missing'
self-recoveries write no 'requeued' comment and are not counted). No counter
file, no scan of 'ai-blocked', no new state store.

The answer record ('orbi:answer:v1') is one shape shared with the ticket
that reads a person's answer: 'action' is 'accept', 'decline' or 'cancel',
'value' is the chosen option's label, free text or a boolean (a 'confirm'
answer), and 'reason' is optional.

Every writer escapes '>' as the JSON escape '\u003e' inside the block: the
block is one line, and no free text may close the HTML comment before its own
'-->'.
"""
from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from orbi import acceptance_section, language, notify, requeue, user_summary
from orbi.checks import classify_checks
from orbi.comment_kind import (
    COMMENT_KIND_REQUEUED, comment_kind_marker, parse_versioned_block,
    # `answer.py` reads this pattern through this module.
    versioned_block_pattern,
)
from orbi.delivery_labels import EVENT_FIX_NEEDED, EVENT_REQUEUE
from orbi import delivery_labels
from orbi.comment_write import comment_issue
from orbi.github import apply_label_patch, issue_comments
from orbi.journal import LOGGER, event
from orbi.progress import run_marker

QUESTION_MARKER = "orbi:question:v1"
ANSWER_MARKER = "orbi:answer:v1"
SCHEMA = 1

# The one closed set of decision classes a reviewer chooses from: who is
# allowed to answer. 'authority' is exactly three cases (the reviewer prompt
# states them); existing tests, gates and checks are NOT maintainer decisions.
DECISION_PICK_BEST = "pick_best"
DECISION_MISSING_INFO = "missing_info"
DECISION_AUTHORITY = "authority"
DECISION_CLASSES = (
    DECISION_PICK_BEST, DECISION_MISSING_INFO, DECISION_AUTHORITY,
)

KIND_CHOICE = "choice"
KIND_CONFIRM = "confirm"
KIND_TEXT = "text"
KINDS = (KIND_CHOICE, KIND_CONFIRM, KIND_TEXT)

ACTION_AMEND_REQUEUE = "amend_requeue"
ACTION_LINK = "link"
ACTION_CLOSE_EXTERNAL_PR = "close_external_pr"
ACTION_CLOSE_ALL = "close_all"
ACTIONS = (
    ACTION_AMEND_REQUEUE, ACTION_LINK, ACTION_CLOSE_EXTERNAL_PR,
    ACTION_CLOSE_ALL,
)

# The drafting mark the shape reads back as the field (Issue #2198).
RECOMMENDED_MARK = "(Recommended)"

# Issue #2613: the merge gate reads check status, never the Issue body. A
# stop question blocked by a failed CI check therefore never offers an
# `amend_requeue` option that accepts the failure or asks for a repository
# action the engine cannot perform: it is carried out, changes nothing and
# burns a review round. Those options become person actions instead.
_CI_FAILURE_NAME = re.compile(
    r"(?:CI\s+)?check\s+'([^']+)'\s+"
    r"(?:failed|is\s+(?:FAILURE|ERROR)|"
    r"is\s+[A-Za-z]+/(?!SUCCESS|NEUTRAL|SKIPPED)[A-Za-z_]+)",
    re.IGNORECASE,
)
_CI_FAILURE_TEXT = re.compile(
    r"\b(?:failing|failed)\s+(?:ci\s+)?(?:check|test)\b|"
    r"\b(?:ci|check|test)\s+(?:failure|failed)\b|"
    r"\benvironmental\s+(?:failure|check)\b|"
    r"(?:检查失败|失败的?检查|环境性失败)",
    re.IGNORECASE,
)
_CI_WAIVER_TEXT = (
    "accept", "acknowledg", "waiv", "ignore", "skip", "bypass",
    "not a merge blocker", "not blocking", "environmental",
    "接受", "认可", "忽略", "跳过", "绕过", "环境性", "不视为", "不阻塞",
)
_CI_REPOSITORY_ACTION_TEXT = (
    "repository setting", "settings", "dependency graph", "workflow",
    "enable", "disable", "permission", "credential",
    "设置", "工作流", "启用", "禁用", "权限", "凭据",
)
_SETTINGS_DOCS_URL = (
    "https://docs.github.com/en/repositories/"
    "managing-your-repositorys-settings-and-features"
)
_WORKFLOW_DOCS_URL = (
    "https://docs.github.com/en/actions/"
    "managing-workflow-runs-and-deployments/"
    "managing-workflow-runs/disabling-and-enabling-a-workflow"
)

ANSWER_ACCEPT = "accept"
ANSWER_DECLINE = "decline"
ANSWER_CANCEL = "cancel"
ANSWER_ACTIONS = (ANSWER_ACCEPT, ANSWER_DECLINE, ANSWER_CANCEL)

QUESTION_FIELDS = ("schema", "decision_class", "question")
# One answer record, shared with the ticket that reads a person's answer:
# 'reason' is the one optional field, the rest is what every record carries.
ANSWER_FIELDS = ("q", "action", "value", "by", "reason")
ANSWER_REQUIRED = ("q", "action", "value", "by")


class QuestionError(ValueError):
    """One unreadable question (the shape refused it)."""


@dataclass(frozen=True)
class Option:
    """One choice: a short label, what it means, and what taking it does.

    'description' is the acceptance criterion the option appends to the
    Issue body; 'consequence' (Issue #2567) is what the person reads
    instead — a plain sentence naming what picking the option authorizes,
    who acts next and what happens to the ticket afterwards.
    """

    label: str
    description: str
    action: str | None = None
    url: str | None = None
    recommended: bool = False
    reason: str | None = None
    consequence: str | None = None

    def as_json(self) -> dict:
        data: dict = {"label": self.label, "description": self.description}
        if self.consequence is not None:
            data["consequence"] = self.consequence
        if self.action is not None:
            data["action"] = self.action
        if self.url is not None:
            data["url"] = self.url
        if self.recommended:
            data["recommended"] = True
        if self.reason is not None:
            data["reason"] = self.reason
        return data


@dataclass(frozen=True)
class Question:
    """One question: its identity, its kind, its cause and its options."""

    id: str | None
    kind: str
    summary: str | None
    text: str
    options: tuple[Option, ...] = ()
    action: str | None = None
    criterion: str | None = None
    header: str | None = None
    details: str | None = None

    def as_json(self) -> dict:
        data: dict = {}
        if self.id is not None:
            data["id"] = self.id
        data["kind"] = self.kind
        if self.summary is not None:
            data["summary"] = self.summary
        data["question"] = self.text
        if self.details is not None:
            data["details"] = self.details
        if self.header is not None:
            data["header"] = self.header
        if self.action is not None:
            data["action"] = self.action
        if self.criterion is not None:
            data["criterion"] = self.criterion
        if self.options:
            data["options"] = [option.as_json() for option in self.options]
        return data


@dataclass(frozen=True)
class StopQuestion:
    """One stop's question: who may answer it, and the question itself."""

    decision_class: str
    question: Question


@dataclass(frozen=True)
class Answer:
    """One recorded answer: which question, who, and what was taken.

    'value' is the chosen option's label, free text, or a boolean (a
    'confirm' answer); 'reason' is the one optional field.
    """

    question: str
    action: str
    value: str | bool
    by: str
    reason: str | None = None


def _non_empty(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise QuestionError(f"{field} must be a non-empty string")
    return value.strip()


def _optional_text(value: object, field: str) -> str | None:
    return None if value is None else _non_empty(value, field)


def _action(value: object, field: str) -> str:
    action = _non_empty(value, field)
    if action not in ACTIONS:
        raise QuestionError(f"{field} must be one of {list(ACTIONS)}")
    return action


def _option(entry: object, position: int, *, strict: bool) -> Option:
    if not isinstance(entry, dict):
        raise QuestionError(f"option {position} is not an object")
    label = _non_empty(entry.get("label"), f"option {position} label")
    description = _non_empty(
        entry.get("description"), f"option {position} description")
    action = entry.get("action")
    if action is None:
        if strict:
            raise QuestionError(f"option {position} has no action")
    else:
        action = _action(action, f"option {position} action")
    url = _optional_text(entry.get("url"), f"option {position} url")
    if action == ACTION_LINK and url is None:
        raise QuestionError(f"option {position} action link needs a url")
    recommended = entry.get("recommended")
    if recommended is not None and not isinstance(recommended, bool):
        raise QuestionError(f"option {position} recommended must be a boolean")
    reason = _optional_text(entry.get("reason"), f"option {position} reason")
    consequence = _optional_text(
        entry.get("consequence"), f"option {position} consequence")
    # The drafting mark reads as the field (Issue #2198): one shape for
    # drafting and stops.
    if recommended is None:
        recommended = label.endswith(RECOMMENDED_MARK)
    if recommended and reason is None and strict:
        raise QuestionError(f"option {position} recommendation needs a reason")
    return Option(
        label=label, description=description, action=action, url=url,
        recommended=recommended, reason=reason, consequence=consequence,
    )


def parse_question(payload: object, *, strict: bool = False) -> Question:
    """Validate one question — the drafting shape and the stop shape.

    Absent 'kind' reads as 'choice' when 'options' is present and 'text'
    otherwise, exactly how a drafting question reads today; a 'choice' needs
    2-4 options and at most one of them recommended. 'strict' is the stop's
    own rule: every option names its 'action', a recommendation carries its
    'reason', and a 'confirm' carries the 'action' "yes" performs (and, for
    'amend_requeue', the acceptance 'criterion').
    """
    if not isinstance(payload, dict):
        raise QuestionError("the question is not an object")
    text = _non_empty(payload.get("question"), "question")
    header = _optional_text(payload.get("header"), "header")
    raw_options = payload.get("options")
    if raw_options is None:
        raw_options = ()
    if not isinstance(raw_options, (list, tuple)):
        raise QuestionError("options must be a list")
    kind = payload.get("kind")
    if kind is None:
        kind = KIND_CHOICE if raw_options else KIND_TEXT
    if kind not in KINDS:
        raise QuestionError(f"kind must be one of {list(KINDS)}")
    options = tuple(
        _option(entry, position, strict=strict)
        for position, entry in enumerate(raw_options, start=1)
    )
    if kind == KIND_CHOICE and not 2 <= len(options) <= 4:
        raise QuestionError("a choice needs 2 to 4 options")
    if kind != KIND_CHOICE and options:
        raise QuestionError(f"a {kind} question carries no options")
    if sum(option.recommended for option in options) > 1:
        raise QuestionError("at most one option may be recommended")
    action = payload.get("action")
    criterion = _optional_text(payload.get("criterion"), "criterion")
    if kind == KIND_CONFIRM:
        if action is None:
            raise QuestionError(
                "a confirm question needs the action yes performs")
        action = _action(action, "action")
        if action == ACTION_LINK:
            raise QuestionError("a confirm question cannot link")
        if action == ACTION_AMEND_REQUEUE and criterion is None:
            raise QuestionError(
                "a confirm question needs the criterion to append")
    elif action is not None or criterion is not None:
        raise QuestionError(f"a {kind} question carries no action or criterion")
    return Question(
        id=_optional_text(payload.get("id"), "id"), kind=kind,
        summary=_optional_text(payload.get("summary"), "summary"), text=text,
        options=options, action=action, criterion=criterion, header=header,
        details=_optional_text(payload.get("details"), "details"),
    )


def parse_verdict_question(verdict: object) -> StopQuestion | None:
    """The question a REVIEW_VERDICT carries, or None.

    A question is optional and its readability never decides the verdict: a
    malformed one — the stop's own 'id' and 'summary' included — is logged
    and dropped, so the delivery still stops and the ticket simply carries
    no block. A missing or unknown 'decision_class' reads as 'authority' —
    the conservative class the engine never answers itself — and is logged
    too.
    """
    payload = verdict.get("question") if isinstance(verdict, dict) else None
    if payload is None:
        return None
    decision_class = verdict.get("decision_class")
    if decision_class not in DECISION_CLASSES:
        LOGGER.warning(
            "stop question has no usable decision_class (%r): reading it as "
            "authority, so the engine never answers it itself",
            decision_class,
        )
        decision_class = DECISION_AUTHORITY
    try:
        return parse_stop(payload, decision_class, require_id=False)
    except QuestionError as exc:
        LOGGER.warning("unreadable stop question: %s", exc)
        return None


def parse_stop(payload: object, decision_class: object, *,
               require_id: bool = True) -> StopQuestion:
    """A stored stop block: the strict question plus its decision class.

    A block stored on the Issue always carries the id the engine wrote
    (`require_id`); a reviewer's verdict question does not — the engine
    allocates it (`review_stop`), so the model never chooses an id.
    """
    if decision_class not in DECISION_CLASSES:
        raise QuestionError(
            f"decision_class must be one of {list(DECISION_CLASSES)}")
    question = parse_question(payload, strict=True)
    if require_id and question.id is None:
        raise QuestionError("a stop question needs an id")
    if question.summary is None:
        raise QuestionError("a stop question needs a summary")
    return StopQuestion(decision_class, question)


def recommended_option(question: Question) -> Option | None:
    """The option marked recommended, or None (at most one by the shape)."""
    return next(
        (option for option in question.options if option.recommended), None,
    )


def takeable_option(stop: StopQuestion | None) -> Option | None:
    """The option the engine may execute itself, or None.

    A review deadlock is the person's only when the class is 'authority';
    within the other two classes the engine takes the recommended option it
    can actually execute in place ('amend_requeue'). 'link', 'close_*' and a
    'confirm' (no recommendation to read) stay with the person.
    """
    if stop is None or stop.decision_class == DECISION_AUTHORITY:
        return None
    if stop.question.kind != KIND_CHOICE:
        return None
    option = recommended_option(stop.question)
    if option is None or option.action != ACTION_AMEND_REQUEUE:
        return None
    return option


def _render_block(marker: str, payload: dict) -> str:
    """One hidden block on one line, with '>' escaped inside the JSON.

    '>' can only sit inside a JSON string, so escaping every one keeps free
    text from closing the HTML comment: the marker regex stops at the block's
    own '-->' and nowhere else.
    """
    text = json.dumps(payload, ensure_ascii=False)
    return f"<!-- {marker} {text.replace('>', chr(92) + 'u003e')} -->"


def render_block(stop: StopQuestion) -> str:
    """The stop's one 'orbi:question:v1' block."""
    return _render_block(QUESTION_MARKER, {
        "schema": SCHEMA,
        "decision_class": stop.decision_class,
        "question": stop.question.as_json(),
    })


def parse_question_block(body: object) -> StopQuestion | None:
    """The stop question a comment body carries, or None."""
    data = parse_versioned_block(
        body, QUESTION_MARKER, QUESTION_FIELDS, QuestionError,
    )
    if data is None:
        return None
    if data["schema"] != SCHEMA:
        raise QuestionError(f"unsupported question schema: {data['schema']!r}")
    return parse_stop(data["question"], data["decision_class"])


def _answer_value(value: object) -> str | bool:
    """An answer's 'value': an option label, free text, or a boolean."""
    return value if isinstance(value, bool) else _non_empty(value, "value")


def render_answer(question_id: str, *, value: str | bool,
                  action: str = ANSWER_ACCEPT, by: str = "orbi",
                  reason: str | None = None) -> str:
    """One answer record: who took which option of which question."""
    if action not in ANSWER_ACTIONS:
        raise ValueError(f"unknown answer action: {action!r}")
    data: dict = {
        "q": _non_empty(question_id, "q"), "action": action,
        "value": _answer_value(value), "by": _non_empty(by, "by"),
    }
    if reason is not None:
        data["reason"] = _non_empty(reason, "reason")
    return _render_block(ANSWER_MARKER, data)


def _answer_record(data: dict) -> Answer:
    """One validated answer object — the one field set every reader shares."""
    if data["action"] not in ANSWER_ACTIONS:
        raise QuestionError(f"unknown answer action: {data['action']!r}")
    return Answer(
        question=_non_empty(data["q"], "q"), action=data["action"],
        value=_answer_value(data["value"]),
        by=_non_empty(data["by"], "by"),
        reason=_optional_text(data.get("reason"), "reason"),
    )


def parse_answer(body: object) -> Answer | None:
    """The answer record a comment body carries, or None.

    THE answer-payload validator (Issue #2235): the ticket-command scan
    hands this the one block it found on a comment, so the record's shape
    is validated in exactly one place — the strict marker parser
    (`parse_versioned_block`) plus `_answer_record` — and a corrupted
    record raises `QuestionError` instead of being ignored.
    """
    data = parse_versioned_block(
        body, ANSWER_MARKER, ANSWER_FIELDS, QuestionError,
        required=ANSWER_REQUIRED,
    )
    if data is None:
        return None
    return _answer_record(data)


def latest_stop(
    comments: Sequence[dict] | None,
) -> tuple[dict, StopQuestion] | None:
    """The newest comment carrying a stop question, and that question.

    The ticket's OPEN question is the newest one the engine wrote, so an
    answer is read against it (Issue #2221). A body whose block is present
    but unreadable raises `QuestionError`: the engine wrote it, so a
    corrupted one is reported, never silently skipped.
    """
    for comment in reversed(list(comments or ())):
        if not isinstance(comment, dict):
            continue
        stop = parse_question_block(comment.get("body"))
        if stop is not None:
            return comment, stop
    return None


# The one id series: a stored id outside it is never reissued by the
# allocator, so reading it cannot collide with what the allocator writes.
_SERIES_ID = re.compile(r"^q(\d+)$")


def _stored_ids(comments: Sequence[dict] | None) -> list[str]:
    """The question ids already stored on the Issue, read tolerantly.

    An unreadable block carries no id this allocator could reissue, so it is
    skipped: allocating the next id must never fail the stop that needs it.
    """
    ids: list[str] = []
    for comment in comments or ():
        body = comment.get("body") if isinstance(comment, dict) else None
        try:
            stop = parse_question_block(body)
        except QuestionError:
            continue
        if stop is not None and stop.question.id is not None:
            ids.append(stop.question.id)
    return ids


def next_id(comments: Sequence[dict] | None) -> str:
    """The id of the next question on an Issue: one past the highest one.

    The highest, never the number of stop comments: the stops do not write
    ids the same way (the reviewer used to choose one, the external-PR stop
    counts), so counting re-issued an id already taken — one stored `q2`
    and no `q1` gave `q2` again (Issue #2227). Every stop now reads the
    stored ids and continues their one series.
    """
    numbers = [
        int(match.group(1))
        for match in map(_SERIES_ID.match, _stored_ids(comments))
        if match is not None
    ]
    return f"q{max(numbers, default=0) + 1}"


# A fold never opens half a tag inside its own block: what the evidence
# shows as text cannot close (or comment out) the '<details>' it sits in.
_FOLD_TAG = re.compile(r"<(/?)(details|summary)|(<!--)", re.IGNORECASE)


def _fold_text(text: str) -> str:
    """Evidence kept INSIDE the collapsed block (Issue #2567).

    A '</details>', a '<details>' or an HTML comment opener written in the
    evidence is part of what the person reads, never markup: shown as the
    literal it is, the block it sits in still closes exactly once and no
    evidence escapes it.
    """
    def literal(match: re.Match) -> str:
        if match.group(3) is not None:
            return "&lt;!--"
        return f"&lt;{match.group(1)}{match.group(2)}"

    return _FOLD_TAG.sub(literal, text)


def _fold(question: Question, criteria: list[str],
          language_code: str) -> list[str]:
    """The collapsed block: the evidence and the folded criteria, or ()."""
    if question.details is None and not criteria:
        return []
    lines = [
        "<details><summary>"
        f"{language.text(language_code, 'question.details_summary')}"
        "</summary>",
        "",
    ]
    if question.details is not None:
        lines.extend([_fold_text(question.details), ""])
    if criteria:
        lines.extend(_fold_text(line) for line in criteria)
        lines.append("")
    lines.append("</details>")
    return lines


def render_visible(stop: StopQuestion, language_code: str) -> str:
    """What the person reads: the question, every option and the way back.

    An option that carries a 'consequence' (Issue #2567) shows it on its
    line, and the acceptance criterion it appends moves into the collapsed
    block with the evidence — the person reads consequences, the block
    carries the machine detail. Without the two fields this is exactly the
    comment the stop comment has always shown.
    """
    def message(key: str, **fields: object) -> str:
        return language.text(language_code, key, **fields)

    question = stop.question
    lines = [message("question.visible_title", question=question.text)]
    folded: list[str] = []
    for option in question.options:
        if option.consequence is not None:
            shown = option.consequence
            folded.append(message(
                "question.folded_criterion", label=option.label,
                criterion=option.description,
            ))
        else:
            shown = option.description
        line = message(
            "question.option_line", label=option.label, description=shown,
        )
        if option.recommended:
            line += message(
                "question.recommended", reason=option.reason or "",
            )
        lines.append(line)
    if question.kind == KIND_CONFIRM:
        lines.append(message(
            "question.confirm_yes", criterion=question.criterion or "",
        ))
        lines.append(message("question.confirm_no"))
    fold = _fold(question, folded, language_code)
    if fold:
        # Its own block: a fold glued to the list would read as part of the
        # last option, and markdown needs the blank line after it too.
        lines.extend(["", *fold, ""])
    lines.append(message("question.answer_hint"))
    return "\n".join(lines)


def render_stop(stop: StopQuestion, language_code: str) -> str:
    """The visible question AND its hidden block, as one comment segment."""
    return f"{render_visible(stop, language_code)}\n\n{render_block(stop)}"


def stop_reason(stop: StopQuestion | None, default: str) -> str:
    """The visible Reason of a stop: the question's summary when it has one."""
    return (stop.question.summary or default) if stop is not None else default


def _option_text(option: Option) -> str:
    return " ".join(
        part for part in (
            option.label, option.description, option.consequence,
        ) if part
    )


def _failed_check_names(
    verdict: object, checks: Sequence[object] | None,
) -> tuple[str, ...]:
    """The failed checks the gate names, from the rollup and the verdict.

    The rollup is the check data a review round already holds; the verdict's
    finding repeats the gate line the reviewer saw. An unreadable list is no
    evidence and never fails the stop.
    """
    names: list[str] = []
    entries = list(checks or ())
    dict_entries = [entry for entry in entries if isinstance(entry, dict)]
    if dict_entries:
        failed = classify_checks(dict_entries)[1]
        names.extend(
            entry["name"] for entry in failed
            if isinstance(entry.get("name"), str) and entry["name"].strip()
        )
    names.extend(
        entry.strip() for entry in entries
        if isinstance(entry, str) and entry.strip()
    )
    text = json.dumps(verdict, ensure_ascii=False)
    names.extend(
        match.group(1).strip()
        for match in _CI_FAILURE_NAME.finditer(text)
        if match.group(1).strip()
    )
    return tuple(dict.fromkeys(names))


def _waives_ci_failure(option: Option, failed_names: Sequence[str]) -> bool:
    """True when an amend option accepts a failed check or repairs its repo.

    The option must name a failed check (or say "the failing check") before
    its wording is judged, so an ordinary criterion is never dropped.
    """
    text = _option_text(option).casefold()
    named = any(name.casefold() in text for name in failed_names)
    if not (named or _CI_FAILURE_TEXT.search(text)):
        return False
    return (
        any(marker in text for marker in _CI_WAIVER_TEXT)
        or any(marker in text for marker in _CI_REPOSITORY_ACTION_TEXT)
    )


def _ci_person_action_options(
    language_code: str, source_repo: str | None,
) -> tuple[Option, ...]:
    base = f"https://github.com/{source_repo}" if source_repo else None
    return (
        Option(
            label=language.text(language_code, "question.ci_setting_label"),
            description=language.text(
                language_code, "question.ci_setting_description",
            ),
            action=ACTION_LINK,
            url=f"{base}/settings" if base else _SETTINGS_DOCS_URL,
        ),
        Option(
            label=language.text(language_code, "question.ci_workflow_label"),
            description=language.text(
                language_code, "question.ci_workflow_description",
            ),
            action=ACTION_LINK,
            url=f"{base}/actions" if base else _WORKFLOW_DOCS_URL,
        ),
    )


def _without_ci_waivers(
    stop: StopQuestion, *, failed_names: Sequence[str],
    source_repo: str | None, language_code: str,
) -> StopQuestion:
    """Drop amend options the merge gate can never honour for a red check.

    A dropped option is replaced by the person-action link when fewer than
    two remain; an unchanged question is returned object-identical.
    """
    if not failed_names:
        return stop
    kept = [
        option for option in stop.question.options
        if not (
            option.action == ACTION_AMEND_REQUEUE
            and _waives_ci_failure(option, failed_names)
        )
    ]
    if len(kept) == len(stop.question.options):
        return stop
    links = _ci_person_action_options(language_code, source_repo)
    kept.extend(links[:max(0, 2 - len(kept))])
    return StopQuestion(
        stop.decision_class,
        replace(stop.question, options=tuple(kept)),
    )


def review_stop(verdict: dict, *, comments: Sequence[dict] | None = None,
               checks: Sequence[object] | None = None,
               source_repo: str | None = None,
               language_code: str = language.DEFAULT_LANGUAGE,
               ) -> tuple[str, str, StopQuestion | None]:
    """The (message, action, question) of a blocked_on_human_decision verdict.

    The message keeps the #1701 shape the exception text has always had (the
    finding's note and fix), the action is the fix direction the stop report
    renders, and the question is the reviewer's own — None when it wrote none
    or wrote one the shape cannot read. Its id is the engine's own, one past
    the highest id already on the Issue: the model writes no id, so a stop
    that echoes an earlier one can never reuse it (Issue #2227).

    When the blocker is a failed CI check, an `amend_requeue` option that
    accepts it or asks for a repository action is replaced with the two
    person actions the merge gate can actually honour (Issue #2613).
    """
    findings = verdict["findings"]
    decisions = "; ".join(
        f"note: {finding.get('note', '')}; fix: {finding.get('fix', '')}"
        for finding in findings
    )
    actions = "; ".join(
        str(finding.get("fix", "")).strip()
        for finding in findings
        if str(finding.get("fix", "")).strip()
    )
    stop = parse_verdict_question(verdict)
    if stop is not None:
        stop = _without_ci_waivers(
            stop, failed_names=_failed_check_names(verdict, checks),
            source_repo=source_repo, language_code=language_code,
        )
        stop = StopQuestion(
            stop.decision_class,
            replace(stop.question, id=next_id(comments)),
        )
    return ("review requires human decision: " + decisions, actions, stop)


def _fixed_option(language_code: str, key: str, action: str, *,
                  url: str | None = None) -> Option:
    """One engine-fixed option: the text follows the language, the action not."""
    return Option(
        label=language.text(language_code, f"{key}_label"),
        description=language.text(language_code, f"{key}_description"),
        action=action, url=url,
    )


def external_pr_question(pr_url: str, *, question_id: str,
                         language_code: str) -> StopQuestion:
    """The maintainer's question for a contribution that passed review.

    The engine fixes this one, whatever the reviewer wrote: accepting code
    from outside contributors is exactly the 'authority' class, and the
    three options are the three things a maintainer can do with a PR that
    Orbi itself will not merge. No option is recommended.
    """
    return StopQuestion(DECISION_AUTHORITY, Question(
        id=question_id, kind=KIND_CHOICE,
        summary=language.text(language_code, "question.external_summary"),
        text=language.text(language_code, "question.external_text"),
        options=(
            _fixed_option(language_code, "question.external_link",
                          ACTION_LINK, url=pr_url),
            _fixed_option(language_code, "question.external_close_pr",
                          ACTION_CLOSE_EXTERNAL_PR),
            _fixed_option(language_code, "question.external_close_all",
                          ACTION_CLOSE_ALL),
        ),
    ))


def question_history(number: int, source_repo: str) -> Sequence[dict]:
    """The Issue's comments, for allocating the next question id, or ().

    Unique ids are per Issue, so the allocator reads the Issue's history. A
    failed read must never fail the stop itself: it logs and allocates from
    an empty history, exactly as the failure report keeps a stop terminal
    when the same read fails.
    """
    try:
        return issue_comments(number, repo=source_repo)
    except Exception:
        LOGGER.exception("issue=%s question history read failed", number)
        event("question_history_read_failed", issue=number)
        return ()


def external_pr_stop(*, number: int, source_repo: str, pr_url: str,
                     language_code: str,
                     comments: Sequence[dict] | None = None) -> str:
    """The external-PR stop's question segment (visible options + block)."""
    if comments is None:
        comments = question_history(number, source_repo)
    stop = external_pr_question(
        pr_url, question_id=next_id(comments), language_code=language_code,
    )
    return render_stop(stop, language_code)


def comment_body(stop: StopQuestion, option: Option, *, issue: dict,
                 run_id: str, language_code: str,
                 status_url: str | None) -> str:
    """The ONE automatic-choice comment: what, why, the question, the answer."""
    body = language.text(
        language_code, "question.auto_resume", label=option.label,
        reason=option.reason or "",
    )
    body = user_summary.append_summary(
        body, status_url=status_url, issue=int(issue["number"]),
        title=issue.get("title"), language_code=language_code,
    )
    return "\n".join((
        run_marker(run_id),
        comment_kind_marker(COMMENT_KIND_REQUEUED),
        body,
        "",
        render_block(stop),
        render_answer(stop.question.id or "q1", value=option.label),
    ))


def amended_body(body: object, criterion: str, language_code: str,
                 *, question_id: str | None = None) -> str | None:
    """'body' with 'criterion' as an acceptance criterion, or None if there.

    The criterion joins an acceptance section Orbi already appended, and
    creates one (with its hidden marker) when the ticket has none, so the
    ticket keeps ONE acceptance block however the amendment arrives.

    'question_id' is the question the answer replies to (Issue #2241): a
    criterion Orbi already appended for THAT question is replaced, so a
    person who answers A and then B gets a ticket stating B alone, while
    another question's criterion stays. Without it (the criteria proposal
    of /orbi amend) the append is never a replacement.
    """
    existing = body if isinstance(body, str) else ""
    earlier = (
        acceptance_section.tagged_criterion(existing, question_id)
        if question_id is not None else None
    )
    if earlier == criterion:
        # The same answer again: the body already states it.
        return None
    if earlier is not None:
        # The line is rewritten in place, so every other byte of the body
        # -- the ticket's own text included -- stays exactly as it is.
        return existing.replace(
            acceptance_section.criterion_line(earlier, question_id),
            acceptance_section.criterion_line(criterion, question_id),
            1,
        )
    if criterion in existing:
        return None
    marker = acceptance_section.appended_marker()
    item = acceptance_section.criterion_line(criterion, question_id)
    if marker in existing:
        return existing.replace(marker, f"{item}\n\n{marker}", 1)
    return acceptance_section.appended_body(
        existing,
        acceptance_section.render_acceptance(
            (criterion,), language_code, question_id=question_id,
        ),
    )


def report_once(stop: StopQuestion | None, *, issue: dict, source_repo: str,
                run_id: str, language_code: str, status_url: str | None,
                pr_url: str | None,
                ready_label: str | None = None) -> str | None:
    """Answer the stop once, or return None to keep the terminal report.

    The counter is the 'requeued' comment every automatic resume writes
    ('orbi.requeue.marker_present', Issue #2202 included), so an Issue gets
    ONE over its life and no new state store appears. The history read is the
    capability check: when it fails the counter cannot be proven unused, so
    the stop stays terminal rather than risk a second automatic resume — a
    stop a person resolves is recoverable, a loop is not.

    The order is the ticket's: the criterion lands in the body the next
    session reads FIRST, the counter comment second, the queue label last.
    """
    ready_label = delivery_labels.queue_label(ready_label)
    option = takeable_option(stop)
    if option is None:
        return None
    number = int(issue["number"])
    try:
        history = issue_comments(number, repo=source_repo)
    except Exception:
        LOGGER.exception("issue=%s question history read failed", number)
        event("question_history_read_failed", issue=number, run_id=run_id)
        return None
    if requeue.marker_present(history, repo=source_repo):
        return None
    amended = amended_body(
        issue.get("body"), option.description, language_code,
        question_id=stop.question.id,
    )
    if amended is not None:
        acceptance_section.write_body(number, repo=source_repo, body=amended)
        issue["body"] = amended
    comment_issue(number, repo=source_repo, body=comment_body(
        stop, option, issue=issue, run_id=run_id, language_code=language_code,
        status_url=status_url,
    ))
    apply_label_patch(
        number, repo=source_repo,
        event=EVENT_FIX_NEEDED if pr_url else EVENT_REQUEUE,
        ready_label=ready_label,
    )
    notify.send_if_enabled(language.text(
        language_code, "question.telegram", decision=option.label,
        reason=option.reason or "",
        url=f"https://github.com/{source_repo}/issues/{number}",
    ))
    event(
        "question_auto_resumed", issue=number, run_id=run_id,
        question=stop.question.id, label=option.label,
    )
    return requeue.OUTCOME_REQUEUED
