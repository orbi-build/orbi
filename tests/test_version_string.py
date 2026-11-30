"""One version-string parser, one accept policy per caller (Issue #2404).

A Milestone title, an installed distribution version, an engine source tag
and a release tag are all version strings, and four places used to decide
what a version string is. `orbi.version_string` parses every one of them
into the same structured parts; each caller then applies its own accept
policy to those parts. These tests pin both halves: the shared parts, and
that no caller's accept/reject decision moved (the Issue's acceptance
criterion 1, including `v1.2.3-rc1` staying out of the release channel).
"""
from pathlib import Path

import pytest

from orbi import engine_source, release_git, runner, runner_source, version_string

SRC_DIR = Path(__file__).resolve().parent.parent / "src" / "orbi"
# Every module that consumes a version string: the milestone title, the
# installed distribution version, the engine source tag, and the release tag
# (claim-time validation plus execution-time preparation).
CALLER_MODULES = (
    "engine_source.py", "release.py", "release_git.py", "runner.py",
    "runner_source.py",
)

# The three shapes the Issue names; every caller reads them as parts.
VERSION_STRINGS = ("v1.0", "v1.2.3", "v1.2.3-rc1")
EXPECTED_PARTS = {
    "v1.0": (("1", "0"), None, None),
    "v1.2.3": (("1", "2", "3"), None, None),
    "v1.2.3-rc1": (("1", "2", "3"), "rc1", None),
}


@pytest.mark.parametrize("module", CALLER_MODULES)
def test_every_version_string_caller_reads_the_one_parser(module):
    """Acceptance: version strings are parsed in exactly one place, so every
    caller reaches `orbi.version_string` instead of matching its own shape."""
    source = (SRC_DIR / module).read_text(encoding="utf-8")
    assert "version_string." in source


@pytest.mark.parametrize("value", VERSION_STRINGS)
def test_every_version_string_parses_into_the_same_structured_parts(value):
    numbers, pre_release, build = EXPECTED_PARTS[value]
    assert version_string.parse(value) == version_string.VersionString(
        prefix="v", numbers=numbers, pre_release=pre_release, build=build,
    )
    assert version_string.parse(value).parts == tuple(int(n) for n in numbers)


def test_the_parser_exposes_prefix_pre_release_and_build_separately():
    assert version_string.parse("1.2.3") == version_string.VersionString(
        prefix="", numbers=("1", "2", "3"), pre_release=None, build=None,
    )
    assert version_string.parse("V1.2.3").prefix == "V"
    assert version_string.parse("v1.2.3+build.7").build == "build.7"
    assert version_string.parse("v1.2.3-rc.1").pre_release == "rc.1"


@pytest.mark.parametrize(
    "value", ["", "v", "nightly", "1.2.3-", "v1..2", "v1.2.3\n"],
)
def test_a_non_version_string_parses_to_none(value):
    assert version_string.parse(value) is None


def test_a_non_string_value_parses_to_none():
    assert version_string.parse(None) is None
    assert version_string.parse(1.2) is None


def test_the_parts_keep_leading_zeros_visible_for_the_release_tag_policy():
    parsed = version_string.parse("v01.03")
    assert (parsed.numbers, parsed.parts, parsed.text) == (
        ("01", "03"), (1, 3), "01.03",
    )
    assert parsed.has_leading_zero
    assert not version_string.parse("v10.3").has_leading_zero


def test_milestone_title_policy_keeps_its_accept_set():
    """`runner` accepts a strict three-part lowercase milestone title."""
    assert runner._parse_version_title("v1.2.3") == (
        version_string.parse("v1.2.3").parts
    )
    assert runner._parse_version_title("v1.0") is None
    assert runner._parse_version_title("v1.2.3-rc1") is None


def test_install_version_policy_keeps_its_accept_set():
    """`runner_source` accepts any number of numeric parts, no suffix."""
    assert runner_source._parse_release_version("v1.2.3") == (
        version_string.parse("v1.2.3").parts
    )
    assert runner_source._parse_release_version("v1.0") == (
        version_string.parse("v1.0").parts
    )
    assert runner_source._parse_release_version("v1.2.3-rc1") is None


def test_engine_source_tag_policy_reports_the_pre_release_and_keeps_three_parts():
    """`engine_source` parses the same parts and only reads the pre-release
    flag; the release channel then excludes it."""
    assert engine_source.parse_semver_tag("v1.2.3") == (
        version_string.parse("v1.2.3").parts, False,
    )
    assert engine_source.parse_semver_tag("v1.2.3-rc1") == (
        version_string.parse("v1.2.3-rc1").parts, True,
    )
    assert engine_source.parse_semver_tag("v1.0") is None
    assert engine_source.is_official_release_tag("v1.2.3")
    assert not engine_source.is_official_release_tag("v1.2.3-rc1")


@pytest.mark.parametrize("tag", ["V1.2.3", "v01.2.3", "v1.2.3.4"])
def test_engine_source_tag_policy_still_refuses_its_other_shapes(tag):
    assert engine_source.parse_semver_tag(tag) is None


def test_release_tag_policy_keeps_its_accept_set():
    """The one release-tag shape `orbi.release` and `orbi.release_git` share."""
    assert version_string.release_tag_version("v1.2.3") == "1.2.3"
    assert version_string.release_tag_version("v1.0") == "1.0"
    assert version_string.release_tag_version("v01.03") == "01.03"
    assert version_string.release_tag_version("v1.2.3-rc1") is None
    assert version_string.release_tag_version("1.2.3") is None
    assert version_string.release_tag_version("v1") is None


def test_prepare_release_version_still_refuses_a_pre_release_tag():
    """The real caller path: the release step refuses a pre-release tag
    before any git write, with the error the maintainer sees."""
    with pytest.raises(ValueError, match="v-prefixed numeric tag"):
        release_git.prepare_release_version(
            Path("/nonexistent"), "v1.2.3-rc1", "main",
        )
