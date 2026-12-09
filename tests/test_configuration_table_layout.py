"""The Configuration page's key tables fit a 1440 px desktop (Issue #2638).

Mintlify gives every table cell `min-width: 150px`. A five-column key table is
therefore at least 750px wide, while the Configuration page's content column is
674px at 1440px, so only the first four columns show and the Meaning column is
reachable by scrolling the table sideways only.

Mintlify loads any `.css` file in the docs content directory on every page, so
`docs/custom.css` removes that floor on the two Configuration pages and gives
the space to the Meaning column. This test pins the stylesheet's mechanism; the
rendered page at 1440px is verified with Playwright as the delivery evidence.
"""
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CUSTOM_CSS = REPO_ROOT / "docs" / "custom.css"
CONFIGURATION_PAGES = (
    'html[data-current-path="/configuration"]',
    'html[data-current-path="/zh/configuration"]',
)


def rule_selectors(css: str) -> list[str]:
    """The selectors of the stylesheet's top-level and nested rules."""
    selectors: list[str] = []
    for line in css.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("/*", "*", "@", "}", "{")):
            continue
        if stripped.endswith("{"):
            selectors.append(stripped[:-1].strip())
    return selectors


def test_configuration_table_cells_can_shrink_below_the_theme_floor():
    """The stylesheet exists, both Configuration pages are covered, and the
    fixed 150px cell floor is removed."""
    assert CUSTOM_CSS.is_file(), (
        "docs/custom.css is the stylesheet Mintlify loads automatically"
    )
    css = CUSTOM_CSS.read_text(encoding="utf-8")
    assert "min-width: 0" in css, (
        "the table cells on the Configuration pages must be allowed to shrink"
    )
    for page in CONFIGURATION_PAGES:
        assert page in css, f"docs/custom.css does not cover {page}"


def test_table_rules_are_scoped_to_the_configuration_pages():
    """No table rule leaks to another docs page (the phone sideways scroll stays
    the theme default there)."""
    css = CUSTOM_CSS.read_text(encoding="utf-8")
    table_selectors = [s for s in rule_selectors(css) if "table" in s]
    assert table_selectors, "docs/custom.css carries no table rule"
    for selector in table_selectors:
        assert any(page in selector for page in CONFIGURATION_PAGES), (
            f"table rule is not scoped to the Configuration pages: {selector}"
        )
