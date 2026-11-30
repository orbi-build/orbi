"""One decision for Orbi's own comments (Issue #2409).

Whether a comment is Orbi's own output, and which kind it is, is decided in
one low-level module and every caller uses that decision. The shapes are the
official ones (docs/public-contracts.mdx): the run marker prefix, the five
kind markers, the progress block, the clarification stop's optional @mention
line, the trailing command receipt and the trailing runner footer. The author
is never read: a self-hosted maintainer sharing the runner's account gets the
same answer.
"""
from __future__ import annotations

import pytest

import orbi.answer as answer
import orbi.clarify_stop as clarify_stop
import orbi.pi_session as pi_session
from orbi import comment_kind, comment_own, progress, question, ticket_command
from orbi.delivery_labels import PR_OPENED_LABEL
from orbi.ticket_command import CommandSpec

from tests.fakes import comment_own as comment_own_fakes

REPO = "owner/repo"
RUN_ID = "abcdef12"
RUN_MARKER = f"<!-- orbi:run={RUN_ID} -->"
DIGEST = "a" * 64
LOGIN = "maintainer"
SHARED_LOGIN = "orbi-build[bot]"

# A person's /orbi command that quotes an engine log line carrying the run
# marker. It is the person's command, never engine output.
PERSON_QUOTING_MARKER = f"""/orbi probe alpha

The log line I mean:
> {RUN_MARKER}"""

KINDED = f"""{RUN_MARKER}
<!-- orbi:comment=review-round -->

**Review round 1**"""

STARTED = f"""{RUN_MARKER}
<!-- orbi:comment=started -->

Orbi started Pi: run_id={RUN_ID}"""

RUN_ONLY = f"""{RUN_MARKER}

The delivery stopped."""

PROGRESS = f"""{RUN_MARKER}
<!-- orbi:progress:v1 {{"step":"implement","reported_at":"2026-11-30T22:44:22Z","activity":null}} -->

**Orbi progress**"""

CLARIFY_STOP = f"""@{LOGIN}
{RUN_MARKER}
<!-- orbi:clarify-stop:{DIGEST} -->

The ticket needs more detail."""

RECEIPT = """**/orbi probe command not applied**

- reason: not a candidate

<!-- orbi-probe-command-rejected comment=123 -->"""

FOOTER = """A short engine note.

<!-- runner=8a12fb1c -->"""

# What the shared writer actually posts: the receipt's trailing marker with
# the runner footer below it (Issue #2407).
RECEIPT_WITH_FOOTER = RECEIPT + "\n\n<!-- runner=8a12fb1c -->"

PLAIN = "Thanks, I will take a look."

# body, the kind the one decision must answer (None = a person's comment).
SHAPES = {
    "person command quoting a run marker": (PERSON_QUOTING_MARKER, None),
    "kinded run-scoped comment": (KINDED, "review-round"),
    "started run-scoped comment": (STARTED, "started"),
    "un-kinded run-scoped comment": (RUN_ONLY, "run"),
    "progress comment": (PROGRESS, "progress"),
    "clarify stop with an @mention line": (CLARIFY_STOP, "clarify-stop"),
    "command receipt": (RECEIPT, "receipt"),
    "posted command receipt": (RECEIPT_WITH_FOOTER, "receipt"),
    "runner footer at the end": (FOOTER, "footer"),
    "person's plain comment": (PLAIN, None),
}

TRAILING_SHAPES = {
    "command receipt", "posted command receipt", "runner footer at the end",
}

PROBE = CommandSpec(
    name="probe", subcommand="probe", arity=1, permission="write",
    validate=lambda *args, **kwargs: None,
    apply=lambda *args, **kwargs: None,
    usage="/orbi probe <value>", description="probe",
)

CHOICE = {
    "id": "q1", "kind": "choice",
    "summary": "The reviewer and the engine disagree.",
    "question": "How should this delivery go on?",
    "options": [
        {"label": "Add the assumption", "description": "tag survives reload",
         "action": "amend_requeue"},
        {"label": "Drop the work", "description": "close it",
         "action": "close_all"},
    ],
}
STOP_COMMENT = {
    "id": 1, "createdAt": "2026-11-17T00:00:00Z",
    "author": {"login": "orbi-build"},
    "body": (
        f"{RUN_MARKER}\n<!-- orbi:comment=failure -->\n\n"
        + question.render_stop(
            question.parse_stop(CHOICE, "authority"), "en")
    ),
}
ANSWER = question.render_answer(
    "q1", value="Add the assumption", by=LOGIN,
)


def _with_segment(name: str, segment: str) -> str:
    """One shape body carrying an extra segment, shape kept intact."""
    body, _kind = SHAPES[name]
    if name not in TRAILING_SHAPES:
        return f"{body}\n\n{segment}"
    lines = body.rstrip("\n").splitlines()
    marker = lines.pop()
    return "\n".join([*lines, "", segment, "", marker]) + "\n"


@pytest.mark.parametrize("name", SHAPES)
def test_one_decision_classifies_every_official_shape(name):
    body, kind = SHAPES[name]
    assert comment_own.own_comment_kind(body) == kind
    assert comment_own.is_own_comment({"body": body}) is (kind is not None)


def test_the_decision_tolerates_unreadable_input():
    assert comment_own.own_comment_kind(None) is None
    assert comment_own.own_comment_kind("") is None
    assert comment_own.is_own_comment(None) is False
    assert comment_own.is_own_comment("not a comment") is False
    assert comment_own.clarify_stop_digest(None) is None
    assert comment_own.command_receipt_line(None) is None
    assert comment_own.command_receipt_line("<!-- runner=x -->") is None
    assert comment_own.ends_with_runner_footer(None) is False
    assert comment_own.carries_command_receipt(
        None, "orbi-probe-command") is False
    assert comment_own.carries_command_receipt(
        {"body": None}, "orbi-probe-command") is False
    assert comment_own.carries_command_receipt(
        {"body": "<!-- runner=x -->"}, "orbi-probe-command") is False


@pytest.mark.parametrize("name", SHAPES)
@pytest.mark.parametrize("login", [LOGIN, SHARED_LOGIN])
def test_the_decision_never_reads_the_author(name, login):
    body, kind = SHAPES[name]
    comment = {"body": body, "author": {"login": login}}
    assert comment_own.own_comment_kind(comment["body"]) == kind
    assert ticket_command.is_runner_comment(comment) is (kind is not None)


def test_every_caller_holds_the_one_implementation():
    assert ticket_command.is_own_comment is comment_own.is_own_comment
    assert ticket_command.carries_run_marker is comment_own.carries_run_marker
    assert pi_session.is_own_comment is comment_own.is_own_comment
    assert answer.is_own_comment is comment_own.is_own_comment
    # The canonical kind is the same function every kind reader imports
    # through `orbi.comment_kind`.
    assert comment_kind.comment_kind is comment_own.comment_kind


def test_the_command_scan_reads_the_person_command_that_quotes_a_marker():
    comment = {"body": PERSON_QUOTING_MARKER, "author": {"login": LOGIN}}
    assert ticket_command._occurrences([comment], PROBE) == [(comment, "alpha")]


@pytest.mark.parametrize(
    "name", [name for name, (_body, kind) in SHAPES.items() if kind is not None],
)
def test_the_command_scan_skips_every_own_shape(name):
    comment = {"body": _with_segment(name, "/orbi probe alpha")}
    assert ticket_command._occurrences([comment], PROBE) == []


@pytest.mark.parametrize("name", SHAPES)
def test_the_answer_gate_reads_the_one_decision(monkeypatch, name):
    # The maintainer has write permission, and no receipt comment quotes
    # the answer, so the gate reads the decision.
    comment_own_fakes.trust_the_answer(monkeypatch)
    body, kind = SHAPES[name]
    comment = {
        "id": 2, "createdAt": "2026-11-17T00:00:05Z",
        "author": {"login": LOGIN}, "body": _with_segment(name, ANSWER),
    }
    decision = answer._pending(
        [STOP_COMMENT, comment], repo=REPO,
        stage=PR_OPENED_LABEL, language_code="en",
    )
    # A person's answer is read; every engine shape is skipped.
    assert (decision is not None) is (kind is None)


@pytest.mark.parametrize("name", SHAPES)
def test_the_progress_locator_uses_the_shared_kind(name):
    body, kind = SHAPES[name]
    comment = {"id": 1, "body": body}
    found = progress.find_progress_comment([comment], RUN_ID)
    assert (found is not None) is (kind == "progress")
    found = progress.find_started_comment([comment], RUN_ID)
    assert (found is not None) is (kind == "started")


@pytest.mark.parametrize("name", SHAPES)
def test_the_clarify_stop_locator_uses_the_shared_prefix(monkeypatch, name):
    comment_own_fakes.runner_login(monkeypatch, LOGIN)
    body, kind = SHAPES[name]
    comment = {"body": body, "author": {"login": LOGIN}}
    located = clarify_stop.authoritative_stop(
        {"number": 7}, REPO, comments=[comment],
    )
    assert (located is not None) is (kind == "clarify-stop")
