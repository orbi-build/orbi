"""Cross-source release documentation contract.

Release pages are produced in the filesystem, while their English and
Chinese navigation entries are maintained independently in ``docs.json``.
These tests compare those sources instead of freezing a release snapshot.
"""
import json
import re
import shlex
import sys
from pathlib import Path

import pytest

from conftest import git

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = REPO_ROOT / "docs"
DOCS_CONFIG = DOCS_DIR / "docs.json"
RELEASE_SLUG_PATTERN = re.compile(r"^(release-v(\d+)\.(\d+)\.(\d+))$")
TAG_PATTERN = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")


def docs_files() -> list[Path]:
    return sorted(
        path for path in DOCS_DIR.rglob("*")
        if path.is_file() and path.suffix in (".md", ".mdx")
    )


def release_page_slugs(language_code: str) -> set[str]:
    directory = DOCS_DIR / "zh" if language_code == "zh" else DOCS_DIR
    return {
        match.group(1)
        for path in directory.glob("release-v*.mdx")
        if (match := RELEASE_SLUG_PATTERN.fullmatch(path.stem))
    }


def release_version(slug: str) -> tuple[int, int, int]:
    match = RELEASE_SLUG_PATTERN.fullmatch(slug)
    assert match is not None, f"invalid release slug: {slug!r}"
    return tuple(int(match.group(index)) for index in (2, 3, 4))


def tag_version(tag: str) -> tuple[int, int, int]:
    match = TAG_PATTERN.fullmatch(tag)
    assert match is not None, f"invalid release tag: {tag!r}"
    return tuple(int(match.group(index)) for index in (1, 2, 3))


def release_group_pages(language_code: str) -> list[str]:
    """Return the flattened release group pages for one navigation
    language.

    Issue #1096: the release group nests one collapsed subgroup
    (`Earlier releases`/`历史版本`); its pages are flattened so the
    parity and order checks cover the collapsed entries too.
    """
    assert DOCS_CONFIG.is_file(), f"missing Mintlify config: {DOCS_CONFIG}"
    config = json.loads(DOCS_CONFIG.read_text(encoding="utf-8"))
    navigation = config.get("navigation")
    assert isinstance(navigation, dict) and navigation, (
        "docs.json has no navigation section"
    )
    languages = navigation.get("languages")
    assert isinstance(languages, list) and languages, (
        "docs.json navigation must use the languages array (Mintlify i18n)"
    )
    lang = next(
        (
            entry for entry in languages
            if isinstance(entry, dict)
            and entry.get("language") == language_code
        ),
        None,
    )
    assert lang is not None, f"docs.json has no {language_code!r} language"
    groups = lang.get("groups")
    assert isinstance(groups, list) and groups, (
        f"navigation language {language_code!r} has no groups"
    )
    for group in groups:
        if isinstance(group, dict) and group.get("group") in ("Releases", "发布"):
            pages = group.get("pages")
            assert isinstance(pages, list) and pages, (
                f"release group of {language_code!r} has no pages"
            )
            flat: list[str] = []
            for entry in pages:
                if isinstance(entry, dict):
                    nested = entry.get("pages")
                    assert isinstance(nested, list) and nested, (
                        f"release subgroup of {language_code!r} has no pages"
                    )
                    flat.extend(nested)
                else:
                    flat.append(entry)
            return flat
    raise AssertionError(f"{language_code} navigation has no release group")


def test_release_group_lookup_fails_fast_when_the_release_group_is_missing(
    tmp_path, monkeypatch
):
    module = sys.modules[__name__]
    config = tmp_path / "docs.json"
    config.write_text(
        json.dumps({
            "navigation": {
                "languages": [{
                    "language": "en",
                    "groups": [{"group": "Other", "pages": ["index"]}],
                }]
            }
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "DOCS_CONFIG", config)
    with pytest.raises(AssertionError, match=r"no release group"):
        module.release_group_pages("en")


def test_release_navigation_matches_files_and_is_latest_first():
    en_files = release_page_slugs("en")
    zh_files = release_page_slugs("zh")
    en_pages = release_group_pages("en")
    zh_pages = release_group_pages("zh")

    assert en_files == zh_files, "English and Chinese release files must match"
    assert set(en_pages) == en_files, (
        "English release navigation must exactly match release page files"
    )
    assert {page.removeprefix("zh/") for page in zh_pages} == zh_files, (
        "Chinese release navigation must exactly match release page files"
    )
    assert en_pages == sorted(en_files, key=release_version, reverse=True), (
        "English releases must be navigated in descending semantic version order"
    )
    assert zh_pages == [f"zh/{slug}" for slug in en_pages], (
        "Chinese release navigation must mirror English navigation"
    )


def test_release_navigation_detects_a_page_missing_from_navigation(tmp_path, monkeypatch):
    module = sys.modules[__name__]
    docs = tmp_path / "docs"
    (docs / "zh").mkdir(parents=True)
    (docs / "release-v1.0.0.mdx").write_text("# release\n", encoding="utf-8")
    (docs / "zh" / "release-v1.0.0.mdx").write_text("# 发布\n", encoding="utf-8")
    config = docs / "docs.json"
    config.write_text(json.dumps({
        "navigation": {"languages": [
            {"language": "en", "groups": [{"group": "Releases", "pages": ["index"]}]},
            {"language": "zh", "groups": [{"group": "发布", "pages": ["zh/index"]}]},
        ]}
    }), encoding="utf-8")
    monkeypatch.setattr(module, "DOCS_DIR", docs)
    monkeypatch.setattr(module, "DOCS_CONFIG", config)
    with pytest.raises(AssertionError, match="exactly match"):
        module.test_release_navigation_matches_files_and_is_latest_first()


def test_release_pages_exist_in_both_languages():
    for slug in release_page_slugs("en"):
        assert (DOCS_DIR / f"{slug}.mdx").is_file()
        assert (DOCS_DIR / "zh" / f"{slug}.mdx").is_file()


def test_release_pages_pin_resolvable_tag_objects_and_commits():
    for slug in release_page_slugs("en"):
        version = slug.removeprefix("release-")
        tag_object = git(REPO_ROOT, "rev-parse", f"refs/tags/{version}")
        commit = git(REPO_ROOT, "rev-parse", f"refs/tags/{version}^{{commit}}")
        assert git(REPO_ROOT, "cat-file", "-t", tag_object) == "tag", (
            f"{version} must be an annotated tag"
        )
        assert git(REPO_ROOT, "rev-parse", f"{commit}^{{commit}}") == commit
        for path in (DOCS_DIR / f"{slug}.mdx", DOCS_DIR / "zh" / f"{slug}.mdx"):
            text = path.read_text(encoding="utf-8")
            hashes = SHA_PATTERN.findall(text)
            assert tag_object in hashes, f"{path} must record {version}'s tag object"
            assert commit in hashes, f"{path} must record {version}'s release commit"


def page_frontmatter_title(path: Path) -> str:
    """The frontmatter `title` of a docs page (Issue #1571: the title is
    the page's single rendered H1; the body no longer opens with `# …`)."""
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines and lines[0].strip() == "---", f"{path} needs frontmatter"
    end = lines.index("---", 1)
    titles = [line for line in lines[1:end] if line.startswith("title:")]
    assert len(titles) == 1, f"{path} needs exactly one frontmatter title"
    return titles[0].split(":", 1)[1].strip().strip('"')


def test_only_the_highest_version_pages_carry_latest_markers():
    slugs = release_page_slugs("en")
    latest = max(slugs, key=release_version)
    for slug in slugs:
        en_title = page_frontmatter_title(DOCS_DIR / f"{slug}.mdx")
        zh_title = page_frontmatter_title(DOCS_DIR / "zh" / f"{slug}.mdx")
        is_latest = slug == latest
        assert ("(latest)" in en_title) is is_latest
        assert ("（最新）" in zh_title) is is_latest


# Issue #2154: a release body is copied into the page, and MDX parses
# `<n>` as a JSX tag and `{` as an expression. The generator escapes
# those characters outside code; these helpers re-derive the MDX rule the
# build applies (never the generator's own implementation) from the page.
INLINE_CODE_SPAN = re.compile(r"`[^`\n]*`")
MDX_TAG = re.compile(r"<(/?)([A-Za-z][\w.:-]*)([^<>\n]*?)(/?)>")


def mdx_prose(page: str) -> str:
    """The MDX body of a page: frontmatter, fenced blocks and inline code
    spans removed (MDX parses nothing inside any of them)."""
    lines = page.splitlines()
    assert lines and lines[0] == "---", "the page must open with frontmatter"
    end = lines.index("---", 1) + 1
    kept: list[str] = []
    in_fence = False
    for line in lines[end:]:
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        kept.append(INLINE_CODE_SPAN.sub("", line))
    return "\n".join(kept)


def mdx_hazards(prose: str) -> list[str]:
    """What MDX rejects in `prose`: a bare `{`/`}` expression, and any
    `<…>` that is neither self-closing nor part of a balanced open/close
    pair. Issue #2154 is the second case: a changelog bullet's
    `the caller input (--size <n>)` was copied verbatim and Mintlify
    failed with `Expected a closing tag for `<n>``, so the deployment
    was never updated."""
    hazards: list[str] = []
    open_tags: list[str] = []
    for match in re.finditer(r"<[^<>\n]*>|[{}]", prose):
        token = match.group(0)
        if token in ("{", "}"):
            hazards.append(token)
            continue
        tag = MDX_TAG.fullmatch(token)
        if tag is None:
            hazards.append(token)
            continue
        closing, name, _, self_closing = tag.groups()
        if self_closing:
            continue
        if closing:
            if open_tags and open_tags[-1] == name:
                open_tags.pop()
            else:
                hazards.append(token)
            continue
        open_tags.append(name)
    hazards.extend(f"<{name}> (unclosed)" for name in open_tags)
    return hazards


def test_mdx_hazard_check_detects_the_v0_7_41_failure():
    """Issue #2154: the checker really fails on the shipped defect, so the
    page assertion below is not vacuous. It sees the v0.7.41 bullet's
    `(--size <n>)`, a bare `{x}`, an unmatched closing tag and a
    non-tag `<3>`; it ignores a balanced pair, a self-closing tag, a
    fenced block and an inline code span."""
    page = (
        "---\ntitle: sample\n---\n"
        "\n"
        "- </n> and a <b>closed</b> and a <img />\n"
        "- a bare {x} and <3>\n"
        "- the caller input (--size <n>)\n"
        "```text\n"
        "- a fenced <n> stays code\n"
        "```\n"
        "- `{x}` in code stays code\n"
    )
    assert mdx_hazards(mdx_prose(page)) == [
        "</n>", "{", "}", "<3>", "<n> (unclosed)",
    ]


def test_latest_release_pages_are_mdx_safe():
    """Issue #2154: the release pages must parse as MDX.

    The newest page is the one `tools/release_docs.py` last wrote, so
    this check follows the newest release: a hazard in the next page the
    release workflow commits would break the Mintlify deployment the same
    way v0.7.41 did.
    """
    for language_code, prefix in (("en", ""), ("zh", "zh/")):
        slug = release_group_pages(language_code)[0].removeprefix(prefix)
        page = (DOCS_DIR / f"{slug}.mdx").read_text(encoding="utf-8")
        hazards = mdx_hazards(mdx_prose(page))
        assert not hazards, (
            f"docs/{slug}.mdx does not parse as MDX ({language_code}): "
            f"{hazards} — the release notes must render '<', '{{' and '}}' "
            "as text outside code (Issue #2154)"
        )


# Issue #910: the two pre-generator releases moved their records into
# the GitHub Release bodies and their docs pages are gone. The tags
# stay (a tag is never moved or deleted), so these two are the pinned
# exception to tag/page completeness — and one-way: no page for them
# may come back (the orphan check below still applies to them).
PRE_GENERATOR_TAGS = frozenset({"v0.1.0", "v0.1.1"})


def release_tags(repo_root: Path) -> set[str]:
    """Every released tag visible in the checkout. Requires the tag refs
    (CI provides them with `fetch-tags: true`)."""
    tags = {
        tag for tag in git(repo_root, "tag", "--list", "v*").splitlines() if tag.strip()
    }
    assert tags, (
        "no tags found in the checkout — the release pages cannot be "
        "checked for completeness (CI fetches tags with fetch-tags: true)"
    )
    return tags


def highest_release_tag(repo_root: Path) -> str:
    """The highest released version tag (Issue #1482).

    The page for a release now lands minutes AFTER its tag is pushed by a
    GitHub Actions `release: published` workflow, and other PRs may merge in
    between, so the exemption from tag/page completeness is the highest
    released version — never the tag whose commit happens to be HEAD. Any
    older tag without a page still fails."""
    return max(release_tags(repo_root), key=tag_version)


def test_every_released_tag_has_its_release_page():
    """Tag/page completeness (Issue #910): every released tag must have
    a corresponding docs page and vice versa — the file/nav parity tests
    above cannot see a release whose docs sync never ran, which is how
    a version-sequence gap like the skipped v0.5.1 becomes visible in
    the navigation without any test failing. Requires the tag refs in
    the checkout (CI provides them with `fetch-tags: true`).

    Issue #1482: the page commit now lands minutes after the tag through a
    GitHub Actions workflow, and other PRs may merge in between — only the
    highest released version is exempt while its page has not landed. A tag
    at HEAD that is not the highest is NOT exempt."""
    tags = release_tags(REPO_ROOT)
    expected_slugs = {
        f"release-{tag}" for tag in tags - PRE_GENERATOR_TAGS
    }
    highest = highest_release_tag(REPO_ROOT)
    pending_slugs = {f"release-{highest}"} - {
        f"release-{tag}" for tag in PRE_GENERATOR_TAGS
    }
    for language_code in ("en", "zh"):
        slugs = release_page_slugs(language_code)
        missing_pages = (expected_slugs - pending_slugs) - slugs
        assert not missing_pages, (
            f"released tags without a {language_code} docs page: "
            f"{sorted(missing_pages)}"
        )
        orphan_pages = slugs - expected_slugs
        assert not orphan_pages, (
            f"{language_code} release pages without a released tag "
            f"(the pre-generator records live on the GitHub Releases, "
            f"not in docs/): {sorted(orphan_pages)}"
        )


def _release_repo(tmp_path: Path) -> Path:
    """A throwaway checkout for the tag/page completeness cases (Issue
    #1363): real git refs, a real HEAD, an empty ``docs/``."""
    repo = tmp_path / "repo"
    (repo / "docs" / "zh").mkdir(parents=True)
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "release-test@example.com")
    git(repo, "config", "user.name", "Release Test")
    return repo


def _commit_all(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def test_highest_tag_without_its_page_yet_passes(tmp_path, monkeypatch):
    """Issue #1482: the release page lands minutes after the tag through a
    GitHub Actions workflow and other PRs may merge in between, so the
    highest released version is exempt while its page has not landed — even
    once HEAD has advanced past the tag commit."""
    module = sys.modules[__name__]
    repo = _release_repo(tmp_path)
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    _commit_all(repo, "chore: prepare release v1.0.0")
    git(repo, "tag", "-a", "v1.0.0", "-m", "release v1.0.0")
    (repo / "README.md").write_text("# repo after the tag\n", encoding="utf-8")
    _commit_all(repo, "chore: unrelated merge after the tag")
    monkeypatch.setattr(module, "REPO_ROOT", repo)
    monkeypatch.setattr(module, "DOCS_DIR", repo / "docs")

    module.test_every_released_tag_has_its_release_page()


def test_older_tag_without_its_page_fails(tmp_path, monkeypatch):
    """Issue #1482: only the highest released version is exempt — an older
    released tag whose page never landed must still fail the check."""
    module = sys.modules[__name__]
    repo = _release_repo(tmp_path)
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    _commit_all(repo, "chore: prepare release v0.9.0")
    git(repo, "tag", "-a", "v0.9.0", "-m", "release v0.9.0")
    (repo / "README.md").write_text("# repo v1\n", encoding="utf-8")
    _commit_all(repo, "chore: prepare release v1.0.0")
    git(repo, "tag", "-a", "v1.0.0", "-m", "release v1.0.0")
    monkeypatch.setattr(module, "REPO_ROOT", repo)
    monkeypatch.setattr(module, "DOCS_DIR", repo / "docs")

    with pytest.raises(
        AssertionError,
        match=r"released tags without a en docs page: \['release-v0\.9\.0'\]",
    ):
        module.test_every_released_tag_has_its_release_page()


def test_tag_at_head_that_is_not_the_highest_fails(tmp_path, monkeypatch):
    """Issue #1482: the exemption is the highest released version, NOT the
    tag whose commit is HEAD. A tag at HEAD that is not the highest still
    needs its page."""
    module = sys.modules[__name__]
    repo = _release_repo(tmp_path)
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    _commit_all(repo, "chore: prepare release v1.0.0")
    git(repo, "tag", "-a", "v1.0.0", "-m", "release v1.0.0")
    (repo / "README.md").write_text("# repo again\n", encoding="utf-8")
    _commit_all(repo, "chore: prepare release v0.9.0")
    git(repo, "tag", "-a", "v0.9.0", "-m", "release v0.9.0")
    monkeypatch.setattr(module, "REPO_ROOT", repo)
    monkeypatch.setattr(module, "DOCS_DIR", repo / "docs")

    with pytest.raises(
        AssertionError,
        match=r"released tags without a en docs page: \['release-v0\.9\.0'\]",
    ):
        module.test_every_released_tag_has_its_release_page()


def test_release_pages_carry_no_release_machine_audit_blocks():
    """The docs page is for readers, not the release machine's audit
    trail (Issue #910): no release page carries the `## Scope (verified
    item by item)` or `## Pre-release gates` sections or a `run_id=`
    line — those stay on the GitHub Release. Pins both the generator
    change and the one-time trim of the existing pages."""
    for directory in (DOCS_DIR, DOCS_DIR / "zh"):
        for path in sorted(directory.glob("release-v*.mdx")):
            text = path.read_text(encoding="utf-8")
            assert "Scope (verified item by item)" not in text, path
            assert "Pre-release gates" not in text, path
            assert not re.search(r"^run_id=", text, re.MULTILINE), path


def test_release_pages_have_matching_version_titles():
    for slug in release_page_slugs("en"):
        version = slug.removeprefix("release-")
        en_title = page_frontmatter_title(DOCS_DIR / f"{slug}.mdx")
        zh_title = page_frontmatter_title(DOCS_DIR / "zh" / f"{slug}.mdx")
        assert version in en_title
        assert version in zh_title


def test_docs_files_are_not_release_pages_with_unparseable_names():
    for path in docs_files():
        if path.parent == DOCS_DIR and path.name.startswith("release-"):
            assert RELEASE_SLUG_PATTERN.fullmatch(path.stem), path
        if path.parent == DOCS_DIR / "zh" and path.name.startswith("release-"):
            assert RELEASE_SLUG_PATTERN.fullmatch(path.stem), path


def status_command_outcome(parser, command: str) -> str:
    """Parse a documented `orbi status ...` command through the real CLI
    parser: its resolved command, or the rejection exit code."""
    try:
        return parser.parse_args(shlex.split(command)[1:]).command
    except SystemExit as rejected:
        return f"rejected (exit {rejected.code})"


def test_release_page_status_commands_use_flags_the_cli_accepts():
    """Issue #2720: release pages must not advertise flags the real status
    parser rejects (`orbi status --json --read-only` shipped on v0.7.91)."""
    from orbi.cli_parser import build_parser

    parser = build_parser("test")
    for directory in (DOCS_DIR, DOCS_DIR / "zh"):
        for path in sorted(directory.glob("release-v*.mdx")):
            page = path.read_text(encoding="utf-8")
            # Descriptions often write the command without code spans
            # (docs/release-v0.7.8.mdx:3), so the rejected flag is banned
            # outright, backticked or not.
            assert "--read-only" not in page, (
                f"{path} advertises the rejected --read-only flag"
            )
            for match in re.finditer(r"`(orbi status(?: [^`]*)?)`", page):
                outcome = status_command_outcome(parser, match.group(1))
                assert outcome == "status", (
                    f"{path} advertises an unsupported status command: "
                    f"{match.group(1)!r} ({outcome})"
                )
    assert (
        status_command_outcome(parser, "orbi status --json --read-only")
        == "rejected (exit 2)"
    )
