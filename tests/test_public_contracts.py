"""The public interface inventory and the two contract specifications (Issue #1655).

Article 2 of the Constitution keeps the principle (a consumer may rely
only on officially documented public contracts) and points at the docs
page; the authoritative inventory and the exact status/progress formats
live in `docs/public-contracts.mdx`, linked from both READMEs. These
tests pin the moved CLI row against the real argparse registrations (the
drift guard moved here with the row) and pin the status observation and
progress summary contracts, including the worked examples, so the
dependent runtime tickets (#1656/#1657) have an executable reference.
"""
import re

from orbi import cli

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PUBLIC_CONTRACTS = REPO_ROOT / "docs" / "public-contracts.mdx"
ZH_PUBLIC_CONTRACTS = REPO_ROOT / "docs" / "zh" / "public-contracts.mdx"
README = REPO_ROOT / "README.md"
ZH_README = REPO_ROOT / "README.zh-CN.md"
CONFIGURATION = REPO_ROOT / "docs" / "configuration.mdx"
ZH_CONFIGURATION = REPO_ROOT / "docs" / "zh" / "configuration.mdx"

# The five worked examples the acceptance criteria require.
WORKED_EXAMPLES = (
    "Concurrent Issues",
    "Retained session",
    "New run without a summary",
    "Unsupported or corrupt report",
    "Terminal or manual state wins",
)


def public_contracts_text() -> str:
    assert PUBLIC_CONTRACTS.is_file(), f"missing docs page: {PUBLIC_CONTRACTS}"
    return PUBLIC_CONTRACTS.read_text(encoding="utf-8")


def _cli_row(text: str) -> str:
    row = next(
        (line for line in text.splitlines() if line.startswith("| CLI |")),
        None,
    )
    assert row is not None, (
        "docs/public-contracts.mdx lost the public CLI inventory row"
    )
    return row


def _documented_commands(text: str) -> set[str]:
    """Subcommand names documented in the public contracts CLI row."""
    found = re.findall(r"`orbi(?:\s+([a-z-]+))?`", _cli_row(text))
    assert "" in found, f"the CLI row lost the bare-tick `orbi` entry: {_cli_row(text)}"
    return set(found)


def _registered_subcommands(capsys) -> set[str]:
    """Subcommands argparse actually registers, from a real `--help` call."""
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--help"])
    assert excinfo.value.code == 0
    usage = capsys.readouterr().out
    choices = re.search(r"\{([^}]*)\}", usage)
    assert choices, f"no subcommand choices in --help usage: {usage}"
    return set(choices.group(1).split(","))


def test_public_contracts_cli_row_matches_registered_subcommands(capsys):
    """The moved inventory must still name exactly the subcommands the
    real `orbi --help` offers (the drift guard that used to read
    CONSTITUTION.md Article 2)."""
    documented = _documented_commands(public_contracts_text())
    documented.discard("")  # the bare tick is the no-subcommand entry
    assert documented == _registered_subcommands(capsys)


def test_public_contracts_is_the_linked_inventory_entry_point():
    """Both READMEs link the authoritative page, one language each."""
    assert "docs/public-contracts.mdx" in README.read_text(encoding="utf-8"), (
        "the English README must link docs/public-contracts.mdx"
    )
    assert "docs/zh/public-contracts.mdx" in ZH_README.read_text(encoding="utf-8"), (
        "the Chinese README must link docs/zh/public-contracts.mdx"
    )


def test_public_contracts_page_distinguishes_invariants_from_specifications():
    """The page states the three responsibilities: invariants in the
    Constitution, interface specifications here, private implementation
    unsupported."""
    text = public_contracts_text()
    assert "architectural invariants" in text
    assert "interface specification" in text
    assert "private implementation" in text
    assert "not a constitutional amendment" in text


def _inventory_row(text: str, name: str) -> str:
    row = next(
        (line for line in text.splitlines() if line.startswith(f"| {name} |")),
        None,
    )
    assert row is not None, f"docs page lost the {name} inventory row"
    return row


def test_suggestions_row_documents_both_session_directories():
    """Issue #2058: an `orbi suggest` run starts TWO Pi sessions, and a
    caller accounting the run's model usage may rely only on what this
    page documents — so the Suggestions row names both session
    directories, in English and Chinese."""
    for path in (PUBLIC_CONTRACTS, ZH_PUBLIC_CONTRACTS):
        row = _inventory_row(path.read_text(encoding="utf-8"), "Suggestions")
        for session_dir in (
            "<deploy_home>/.orbi/suggest/<run_id>/.pi-session/",
            "<deploy_home>/.orbi/suggest/<run_id>/.understanding"
            "/.pi-session/",
        ):
            assert session_dir in row, (
                f"{path} Suggestions row misses {session_dir}: {row}"
            )


def test_suggestions_row_documents_size_as_a_caller_input():
    """Issue #2139: `--size <n>` is a caller input and `size` reaches the
    Suggestions document only when it was requested — both language
    inventories say so."""
    for path in (PUBLIC_CONTRACTS, ZH_PUBLIC_CONTRACTS):
        row = _inventory_row(path.read_text(encoding="utf-8"), "Suggestions")
        assert "`--size <n>`" in row, (
            f"{path} Suggestions row misses the --size option: {row}"
        )
        assert '"size"' in row, f"{path} Suggestions row misses size: {row}"
        assert "only when" in row or "仅当" in row, (
            f"{path} Suggestions row misses the conditional wording: {row}"
        )


def test_telegram_chat_id_links_the_page_that_documents_it():
    """Issue #2099: the Config row's Telegram field was not a link at all,
    and the row's surrounding link points at Getting started, which
    documents no Telegram field in either language (grep for "telegram" on
    both getting-started pages returns nothing). The field is documented on
    the Configuration page, so each language's field name links there and
    the target really carries the field."""
    cases = (
        (PUBLIC_CONTRACTS, "Config", "/configuration", CONFIGURATION),
        (
            ZH_PUBLIC_CONTRACTS,
            "配置",
            "/zh/configuration",
            ZH_CONFIGURATION,
        ),
    )
    for path, row_name, href, target in cases:
        row = _inventory_row(path.read_text(encoding="utf-8"), row_name)
        assert f"[`telegram_chat_id`]({href})" in row, (
            f"{path} must link telegram_chat_id to {href}: {row}"
        )
        target_text = target.read_text(encoding="utf-8")
        assert "`telegram_chat_id`" in target_text, (
            f"{target} must document telegram_chat_id (the link target)"
        )


def test_the_config_row_points_the_field_reference_at_configuration():
    """Issue #2110: the Config row sent the reader to Getting started for
    the `orbi.toml` field reference, but neither getting-started page
    documents a single field (the field table lives on Configuration). The
    row's field reference links Configuration in each language, no link in
    the row points at Getting started, and the target really holds the
    field table."""
    cases = (
        (
            PUBLIC_CONTRACTS,
            "Config",
            "documented in [Configuration](/configuration)",
            CONFIGURATION,
        ),
        (
            ZH_PUBLIC_CONTRACTS,
            "配置",
            "[配置](/zh/configuration) 中记录的",
            ZH_CONFIGURATION,
        ),
    )
    for path, row_name, reference, target in cases:
        row = _inventory_row(path.read_text(encoding="utf-8"), row_name)
        assert reference in row, (
            f"{path} must point the orbi.toml field reference at "
            f"Configuration ({reference!r}): {row}"
        )
        assert "getting-started" not in row, (
            f"{path} {row_name} row must not send the field reference to "
            f"Getting started: {row}"
        )
        target_text = target.read_text(encoding="utf-8")
        assert "| Key | Type | Default | Allowed values | Meaning |" in target_text, (
            f"{target} must carry the orbi.toml field table (the link target)"
        )


def test_status_contract_documents_scope_attribution_and_cycles():
    """Scope (--follow vs --repo/--issue), attribution (the full worktree
    naming convention, session/activity records) and the two read cycles
    (0.5 s local, 15 s GitHub) are specified."""
    text = public_contracts_text()
    for marker in (
        "`--follow`",
        "`--repo OWNER/REPO`",
        "`--issue N`",
        "observation key",
        ".worktrees/orbi-acme-shop-issue-42-86b57234",
        "86b57234",
        "mtime",
        "0.5-second",
        "15 seconds",
        "no arbitrary 1/50/200 total limit",
        "Ctrl-C",
        "exits nonzero",
        "`RUNNER_RUNTIME_EXCLUDES`",
    ):
        assert marker in text, f"status contract misses: {marker!r}"


def test_progress_contract_documents_block_activity_and_selection():
    """The progress block (marker + versioned payload), the required
    keys with their null rules, the activity kinds and the report
    selection classifications are specified."""
    text = public_contracts_text()
    for marker in (
        "orbi:progress:v1",
        "`step`",
        "`reported_at`",
        "`activity`",
        "UTC ISO-8601",
        "`read`, `edit`, `command` or `analysis`",
        '"activity": null',
        "`missing`",
        "`unsupported`",
        "`invalid`",
        "`available`",
        "best effort",
    ):
        assert marker in text, f"progress contract misses: {marker!r}"


def test_progress_contract_worked_examples_cover_the_required_scenes():
    """The acceptance requires worked examples for concurrent Issues, a
    retained session, a new run without a summary, an unsupported/corrupt
    report, and terminal/manual precedence."""
    text = public_contracts_text()
    for heading in WORKED_EXAMPLES:
        assert f"### {heading}" in text, (
            f"missing worked example: {heading!r}"
        )


def test_chinese_page_mirrors_the_contract_and_structure():
    """The ZH mirror carries the same headings, fenced-code languages and
    language-neutral machine facts as the English page (the i18n structure
    test covers `##` and fences; `###` is checked here because the worked
    examples are the translation-completeness risk)."""
    assert ZH_PUBLIC_CONTRACTS.is_file(), (
        f"missing Chinese docs page: {ZH_PUBLIC_CONTRACTS}"
    )
    english = public_contracts_text()
    chinese = ZH_PUBLIC_CONTRACTS.read_text(encoding="utf-8")
    assert len(re.findall(r"^### ", english, re.MULTILINE)) == len(
        re.findall(r"^### ", chinese, re.MULTILINE)
    ), "EN/ZH public-contracts `###` heading counts must match"
    for marker in (
        "orbi:progress:v1",
        "`--repo OWNER/REPO`",
        "`--issue N`",
        ".worktrees/orbi-acme-shop-issue-42-86b57234",
        "0.5",
        "15",
    ):
        assert marker in chinese, f"Chinese page misses: {marker!r}"


# --- Issue #1926: the clarification proposal and the command receipts ------

# The proposal surface is a public contract: the markers, the line grammar,
# the authoritative comment and the existing receipt markers are documented
# so a consumer reads them from machine metadata, never from prose.
PROPOSAL_CONTRACT_MARKERS = (
    "<!-- orbi:suggestion:v1 kind=split -->",
    "<!-- orbi:suggestion:v1 kind=criteria -->",
    "<!-- /orbi/suggestion -->",
    "   Acceptance: ",
    "（等第 N 条）",
    "验收：",
    "Editing this comment changes the proposal",
    "1-based number of the FIRST invalid line",
    "<!-- orbi:acceptance:v1 -->",
    "never edit time",
    "the same trust rule the stop marker itself uses",
)

RECEIPT_CONTRACT_MARKERS = (
    "orbi-<name>-command",
    "orbi-<name>-command-rejected",
    "orbi-<name>-command-failed step=<step>",
    "comment=<key>",
    "stable machine id",
    "never by parsing a translated sentence",
)


def test_the_clarification_proposal_contract_is_documented():
    text = public_contracts_text()
    for marker in PROPOSAL_CONTRACT_MARKERS:
        assert marker in text, f"proposal contract misses: {marker!r}"


def test_the_changed_answer_contract_is_documented():
    """Issue #2241: the attribution a criterion carries is public, so a
    consumer reads which question an amendment answers from the marker."""
    assert "orbi:criterion:v1" in public_contracts_text()
    assert "orbi:criterion:v1" in ZH_PUBLIC_CONTRACTS.read_text(
        encoding="utf-8",
    )


def test_the_no_change_request_question_is_documented():
    """Issue #2472: a request that names no change gets one question of
    repository tasks with no recommended option, so the engine returns the
    question instead of starting a change nobody asked for."""
    text = public_contracts_text()
    for marker in (
        "names no change at all",
        "exactly one question",
        "tasks that repository needs",
        "no option is marked",
        "build a first version",
        "README",
    ):
        assert marker in text, f"no-change question contract misses: {marker!r}"


def test_the_choice_handover_question_is_documented():
    """Issue #2573: a request that hands the choice to Orbi gets the same
    pick-one question as a request that names no change, and prose is never
    its final answer."""
    text = public_contracts_text()
    for marker in (
        "hands the choice to Orbi",
        "take a look and tell me what else to improve",
        "not sure what to change, you pick",
        "帮我看看这个项目还能改点啥",
        "asked once more",
        "`invalid_draft`",
    ):
        assert marker in text, f"choice-handover contract misses: {marker!r}"
    assert "把选择交给 Orbi" in ZH_PUBLIC_CONTRACTS.read_text(encoding="utf-8")


def test_the_screenshot_reference_rule_is_documented():
    """Issue #2485: referents on an attached image are read from the image
    first, repository text never overrides it, and more than one matching
    set goes back as one question with no recommended option."""
    text = public_contracts_text()
    for marker in (
        "reads those referents from the image first",
        "never override what the image shows",
        "more than one set of elements on the image matches",
        "exactly one question with 2 to 4 options",
        "each option naming one candidate set",
        "never marks one as the recommended default",
    ):
        assert marker in text, f"screenshot rule contract misses: {marker!r}"
    chinese = ZH_PUBLIC_CONTRACTS.read_text(encoding="utf-8")
    for marker in (
        "先从图片读出所指的对象",
        "绝不覆盖图片所示",
        "有多组元素与同一所指匹配",
        "只问一个问题",
        "给出 2 到 4 个选项",
        "让问题回到对方手上",
        "不把任何一个标为推荐默认值",
    ):
        assert marker in chinese, f"screenshot rule contract misses: {marker!r}"
    for path in (PUBLIC_CONTRACTS, ZH_PUBLIC_CONTRACTS):
        assert "ask_user" not in path.read_text(encoding="utf-8"), (
            f"{path} must describe the question in plain words, never name "
            "the engine's ask_user tool (Issue #2485)"
        )


def test_the_command_receipt_contract_is_documented():
    text = public_contracts_text()
    for marker in RECEIPT_CONTRACT_MARKERS:
        assert marker in text, f"receipt contract misses: {marker!r}"


def test_every_documented_invalid_proposal_example_has_a_line_number():
    """Acceptance 3/4: the invalid examples the page lists are exactly the
    ones the parser returns a line number for."""
    from tests.test_clarify import INVALID_SECTION_EXAMPLES

    text = public_contracts_text()
    for name, body, expected_line in INVALID_SECTION_EXAMPLES:
        assert f"{name}:" in text, f"undocumented invalid example: {name}"
        from orbi import clarify

        assert clarify.parse_suggestion(body) == expected_line, name


def test_the_chinese_page_mirrors_the_proposal_and_receipt_contract():
    chinese = ZH_PUBLIC_CONTRACTS.read_text(encoding="utf-8")
    for marker in (
        "## 澄清提案与命令回执",
        "orbi:suggestion:v1",
        "kind=split",
        "kind=criteria",
        "验收：",
        "（等第 N 条）",
        "orbi-<name>-command",
        "comment=<key>",
    ):
        assert marker in chinese, f"Chinese page misses: {marker!r}"
