"""The stop question shape and its one hidden block (Issue #2220).

A stop that needs a decision carries ONE machine-readable question: a
superset of the drafting question (`{"question", "header"?, "options"?}`,
docs/public-contracts.mdx), so every question `orbi draft` returns today
stays valid, plus the fields a stop needs (an `id` unique per Issue, a
`kind`, a one-sentence `summary` and, per option, the `action` a person
performs). The block is a separate marker (`orbi:question:v1`) because the
strict `orbi:failure:v1` parser rejects unknown fields; `>` is written as
`\u003e` inside it so no free text can close the HTML comment before its
`-->`.
"""
import json
from pathlib import Path

import pytest

from orbi import acceptance_section, question, review_verdict

FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "question"
    / "review-deadlock-1243.json"
)
DRAFT_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "draft"


def _payload(**overrides) -> dict:
    """The real reviewer answer, with a test's own field overrides."""
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    payload.update(overrides)
    return payload


def _stop(**overrides) -> question.StopQuestion:
    return question.parse_verdict_question(_payload(**overrides))


def _strict(payload: object) -> question.StopQuestion:
    """The stop shape, read with the conservative 'authority' class."""
    return question.parse_stop(payload, question.DECISION_AUTHORITY)


def _stored(question_id: str) -> dict:
    """One Issue comment carrying a stored stop question with this id."""
    payload = _payload()
    payload["question"]["id"] = question_id
    stop = question.parse_verdict_question(payload)
    return {"body": f"a stop\n\n{question.render_block(stop)}"}


def test_the_real_reviewer_answer_parses_into_a_valid_question():
    """Acceptance 1: the captured deepseek-flash answer for
    orbi-website#1243 is a valid stop question."""
    verdict = review_verdict.parse_review_verdict(
        "REVIEW_VERDICT " + json.dumps(_payload()),
    )
    stop = question.parse_verdict_question(verdict)
    assert stop is not None
    assert stop.decision_class == question.DECISION_PICK_BEST
    assert stop.question.id == "q1"
    assert stop.question.kind == question.KIND_CHOICE
    assert stop.question.summary.startswith("The SEO gate and this ticket")
    assert stop.question.text.startswith("Which requirement should give way")
    assert [option.label for option in stop.question.options] == [
        "Scope the SEO gate", "First-party card headlines",
    ]
    chosen = question.recommended_option(stop.question)
    assert chosen is not None
    assert chosen.action == question.ACTION_AMEND_REQUEUE
    assert chosen.description.startswith(
        "The homepage title-keyword gate measures only first-party",
    )
    assert chosen.reason.startswith("Keeps the ticket's verbatim-title")


def test_the_fixture_stays_inside_the_failure_comment_budget():
    """The block is one line of a comment: the real answer must not carry
    a newline into it (the marker regex is single-line by construction)."""
    block = question.render_block(_stop())
    assert block.count("\n") == 0
    assert block.startswith(f"<!-- {question.QUESTION_MARKER} {{")
    assert block.endswith(" -->")


def test_a_pick_best_question_with_a_recommendation_is_the_engines_to_take():
    """Acceptance 1: `pick_best` + `recommended` resumes at once."""
    option = question.takeable_option(_stop())
    assert option is not None
    assert option.label == "Scope the SEO gate"


@pytest.mark.parametrize("decision_class", ["authority"])
def test_an_authority_question_is_never_taken(decision_class):
    """Acceptance 1: the same fixture as `authority` stays a stop."""
    assert question.takeable_option(
        _stop(decision_class=decision_class)) is None


def test_a_question_without_a_recommendation_is_never_taken():
    """The reviewer leaves `recommended` out when the call is close."""
    payload = _payload()
    for option in payload["question"]["options"]:
        option.pop("recommended", None)
        option.pop("reason", None)
    assert question.takeable_option(
        question.parse_verdict_question(payload)) is None


def test_an_option_the_engine_cannot_execute_in_place_is_never_taken():
    """Only `amend_requeue` is done in place; `link`/`close_*` need a
    person acting on GitHub."""
    payload = _payload()
    payload["question"]["options"][0]["action"] = question.ACTION_CLOSE_ALL
    assert question.takeable_option(
        question.parse_verdict_question(payload)) is None


def test_every_draft_question_in_the_fixtures_validates_unchanged():
    """Acceptance 6: every question `orbi draft` returns today validates
    against the shape and keeps every field it carries."""
    fixtures = sorted(DRAFT_FIXTURES.glob("*.json"))
    assert fixtures
    seen = 0
    for path in fixtures:
        document = json.loads(path.read_text(encoding="utf-8"))
        for raw in document.get("questions", ()):
            seen += 1
            parsed = question.parse_question(raw).as_json()
            assert parsed["question"] == raw["question"], path.name
            assert parsed.get("header") == raw.get("header"), path.name
            assert [
                (option["label"], option["description"])
                for option in parsed.get("options", ())
            ] == [
                (option["label"], option["description"])
                for option in raw.get("options", ())
            ], path.name
    assert seen >= 3


def test_a_recommended_label_reads_as_recommended():
    """Acceptance 6: the drafting mark reads as the field."""
    parsed = question.parse_question({
        "question": "Where should it live?",
        "options": [
            {"label": "A local file (Recommended)",
             "description": "One file next to the project."},
            {"label": "A hosted store", "description": "Needs an account."},
        ],
    })
    assert [option.recommended for option in parsed.options] == [True, False]
    explicit = question.parse_question({
        "question": "Where should it live?",
        "options": [
            {"label": "A local file", "description": "One file.",
             "recommended": True, "reason": "No setup."},
            {"label": "A hosted store", "description": "Needs an account."},
        ],
    })
    assert question.recommended_option(explicit).label == "A local file"


def test_a_drafting_question_without_options_reads_as_text():
    assert question.parse_question(
        {"question": "What should it be called?"}).kind == question.KIND_TEXT
    assert question.parse_question({
        "question": "Which one?", "header": "Choice",
        "options": [{"label": "A", "description": "First."},
                    {"label": "B", "description": "Second."}],
    }).kind == question.KIND_CHOICE


def test_a_confirm_question_carries_the_action_and_its_criterion():
    parsed = _strict({
        "id": "q2", "kind": question.KIND_CONFIRM,
        "summary": "The gate needs a decision.",
        "question": "Scope the gate to first-party headings?",
        "action": question.ACTION_AMEND_REQUEUE,
        "criterion": "The homepage gate measures only first-party headings.",
    })
    assert parsed.question.action == question.ACTION_AMEND_REQUEUE
    assert parsed.question.criterion.startswith("The homepage gate")


def test_option_text_containing_the_comment_close_round_trips():
    """Acceptance 7: `-->` inside an option cannot close the block."""
    payload = _payload()
    payload["question"]["options"][0]["description"] = (
        "The card links to the PR --> and never renders the raw title."
    )
    stop = question.parse_verdict_question(payload)
    block = question.render_block(stop)
    # The free text's `>` is escaped, so the marker regex still stops at
    # the block's OWN close and nowhere else.
    assert block.count("-->") == 1
    assert block.endswith(" -->")
    assert "--> and never renders" not in block
    parsed = question.parse_question_block(block)
    assert parsed is not None
    assert parsed.question.options[0].description == (
        "The card links to the PR --> and never renders the raw title."
    )


def test_the_answer_record_round_trips():
    block = question.render_answer("q1", value="Scope the SEO gate")
    assert block.startswith(f"<!-- {question.ANSWER_MARKER} {{")
    answer = question.parse_answer(block)
    assert answer is not None
    assert (answer.question, answer.action, answer.value, answer.by) == (
        "q1", question.ANSWER_ACCEPT, "Scope the SEO gate", "orbi",
    )
    assert answer.reason is None


@pytest.mark.parametrize("answer,expected", [
    ({"q": "q1", "action": question.ANSWER_CANCEL, "value": "drop it",
      "by": "xqliu"},
     ("q1", question.ANSWER_CANCEL, "drop it", "xqliu", None)),
    ({"q": "q2", "action": question.ANSWER_ACCEPT, "value": True,
      "by": "xqliu"},
     ("q2", question.ANSWER_ACCEPT, True, "xqliu", None)),
    ({"q": "q3", "action": question.ANSWER_DECLINE, "value": "no",
      "by": "xqliu", "reason": "the gate stays as it is"},
     ("q3", question.ANSWER_DECLINE, "no", "xqliu",
      "the gate stays as it is")),
])
def test_the_shared_answer_record_reads_every_action_and_value(
        answer, expected):
    """Acceptance 10: one shape shared with the ticket that reads a
    person's answer — `cancel`, a boolean `value` and an optional
    `reason` all parse."""
    parsed = question.parse_answer(
        f"<!-- {question.ANSWER_MARKER} {json.dumps(answer)} -->")
    assert parsed is not None
    assert (parsed.question, parsed.action, parsed.value, parsed.by,
            parsed.reason) == expected


def test_the_engine_writes_a_reason_only_when_it_has_one():
    with_reason = question.parse_answer(question.render_answer(
        "q1", value=False, action=question.ANSWER_CANCEL, by="orbi",
        reason="the call is even",
    ))
    assert (with_reason.value, with_reason.action) == (
        False, question.ANSWER_CANCEL,
    )
    assert with_reason.reason == "the call is even"
    assert "reason" not in question.render_answer("q1", value="x")


@pytest.mark.parametrize("answer", [
    {"q": "q1", "action": "accept", "value": 5, "by": "orbi"},
    {"q": "q1", "action": "accept", "value": "", "by": "orbi"},
    {"q": "q1", "action": "accept", "value": "x", "by": "orbi",
     "reason": "  "},
    {"q": "q1", "action": "accept", "value": "x"},
])
def test_an_unreadable_answer_record_is_refused(answer):
    """The shared shape is closed: a value is a label, free text or a
    boolean, and `reason` is the one optional field."""
    with pytest.raises(question.QuestionError):
        question.parse_answer(
            f"<!-- {question.ANSWER_MARKER} {json.dumps(answer)} -->")


def test_the_question_block_is_read_back_from_a_stop_comment():
    block = question.render_block(_stop())
    body = f"<!-- orbi:run=abcdef12 -->\n\nOrbi failed: still blocked.\n\n{block}"
    parsed = question.parse_question_block(body)
    assert parsed is not None
    assert parsed.question.as_json() == _stop().question.as_json()
    assert parsed.decision_class == question.DECISION_PICK_BEST
    assert question.parse_question_block("no block here") is None


@pytest.mark.parametrize("payload,reason", [
    ({"id": "q1", "kind": "choice", "summary": "s", "question": "q"},
     "a choice with no options"),
    ({"id": "q1", "kind": "choice", "summary": "s", "question": "q",
      "options": [{"label": "only", "description": "d",
                   "action": "amend_requeue"}]},
     "one option"),
    ({"id": "q1", "kind": "choice", "summary": "s", "question": "q",
      "options": [{"label": "a", "description": "d", "action": "explode"},
                  {"label": "b", "description": "d",
                   "action": "amend_requeue"}]},
     "unknown action"),
    ({"id": "q1", "kind": "choice", "summary": "s", "question": "q",
      "options": [{"label": "a", "description": "d", "action": "link"},
                  {"label": "b", "description": "d",
                   "action": "amend_requeue"}]},
     "link without url"),
    ({"id": "q1", "kind": "choice", "summary": "s", "question": "q",
      "options": [
          {"label": "a", "description": "d", "action": "amend_requeue",
           "recommended": True, "reason": "r"},
          {"label": "b", "description": "d", "action": "amend_requeue",
           "recommended": True, "reason": "r"}]},
     "two recommendations"),
    ({"id": "q1", "kind": "telepathy", "summary": "s", "question": "q",
      "action": "amend_requeue", "criterion": "c"}, "unknown kind"),
])
def test_a_malformed_stop_question_is_refused(payload, reason):
    with pytest.raises(question.QuestionError):
        _strict(payload)


@pytest.mark.parametrize("payload", [
    {"question": "Which one?", "options": [{"label": "a", "description": "d",
                                            "action": "explode"},
                                           {"label": "b", "description": "d",
                                            "action": "amend_requeue"}]},
    {"id": "q1", "summary": "s", "question": "q",
     "options": [{"label": "a", "action": "amend_requeue"},
                 {"label": "b", "description": "d",
                  "action": "amend_requeue"}]},
])
def test_a_malformed_verdict_question_drops_the_block_and_logs(payload, caplog):
    """Acceptance 3: a malformed question does not fail the verdict — the
    stop is written without a block and the parse error is logged."""
    with caplog.at_level("WARNING", logger="orbi.bootstrap"):
        stop = question.parse_verdict_question(
            {"verdict": "blocked_on_human_decision", "question": payload,
             "decision_class": "pick_best"},
        )
    assert stop is None
    assert "question" in caplog.text


def test_a_verdict_without_a_question_carries_no_stop_question():
    assert question.parse_verdict_question(
        {"verdict": "blocked_on_human_decision"}) is None


def test_the_block_parser_refuses_an_unknown_field():
    body = ('<!-- orbi:question:v1 {"schema":1,"decision_class":"pick_best",'
            '"question":{},"extra":1} -->')
    with pytest.raises(question.QuestionError):
        question.parse_question_block(body)


def test_the_external_pr_question_is_authority_with_the_three_fixed_options():
    """Acceptance 5: whatever the reviewer wrote, an external-PR stop asks
    the maintainer's question with exactly these three options."""
    stop = question.external_pr_question(
        "https://github.com/orbi-build/orbi/pull/7", question_id="q1",
        language_code="en",
    )
    assert stop.decision_class == question.DECISION_AUTHORITY
    assert [option.action for option in stop.question.options] == [
        question.ACTION_LINK, question.ACTION_CLOSE_EXTERNAL_PR,
        question.ACTION_CLOSE_ALL,
    ]
    assert stop.question.options[0].url == (
        "https://github.com/orbi-build/orbi/pull/7"
    )
    assert not any(option.recommended for option in stop.question.options)
    assert question.takeable_option(stop) is None


def test_the_visible_options_name_every_choice_and_the_recommendation():
    visible = question.render_visible(_stop(), "en")
    assert "Scope the SEO gate" in visible
    assert "First-party card headlines" in visible
    assert "Recommended" in visible
    assert _stop().question.text in visible


def test_next_id_is_one_past_the_highest_id_not_the_comment_count():
    """Acceptance 1: `id` is unique per Issue. A stored `q2` with no `q1`
    must not hand `q2` out again, so the highest id — not the number of
    stop comments — is what the next one follows."""
    assert question.next_id([_stored("q2")]) == "q3"
    assert question.next_id([_stored("q1"), _stored("q3")]) == "q4"
    assert question.next_id([]) == "q1"


def test_next_id_skips_an_unreadable_block_and_an_id_outside_the_series():
    """The allocator never fails the stop that needs the id: a block it
    cannot read carries no id it could reissue, and an id that is not a
    `q<n>` can never collide with the series it writes."""
    corrupt = {"body": "<!-- orbi:question:v1 {not json -->"}
    assert question.next_id([corrupt, _stored("x1")]) == "q1"


def test_a_review_stop_reusing_a_stored_id_gets_a_new_one():
    """Acceptance 2: the reviewer's echoed id is never posted twice."""
    payload = _payload()
    payload["question"]["id"] = "q2"
    stop = question.review_stop(payload, comments=[_stored("q2")])[2]
    assert stop.question.id == "q3"


def test_a_review_stop_needs_no_id_from_the_reviewer():
    """Acceptance 4: the prompt no longer asks the model for an id, so the
    engine assigns the next one itself."""
    payload = _payload()
    payload["question"].pop("id")
    stop = question.review_stop(payload, comments=())[2]
    assert stop.question.id == "q1"


def test_a_review_stop_never_waives_a_failed_ci_check():
    """Issue #2613: the merge gate reads check status, never the Issue body.
    A stop blocked by a failed CI check must not offer an `amend_requeue`
    option that accepts the failure or asks for a repository setting the
    engine cannot perform: the answer is carried out, changes nothing and
    burns a review round. Those options become person actions instead."""
    verdict = {
        "verdict": "blocked_on_human_decision",
        "head": "5699093210c8fe3dc09aa7e42e358e9ea7e0fb29",
        "blockers": 0, "majors": 1, "minors": 0,
        "findings": [{
            "level": "Major", "location": "PR round comments",
            "note": (
                "same failure repeated in 2 consecutive review rounds: "
                "delivery gate: CI check 'dependency-review' failed on "
                "PR #6: check 'dependency-review' is COMPLETED/FAILURE"
            ),
            "fix": "The person must repair the repository setting.",
        }],
        "question": {
            "kind": "choice",
            "summary": "The only blocker is an environmental check failure.",
            "question": "How should the dependency-review check be handled?",
            "options": [
                {"label": "Enable Dependency graph and rerun",
                 "description": "Enable Dependency graph in the repository "
                                "settings and rerun dependency-review on the "
                                "PR head.",
                 "action": "amend_requeue"},
                {"label": "Accept the environmental failure",
                 "description": "dependency-review failing here is "
                                "environmental and not a merge blocker; the "
                                "other required checks passing on the PR head "
                                "is enough to merge.",
                 "action": "amend_requeue", "recommended": True,
                 "reason": "The code change is unrelated to dependencies."},
            ],
        },
        "decision_class": "pick_best",
    }
    stop = question.review_stop(verdict, comments=())[2]
    assert stop is not None
    assert all(
        option.action != question.ACTION_AMEND_REQUEUE
        for option in stop.question.options
    ), [option.as_json() for option in stop.question.options]
    links = [
        option for option in stop.question.options
        if option.action == question.ACTION_LINK
    ]
    assert links and all(option.url for option in links)
    assert any(
        "setting" in option.label.lower() for option in links
    ), [option.label for option in links]
    assert any(
        "workflow" in option.label.lower() for option in links
    ), [option.label for option in links]
    assert question.takeable_option(stop) is None


def _ci_question(*options: dict) -> dict:
    """A blocked review verdict whose question asks about a failed check."""
    return {
        "verdict": "blocked_on_human_decision",
        "head": "5699093210c8fe3dc09aa7e42e358e9ea7e0fb29",
        "blockers": 0, "majors": 1, "minors": 0,
        "findings": [{
            "level": "Major", "location": "PR round comments",
            "note": "the delivery gate cannot turn the check green",
            "fix": "a person changes the repository setting",
        }],
        "question": {
            "kind": "choice",
            "summary": "A CI check on the PR head is failing.",
            "question": "How should the failing check be handled?",
            "options": list(options),
        },
        "decision_class": "pick_best",
    }


def test_a_failed_rollup_check_guards_the_review_question():
    """The rollup is authoritative too: a question that only says "the
    failing check" is still guarded when the current head has one."""
    verdict = _ci_question(
        {"label": "Ignore it", "description":
         "The failing check does not block this merge.",
         "action": "amend_requeue", "recommended": True, "reason": "Green."},
        {"label": "Change the setting", "description":
         "The failing check needs a repository setting change.",
         "action": "amend_requeue"},
    )
    stop = question.review_stop(
        verdict, comments=(),
        checks=[{"name": "dependency-review", "status": "COMPLETED",
                 "conclusion": "FAILURE"}],
    )[2]
    assert stop is not None
    assert all(
        option.action != question.ACTION_AMEND_REQUEUE
        for option in stop.question.options
    ), [option.as_json() for option in stop.question.options]
    assert question.takeable_option(stop) is None


def test_a_repository_setting_amend_option_becomes_a_person_action():
    """Issue #2613: changing a repository setting is a person's action on
    GitHub. The engine cannot enable one, so an amend option that asks for
    it is an acceptance criterion the next round ignores — and the option
    need NOT name the check for that to hold."""
    verdict = _ci_question(
        {"label": "Enable Dependency graph", "description":
         "Enable Dependency graph in the repository settings and rerun the "
         "check.",
         "action": "amend_requeue"},
        {"label": "Scope the gate", "description":
         "The gate measures only first-party headings.",
         "action": "amend_requeue"},
    )
    stop = question.review_stop(
        verdict, comments=(), source_repo="orbi-build/orbi",
        checks=[{"name": "dependency-review", "status": "COMPLETED",
                 "conclusion": "FAILURE"}],
    )[2]
    assert stop is not None
    assert [option.label for option in stop.question.options] == [
        "Scope the gate", "Change the repository setting",
    ]
    assert stop.question.options[1].action == question.ACTION_LINK
    assert stop.question.options[1].url.endswith("/orbi-build/orbi/settings")


def test_a_failed_check_keeps_an_ordinary_amend_option():
    """Only options that accept the failure or repair its repository are
    dropped; a normal acceptance criterion still reaches the person."""
    verdict = _ci_question(
        {"label": "Scope the gate", "description":
         "The gate measures only first-party headings.",
         "action": "amend_requeue"},
        {"label": "Keep the ticket wording", "description":
         "The cards keep their verbatim titles.",
         "action": "amend_requeue"},
    )
    # The failure is supplied by the rollup; the options name neither it nor
    # a failing check, so the question is unchanged.
    checks = [{"name": "seo-gate", "status": "COMPLETED",
               "conclusion": "FAILURE"}]
    stop = question.review_stop(verdict, comments=(), checks=checks)[2]
    assert stop is not None
    assert [option.label for option in stop.question.options] == [
        "Scope the gate", "Keep the ticket wording",
    ]
    assert all(
        option.action == question.ACTION_AMEND_REQUEUE
        for option in stop.question.options
    )


def test_removing_one_ci_option_keeps_the_other_person_action_choice():
    """Three options minus one waiver leave two real choices: the person
    action is only added when fewer than two remain."""
    verdict = _ci_question(
        {"label": "Accept the failure", "description":
         "Accept the failing seo check as environmental.",
         "action": "amend_requeue"},
        {"label": "Scope the gate", "description":
         "The gate measures only first-party headings.",
         "action": "amend_requeue"},
    )
    verdict["question"]["options"].append({
        "label": "Keep the ticket wording", "description":
        "The cards keep their verbatim titles.", "action": "amend_requeue",
    })
    checks = [{"name": "seo", "status": "COMPLETED",
               "conclusion": "FAILURE"}]
    stop = question.review_stop(verdict, comments=(), checks=checks)[2]
    assert stop is not None
    assert [option.label for option in stop.question.options] == [
        "Scope the gate", "Keep the ticket wording",
    ]


def test_the_external_stop_and_a_review_deadlock_get_different_ids():
    """Acceptance 3: whichever stop writes second, the two ids differ."""
    external = question.external_pr_stop(
        number=42, source_repo="orbi-build/orbi",
        pr_url="https://github.com/orbi-build/orbi/pull/7",
        language_code="en", comments=(),
    )
    assert question.parse_question_block(external).question.id == "q1"
    review = question.review_stop(
        _payload(), comments=[{"body": external}])[2]
    assert review.question.id == "q2"


def test_a_stored_block_still_needs_the_id_the_engine_wrote():
    """Only a reviewer's verdict question may arrive without an id: the
    block on the Issue is the engine's own and carries it."""
    payload = _payload()["question"]
    payload.pop("id")
    with pytest.raises(question.QuestionError, match="needs an id"):
        question.parse_stop(payload, question.DECISION_AUTHORITY)


@pytest.mark.parametrize("payload", [
    "not an object",
    {"question": ""},
    {"question": "q", "header": "   "},
    {"question": "q", "options": "two"},
    {"question": "q", "options": ["a", "b"]},
    {"question": "q", "options": [{"description": "d"},
                                  {"label": "b", "description": "d"}]},
    {"question": "q", "options": [{"label": "a"},
                                  {"label": "b", "description": "d"}]},
    {"question": "q", "options": [
        {"label": "a", "description": "d", "recommended": "yes"},
        {"label": "b", "description": "d"}]},
    {"question": "q", "options": [
        {"label": "a", "description": "d", "url": 5},
        {"label": "b", "description": "d"}]},
    {"question": "q", "options": [
        {"label": "a", "description": "d", "reason": 5},
        {"label": "b", "description": "d"}]},
    {"question": "q", "kind": "text", "options": [
        {"label": "a", "description": "d"},
        {"label": "b", "description": "d"}]},
    {"question": "q", "options": [
        {"label": "a", "description": "d"},
        {"label": "b", "description": "d"}], "action": "amend_requeue"},
    {"question": "q", "options": [
        {"label": "a", "description": "d"},
        {"label": "b", "description": "d"}], "criterion": "c"},
    {"question": "q", "kind": "confirm", "action": "link",
     "criterion": "c"},
    {"question": "q", "kind": "confirm", "action": "amend_requeue"},
])
def test_an_unreadable_question_is_refused(payload):
    """The shape is closed: every field it names is validated."""
    with pytest.raises(question.QuestionError):
        question.parse_question(payload)


def test_a_confirm_question_round_trips_with_its_action_and_criterion():
    payload = {
        "id": "q2", "kind": question.KIND_CONFIRM,
        "summary": "The gate needs a decision.",
        "question": "Scope the gate to first-party headings?",
        "action": question.ACTION_AMEND_REQUEUE,
        "criterion": "The homepage gate measures first-party headings.",
    }
    parsed = question.parse_question(payload, strict=True)
    assert parsed.as_json() == payload
    assert parsed.as_json().get("criterion")


def test_a_text_question_round_trips_without_options():
    payload = {"question": "What should it be called?"}
    parsed = question.parse_question(payload)
    assert parsed.kind == question.KIND_TEXT
    assert parsed.text == payload["question"]
    assert parsed.as_json() == {
        "question": payload["question"], "kind": question.KIND_TEXT,
    }


def test_a_stored_block_needs_its_own_schema():
    body = ('<!-- orbi:question:v1 {"schema":2,"decision_class":"pick_best",'
            '"question":{}} -->')
    with pytest.raises(question.QuestionError):
        question.parse_question_block(body)


@pytest.mark.parametrize("decision_class", [None, "telepathy"])
def test_an_unusable_decision_class_reads_as_authority(decision_class, caplog):
    """A missing or unknown class never lets the engine answer itself."""
    with caplog.at_level("WARNING", logger="orbi.bootstrap"):
        stop = question.parse_verdict_question(
            {"question": _payload()["question"],
             "decision_class": decision_class},
        )
    assert stop.decision_class == question.DECISION_AUTHORITY
    assert question.takeable_option(stop) is None


def test_an_unreadable_decision_class_is_logged(caplog):
    with caplog.at_level("WARNING", logger="orbi.bootstrap"):
        question.parse_verdict_question(
            {"question": _payload()["question"], "decision_class": "telepathy"},
        )
    assert "decision_class" in caplog.text


def test_a_non_verdict_carries_no_question():
    assert question.parse_verdict_question(None) is None


@pytest.mark.parametrize("payload,decision_class", [
    ({"id": "q1", "kind": "choice", "summary": "s", "question": "q"},
     "authority"),
    ({"id": "q1", "summary": "s", "question": "q",
      "options": [{"label": "a", "description": "d",
                   "action": "amend_requeue"},
                  {"label": "b", "description": "d",
                   "action": "amend_requeue"}]}, "telepathy"),
])
def test_a_stored_block_without_its_stop_fields_is_refused(
        payload, decision_class):
    with pytest.raises(question.QuestionError):
        question.parse_stop(payload, decision_class)


def test_the_answer_record_refuses_an_unknown_action():
    with pytest.raises(ValueError):
        question.render_answer("q1", value="x", action="maybe")
    body = ('<!-- orbi:answer:v1 {"q":"q1","action":"maybe",'
            '"value":"x","by":"orbi"} -->')
    with pytest.raises(question.QuestionError):
        question.parse_answer(body)
    assert question.parse_answer("no record here") is None


def test_next_id_ignores_a_comment_without_a_body():
    assert question.next_id([{"body": None}, {"body": "no block"}]) == "q1"


def test_the_visible_copy_of_a_confirm_question_states_both_answers():
    stop = _strict({
        "id": "q3", "kind": question.KIND_CONFIRM,
        "summary": "The gate needs a decision.",
        "question": "Scope the gate to first-party headings?",
        "action": question.ACTION_AMEND_REQUEUE,
        "criterion": "The homepage gate measures first-party headings.",
    })
    visible = question.render_visible(stop, "en")
    assert "Scope the gate to first-party headings?" in visible
    assert "The homepage gate measures first-party headings." in visible
    assert question.render_block(stop) in question.render_stop(stop, "en")


def test_a_confirm_with_a_close_action_renders_without_a_criterion():
    stop = _strict({
        "id": "q4", "kind": question.KIND_CONFIRM,
        "summary": "Drop the work?",
        "question": "Close this Issue?",
        "action": question.ACTION_CLOSE_ALL,
    })
    assert "Close this Issue?" in question.render_visible(stop, "en")


def test_a_hand_built_recommendation_without_a_reason_still_renders():
    """The shape requires the reason; a hand-built option proves the
    renderer never prints a placeholder instead of it."""
    stop = question.StopQuestion(question.DECISION_AUTHORITY, question.Question(
        id=None, kind=question.KIND_CHOICE, summary=None, text="Which one?",
        options=(
            question.Option("a", "First.", question.ACTION_AMEND_REQUEUE,
                            recommended=True),
            question.Option("b", "Second.", question.ACTION_AMEND_REQUEUE),
        ),
    ))
    assert "Recommended" in question.render_visible(stop, "en")
    body = question.comment_body(
        stop, stop.question.options[0], issue={"number": 1},
        run_id="abcdef12", language_code="en", status_url=None,
    )
    assert question.parse_answer(body).question == "q1"


def test_the_review_stop_keeps_the_1701_message_and_action():
    payload = _payload()
    message, action, stop = question.review_stop(payload)
    assert message.startswith("review requires human decision: note: ")
    assert action.startswith("The person must choose")
    assert stop is not None

    message, action, stop = question.review_stop({"findings": []})
    assert message == "review requires human decision: "
    assert action == ""
    assert stop is None


def test_stop_reason_prefers_the_summary_and_falls_back():
    stop = _stop()
    assert question.stop_reason(stop, "fallback") == stop.question.summary
    summaryless = question.StopQuestion(
        question.DECISION_AUTHORITY,
        question.Question(id="q1", kind=question.KIND_TEXT, summary=None,
                          text="q"),
    )
    assert question.stop_reason(summaryless, "fallback") == "fallback"
    assert question.stop_reason(None, "fallback") == "fallback"


def test_amended_body_appends_once_and_joins_an_existing_section():
    criterion = "The homepage gate measures first-party headings."
    body = "## Outcome\n\nSomething.\n"
    amended = question.amended_body(body, criterion, "en")
    assert amended.count(criterion) == 1
    assert question.amended_body(amended, criterion, "en") is None

    marker = __import__(
        "orbi.acceptance_section", fromlist=["appended_marker"],
    ).appended_marker()
    sectioned = f"{body}\n\n## Acceptance\n\n- one\n\n{marker}\n"
    joined = question.amended_body(sectioned, criterion, "en")
    assert joined.count(marker) == 1
    assert f"- {criterion}" in joined
    assert question.amended_body(None, criterion, "en").startswith(
        "## Acceptance",
    )


def test_amended_body_replaces_the_criterion_of_the_same_question():
    """Issue #2241: a criterion carries the question that asked for it, so
    answering THAT question again replaces it instead of appending a
    contradictory line, while another question's criterion stays."""
    ticket = "## Outcome\n\nUsers keep notes."
    first = question.amended_body(
        ticket, "A criterion", "en", question_id="q1",
    )
    assert f"- A criterion {acceptance_section.criterion_marker('q1')}" in first
    # The same answer again is no write at all.
    assert question.amended_body(
        first, "A criterion", "en", question_id="q1",
    ) is None

    second = question.amended_body(first, "B criterion", "en", question_id="q1")
    assert "B criterion" in second and "A criterion" not in second
    assert second.count(acceptance_section.appended_marker()) == 1

    # Another question's answer keeps its own line.
    other = question.amended_body(second, "C criterion", "en", question_id="q2")
    assert "- B criterion" in other and "- C criterion" in other

    # No question id: the append-only rule of the criteria proposal path.
    appended = question.amended_body(first, "D criterion", "en")
    assert "- A criterion" in appended and "- D criterion" in appended


@pytest.mark.parametrize("payload", [
    {"id": "q1", "summary": "s", "question": "q",
     "options": [{"label": "a", "description": "d"},
                 {"label": "b", "description": "d",
                  "action": "amend_requeue"}]},
    {"id": "q1", "summary": "s", "question": "q",
     "options": [{"label": "a", "description": "d",
                  "action": "amend_requeue", "recommended": True},
                 {"label": "b", "description": "d",
                  "action": "amend_requeue"}]},
    {"summary": "s", "question": "q"},
    {"id": "q1", "question": "q"},
])
def test_a_stop_question_missing_its_own_fields_is_refused(payload):
    """The strict rules: an action per option, a reason on a
    recommendation, and the id + summary a stop needs."""
    with pytest.raises(question.QuestionError):
        _strict(payload)


def test_a_confirm_question_must_name_what_yes_does():
    with pytest.raises(question.QuestionError):
        question.parse_question(
            {"question": "q", "kind": question.KIND_CONFIRM,
             "criterion": "c"}, strict=True,
        )


@pytest.mark.parametrize("payload", [
    {"question": "q"},
    {"id": "q1", "question": "q"},
])
def test_a_stored_block_missing_its_own_fields_is_refused(payload):
    with pytest.raises(question.QuestionError):
        question.parse_stop(payload, "pick_best")


def test_a_question_the_engine_cannot_execute_stays_with_the_person():
    """Only a choice the engine can act on in place is taken."""
    confirm = question.parse_stop({
        "id": "q5", "kind": question.KIND_CONFIRM,
        "summary": "Decide.",
        "question": "Append the criterion?",
        "action": question.ACTION_AMEND_REQUEUE,
        "criterion": "The gate measures first-party headings.",
    }, question.DECISION_PICK_BEST)
    assert question.takeable_option(confirm) is None
    text = _strict({
        "id": "q6", "summary": "Need a name.", "question": "What name?",
    })
    assert question.takeable_option(text) is None


def test_the_external_stop_reads_the_history_it_is_given():
    """A caller that already holds the comments passes them in."""
    segment = question.external_pr_stop(
        number=42, source_repo="orbi-build/orbi",
        pr_url="https://github.com/orbi-build/orbi/pull/7",
        language_code="en", comments=(),
    )
    assert question.parse_question_block(segment).question.id == "q1"


# --------------- Issue #2567: a plain consequence per option, one details field

PROMPT_REVIEW = (
    Path(__file__).resolve().parent.parent / "prompts" / "prompt_review.md"
)
CONSEQUENCES = (
    "Orbi scopes the gate to first-party headings and restarts the delivery "
    "on this branch; nothing is waiting on you.",
    "Orbi keeps the gate as it is and has the proof cards reworked instead; "
    "nothing is waiting on you.",
)
EVIDENCE = (
    "Rounds 2 and 3 on head d7ca0a77ed86ce0524cf5098cacb306d3f8f1db8 ran "
    "`pytest tests/test_seo.py` and exited 1."
)


def _with_consequences() -> dict:
    """The same reviewer answer, with a plain consequence per option and the
    evidence in its own field (Issue #2567)."""
    payload = _payload()
    for option, consequence in zip(payload["question"]["options"], CONSEQUENCES):
        option["consequence"] = consequence
    payload["question"]["details"] = EVIDENCE
    return payload


def _outside_and_fold(visible: str) -> tuple[str, str]:
    """What the person reads collapsed, and everything outside that block.

    The hidden `orbi:question:v1` line is not something the person reads:
    it carries every field by contract, so it is dropped before the check.
    """
    shown = "\n".join(
        line for line in visible.splitlines()
        if not line.startswith(f"<!-- {question.QUESTION_MARKER} ")
    )
    head, _, rest = shown.partition("<details><summary>")
    fold, _, tail = rest.partition("</details>")
    return head + tail, fold


@pytest.mark.parametrize("language_code,summary", [
    ("en", "Evidence and acceptance criteria"),
    ("zh", "证据与验收标准"),
])
def test_each_option_line_is_its_consequence_and_the_evidence_folds(
        language_code, summary):
    """Acceptance 1: each option's visible line is its consequence, and the
    evidence and the acceptance criteria appear ONLY inside the collapsed
    block — in the message language."""
    stop = question.parse_verdict_question(_with_consequences())
    written = stop.question
    visible = question.render_visible(stop, language_code)
    outside, fold = _outside_and_fold(visible)
    assert f"<details><summary>{summary}</summary>" in visible
    for option in written.options:
        line = next(row for row in outside.splitlines() if option.label in row)
        assert option.consequence in line
        assert option.description not in line
        assert option.description in fold
        assert option.consequence not in fold
    assert EVIDENCE in fold
    assert "d7ca0a77" not in outside and "pytest" not in outside
    assert written.options[0].reason in outside


def test_a_question_without_the_new_fields_renders_exactly_as_today():
    """Acceptance 2: the existing fixture carries neither field, so nothing
    folds and each option line keeps its description."""
    stop = _stop()
    written = stop.question
    assert question.render_visible(stop, "en") == "\n".join((
        f"**Orbi needs one decision:** {written.text}",
        f"- **{written.options[0].label}** — {written.options[0].description}"
        f" *(Recommended: {written.options[0].reason})*",
        f"- **{written.options[1].label}** — {written.options[1].description}",
        "Not right? Reply with another option.",
    ))
    block = question.render_block(stop)
    assert "consequence" not in block and "details" not in block


@pytest.mark.parametrize("field,bad", [
    ("consequence", ""), ("consequence", "   "), ("consequence", 3),
    ("consequence", ["x"]), ("details", ""), ("details", False),
])
def test_an_invalid_consequence_or_details_is_refused(field, bad):
    """Acceptance 3: both fields are optional text, refused exactly as the
    other optional text fields are."""
    payload = _with_consequences()
    if field == "consequence":
        payload["question"]["options"][0][field] = bad
    else:
        payload["question"][field] = bad
    with pytest.raises(question.QuestionError, match=field):
        _strict(payload["question"])


def test_the_two_fields_round_trip_through_the_block():
    """Acceptance: the parser re-emits both fields, so a reader of the block
    (Orbi Cloud included) sees them unchanged."""
    stop = question.parse_verdict_question(_with_consequences())
    block = question.render_block(stop)
    parsed = question.parse_question_block(block)
    assert parsed is not None
    assert parsed.question.details == EVIDENCE
    assert [option.consequence for option in parsed.question.options] == list(
        CONSEQUENCES)
    assert question.render_block(parsed) == block


@pytest.mark.parametrize("evidence,inside", [
    ("head d7ca0a77ed86ce0524cf5098cacb306d3f8f1db8 --> the log continues",
     "d7ca0a77"),
    ("the log ends with </details> and the next line follows",
     "the next line follows"),
    ("a folded log: <details><summary>raw</summary> ran </details> twice",
     "raw"),
    ("a diff line <!-- an old comment --> and its </summary>", "an old comment"),
])
def test_the_evidence_cannot_escape_its_block(evidence, inside):
    """Acceptance 4: a `-->` or a `</details>` inside the evidence still
    closes BOTH blocks exactly once, and no evidence shows outside."""
    payload = _with_consequences()
    payload["question"]["details"] = evidence
    stop = question.parse_verdict_question(payload)
    body = question.render_stop(stop, "en")
    outside, fold = _outside_and_fold(body)
    block_line = next(
        line for line in body.splitlines()
        if line.startswith(f"<!-- {question.QUESTION_MARKER} ")
    )
    assert block_line.count("-->") == 1
    assert body.count("</details>") == 1
    assert question.parse_question_block(block_line).question.details == evidence
    assert inside in evidence
    assert inside not in outside
    assert inside in fold


def test_a_consequence_folds_its_criterion_without_any_evidence():
    """A reviewer may write consequences and skip `details`: the fold then
    carries only the criteria, and the option lines still read plainly."""
    payload = _payload()
    payload["question"]["options"][0]["consequence"] = CONSEQUENCES[0]
    stop = question.parse_verdict_question(payload)
    visible = question.render_visible(stop, "en")
    outside, fold = _outside_and_fold(visible)
    written = stop.question
    assert written.details is None
    assert CONSEQUENCES[0] in outside
    assert written.options[0].description in fold
    assert written.options[0].description not in outside
    # The option WITHOUT a consequence keeps today's line.
    assert written.options[1].description in outside


def test_a_confirm_question_can_carry_evidence_without_options():
    """`details` belongs to the question, so a confirm stop folds it too —
    and has no option criterion to fold with it."""
    stop = _strict({
        "id": "q3", "kind": question.KIND_CONFIRM,
        "summary": "The gate needs a decision.",
        "question": "Scope the gate to first-party headings?",
        "action": question.ACTION_AMEND_REQUEUE,
        "criterion": "The homepage gate measures first-party headings.",
        "details": "Round 2 on head abc1234 exited 1.",
    })
    visible = question.render_visible(stop, "en")
    outside, fold = _outside_and_fold(visible)
    assert "abc1234" in fold and "abc1234" not in outside
    assert "The homepage gate measures first-party headings." in outside


def test_the_review_prompt_asks_for_both_fields_and_plain_option_lines():
    """Acceptance 1 + the prompt contract: the reviewer writes the two
    fields, and keeps SHAs, commands, exit codes and internal step names out
    of everything a person reads as a sentence."""
    text = PROMPT_REVIEW.read_text(encoding="utf-8")
    assert "`consequence`" in text
    assert "`details`" in text
    for phrase in ("SHAs", "commands", "exit codes", "internal step names"):
        assert phrase in text, f"the review prompt misses {phrase!r}"
    verdict_line = next(
        line for line in text.splitlines() if line.startswith("REVIEW_VERDICT ")
    )
    assert '"consequence"' in verdict_line
    assert '"details"' in verdict_line

