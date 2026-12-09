"""One place per `.github/orbi.toml` key: the Configuration page (Issue #2631).

`release_confirmation` had no Configuration row at all, and ten other
repository keys were described twice — on the Configuration page and in a
separate table on the Workflow page, in different wording. These tests pin the
single source of truth against the engine's own key set (`orbi.repo_config`):
every key a repository file may declare has exactly one marked row on each
Configuration page, `release_confirmation` included, and the Workflow
repository-level section keeps its prose and links the Configuration page
instead of carrying a key table of its own.
"""
from pathlib import Path

import pytest

from orbi import repo_config

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS = {"en": REPO_ROOT / "docs", "zh": REPO_ROOT / "docs" / "zh"}

# The scope marker each language's key row carries. A host-only key is the
# default and needs no marker; a key a repository file may declare gets the
# overridable marker, and the two the host `orbi.toml` never reads get the
# repository-only one.
OVERRIDABLE_MARKER = {"en": "Repository-overridable", "zh": "仓库覆盖"}
REPOSITORY_ONLY_MARKER = {"en": "Repository-only", "zh": "仅仓库"}

# The keys the host `orbi.toml` never reads: `dispatch_label` is written only
# by the repository overlay (`repo_config.resolve_policy` fills the
# `RunnerConfig.dispatch_label` value, `load_config` never does), and
# `release_confirmation` has no host field at all.
REPOSITORY_ONLY_KEYS = ("dispatch_label", "release_confirmation")

# The Workflow heading that owns the repository-level policy prose, and the
# Configuration page each language links to from it.
POLICY_SECTIONS = {
    "en": ("## Repository-level delivery policy", "/configuration"),
    "zh": ("## 仓库级交付策略", "/zh/configuration"),
}


def page_text(language: str, slug: str) -> str:
    path = DOCS[language] / f"{slug}.mdx"
    assert path.is_file(), f"missing docs page: {path}"
    return path.read_text(encoding="utf-8")


def key_rows(text: str, key: str) -> list[str]:
    """The table rows that name `key` in a cell of their own.

    A cell of its own (not a mention inside another key's description) is
    what makes a row "the row for this key".
    """
    rows: list[str] = []
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if f"`{key}`" in cells:
            rows.append(line)
    return rows


@pytest.mark.parametrize("language", ("en", "zh"))
@pytest.mark.parametrize("key", repo_config.POLICY_KEYS)
def test_every_repository_policy_key_has_one_marked_row(language, key):
    """Every key a `.github/orbi.toml` may declare is described once, on the
    Configuration page, and the row says whether the host value can be
    overridden or the key exists only in the repository file."""
    rows = key_rows(page_text(language, "configuration"), key)
    assert len(rows) == 1, (
        f"{language} configuration page must carry exactly one row for "
        f"{key}, found {len(rows)}: {rows}"
    )
    row = rows[0]
    assert "`.github/orbi.toml`" in row, (
        f"{language} row for {key} must name the repository file: {row}"
    )
    markers = (
        OVERRIDABLE_MARKER[language],
        REPOSITORY_ONLY_MARKER[language],
    )
    assert any(marker in row for marker in markers), (
        f"{language} row for {key} must be marked with one of {markers}: {row}"
    )


@pytest.mark.parametrize("language", ("en", "zh"))
def test_release_confirmation_and_dispatch_label_are_marked_repository_only(
    language,
):
    """The two keys the host file never reads are marked as repository-only,
    and the rest of the policy keys are marked as overridable."""
    text = page_text(language, "configuration")
    for key in REPOSITORY_ONLY_KEYS:
        row = key_rows(text, key)[0]
        assert REPOSITORY_ONLY_MARKER[language] in row, (
            f"{language} row for {key} must be marked repository-only: {row}"
        )
        assert OVERRIDABLE_MARKER[language] not in row, (
            f"{language} row for {key} must not claim a host value to "
            f"override: {row}"
        )
    for key in set(repo_config.POLICY_KEYS) - set(REPOSITORY_ONLY_KEYS):
        row = key_rows(text, key)[0]
        assert OVERRIDABLE_MARKER[language] in row, (
            f"{language} row for {key} must be marked repository-overridable: "
            f"{row}"
        )


@pytest.mark.parametrize("language", ("en", "zh"))
def test_workflow_policy_section_links_the_configuration_page(language):
    """The Workflow section explains how the file is read and applied and
    sends the reader to Configuration for the keys themselves — it carries no
    key table of its own any more, and every policy key is still reachable
    there."""
    heading, config_link = POLICY_SECTIONS[language]
    text = page_text(language, "workflow")
    start = text.index(heading)
    next_section = text.find("\n## ", start + len(heading))
    section = text[start:] if next_section == -1 else text[start:next_section]
    assert f"]({config_link}" in section, (
        f"{language} workflow policy section must link {config_link}: "
        f"{section[:400]}"
    )
    tables = [line for line in section.splitlines() if line.startswith("|")]
    assert not tables, (
        f"{language} workflow policy section must not carry a key table: "
        f"{tables}"
    )
    for key in repo_config.POLICY_KEYS:
        assert f"| `{key}` |" not in section, (
            f"{language} workflow policy section still documents {key} in a "
            f"table row"
        )
