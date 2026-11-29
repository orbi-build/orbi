"""Contract tests for the Claude plugin (Issue #1389).

The plugin at ``integrations/claude-plugin/`` is Markdown and JSON only, plus
the repository ``LICENSE`` and the one non-Markdown asset the claude.com
directory reads at its default path, ``.claude-plugin/icon.svg`` (Issue
#1399): no hooks, no MCP server, no scripts and no package installs. It leans
on the user's own ``gh`` CLI. These tests pin the shape the claude.com plugin
directory, the Agent Plugins 1.0 root manifest (Issue #1404), the Cursor
marketplace manifest (Issue #1437) and the repository's contract require,
and they carry twenty-five counter-proofs (six for the claude.com and Agent
Plugins manifests: a fixture copy with ``hooks/``, one without
``homepage``, one missing the ``author.url`` ref, one with
``skills/x/logo.svg``, one with a ``logo`` key in the root manifest, and
one reading the config from the working tree; nine for the Cursor
marketplace manifest: one without ``skills/``, one with a version mismatch,
one without the ``cursor-marketplace`` ref, one without the top-level
``logo`` that cursor.directory reads, one with a top-level ``.svg`` logo,
one without the top-level
``homepage``, one without the top-level ``author.url``, one without the
top-level ``description``, and one with mismatched top-level
``keywords``; five for the write-ai-ready-issue skill (Issues #1816,
#1819, #2433): one whose added-constraint rule is deleted, one whose
``SKILL.md`` loses the relative-change rule, one whose ``SKILL.md``
loses the evidence requirement for a line citation, and two whose
heading-language rule (Issue #2433) is removed, one from the fidelity pass
and one from ``SKILL.md``; and five for the Claude Code marketplace
manifest (Issue #2449): one without ``owner``, one whose marketplace name
is not ``orbi``, one whose entry source lacks the leading ``./``, one whose
source has no plugin manifest, and one that repeats the plugin version in
the entry) so a future change
cannot silently turn the assertions into no-ops.

The checks are pure file reads: no ``orbi`` import, no network, no ``gh``.
"""
import hashlib
import json
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = REPO_ROOT / "integrations" / "claude-plugin"
MANIFEST_REL = Path(".claude-plugin") / "plugin.json"
# Agent Plugins 1.0 root manifest (Issue #1404): the same folder loads in
# GitHub Copilot, Cursor and Codex, which read this file at the plugin root.
AGENT_MANIFEST_REL = Path("plugin.json")
AGENT_PLUGIN_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
AGENT_PLUGIN_HOMEPAGE = "https://orbi.build/?ref=agent-plugins"
# Agent Plugins 1.0 schema is closed (additionalProperties: false).
AGENT_PLUGIN_ALLOWED_KEYS = {
    "$schema",
    "name",
    "version",
    "description",
    "author",
    "homepage",
    "repository",
    "license",
    "keywords",
    "extensions",
}
# Agent Plugins 1.0 name rule: no `--`, no `..`, starts and ends alphanumeric.
AGENT_PLUGIN_NAME_RE = re.compile(
    r"^(?!.*(?:--|\.\.))[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$"
)

# claude.com plugin name rule: lowercase alphanumeric and hyphens, 1-64
# chars, must start and end alphanumeric.
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$")
HOMEPAGE = "https://orbi.build/?ref=plugin-listing"
AUTHOR_URL = "https://orbi.build/?ref=plugin-listing"
ALLOWED_REF_TOKENS = {
    "plugin-listing",
    "plugin-readme",
    "plugin-skill",
    "agent-plugins",
}
FORBIDDEN_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini", "__MACOSX"}
FORBIDDEN_ENTRIES = {"hooks", "bin", ".mcp.json"}
ALLOWED_SUFFIXES = {".md", ".json"}
# Issue #1399: the claude.com directory reads the plugin icon from this exact
# default path. It is the single permitted non-Markdown/JSON, non-LICENSE asset.
ICON_REL = Path(".claude-plugin") / "icon.svg"
ALLOWED_SVG_RELS = {ICON_REL}
MAX_FILE_BYTES = 256 * 1024
ICON_VIEWBOX = "0 0 512 512"
ICON_MIN_PX = 128
# An ``href``/``xlink:href`` whose value names a scheme or a protocol-relative
# URL is external; an in-document fragment (``#...``) is not (Issue #1399).
EXTERNAL_HREF_RE = re.compile(
    r"""(?:xlink:)?href\s*=\s*["'](?:[a-z][a-z0-9+.-]*:|//)""",
    re.IGNORECASE,
)
CREDENTIAL_MARKERS = (
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
)
ORBI_BUILD_LINK_RE = re.compile(r"https?://\S*orbi\.build\S*")
FRONT_MATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)
REF_RE = re.compile(r"[?&]ref=([a-z0-9_-]+)")
PLUGIN_TOKEN_ROWS = (
    "plugin-listing",
    "plugin-readme",
    "plugin-skill",
    "agent-plugins",
)


def plugin_files(plugin_dir: Path = PLUGIN_DIR) -> list[Path]:
    return sorted(p for p in plugin_dir.rglob("*") if p.is_file())


def load_manifest(plugin_dir: Path = PLUGIN_DIR) -> dict:
    return json.loads((plugin_dir / MANIFEST_REL).read_text(encoding="utf-8"))


def load_agent_manifest(plugin_dir: Path = PLUGIN_DIR) -> dict:
    return json.loads((plugin_dir / AGENT_MANIFEST_REL).read_text(encoding="utf-8"))


def check_agent_manifest_keys(plugin_dir: Path = PLUGIN_DIR) -> None:
    """The Agent Plugins 1.0 schema is closed: the root manifest's key set
    must stay inside the 10 allowed keys and carry the two required ones
    (Issue #1404)."""
    manifest = load_agent_manifest(plugin_dir)
    assert isinstance(manifest, dict), "root plugin.json must be an object"
    extra = set(manifest) - AGENT_PLUGIN_ALLOWED_KEYS
    assert not extra, (
        f"root plugin.json has keys outside the schema: {sorted(extra)}"
    )
    assert "$schema" in manifest, "root plugin.json missing $schema"
    assert "name" in manifest, "root plugin.json missing name"


def check_agent_manifest_matches_claude_manifest(
    plugin_dir: Path = PLUGIN_DIR,
) -> None:
    """The two manifests are bumped together and always carry the same
    version and description (Issue #1404)."""
    agent = load_agent_manifest(plugin_dir)
    claude = load_manifest(plugin_dir)
    assert agent.get("version") == claude.get("version"), (
        "version differs: root plugin.json "
        f"{agent.get('version')!r} != .claude-plugin/plugin.json "
        f"{claude.get('version')!r}"
    )
    assert agent.get("description") == claude.get("description"), (
        "description differs between the two manifests"
    )


def read_front_matter(path: Path) -> dict:
    """Parse a Markdown file's YAML front matter, failing on a missing or
    malformed block."""
    text = path.read_text(encoding="utf-8")
    match = FRONT_MATTER_RE.match(text)
    assert match, f"{path}: missing YAML front matter"
    data = yaml.safe_load(match.group(1))
    assert isinstance(data, dict), f"{path}: front matter is not a mapping"
    return data


def check_manifest_homepage(plugin_dir: Path = PLUGIN_DIR) -> None:
    """The claude.com listing page takes the homepage link from the manifest,
    so it must be present and carry the attribution token (Issue #1389)."""
    homepage = load_manifest(plugin_dir).get("homepage")
    assert homepage == HOMEPAGE, (
        f"plugin homepage must be {HOMEPAGE!r}, got {homepage!r}"
    )


def check_manifest_author_url(plugin_dir: Path = PLUGIN_DIR) -> None:
    """The claude.com listing links the author to orbi.build, so the
    manifest ``author.url`` must carry the attribution token (Issue #1398)."""
    author = load_manifest(plugin_dir).get("author")
    assert isinstance(author, dict), "manifest author must be a mapping"
    url = author.get("url")
    assert url == AUTHOR_URL, (
        f"plugin author.url must be {AUTHOR_URL!r}, got {url!r}"
    )


def check_allowed_file_types(plugin_dir: Path = PLUGIN_DIR) -> None:
    """Markdown, JSON and the repository LICENSE only, plus the single
    directory icon ``.claude-plugin/icon.svg`` (Issue #1399). Any other
    ``.svg`` — e.g. under ``skills/`` — fails."""
    for path in plugin_files(plugin_dir):
        rel = path.relative_to(plugin_dir)
        if rel.suffix == ".svg":
            assert rel in ALLOWED_SVG_RELS, (
                f"unexpected .svg file in plugin: {rel}"
            )
            continue
        assert rel.suffix in ALLOWED_SUFFIXES or rel.name == "LICENSE", (
            f"unexpected file type in plugin: {rel}"
        )


def viewbox_size(viewbox: str) -> tuple[float, float]:
    parts = viewbox.split()
    assert len(parts) == 4, f"viewBox needs 4 numbers, got {viewbox!r}"
    return float(parts[2]), float(parts[3])


def check_icon(plugin_dir: Path = PLUGIN_DIR) -> None:
    """The directory icon must exist, parse as XML, be a square >= 128px
    SVG with no script and no external href (Issue #1399)."""
    icon_path = plugin_dir / ICON_REL
    assert icon_path.is_file(), f"plugin icon missing: {ICON_REL}"
    raw = icon_path.read_bytes()
    assert len(raw) <= MAX_FILE_BYTES, (
        f"{ICON_REL} is {len(raw)} bytes (max 256 KiB)"
    )
    root = ET.fromstring(raw)
    tag = root.tag.rsplit("}", 1)[-1]
    assert tag == "svg", f"{ICON_REL}: root must be <svg>, got <{tag}>"
    viewbox = root.get("viewBox")
    assert viewbox == ICON_VIEWBOX, (
        f"{ICON_REL}: viewBox must be {ICON_VIEWBOX!r}, got {viewbox!r}"
    )
    width, height = viewbox_size(viewbox)
    assert width == height, (
        f"{ICON_REL}: viewBox must be square, got {width}x{height}"
    )
    assert width >= ICON_MIN_PX, (
        f"{ICON_REL}: viewBox must be >= {ICON_MIN_PX}px, got {width}x{height}"
    )
    text = raw.decode("utf-8")
    assert "<script" not in text.lower(), (
        f"{ICON_REL}: must not contain <script>"
    )
    assert not EXTERNAL_HREF_RE.search(text), (
        f"{ICON_REL}: must not link an external href"
    )


def check_no_forbidden_entries(plugin_dir: Path = PLUGIN_DIR) -> None:
    """No hooks, no MCP file, no bin/ and no editor/archive droppings: the
    plugin carries no executable or configuration payload (Issue #1389)."""
    for path in sorted(plugin_dir.rglob("*")):
        rel = path.relative_to(plugin_dir)
        assert path.name not in FORBIDDEN_NAMES, f"forbidden file: {rel}"
        assert path.name not in FORBIDDEN_ENTRIES, f"forbidden entry: {rel}"


def words_outside_code(text: str) -> int:
    """Word count that ignores fenced code blocks."""
    count = 0
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            count += len(line.split())
    return count


# --- Manifest -----------------------------------------------------------------


def test_manifest_parses():
    manifest = load_manifest()
    assert isinstance(manifest, dict)


def test_manifest_name_matches_directory_rule():
    name = load_manifest().get("name")
    assert isinstance(name, str) and NAME_RE.match(name), (
        f"invalid plugin name: {name!r}"
    )


def test_manifest_required_fields_present():
    manifest = load_manifest()
    for field in ("version", "description", "license"):
        assert manifest.get(field), f"manifest missing {field!r}"
    author = manifest.get("author")
    assert isinstance(author, dict) and author.get("name"), (
        "manifest missing author.name"
    )


def test_manifest_homepage():
    check_manifest_homepage()


def test_manifest_author_url():
    check_manifest_author_url()


def test_manifest_version_is_0_1_4():
    assert load_manifest().get("version") == "0.1.4"


# --- Agent Plugins 1.0 root manifest (Issue #1404) ---------------------------


def test_agent_manifest_parses():
    assert isinstance(load_agent_manifest(), dict)


def test_agent_manifest_keys_stay_within_the_closed_schema():
    check_agent_manifest_keys()


def test_agent_manifest_carries_schema_and_name():
    manifest = load_agent_manifest()
    assert manifest.get("$schema") == AGENT_PLUGIN_SCHEMA
    assert manifest.get("name") == "orbi"


def test_agent_manifest_name_matches_agent_plugins_rule():
    name = load_agent_manifest().get("name")
    assert isinstance(name, str) and AGENT_PLUGIN_NAME_RE.match(name), (
        f"invalid Agent Plugins name: {name!r}"
    )


def test_agent_manifest_version_and_description_match_claude_manifest():
    check_agent_manifest_matches_claude_manifest()


def test_agent_manifest_homepage_and_author_url_carry_agent_plugins_ref():
    manifest = load_agent_manifest()
    assert manifest.get("homepage") == AGENT_PLUGIN_HOMEPAGE, (
        f"root homepage must be {AGENT_PLUGIN_HOMEPAGE!r}, "
        f"got {manifest.get('homepage')!r}"
    )
    author = manifest.get("author")
    assert isinstance(author, dict), "root plugin.json author must be a mapping"
    assert author.get("url") == AGENT_PLUGIN_HOMEPAGE, (
        f"root author.url must be {AGENT_PLUGIN_HOMEPAGE!r}, "
        f"got {author.get('url')!r}"
    )


# --- Cursor marketplace manifest (Issue #1437) --------------------------------
# The plugin lives in integrations/claude-plugin, not at the repository root,
# so Cursor only finds it through a multi-plugin marketplace manifest at
# .cursor-plugin/marketplace.json (cursor.com/docs/reference/plugins).
CURSOR_MARKETPLACE_REL = Path(".cursor-plugin") / "marketplace.json"
CURSOR_PLUGIN_REL = Path("integrations") / "claude-plugin"
CURSOR_REF = "cursor-marketplace"
# cursor.directory applies `filter: invert(1)` to every SVG logo
# (`isSvgLogo(plugin.logo) && "invert"` in plugin-card.tsx /
# plugin-leaderboard.tsx), turning our dark tile into a near-white square,
# so the top-level logo must be a raster PNG (Issue #1499).
CURSOR_LOGO_REL = Path(".cursor-plugin") / "logo.png"
CURSOR_LOGO_SHA256 = (
    "573f6e812b8ba54337b5f08c4dc28df6f104c2c3695e4e8443846788f38ed621"
)
PNG_MAGIC = b"\x89PNG"
CURSOR_LOGO_PX = 512
# cursor.directory builds the plugin page from the ROOT manifest's top level:
# `homepage` and the author link `author.url` must sit there too (Issue #1446),
# distinct from the plugin-entry homepage Cursor Marketplace reads.
CURSOR_DIRECTORY_REF = "cursor-directory"
CURSOR_DIRECTORY_HOMEPAGE = f"https://orbi.build/?ref={CURSOR_DIRECTORY_REF}"


def load_cursor_marketplace(repo_root: Path = REPO_ROOT) -> dict:
    path = repo_root / CURSOR_MARKETPLACE_REL
    return json.loads(path.read_text(encoding="utf-8"))


def check_cursor_marketplace(repo_root: Path = REPO_ROOT) -> None:
    """Pin the Cursor multi-plugin manifest to the real plugin folder
    (Issue #1437): every listed source exists with a skills/ folder, the
    names are kebab-case, version and description match the plugin
    manifest, the homepage carries the cursor-marketplace ref, the
    top-level logo cursor.directory reads is a PNG that resolves relative
    to the repository root, the top-level homepage and author link carry the
    cursor-directory ref, the top-level description, keywords and license
    are the listing text cursor.directory reads (Issue #1497), and the
    plugin-entry logo resolves relative to the source directory."""
    marketplace = load_cursor_marketplace(repo_root)
    assert isinstance(marketplace, dict), "marketplace.json must be an object"
    name = marketplace.get("name")
    assert isinstance(name, str) and NAME_RE.match(name), (
        f"invalid marketplace name: {name!r}"
    )
    # cursor.directory reads the icon from the ROOT manifest's top-level
    # `logo` (never from a plugin entry) and resolves a relative path
    # against the repository root on HEAD (Issue #1440).
    top_level_logo = marketplace.get("logo")
    assert isinstance(top_level_logo, str) and top_level_logo, (
        "marketplace top-level logo must be a non-empty string"
    )
    # cursor.directory inverts every SVG logo, so the listing logo must be a
    # raster PNG (Issue #1499).
    assert top_level_logo.endswith(".png"), (
        "marketplace top-level logo must be a PNG because cursor.directory "
        f"inverts every SVG logo: {top_level_logo!r}"
    )
    assert (repo_root / top_level_logo).is_file(), (
        "marketplace top-level logo does not resolve relative to the "
        f"repository root: {top_level_logo}"
    )
    # cursor.directory takes the plugin page's homepage and author link from
    # the ROOT manifest's top level (never from a plugin entry); both must
    # point at orbi.build with the cursor-directory ref (Issue #1446).
    top_level_homepage = marketplace.get("homepage")
    assert (
        isinstance(top_level_homepage, str)
        and top_level_homepage.startswith(CURSOR_DIRECTORY_HOMEPAGE)
    ), (
        "marketplace top-level homepage must start with "
        f"{CURSOR_DIRECTORY_HOMEPAGE!r}: {top_level_homepage!r}"
    )
    top_level_author = marketplace.get("author")
    assert isinstance(top_level_author, dict), (
        "marketplace top-level author must be a mapping"
    )
    top_level_author_url = top_level_author.get("url")
    assert (
        isinstance(top_level_author_url, str)
        and top_level_author_url.startswith(CURSOR_DIRECTORY_HOMEPAGE)
    ), (
        "marketplace top-level author.url must start with "
        f"{CURSOR_DIRECTORY_HOMEPAGE!r}: {top_level_author_url!r}"
    )
    # cursor.directory takes the plugin page's description, tags and license
    # from the ROOT manifest's top level (parse.ts:607-614): without them a
    # rescan overwrites the listing with the `"<repo> plugin for Cursor"`
    # fallback and drops the tags (Issue #1497).
    top_level_description = marketplace.get("description")
    assert (
        isinstance(top_level_description, str)
        and len(top_level_description) >= 10
        and not top_level_description.endswith("plugin for Cursor")
    ), (
        "marketplace top-level description must be a real listing text of at "
        f"least 10 characters and not the cursor.directory fallback: "
        f"{top_level_description!r}"
    )
    plugins = marketplace.get("plugins")
    assert isinstance(plugins, list) and plugins, (
        "marketplace must list at least one plugin"
    )
    manifest_path = repo_root / CURSOR_PLUGIN_REL / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    top_level_keywords = marketplace.get("keywords")
    assert top_level_keywords == manifest.get("keywords"), (
        "marketplace top-level keywords must equal the plugin.json keywords: "
        f"{top_level_keywords!r} != {manifest.get('keywords')!r}"
    )
    for entry in plugins:
        assert isinstance(entry, dict), "each plugin entry must be an object"
        entry_name = entry.get("name")
        assert isinstance(entry_name, str) and NAME_RE.match(entry_name), (
            f"invalid plugin entry name: {entry_name!r}"
        )
        source = entry.get("source")
        assert isinstance(source, str) and source, (
            "plugin entry source must be a non-empty string"
        )
        source_dir = repo_root / source
        assert source_dir.is_dir(), (
            f"plugins[].source directory does not exist: {source}"
        )
        assert (source_dir / "skills").is_dir(), (
            f"plugins[].source has no skills/ folder: {source}"
        )
        assert entry.get("version") == manifest.get("version"), (
            f"plugins[].version {entry.get('version')!r} != "
            f"plugin.json {manifest.get('version')!r}"
        )
        assert entry.get("description") == manifest.get("description"), (
            "plugins[].description must equal the plugin.json description"
        )
        homepage = entry.get("homepage")
        assert isinstance(homepage, str) and f"?ref={CURSOR_REF}" in homepage, (
            f"plugins[].homepage must carry ?ref={CURSOR_REF}: {homepage!r}"
        )
        logo = entry.get("logo")
        assert isinstance(logo, str) and logo, (
            "plugin entry logo must be a non-empty string"
        )
        assert (source_dir / logo).is_file(), (
            f"plugins[].logo does not resolve relative to source: "
            f"{source}/{logo}"
        )
    assert marketplace.get("license") == plugins[0].get("license"), (
        "marketplace top-level license must equal plugins[0].license: "
        f"{marketplace.get('license')!r} != {plugins[0].get('license')!r}"
    )


def test_cursor_marketplace_exists_and_parses():
    assert isinstance(load_cursor_marketplace(), dict)


def test_cursor_marketplace_matches_the_plugin_folder():
    check_cursor_marketplace()


def test_cursor_logo_is_the_512_png():
    """The top-level logo cursor.directory reads is the exact 512x512 PNG
    (Issue #1499), pinned by magic bytes and sha256. The IHDR chunk carries
    width at byte 16 and height at byte 20 (8-byte signature + 4-byte
    length + 4-byte type), so no image library is needed."""
    path = REPO_ROOT / CURSOR_LOGO_REL
    assert path.is_file(), f"cursor logo missing: {CURSOR_LOGO_REL}"
    raw = path.read_bytes()
    assert raw[:4] == PNG_MAGIC, (
        f"{CURSOR_LOGO_REL} is not a PNG: {raw[:4]!r}"
    )
    assert hashlib.sha256(raw).hexdigest() == CURSOR_LOGO_SHA256, (
        f"{CURSOR_LOGO_REL} sha256 does not match the release asset"
    )
    width = int.from_bytes(raw[16:20], "big")
    height = int.from_bytes(raw[20:24], "big")
    assert (width, height) == (CURSOR_LOGO_PX, CURSOR_LOGO_PX), (
        f"{CURSOR_LOGO_REL} must be {CURSOR_LOGO_PX}x{CURSOR_LOGO_PX}, "
        f"got {width}x{height}"
    )


def write_cursor_marketplace_repo(tmp_path: Path) -> Path:
    """Minimal fake repository root whose marketplace manifest is valid,
    so the counter-proofs can break exactly one field at a time."""
    plugin_dir = tmp_path / CURSOR_PLUGIN_REL
    (plugin_dir / "skills").mkdir(parents=True)
    icon_dir = plugin_dir / ".claude-plugin"
    icon_dir.mkdir()
    (icon_dir / "icon.svg").write_text("<svg/>", encoding="utf-8")
    logo_path = tmp_path / CURSOR_LOGO_REL
    logo_path.parent.mkdir(parents=True, exist_ok=True)
    logo_path.write_bytes(PNG_MAGIC)
    description = "A delivered plugin."
    keywords = ["github-issues", "auto-merge"]
    (plugin_dir / "plugin.json").write_text(
        json.dumps(
            {
                "version": "1.0.0",
                "description": description,
                "keywords": keywords,
            }
        ),
        encoding="utf-8",
    )
    marketplace = {
        "name": "orbi",
        "description": description,
        "keywords": keywords,
        "license": "AGPL-3.0-only",
        "logo": CURSOR_LOGO_REL.as_posix(),
        "homepage": CURSOR_DIRECTORY_HOMEPAGE,
        "author": {"name": "Orbi", "url": CURSOR_DIRECTORY_HOMEPAGE},
        "plugins": [
            {
                "name": "orbi",
                "source": CURSOR_PLUGIN_REL.as_posix(),
                "version": "1.0.0",
                "description": description,
                "keywords": keywords,
                "license": "AGPL-3.0-only",
                "homepage": f"https://orbi.build/?ref={CURSOR_REF}",
                "logo": ".claude-plugin/icon.svg",
            }
        ],
    }
    marketplace_path = tmp_path / CURSOR_MARKETPLACE_REL
    marketplace_path.parent.mkdir(parents=True, exist_ok=True)
    marketplace_path.write_text(json.dumps(marketplace), encoding="utf-8")
    return tmp_path


def test_fixture_marketplace_without_skills_fails(tmp_path):
    repo_root = write_cursor_marketplace_repo(tmp_path)
    (repo_root / CURSOR_PLUGIN_REL / "skills").rmdir()
    with pytest.raises(AssertionError):
        check_cursor_marketplace(repo_root)


def test_fixture_marketplace_version_mismatch_fails(tmp_path):
    repo_root = write_cursor_marketplace_repo(tmp_path)
    path = repo_root / CURSOR_MARKETPLACE_REL
    data = json.loads(path.read_text(encoding="utf-8"))
    data["plugins"][0]["version"] = "9.9.9"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_cursor_marketplace(repo_root)


def test_fixture_marketplace_without_cursor_ref_fails(tmp_path):
    repo_root = write_cursor_marketplace_repo(tmp_path)
    path = repo_root / CURSOR_MARKETPLACE_REL
    data = json.loads(path.read_text(encoding="utf-8"))
    data["plugins"][0]["homepage"] = "https://orbi.build/"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_cursor_marketplace(repo_root)


def test_fixture_marketplace_without_top_level_logo_fails(tmp_path):
    repo_root = write_cursor_marketplace_repo(tmp_path)
    path = repo_root / CURSOR_MARKETPLACE_REL
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["logo"]
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_cursor_marketplace(repo_root)


def test_fixture_marketplace_with_top_level_svg_logo_fails(tmp_path):
    """A top-level SVG logo resolves but cursor.directory would invert it,
    so the check must reject it (Issue #1499)."""
    repo_root = write_cursor_marketplace_repo(tmp_path)
    path = repo_root / CURSOR_MARKETPLACE_REL
    data = json.loads(path.read_text(encoding="utf-8"))
    svg = CURSOR_PLUGIN_REL / ".claude-plugin" / "icon.svg"
    assert (repo_root / svg).is_file()
    data["logo"] = svg.as_posix()
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_cursor_marketplace(repo_root)


def test_fixture_marketplace_without_top_level_homepage_fails(tmp_path):
    repo_root = write_cursor_marketplace_repo(tmp_path)
    path = repo_root / CURSOR_MARKETPLACE_REL
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["homepage"]
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_cursor_marketplace(repo_root)


def test_fixture_marketplace_without_top_level_author_url_fails(tmp_path):
    repo_root = write_cursor_marketplace_repo(tmp_path)
    path = repo_root / CURSOR_MARKETPLACE_REL
    data = json.loads(path.read_text(encoding="utf-8"))
    data["author"]["url"] = "https://orbi.build/"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_cursor_marketplace(repo_root)


def test_fixture_marketplace_without_top_level_description_fails(tmp_path):
    repo_root = write_cursor_marketplace_repo(tmp_path)
    path = repo_root / CURSOR_MARKETPLACE_REL
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["description"]
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_cursor_marketplace(repo_root)


def test_fixture_marketplace_keywords_mismatch_fails(tmp_path):
    repo_root = write_cursor_marketplace_repo(tmp_path)
    path = repo_root / CURSOR_MARKETPLACE_REL
    data = json.loads(path.read_text(encoding="utf-8"))
    data["keywords"] = ["github-issues"]
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_cursor_marketplace(repo_root)


# --- Claude Code marketplace manifest (Issue #2449) ---------------------------
# The plugin folder is integrations/claude-plugin, not the repository root, so
# `claude plugin marketplace add orbi-build/orbi` only works with a marketplace
# manifest at the repository root that lists it (code.claude.com/docs/en/
# plugin-marketplaces: the file lives at .claude-plugin/marketplace.json and a
# relative source resolves from the marketplace root, the directory that
# contains .claude-plugin/).
CLAUDE_MARKETPLACE_REL = Path(".claude-plugin") / "marketplace.json"
CLAUDE_MARKETPLACE_NAME = "orbi"
CLAUDE_PLUGIN_ENTRY = "orbi"
# The install id is <entry name>@<marketplace name>; the repository name is
# what the user types into `claude plugin marketplace add`.
CLAUDE_INSTALL_COMMANDS = (
    "claude plugin marketplace add orbi-build/orbi",
    "claude plugin install orbi@orbi",
)
# Marketplace name rule (plugins/marketplace-reference.md#top-level-fields):
# letters, digits, `.`, `_` and `-`, starting with a letter or digit, no `..`.
CLAUDE_MARKETPLACE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def load_claude_marketplace(repo_root: Path = REPO_ROOT) -> dict:
    path = repo_root / CLAUDE_MARKETPLACE_REL
    return json.loads(path.read_text(encoding="utf-8"))


def check_claude_marketplace(repo_root: Path = REPO_ROOT) -> None:
    """Pin the Claude Code marketplace manifest to the real plugin folder
    (Issue #2449): the required top-level fields, the marketplace name
    `orbi`, one entry named `orbi` whose relative source starts with `./` and
    resolves to integrations/claude-plugin, that folder's plugin.json, and no
    second version the entry could show instead of the manifest's."""
    path = repo_root / CLAUDE_MARKETPLACE_REL
    assert path.is_file(), (
        f"Claude Code marketplace manifest missing: {CLAUDE_MARKETPLACE_REL}"
    )
    marketplace = load_claude_marketplace(repo_root)
    assert isinstance(marketplace, dict), "marketplace.json must be an object"
    name = marketplace.get("name")
    assert isinstance(name, str) and name, "marketplace missing name"
    assert CLAUDE_MARKETPLACE_NAME_RE.match(name) and ".." not in name, (
        f"invalid marketplace name: {name!r}"
    )
    assert name == CLAUDE_MARKETPLACE_NAME, (
        f"marketplace name must be {CLAUDE_MARKETPLACE_NAME!r} so the install "
        f"id is {CLAUDE_PLUGIN_ENTRY}@{CLAUDE_MARKETPLACE_NAME}: {name!r}"
    )
    owner = marketplace.get("owner")
    assert isinstance(owner, dict) and owner.get("name"), (
        "marketplace missing owner.name"
    )
    # `claude plugin validate` warns when the marketplace has no description.
    description = marketplace.get("description")
    assert isinstance(description, str) and description.strip(), (
        "marketplace missing description (claude plugin validate warns)"
    )
    plugins = marketplace.get("plugins")
    assert isinstance(plugins, list), "marketplace missing plugins array"
    assert len(plugins) == 1, (
        f"marketplace must list exactly one plugin, got {len(plugins)}"
    )
    entry = plugins[0]
    assert isinstance(entry, dict), "the plugin entry must be an object"
    assert entry.get("name") == CLAUDE_PLUGIN_ENTRY, (
        f"plugin entry name must be {CLAUDE_PLUGIN_ENTRY!r}: "
        f"{entry.get('name')!r}"
    )
    source = entry.get("source")
    assert isinstance(source, str) and source.startswith("./"), (
        "a plugin inside the marketplace repository needs a relative source "
        f"that starts with './': {source!r}"
    )
    assert ".." not in source, f"source must not contain '..': {source!r}"
    expected = (repo_root / CURSOR_PLUGIN_REL).resolve()
    assert (repo_root / source).resolve() == expected, (
        f"source must resolve to {CURSOR_PLUGIN_REL.as_posix()!r}: {source!r}"
    )
    assert (repo_root / source / MANIFEST_REL).is_file(), (
        f"source has no plugin manifest {MANIFEST_REL}: {source}"
    )
    # plugin.json is the one version source: when the entry also set
    # `version`, plugin.json would win and `claude plugin validate` would warn.
    assert "version" not in entry, (
        "the marketplace entry must not carry a version; the version Claude "
        "Code shows is the one in the plugin's "
        f"{MANIFEST_REL.as_posix()}"
    )


def test_claude_marketplace_exists_and_parses():
    assert isinstance(load_claude_marketplace(), dict)


def test_claude_marketplace_points_at_the_plugin_folder():
    check_claude_marketplace()


def test_readmes_show_the_two_claude_code_install_commands():
    """The user installs the plugin with two shell commands (Issue #2449), so
    each README a user lands on shows both of them verbatim."""
    for path in (
        REPO_ROOT / "README.md",
        REPO_ROOT / "README.zh-CN.md",
        PLUGIN_DIR / "README.md",
    ):
        text = path.read_text(encoding="utf-8")
        for command in CLAUDE_INSTALL_COMMANDS:
            assert command in text, (
                f"{path.relative_to(REPO_ROOT)} is missing the install "
                f"command {command!r}"
            )


def write_claude_marketplace_repo(tmp_path: Path) -> Path:
    """Minimal fake repository root whose Claude Code marketplace manifest is
    valid, so the counter-proofs can break exactly one field at a time."""
    manifest_dir = tmp_path / CURSOR_PLUGIN_REL / ".claude-plugin"
    manifest_dir.mkdir(parents=True)
    (manifest_dir / "plugin.json").write_text(
        json.dumps({"name": CLAUDE_PLUGIN_ENTRY, "version": "1.0.0"}),
        encoding="utf-8",
    )
    path = tmp_path / CLAUDE_MARKETPLACE_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "name": CLAUDE_MARKETPLACE_NAME,
                "description": "Plugins for Claude Code.",
                "owner": {"name": "Orbi"},
                "plugins": [
                    {
                        "name": CLAUDE_PLUGIN_ENTRY,
                        "source": "./" + CURSOR_PLUGIN_REL.as_posix(),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


def test_claude_marketplace_fixture_passes(tmp_path):
    check_claude_marketplace(write_claude_marketplace_repo(tmp_path))


def test_fixture_claude_marketplace_without_owner_fails(tmp_path):
    repo_root = write_claude_marketplace_repo(tmp_path)
    path = repo_root / CLAUDE_MARKETPLACE_REL
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["owner"]
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_claude_marketplace(repo_root)


def test_fixture_claude_marketplace_with_another_name_fails(tmp_path):
    repo_root = write_claude_marketplace_repo(tmp_path)
    path = repo_root / CLAUDE_MARKETPLACE_REL
    data = json.loads(path.read_text(encoding="utf-8"))
    data["name"] = "orbi-plugins"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_claude_marketplace(repo_root)


def test_fixture_claude_marketplace_source_without_dot_slash_fails(tmp_path):
    """The Cursor manifest's bare `integrations/claude-plugin` is not a valid
    Claude Code relative source, so the check must reject it."""
    repo_root = write_claude_marketplace_repo(tmp_path)
    path = repo_root / CLAUDE_MARKETPLACE_REL
    data = json.loads(path.read_text(encoding="utf-8"))
    data["plugins"][0]["source"] = CURSOR_PLUGIN_REL.as_posix()
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_claude_marketplace(repo_root)


def test_fixture_claude_marketplace_source_without_plugin_manifest_fails(
    tmp_path,
):
    repo_root = write_claude_marketplace_repo(tmp_path)
    (repo_root / CURSOR_PLUGIN_REL / MANIFEST_REL).unlink()
    with pytest.raises(AssertionError):
        check_claude_marketplace(repo_root)


def test_fixture_claude_marketplace_with_entry_version_fails(tmp_path):
    """A second version in the entry would be overridden by plugin.json and
    warned about by `claude plugin validate`, so the check must reject it."""
    repo_root = write_claude_marketplace_repo(tmp_path)
    path = repo_root / CLAUDE_MARKETPLACE_REL
    data = json.loads(path.read_text(encoding="utf-8"))
    data["plugins"][0]["version"] = "9.9.9"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_claude_marketplace(repo_root)


# --- README and license -------------------------------------------------------


def test_readme_has_at_least_150_words_outside_code():
    text = (PLUGIN_DIR / "README.md").read_text(encoding="utf-8")
    words = words_outside_code(text)
    assert words >= 150, f"README has only {words} words outside code blocks"


def test_words_outside_code_ignores_fenced_blocks():
    text = "alpha beta\n```\ngamma delta epsilon\n```\nzeta\n"
    assert words_outside_code(text) == 3


def test_readme_has_data_section():
    text = (PLUGIN_DIR / "README.md").read_text(encoding="utf-8")
    assert re.search(r"^##\s+Data\b", text, re.MULTILINE), (
        "README is missing its '## Data' section"
    )


def test_readme_documents_the_copilot_and_cursor_install():
    """The same folder is listable in the Copilot and Cursor marketplaces, so
    the README must name that install path (Issue #1404)."""
    text = (PLUGIN_DIR / "README.md").read_text(encoding="utf-8")
    assert (
        "copilot plugin install orbi-build/orbi:integrations/claude-plugin"
        in text
    ), "README must document the GitHub Copilot install command"
    assert "Cursor" in text, "README must name Cursor as a supported host"


def test_readme_data_section_lists_gh_api():
    text = (PLUGIN_DIR / "README.md").read_text(encoding="utf-8")
    match = re.search(
        r"^##\s+Data\b(.*?)(?=^##\s|\Z)", text, re.MULTILINE | re.DOTALL
    )
    assert match, "README is missing its '## Data' section"
    assert "gh api" in match.group(1), (
        "README '## Data' must list the `gh api` command the plugin runs"
    )


def requirements_section(text: str) -> str:
    match = re.search(
        r"^##\s+Requirements\b(.*?)(?=^##\s|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert match, "README is missing its '## Requirements' section"
    return match.group(1)


def test_readme_declares_both_tiers():
    text = (PLUGIN_DIR / "README.md").read_text(encoding="utf-8")
    assert "## Write an Issue (no Orbi needed)" in text, (
        "README must head the no-Orbi tier explicitly"
    )
    assert "## Hand it to Orbi (repositories Orbi delivers)" in text, (
        "README must head the Orbi tier explicitly"
    )


def test_readme_drops_the_commands_only_work_with_orbi_claim():
    text = (PLUGIN_DIR / "README.md").read_text(encoding="utf-8")
    assert "These two commands only add behavior" not in text, (
        "README must not claim /orbi:ship only works in a repository Orbi delivers"
    )


def test_readme_requirements_qualifies_gh_to_claude_code():
    section = requirements_section(
        (PLUGIN_DIR / "README.md").read_text(encoding="utf-8")
    )
    gh_bullets = [line for line in section.splitlines() if "`gh`" in line]
    assert gh_bullets, "README '## Requirements' must mention `gh`"
    assert any("Claude Code" in line for line in gh_bullets), (
        "README '## Requirements' must qualify the `gh` line to the Claude Code path"
    )


def test_license_is_byte_identical_to_repository_license():
    assert (PLUGIN_DIR / "LICENSE").read_bytes() == (REPO_ROOT / "LICENSE").read_bytes()


# --- Skill and command files --------------------------------------------------


def markdown_front_matter_files() -> list[Path]:
    files = sorted(PLUGIN_DIR.glob("skills/*/SKILL.md"))
    files += sorted(PLUGIN_DIR.glob("commands/*.md"))
    return files


def test_skill_and_commands_have_parsable_front_matter_with_description():
    files = markdown_front_matter_files()
    assert files, "plugin has no SKILL.md or commands/*.md files"
    for path in files:
        data = read_front_matter(path)
        assert isinstance(data.get("description"), str), (
            f"{path}: front matter description must be a single string"
        )


def test_skill_folder_name_matches_front_matter_name():
    for path in sorted(PLUGIN_DIR.glob("skills/*/SKILL.md")):
        data = read_front_matter(path)
        assert data.get("name") == path.parent.name, (
            f"{path}: skill name {data.get('name')!r} != folder {path.parent.name!r}"
        )


# --- Folder contents ----------------------------------------------------------


def test_no_symlinks():
    for path in sorted(PLUGIN_DIR.rglob("*")):
        assert not path.is_symlink(), f"symlink in plugin: {path}"


def test_no_forbidden_entries():
    check_no_forbidden_entries()


def test_no_file_over_256_kib():
    for path in plugin_files():
        size = path.stat().st_size
        assert size <= MAX_FILE_BYTES, f"{path} is {size} bytes (max 256 KiB)"


def test_only_markdown_json_license_and_icon_files():
    check_allowed_file_types()


# --- Directory icon (Issue #1399) ---------------------------------------------


def test_directory_icon_is_a_valid_square_svg():
    check_icon()


# --- Links and credentials ----------------------------------------------------


def test_every_orbi_build_link_carries_a_ref_token():
    for path in plugin_files():
        text = path.read_text(encoding="utf-8")
        for url in ORBI_BUILD_LINK_RE.findall(text):
            match = REF_RE.search(url)
            assert match, f"{path}: orbi.build link without ref token: {url}"
            assert match.group(1) in ALLOWED_REF_TOKENS, (
                f"{path}: unexpected ref token {match.group(1)!r} in {url}"
            )


def test_no_environment_credentials_referenced():
    for path in plugin_files():
        text = path.read_text(encoding="utf-8")
        for marker in CREDENTIAL_MARKERS:
            assert marker not in text, f"{path}: references credential {marker!r}"


def test_agents_md_token_table_has_plugin_tokens():
    text = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    for token in PLUGIN_TOKEN_ROWS:
        assert re.search(rf"^{re.escape(token)}\s+\S", text, re.MULTILINE), (
            f"AGENTS.md token table is missing {token!r}"
        )


# --- active_milestone from the default branch (Issue #1395) -------------------

RAW_MEDIA_TYPE = "application/vnd.github.raw"
SKILL_REL = Path("skills") / "write-ai-ready-issue" / "SKILL.md"
SHIP_REL = Path("commands") / "ship.md"
# A hand-off that tells Claude to read the config from a local copy instead of
# the default branch is exactly the #1395 defect.
LOCAL_CONFIG_READ_RE = re.compile(
    r"(?:read|reads|reading|open|opens|load|loads)[^.\n]*?"
    r"\.github/orbi\.toml[^.\n]*?"
    r"(?:working tree|local checkout|local|disk|checkout)",
    re.IGNORECASE,
)


def read_plugin_file(plugin_dir: Path, rel: Path) -> str:
    return (plugin_dir / rel).read_text(encoding="utf-8")


def find_local_config_reads(text: str) -> list[str]:
    """Lines that tell Claude to read ``.github/orbi.toml`` from a local copy
    rather than the default branch on GitHub (Issue #1395)."""
    return [
        line.strip()
        for line in text.splitlines()
        if LOCAL_CONFIG_READ_RE.search(line)
    ]


def check_config_reads_from_default_branch(plugin_dir: Path = PLUGIN_DIR) -> None:
    """The hand-off reads ``active_milestone`` through ``gh api repos/`` with
    the raw media type, and never from a local checkout (Issue #1395)."""
    for rel in (SKILL_REL, SHIP_REL):
        text = read_plugin_file(plugin_dir, rel)
        assert "gh api repos/" in text, (
            f"{rel}: must read .github/orbi.toml through `gh api repos/`"
        )
        assert RAW_MEDIA_TYPE in text, (
            f"{rel}: must request the raw media type {RAW_MEDIA_TYPE!r}"
        )
        local_reads = find_local_config_reads(text)
        assert not local_reads, (
            f"{rel}: reads the local .github/orbi.toml: {local_reads}"
        )


def test_skill_and_ship_read_config_from_default_branch():
    check_config_reads_from_default_branch()


def test_skill_checks_the_milestone_is_open():
    text = read_plugin_file(PLUGIN_DIR, SKILL_REL)
    assert "milestones?state=open" in text, (
        "SKILL.md must check the value against the repository's open milestones"
    )
    assert "per_page=100" in text, (
        "SKILL.md must page the milestone query so a later open milestone is seen"
    )
    assert "--paginate" in text, (
        "SKILL.md must paginate the milestone query, not only widen its page size"
    )
    assert re.search(r"among\s+the\s+open\s+Milestones", text), (
        "SKILL.md must say the value must be among the open milestones"
    )
    assert re.search(r"without `--milestone`", text), (
        "SKILL.md must say to omit --milestone when the value is not open"
    )


# --- Nearest deliverable version (Issue #1597) --------------------------------

# The draft must not be a request the code cannot deliver as asked: it becomes
# the nearest version the code can deliver, with what changed and why in the
# first line of the Issue's Assumptions section (Issue #2133: no question).
# Issue #2201 scopes the rule to a request that asks for a change: a request
# not to change any code ends with a reply alone and no Issue.
NEAREST_DELIVERABLE_SENTENCE = (
    "If reading the code shows the request cannot be done as asked (the file "
    "it is about is empty or missing, or the thing it would change does not "
    "exist), draft the nearest version of the request that the code can "
    "actually deliver, and make the first line of the Issue's `Assumptions` "
    "section say what you changed and why. The nearest-deliverable rule "
    "applies only to a request that asks for a change: a request not to "
    "change any code takes the no-repository-change route above and ends with "
    "a reply alone. Never write a draft whose only possible delivery changes "
    "no file."
)
DRAFT_FIRST_PARAGRAPH = "Draft the Issue before asking anything."


def test_skill_drafts_the_nearest_version_the_code_can_deliver():
    """Issue #1597: when the code cannot deliver the request as asked, the
    draft is the nearest deliverable version — never a draft whose only
    possible delivery changes no file. Issue #2201 scopes that rule to a
    request that asks for a change."""
    flat = " ".join(read_plugin_file(PLUGIN_DIR, SKILL_REL).split())
    assert NEAREST_DELIVERABLE_SENTENCE in flat, (
        "SKILL.md must draft the nearest deliverable version when the code "
        "cannot deliver the request as asked (Issue #1597)"
    )
    assert flat.index(NEAREST_DELIVERABLE_SENTENCE) < flat.index(
        DRAFT_FIRST_PARAGRAPH
    ), (
        "the nearest-deliverable-version sentence must come before "
        f"{DRAFT_FIRST_PARAGRAPH!r}"
    )


# --- An explicit "do not change code" request ends with a reply (Issue #2201)

# "OK, just assess it and give it to me, don't touch the code" is the
# no-repository-change route: the reply is the whole answer, one line each of
# what the reading found worth fixing, and no Issue is created.
NO_CODE_REQUEST_PHRASES = (
    "no-repository-change route",
    "a reply alone",
    "Orbi delivers by opening a pull request",
    "Create no Issue.",
)


def test_skill_answers_a_no_code_request_with_a_reply_alone():
    """Issue #2201: a request not to change any code ends with the reply and
    no Issue, so the person can name one item for Orbi to fix."""
    flat = " ".join(read_plugin_file(PLUGIN_DIR, SKILL_REL).split())
    assert "not to change any code" in flat, (
        "SKILL.md must name the explicit no-code request (Issue #2201)"
    )
    for phrase in NO_CODE_REQUEST_PHRASES:
        assert phrase in flat, (
            f"SKILL.md must answer an explicit no-code request with a reply "
            f"alone ({phrase!r}, Issue #2201)"
        )


# --- A default answer is an assumption, not a question (Issue #2133) --------

# The skill may ask only when the request itself says too little and no
# deliverable default version can be written; every other disagreement is a
# line under Assumptions. The "➜ recommended: …" template and the
# "All recommended" reply are gone, while a question carries 2–4 options,
# the default one marked (Issue #2136).
ASSUMPTION_RULE_PHRASES = (
    "Ask the person only when",
    "no deliverable default version can be written",
    "2 to 4 options",
    "the person's own answer",
    "what you chose and why",
)


def check_skill_writes_a_default_answer_as_an_assumption(
    plugin_dir: Path = PLUGIN_DIR,
) -> None:
    """Issue #2133: a default answer is an assumption line, and a question is
    the narrow empty/contradictory-request case. Issue #2136: that question
    carries 2–4 options, a recommended one first."""
    flat = " ".join(read_plugin_file(plugin_dir, SKILL_REL).split())
    for phrase in ASSUMPTION_RULE_PHRASES:
        assert phrase in flat, (
            f"{SKILL_REL}: missing {phrase!r}, so a question with a default "
            "answer can come back (Issue #2133, #2136)"
        )
    for removed in ("All recommended", "➜"):
        assert removed not in flat, (
            f"{SKILL_REL}: the {removed!r} question form is gone "
            "(Issue #2133)"
        )


def test_skill_writes_a_default_answer_as_an_assumption():
    check_skill_writes_a_default_answer_as_an_assumption()


# --- on-screen references are read from the attached image (Issue #2485) ---

# The skill states both halves in plain words and never names the engine's
# ask_user tool: referents come from the image first and repository text never
# overrides it; several matching sets go back as one unmarked question.
SCREENSHOT_SKILL_PHRASES = (
    "read those referents from the image first",
    "never override what the image shows",
    "more than one set of elements on the image matches",
    "ask exactly one question with 2 to 4 options",
    "never mark one as the recommended default",
)


def test_skill_reads_on_screen_references_from_the_attached_image():
    """Issue #2485: a reference to the attached image is resolved from the
    image, and only several matching sets go back to the person."""
    flat = " ".join(read_plugin_file(PLUGIN_DIR, SKILL_REL).split())
    for phrase in SCREENSHOT_SKILL_PHRASES:
        assert phrase in flat, (
            f"SKILL.md must read on-screen references from the attached "
            f"image ({phrase!r}, Issue #2485)"
        )
    assert "ask_user" not in flat, (
        "SKILL.md must describe the question in plain words, never name "
        "the engine's ask_user tool (Issue #2485)"
    )


def test_fixture_skill_with_a_suggested_answer_fails(tmp_path):
    """Counter-proof: restore the removed question form and the check fails."""
    skill_text = read_plugin_file(PLUGIN_DIR, SKILL_REL).replace(
        "Q1 — <question>", "Q1 — <question> ➜ recommended: <answer>"
    )
    plugin_dir = write_skill_fixture(tmp_path, skill_text=skill_text)
    with pytest.raises(AssertionError):
        check_skill_writes_a_default_answer_as_an_assumption(plugin_dir)


# --- No invented constraints from repository observations (Issue #1816) -------

# A preserve-and-append request stays relative: the sentence appended and the
# existing content untouched. How many lines the file has today is a
# repository observation, not a requirement, and a total the person never
# named must not survive the fidelity pass in any section (Issue #1816).
FIDELITY_PASS_REL = SKILL_REL.parent / "fidelity-pass.md"
FIDELITY_RULE_RE = re.compile(
    r"^(\d+)\. \*\*(.+?)\*\*(.*?)(?=^\d+\. \*\*|\Z)", re.MULTILINE | re.DOTALL
)
# Sections in which a draft can restate an invented constraint.
CONSTRAINT_SECTIONS = (
    "User outcome",
    "Preconditions",
    "Acceptance",
    "Evidence",
    "Assumptions",
    "Decisions",
)


def fidelity_rules(plugin_dir: Path = PLUGIN_DIR) -> dict[str, str]:
    """The numbered fidelity-pass rules, keyed by their bold lead phrase and
    flattened to single spaces."""
    text = read_plugin_file(plugin_dir, FIDELITY_PASS_REL)
    rules = FIDELITY_RULE_RE.findall(text)
    assert rules, f"{FIDELITY_PASS_REL}: no numbered rules found"
    return {title.strip(): " ".join(body.split()) for _, title, body in rules}


def rule_matching(rules: dict[str, str], needle: str) -> str:
    matches = [body for title, body in rules.items() if needle in title.lower()]
    assert matches, f"{FIDELITY_PASS_REL}: no rule whose lead says {needle!r}"
    return matches[0]


def check_fidelity_removes_an_added_constraint(plugin_dir: Path = PLUGIN_DIR) -> None:
    """Issue #1816: a constraint the person never made is removed from every
    section that carries it, with the references that depend on it, while the
    Request and unrelated grounded content stay."""
    body = rule_matching(fidelity_rules(plugin_dir), "added constraint")
    for section in CONSTRAINT_SECTIONS:
        assert f"`{section}`" in body, (
            f"{FIDELITY_PASS_REL}: the rule that removes an added constraint "
            f"must name {section!r}: {body}"
        )
    assert "`Request`" in body, (
        f"{FIDELITY_PASS_REL}: the removal must keep the person's Request"
    )
    assert "unrelated" in body, (
        f"{FIDELITY_PASS_REL}: the removal must keep unrelated grounded content"
    )
    # The invention is nobody's suggestion: it is deleted, not parked in
    # `Not included (suggestions)`.
    assert "Not included" in body, (
        f"{FIDELITY_PASS_REL}: the removal rule must say an invented "
        "constraint is not moved to `Not included (suggestions)`"
    )


def check_fidelity_keeps_a_requested_quantity(plugin_dir: Path = PLUGIN_DIR) -> None:
    """Issue #1816 control case: a total the person stated stays, so the pass
    never reads as "delete every number"."""
    body = rule_matching(fidelity_rules(plugin_dir), "quantity the person")
    assert "exactly 17 lines" in body, (
        f"{FIDELITY_PASS_REL}: the requested-quantity rule must carry the "
        f"control case the person stated: {body}"
    )


def check_fidelity_keep_rule_is_scoped_to_the_removals(
    plugin_dir: Path = PLUGIN_DIR,
) -> None:
    """Issue #1816: the keep-as-is rule must not re-protect `Evidence`,
    `Assumptions` and `Decisions` against the removals."""
    body = rule_matching(fidelity_rules(plugin_dir), "kept as is")
    assert "except" in body, (
        f"{FIDELITY_PASS_REL}: the keep-as-is rule must be scoped to the "
        f"removals, otherwise it protects the invented constraint: {body}"
    )


def check_skill_writes_preserve_and_append_as_a_relative_change(
    plugin_dir: Path = PLUGIN_DIR,
) -> None:
    """Issue #1816: the draft keeps a repository observation out of the
    required outcome, expresses a preserve-and-append request as the relative
    change, and keeps a quantity the person stated."""
    flat = " ".join(read_plugin_file(plugin_dir, SKILL_REL).split())
    for phrase in (
        "repository observation",
        "preserve-and-append",
        "relative change",
        "quantity the person",
    ):
        assert phrase in flat, (
            f"{SKILL_REL}: missing {phrase!r}, so a repository observation "
            "can become a required outcome again (Issue #1816)"
        )


def test_fidelity_pass_removes_an_added_constraint_everywhere():
    check_fidelity_removes_an_added_constraint()


def test_fidelity_pass_keeps_a_quantity_the_person_requested():
    check_fidelity_keeps_a_requested_quantity()


def test_fidelity_pass_keep_rule_is_scoped_to_the_removals():
    check_fidelity_keep_rule_is_scoped_to_the_removals()


def test_skill_writes_preserve_and_append_as_a_relative_change():
    check_skill_writes_preserve_and_append_as_a_relative_change()


# --- One heading language for the whole draft (Issue #2433) ------------------

# The fidelity pass rewrites the body after the drafter, and its rules named
# the two sections it adds in English: a Chinese draft came back with the
# drafter's Chinese headings plus `## Not included (suggestions)` /
# `## Assumptions`. One sentence states the rule in both files, verbatim, so
# whichever step writes the body follows the same language.
HEADING_LANGUAGE_RULE = (
    "A section heading is written in the person's language, the same "
    "language as the body around it: one body never mixes a heading in one "
    "language with a heading in another. The English section names "
    "(`Not included (suggestions)`, `Assumptions` and the rest) name a "
    "section; they are never the heading text to copy into a body written "
    "in another language."
)


def check_heading_language_rule(plugin_dir: Path = PLUGIN_DIR) -> None:
    """Issue #2433: the skill and its fidelity pass state one heading-language
    rule, so the pass cannot mix English headings into a body written in
    another language."""
    for rel in (SKILL_REL, FIDELITY_PASS_REL):
        flat = " ".join(read_plugin_file(plugin_dir, rel).split())
        assert HEADING_LANGUAGE_RULE in flat, (
            f"{rel}: the heading-language rule is missing, so a Chinese draft "
            "can come back with `Not included (suggestions)` / "
            "`Assumptions` (Issue #2433)"
        )


def test_skill_and_fidelity_pass_keep_one_heading_language():
    check_heading_language_rule()


def test_fixture_fidelity_pass_without_the_heading_language_rule_fails(
    tmp_path,
):
    """Counter-proof: drop the rule from the fidelity pass and the check
    fails, so the assertion cannot become a no-op."""
    plugin_dir = write_skill_fixture(tmp_path, pass_text=(
        read_plugin_file(PLUGIN_DIR, FIDELITY_PASS_REL).replace(
            "never mixes a heading in one language with a heading in "
            "another", "may mix languages",
        )
    ))
    with pytest.raises(AssertionError):
        check_heading_language_rule(plugin_dir)


def test_fixture_skill_without_the_heading_language_rule_fails(tmp_path):
    """Counter-proof for the other file: the skill alone carrying the rule is
    not enough to keep the two steps in one language."""
    plugin_dir = write_skill_fixture(tmp_path, skill_text=(
        read_plugin_file(PLUGIN_DIR, SKILL_REL).replace(
            "never mixes a heading in one language with a heading in "
            "another", "may mix languages",
        )
    ))
    with pytest.raises(AssertionError):
        check_heading_language_rule(plugin_dir)


# --- A line citation needs visible evidence (Issue #1819) --------------------

# `Current state` requires file references. An exact line position is allowed
# only when visible repository evidence establishes it; an unnumbered read
# establishes no position, and a line the requested change would create is not
# a current-state citation. An evidenced citation and a quantity the person
# stated stay.
CITATION_EVIDENCE_PHRASES = (
    "with file references",
    "visible repository evidence",
    "unnumbered read establishes no position",
    "only exists after the requested change",
)


def check_skill_requires_evidence_for_a_line_citation(
    plugin_dir: Path = PLUGIN_DIR,
) -> None:
    """Issue #1819: `Current state` cites a file path, and cites an exact line
    position only with visible evidence; the unnumbered full-form requirement
    that invited unsupported precision is gone."""
    flat = " ".join(read_plugin_file(plugin_dir, SKILL_REL).split())
    assert "with file and line references" not in flat, (
        f"{SKILL_REL}: `Current state` must require file references, not a "
        "line reference an unnumbered read cannot support (Issue #1819)"
    )
    for phrase in CITATION_EVIDENCE_PHRASES:
        assert phrase in flat, (
            f"{SKILL_REL}: missing {phrase!r}, so an exact line citation "
            "without visible evidence can come back (Issue #1819)"
        )


def test_skill_requires_evidence_for_a_line_citation():
    check_skill_requires_evidence_for_a_line_citation()


def write_skill_fixture(
    tmp_path: Path,
    skill_text: str | None = None,
    pass_text: str | None = None,
) -> Path:
    """A fixture plugin folder holding the two skill files, so a counter-proof
    can break exactly one rule."""
    plugin_dir = tmp_path / "plugin"
    skill_dir = plugin_dir / "skills" / "write-ai-ready-issue"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        read_plugin_file(PLUGIN_DIR, SKILL_REL)
        if skill_text is None
        else skill_text,
        encoding="utf-8",
    )
    (skill_dir / "fidelity-pass.md").write_text(
        read_plugin_file(PLUGIN_DIR, FIDELITY_PASS_REL)
        if pass_text is None
        else pass_text,
        encoding="utf-8",
    )
    return plugin_dir


def test_fixture_fidelity_pass_without_the_removal_rule_fails(tmp_path):
    """Counter-proof: delete the added-constraint rule and the check fails, so
    the assertions cannot become no-ops."""
    pass_text = read_plugin_file(PLUGIN_DIR, FIDELITY_PASS_REL)
    pass_text = FIDELITY_RULE_RE.sub(
        lambda match: ""
        if "added constraint" in match.group(2).lower()
        else match.group(0),
        pass_text,
    )
    plugin_dir = write_skill_fixture(tmp_path, pass_text=pass_text)
    titles = [title.lower() for title in fidelity_rules(plugin_dir)]
    assert not any("added constraint" in title for title in titles), (
        "the counter-proof did not remove the added-constraint rule"
    )
    with pytest.raises(AssertionError):
        check_fidelity_removes_an_added_constraint(plugin_dir)


def test_fixture_skill_without_the_relative_change_rule_fails(tmp_path):
    """Counter-proof: drop the relative-change rule and the check fails."""
    skill_text = read_plugin_file(PLUGIN_DIR, SKILL_REL).replace(
        "preserve-and-append", "append"
    )
    plugin_dir = write_skill_fixture(tmp_path, skill_text=skill_text)
    with pytest.raises(AssertionError):
        check_skill_writes_preserve_and_append_as_a_relative_change(plugin_dir)


def test_fixture_skill_without_the_citation_evidence_rule_fails(tmp_path):
    """Counter-proof: drop the evidence requirement for a line citation and
    the check fails, so the assertion cannot become a no-op."""
    skill_text = read_plugin_file(PLUGIN_DIR, SKILL_REL).replace(
        "visible repository evidence", "the file"
    )
    plugin_dir = write_skill_fixture(tmp_path, skill_text=skill_text)
    with pytest.raises(AssertionError):
        check_skill_requires_evidence_for_a_line_citation(plugin_dir)


# --- One rule in both places: no commit line, Assumptions when a decision ---

# The engine's drafting rules and this skill state the same two rules
# (Issue #2148). The Issue body stays valid past the commit the agent read,
# so the skill no longer names one at the top of the full form — with it goes
# the fidelity pass's "the named commit ... is not changed". And an
# `Assumptions` section exists only when the agent took at least one
# decision: no decision, no section.
COMMIT_LINE_PHRASES = (
    "commit the agent read",
    "rev-parse HEAD",
    "named commit",
)
ASSUMPTIONS_ONLY_WITH_A_DECISION = (
    "only when the agent took at least one decision"
)


def check_skill_names_no_commit(plugin_dir: Path = PLUGIN_DIR) -> None:
    """Issue #2148: neither the skill nor its fidelity pass asks for a commit
    line or keeps one."""
    for name, rel in (("skill", SKILL_REL),
                      ("fidelity pass", FIDELITY_PASS_REL)):
        flat = " ".join(read_plugin_file(plugin_dir, rel).split())
        for phrase in COMMIT_LINE_PHRASES:
            assert phrase not in flat, (
                f"{rel}: the {name} still names a commit ({phrase!r}), but "
                "the Issue body stays valid past that commit (Issue #2148)"
            )


def check_skill_writes_assumptions_only_with_a_decision(
    plugin_dir: Path = PLUGIN_DIR,
) -> None:
    """Issue #2148: the skill and the engine's drafting rules agree — an
    `Assumptions` section appears only when at least one decision was taken."""
    flat = " ".join(read_plugin_file(plugin_dir, SKILL_REL).split())
    assert ASSUMPTIONS_ONLY_WITH_A_DECISION in flat, (
        f"{SKILL_REL}: missing {ASSUMPTIONS_ONLY_WITH_A_DECISION!r}, so "
        "every Issue body would carry an Assumptions section again "
        "(Issue #2148)"
    )
    assert "every assumption the agent made instead of asking" not in flat, (
        f"{SKILL_REL}: the unconditional Assumptions section is back "
        "(Issue #2148)"
    )


def test_skill_names_no_commit():
    check_skill_names_no_commit()


def test_skill_writes_assumptions_only_when_a_decision_was_taken():
    check_skill_writes_assumptions_only_with_a_decision()


def test_fixture_skill_naming_a_commit_fails(tmp_path):
    """Counter-proof: restore the commit line and the check fails."""
    skill_text = read_plugin_file(PLUGIN_DIR, SKILL_REL) + (
        "\nName the commit the agent read at the top of the full form: "
        "`git rev-parse HEAD`.\n"
    )
    plugin_dir = write_skill_fixture(tmp_path, skill_text=skill_text)
    with pytest.raises(AssertionError):
        check_skill_names_no_commit(plugin_dir)


def test_fixture_skill_with_an_unconditional_assumptions_section_fails(
    tmp_path,
):
    """Counter-proof: make the Assumptions section unconditional again and the
    check fails, so the assertion cannot become a no-op."""
    skill_text = read_plugin_file(PLUGIN_DIR, SKILL_REL).replace(
        ASSUMPTIONS_ONLY_WITH_A_DECISION,
        "it carries every assumption the agent made instead of asking",
    )
    plugin_dir = write_skill_fixture(tmp_path, skill_text=skill_text)
    with pytest.raises(AssertionError):
        check_skill_writes_assumptions_only_with_a_decision(plugin_dir)


# --- Counter-proof ------------------------------------------------------------


def test_fixture_copy_with_hooks_fails_the_no_hooks_assertion(tmp_path):
    fixture = tmp_path / "plugin"
    shutil.copytree(PLUGIN_DIR, fixture)
    hooks = fixture / "hooks"
    hooks.mkdir()
    (hooks / "hooks.json").write_text("{}", encoding="utf-8")
    with pytest.raises(AssertionError):
        check_no_forbidden_entries(fixture)


def test_fixture_copy_without_homepage_fails_the_homepage_assertion(tmp_path):
    fixture = tmp_path / "plugin"
    shutil.copytree(PLUGIN_DIR, fixture)
    manifest_path = fixture / MANIFEST_REL
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    del manifest["homepage"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_manifest_homepage(fixture)


def test_fixture_copy_without_author_url_ref_fails_the_author_assertion(tmp_path):
    fixture = tmp_path / "plugin"
    shutil.copytree(PLUGIN_DIR, fixture)
    manifest_path = fixture / MANIFEST_REL
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["author"]["url"] = "https://orbi.build/"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_manifest_author_url(fixture)


def test_fixture_copy_with_svg_outside_the_icon_path_fails_the_type_assertion(
    tmp_path,
):
    fixture = tmp_path / "plugin"
    shutil.copytree(PLUGIN_DIR, fixture)
    skill_dir = fixture / "skills" / "x"
    skill_dir.mkdir(parents=True)
    (skill_dir / "logo.svg").write_text("<svg/>", encoding="utf-8")
    with pytest.raises(AssertionError):
        check_allowed_file_types(fixture)


def test_fixture_agent_manifest_with_logo_key_fails_the_key_set_assertion(
    tmp_path,
):
    fixture = tmp_path / "plugin"
    shutil.copytree(PLUGIN_DIR, fixture)
    manifest_path = fixture / AGENT_MANIFEST_REL
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["logo"] = "icon.svg"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(AssertionError):
        check_agent_manifest_keys(fixture)


def test_fixture_skill_reading_the_working_tree_fails_the_default_branch_assertion(
    tmp_path,
):
    fixture = tmp_path / "plugin"
    shutil.copytree(PLUGIN_DIR, fixture)
    skill_path = fixture / SKILL_REL
    skill_path.write_text(
        skill_path.read_text(encoding="utf-8")
        + "\nRead `.github/orbi.toml` from the working tree.\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError):
        check_config_reads_from_default_branch(fixture)
