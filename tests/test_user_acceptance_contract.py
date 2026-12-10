"""Contract tests for Issue #173's user-centered acceptance workflow."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AGENTS = ROOT / "AGENTS.md"
PROMPT = ROOT / "prompts" / "prompt.md"
REVIEW = ROOT / "prompts" / "prompt_review.md"
TEMPLATE = ROOT / ".github" / "ISSUE_TEMPLATE" / "user-outcome.md"
DOCS = (ROOT / "docs" / "contributing.mdx", ROOT / "docs" / "zh" / "contributing.mdx")


REQUIRED_CONTRACT = (
    "User-centered acceptance",
    "User outcome",
    "Preconditions",
    "Acceptance",
    "Evidence",
    "success path",
    "failure path",
    "user sees",
    "repair action",
)


def text(path: Path) -> str:
    assert path.is_file(), f"missing contract file: {path}"
    return path.read_text(encoding="utf-8").lower()


def test_agents_defines_user_centered_acceptance_contract():
    content = text(AGENTS)
    missing = [item for item in REQUIRED_CONTRACT if item.lower() not in content]
    assert not missing, f"AGENTS.md misses user acceptance rules: {missing}"


def test_agents_states_the_confirmation_read_contract_for_writes_that_cannot_repeat():
    """Issue #2658: a ticket for a write that must not happen twice states its
    confirmation-read and retry contract.

    The rule sits right under the section heading so the documented grep
    evidence shows it, and it names the kind of write only — no command,
    file, label or Issue/PR number.
    """
    lines = AGENTS.read_text(encoding="utf-8").splitlines()
    start = lines.index("## User-centered acceptance")
    rule = "\n".join(lines[start : start + 13]).lower()
    for item in (
        "cannot safely be repeated",
        "reads the write back",
        "stays open",
        "failed step",
        "closed silently",
        "retried only after a check",
        "result is unknown",
    ):
        assert item in rule, f"AGENTS.md confirmation-read rule misses {item!r}"
    for forbidden in ("`", "agents.md", "issue #", "pr #"):
        assert forbidden not in rule, f"rule names a specific {forbidden!r}"


def test_prompts_make_implementer_and_reviewer_follow_the_user_journey():
    for path in (PROMPT, REVIEW):
        content = text(path)
        for item in ("user journey", "real user path", "evidence", "failure path"):
            assert item in content, f"{path.name} misses {item!r}"
    assert "define" in text(PROMPT)
    assert "review the same" in text(REVIEW)


def test_the_delivery_prompt_states_the_stop_rule():
    """Issue #2351 acceptance 5: the delivery prompt says when a session may
    stop and what its final response must state then.

    A safe default is taken (recorded as an assumption, delivery continues);
    an unavoidable stop names the blocker and, for a decision, one question
    with options, consequences and a recommendation when there is a basis.
    """
    content = text(PROMPT)
    for item in (
        "safe default",
        "assumption",
        "blocker",
        "one question",
        "consequence",
        "recommendation",
        "missing prerequisite",
    ):
        assert item in content, f"prompt.md misses {item!r}"
    # The one-line rule it replaces is gone.
    assert "stop and explain the blocker" not in content


def test_issue_template_has_the_unified_user_facing_shape():
    content = text(TEMPLATE)
    for heading in ("user outcome", "preconditions", "acceptance", "evidence"):
        assert f"## {heading}" in content
    for item in ("success", "failure", "repair"):
        assert item in content


def test_bilingual_guidance_has_matching_contract_and_impact_examples():
    english, chinese = (text(path) for path in DOCS)
    for content in (english, chinese):
        for item in ("user outcome", "preconditions", "acceptance", "evidence"):
            assert item in content
        for item in ("provider", "concurrency", "setup", "ui", "refactor"):
            assert item in content
        assert "success" in content and "failure" in content
    assert "documentation" in english and "文档" in chinese
    # The same impact categories must be present in both languages; this
    # prevents the translated page from silently weakening the contract.
    for item in ("provider", "concurrency", "setup", "ui", "refactor"):
        assert item in english and item in chinese
