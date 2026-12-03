"""orbi draft (Issue #2041): one sentence into deliverable Issues, checked
before they are shown, split when the request is too big, and never bounced
by the pre-work check at claim time.

Pi and gh are stubbed through tests/seam.py: the drafting session and the
fidelity pass are replaced by queued answers (the engine's own parsing,
ordering and checking are what the tests drive), and gh is the in-memory
FakeGh, so the created Issues, their relations, labels and order are the
observable result.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import orbi.clarify as clarify
import orbi.cli_commands as cli_commands
import orbi.draft as draft
import orbi.draft_choice as draft_choice
import orbi.draft_cli as draft_cli
import orbi.draft_document as draft_document
import orbi.draft_marker as draft_marker
import orbi.draft_prompt as draft_prompt
import orbi.question as question
from orbi import provider_balance
from orbi.config import RunnerConfig
from orbi.delivery_labels import (
    BUG_LABEL, EPIC_LABEL, IN_PROGRESS_LABEL, NEEDS_DETAIL_LABEL, P0_LABEL,
    READY_LABEL,
)

from tests.fakes import draft as draft_fakes
from tests.fakes.github import FakeGh

REPO = "acme/app"
RUN_ID = "a1b2c3d4"
KEY = "draft-abc123"

OUTCOME = "## Outcome\n\nA user can tag a note."
ACCEPTANCE = "## Acceptance\n\n- Adding a tag makes the note findable."


def issue(title: str, outcome: str = OUTCOME, after: int | None = None) -> dict:
    body = f"{outcome}\n\n{ACCEPTANCE}"
    entry: dict = {"title": title, "body": body}
    if after is not None:
        entry["after"] = after
    return entry


TWO_ISSUES = [
    issue("Tag a note"),
    issue("Filter notes by tag", outcome="## Outcome\n\nA user can filter.",
          after=1),
]
THREE_ISSUES = [
    issue("Tag a note"),
    issue("Filter notes by tag", outcome="## Outcome\n\nA user can filter.",
          after=1),
    issue("Export a note", outcome="## Outcome\n\nA user can export.",
          after=2),
]

FIDELITY_RULES = "Fidelity: remove what the person did not ask for."

# Two options in the shape a question carries (Issue #2136), the recommended
# one marked by its label suffix.
TWO_OPTIONS = [
    {"label": "A local store (Recommended)",
     "description": "Keeps everything in one file."},
    {"label": "A remote store",
     "description": "Reads and writes through a server."},
]


# --- the fixtures --------------------------------------------------------

@pytest.fixture
def gh() -> FakeGh:
    return FakeGh(REPO)


@pytest.fixture
def recorder(monkeypatch, gh):
    return draft_fakes.install_gh(monkeypatch, gh)


@pytest.fixture
def sessions(monkeypatch):
    return draft_fakes.install_sessions(monkeypatch)


@pytest.fixture
def config(tmp_path, recorder, monkeypatch) -> RunnerConfig:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    # The fixture checkout stands in for the fetched origin/<base> view a
    # round reads; the view itself is covered over real git repositories in
    # tests/test_draft_repo_view.py.
    draft_fakes.stop_repo_view(monkeypatch)
    deploy = tmp_path / "deploy"
    rules = deploy / draft.FIDELITY_REL
    rules.parent.mkdir(parents=True)
    rules.write_text(FIDELITY_RULES, encoding="utf-8")
    return RunnerConfig(
        repo_dir=checkout, deploy_home=deploy, workspace_root=tmp_path,
        source_repos=(REPO,),
    )


def run_round_cli(config, payload: dict, session_dir: Path):
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, session_dir=session_dir,
        stdin=io.StringIO(json.dumps(payload)),
        stdout=out, stderr=err,
    )
    return code, out.getvalue(), err.getvalue()


def run_create(config, payload: dict):
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, create=True,
        stdin=io.StringIO(json.dumps(payload)),
        stdout=out, stderr=err,
    )
    return code, out.getvalue(), err.getvalue()


def test_the_answer_tools_the_allowlist_names_are_the_shipped_ones():
    """The allowlist may only name tools the shipped extension registers."""
    source = draft.DRAFT_EXTENSION.read_text(encoding="utf-8")
    for name in (draft.WRITE_DRAFT_TOOL, draft.ASK_USER_TOOL):
        assert f'"{name}"' in source
        assert name in draft.draft_system_prompt()


# --- 6 + 10: one criteria text, the check's prompt unchanged --------------

def test_the_draft_prompt_carries_the_checks_own_criteria_text():
    prompt = draft.draft_system_prompt()
    assert clarify.TICKET_CHECK_CRITERIA in prompt
    assert clarify.TICKET_CHECK_CRITERIA in clarify.CLARIFY_SYSTEM_PROMPT
    # The three identifiers the check answers with travel with the text.
    for identifier in ("observable_result", "acceptance_condition",
                       "single_outcome"):
        assert identifier in prompt


def test_the_pre_work_check_prompt_is_byte_identical_after_sharing():
    """Sharing the criteria must not reword the gate (Issue #2041)."""
    digest = hashlib.sha256(
        clarify.CLARIFY_SYSTEM_PROMPT.encode("utf-8"),
    ).hexdigest()
    assert digest == (
        "41c3cb5b282458112b713fa97ee65f989866cb06a76149a880f23990e228691b"
    )


# --- 1 + 2: the round ----------------------------------------------------

def test_a_round_that_splits_a_request_returns_several_issues(
    config, sessions, monkeypatch, tmp_path,
):
    judged = draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    code, out, err = run_round_cli(
        config, {"message": "notes need tags"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert [entry["title"] for entry in answer["issues"]] == [
        "Tag a note", "Filter notes by tag",
    ]
    for entry in answer["issues"]:
        assert "## Outcome" in entry["body"]
        assert "## Acceptance" in entry["body"]
    assert answer["issues"][1]["after"] == 1
    assert answer["check"] == "passed"
    assert len(judged) == 2


def test_a_forward_after_reference_is_refused(config, sessions, monkeypatch,
                                             tmp_path):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(issue("First", after=2), issue("Second"))
    code, out, err = run_round_cli(
        config, {"message": "x"}, tmp_path / "session",
    )
    assert code == 1
    failure = json.loads(err)
    assert failure["code"] == "invalid_draft"
    assert "EARLIER" in failure["detail"]


def test_a_round_that_only_asks_questions_returns_no_issues(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_questions("Which store?", "Which language?")
    code, out, err = run_round_cli(
        config, {"message": "add tags"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["issues"] == []
    assert [
        question["question"] for question in answer["questions"]
    ] == ["Which store?", "Which language?"]
    assert answer["questions"][0]["header"] == "Choice"
    assert "check" not in answer


# --- a request not to change code ends with a reply alone (Issue #2201) ---

REPLY_ONLY = (
    "Nothing here is worth changing as code; the button label reads fine."
)


def test_a_reply_only_round_returns_no_issues_and_runs_no_check(
    config, sessions, monkeypatch, tmp_path,
):
    """Issue #2201: an explicit "do not change code" answer carries a reply
    alone, so the round prints it with empty issues and questions and runs
    neither the fidelity pass nor the pre-work check."""
    judged = draft_fakes.judge_passing(monkeypatch)
    sessions.queue({"kind": "reply", "reply": REPLY_ONLY})
    code, out, err = run_round_cli(
        config, {"message": "just review it, don't touch the code"},
        tmp_path / "session",
    )
    assert code == 0, err
    assert json.loads(out) == {
        "reply": REPLY_ONLY, "questions": [], "issues": [],
    }
    assert sessions.fidelity_calls == []
    assert judged == []


def test_a_bare_string_question_parses_without_header_or_options(
    config, sessions, monkeypatch, tmp_path,
):
    """A question may be only its sentence (Issue #2147): the engine
    defines the shape, so what it accepts is what it returns."""
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue({
        "kind": "questions", "reply": "Two things are missing.",
        "questions": ["Which store?", "Which language?"],
    })
    code, out, err = run_round_cli(
        config, {"message": "add tags"}, tmp_path / "session",
    )
    assert code == 0, err
    assert json.loads(out)["questions"] == [
        {"question": "Which store?"}, {"question": "Which language?"},
    ]


def test_a_question_without_a_header_still_parses(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_passing(monkeypatch)
    options = [
        {"label": "A local store",
         "description": "Keeps everything in one file."},
        {"label": "A remote store",
         "description": "Reads and writes through a server."},
    ]
    sessions.queue({
        "kind": "questions", "reply": "One thing is missing.",
        "questions": [{"question": "Which store?", "options": options}],
    })
    code, out, err = run_round_cli(
        config, {"message": "add tags"}, tmp_path / "session",
    )
    assert code == 0, err
    assert json.loads(out)["questions"] == [
        {"question": "Which store?", "options": options},
    ]


def test_a_recommended_option_is_taken_wherever_it_sits(
    config, sessions, monkeypatch, tmp_path,
):
    """Where the recommended option sits is the caller's business: the
    engine takes that one wherever it is and never returns the question
    (Issue #2198)."""
    draft_fakes.judge_passing(monkeypatch)
    options = [TWO_OPTIONS[1], TWO_OPTIONS[0]]
    sessions.queue({
        "kind": "questions", "reply": "One thing is missing.",
        "questions": [{"question": "Which store?", "header": "Store",
                       "options": options}],
    })
    sessions.queue_draft(*TWO_ISSUES)
    code, out, err = run_round_cli(
        config, {"message": "add tags"}, tmp_path / "session",
    )
    assert code == 0, err
    assert json.loads(out)["questions"] == []
    drafting = sessions.calls[1].context
    assert "A local store" in drafting
    assert "A remote store" not in drafting


def test_a_recommended_field_is_taken_like_a_recommended_label(
    config, sessions, monkeypatch, tmp_path,
):
    """One question parser for drafting and stops (Issue #2228): an option
    marked `"recommended": true` is the engine's answer in a drafting round
    too, exactly like an option whose label ends in "(Recommended)"."""
    draft_fakes.judge_passing(monkeypatch)
    options = [
        {"label": "A local store in the project",
         "description": "Keeps everything in one file.",
         "recommended": True},
        {"label": "A remote store behind a server",
         "description": "Reads and writes through a server."},
    ]
    sessions.queue({
        "kind": "questions", "reply": "One thing is missing.",
        "questions": [{"question": "Which store?", "header": "Store",
                       "options": options}],
    })
    sessions.queue_draft(*TWO_ISSUES)
    code, out, err = run_round_cli(
        config, {"message": "add tags"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["questions"] == []
    assert [entry["title"] for entry in answer["issues"]] == [
        "Tag a note", "Filter notes by tag",
    ]
    # The option's own words reach the session that writes the draft and the
    # reply the person reads; the option not taken never does.
    drafting = sessions.calls[1].context
    assert "A local store in the project" in drafting
    assert "A remote store behind a server" not in drafting
    assert "A local store in the project" in answer["reply"]
    assert "A remote store behind a server" not in answer["reply"]


# --- 3: the session resumes; a replay still drafts -----------------------

def test_the_second_round_resumes_the_same_session(config, sessions,
                                                   monkeypatch, tmp_path):
    draft_fakes.judge_passing(monkeypatch)
    session_dir = tmp_path / "session"
    sessions.queue_questions("Which store?")
    run_round_cli(config, {"message": "add tags"}, session_dir)
    sessions.queue_draft(*TWO_ISSUES)
    code, out, err = run_round_cli(
        config,
        {
            "message": "sqlite",
            "conversation": [
                {"role": "person", "text": "add tags"},
                {"role": "orbi", "text": "Which store?"},
            ],
        },
        session_dir,
    )
    assert code == 0, err
    first, second = sessions.calls
    assert first.session_root == second.session_root == session_dir.resolve()
    assert first.resume is False
    assert second.resume is True
    # The replayed conversation reaches the session, not just the prompt.
    assert "Which store?" in second.context
    assert "sqlite" in second.context


def test_a_lost_session_still_drafts_from_the_replayed_conversation(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    payload = {
        "message": "sqlite",
        "conversation": [
            {"role": "person", "text": "add tags"},
            {"role": "orbi", "text": "Which store?"},
        ],
        "draft": {"issues": TWO_ISSUES},
    }
    code, out, err = run_round_cli(config, payload, tmp_path / "fresh")
    assert code == 0, err
    call = sessions.calls[0]
    assert call.resume is False
    assert json.loads(out)["issues"][0]["title"] == "Tag a note"
    assert "add tags" in call.context


# --- 10b: the check, exactly one rewrite ---------------------------------

def test_a_failing_draft_gets_exactly_one_rewrite(config, sessions,
                                                  monkeypatch, tmp_path):
    draft_fakes.judge_sequence(monkeypatch, [
        (False, ("single_outcome",)),
        (True, ()),
        (True, ()),
    ])
    sessions.queue_draft(issue("One big thing"))
    sessions.queue_draft(*TWO_ISSUES)
    code, out, err = run_round_cli(
        config, {"message": "everything"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["check"] == "passed"
    assert len(answer["issues"]) == 2
    # Exactly two drafting sessions: the first draft and its ONE rewrite.
    assert len(sessions.calls) == 2
    assert "single_outcome" in sessions.calls[1].context


def test_the_reply_describes_the_rewritten_draft(config, sessions,
                                                 monkeypatch, tmp_path):
    """The one sentence the person reads is the rewrite's own."""
    draft_fakes.judge_sequence(monkeypatch, [
        (False, ("single_outcome",)),
        (True, ()),
        (True, ()),
    ])
    sessions.queue_draft(
        issue("One big thing"), reply="One Issue will change X.",
    )
    sessions.queue_draft(*TWO_ISSUES, reply="Two Issues will change X.")
    code, out, err = run_round_cli(
        config, {"message": "everything"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["issues"][0]["title"] == "Tag a note"
    assert answer["reply"] == "Two Issues will change X."


def test_a_draft_that_still_fails_reports_the_failed_checks(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_failing(monkeypatch, "single_outcome")
    sessions.queue_draft(issue("One big thing"))
    sessions.queue_draft(issue("Still one big thing"))
    code, out, err = run_round_cli(
        config, {"message": "everything"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["check"] == "single_outcome"
    assert answer["issues"][0]["title"] == "Still one big thing"
    assert len(sessions.calls) == 2


def test_an_unavailable_check_fails_open(config, sessions, monkeypatch,
                                         tmp_path):
    draft_fakes.judge_unavailable(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    code, out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )
    assert code == 0, err
    assert json.loads(out)["check"] == "passed"


# --- the fidelity pass ---------------------------------------------------

def test_an_empty_fidelity_pass_returns_the_draft_with_a_warning(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    sessions.fidelity.append("no JSON here")
    code, out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["warning"] == "fidelity_pass_empty"
    assert len(answer["issues"]) == 2


# Issue #2085: the pass only revises titles and bodies; the number of
# Issues and every `after` link stay exactly as the drafter wrote them.
def test_a_fidelity_answer_that_moves_after_still_revises_the_draft(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    sessions.fidelity.append(json.dumps({"issues": [
        issue("Tag a note, revised", after=1),
        issue("Filter notes, revised"),
    ]}))
    code, out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert "warning" not in answer
    assert [entry["title"] for entry in answer["issues"]] == [
        "Tag a note, revised", "Filter notes, revised",
    ]
    # The drafter's order survives the pass's copy of `after`.
    assert [entry.get("after") for entry in answer["issues"]] == [None, 1]


def test_a_fidelity_answer_with_another_issue_count_keeps_the_draft(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    sessions.fidelity.append(json.dumps({
        "issues": [issue("Tag a note, revised")],
    }))
    code, out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["warning"] == "fidelity_pass_empty"
    assert answer["issues"] == TWO_ISSUES


def test_a_failed_fidelity_pass_never_fails_the_round(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    sessions.fidelity.append(RuntimeError("boom"))
    code, out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )
    assert code == 0, err
    assert json.loads(out)["warning"] == "fidelity_pass_failed: RuntimeError"


# Issue #2050: the pass removes what the person did not ask for, so it
# must hear everything the person asked for, not only the latest message.
EARLIER_ROUND = (
    "add one line at the end of the `summary` output with the total "
    "record count"
)
ANSWER_ROUND = "1. Which records count? → payments only"
ANSWER_CONVERSATION = [
    {"role": "person", "text": EARLIER_ROUND},
    {"role": "orbi", "text": "Shall I count every record, or only payments?"},
]
EARLIER_ROUND_ISSUE = {
    "title": "Count the records",
    "body": (
        "## Outcome\n\n" + EARLIER_ROUND + "\n\n## Acceptance\n\n"
        "- payments only\n- the existing output lines stay where they are"
    ),
}


def test_the_fidelity_pass_hears_every_person_turn(
    config, sessions, monkeypatch, tmp_path,
):
    """The answer alone is not the request: the pass gets the earlier turn."""
    draft_fakes.judge_passing(monkeypatch)
    draft_fakes.fidelity_echoes_request(monkeypatch, sessions)
    sessions.queue_draft(issue("Count the records"))
    code, out, err = run_round_cli(
        config,
        {"message": ANSWER_ROUND, "conversation": ANSWER_CONVERSATION},
        tmp_path / "session",
    )
    assert code == 0, err
    request = json.loads(out)["issues"][0]["body"]
    assert EARLIER_ROUND in request
    assert "payments only" in request
    # Orbi's own question is not the person's words.
    assert "count every record" not in request


def test_an_outcome_from_an_earlier_round_survives_the_fidelity_pass(
    config, sessions, monkeypatch, tmp_path,
):
    """The pass strips lines the request does not name; the earlier person
    turn is part of the request, so its outcome stays in the draft."""
    draft_fakes.judge_passing(monkeypatch)
    draft_fakes.fidelity_removes_unmentioned_lines(monkeypatch, sessions)
    sessions.queue_draft(EARLIER_ROUND_ISSUE)
    code, out, err = run_round_cli(
        config,
        {"message": ANSWER_ROUND, "conversation": ANSWER_CONVERSATION},
        tmp_path / "session",
    )
    assert code == 0, err
    body = json.loads(out)["issues"][0]["body"]
    assert EARLIER_ROUND in body
    assert "payments only" in body
    # What the person never asked for is still removed.
    assert "stay where they are" not in body


def test_a_first_round_gives_the_fidelity_pass_the_message_alone(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    run_round_cli(config, {"message": "notes"}, tmp_path / "session")
    payload = json.loads(sessions.fidelity_calls[0].context)
    assert payload["request"] == "notes"


@pytest.mark.parametrize("conversation", [
    None,
    "junk",
    [],
    ["junk", {"role": "orbi", "text": "Which store?"},
     {"role": "person", "text": "   "}],
])
def test_a_conversation_without_person_words_passes_the_message(
    config, sessions, monkeypatch, tmp_path, conversation,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    run_round_cli(
        config,
        {"message": "notes", "conversation": conversation},
        tmp_path / "session",
    )
    payload = json.loads(sessions.fidelity_calls[0].context)
    assert payload["request"] == "notes"


def test_a_person_turn_without_a_role_is_still_the_person(
    config, sessions, monkeypatch, tmp_path,
):
    """The turn shape `render_context` already treats as the person's."""
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    run_round_cli(
        config,
        {"message": "sqlite", "conversation": [{"text": "add tags"}]},
        tmp_path / "session",
    )
    request = json.loads(sessions.fidelity_calls[0].context)["request"]
    assert "add tags" in request
    assert request.endswith("sqlite")


def test_the_fidelity_pass_uses_the_shipped_rules(config, sessions,
                                                  monkeypatch, tmp_path):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    run_round_cli(config, {"message": "notes"}, tmp_path / "session")
    call = sessions.fidelity_calls[0]
    assert call.system_prompt.startswith(FIDELITY_RULES)
    assert call.session_root == (
        (tmp_path / "session").resolve() / draft.FIDELITY_DIR
    )


# --- one heading language for the whole draft (Issue #2433) -------------

# The fidelity pass rewrites the body after the drafter, and its rules named
# the two sections it adds in English, so a Chinese draft came out carrying
# Chinese headings plus `## Not included (suggestions)` / `## Assumptions`.
# One rule holds for the whole draft, whichever step writes the body. The
# fixture hands the pass a stub rules file, so the sentence that reaches it
# here is the engine's own protocol sentence — every deployment gets it, even
# one whose rules file predates it.
CJK_REQUEST = "照截图给备注加一个函数"
CHINESE_DRAFT = {
    "title": "给备注加一个函数",
    "body": "## 观察到的结果\n\n用户能在备注上看到一个函数。\n\n"
            "## 验收条件\n\n- 备注上出现这个函数。",
}
ENGLISH_DRAFT = issue("Add a function to a note")
# Every English section name of the draft's full form: a body written in
# another language carries none of them as a heading.
ENGLISH_SECTIONS = (
    "Request", "Current state", "User outcome", "Preconditions",
    "Acceptance", "Evidence", "Not included (suggestions)", "Out of scope",
    "Assumptions", "Decisions",
)


def headings_of(body: str) -> list[str]:
    """The heading text of every heading line, without its # marks."""
    return [
        line.lstrip("#").strip()
        for line in body.splitlines() if line.lstrip().startswith("#")
    ]


def draft_and_create(config, sessions, gh, monkeypatch, tmp_path, request,
                     drafted):
    """Draft one request through the round and create its Issue.

    Returns the round's document (its reply, its check) and the body as
    created on GitHub.
    """
    draft_fakes.judge_passing(monkeypatch)
    draft_fakes.fidelity_moves_an_item_to_the_suggestions_section(
        monkeypatch, sessions,
    )
    sessions.queue_draft(drafted)
    code, out, err = run_round_cli(
        config, {"message": request}, tmp_path / "session",
    )
    assert code == 0, err
    round_document = json.loads(out)
    code, out, err = run_create(
        config, {"key": KEY, "issues": round_document["issues"]},
    )
    assert code == 0, err
    return round_document, gh.issues[json.loads(out)["created"][0]]["body"]


def test_a_chinese_draft_carries_no_english_section_heading(
    config, sessions, gh, monkeypatch, tmp_path,
):
    """The pass used to write `## Not included (suggestions)` and
    `## Assumptions` into a body whose other headings are Chinese."""
    draft_document, body = draft_and_create(
        config, sessions, gh, monkeypatch, tmp_path, CJK_REQUEST,
        CHINESE_DRAFT,
    )
    # The pre-work check judges the text, never the template headings, so
    # the Chinese draft passes it as it stands (acceptance 2).
    assert draft_document["check"] == "passed"
    assert draft_document["reply"]
    assert headings_of(body)
    for heading in headings_of(body):
        assert not heading.startswith(ENGLISH_SECTIONS), heading
    assert "未包含（建议）" in body
    assert "假设" in body


def test_an_english_draft_keeps_its_english_section_headings(
    config, sessions, gh, monkeypatch, tmp_path,
):
    """The same flow in English is unchanged."""
    _, body = draft_and_create(
        config, sessions, gh, monkeypatch, tmp_path,
        "Add a function to a note", ENGLISH_DRAFT,
    )
    assert "## Not included (suggestions)" in body
    assert "## Assumptions" in body


def test_the_heading_language_rule_reaches_both_sessions(
    config, sessions, monkeypatch, tmp_path,
):
    """One rule, and the engine states it to the drafter AND to the pass, so
    the later step cannot override the earlier one."""
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(issue("Tag a note"))
    code, _, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )
    assert code == 0, err
    rule = draft_prompt.HEADING_LANGUAGE_RULE
    assert rule in sessions.calls[0].system_prompt
    assert rule in sessions.fidelity_calls[0].system_prompt


# --- 9: failures ---------------------------------------------------------

def test_a_failed_round_prints_code_step_detail(config, sessions, tmp_path):
    sessions.queue((None, subprocess.TimeoutExpired(cmd=["pi"], timeout=1)))
    code, out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )
    assert code == 1
    assert out == ""
    failure = json.loads(err)
    assert failure["code"] == "timeout"
    assert failure["step"] == "run the drafting session"
    assert "TimeoutExpired" in failure["detail"]


def test_a_round_that_timed_out_after_writing_the_draft_returns_it(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue((
        {"kind": "draft", "reply": "It will change X.",
         "issues": TWO_ISSUES},
        subprocess.TimeoutExpired(cmd=["pi"], timeout=1),
    ))
    code, out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )
    assert code == 0, err
    assert len(json.loads(out)["issues"]) == 2


def test_broken_stdin_fails_fast(config, tmp_path):
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, session_dir=tmp_path / "s",
        stdin=io.StringIO("not json"), stdout=out, stderr=err,
    )
    assert code == 1
    assert json.loads(err.getvalue())["code"] == "invalid_input"


# --- 4: creation ---------------------------------------------------------

def test_create_makes_three_issues_one_edge_and_labels_last(
    config, recorder, gh,
):
    code, out, err = run_create(
        config, {"key": KEY, "issues": THREE_ISSUES},
    )
    assert code == 0, err
    created = json.loads(out)["created"]
    assert len(created) == 3
    assert [gh.issues[n]["title"] for n in created] == [
        "Tag a note", "Filter notes by tag", "Export a note",
    ]
    # Exactly one blockedBy edge, and it is the third waiting for the second.
    assert gh.issues[created[2]]["blocked_by"] == [
        {"number": created[1], "state": "OPEN"},
    ]
    assert gh.issues[created[0]]["blocked_by"] == []
    for number in created:
        assert gh.issues[number]["labels"] == [READY_LABEL]
    commands = [" ".join(c) for c in recorder.commands]
    for number in created:
        label_at = next(
            index for index, command in enumerate(commands)
            if command.startswith(
                f"gh api --method PUT repos/{REPO}/issues/{number}/labels",
            )
        )
        create_at = next(
            index for index, command in enumerate(commands)
            if command.startswith(
                f"gh issue create --repo {REPO} --title "
                f"{gh.issues[number]['title']}",
            )
        )
        assert create_at < label_at
    third = created[2]
    edge_at = next(
        index for index, command in enumerate(commands)
        if command == (
            f"gh issue edit {third} --repo {REPO} --add-blocked-by "
            f"{created[1]}"
        )
    )
    label_at = next(
        index for index, command in enumerate(commands)
        if command.startswith(
            f"gh api --method PUT repos/{REPO}/issues/{third}/labels",
        )
    )
    assert edge_at < label_at


def test_create_twice_creates_nothing_new(config, recorder, gh):
    payload = {"key": KEY, "issues": THREE_ISSUES}
    first = json.loads(run_create(config, payload)[1])["created"]
    second = json.loads(run_create(config, payload)[1])["created"]
    assert second == first
    assert len(gh.issues) == 3


def test_a_different_draft_key_creates_its_own_issues(config, recorder, gh):
    run_create(config, {"key": "one", "issues": TWO_ISSUES})
    run_create(config, {"key": "two", "issues": TWO_ISSUES})
    assert len(gh.issues) == 4


def test_a_marker_from_another_account_is_never_adopted(config, recorder, gh):
    run_create(config, {"key": KEY, "issues": TWO_ISSUES})
    for entry in gh.issues.values():
        entry["author"] = {"login": "app/someone-else"}
    created = json.loads(
        run_create(config, {"key": KEY, "issues": TWO_ISSUES})[1],
    )["created"]
    assert len(created) == 2
    assert len(gh.issues) == 4


# --- 4b: the labels a draft matches from the request (Issue #2445) ------

def test_each_created_issue_carries_the_labels_its_round_matched(
    config, sessions, recorder, gh, monkeypatch, tmp_path,
):
    """The drafting session classifies each Issue itself; creation writes the
    match in the SAME `gh issue create` that opens the Issue, so a defect
    reaches the claim queue with `bug` already on it."""
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(
        {**issue("Checkout fails after the token expires"),
         "labels": ["bug", "p0"]},
        issue("Add tag filtering"),
    )
    code, out, err = run_round_cli(
        config, {"message": "checkout is broken"}, tmp_path / "session",
    )
    assert code == 0, err
    document = json.loads(out)
    assert [entry.get("labels") for entry in document["issues"]] == [
        ["bug", "p0"], None,
    ]
    code, out, err = run_create(
        config, {"key": KEY, "issues": document["issues"]},
    )
    assert code == 0, err
    urgent, plain = json.loads(out)["created"]
    # The urgent defect carries both; the plain new feature carries neither.
    assert gh.issues[urgent]["labels"] == [
        BUG_LABEL, P0_LABEL, READY_LABEL,
    ]
    assert gh.issues[plain]["labels"] == [READY_LABEL]
    creates = [
        command for command in recorder.issues_commands()
        if command[2] == "create"
    ]
    # The match travels in the ONE create command (gh takes --label
    # repeatedly), never as a separate label write after it.
    assert [
        creates[0][index + 1]
        for index, word in enumerate(creates[0]) if word == "--label"
    ] == [BUG_LABEL, P0_LABEL]
    assert "--label" not in creates[1]


def test_a_label_a_draft_may_not_match_is_refused_before_anything_is_created(
    config, recorder, gh,
):
    """Only `bug` and `p0` are opened to a draft: a name outside the pair
    fails the creation with the engine's own reason and no Issue exists."""
    code, out, err = run_create(config, {"key": KEY, "issues": [
        {**issue("Tag a note"), "labels": ["enhancement"]},
    ]})
    assert code == 1
    assert out == ""
    failure = json.loads(err)
    assert failure["code"] == "invalid_draft"
    assert BUG_LABEL in failure["detail"]
    assert P0_LABEL in failure["detail"]
    assert "enhancement" in failure["detail"]
    assert gh.issues == {}


def test_the_fidelity_pass_keeps_the_label_match_the_drafter_made(
    config, sessions, monkeypatch, tmp_path,
):
    """The pass revises wording only: a label match, or a label it invents,
    never comes back from it (Issue #2445)."""
    draft_fakes.judge_passing(monkeypatch)
    sessions.fidelity.append(json.dumps({"issues": [
        {"title": "Checkout fails after the token expires",
         "body": TWO_ISSUES[0]["body"], "labels": ["enhancement"]},
    ]}))
    sessions.queue_draft({
        **issue("Checkout fails after the token expires"), "labels": ["bug"],
    })
    code, out, err = run_round_cli(
        config, {"message": "checkout is broken"}, tmp_path / "session",
    )
    assert code == 0, err
    assert json.loads(out)["issues"][0]["labels"] == ["bug"]


def test_a_rewrite_keeps_the_label_match_the_drafter_made(
    config, sessions, monkeypatch, tmp_path,
):
    """A body the pre-work check bounced is rewritten once; the label match is
    the drafter's classification, so the rewrite never drops it."""
    draft_fakes.judge_sequence(
        monkeypatch, [(False, ("single_outcome",)), (True, ())],
    )
    sessions.queue_draft({
        **issue("Checkout fails after the token expires"),
        "labels": ["bug", "p0"],
    })
    sessions.queue_draft(issue("Checkout fails after the token expires"))
    code, out, err = run_round_cli(
        config, {"message": "checkout is broken"}, tmp_path / "session",
    )
    assert code == 0, err
    document = json.loads(out)
    assert document["check"] == "passed"
    assert document["issues"][0]["labels"] == ["bug", "p0"]


def test_the_drafting_rules_match_only_bug_and_p0():
    """The prompt states the closed set and the two matches, never a default:
    an unclear request carries no p0 (Issue #2445)."""
    prompt = draft.draft_system_prompt()
    assert draft_prompt.MATCHED_LABELS_RULE in prompt
    for name in ("\"bug\"", "\"p0\""):
        assert name in draft_prompt.MATCHED_LABELS_RULE
    assert "only these" in draft_prompt.MATCHED_LABELS_RULE
    assert "never guess" in draft_prompt.MATCHED_LABELS_RULE
    # The tool the model calls carries the same field, so it reads the rule
    # even when the prompt is compacted.
    assert "labels" in flattened(draft.DRAFT_EXTENSION)


def test_the_fidelity_protocol_carries_the_labels_unchanged(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft({**issue("Tag a note"), "labels": ["bug"]})
    run_round_cli(config, {"message": "notes"}, tmp_path / "session")
    protocol = draft_prompt.FIDELITY_PROTOCOL
    assert '"labels"' in protocol
    assert "unchanged" in protocol


# --- 5: adding detail to an existing Issue -------------------------------

def test_create_with_issue_appends_once_and_queues_the_ticket(
    config, recorder, gh,
):
    gh.add_issue(7, title="Existing", body="## Request\n\nAdd tags.",
                 labels=(NEEDS_DETAIL_LABEL,))
    payload = {"key": KEY, "issue": 7, "issues": [TWO_ISSUES[0]]}
    code, out, err = run_create(config, payload)
    assert code == 0, err
    assert json.loads(out)["created"] == [7]
    body_after_first = gh.issues[7]["body"]
    assert TWO_ISSUES[0]["body"] in body_after_first
    assert gh.issues[7]["labels"] == [READY_LABEL]
    assert json.loads(run_create(config, payload)[1])["created"] == [7]
    assert gh.issues[7]["body"] == body_after_first


def test_create_with_issue_clears_the_stop_in_one_write(config, recorder, gh):
    """Issue #2395 acceptance 1: queueing a re-drafted ticket and clearing
    its stale needs-detail stop is ONE whole-set label write."""
    gh.add_issue(7, title="Existing", body="## Request\n\nAdd tags.",
                 labels=(NEEDS_DETAIL_LABEL,))
    payload = {"key": KEY, "issue": 7, "issues": [TWO_ISSUES[0]]}

    code, out, err = run_create(config, payload)

    assert code == 0, err
    assert gh.issues[7]["labels"] == [READY_LABEL]
    writes = [
        command for command in recorder.commands
        if command[0:4] == ["gh", "api", "--method", "PUT"]
        and command[4].endswith("/issues/7/labels")
    ]
    assert len(writes) == 1


def test_create_with_issue_clears_the_stop_beside_a_stale_stage(
    config, recorder, gh,
):
    """Issue #2395 acceptance 1: a ticket already in flight keeps exactly
    its one stage label; the stale stop label goes in the same write."""
    gh.add_issue(7, title="Existing", body="## Request\n\nAdd tags.",
                 labels=(IN_PROGRESS_LABEL, NEEDS_DETAIL_LABEL))
    payload = {"key": KEY, "issue": 7, "issues": [TWO_ISSUES[0]]}

    code, out, err = run_create(config, payload)

    assert code == 0, err
    assert gh.issues[7]["labels"] == [IN_PROGRESS_LABEL]
    writes = [
        command for command in recorder.commands
        if command[0:4] == ["gh", "api", "--method", "PUT"]
        and command[4].endswith("/issues/7/labels")
    ]
    assert len(writes) == 1


def test_create_with_issue_and_several_issues_builds_the_split(
    config, recorder, gh,
):
    gh.add_issue(9, title="Everything", body="## Request\n\nEverything.",
                 labels=(NEEDS_DETAIL_LABEL,))
    payload = {"key": KEY, "issue": 9, "issues": THREE_ISSUES}
    code, out, err = run_create(config, payload)
    assert code == 0, err
    created = json.loads(out)["created"]
    assert len(created) == 3
    for number in created:
        assert gh.issues[number]["parent"] == 9
        assert READY_LABEL in gh.issues[number]["labels"]
    assert gh.issues[created[2]]["blocked_by"] == [
        {"number": created[1], "state": "OPEN"},
    ]
    assert EPIC_LABEL in gh.issues[9]["labels"]
    assert NEEDS_DETAIL_LABEL not in gh.issues[9]["labels"]
    assert json.loads(run_create(config, payload)[1])["created"] == created
    assert len(gh.issues) == 4


# --- 8: the milestone the repository policy selects ----------------------

def test_created_issues_get_the_policy_milestone(config, recorder, gh):
    gh.add_milestone(3, title="v1.2.3")
    gh.set_repo_config('active_milestone = "v1.2.3"\n')
    run_create(config, {"key": KEY, "issues": TWO_ISSUES})
    assert {entry["milestone"] for entry in gh.issues.values()} == {3}


def test_a_closed_policy_milestone_is_not_attached(config, recorder, gh):
    gh.add_milestone(3, title="v1.2.3", state="closed")
    gh.set_repo_config('active_milestone = "v1.2.3"\n')
    run_create(config, {"key": KEY, "issues": TWO_ISSUES})
    assert {entry["milestone"] for entry in gh.issues.values()} == {None}


# --- 7: interactive ------------------------------------------------------

def numbers(text: str) -> list[str]:
    return re.findall(r"^#(\d+)$", text, re.MULTILINE)


def test_interactive_answers_edits_and_confirms(config, sessions, monkeypatch):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_questions("Which store?")
    sessions.queue_draft(*TWO_ISSUES)
    sessions.queue_draft(*TWO_ISSUES)
    stdin = io.StringIO("sqlite\nmake the tag optional\n\n")
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, request="add tags to notes",
        stdin=stdin, stdout=out, stderr=err,
    )
    assert code == 0, err.getvalue()
    text = out.getvalue()
    assert "Which store?" in text
    assert "1. Tag a note" in text
    assert len(numbers(text)) == 2
    # answer, edit, confirm: the edit reached the drafter as a message.
    assert "make the tag optional" in sessions.calls[2].context


def test_interactive_declining_creates_nothing(config, sessions, monkeypatch,
                                               gh):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, request="add tags", stdin=io.StringIO("n\n"),
        stdout=out, stderr=err,
    )
    assert code == 0
    assert "Nothing was created." in out.getvalue()
    assert gh.issues == {}


def test_interactive_leaves_no_session_behind(config, sessions, monkeypatch):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    before = set(Path(tempfile.gettempdir()).glob("orbi-draft-*"))
    draft_cli.run_draft(
        config, REPO, request="add tags", stdin=io.StringIO("\n"),
        stdout=io.StringIO(), stderr=io.StringIO(),
    )
    after = set(Path(tempfile.gettempdir()).glob("orbi-draft-*"))
    assert after - before == set()
    # The session it ran in no longer exists.
    assert not sessions.calls[0].session_root.exists()


# --- the marker ----------------------------------------------------------

def test_the_marker_fingerprint_tracks_the_created_body():
    body = "## Outcome\n\nx"
    created = draft_marker.with_marker(body, key=KEY, position=2)
    mark = draft_marker.parse_draft_marker(created)
    assert mark is not None
    assert (mark.key, mark.position) == (KEY, 2)
    assert mark.fingerprint == draft_marker.draft_fingerprint(created)
    assert draft_marker.draft_fingerprint(created) == (
        draft_marker.draft_fingerprint(body)
    )
    # The fingerprint is the drafted text BEFORE the marker (Issue #2364):
    # the Attachments section a creation appends below the marker, and the
    # asset addresses a gh upload rewrites inside it, never change it.
    assert draft_marker.draft_fingerprint(
        created + "\n\n## Attachments\n\n![x](./1.png)",
    ) == mark.fingerprint
    edited = draft_marker.with_marker(
        body + "\n\nA person added a line.", key=KEY, position=2,
    )
    assert draft_marker.draft_fingerprint(edited) != mark.fingerprint


# --- 10c: the claim-time skip --------------------------------------------

def _draft_issue(body: str, author: str = "app/orbi-bot") -> dict:
    return {
        "number": 7, "title": "Drafted", "body": body,
        "author": {"login": author},
    }


def test_an_unchanged_draft_is_not_stopped(config, monkeypatch):
    draft_fakes.stub_login(monkeypatch)
    judged = draft_fakes.judge_failing(monkeypatch, "single_outcome")
    body = draft_marker.with_marker(TWO_ISSUES[0]["body"], key=KEY, position=1)
    assert clarify.enforce(_draft_issue(body), config, REPO, RUN_ID) is True
    assert judged == []


def test_an_edited_draft_is_checked(config, monkeypatch):
    draft_fakes.stub_login(monkeypatch)
    judged = draft_fakes.judge_sequence(monkeypatch)
    body = draft_marker.with_marker(TWO_ISSUES[0]["body"], key=KEY, position=1)
    edited = body.replace(
        "A user can tag a note.", "A user can tag a note and share it.",
    )
    assert edited != body
    assert clarify.enforce(_draft_issue(edited), config, REPO, RUN_ID) is True
    assert len(judged) == 1


def test_a_marker_on_another_accounts_issue_is_checked(config, monkeypatch):
    draft_fakes.stub_login(monkeypatch)
    judged = draft_fakes.judge_sequence(monkeypatch)
    body = draft_marker.with_marker(TWO_ISSUES[0]["body"], key=KEY, position=1)
    assert clarify.enforce(
        _draft_issue(body, author="app/someone-else"), config, REPO, RUN_ID,
    ) is True
    assert len(judged) == 1


# --- the invalid-input contract ------------------------------------------

@pytest.mark.parametrize(
    "payload, code, fragment",
    [
        ([1, 2], "invalid_input", "JSON object"),
        ({}, "invalid_input", "message"),
        ({"message": "   "}, "invalid_input", "message"),
    ],
)
def test_a_round_refuses_an_unusable_document(
    config, sessions, tmp_path, payload, code, fragment,
):
    code_value, out, err = run_round_cli(config, payload, tmp_path / "s")
    assert code_value == 1
    assert out == ""
    failure = json.loads(err)
    assert failure["code"] == code
    assert fragment in failure["detail"]


@pytest.mark.parametrize(
    "issues, fragment",
    [
        ([], "no Issues"),
        ("nope", "no Issues"),
        ([{"body": "b"}], "no title"),
        ([{"title": "  ", "body": "b"}], "no title"),
        ([{"title": "a\nb", "body": "b"}], "multi-line"),
        ([{"title": "a", "body": " "}], "no body"),
        ([{"title": "a", "body": "b", "after": 0}], "EARLIER"),
        ([{"title": "a", "body": "b", "after": True}], "EARLIER"),
        ([{"title": "a", "body": "b"}, "junk"], "not an object"),
    ],
)
def test_a_create_payload_is_validated_before_anything_is_written(
    config, recorder, issues, fragment,
):
    code, out, err = run_create(config, {"key": KEY, "issues": issues})
    assert code == 1
    assert out == ""
    failure = json.loads(err)
    assert failure["code"] == "invalid_draft"
    assert fragment in failure["detail"]


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({"issues": TWO_ISSUES}, "key must match"),
        ({"key": "bad key!", "issues": TWO_ISSUES}, "key must match"),
        ({"key": KEY, "issue": 0, "issues": TWO_ISSUES},
         "issue must be an Issue number"),
        ({"key": KEY, "issue": "7", "issues": TWO_ISSUES},
         "issue must be an Issue number"),
    ],
)
def test_a_create_payload_names_its_own_bad_fields(
    config, recorder, payload, fragment,
):
    code, out, err = run_create(config, payload)
    assert code == 1
    failure = json.loads(err)
    assert failure["code"] == "invalid_input"
    assert fragment in failure["detail"]


@pytest.mark.parametrize(
    "answer, fragment",
    [
        (123, "no answer"),
        ({"kind": "draft", "issues": TWO_ISSUES}, "no reply"),
        ({"kind": "questions", "reply": "x", "questions": "a"}, "no questions"),
        ({"kind": "questions", "reply": "x", "questions": []},
         "no questions"),
        ({"kind": "questions", "reply": "x", "questions": [123]},
         "question 1 is not an object"),
        ({"kind": "questions", "reply": "x", "questions": [" "]},
         "question 1: question must be a non-empty string"),
        ({"kind": "questions", "reply": "x", "questions": [{
            "question": "Which store?", "header": 7,
        }]}, "question 1: header must be a non-empty string"),
        ({"kind": "questions", "reply": "x", "questions": [{
            "question": " ", "header": "Store", "options": TWO_OPTIONS,
        }]}, "question 1: question must be a non-empty string"),
        ({"kind": "questions", "reply": "x", "questions": [{
            "question": "Which store?", "header": "Store",
            "options": TWO_OPTIONS[:1],
        }]}, "needs 2 to 4 options"),
        ({"kind": "questions", "reply": "x", "questions": [{
            "question": "Which store?", "header": "Store",
            "options": TWO_OPTIONS * 3,
        }]}, "needs 2 to 4 options"),
        ({"kind": "questions", "reply": "x", "questions": [{
            "question": "Which store?", "header": "Store", "options": "both",
        }]}, "question 1: options must be a list"),
        ({"kind": "questions", "reply": "x", "questions": [{
            "question": "Which store?", "header": "Store",
            "options": ["Local", TWO_OPTIONS[1]],
        }]}, "question 1: option 1 is not an object"),
        ({"kind": "questions", "reply": "x", "questions": [{
            "question": "Which store?", "header": "Store",
            "options": [{"description": "Keeps it local."}, TWO_OPTIONS[1]],
        }]}, "question 1: option 1 label must be a non-empty string"),
        ({"kind": "questions", "reply": "x", "questions": [{
            "question": "Which store?", "header": "Store",
            "options": [{"label": "Local"}, TWO_OPTIONS[1]],
        }]}, "question 1: option 1 description must be a non-empty string"),
        ({"kind": "weird", "reply": "x"}, "unknown answer kind"),
    ],
)
def test_an_unusable_session_answer_is_reported(
    config, sessions, monkeypatch, tmp_path, answer, fragment,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue(answer)
    code, out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )
    assert code == 1
    failure = json.loads(err)
    assert failure["code"] == "no_answer"
    assert fragment in failure["detail"]


def test_a_provider_balance_stop_is_its_own_draft_failure(
    config, sessions, monkeypatch, tmp_path,
):
    """Issue #2278 acceptance: a drafting session stopped because the model
    provider account has no balance fails with its OWN code carrying the plain
    sentence — never `session_failed`, and never the Python exception text
    (which is where the provider's raw `insufficient_balance_error` payload
    lives)."""
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue((None, subprocess.CalledProcessError(
        402, ["pi"], output="", stderr=provider_balance.DETAIL,
    )))

    code, out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )

    assert code == 1
    failure_document = json.loads(err)
    assert failure_document["code"] == provider_balance.DRAFT_CODE
    assert failure_document["code"] != "session_failed"
    assert failure_document["step"] == "run the drafting session"
    assert failure_document["detail"] == provider_balance.DETAIL
    assert "CalledProcessError" not in failure_document["detail"]
    assert "insufficient_balance_error" not in err


def test_a_session_that_ends_after_a_rejection_fails_with_its_reason(
    config, monkeypatch, tmp_path,
):
    """Issue #2303: the tool rejected the model's answer and the session ended
    without writing one (the model never corrected it). The round fails
    `invalid_draft` carrying that last reason, so the person reads WHY the draft
    failed — not a bare `timeout` after waiting."""
    reason = "Issue 1: after must name an EARLIER Issue (1..0)"
    draft_fakes.session_ends_after_a_rejection(monkeypatch, reason)

    code, _out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )

    assert code == 1
    failure = json.loads(err)
    assert failure["code"] == "invalid_draft"
    assert failure["step"] == "run the drafting session"
    assert failure["detail"] == reason


def test_a_new_session_does_not_inherit_an_earlier_rejection(
    config, monkeypatch, tmp_path,
):
    """Issue #2303: the rejection record belongs to ONE session. A round that
    rejects nothing and produces nothing fails `timeout` as before, even when
    the session directory still holds a previous round's rejection."""
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    draft.rejection_path(session_dir / draft.DRAFT_ANSWER_FILE).write_text(
        "Issue 1: after must name an EARLIER Issue (1..0)", encoding="utf-8",
    )

    draft_fakes.session_ends_with_no_answer(monkeypatch)

    code, _out, err = run_round_cli(
        config, {"message": "notes"}, session_dir,
    )

    assert code == 1
    assert json.loads(err)["code"] == "timeout"


def test_a_session_that_ends_cleanly_after_a_rejection_fails_with_it(
    config, monkeypatch, tmp_path,
):
    """Issue #2303: Pi also ends a session NORMALLY after a rejected answer —
    the model stops answering instead of calling the tool again, so no answer
    file appears and no exception is raised. The round must still fail with the
    rejection reason, not with `no_answer`'s "the session wrote no answer"."""
    reason = "Issue 1: after must name an EARLIER Issue (1..0)"
    draft_fakes.session_returns_after_a_rejection(monkeypatch, reason)

    code, _out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )

    assert code == 1
    failure = json.loads(err)
    assert failure["code"] == "invalid_draft"
    assert failure["step"] == "run the drafting session"
    assert failure["detail"] == reason


def test_a_session_that_ends_cleanly_without_an_answer_still_says_so(
    config, monkeypatch, tmp_path,
):
    """A session that ends cleanly, wrote nothing and refused nothing keeps the
    `no_answer` failure: there is no rejection reason to report."""
    draft_fakes.session_returns_with_no_answer(monkeypatch)

    code, _out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )

    assert code == 1
    failure = json.loads(err)
    assert failure["code"] == "no_answer"
    assert "wrote no answer" in failure["detail"]


def test_a_broken_answer_file_is_a_failed_round(tmp_path):
    path = tmp_path / "answer.json"
    with pytest.raises(draft.DraftError) as excinfo:
        draft.read_answer(path)
    assert excinfo.value.code == "no_answer"
    path.write_text("not json", encoding="utf-8")
    with pytest.raises(draft.DraftError):
        draft.read_answer(path)


def test_empty_stdin_fails_fast(config, tmp_path):
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, session_dir=tmp_path / "s",
        stdin=io.StringIO("   \n"), stdout=out, stderr=err,
    )
    assert code == 1
    assert json.loads(err.getvalue())["detail"] == "stdin is empty"


def test_a_conversation_without_text_is_rendered_as_its_role(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    run_round_cli(
        config,
        {
            "message": "notes",
            "conversation": ["junk", {"role": "orbi", "text": "  "}],
        },
        tmp_path / "session",
    )
    assert "- orbi: " not in sessions.calls[0].context


def test_two_issues_failing_the_same_check_report_it_once(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_failing(monkeypatch, "acceptance_condition")
    sessions.queue_draft(*TWO_ISSUES)
    sessions.queue_draft(*TWO_ISSUES)
    code, out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )
    assert code == 0, err
    assert json.loads(out)["check"] == "acceptance_condition"


# --- the real session runners -------------------------------------------

def test_the_drafting_session_is_read_only_and_resumable(
    config, monkeypatch, tmp_path,
):
    calls = draft_fakes.stub_stream_pi(monkeypatch)
    root = tmp_path / "session"
    out_path = root / "answer.json"
    draft.run_draft_session(
        config, REPO, session_root=root, system_prompt="prompt",
        context="context", run_id=RUN_ID, out_path=out_path, resume=True,
    )
    command = calls[0]["command"]
    assert command[0] == "pi"
    assert command[1] == "--tools"
    assert command[2] == draft.DRAFT_TOOLS
    # Pi's --tools REPLACES the whole selection and applies to extension
    # tools too (pi --help), so the two answer tools must be named in the
    # allowlist: without them the session has no tool to answer with and
    # every round fails "no_answer" on the real path.
    assert draft.WRITE_DRAFT_TOOL in command[2].split(",")
    assert draft.ASK_USER_TOOL in command[2].split(",")
    assert "--no-extensions" in command
    assert str(draft.DRAFT_EXTENSION) in command
    assert "--continue" in command
    assert calls[0]["pi_env"][draft.DRAFT_OUT_ENV] == str(out_path)
    # Issue #2303: the extension validates an answer with the ENGINE's own
    # parser, so the session is handed the command to run it — this process's
    # interpreter plus the module, the same way ORBI_DRAFT_OUT is handed over.
    # One JSON argv array, so an interpreter path carrying whitespace (a home
    # directory with a space) needs no splitting in the extension.
    assert calls[0]["pi_env"][draft.DRAFT_VALIDATE_ENV] == json.dumps(
        [sys.executable, "-m", draft.DRAFT_VALIDATE_MODULE]
    )
    assert (root / draft.DRAFT_SESSION_DIR / "system-prompt.md").is_file()
    # A first round does not resume anything.
    draft.run_draft_session(
        config, REPO, session_root=root, system_prompt="prompt",
        context="context", run_id=RUN_ID, out_path=out_path,
    )
    assert "--continue" not in calls[1]["command"]


def test_the_drafting_session_uses_the_configured_agent_dir(
    config, monkeypatch, tmp_path,
):
    calls = draft_fakes.stub_stream_pi(monkeypatch)
    agent = tmp_path / "agent"
    draft_fakes.stub_agent_dir(monkeypatch, agent)
    draft.run_draft_session(
        config, REPO, session_root=tmp_path / "s", system_prompt="p",
        context="c", run_id=RUN_ID, out_path=tmp_path / "a.json",
    )
    assert calls[0]["pi_env"]["PI_CODING_AGENT_DIR"] == str(agent)


def test_the_fidelity_session_is_tool_less(config, monkeypatch, tmp_path):
    calls = draft_fakes.stub_stream_pi(monkeypatch)
    output = draft.run_fidelity_session(
        config, REPO, session_root=tmp_path / "fidelity",
        system_prompt="rules", context="{}", run_id=RUN_ID,
    )
    assert output == ""
    command = calls[0]["command"]
    assert "--no-tools" in command
    assert "--no-extensions" in command
    assert (
        tmp_path / "fidelity" / draft.DRAFT_SESSION_DIR / "system-prompt.md"
    ).is_file()


def test_the_fidelity_session_uses_the_configured_agent_dir(
    config, monkeypatch, tmp_path,
):
    calls = draft_fakes.stub_stream_pi(monkeypatch)
    agent = tmp_path / "agent"
    draft_fakes.stub_agent_dir(monkeypatch, agent)
    draft.run_fidelity_session(
        config, REPO, session_root=tmp_path / "fidelity",
        system_prompt="rules", context="{}", run_id=RUN_ID,
    )
    assert calls[0]["pi_env"]["PI_CODING_AGENT_DIR"] == str(agent)


# --- the fidelity pass never fails the round ----------------------------

@pytest.mark.parametrize(
    "output, warning",
    [
        ("no json at all", "fidelity_pass_empty"),
        ("{broken", "fidelity_pass_empty"),
        ('{"issues": []}', "fidelity_pass_empty"),
        ("{}", "fidelity_pass_empty"),
        ('{"issues": "junk"}', "fidelity_pass_empty"),
        ('{"issues": ["junk"]}', "fidelity_pass_empty"),
    ],
)
def test_an_unusable_fidelity_answer_keeps_the_draft(
    config, sessions, monkeypatch, tmp_path, output, warning,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    sessions.fidelity.append(output)
    code, out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["warning"] == warning
    assert len(answer["issues"]) == 2


def test_a_fidelity_answer_may_be_wrapped_in_text(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    revised = json.dumps({"issues": TWO_ISSUES})
    sessions.fidelity.append(f"Here is the revised draft:\n{revised}\nDone.")
    code, out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert "warning" not in answer
    assert answer["issues"] == TWO_ISSUES


def test_a_missing_fidelity_file_is_only_a_warning(
    tmp_path, recorder, sessions, monkeypatch,
):
    draft_fakes.judge_passing(monkeypatch)
    draft_fakes.stop_repo_view(monkeypatch)
    config = RunnerConfig(
        repo_dir=tmp_path / "checkout", deploy_home=tmp_path / "deploy",
        workspace_root=tmp_path, source_repos=(REPO,),
    )
    sessions.queue_draft(*TWO_ISSUES)
    code, out, err = run_round_cli(
        config, {"message": "notes"}, tmp_path / "session",
    )
    assert code == 0, err
    assert json.loads(out)["warning"].startswith(
        "fidelity_pass_unavailable:",
    )
    assert sessions.fidelity_calls == []


# --- a rewrite that does not answer keeps the judged draft --------------

def test_a_failed_rewrite_session_keeps_the_first_draft(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_failing(monkeypatch, "single_outcome")
    sessions.queue_draft(issue("One big thing"))
    sessions.queue((None, RuntimeError("boom")))
    code, out, err = run_round_cli(
        config, {"message": "everything"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["issues"][0]["title"] == "One big thing"
    assert answer["warning"].startswith("rewrite_failed:")


def test_a_rewrite_that_asks_a_question_keeps_the_first_draft(
    config, sessions, monkeypatch, tmp_path,
):
    draft_fakes.judge_failing(monkeypatch, "single_outcome")
    sessions.queue_draft(issue("One big thing"))
    sessions.queue_questions("Which part first?")
    code, out, err = run_round_cli(
        config, {"message": "everything"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["warning"] == "rewrite_failed: no_draft"
    assert answer["issues"][0]["title"] == "One big thing"


# --- creation refuses what it cannot adopt ------------------------------

def test_a_marker_for_another_key_is_not_adopted(config, recorder, gh):
    body = draft_marker.with_marker(
        TWO_ISSUES[0]["body"], key="other-key", position=1,
    )
    gh.add_issue(50, title="Tag a note", body=body, author="app/orbi-bot")
    created = json.loads(
        run_create(config, {"key": KEY, "issues": TWO_ISSUES})[1],
    )["created"]
    assert 50 not in created
    assert len(created) == 2


# --- the command boundary ------------------------------------------------

def test_creation_failures_are_reported_with_their_step(
    config, sessions, monkeypatch,
):
    from orbi.ticket_command import TicketCommandError

    draft_fakes.stub_create_error(
        monkeypatch, TicketCommandError("create the drafted Issue", "boom"),
    )
    code, out, err = run_create(config, {"key": KEY, "issues": TWO_ISSUES})
    assert code == 1
    failure = json.loads(err)
    assert failure["code"] == "create_failed"
    assert failure["step"] == "create the drafted Issue"


def test_an_unexpected_error_is_reported_not_swallowed(
    config, sessions, monkeypatch,
):
    draft_fakes.stub_create_error(monkeypatch, RuntimeError("boom"))
    code, out, err = run_create(config, {"key": KEY, "issues": TWO_ISSUES})
    assert code == 1
    failure = json.loads(err)
    assert failure["code"] == "draft_failed"
    assert "RuntimeError: boom" in failure["detail"]


# --- a default answer is an assumption, not a question (Issue #2133) ----

DRAFT_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "draft"


def model_answer(name: str) -> dict:
    """One model answer, as the shipped extension hands it to the engine.

    `font-professional.en.json` is the issue author's own real model run.
    `empty-request.zh.json` keeps that run's three questions and carries the
    option shape Issue #2136 requires, written by hand: the pre-#2136 model
    could not emit options, and the tool's typed parameters now enforce the
    shape on the model. The extension adds the `kind` the engine reads, and
    the round document's `check` field is not a tool argument.
    """
    fixture = json.loads((DRAFT_FIXTURES / name).read_text(encoding="utf-8"))
    kind = "draft" if fixture["issues"] else "questions"
    return {
        "kind": kind,
        "reply": fixture["reply"],
        "questions": fixture.get("questions", []),
        "issues": fixture["issues"],
    }


def assumptions_of(body: str) -> list[str]:
    """The bullet lines of the Issue's `Assumptions` section."""
    section = re.search(r"^## Assumptions\n(.*?)(?=^## |\Z)", body,
                        re.MULTILINE | re.DOTALL)
    assert section, f"the Issue body carries no Assumptions section: {body}"
    return [
        line.strip() for line in section.group(1).splitlines()
        if line.strip().startswith("-")
    ]


def test_a_real_answer_with_a_default_choice_drafts_with_assumptions(
    config, sessions, monkeypatch, tmp_path,
):
    """The 2026-11-04 Cloud request ("make the font more professional") is
    drafted without a question: the chosen typeface and its reason land in
    the Issue's Assumptions section."""
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue(model_answer("font-professional.en.json"))
    code, out, err = run_round_cli(
        config, {"message": "Can you make the font more professional"},
        tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["questions"] == []
    assert len(answer["issues"]) == 1
    body = answer["issues"][0]["body"]
    lines = assumptions_of(body)
    assert "Inter" in lines[0]
    assert "recommended" not in body.lower()


def recommended_options(fixture: dict) -> list[dict]:
    """The options a fixture's questions mark as the reasonable default."""
    return [
        option
        for question in fixture["questions"]
        for option in question["options"]
        if option["label"].endswith(draft_prompt.RECOMMENDED_MARK)
    ]


def option_text(option: dict) -> str:
    """The option's own words, without the recommended mark."""
    return option["label"].replace(draft_prompt.RECOMMENDED_MARK, "").strip()


def test_a_real_answer_whose_questions_all_recommend_is_drafted(
    config, sessions, monkeypatch, tmp_path,
):
    """The real empty-request answer asks three questions, each marking a
    recommended option: the engine takes every one of them, so the round
    drafts instead of returning the questions, and each taken option's own
    text reaches the session that writes the draft (Issue #2198)."""
    draft_fakes.judge_passing(monkeypatch)
    fixture = json.loads(
        (DRAFT_FIXTURES / "empty-request.zh.json").read_text(encoding="utf-8"),
    )
    sessions.queue(model_answer("empty-request.zh.json"))
    sessions.queue_draft(issue("Improve the homepage type"))
    code, out, err = run_round_cli(
        config, {"message": "帮我改一下"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["questions"] == []
    assert [entry["title"] for entry in answer["issues"]] == [
        "Improve the homepage type",
    ]
    assert answer["check"] == "passed"
    taken = recommended_options(fixture)
    assert len(taken) == 3
    drafting = sessions.calls[1].context
    for option in taken:
        assert option_text(option) in drafting
        assert option["description"] in drafting
        assert option_text(option) in answer["reply"]


@pytest.mark.parametrize(
    "path", sorted(DRAFT_FIXTURES.glob("*.json")),
    ids=lambda path: path.name,
)
def test_every_draft_fixture_produces_the_same_document(path):
    """Acceptance 2 of Issue #2228: every real drafting fixture reads into
    the SAME draft document through the shared question parser — the
    question, an optional header and the 2-4 options, nothing added."""
    fixture = json.loads(path.read_text(encoding="utf-8"))
    answer = draft_document.parse_answer(model_answer(path.name))
    document = draft_document.DraftRound(
        reply=answer.reply, questions=answer.questions,
    ).as_json()
    assert document["questions"] == fixture.get("questions", [])
    assert document["reply"] == fixture["reply"]


def test_only_a_question_with_no_recommended_option_waits_for_the_person(
    config, sessions, monkeypatch, tmp_path,
):
    """A mixed answer: the engine takes what it can answer itself and returns
    only the question that is the person's, while the round's reply names
    every option taken so the next round reads them as decided
    (Issue #2198)."""
    draft_fakes.judge_passing(monkeypatch)
    waiting = draft_fakes.structured_question("Which store?")
    recommended = {
        "question": "Which font?", "header": "Font",
        "options": [
            {"label": "Inter (Recommended)",
             "description": "A neutral face on every platform."},
            {"label": "The system font",
             "description": "Whatever the reader's machine has."},
        ],
    }
    sessions.queue({
        "kind": "questions", "reply": "Two things are missing.",
        "questions": [waiting, recommended],
    })
    code, out, err = run_round_cli(
        config, {"message": "improve the type"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["issues"] == []
    assert answer["questions"] == [waiting]
    assert "Inter" in answer["reply"]
    assert "A neutral face on every platform." in answer["reply"]
    # Nobody is asked what the engine already answered.
    assert "The system font" not in answer["reply"]
    assert len(sessions.calls) == 1


def test_a_question_with_no_recommended_option_is_returned_unchanged(
    config, sessions, monkeypatch, tmp_path,
):
    """The one case that still asks: no option is a default, so the request
    is the person's to complete (Issue #2198)."""
    draft_fakes.judge_passing(monkeypatch)
    options = [
        {"label": "A local store",
         "description": "Keeps everything in one file."},
        {"label": "A remote store",
         "description": "Reads and writes through a server."},
    ]
    sessions.queue({
        "kind": "questions", "reply": "Two things are missing.",
        "questions": [
            {"question": "Which store?", "header": "Store", "options": options},
            "Which language?",
        ],
    })
    code, out, err = run_round_cli(
        config, {"message": "add tags"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["issues"] == []
    assert answer["questions"] == [
        {"question": "Which store?", "header": "Store", "options": options},
        {"question": "Which language?"},
    ]
    assert len(sessions.calls) == 1


def test_a_session_that_keeps_recommending_fails_fast(
    config, sessions, monkeypatch, tmp_path,
):
    """A session that never stops asking a question it could answer itself
    hits the fixed bound instead of spinning (Issue #95, #2198)."""
    draft_fakes.judge_passing(monkeypatch)
    for _ in range(draft_document.TAKEN_ROUNDS):
        sessions.queue({
            "kind": "questions", "reply": "One thing is missing.",
            "questions": [{
                "question": "Which font?", "header": "Font",
                "options": [
                    {"label": "Inter (Recommended)",
                     "description": "A neutral face on every platform."},
                    {"label": "The system font",
                     "description": "Whatever the reader's machine has."},
                ],
            }],
        })
    code, out, err = run_round_cli(
        config, {"message": "improve the type"}, tmp_path / "session",
    )
    assert code == 1
    failure = json.loads(err)
    assert failure["code"] == "too_many_rounds"
    assert failure["step"] == "run the drafting round"


def test_one_recommendation_rule_and_one_mark_in_the_source():
    """Acceptance 3 of Issue #2228: one function decides which option of a
    question is recommended and one constant holds the mark, so a drafting
    question and a stop question can never read a recommendation
    differently."""
    package = Path(draft.__file__).parent
    sources = sorted(package.glob("*.py"))
    holds_the_mark = [
        source.name for source in sources
        if '"' + question.RECOMMENDED_MARK + '"' in source.read_text(
            encoding="utf-8")
    ]
    deciders = [
        source.name for source in sources
        if "def recommended_option(" in source.read_text(encoding="utf-8")
    ]
    assert holds_the_mark == ["question.py"]
    assert deciders == ["question.py"]
    # Both documents read that one constant, never a copy of the string.
    assert draft_prompt.RECOMMENDED_MARK is question.RECOMMENDED_MARK
    assert draft_document.RECOMMENDED_MARK is question.RECOMMENDED_MARK


def test_the_drafting_rules_teach_the_question_shape():
    """The prompt teaches the engine's own question shape: the question, an
    optional header, optional 2–4 options and a recommended one marked by
    its label suffix. Nothing in it exists for one caller's page
    (Issue #2147). The orbi#2133 "how" (a bare question with no suggested
    answer) is replaced; its "when" stays, with every other disagreement
    recorded under Assumptions."""
    prompt = draft.draft_system_prompt()
    assert question.RECOMMENDED_MARK in prompt
    # The engine reads the marker literally, so the prompt says it is never
    # translated: a Chinese answer that wrote "(推荐)" reached the person
    # instead of being taken (Issue #2198).
    assert "never translated" in prompt
    assert "header" in prompt
    assert "2 to 4 options" in prompt
    assert "answers in their own words" in prompt
    assert "no suggested answer" not in prompt
    assert "Assumptions" in prompt
    for word in ("hosted", "preselect", "the page"):
        assert word not in prompt.lower(), word
    # The marker is data the model writes, never a string the CLI hardcodes.
    cli_source = Path(draft_cli.__file__).read_text(encoding="utf-8")
    assert "recommended" not in cli_source.lower()


# --- one rule in both places: Assumptions only with a decision (Issue #2148) -

# The engine's drafting rules and the write-ai-ready-issue skill state the
# same rule: a decision taken instead of asking is one line under
# Assumptions, and an Issue body with no decision carries no Assumptions
# section.
ASSUMPTIONS_ONLY_WITH_A_DECISION = (
    "An Assumptions section appears only when you took at least one decision"
)


# --- the no-code route in every text the model reads (Issue #2201) ------

# One rule, three places: the engine's drafting rules, the reply tool's own
# description (the model reads it even when the prompt is compacted) and the
# skill. The plainest wording is the assertion, so a reword is a test change.
NO_CODE_ROUTE = "no-repository-change route"
REPLY_ALONE = "a reply alone"
NEAREST_ONLY_FOR_CHANGE = (
    "The nearest-deliverable rule applies only to a request that asks for a "
    "change"
)


def flattened(path: Path) -> str:
    """One text with whitespace and TypeScript string concatenation
    collapsed, so a sentence spanning source lines is still one sentence."""
    text = path.read_text(encoding="utf-8")
    return " ".join(re.sub(r'"\s*\+\s*"', "", text).split())


def test_the_drafting_rules_carry_the_no_code_route():
    prompt = draft.draft_system_prompt()
    for text in (NO_CODE_ROUTE, REPLY_ALONE, NEAREST_ONLY_FOR_CHANGE):
        assert text in prompt, text


def test_the_reply_tool_description_carries_the_no_code_route():
    """The tool the model calls to answer with a reply alone says when, and
    says the nearest-deliverable rule never applies to it."""
    source = flattened(draft.DRAFT_EXTENSION)
    for text in (NO_CODE_ROUTE, REPLY_ALONE, NEAREST_ONLY_FOR_CHANGE):
        assert text in source, text


# --- a request that names no change gets a question of repository tasks ---
# (Issue #2472)

# One rule in both texts the model reads: the drafting prompt and the
# ask_user tool description. The plainest wording is the assertion, so a
# reword is a test change.
NO_CHANGE_ONE_QUESTION = "names no change at all"
NO_CHANGE_REPOSITORY_TASKS = "each a task this repository needs"
NO_CHANGE_NO_DEFAULT = "never mark one as the recommended default"

# Two real model answers in the shape the rule asks for: one repository with
# code, one that has only a README. Each is one question, three tasks, none
# marked as the default.
NO_CHANGE_FIXTURES = (
    "no-change-request.en.json",
    "no-change-request-empty-repo.en.json",
)


@pytest.mark.parametrize("name", NO_CHANGE_FIXTURES)
def test_a_request_that_names_no_change_returns_one_question_of_tasks(
    name, config, sessions, monkeypatch, tmp_path,
):
    """Issue #2472: "21" names no change, so the round returns the one
    question with the 2 to 4 repository tasks it was offered, in order and
    with their descriptions, and no option is taken: the person picks."""
    draft_fakes.judge_passing(monkeypatch)
    fixture = model_answer(name)
    sessions.queue(fixture)
    code, out, err = run_round_cli(
        config, {"message": "21"}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["issues"] == []
    assert [entry["question"] for entry in answer["questions"]] == [
        fixture["questions"][0]["question"],
    ]
    assert answer["questions"] == fixture["questions"]
    options = answer["questions"][0]["options"]
    assert len(options) == 3
    assert [option["label"] for option in options] == [
        option["label"] for option in fixture["questions"][0]["options"]
    ]
    assert [option["description"] for option in options] == [
        option["description"]
        for option in fixture["questions"][0]["options"]
    ]
    # No option is the engine's to take, so the reply names none of them and
    # no draft round ran (no fidelity pass, no pre-work check).
    assert recommended_options(fixture) == []
    assert answer["reply"] == fixture["reply"]
    assert "check" not in answer
    assert sessions.fidelity_calls == []


def test_the_no_change_rule_reaches_the_prompt_and_the_ask_user_tool():
    """The prompt and the tool never disagree (Issue #2472): both say a
    request that names no change gets one question of tasks with no
    recommended option."""
    prompt = draft.draft_system_prompt()
    source = flattened(draft.DRAFT_EXTENSION)
    for text in (
        NO_CHANGE_ONE_QUESTION, NO_CHANGE_REPOSITORY_TASKS,
        NO_CHANGE_NO_DEFAULT,
    ):
        assert text in prompt, text
        assert text in source, text
    assert "README" in prompt
    assert "README" in source


# --- a reference to an attached image is read from the image (Issue #2485) --

# One rule in both texts the model reads: the prompt and the ask_user tool
# description. The image is the reference, repository text never overrides
# it, and a reference matching several sets goes back as one unmarked
# question.
SCREENSHOT_ONSCREEN_WORDS = "words shown on screen or by the kind of control"
SCREENSHOT_BY_VISIBLE_TEXT = "by the visible text and the kind of control"
SCREENSHOT_IMAGE_FIRST = "read those referents from the image first"
SCREENSHOT_IMAGE_OVER_REPOSITORY = "never override what the image shows"
SCREENSHOT_SEVERAL_SETS = (
    "more than one set of elements on the image matches"
)
SCREENSHOT_NO_DEFAULT = "never mark one as the recommended default"


def test_the_screenshot_rule_reaches_the_prompt_and_the_ask_user_tool():
    """Issue #2485: the prompt and the tool both read referents from the
    attached image first, keep the image over the repository, and send a
    reference matching several sets back as one question with no
    recommended option."""
    prompt = draft.draft_system_prompt()
    source = flattened(draft.DRAFT_EXTENSION)
    for text in (
        SCREENSHOT_ONSCREEN_WORDS, SCREENSHOT_BY_VISIBLE_TEXT,
        SCREENSHOT_IMAGE_FIRST, SCREENSHOT_IMAGE_OVER_REPOSITORY,
        SCREENSHOT_SEVERAL_SETS, SCREENSHOT_NO_DEFAULT,
    ):
        assert text in prompt, text
        assert text in source, text


def test_the_drafting_rules_write_assumptions_only_when_a_decision_was_taken():
    """Issue #2148: the prompt no longer asks for an Assumptions section in
    every Issue body, matching the skill's non-empty rule."""
    prompt = draft.draft_system_prompt()
    assert ASSUMPTIONS_ONLY_WITH_A_DECISION in prompt
    assert "Every Issue body carries an Assumptions section" not in prompt


# --- the interactive loop ------------------------------------------------

class Tty(io.StringIO):
    """A stdin that reports itself as a terminal (it echoes its own input)."""

    def isatty(self) -> bool:
        return True


def test_interactive_without_a_request_asks_for_one(config):
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, stdin=io.StringIO(""), stdout=out, stderr=err,
    )
    assert code == 1
    assert "no request was given" in err.getvalue()


def test_interactive_reads_the_request_from_a_terminal(config, sessions,
                                                       monkeypatch):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, stdin=Tty("add tags\nn\n"), stdout=out, stderr=err,
    )
    assert code == 0, err.getvalue()
    assert "What should Orbi build?" in out.getvalue()
    assert "add tags" in sessions.calls[0].context


def test_interactive_stops_when_the_answers_end(config, sessions,
                                                monkeypatch):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_questions("Which store?")
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, request="add tags", stdin=io.StringIO(""),
        stdout=out, stderr=err,
    )
    assert code == 0
    assert "Nothing was created." in out.getvalue()


def test_interactive_stops_when_the_confirmation_ends(config, sessions,
                                                      monkeypatch):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_draft(*TWO_ISSUES)
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, request="add tags", stdin=io.StringIO(""),
        stdout=out, stderr=err,
    )
    assert code == 0
    assert "Nothing was created." in out.getvalue()


def test_interactive_sends_the_typed_answers_to_the_next_round(
    config, sessions, monkeypatch,
):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_questions("Which store?")
    sessions.queue_draft(*TWO_ISSUES)
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, request="add tags",
        stdin=io.StringIO("sqlite, and yes to the rest\nn\n"),
        stdout=out, stderr=err,
    )
    assert code == 0, err.getvalue()
    assert "sqlite, and yes to the rest" in sessions.calls[1].context


def test_interactive_creates_nothing_when_the_answers_are_empty(
    config, sessions, monkeypatch,
):
    """No recommended answers exist to accept with a bare Enter (Issue #2133):
    an empty answer is no answer, so no round is drafted from it."""
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_questions("Which store?")
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, request="add tags", stdin=io.StringIO("\n"),
        stdout=out, stderr=err,
    )
    assert code == 0
    assert "Nothing was created." in out.getvalue()
    assert len(sessions.calls) == 1


def test_interactive_reply_only_round_ends_without_a_create_prompt(
    config, sessions, recorder, monkeypatch,
):
    """Issue #2201: the local flow prints the reply and ends; an answer with
    no Issue never offers to create one."""
    judged = draft_fakes.judge_passing(monkeypatch)
    sessions.queue({"kind": "reply", "reply": REPLY_ONLY})
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, request="only explain what you would fix",
        stdin=io.StringIO(""), stdout=out, stderr=err,
    )
    assert code == 0, err.getvalue()
    text = out.getvalue()
    assert REPLY_ONLY in text
    assert "Press Enter to create" not in text
    assert recorder.issues_commands() == []
    assert judged == []


def test_interactive_shows_the_check_and_the_warning(
    config, sessions, monkeypatch,
):
    draft_fakes.judge_failing(monkeypatch, "single_outcome")
    sessions.queue_draft(*TWO_ISSUES)
    sessions.queue_draft(*TWO_ISSUES)
    sessions.fidelity.append("no json")
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, request="add tags", stdin=io.StringIO("n\n"),
        stdout=out, stderr=err,
    )
    assert code == 0, err.getvalue()
    text = out.getvalue()
    assert "check: single_outcome" in text
    assert "warning: fidelity_pass_empty" in text


def test_interactive_fails_fast_when_the_draft_never_settles(
    config, sessions, monkeypatch,
):
    draft_fakes.judge_passing(monkeypatch)
    for _ in range(draft.MAX_ROUNDS):
        sessions.queue_questions("Which store?")
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, request="add tags",
        stdin=io.StringIO("sqlite\n" * draft.MAX_ROUNDS),
        stdout=out, stderr=err,
    )
    assert code == 1
    assert "too_many_rounds" in err.getvalue()


# --- the claim-time skip needs a readable login -------------------------

def test_an_unreadable_login_still_judges_the_ticket(config, monkeypatch):
    draft_fakes.stub_login_error(monkeypatch)
    judged = draft_fakes.judge_sequence(monkeypatch)
    body = draft_marker.with_marker(TWO_ISSUES[0]["body"], key=KEY, position=1)
    assert clarify.enforce(_draft_issue(body), config, REPO, RUN_ID) is True
    assert len(judged) == 1


def test_an_empty_login_still_judges_the_ticket(config, monkeypatch):
    draft_fakes.stub_login(monkeypatch, "")
    judged = draft_fakes.judge_sequence(monkeypatch)
    body = draft_marker.with_marker(TWO_ISSUES[0]["body"], key=KEY, position=1)
    assert clarify.enforce(_draft_issue(body), config, REPO, RUN_ID) is True
    assert len(judged) == 1


def test_the_marker_needs_text_and_a_marker():
    """No body text and no marker line both mean "not a drafted body"."""
    assert draft_marker.parse_draft_marker(None) is None
    assert draft_marker.parse_draft_marker("## Outcome\n\nx") is None


def test_a_body_quoting_the_phrase_is_not_this_drafts_issue(
    config, recorder, gh,
):
    quoted = ("A note quoting orbi:draft:v1:" + KEY + " as prose."
              "\n\n" + draft_marker.with_marker(
                  TWO_ISSUES[0]["body"], key="other-key", position=1,
              ))
    gh.add_issue(50, title="Tag a note", body=quoted, author="app/orbi-bot")
    created = json.loads(
        run_create(config, {"key": KEY, "issues": TWO_ISSUES})[1],
    )["created"]
    assert 50 not in created
    assert len(created) == 2


def test_interactive_prints_no_empty_reply(config, sessions, monkeypatch):
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue({
        "kind": "questions", "reply": "",
        "questions": [draft_fakes.structured_question("Q?")],
    })
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, request="add tags", stdin=io.StringIO(""),
        stdout=out, stderr=err,
    )
    assert code == 0
    assert out.getvalue().startswith("Q1")


def test_interactive_prints_each_option_under_its_question(
    config, sessions, monkeypatch,
):
    """The person sees the choices, in the order the question gives them,
    under the question they answer in typed text (Issue #2136). No option is
    a default, which is why this question reaches the person at all
    (Issue #2198)."""
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_questions({
        "question": "What should the other person get?",
        "header": "Sharing",
        "options": [
            {"label": "A read-only link",
             "description": "Opens the list, cannot change it."},
            {"label": "An editable link",
             "description": "Lets whoever holds it change the list."},
        ],
    })
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, request="share my notes", stdin=io.StringIO(""),
        stdout=out, stderr=err,
    )
    assert code == 0
    text = out.getvalue()
    assert "Q1 — What should the other person get?" in text
    question_at = text.index("Q1 —")
    first_at = text.index(
        "A read-only link: Opens the list, cannot change it.",
    )
    second_at = text.index(
        "An editable link: Lets whoever holds it change the list.",
    )
    assert question_at < first_at < second_at
    assert "Nothing was created." in text


def test_interactive_takes_a_recommended_option_without_asking(
    config, sessions, monkeypatch,
):
    """The terminal follows the same rule as the round document: a question
    carrying a recommended option is answered by the engine, so the person
    only ever sees the draft (Issue #2198)."""
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue_questions({
        "question": "What should the other person get?",
        "header": "Sharing",
        "options": [
            {"label": "A read-only link (Recommended)",
             "description": "Opens the list, cannot change it."},
            {"label": "An editable link",
             "description": "Lets whoever holds it change the list."},
        ],
    })
    sessions.queue_draft(*TWO_ISSUES)
    out, err = io.StringIO(), io.StringIO()
    code = draft_cli.run_draft(
        config, REPO, request="share my notes", stdin=io.StringIO(""),
        stdout=out, stderr=err,
    )
    assert code == 0, err.getvalue()
    text = out.getvalue()
    assert "Q1 —" not in text
    assert "1. Tag a note" in text
    assert "A read-only link" in sessions.calls[1].context
    assert "Nothing was created." in text


def test_the_cli_handler_dispatches_to_the_command(
    config, capsys, tmp_path,
):
    """The dispatch table entry is the command, and it reports a failure
    through the same document (the CLI boundary, not the library)."""
    import argparse
    from types import SimpleNamespace

    args = SimpleNamespace(
        request=None, session_dir=tmp_path / "s", create=False, repo=None,
        attach=[],
    )
    code = cli_commands.command_draft(
        config, args, argparse.ArgumentParser(),
    )
    assert code == 1
    assert json.loads(capsys.readouterr().err)["code"]

def test_an_issue_without_a_marker_is_checked(config, monkeypatch):
    draft_fakes.stub_login(monkeypatch)
    judged = draft_fakes.judge_sequence(monkeypatch)
    assert clarify.enforce(
        _draft_issue("## Outcome\n\nno marker here"), config, REPO, RUN_ID,
    ) is True
    assert len(judged) == 1


def test_a_claimed_ticket_is_never_requeued_by_the_draft_retry(gh, recorder):
    """Issue #2309: the claim REMOVES the dispatch label, so its absence no
    longer means "not yet dispatched". The retry finishes the body but adds
    no queue label to a ticket that already carries a stage label, while a
    ticket with no stage label is queued exactly as before."""
    gh.add_issue(7, title="Note app", body="", labels=(IN_PROGRESS_LABEL,))
    gh.add_issue(8, title="Other note", body="")
    item = draft.DraftIssue(title="Tag a note", body=OUTCOME)
    for number in (7, 8):
        draft._append_to_issue(
            REPO, target=number, item=item, header="", key=KEY,
            dispatch_label=READY_LABEL,
        )

    claimed, queued = gh.issues[7], gh.issues[8]
    assert OUTCOME in claimed["body"]
    assert claimed["labels"] == [IN_PROGRESS_LABEL]
    assert OUTCOME in queued["body"]
    assert queued["labels"] == [READY_LABEL]


# --- a request that hands the choice to Orbi gets the same question ---
# (Issue #2573)

# The two production requests from the Issue, plus the explicit hand-over in
# the Issue's own words. Each one asks Orbi to choose instead of naming a
# change, so it must end with the #2472 pick-one question.
CHOICE_TO_ORBI_REQUESTS = (
    "Take a look and tell me what else to improve",
    "Not sure what to change, you pick",
    "帮我看看这个项目还能改点啥",
)

CHOICE_PROSE = (
    "I read the footer and the labels. Orbi delivers each of these by "
    "opening a pull request - name the one item you want it to fix first "
    "and I'll turn that into an Issue."
)


def test_the_requests_that_hand_the_choice_to_orbi_are_recognized():
    """Issue #2573: a request that asks Orbi to choose names no change, so
    the engine's backstop recognizes it. An explicit no-code request stays
    on the reply-only route (Issue #2201)."""
    for request in CHOICE_TO_ORBI_REQUESTS:
        assert draft_choice.hands_choice_to_orbi(request), request
    for request in (
        "Suggest improvements for the setup docs",
        "看看有什么可以改进",
    ):
        assert draft_choice.hands_choice_to_orbi(request), request
    for request in (
        "just review it, don't touch the code",
        "only explain what you would fix",
        "review it and tell me what to improve, don't change any code",
        "不要改代码，只解释一下",
        "add tags to notes",
        "",
    ):
        assert not draft_choice.hands_choice_to_orbi(request), request


@pytest.mark.parametrize("message", CHOICE_TO_ORBI_REQUESTS)
def test_a_choice_handover_answered_with_the_question_is_the_round_result(
    message, config, sessions, monkeypatch, tmp_path,
):
    """Issue #2573: when the model follows the rule, the round ends with the
    one question of 2 to 4 repository tasks and no preselected option, and
    the engine asks nothing more."""
    draft_fakes.judge_passing(monkeypatch)
    fixture = model_answer("no-change-request.en.json")
    sessions.queue(fixture)
    code, out, err = run_round_cli(
        config, {"message": message}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["issues"] == []
    assert answer["questions"] == fixture["questions"]
    assert 2 <= len(answer["questions"][0]["options"]) <= 4
    assert recommended_options(fixture) == []
    assert len(sessions.calls) == 1
    assert sessions.fidelity_calls == []


@pytest.mark.parametrize("message", CHOICE_TO_ORBI_REQUESTS)
def test_a_prose_answer_to_a_choice_handover_is_asked_again(
    message, config, sessions, monkeypatch, tmp_path,
):
    """Issue #2573: prose is never the final answer for a request that hands
    the choice to Orbi. The engine asks once more with the #2472 rule, and
    the person sees the question with 2 to 4 tasks and no default."""
    draft_fakes.judge_passing(monkeypatch)
    fixture = model_answer("no-change-request.en.json")
    sessions.queue({"kind": "reply", "reply": CHOICE_PROSE}, fixture)
    code, out, err = run_round_cli(
        config, {"message": message}, tmp_path / "session",
    )
    assert code == 0, err
    answer = json.loads(out)
    assert answer["issues"] == []
    assert answer["questions"] == fixture["questions"]
    assert 2 <= len(answer["questions"][0]["options"]) <= 4
    assert recommended_options(fixture) == []
    assert answer["reply"] != CHOICE_PROSE
    # The second session read the person's request and the explicit
    # pick-one instruction the engine sent instead of the prose.
    assert message in sessions.calls[1].context
    assert "hands the choice to Orbi" in sessions.calls[1].context
    assert sessions.fidelity_calls == []


def test_a_second_prose_answer_to_a_choice_handover_fails_classified(
    config, sessions, monkeypatch, tmp_path,
):
    """Issue #2573: when the model answers with prose again, the round fails
    with the classified error other unusable draft answers use, and the
    prose is never printed as the final answer."""
    draft_fakes.judge_passing(monkeypatch)
    sessions.queue(
        {"kind": "reply", "reply": CHOICE_PROSE},
        {"kind": "reply", "reply": CHOICE_PROSE},
    )
    code, out, err = run_round_cli(
        config, {"message": "Take a look and tell me what else to improve"},
        tmp_path / "session",
    )
    assert code == 1
    failure = json.loads(err)
    assert failure["code"] == "invalid_draft"
    assert failure["step"] == "read the draft"
    assert "prose reply" in failure["detail"]
    assert CHOICE_PROSE not in out


# The rule is stated in every text the model reads: the drafting prompt, the
# ask_user tool (the answer it must give) and the reply tool (the answer it
# must not give).
CHOICE_HANDOVER_RULE = "hands the choice to Orbi"
CHOICE_HANDOVER_EN = "take a look and tell me what else to improve"
CHOICE_HANDOVER_ZH = "帮我看看这个项目还能改点啥"
CHOICE_NO_PROSE_LIST = "never with a reply that lists findings"


def test_the_choice_handover_rule_reaches_the_prompt_and_both_tools():
    """Issue #2573: the prompt and both answer tools say a request that
    hands the choice to Orbi gets the pick-one question, never the prose
    reply that lists findings and asks the person to name one."""
    prompt = draft.draft_system_prompt()
    source = flattened(draft.DRAFT_EXTENSION)
    for text in (
        CHOICE_HANDOVER_RULE, CHOICE_HANDOVER_EN, CHOICE_HANDOVER_ZH,
        CHOICE_NO_PROSE_LIST,
    ):
        assert text in prompt, text
        assert text in source, text
