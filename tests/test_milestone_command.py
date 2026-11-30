"""In-ticket `/orbi milestone <version>` command (Issue #1290, #1922).

With `auto_next_milestone = false` the engine posts a confirmation ticket and
waits. The ticket used to tell a human to run `orbi milestone set` — which a
hosted sandbox tenant cannot do (no host access, no CLI). The ticket now
carries the command itself: a comment line `/orbi milestone vX.Y.Z` runs the
same three deterministic steps a maintainer would. The pre-#1922 spelling
`/milestone vX.Y.Z` stays a declared alias, so the old input keeps working
and those tests are kept beside the canonical-form ones.

The tests below drive the real entry points:
`ticket_command.process_commands` (parsing, authorization, receipts) and
`apply_milestone_command` (create milestone, open the release ticket from the
repository template, land `active_milestone`) against a stateful fake `gh`,
plus the idle-path wiring in `advance_active_milestone_on_idle`.
"""
import base64
import json
import logging
import re
from pathlib import Path
from unittest.mock import Mock

import pytest

import orbi.runner as runner
import orbi.repo_config as repo_config
from orbi import config as config_domain
from orbi import milestone
from orbi import milestone_command
from orbi import release
from orbi import ticket_command
from orbi.delivery_labels import READY_LABEL, RELEASE_LABEL
from orbi.release_declaration import parse_release_declaration
from orbi.repo_config import RepoPolicy

from tests.fakes.milestone_gh import FakeMilestoneGh
from tests.seam import seam

ROOT = Path(__file__).resolve().parent.parent
# The URL one faked `gh issue create` prints; the adapter parses its number
# (Issue #2394).
CREATE_URL = "https://github.com/owner/repo/issues/501"
REAL_TEMPLATE = (ROOT / ".github" / "release-ticket-template.md").read_text(
    encoding="utf-8",
)


@pytest.fixture(autouse=True)
def _repository_permissions(monkeypatch):
    """Issue #1806: the in-ticket command decision reads the author's
    REPOSITORY PERMISSION, so these tests state who can write.

    `alice` (the default author of these tickets' comments) and the
    self-hosted runner login can write; `outsider` cannot. A test that
    needs another answer patches the read itself (a later
    `monkeypatch` wins).
    """
    grants = {"alice": "admin", "orbi-build": "admin", "orbi-build[bot]": "write"}
    monkeypatch.setattr(
        seam, "repository_permission",
        lambda login, *, repo: grants.get(login, "none"),
    )
    monkeypatch.setattr(
        seam, "authenticated_github_login", lambda: "orbi-other-bot[bot]",
    )


def _comment(body, *, login="alice", association="MEMBER", cid=1, url=None):
    comment = {
        "id": cid,
        "body": body,
        "author": {"login": login},
        "authorAssociation": association,
        "createdAt": "2026-09-15T00:00:00Z",
    }
    if url is not None:
        comment["url"] = url
    return comment


def _confirmation(candidate_titles):
    """The context the milestone confirmation flow supplies (Issue #1939).

    The milestone command runs only inside its own confirmation flow, so the
    command declares those keys as required context; a test that drives
    selection directly states them the way that flow does.
    """
    return {
        "candidate_titles": candidate_titles,
        "config_path": Path("/nope"),
        "policy": None,
        "policy_path": ".github/orbi.toml",
        "base_branch": "main",
        "dispatch_label": READY_LABEL,
        "version_file": None,
    }


# --- matching rules ------------------------------------------------------


def test_command_matches_any_line_not_only_the_comment_start():
    assert ticket_command.parse_commands(
        "first line\n\nplease run this:\n/milestone v0.5.41\nthanks",
        milestone_command.MILESTONE_COMMAND,
    ) == ["v0.5.41"]


def test_command_allows_trailing_arguments_and_whitespace():
    assert ticket_command.parse_commands("/milestone\tv0.5.41  ", milestone_command.MILESTONE_COMMAND) == [
        "v0.5.41"
    ]


def test_quoted_reply_does_not_trigger():
    # GitHub's "Quote reply" prefixes every quoted line with `>`, which
    # pushes `/` off the line start.
    assert ticket_command.parse_commands("> /milestone v0.5.41", milestone_command.MILESTONE_COMMAND) == []
    assert ticket_command.parse_commands(">\t/milestone v0.5.41", milestone_command.MILESTONE_COMMAND) == []


def test_fenced_code_blocks_do_not_trigger():
    assert ticket_command.parse_commands(
        "how to advance:\n```\n/milestone v0.5.41\n```\n",
        milestone_command.MILESTONE_COMMAND,
    ) == []
    assert ticket_command.parse_commands(
        "~~~\n/milestone v0.5.41\n~~~",
        milestone_command.MILESTONE_COMMAND,
    ) == []
    assert ticket_command.parse_commands(
        "```bash\n/milestone v0.5.41\n```",
        milestone_command.MILESTONE_COMMAND,
    ) == []


def test_a_real_command_after_a_fenced_example_still_triggers():
    assert ticket_command.parse_commands(
        "example:\n```\n/milestone v0.5.40\n```\n/milestone v0.5.41",
        milestone_command.MILESTONE_COMMAND,
    ) == ["v0.5.41"]


def test_inline_code_span_does_not_trigger():
    assert ticket_command.parse_commands("use `/milestone v0.5.41`", milestone_command.MILESTONE_COMMAND) == []


def test_a_malformed_command_line_is_reported_not_ignored():
    # A `/milestone` line that carries no single version is still a command
    # attempt: it is parsed as `None` so its author gets a readable reason.
    assert ticket_command.parse_commands("/milestone", milestone_command.MILESTONE_COMMAND) == [None]
    # An indented line is never a command (it may be an indented code block).
    assert ticket_command.parse_commands("  /milestone  ", milestone_command.MILESTONE_COMMAND) == []
    assert ticket_command.parse_commands(
        "/milestone v0.5.41 v0.6.0",
        milestone_command.MILESTONE_COMMAND,
    ) == [None]
    # A different word after the slash is not this command.
    assert ticket_command.parse_commands("/milestones v0.5.41", milestone_command.MILESTONE_COMMAND) == []


def test_select_rejects_a_malformed_command_with_a_readable_reason():
    comments = [_comment("/milestone")]
    target, rejections = ticket_command.select_command(
        comments, milestone_command.MILESTONE_COMMAND, repo="owner/repo",
        **_confirmation(["v0.5.41"]),
    )
    assert target is None
    assert len(rejections) == 1
    assert rejections[0][1] is None
    assert "malformed" in rejections[0][2]
    assert "`/orbi milestone <version>`" in rejections[0][2]


def test_non_string_or_empty_bodies_are_ignored():
    assert ticket_command.parse_commands(None, milestone_command.MILESTONE_COMMAND) == []
    assert ticket_command.parse_commands("", milestone_command.MILESTONE_COMMAND) == []
    assert ticket_command.parse_commands(123, milestone_command.MILESTONE_COMMAND) == []


# --- one /orbi prefix, the old spelling kept as an alias (Issue #1922) ----


def test_the_canonical_form_is_orbi_milestone():
    assert ticket_command.parse_commands(
        "please run this:\n/orbi milestone v1.2.3",
        milestone_command.MILESTONE_COMMAND,
    ) == ["v1.2.3"]
    assert ticket_command.parse_commands(
        "/ORBI MILESTONE v1.2.3", milestone_command.MILESTONE_COMMAND,
    ) == ["v1.2.3"]
    # The same quoting/fence rules as the alias.
    assert ticket_command.parse_commands(
        "> /orbi milestone v1.2.3", milestone_command.MILESTONE_COMMAND,
    ) == []
    assert ticket_command.parse_commands(
        "```\n/orbi milestone v1.2.3\n```", milestone_command.MILESTONE_COMMAND,
    ) == []
    # ... and the same one-argument rule.
    assert ticket_command.parse_commands(
        "/orbi milestone", milestone_command.MILESTONE_COMMAND,
    ) == [None]
    assert ticket_command.parse_commands(
        "/orbi milestone v1.2.3 v1.2.4", milestone_command.MILESTONE_COMMAND,
    ) == [None]


def test_the_old_spelling_is_a_declared_alias_of_the_same_command():
    spec = milestone_command.MILESTONE_COMMAND
    assert spec.subcommand == "milestone"
    assert spec.aliases == ("milestone",)
    assert ticket_command.parse_commands(
        "/milestone v1.2.3", spec,
    ) == ["v1.2.3"]
    assert ticket_command.parse_commands(
        "/orbi milestone v1.2.3", spec,
    ) == ["v1.2.3"]
    # Receipts show the canonical form, never the alias.
    assert spec.command_text("v1.2.3") == "/orbi milestone v1.2.3"


def test_an_unknown_orbi_subcommand_is_an_unrelated_comment():
    assert ticket_command.parse_commands(
        "/orbi accept v1.2.3", milestone_command.MILESTONE_COMMAND,
    ) == []
    assert ticket_command.parse_commands(
        "/orbi milestone-extra v1.2.3", milestone_command.MILESTONE_COMMAND,
    ) == []


# --- selection ------------------------------------------------------------


def test_select_requires_write_permission_and_reports_the_reason():
    comments = [_comment(
        "/milestone v0.5.41", login="outsider", association="NONE",
    )]
    target, rejections = ticket_command.select_command(
        comments, milestone_command.MILESTONE_COMMAND, repo="owner/repo",
        **_confirmation(["v0.5.41"]),
    )
    assert target is None
    assert len(rejections) == 1
    assert "no write permission" in rejections[0][2]
    assert rejections[0][1] == "v0.5.41"


def test_select_rejects_a_version_outside_the_candidate_set():
    comments = [_comment("/milestone v9.9.9")]
    target, rejections = ticket_command.select_command(
        comments, milestone_command.MILESTONE_COMMAND, repo="owner/repo",
        **_confirmation(["v0.5.41", "v0.6.0"]),
    )
    assert target is None
    assert "not an open milestone above the current one" in rejections[0][2]
    assert "v0.5.41, v0.6.0" in rejections[0][2]


def test_select_reports_an_empty_candidate_set_readably():
    _target, rejections = ticket_command.select_command(
        [_comment("/milestone v0.5.41")], milestone_command.MILESTONE_COMMAND,
        repo="owner/repo", **_confirmation([]),
    )
    assert "(none)" in rejections[0][2]


def test_select_skips_a_runner_marker_comment_silently():
    # The bot must never trigger itself off its own output; a silent skip is
    # what keeps that from becoming a rejection loop. The `<!-- orbi` marker
    # — not the author login — is the signal (Issue #1460).
    comments = [_comment(
        "<!-- orbi:run=deadbeef -->\n/milestone v0.5.41",
        login="orbi-build[bot]", association="NONE",
    )]
    target, rejections = ticket_command.select_command(
        comments, milestone_command.MILESTONE_COMMAND, repo="owner/repo",
        **_confirmation(["v0.5.41"]),
    )
    assert target is None
    assert rejections == []


def test_select_applies_a_command_from_the_runners_own_login():
    # Self-hosted: the Runner authenticates as the maintainer's own account.
    # A plain `/milestone` comment with no marker is a real, trusted command,
    # not Runner output (Issue #1460).
    comments = [_comment(
        "/milestone v0.5.41", login="orbi-build", association="MEMBER",
    )]
    target, rejections = ticket_command.select_command(
        comments, milestone_command.MILESTONE_COMMAND, repo="owner/repo",
        **_confirmation(["v0.5.41"]),
    )
    assert rejections == []
    assert target is not None and target[1] == "v0.5.41"


def test_select_ignores_a_runner_comment_quoting_the_command():
    comments = [_comment(
        "<!-- orbi:run=deadbeef -->\n"
        "progress: the ticket now carries\n"
        "/milestone v0.5.41\n",
        login="orbi-build", association="MEMBER",
    )]
    target, rejections = ticket_command.select_command(
        comments, milestone_command.MILESTONE_COMMAND, repo="owner/repo",
        **_confirmation(["v0.5.41"]),
    )
    assert target is None
    assert rejections == []


def test_select_accepts_a_trusted_author():
    comments = [_comment("/milestone v0.5.41")]
    target, rejections = ticket_command.select_command(
        comments, milestone_command.MILESTONE_COMMAND, repo="owner/repo",
        **_confirmation(["v0.5.41"]),
    )
    assert rejections == []
    assert target is not None
    assert target[1] == "v0.5.41"


def test_select_lets_the_last_command_win():
    comments = [
        _comment("/milestone v0.5.41", cid=1),
        _comment("/milestone v0.6.0", cid=2),
    ]
    target, rejections = ticket_command.select_command(
        comments, milestone_command.MILESTONE_COMMAND, repo="owner/repo",
        **_confirmation(["v0.5.41", "v0.6.0"]),
    )
    assert rejections == []
    assert target is not None and target[1] == "v0.6.0"
    assert target[0]["id"] == 2


def test_select_lets_a_later_bad_command_shadow_an_earlier_good_one():
    comments = [
        _comment("/milestone v0.5.41", cid=1),
        _comment("/milestone v9.9.9", cid=2),
    ]
    target, rejections = ticket_command.select_command(
        comments, milestone_command.MILESTONE_COMMAND, repo="owner/repo",
        **_confirmation(["v0.5.41"]),
    )
    assert target is None
    assert len(rejections) == 1 and rejections[0][1] == "v9.9.9"


def test_select_ignores_non_comment_entries():
    target, rejections = ticket_command.select_command(
        ["not-a-dict", None], milestone_command.MILESTONE_COMMAND,
        repo="owner/repo", **_confirmation(["v0.5.41"]),
    )
    assert target is None and rejections == []


# --- rendering the release ticket ----------------------------------------


def test_render_replaces_every_placeholder_and_drops_judgement_sections():
    body = milestone_command.render_release_ticket(
        REAL_TEMPLATE, version="v0.5.41", base_branch="main",
        version_file="pyproject.toml",
    )
    assert "vX.Y.Z" not in body
    assert "## Background" not in body
    assert "## Not included in this release" not in body
    assert "Release section reference" not in body
    assert body.count("```") == 0
    declaration = parse_release_declaration(body)
    assert declaration["version"] == "v0.5.41"
    assert declaration["scope_from_milestone"] == "v0.5.41"
    assert declaration["base_branch"] == "main"
    assert declaration["version_file"] == "pyproject.toml"


def test_render_replaces_an_existing_placeholder_version_file_line():
    template = (
        "## Release\n\n"
        "- version: vX.Y.Z\n"
        "- base_branch: main\n"
        "- scope_from_milestone: vX.Y.Z\n"
        "- version_file: pyproject.toml\n"
    )
    body = milestone_command.render_release_ticket(
        template, version="v0.5.41", base_branch="main",
        version_file="package.json",
    )
    assert "pyproject.toml" not in body
    assert parse_release_declaration(body) == {
        "version": "v0.5.41",
        "base_branch": "main",
        "scope": [],
        "scope_from_milestone": "v0.5.41",
        "version_file": "package.json",
    }


def test_set_release_version_file_appends_when_the_block_is_absent():
    assert milestone_command._set_release_version_file(
        "just prose\n", "Cargo.toml",
    ) == "just prose\n- version_file: Cargo.toml\n"


def test_set_release_version_file_stays_inside_the_release_block():
    # A repository template may carry sections after `## Release`; the
    # field belongs to the machine-readable block, not to the last line.
    template = (
        "## Release\n\n"
        "- version: v0.5.41\n"
        "- base_branch: main\n\n"
        "## Notes\n\n"
        "- for maintainers\n"
    )
    assert milestone_command._set_release_version_file(template, "Cargo.toml") == (
        "## Release\n\n"
        "- version: v0.5.41\n"
        "- base_branch: main\n"
        "- version_file: Cargo.toml\n\n"
        "## Notes\n\n"
        "- for maintainers\n"
    )


def test_render_drops_the_judgement_sections_of_a_stale_template():
    # A repository whose template predates this change still carries the
    # two judgement sections; they are dropped, not merely left empty.
    template = (
        "## Preconditions\n\n- x\n\n"
        "## Background\n\nA hand-written reason.\n\n"
        "## Not included in this release\n\n- #1 deliberately out\n\n"
        "## Release\n\n- version: vX.Y.Z\n- base_branch: main\n"
        "- scope_from_milestone: vX.Y.Z\n"
    )
    body = milestone_command.render_release_ticket(
        template, version="v0.5.41", base_branch="main",
        version_file="pyproject.toml",
    )
    assert "A hand-written reason." not in body
    assert "#1 deliberately out" not in body
    assert "## Background" not in body
    assert "## Not included in this release" not in body
    assert "## Preconditions" in body and "- x" in body
    assert parse_release_declaration(body)["version"] == "v0.5.41"


def test_render_falls_back_to_the_builtin_field_set_without_a_template():
    body = milestone_command.render_release_ticket(
        None, version="v9.9.9", base_branch="release/1.x",
        version_file="package.json",
    )
    assert "no `.github/release-ticket-template.md`" in body
    assert "vX.Y.Z" not in body
    declaration = parse_release_declaration(body)
    assert declaration["version"] == "v9.9.9"
    assert declaration["base_branch"] == "release/1.x"
    assert declaration["scope_from_milestone"] == "v9.9.9"
    assert declaration["version_file"] == "package.json"


def test_read_release_ticket_template_decodes_the_contents_api(monkeypatch):
    payload = base64.b64encode(REAL_TEMPLATE.encode("utf-8")).decode("ascii")

    def fake_read(command, **kwargs):
        assert command == [
            "gh", "api",
            "repos/owner/repo/contents/.github/release-ticket-template.md"
            "?ref=main",
        ]
        return json.dumps({"content": payload})

    monkeypatch.setattr(seam, "run_gh_read_command", fake_read)
    assert milestone_command._read_release_ticket_template("owner/repo", "main") == (
        REAL_TEMPLATE
    )


@pytest.mark.parametrize("payload", [
    "not json",
    json.dumps({"content": None}),
    json.dumps({"content": "not base64!"}),
    json.dumps(["no", "object"]),
])
def test_read_release_ticket_template_fails_soft(monkeypatch, payload):
    monkeypatch.setattr(
        seam, "run_gh_read_command", lambda command, **kwargs: payload,
    )
    assert milestone_command._read_release_ticket_template("owner/repo", "main") is None


def test_read_release_ticket_template_fails_soft_on_command_error(monkeypatch):
    def fail(command, **kwargs):
        raise RuntimeError("gh unavailable")

    monkeypatch.setattr(seam, "run_gh_read_command", fail)
    assert milestone_command._read_release_ticket_template("owner/repo", "main") is None


def test_detect_version_file_picks_the_first_known_root_file(monkeypatch):
    def fake_read(command, **kwargs):
        assert command == [
            "gh", "api", "repos/owner/repo/git/trees/main",
        ]
        return json.dumps({"tree": [
            {"path": "README.md"},
            {"path": "package.json"},
            {"path": "pyproject.toml"},
        ]})

    monkeypatch.setattr(seam, "run_gh_read_command", fake_read)
    assert milestone_command._detect_version_file("owner/repo", "main") == "pyproject.toml"


@pytest.mark.parametrize("payload", [
    "not json",
    json.dumps({"tree": "nope"}),
])
def test_detect_version_file_reports_a_failed_read(monkeypatch, payload):
    """Issue #2402: an unreadable response is a read failure, not "no file"."""
    monkeypatch.setattr(
        seam, "run_gh_read_command", lambda command, **kwargs: payload,
    )
    with pytest.raises(RuntimeError) as raised:
        milestone_command._detect_version_file("owner/repo", "main")
    assert str(raised.value).startswith("version_file_read_failed")
    assert "version_file_unresolved" not in str(raised.value)


def test_detect_version_file_reports_a_failed_command(monkeypatch):
    def fail(command, **kwargs):
        raise RuntimeError("HTTP 503: server error")

    monkeypatch.setattr(seam, "run_gh_read_command", fail)
    with pytest.raises(RuntimeError) as raised:
        milestone_command._detect_version_file("owner/repo", "main")
    assert str(raised.value).startswith("version_file_read_failed")
    assert "HTTP 503" in str(raised.value)


@pytest.mark.parametrize("tree", [
    [{"path": "README.md"}],
    ["not-a-dict", {"path": 3}],
])
def test_detect_version_file_returns_none_for_a_tree_without_a_known_file(
    monkeypatch, tree,
):
    monkeypatch.setattr(
        seam, "run_gh_read_command",
        lambda command, **kwargs: json.dumps({"tree": tree}),
    )
    assert milestone_command._detect_version_file("owner/repo", "main") is None


@pytest.mark.parametrize("tree", [
    ("pyproject.toml", "package.json"),
    ("README.md", "package.json"),
    ("README.md", "Cargo.toml"),
])
def test_release_path_and_milestone_detect_the_same_version_file(
    monkeypatch, tree,
):
    """Issue #2402 acceptance 1: one rule, whichever way the tree is read."""
    monkeypatch.setattr(
        seam, "run_gh_read_command",
        lambda command, **kwargs: json.dumps({
            "tree": [{"path": path} for path in tree],
        }),
    )
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: "".join(f"{path}\n" for path in tree),
    )
    config = Mock(base_branch="main", repositories=[])
    declaration = release.resolve_release_declaration(
        {"milestone": {"title": "v0.5.8"}}, {}, config, "owner/repo",
        Path("/repo"), "abc123",
    )
    assert milestone_command._detect_version_file(
        "owner/repo", "main",
    ) == declaration["version_file"]


# --- the three steps ------------------------------------------------------


def test_ensure_command_milestone_creates_a_missing_one(monkeypatch):
    calls = []
    monkeypatch.setattr(
        seam, "list_milestones", lambda repo, **kwargs: [{"title": "v0.5.40"}],
    )
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: calls.append(command) or "",
    )
    milestone_command._ensure_command_milestone("owner/repo", "v0.5.41")
    assert calls == [[
        "gh", "api", "--method", "POST", "repos/owner/repo/milestones",
        "-f", "title=v0.5.41",
    ]]


def test_ensure_command_milestone_leaves_an_existing_one_alone(monkeypatch):
    calls = []
    monkeypatch.setattr(
        seam, "list_milestones",
        lambda repo, **kwargs: [{"title": "v0.5.41", "description": "keep me"}],
    )
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: calls.append(command) or "",
    )
    milestone_command._ensure_command_milestone("owner/repo", "v0.5.41")
    assert calls == []


def test_ensure_release_ticket_creates_one_with_both_labels(monkeypatch):
    created = []
    monkeypatch.setattr(seam, "list_issues", lambda repo, **kwargs: [])
    monkeypatch.setattr(
        seam, "run_gh_read_command",
        lambda command, **kwargs: json.dumps({
            "content": base64.b64encode(REAL_TEMPLATE.encode()).decode(),
        }),
    )
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: created.append(command) or CREATE_URL,
    )
    milestone_command._ensure_command_release_ticket(
        "owner/repo", "v0.5.41", base_branch="main",
        dispatch_label=READY_LABEL, version_file="pyproject.toml",
    )
    assert len(created) == 1
    command = created[0]
    assert command == [
        "gh", "issue", "create", "--repo", "owner/repo",
        "--title", "release v0.5.41",
        "--body", command[command.index("--body") + 1],
        "--label", RELEASE_LABEL,
        "--label", READY_LABEL,
        "--milestone", "v0.5.41",
    ]
    body = command[command.index("--body") + 1]
    assert body.count("```") == 0
    assert "- version: v0.5.41" in body
    assert "- version_file: pyproject.toml" in body
    assert parse_release_declaration(body)["version"] == "v0.5.41"


def test_ensure_release_ticket_skips_when_one_already_covers_the_milestone(
    monkeypatch,
):
    created = []
    monkeypatch.setattr(
        seam, "list_issues", lambda repo, **kwargs: [{"number": 7}],
    )
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: created.append(command) or CREATE_URL,
    )
    milestone_command._ensure_command_release_ticket(
        "owner/repo", "v0.5.41", base_branch="main",
        dispatch_label=READY_LABEL, version_file="pyproject.toml",
    )
    assert created == []


def test_ensure_release_ticket_detects_the_version_file_when_unset(monkeypatch):
    created = []

    def fake_read(command, **kwargs):
        if "/contents/" in command[2]:
            return json.dumps({
                "content": base64.b64encode(REAL_TEMPLATE.encode()).decode(),
            })
        return json.dumps({"tree": [{"path": "package.json"}]})

    monkeypatch.setattr(seam, "list_issues", lambda repo, **kwargs: [])
    monkeypatch.setattr(seam, "run_gh_read_command", fake_read)
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: created.append(command) or CREATE_URL,
    )
    milestone_command._ensure_command_release_ticket(
        "owner/repo", "v0.5.41", base_branch="main",
        dispatch_label=READY_LABEL, version_file=None,
    )
    body = created[0][created[0].index("--body") + 1]
    assert "- version_file: package.json" in body


def test_ensure_release_ticket_refuses_to_guess_the_version_file(monkeypatch):
    """Issue #1307: detection None and nothing configured must not guess."""
    monkeypatch.setattr(seam, "list_issues", lambda repo, **kwargs: [])
    monkeypatch.setattr(
        seam, "run_gh_read_command",
        lambda command, **kwargs: json.dumps({
            "tree": [{"path": "README.md"}],
        }),
    )
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: pytest.fail("no issue may be created"),
    )
    with pytest.raises(RuntimeError) as raised:
        milestone_command._ensure_command_release_ticket(
            "owner/repo", "v0.5.41", base_branch="main",
            dispatch_label=READY_LABEL, version_file=None,
        )
    reason = str(raised.value)
    assert reason.startswith("version_file_unresolved")
    assert ".github/orbi.toml" in reason
    assert '"none"' in reason


def test_ensure_release_ticket_uses_a_configured_version_file_without_detecting(
    monkeypatch,
):
    created = []
    reads = []

    def fake_read(command, **kwargs):
        reads.append(command)
        return json.dumps({
            "content": base64.b64encode(REAL_TEMPLATE.encode()).decode(),
        })

    monkeypatch.setattr(seam, "list_issues", lambda repo, **kwargs: [])
    monkeypatch.setattr(seam, "run_gh_read_command", fake_read)
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: created.append(command) or CREATE_URL,
    )
    milestone_command._ensure_command_release_ticket(
        "owner/repo", "v0.5.41", base_branch="main",
        dispatch_label=READY_LABEL, version_file="Cargo.toml",
    )
    body = created[0][created[0].index("--body") + 1]
    assert "- version_file: Cargo.toml" in body
    assert not any("/git/trees/" in command[2] for command in reads)


def test_no_release_ticket_default_version_file_fallback_remains():
    source = (
        ROOT / "src" / "orbi" / "milestone_command.py"
    ).read_text(encoding="utf-8")
    assert "DEFAULT_VERSION_FILE" not in source


def test_ensure_release_ticket_uses_the_builtin_set_without_a_template(
    monkeypatch,
):
    created = []

    def fake_read(command, **kwargs):
        raise RuntimeError("404")

    monkeypatch.setattr(seam, "list_issues", lambda repo, **kwargs: [])
    monkeypatch.setattr(seam, "run_gh_read_command", fake_read)
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: created.append(command) or CREATE_URL,
    )
    milestone_command._ensure_command_release_ticket(
        "owner/repo", "v0.5.41", base_branch="main",
        dispatch_label=READY_LABEL, version_file="pyproject.toml",
    )
    body = created[0][created[0].index("--body") + 1]
    assert "no `.github/release-ticket-template.md`" in body
    assert parse_release_declaration(body)["version"] == "v0.5.41"


def test_write_policy_active_milestone_puts_the_rewritten_file(monkeypatch):
    original = 'source_repos = ["owner/repo"]\nactive_milestone = "v0.5.40"\n'
    reads = []
    writes = []

    def fake_read(command, **kwargs):
        reads.append(command)
        return json.dumps({
            "sha": "deadbeef",
            "content": base64.b64encode(original.encode()).decode(),
        })

    monkeypatch.setattr(seam, "run_gh_read_command", fake_read)
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: writes.append(command) or "",
    )
    milestone_command._write_policy_active_milestone(
        "owner/repo", ".github/orbi.toml", "v0.5.41",
    )
    # The blob and the commit address the SAME branch: the read carries no
    # `?ref=` (the engine reads the policy from the repository's default
    # branch tip, `read_repo_config`) and the PUT names no `branch`, so the
    # sha always pins the blob of the branch being updated. Naming the
    # delivery base branch here would pin a sha from another branch whenever
    # the two differ.
    assert reads == [[
        "gh", "api", "repos/owner/repo/contents/.github/orbi.toml",
    ]]
    command = writes[0]
    message = command[command.index("-f") + 1]
    content = next(item for item in command if item.startswith("content="))
    assert message == "message=chore: set active_milestone to v0.5.41"
    assert command == [
        "gh", "api", "--method", "PUT",
        "repos/owner/repo/contents/.github/orbi.toml",
        "-f", message,
        "-f", content,
        "-f", "sha=deadbeef",
    ]
    assert base64.b64decode(content[len("content="):]).decode() == (
        'source_repos = ["owner/repo"]\nactive_milestone = "v0.5.41"\n'
    )
    assert "sha=deadbeef" in command
    assert not any(item.startswith("branch=") for item in command)


@pytest.mark.parametrize("payload,reason", [
    ("not json", "unreadable JSON"),
    (json.dumps({"content": None}), "no file content"),
    (json.dumps({"content": base64.b64encode(b"x").decode()}), "no blob sha"),
    (json.dumps({"sha": "", "content": base64.b64encode(b"x").decode()}),
     "no blob sha"),
])
def test_write_policy_active_milestone_fails_loudly(monkeypatch, payload, reason):
    writes = []
    monkeypatch.setattr(
        seam, "run_gh_read_command", lambda command, **kwargs: payload,
    )
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: writes.append(command) or "",
    )
    with pytest.raises(RuntimeError, match=reason):
        milestone_command._write_policy_active_milestone(
            "owner/repo", ".github/orbi.toml", "v0.5.41",
        )
    assert writes == []


def test_land_active_milestone_writes_the_repository_policy(monkeypatch):
    landed = []
    monkeypatch.setattr(
        seam, "_write_policy_active_milestone",
        lambda *args, **kwargs: landed.append((args, kwargs)),
    )
    milestone_command._land_active_milestone(
        "owner/repo", "v0.5.41",
        policy=RepoPolicy(active_milestone="v0.5.40"),
        policy_path=".github/orbi.toml", config_path=Path("/nope/orbi.toml"),
    )
    assert landed == [(("owner/repo", ".github/orbi.toml", "v0.5.41"), {})]


def test_land_active_milestone_writes_the_host_config_without_policy(tmp_path):
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    milestone_command._land_active_milestone(
        "owner/repo", "v0.5.41", policy=None,
        policy_path=".github/orbi.toml", config_path=config,
    )
    assert config.read_text() == 'active_milestone = "v0.5.41"\n'


def test_land_active_milestone_falls_back_to_host_config_for_a_partial_policy(
    tmp_path,
):
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    milestone_command._land_active_milestone(
        "owner/repo", "v0.5.41", policy=RepoPolicy(dispatch_label="ai-ready"),
        policy_path=".github/orbi.toml", config_path=config,
    )
    assert config.read_text() == 'active_milestone = "v0.5.41"\n'


def test_apply_milestone_command_names_the_failing_step(monkeypatch):
    completed = []

    def ok(step):
        completed.append(step)

    monkeypatch.setattr(
        seam, "_ensure_command_milestone",
        lambda repo, version: ok("milestone"),
    )

    def fail_ticket(repo, version, **kwargs):
        raise RuntimeError("template unreadable")

    monkeypatch.setattr(
        seam, "_ensure_command_release_ticket", fail_ticket,
    )
    monkeypatch.setattr(
        seam, "_land_active_milestone",
        lambda *args, **kwargs: ok("active_milestone"),
    )
    with pytest.raises(ticket_command.TicketCommandError) as raised:
        milestone_command.apply_milestone_command(
            "owner/repo", "v0.5.41", config_path=Path("/nope"),
            policy=None, policy_path=".github/orbi.toml", base_branch="main",
            dispatch_label=READY_LABEL, version_file=None,
        )
    assert raised.value.step == "release ticket"
    assert raised.value.reason == "template unreadable"
    # The successful first step is NOT rolled back, and the third never ran.
    assert completed == ["milestone"]


def test_apply_milestone_command_reports_unresolved_version_file(monkeypatch):
    """Issue #1307: the wrapped failure names the step and the fix."""
    monkeypatch.setattr(
        seam, "_ensure_command_milestone", lambda repo, version: None,
    )
    monkeypatch.setattr(
        seam, "_land_active_milestone", lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(seam, "list_issues", lambda repo, **kwargs: [])
    monkeypatch.setattr(
        seam, "run_gh_read_command",
        lambda command, **kwargs: json.dumps({
            "tree": [{"path": "README.md"}],
        }),
    )
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: pytest.fail("no issue may be created"),
    )
    with pytest.raises(ticket_command.TicketCommandError) as raised:
        milestone_command.apply_milestone_command(
            "owner/repo", "v0.5.41", config_path=Path("/nope"),
            policy=None, policy_path=".github/orbi.toml", base_branch="main",
            dispatch_label=READY_LABEL, version_file=None,
        )
    assert raised.value.step == "release ticket"
    assert raised.value.reason.startswith("version_file_unresolved")
    assert ".github/orbi.toml" in raised.value.reason
    assert '"none"' in raised.value.reason


def test_apply_milestone_command_reports_all_three_steps(monkeypatch):
    completed = []
    for name in (
        "_ensure_command_milestone", "_ensure_command_release_ticket",
        "_land_active_milestone",
    ):
        monkeypatch.setattr(
        seam, name,
            lambda *args, _name=name, **kwargs: completed.append(_name),
        )
    assert milestone_command.apply_milestone_command(
        "owner/repo", "v0.5.41", config_path=Path("/nope"),
        policy=None, policy_path=".github/orbi.toml", base_branch="main",
        dispatch_label=READY_LABEL, version_file=None,
    ) == [milestone_command._STEP_MILESTONE, milestone_command._STEP_RELEASE_TICKET,
          milestone_command._STEP_ACTIVE_MILESTONE]
    assert completed == [
        "_ensure_command_milestone", "_ensure_command_release_ticket",
        "_land_active_milestone",
    ]


# --- receipts -------------------------------------------------------------


def test_identity_helpers_reject_unreadable_input():
    assert ticket_command.comment_author_login(None) is None
    assert ticket_command.comment_author_login("just a body") is None
    assert ticket_command.is_runner_comment(None) is False
    assert ticket_command.is_runner_comment({"body": "/milestone v0.5.41"}) is False
    assert ticket_command.is_runner_comment(
        {"body": "<!-- orbi:run=deadbeef -->"},
    ) is True


def _receipt_body(posts, index=0):
    return posts[index][posts[index].index("--body") + 1]


def test_process_posts_one_reason_per_rejected_command(monkeypatch):
    comments = [_comment(
        "/milestone v9.9.9", login="outsider", association="NONE", cid=11,
        url="https://github.com/owner/repo/issues/436#issuecomment-11",
    )]
    posts = []
    monkeypatch.setattr(seam, "issue_comments", lambda number, repo: comments)
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: posts.append(command) or "",
    )
    ticket_command.process_commands(
        "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND], candidate_titles=["v0.5.41"], config_path=Path("/nope"),
        policy=None, policy_path=".github/orbi.toml", base_branch="main",
        dispatch_label=READY_LABEL, version_file=None,
    )
    assert len(posts) == 1
    assert posts[0] == [
        "gh", "issue", "comment", "436", "--repo", "owner/repo",
        "--body", _receipt_body(posts),
    ]
    body = _receipt_body(posts)
    assert "not applied" in body
    assert "no write permission" in body
    assert (
        "- command comment: https://github.com/owner/repo/issues/436#issuecomment-11"
        in body
    )
    assert "<!-- orbi-milestone-command-rejected comment=11 -->" in body
    # A receipt must never re-trigger the parser itself.
    assert ticket_command.parse_commands(body, milestone_command.MILESTONE_COMMAND) == []


def test_rejected_receipts_name_the_comment_without_an_id(monkeypatch):
    # A comment read from the API may carry only a url, or neither id nor
    # url; the receipt must still name the exact comment it answers.
    comments = [
        {
            "body": "/milestone v9.9.9",
            "author": {"login": "outsider"},
            "authorAssociation": "NONE",
            "createdAt": "2026-09-15T01:00:00Z",
        },
        {
            "id": 0,
            "url": "https://github.com/owner/repo/issues/436#issuecomment-7",
            "body": "/milestone v9.9.9",
            "author": {"login": "outsider"},
            "authorAssociation": "NONE",
            "createdAt": "2026-09-15T02:00:00Z",
        },
    ]
    posts = []
    monkeypatch.setattr(seam, "issue_comments", lambda number, repo: comments)
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: posts.append(command) or "",
    )
    ticket_command.process_commands(
        "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND], candidate_titles=["v0.5.41"], config_path=Path("/nope"),
        policy=None, policy_path=".github/orbi.toml", base_branch="main",
        dispatch_label=READY_LABEL, version_file=None,
    )
    assert len(posts) == 2
    bodies = [_receipt_body(posts, index) for index in range(len(posts))]
    assert "comment=outsider@2026-09-15T01:00:00Z" in bodies[0]
    assert "comment by @outsider at 2026-09-15T01:00:00Z" in bodies[0]
    assert (
        "comment=https://github.com/owner/repo/issues/436#issuecomment-7"
        in bodies[1]
    )
    assert "https://github.com/owner/repo/issues/436#issuecomment-7" in bodies[1]


def test_process_answers_a_malformed_command_on_the_ticket(monkeypatch):
    comments = [_comment("/milestone v0.5.41 extra")]
    posts = []
    monkeypatch.setattr(seam, "issue_comments", lambda number, repo: comments)
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: posts.append(command) or "",
    )
    monkeypatch.setattr(
        seam, "apply_milestone_command",
        lambda *args, **kwargs: pytest.fail("nothing to apply"),
    )
    ticket_command.process_commands(
        "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND], candidate_titles=["v0.5.41"], config_path=Path("/nope"),
        policy=None, policy_path=".github/orbi.toml", base_branch="main",
        dispatch_label=READY_LABEL, version_file=None,
    )
    assert len(posts) == 1
    body = _receipt_body(posts)
    assert "not applied" in body
    assert "- command line: `/orbi milestone`" in body
    assert "malformed" in body


def test_process_receipts_are_idempotent_per_command_comment(monkeypatch):
    first = _comment("/milestone v9.9.9", cid=11)
    comments = [first]
    posts = []
    monkeypatch.setattr(seam, "issue_comments", lambda number, repo: comments)
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: posts.append(command) or "",
    )
    ticket_command.process_commands(
        "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND], candidate_titles=["v0.5.41"], config_path=Path("/nope"),
        policy=None, policy_path=".github/orbi.toml", base_branch="main",
        dispatch_label=READY_LABEL, version_file=None,
    )
    assert len(posts) == 1
    comments.append({"id": 99, "body": _receipt_body(posts)})
    ticket_command.process_commands(
        "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND], candidate_titles=["v0.5.41"], config_path=Path("/nope"),
        policy=None, policy_path=".github/orbi.toml", base_branch="main",
        dispatch_label=READY_LABEL, version_file=None,
    )
    assert len(posts) == 1


def test_process_names_the_failed_step_on_the_ticket(monkeypatch, caplog):
    comments = [_comment("/milestone v0.5.41", cid=21)]
    posts = []
    monkeypatch.setattr(seam, "issue_comments", lambda number, repo: comments)
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: posts.append(command) or "",
    )
    monkeypatch.setattr(
        seam, "apply_milestone_command",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            ticket_command.TicketCommandError("release ticket", "template missing")
        ),
    )
    with caplog.at_level(logging.ERROR):
        ticket_command.process_commands(
            "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND], candidate_titles=["v0.5.41"],
            config_path=Path("/nope"), policy=None,
            policy_path=".github/orbi.toml", base_branch="main",
            dispatch_label=READY_LABEL, version_file=None,
        )
    body = _receipt_body(posts)
    assert "`/orbi milestone v0.5.41` command failed" in body
    assert "- reason: template missing" in body
    assert "- failed step: `release ticket`" in body
    assert 'step="release ticket"' in caplog.text


def test_process_posts_the_version_file_fix_and_creates_no_ticket(
    monkeypatch, caplog,
):
    """Issue #1307 end to end: the real steps fail with a readable repair."""
    comments = [_comment("/milestone v0.5.41", cid=41)]
    fake = FakeMilestoneGh(tree=("README.md",))
    monkeypatch.setattr(seam, "issue_comments", lambda number, repo: comments)
    monkeypatch.setattr(seam, "run_command", fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", fake.run)
    with caplog.at_level(logging.ERROR):
        ticket_command.process_commands(
            "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND], candidate_titles=["v0.5.41"],
            config_path=Path("/nope"), policy=None,
            policy_path=".github/orbi.toml", base_branch="main",
            dispatch_label=READY_LABEL, version_file=None,
        )
    assert [
        command for command in fake.commands
        if "issue" in command and "create" in command
    ] == []
    assert len(fake.comments) == 1
    body = fake.comments[0]["body"]
    assert "`/orbi milestone v0.5.41` command failed" in body
    assert "- reason: version_file_unresolved" in body
    assert ".github/orbi.toml" in body
    assert '"none"' in body
    assert "- failed step: `release ticket`" in body
    assert 'step="release ticket"' in caplog.text


def test_apply_milestone_command_reports_a_tree_read_failure(monkeypatch):
    """Issue #2402 acceptance 2: transient API failure != missing file."""
    fake = FakeMilestoneGh(fail_tree=True)
    monkeypatch.setattr(seam, "run_command", fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", fake.run)
    with pytest.raises(ticket_command.TicketCommandError) as raised:
        milestone_command.apply_milestone_command(
            "owner/repo", "v0.5.41", config_path=Path("/nope"),
            policy=None, policy_path=".github/orbi.toml", base_branch="main",
            dispatch_label=READY_LABEL, version_file=None,
        )
    assert raised.value.step == "release ticket"
    assert raised.value.reason.startswith("version_file_read_failed")
    assert "version_file_unresolved" not in raised.value.reason
    assert [
        command for command in fake.commands
        if "issue" in command and "create" in command
    ] == []


@pytest.mark.parametrize(
    "command_line", ["/orbi milestone v0.5.41", "/milestone v0.5.41"],
)
def test_process_applies_the_winning_command_and_logs_it(
    monkeypatch, caplog, command_line,
):
    """Acceptance (Issue #1922): the canonical `/orbi milestone <version>`
    and the alias `/milestone <version>` both reach the same handler, with
    the same permission gate and no receipt."""
    comments = [_comment(command_line, cid=31)]
    applied = []
    monkeypatch.setattr(seam, "issue_comments", lambda number, repo: comments)
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: pytest.fail("no receipt expected"),
    )
    monkeypatch.setattr(
        seam, "apply_milestone_command",
        lambda repo, version, **kwargs: applied.append((repo, version, kwargs)),
    )
    with caplog.at_level(logging.INFO):
        ticket_command.process_commands(
            "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND], candidate_titles=["v0.5.41"],
            config_path=Path("/cfg"), policy=RepoPolicy(active_milestone="v0.5.40"),
            policy_path=".github/orbi.toml", base_branch="main",
            dispatch_label=READY_LABEL, version_file="package.json",
        )
    assert applied == [(
        "owner/repo", "v0.5.41",
        {
            "config_path": Path("/cfg"),
            "policy": RepoPolicy(active_milestone="v0.5.40"),
            "policy_path": ".github/orbi.toml",
            "base_branch": "main",
            "dispatch_label": READY_LABEL,
            "version_file": "package.json",
        },
    )]
    assert "milestone_command_applied" in caplog.text


def test_process_applies_a_command_from_the_runners_own_login(monkeypatch, caplog):
    # Self-hosted: the authenticated account IS the maintainer. A plain
    # `/milestone` comment from that login must run, not be dropped as
    # Runner output (Issue #1460).
    comments = [_comment(
        "/milestone v0.5.41", login="orbi-build", association="MEMBER", cid=31,
    )]
    applied = []
    monkeypatch.setattr(seam, "issue_comments", lambda number, repo: comments)
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: pytest.fail("no receipt expected"),
    )
    monkeypatch.setattr(
        seam, "apply_milestone_command",
        lambda repo, version, **kwargs: applied.append((repo, version, kwargs)),
    )
    with caplog.at_level(logging.INFO):
        ticket_command.process_commands(
            "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND],
            candidate_titles=["v0.5.41"], config_path=Path("/cfg"),
            policy=RepoPolicy(active_milestone="v0.5.40"),
            policy_path=".github/orbi.toml", base_branch="main",
            dispatch_label=READY_LABEL, version_file=None,
        )
    assert applied == [(
        "owner/repo", "v0.5.41",
        {
            "config_path": Path("/cfg"),
            "policy": RepoPolicy(active_milestone="v0.5.40"),
            "policy_path": ".github/orbi.toml",
            "base_branch": "main",
            "dispatch_label": READY_LABEL,
            "version_file": None,
        },
    )]
    assert "milestone_command_applied" in caplog.text


def test_a_real_receipt_authored_by_the_runner_is_ignored(monkeypatch):
    # A receipt quotes the command it rejected. It is Runner output (it
    # carries `<!-- orbi-<command>-command-rejected` and no `orbi:run=`), so
    # the runner's own login must never earn it a second receipt — even when
    # that login is the maintainer's own account (Issue #1460).
    posts = []
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: posts.append(command) or "",
    )
    rejected = _comment(
        "/milestone v9.9.9", login="orbi-build", association="MEMBER", cid=11,
    )
    ticket_command._post_command_receipt(
        "owner/repo", 436, [], rejected,
        spec=milestone_command.MILESTONE_COMMAND,
        marker="orbi-milestone-command-rejected",
        summary="**`/orbi milestone` command not applied**",
        argument="v9.9.9", reason="not a candidate",
    )
    body = _receipt_body(posts)
    assert "<!-- orbi-milestone-command-rejected comment=11 -->" in body
    receipt = {
        "id": 12,
        "body": body,
        "author": {"login": "orbi-build"},
        "authorAssociation": "MEMBER",
        "createdAt": "2026-09-15T00:10:00Z",
    }
    monkeypatch.setattr(
        seam, "issue_comments", lambda number, repo: [rejected, receipt],
    )
    monkeypatch.setattr(
        seam, "apply_milestone_command",
        lambda *args, **kwargs: pytest.fail("nothing to apply"),
    )
    ticket_command.process_commands(
        "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND],
        candidate_titles=["v0.5.41"], config_path=Path("/nope"),
        policy=None, policy_path=".github/orbi.toml", base_branch="main",
        dispatch_label=READY_LABEL, version_file=None,
    )
    # Only the first receipt; the receipt comment and its marker never
    # trigger a second one.
    assert len(posts) == 1


def test_process_ignores_a_ticket_without_any_command(monkeypatch):
    monkeypatch.setattr(
        seam, "issue_comments",
        lambda number, repo: [_comment("thanks!")],
    )
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: pytest.fail("nothing to post"),
    )
    monkeypatch.setattr(
        seam, "apply_milestone_command",
        lambda *args, **kwargs: pytest.fail("nothing to apply"),
    )
    ticket_command.process_commands(
        "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND], candidate_titles=["v0.5.41"], config_path=Path("/nope"),
        policy=None, policy_path=".github/orbi.toml", base_branch="main",
        dispatch_label=READY_LABEL, version_file=None,
    )


def test_the_milestone_command_declares_the_confirmation_context_it_needs():
    """The layer can only reject an unmet context it is told about."""
    assert milestone_command.MILESTONE_COMMAND.required_context == (
        "candidate_titles", "config_path", "policy", "policy_path",
        "base_branch", "dispatch_label", "version_file",
    )


# --- the whole deterministic chain ---------------------------------------


@pytest.mark.parametrize("policy_text,template_missing", [
    ('active_milestone = "v0.5.40"\n', False),
    (None, True),
])
def test_full_command_is_idempotent_and_lands_every_step(
    monkeypatch, tmp_path, caplog, policy_text, template_missing,
):
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    fake = FakeMilestoneGh(
        policy_text=policy_text,
        template=None if template_missing else REAL_TEMPLATE,
    )
    monkeypatch.setattr(seam, "run_command", fake.run)
    policy = (
        RepoPolicy(active_milestone="v0.5.40") if policy_text else None
    )
    with caplog.at_level(logging.INFO):
        completed = milestone_command.apply_milestone_command(
            "owner/repo", "v0.5.41", config_path=config, policy=policy,
            policy_path=".github/orbi.toml", base_branch="main",
            dispatch_label=READY_LABEL, version_file="pyproject.toml",
        )
    assert completed == [
        milestone_command._STEP_MILESTONE, milestone_command._STEP_RELEASE_TICKET,
        milestone_command._STEP_ACTIVE_MILESTONE,
    ]
    assert [m["title"] for m in fake.milestones] == ["v0.5.40", "v0.5.41"]
    assert len(fake.release_issues) == 1
    body = fake.release_issues[0]["body"]
    assert parse_release_declaration(body)["version"] == "v0.5.41"
    if policy_text:
        assert 'active_milestone = "v0.5.41"' in fake.policy_text
        assert 'active_milestone = "v0.5.40"' in config.read_text()
    else:
        assert 'active_milestone = "v0.5.41"' in config.read_text()

    # A second identical command changes nothing: three idempotent steps.
    fake.commands.clear()
    milestone_command.apply_milestone_command(
        "owner/repo", "v0.5.41", config_path=config, policy=policy,
        policy_path=".github/orbi.toml", base_branch="main",
        dispatch_label=READY_LABEL, version_file="pyproject.toml",
    )
    assert len(fake.milestones) == 2
    assert len(fake.release_issues) == 1
    assert [
        command for command in fake.commands
        if "issue" in command and "create" in command
    ] == []


def test_the_release_confirmation_reply_opens_the_release_ticket(
    monkeypatch, tmp_path,
):
    """Issue #856 user journey: the maintainer replies
    `/orbi milestone <active>` on the finished-Milestone notice and the
    release ticket appears — the engine never creates it on its own, and
    `active_milestone` is kept."""
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    fake = FakeMilestoneGh(
        policy_text='active_milestone = "v0.5.40"\n',
        template=REAL_TEMPLATE,
    )
    fake.milestones[0]["state"] = "open"  # finished, not closed
    monkeypatch.setattr(seam, "run_command", fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", fake.run)
    completed = milestone_command.apply_milestone_command(
        "owner/repo", "v0.5.40", config_path=config,
        policy=RepoPolicy(active_milestone="v0.5.40"),
        policy_path=".github/orbi.toml", base_branch="main",
        dispatch_label=READY_LABEL, version_file="pyproject.toml",
    )
    assert completed == [
        milestone_command._STEP_MILESTONE,
        milestone_command._STEP_RELEASE_TICKET,
        milestone_command._STEP_ACTIVE_MILESTONE,
    ]
    assert [m["title"] for m in fake.milestones] == ["v0.5.40"]
    assert len(fake.release_issues) == 1
    assert parse_release_declaration(
        fake.release_issues[0]["body"],
    )["version"] == "v0.5.40"
    assert 'active_milestone = "v0.5.40"' in fake.policy_text

    # A second identical reply changes nothing (idempotent).
    fake.commands.clear()
    milestone_command.apply_milestone_command(
        "owner/repo", "v0.5.40", config_path=config,
        policy=RepoPolicy(active_milestone="v0.5.40"),
        policy_path=".github/orbi.toml", base_branch="main",
        dispatch_label=READY_LABEL, version_file="pyproject.toml",
    )
    assert len(fake.release_issues) == 1
    assert [
        command for command in fake.commands
        if "issue" in command and "create" in command
    ] == []


def test_a_command_never_infers_the_next_version(monkeypatch, tmp_path):
    # v0.5.42 is the higher open milestone, but the command says v0.5.41 —
    # the literal in the comment is the only version that may be used.
    fake = FakeMilestoneGh(policy_text='active_milestone = "v0.5.40"\n')
    fake.milestones.append({"title": "v0.5.42", "state": "open"})
    monkeypatch.setattr(seam, "run_command", fake.run)
    milestone_command.apply_milestone_command(
        "owner/repo", "v0.5.41", config_path=tmp_path / "orbi.toml",
        policy=RepoPolicy(active_milestone="v0.5.40"),
        policy_path=".github/orbi.toml", base_branch="main",
        dispatch_label=READY_LABEL, version_file="pyproject.toml",
    )
    assert [m["title"] for m in fake.milestones][-1] == "v0.5.41"
    assert 'active_milestone = "v0.5.41"' in fake.policy_text


def test_the_stateful_gh_fake_fails_fast_on_an_unexpected_command():
    # The fake answers only the argv the command really sends; anything else
    # must fail loudly instead of silently returning a plausible payload.
    fake = FakeMilestoneGh()
    with pytest.raises(AssertionError, match="unexpected endpoint"):
        fake.run(["gh", "api", "repos/owner/repo/contents/other.toml"])
    with pytest.raises(RuntimeError, match="404"):
        fake.run(["gh", "api", "repos/owner/repo/contents/.github/orbi.toml"])
    with pytest.raises(AssertionError, match="unexpected command"):
        fake.run(["gh", "pr", "view"])


# --- idle-path wiring -----------------------------------------------------


def _milestone_responses(milestones):
    return json.dumps([milestones])


def test_advance_pending_processes_commands_on_the_confirmation_ticket(
    monkeypatch, tmp_path,
):
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    processed = []
    notes = []
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: _milestone_responses([
            {"title": "v0.5.40", "state": "closed"},
            {"title": "v0.5.41", "state": "open", "open_issues": 0},
        ]),
    )
    monkeypatch.setattr(
        seam, "list_issues", lambda repo, **kwargs: [{"number": 436}],
    )
    monkeypatch.setattr(
        seam, "_pending_milestone_issue", lambda *args, **kwargs: 436,
    )
    monkeypatch.setattr(
        seam, "process_commands",
        lambda repo, number, **kwargs: processed.append((repo, number, kwargs)),
    )
    monkeypatch.setattr(
        seam, "rewrite_active_milestone_line",
        lambda *args, **kwargs: notes.append(args),
    )
    milestone.advance_active_milestone_on_idle(
        "owner/repo", "v0.5.40", config,
        auto_next_milestone=False,
        parse_version_title=runner._parse_version_title,
        policy=RepoPolicy(active_milestone="v0.5.40", dispatch_label="ai-ready"),
        policy_path=".github/orbi.toml", base_branch="main",
        dispatch_label="ai-ready", version_file="package.json",
    )
    assert len(processed) == 1
    repo, number, kwargs = processed[0]
    assert repo == "owner/repo" and number == 436
    assert kwargs["candidate_titles"] == ["v0.5.41"]
    assert kwargs["policy_path"] == ".github/orbi.toml"
    assert kwargs["base_branch"] == "main"
    assert kwargs["version_file"] == "package.json"
    # The declaration and its ONLY real caller must not drift (Issue #1939):
    # one key missing here rejects the maintainer's own `/orbi milestone`
    # reply on this confirmation ticket instead of advancing the Milestone.
    assert set(
        milestone_command.MILESTONE_COMMAND.required_context
    ) <= set(kwargs)
    # The path never auto-advances: waiting for the human is intentional.
    assert notes == []
    assert config.read_text() == 'active_milestone = "v0.5.40"\n'


def test_advance_pending_skips_commands_when_the_ticket_is_unknown(
    monkeypatch, tmp_path,
):
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    monkeypatch.setattr(seam, "run_command",
        lambda command, **kwargs: _milestone_responses([
            {"title": "v0.5.40", "state": "closed"},
            {"title": "v0.5.41", "state": "open", "open_issues": 0},
        ]),
    )
    monkeypatch.setattr(
        seam, "_pending_milestone_issue", lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        seam, "process_commands",
        lambda *args, **kwargs: pytest.fail("nothing to process"),
    )
    milestone.advance_active_milestone_on_idle(
        "owner/repo", "v0.5.40", config,
        auto_next_milestone=False,
        parse_version_title=runner._parse_version_title,
    )


def test_advance_pending_command_failure_never_fails_the_idle_tick(
    monkeypatch, tmp_path, caplog,
):
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    monkeypatch.setattr(seam, "run_command",
        lambda command, **kwargs: _milestone_responses([
            {"title": "v0.5.40", "state": "closed"},
            {"title": "v0.5.41", "state": "open", "open_issues": 0},
        ]),
    )
    monkeypatch.setattr(
        seam, "_pending_milestone_issue", lambda *args, **kwargs: 436,
    )

    def boom(*args, **kwargs):
        raise RuntimeError("gh unavailable")

    monkeypatch.setattr(
        seam, "process_commands", boom)
    with caplog.at_level(logging.ERROR):
        assert milestone.advance_active_milestone_on_idle(
            "owner/repo", "v0.5.40", config,
            auto_next_milestone=False,
            parse_version_title=runner._parse_version_title,
        ) == ("closed", None)
    assert "milestone_command_processing_failed" in caplog.text


def test_classify_milestone_waiting_table():
    """Issue #856: the pure table over the resolved idle facts."""
    candidates = [((0, 5, 41), "v0.5.41")]
    assert milestone.classify_milestone_waiting(
        state="open", open_issues=3, release_ticket_exists=False,
        candidates=[], auto_next_milestone=True, release_confirmation=True,
    ) == milestone.MILESTONE_IN_PROGRESS
    assert milestone.classify_milestone_waiting(
        state="open", open_issues=0, release_ticket_exists=False,
        candidates=[], auto_next_milestone=True, release_confirmation=False,
    ) == milestone.MILESTONE_NOTHING_TO_DO
    assert milestone.classify_milestone_waiting(
        state="open", open_issues=0, release_ticket_exists=True,
        candidates=[], auto_next_milestone=True, release_confirmation=True,
    ) == milestone.MILESTONE_NOTHING_TO_DO
    assert milestone.classify_milestone_waiting(
        state="open", open_issues=0, release_ticket_exists=False,
        candidates=[], auto_next_milestone=True, release_confirmation=True,
    ) == milestone.MILESTONE_AWAITING_RELEASE
    # The existing `auto_next_milestone = false` path: closed + candidate.
    assert milestone.classify_milestone_waiting(
        state="closed", open_issues=0, release_ticket_exists=False,
        candidates=candidates, auto_next_milestone=True,
        release_confirmation=False,
    ) == milestone.MILESTONE_NOTHING_TO_DO
    assert milestone.classify_milestone_waiting(
        state="closed", open_issues=0, release_ticket_exists=False,
        candidates=candidates, auto_next_milestone=False,
        release_confirmation=False,
    ) == milestone.MILESTONE_AWAITING_NEXT
    assert milestone.classify_milestone_waiting(
        state="closed", open_issues=0, release_ticket_exists=False,
        candidates=[], auto_next_milestone=False, release_confirmation=False,
    ) == milestone.MILESTONE_NOTHING_TO_DO


def test_is_closed_unscoped_outcome_only_matches_that_outcome():
    """Issue #1391: the Runner retries unscoped ONLY for the closed-unscoped
    outcome; a mocked/None or a different outcome keeps the scope."""
    assert milestone.is_closed_unscoped_outcome(
        (milestone.MILESTONE_CLOSED_UNSCOPED, None),
    )
    assert not milestone.is_closed_unscoped_outcome(None)
    assert not milestone.is_closed_unscoped_outcome(())
    assert not milestone.is_closed_unscoped_outcome(
        ("closed", "v0.5.41"),
    )


def test_no_release_notice_without_the_opt_in(monkeypatch, tmp_path):
    """Issue #856: the absent/false key keeps the pre-#856 silent wait,
    and the extra release-ticket search is never paid for."""
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    fake = FakeMilestoneGh(current="v0.5.40")
    fake.milestones[0].update(state="open", open_issues=0)
    monkeypatch.setattr(seam, "run_command", fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", fake.run)
    monkeypatch.setattr(seam, "process_commands", lambda *a, **k: None)
    parse_version_title = runner._parse_version_title
    # Default (key absent) and explicit false: one and the same wait.
    assert milestone.advance_active_milestone_on_idle(
        "owner/repo", "v0.5.40", config,
        parse_version_title=parse_version_title,
    ) == ("open", None)
    assert milestone.advance_active_milestone_on_idle(
        "owner/repo", "v0.5.40", config, release_confirmation=False,
        parse_version_title=parse_version_title,
    ) == ("open", None)
    assert fake.notices == []
    assert fake.first_index("gh", "issue", "create") == -1
    assert not [
        command for command in fake.commands
        if any("label:ai-release" in part for part in command)
    ]


def test_no_release_notice_while_the_milestone_has_open_issues(
    monkeypatch, tmp_path,
):
    """Issue #856: a Milestone still carrying tickets is in progress — the
    opt-in changes nothing and costs no extra search."""
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    fake = FakeMilestoneGh(current="v0.5.40")
    fake.milestones[0].update(state="open", open_issues=2)
    monkeypatch.setattr(seam, "run_command", fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", fake.run)
    monkeypatch.setattr(seam, "process_commands", lambda *a, **k: None)
    assert milestone.advance_active_milestone_on_idle(
        "owner/repo", "v0.5.40", config, release_confirmation=True,
        parse_version_title=runner._parse_version_title,
    ) == ("open", None)
    assert fake.notices == []
    assert fake.first_index("gh", "issue", "create") == -1
    assert not [
        command for command in fake.commands
        if any("label:ai-release" in part for part in command)
    ]


def test_advance_release_confirmation_opens_one_notice_and_processes_commands(
    monkeypatch, tmp_path, caplog,
):
    """Issue #856 user journey: a finished Milestone with no release ticket
    produces ONE decision notice that carries the `/orbi milestone <version>`
    reply, and the maintainer's reply is processed from that same place."""
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    fake = FakeMilestoneGh(current="v0.5.40")
    fake.milestones[0].update(state="open", open_issues=0)
    processed = []
    monkeypatch.setattr(seam, "run_command", fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", fake.run)
    monkeypatch.setattr(
        seam, "process_commands",
        lambda repo, number, **kwargs: processed.append((repo, number, kwargs)),
    )
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            assert milestone.advance_active_milestone_on_idle(
                "owner/repo", "v0.5.40", config,
                release_confirmation=True,
                parse_version_title=runner._parse_version_title,
            ) == ("open", None)

    assert len(fake.notices) == 1
    notice = fake.notices[0]
    assert notice["title"] == (
        "Milestone v0.5.40 complete, awaiting release confirmation"
    )
    assert "orbi-milestone-advance old=v0.5.40 candidates=v0.5.40" in notice["body"]
    assert "/orbi milestone v0.5.40" in notice["body"]
    assert [entry[2]["candidate_titles"] for entry in processed] == [
        ["v0.5.40"], ["v0.5.40"],
    ]
    assert "active_milestone_release_pending old=v0.5.40" in caplog.text
    # The wait is intentional: the engine never creates the ticket itself.
    assert config.read_text() == 'active_milestone = "v0.5.40"\n'
    assert fake.release_issues == []


_CJK_RE = re.compile("[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")


def test_decision_notices_render_english_without_cjk(monkeypatch, tmp_path):
    """Issue #1463: both Milestone decision notices follow the Language
    contract — English title and body with no CJK characters — while
    keeping the `orbi-milestone-advance` fingerprint and the
    `/orbi milestone` reply so existing notices are still matched and acted
    on."""
    release_config = tmp_path / "release.toml"
    release_config.write_text(
        'active_milestone = "v0.5.40"\n', encoding="utf-8",
    )
    release_fake = FakeMilestoneGh(current="v0.5.40")
    release_fake.milestones[0].update(state="open", open_issues=0)
    monkeypatch.setattr(seam, "run_command", release_fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", release_fake.run)
    monkeypatch.setattr(seam, "process_commands", lambda *a, **k: None)
    milestone.advance_active_milestone_on_idle(
        "owner/repo", "v0.5.40", release_config,
        release_confirmation=True,
        parse_version_title=runner._parse_version_title,
    )

    advance_config = tmp_path / "advance.toml"
    advance_config.write_text(
        'active_milestone = "v0.5.40"\n', encoding="utf-8",
    )
    advance_fake = FakeMilestoneGh()
    advance_fake.milestones.append(
        {"title": "v0.5.41", "state": "open", "open_issues": 0},
    )
    monkeypatch.setattr(seam, "run_command", advance_fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", advance_fake.run)
    milestone.advance_active_milestone_on_idle(
        "owner/repo", "v0.5.40", advance_config,
        auto_next_milestone=False,
        parse_version_title=runner._parse_version_title,
    )

    released, advanced = release_fake.notices[0], advance_fake.notices[0]
    assert released["title"].startswith("Milestone v0.5.40")
    assert advanced["title"].startswith("Milestone v0.5.40")
    for notice in (released, advanced):
        text = notice["title"] + "\n" + notice["body"]
        assert _CJK_RE.search(text) is None, notice
        assert "orbi-milestone-advance old=v0.5.40" in notice["body"]
        assert "/orbi milestone" in notice["body"]


def test_advance_release_notice_is_kept_then_closed_once_its_ticket_exists(
    monkeypatch, tmp_path, caplog,
):
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    fake = FakeMilestoneGh(current="v0.5.40")
    fake.milestones[0].update(state="open", open_issues=0)
    monkeypatch.setattr(seam, "run_command", fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", fake.run)
    monkeypatch.setattr(seam, "process_commands", lambda *a, **k: None)
    with caplog.at_level(logging.WARNING):
        milestone.advance_active_milestone_on_idle(
            "owner/repo", "v0.5.40", config,
            release_confirmation=True,
            parse_version_title=runner._parse_version_title,
        )
    # Missing ticket: the notice waits, and nothing else is written.
    assert len(fake.notices) == 1
    assert fake.comments == []
    assert "active_milestone_release_pending" in caplog.text

    caplog.clear()
    fake.release_issues.append({"number": 501, "body": "release v0.5.40"})
    with caplog.at_level(logging.INFO):
        milestone.advance_active_milestone_on_idle(
            "owner/repo", "v0.5.40", config,
            release_confirmation=True,
            parse_version_title=runner._parse_version_title,
        )
    # The wait is over: the notice is closed with its own receipt.
    assert fake.notices == []
    assert len(fake.comments) == 1
    assert fake.comments[0]["number"] == 500
    assert "release ticket" in fake.comments[0]["body"]
    assert "active_milestone_release_pending" not in caplog.text


def test_release_notice_is_closed_once_its_milestone_closes(
    monkeypatch, tmp_path,
):
    """Issue #856: the notice's wait also ends when its Milestone closes —
    the release shipped (or the decision went another way), so the closed
    path closes the notice instead of leaving a stale claim open."""
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    fake = FakeMilestoneGh(current="v0.5.40")
    fake.milestones[0].update(state="open", open_issues=0)
    monkeypatch.setattr(seam, "run_command", fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", fake.run)
    monkeypatch.setattr(seam, "process_commands", lambda *a, **k: None)
    milestone.advance_active_milestone_on_idle(
        "owner/repo", "v0.5.40", config, release_confirmation=True,
        parse_version_title=runner._parse_version_title,
        language_code="zh",
    )
    assert [notice["number"] for notice in fake.notices] == [500]
    # The reply opened the ticket and the release published -> M closed
    # before the next idle tick.
    fake.release_issues.append({"number": 501, "body": "release v0.5.40"})
    fake.milestones[0].update(state="closed")
    assert milestone.advance_active_milestone_on_idle(
        "owner/repo", "v0.5.40", config, release_confirmation=True,
        parse_version_title=runner._parse_version_title,
        language_code="zh",
    ) == (milestone.MILESTONE_CLOSED_UNSCOPED, None)
    assert fake.notices == []
    assert len(fake.comments) == 1
    assert "不再等待发布确认" in fake.comments[0]["body"]


def test_closed_milestone_closes_stale_notice_without_release_confirmation(
    monkeypatch, tmp_path,
):
    """Issue #1475: the closed-Milestone sweep runs regardless of the
    release-confirmation opt-in, so an obsolete advance notice left behind
    when `active_milestone` moved on is closed on the next idle tick."""
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.52"\n', encoding="utf-8")
    fake = FakeMilestoneGh(current="v0.5.52")
    fake.milestones[0].update(state="closed")
    fake.notices.append({
        "number": 1445,
        "title": "Milestone v0.5.51 complete, awaiting confirmation to advance",
        "body": (
            "orbi-milestone-advance old=v0.5.51 candidates=v0.5.52"
        ),
    })
    monkeypatch.setattr(seam, "run_command", fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", fake.run)
    monkeypatch.setattr(seam, "process_commands", lambda *a, **k: None)

    assert milestone.advance_active_milestone_on_idle(
        "owner/repo", "v0.5.52", config,
        parse_version_title=runner._parse_version_title,
    ) == (milestone.MILESTONE_CLOSED_UNSCOPED, None)

    assert fake.notices == []
    assert len(fake.comments) == 1
    assert fake.comments[0]["number"] == 1445
    assert "v0.5.52" in fake.comments[0]["body"]


def test_release_notice_close_receipt_never_claims_a_missing_ticket(
    monkeypatch, tmp_path,
):
    """Issue #856: the wait can end for another reason (the Milestone got
    new work) — the closing receipt then says the wait is over, never that
    a release ticket exists."""
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    fake = FakeMilestoneGh(current="v0.5.40")
    fake.milestones[0].update(state="open", open_issues=0)
    monkeypatch.setattr(seam, "run_command", fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", fake.run)
    monkeypatch.setattr(seam, "process_commands", lambda *a, **k: None)
    milestone.advance_active_milestone_on_idle(
        "owner/repo", "v0.5.40", config, release_confirmation=True,
        parse_version_title=runner._parse_version_title,
        language_code="zh",
    )
    assert [notice["number"] for notice in fake.notices] == [500]
    # A new ticket lands in the Milestone: no release ticket exists.
    fake.milestones[0].update(open_issues=1)
    milestone.advance_active_milestone_on_idle(
        "owner/repo", "v0.5.40", config, release_confirmation=True,
        parse_version_title=runner._parse_version_title,
        language_code="zh",
    )
    assert fake.release_issues == []
    assert fake.notices == []
    assert len(fake.comments) == 1
    assert "release ticket 已存在" not in fake.comments[0]["body"]
    assert "不再等待发布确认" in fake.comments[0]["body"]


def test_reconcile_milestone_on_idle_arms_then_advances(
    monkeypatch, tmp_path,
):
    """Issue #856: the single entry point arms the existing release ticket
    first, then classifies and acts on the Milestone's waiting state."""
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    fake = FakeMilestoneGh(current="v0.5.40")
    fake.milestones[0].update(state="open", open_issues=0)
    fake.release_issues.append({"number": 500, "body": "release v0.5.40"})
    monkeypatch.setattr(seam, "run_command", fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", fake.run)
    monkeypatch.setattr(seam, "process_commands", lambda *a, **k: None)
    assert milestone.reconcile_milestone_on_idle(
        "owner/repo", "v0.5.40", config,
        release_confirmation=True,
        parse_version_title=runner._parse_version_title,
        dispatch_label="dev-queue",
    ) == ("open", None)
    # The arm ran with the caller's dispatch label, before the Milestone
    # was read for classification...
    assert fake.armed == [(500, "dev-queue")]
    assert fake.first_index("gh", "issue", "edit") < fake.first_index(
        "gh", "api",
    )
    # ...and the advance then classified the finished Milestone: its
    # release ticket exists, so there is nothing to confirm.
    assert fake.notices == []


def test_reconcile_milestone_on_idle_arm_failure_is_bypassed(
    monkeypatch, tmp_path, caplog,
):
    """A failed arm never stops the classification/act step."""
    fake = FakeMilestoneGh(current="v0.5.40")
    # A matching release ticket without a number: the arm itself fails.
    fake.release_issues.append({"title": "release v0.5.40"})
    monkeypatch.setattr(seam, "run_command", fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", fake.run)
    with caplog.at_level(logging.ERROR):
        assert milestone.reconcile_milestone_on_idle(
            "owner/repo", "v0.5.40", tmp_path / "orbi.toml",
            parse_version_title=runner._parse_version_title,
        ) == (milestone.MILESTONE_CLOSED_UNSCOPED, None)
    assert "release_ticket_arm_failed" in caplog.text
    assert "invalid issue number" in caplog.text


def test_advance_lands_the_repository_policy_when_it_declares_active_milestone(
    monkeypatch, tmp_path, caplog,
):
    # Issue #1304: the engine reads `active_milestone` back from the
    # repository policy, so writing the host config discarded the advance
    # on the next tick. The auto-advance must land it where it came from.
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    fake = FakeMilestoneGh(policy_text='active_milestone = "v0.5.40"\n')
    fake.milestones.append(
        {"title": "v0.5.41", "state": "open", "open_issues": 0},
    )
    monkeypatch.setattr(seam, "run_command", fake.run)
    with caplog.at_level(logging.INFO):
        assert milestone.advance_active_milestone_on_idle(
            "owner/repo", "v0.5.40", config,
            parse_version_title=runner._parse_version_title,
            policy=RepoPolicy(
                active_milestone="v0.5.40", dispatch_label="ai-ready",
            ),
            policy_path=".github/orbi.toml", base_branch="main",
            dispatch_label=READY_LABEL, version_file="pyproject.toml",
        ) == ("closed", "v0.5.41")
    # The repository policy blob got the contents-API PUT with the new
    # value: the fake only decodes a policy payload on that PUT.
    assert fake.policy_puts == ['active_milestone = "v0.5.41"\n']
    # The host config is NOT where the engine reads the value back from.
    assert config.read_text() == 'active_milestone = "v0.5.40"\n'
    assert "active_milestone_advanced old=v0.5.40 new=v0.5.41" in caplog.text


def test_advance_rewrites_the_host_config_when_the_policy_lacks_the_key(
    monkeypatch, tmp_path, caplog,
):
    # No policy key: unchanged behaviour, the host config is the source.
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: _milestone_responses([
            {"title": "v0.5.40", "state": "closed"},
            {"title": "v0.5.41", "state": "open", "open_issues": 0},
        ]),
    )
    with caplog.at_level(logging.INFO):
        assert milestone.advance_active_milestone_on_idle(
            "owner/repo", "v0.5.40", config,
            parse_version_title=runner._parse_version_title,
            policy=RepoPolicy(dispatch_label="ai-ready"),
            policy_path=".github/orbi.toml", base_branch="main",
            dispatch_label=READY_LABEL, version_file="pyproject.toml",
        ) == ("closed", "v0.5.41")
    assert config.read_text() == 'active_milestone = "v0.5.41"\n'
    assert "active_milestone_advanced old=v0.5.40 new=v0.5.41" in caplog.text


def test_advance_does_not_emit_advanced_when_the_policy_write_fails(
    monkeypatch, tmp_path, caplog,
):
    # A failed policy write means the advance did not happen: no success
    # event, and the host config is never rewritten as a silent fallback.
    # The raise reaches the Runner's idle bypass, which logs it.
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    fake = FakeMilestoneGh(
        policy_text='active_milestone = "v0.5.40"\n', fail_policy_put=True,
    )
    fake.milestones.append(
        {"title": "v0.5.41", "state": "open", "open_issues": 0},
    )
    monkeypatch.setattr(seam, "run_command", fake.run)
    with caplog.at_level(logging.INFO):
        with pytest.raises(RuntimeError, match="gh unavailable"):
            milestone.advance_active_milestone_on_idle(
                "owner/repo", "v0.5.40", config,
                parse_version_title=runner._parse_version_title,
                policy=RepoPolicy(active_milestone="v0.5.40"),
                policy_path=".github/orbi.toml", base_branch="main",
                dispatch_label=READY_LABEL, version_file="pyproject.toml",
            )
    assert "active_milestone_advanced" not in caplog.text
    assert config.read_text() == 'active_milestone = "v0.5.40"\n'
    assert fake.policy_text == 'active_milestone = "v0.5.40"\n'


def test_issue_number_only_accepts_a_github_issue_number():
    assert milestone._issue_number({"number": 436}) == 436
    assert milestone._issue_number(None) is None
    assert milestone._issue_number({"number": "436"}) is None
    assert milestone._issue_number({"number": True}) is None


def test_rewrite_active_milestone_text_serializes_and_stops_at_one_line():
    text = 'a = 1\nactive_milestone = "v0.5.40"\nb = 2\n'
    assert milestone_command.rewrite_active_milestone_text(text, "v0.5.41") == (
        'a = 1\nactive_milestone = "v0.5.41"\nb = 2\n'
    )
    with pytest.raises(RuntimeError, match="active_milestone line not found"):
        milestone_command.rewrite_active_milestone_text("a = 1\n", "v0.5.41")


def test_repo_policy_carries_the_active_milestone_the_idle_path_reads():
    # The idle path and the claim scans read ONE policy object, so a
    # repository-file `active_milestone` reaches the command path.
    assert RepoPolicy(active_milestone="v0.5.40").active_milestone == "v0.5.40"


def test_repo_policy_auto_next_milestone_false_stops_the_idle_advance(
    monkeypatch, tmp_path,
):
    """Issue #1342 user journey: a managed tenant declares
    `auto_next_milestone = false` in `.github/orbi.toml`; the closed active
    Milestone is NOT rewritten to the higher candidate and the confirmation
    Issue carrying the in-ticket `/orbi milestone <version>` command is
    opened instead, so the tenant decides the next version."""
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    fake = FakeMilestoneGh(
        policy_text=(
            'active_milestone = "v0.5.40"\n'
            "auto_next_milestone = false\n"
        ),
    )
    fake.milestones.append(
        {"title": "v0.5.41", "state": "open", "open_issues": 0},
    )
    monkeypatch.setattr(seam, "run_command", fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", fake.run)
    # The engine acts on the value the repository file declares, resolved
    # per key over the host fallback (whose default here is `true`).
    policy = repo_config.read_repo_config(
        "owner/repo", run_command=fake.run,
    )
    effective = repo_config.resolve_policy(
        config_domain.RunnerConfig(
            source_repos=["owner/repo"], active_milestone="v0.5.40",
            auto_next_milestone=True,
        ),
        policy,
    )
    assert effective.auto_next_milestone is False
    assert milestone.advance_active_milestone_on_idle(
        "owner/repo", "v0.5.40", config,
        auto_next_milestone=effective.auto_next_milestone,
        parse_version_title=runner._parse_version_title,
        policy=policy, policy_path=".github/orbi.toml",
        base_branch="main", dispatch_label=READY_LABEL,
        version_file="pyproject.toml",
    ) == ("closed", None)
    # No policy PUT: the engine did not overwrite the tenant's
    # `active_milestone`, and it did not fall back to the host config either.
    assert fake.policy_puts == []
    assert 'active_milestone = "v0.5.40"' in fake.policy_text
    assert 'active_milestone = "v0.5.40"' in config.read_text()
    # The confirmation Issue is the decision channel.
    assert len(fake.notices) == 1
    assert "orbi-milestone-advance" in fake.notices[0]["body"]


# --- message language (Issue #1704) --------------------------------------


def _confirmation_body(
    monkeypatch, tmp_path, milestones, *, language_code: str,
    release_confirmation: bool = False, active: str = "v0.5.40",
) -> str:
    """Drive the idle confirmation path and return the created ticket body."""
    config = tmp_path / "orbi.toml"
    config.write_text(
        f'active_milestone = "{active}"\n', encoding="utf-8",
    )
    fake = FakeMilestoneGh(current=active)
    fake.milestones = [dict(milestone) for milestone in milestones]
    monkeypatch.setattr(seam, "run_command", fake.run)
    monkeypatch.setattr(seam, "run_gh_read_command", fake.run)
    monkeypatch.setattr(seam, "issue_comments", lambda number, repo: [])
    milestone.advance_active_milestone_on_idle(
        "owner/repo", active, config,
        auto_next_milestone=False,
        release_confirmation=release_confirmation,
        parse_version_title=runner._parse_version_title,
        language_code=language_code,
    )
    return fake.notices[0]["body"]


def test_advance_confirmation_body_follows_the_message_language(
    monkeypatch, tmp_path,
):
    milestones = [
        {"title": "v0.5.40", "state": "closed"},
        {"title": "v0.5.41", "state": "open", "open_issues": 2},
    ]
    zh = _confirmation_body(
        monkeypatch, tmp_path, milestones, language_code="zh",
    )
    assert "## Milestone 自动推进等待人工确认" in zh
    assert "等待确认推进到以下候选版本之一" in zh
    # The machine fingerprint the close sweep searches for is unchanged.
    assert "orbi-milestone-advance old=v0.5.40 candidates=v0.5.41" in zh
    assert "awaiting manual confirmation" not in zh
    # Issue #1922: the rendered reply instruction is the canonical form in
    # BOTH languages, never the pre-prefix spelling.
    assert "`/orbi milestone <version>`" in zh
    assert "`/milestone" not in zh
    en = _confirmation_body(
        monkeypatch, tmp_path, milestones, language_code="en",
    )
    assert "## Milestone auto-advance awaiting manual confirmation" in en
    assert "orbi-milestone-advance old=v0.5.40 candidates=v0.5.41" in en
    assert "- `v0.5.41`: 2 open issues" in en
    assert "`/orbi milestone <version>`" in en
    assert "`/milestone" not in en


def test_release_confirmation_body_follows_the_message_language(
    monkeypatch, tmp_path,
):
    milestones = [{"title": "v0.5.40", "state": "open", "open_issues": 0}]
    zh = _confirmation_body(
        monkeypatch, tmp_path, milestones, language_code="zh",
        release_confirmation=True,
    )
    assert "## Milestone 已完成，等待人工确认发布" in zh
    assert "orbi-milestone-advance old=v0.5.40 candidates=v0.5.40" in zh
    assert "awaiting manual release confirmation" not in zh
    # Issue #1922: the reply instruction is the canonical form in both
    # languages, never the pre-prefix spelling.
    assert "`/orbi milestone v0.5.40`" in zh
    assert "`/milestone" not in zh
    en = _confirmation_body(
        monkeypatch, tmp_path, milestones, language_code="en",
        release_confirmation=True,
    )
    assert "## Milestone complete, awaiting manual release confirmation" in en
    assert "orbi-milestone-advance old=v0.5.40 candidates=v0.5.40" in en
    assert "`/orbi milestone v0.5.40`" in en
    assert "`/milestone" not in en


def test_stale_notice_close_receipt_follows_the_message_language():
    stale = "orbi-milestone-advance old=v0.5.39 candidates=v0.5.41"
    release = "orbi-milestone-advance old=v0.5.40 candidates=v0.5.40"
    assert milestone._stale_notice_comment(
        stale, "v0.5.40", keep_release_notice=True, language_code="en",
    ) == "Settled: the configured active_milestone is `v0.5.40`."
    assert milestone._stale_notice_comment(
        stale, "v0.5.40", keep_release_notice=True, language_code="zh",
    ) == "已收敛：当前配置 active_milestone = `v0.5.40`。"
    assert milestone._stale_notice_comment(
        release, "v0.5.40", keep_release_notice=False,
        release_ticket_exists=True, language_code="en",
    ).startswith("Settled: the release ticket")
    assert milestone._stale_notice_comment(
        release, "v0.5.40", keep_release_notice=False,
        release_ticket_exists=False, language_code="en",
    ).startswith("Settled: Milestone")
    assert milestone._stale_notice_comment(
        release, "v0.5.40", keep_release_notice=False,
        release_ticket_exists=True, language_code="zh",
    ).startswith("已收敛：")


def _receipt_context(**overrides):
    context = {
        "candidate_titles": ["v0.5.41"],
        "config_path": Path("/nope"),
        "policy": None,
        "policy_path": ".github/orbi.toml",
        "base_branch": "main",
        "dispatch_label": READY_LABEL,
        "version_file": None,
    }
    context.update(overrides)
    return context


def test_command_receipts_follow_the_message_language(monkeypatch):
    comments = [
        _comment("/milestone v0.5.41", login="outsider",
                 association="NONE", cid=11),
        _comment("/milestone v0.5.41 extra", cid=12),
        _comment("/milestone v9.9.9", cid=13),
    ]
    posts = []
    monkeypatch.setattr(seam, "issue_comments", lambda number, repo: comments)
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: posts.append(command) or "",
    )
    monkeypatch.setattr(
        seam, "apply_milestone_command",
        lambda *args, **kwargs: pytest.fail("nothing to apply"),
    )
    ticket_command.process_commands(
        "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND],
        language_code="zh", **_receipt_context(),
    )
    assert len(posts) == 3
    permission, malformed, candidate = (
        _receipt_body(posts, index) for index in range(3)
    )
    assert "**`/orbi milestone` 命令未执行**" in permission
    assert "- 原因：" in permission
    assert "没有 write 权限" in permission
    # The receipt names the repository permission it read, never the
    # comment's authorAssociation (Issue #1806).
    assert "仓库权限='none'" in permission
    assert "命令行格式不正确" in malformed
    assert "版本" in malformed
    assert "`/orbi milestone <version>`" in malformed
    assert "不是当前版本之上的开放 Milestone" in candidate
    assert "候选版本：v0.5.41" in candidate
    assert "- 版本：`v9.9.9`" in candidate
    # The hidden idempotency marker never changes with the language.
    assert "<!-- orbi-milestone-command-rejected comment=13 -->" in candidate
    # A second sweep over the same comments posts no second receipt.
    comments.extend(
        {"id": 90 + index, "body": post[post.index("--body") + 1]}
        for index, post in enumerate(posts)
    )
    ticket_command.process_commands(
        "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND],
        language_code="zh", **_receipt_context(),
    )
    assert len(posts) == 3


def test_a_failed_command_receipt_follows_the_message_language(monkeypatch):
    comments = [_comment("/milestone v0.5.41", cid=21)]
    posts = []
    monkeypatch.setattr(seam, "issue_comments", lambda number, repo: comments)
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: posts.append(command) or "",
    )
    monkeypatch.setattr(
        seam, "apply_milestone_command",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            ticket_command.TicketCommandError("release ticket", "template missing")
        ),
    )
    ticket_command.process_commands(
        "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND],
        language_code="zh", **_receipt_context(),
    )
    body = _receipt_body(posts)
    assert "**`/orbi milestone v0.5.41` 命令执行失败**" in body
    # The failure reason stays the raw exception text (#1687).
    assert "- 原因：template missing" in body
    assert "- 失败步骤：`release ticket`" in body
    assert (
        "<!-- orbi-milestone-command-failed step=release ticket comment=21 -->"
        in body
    )


def test_command_receipts_stay_english_by_default(monkeypatch):
    comments = [_comment("/milestone v9.9.9", cid=13)]
    posts = []
    monkeypatch.setattr(seam, "issue_comments", lambda number, repo: comments)
    monkeypatch.setattr(
        seam, "run_command", lambda command, **kwargs: posts.append(command) or "",
    )
    ticket_command.process_commands(
        "owner/repo", 436, commands=[milestone_command.MILESTONE_COMMAND],
        **_receipt_context(),
    )
    body = _receipt_body(posts)
    assert "**`/orbi milestone` command not applied**" in body
    assert "- reason: " in body
    assert "- version: `v9.9.9`" in body

# --- one exact-title Milestone lookup (Issue #1890) ----------------------------

def test_find_exact_milestone_returns_the_single_exact_match():
    """The lookup rule is title equality on a dict entry — the Milestone's
    state is NOT part of it (a closed title still resolves; the closed
    refusal is the caller's policy)."""
    milestones = [
        "not-a-milestone",
        {"title": "v0.5.40", "state": "closed", "number": 1},
        {"title": "v0.5.4", "state": "open", "number": 2},
    ]

    assert milestone_command.find_exact_milestone(
        milestones, "v0.5.40",
    ) == {"title": "v0.5.40", "state": "closed", "number": 1}


def test_find_exact_milestone_reports_a_missing_title():
    milestones = [
        {"title": "v0.5.40", "state": "closed"},
        {"title": "v0.5.41", "state": "open", "open_issues": 2},
    ]

    with pytest.raises(milestone_command.MilestoneLookupError) as excinfo:
        milestone_command.find_exact_milestone(milestones, "v9.9.9")

    error = excinfo.value
    assert error.reason == "missing"
    assert error.count == 0
    assert error.open_milestones == "v0.5.41(2)"
    assert str(error) == (
        "milestone_lookup_failed reason=missing title='v9.9.9' matches=0; "
        "open milestones: v0.5.41(2)"
    )


def test_find_exact_milestone_reports_an_ambiguous_title():
    milestones = [
        {"title": "v0.6.0", "state": "open", "open_issues": 3},
        {"title": "v0.6.0", "state": "closed"},
    ]

    with pytest.raises(milestone_command.MilestoneLookupError) as excinfo:
        milestone_command.find_exact_milestone(milestones, "v0.6.0")

    error = excinfo.value
    assert error.reason == "ambiguous"
    assert error.count == 2
    assert str(error) == (
        "milestone_lookup_failed reason=ambiguous title='v0.6.0' matches=2; "
        "open milestones: v0.6.0(3)"
    )


def test_format_open_milestones_lists_open_titles_with_their_counts():
    assert milestone_command.format_open_milestones([
        {"title": "v0.5.40", "state": "closed"},
        "not-a-milestone",
        {"title": "v0.5.41", "state": "open", "open_issues": 0},
        {"title": "v0.5.42", "state": "open", "open_issues": 7},
    ]) == "v0.5.41(0), v0.5.42(7)"


def test_format_open_milestones_says_none_when_nothing_is_open():
    assert milestone_command.format_open_milestones([]) == "(none)"
    assert milestone_command.format_open_milestones([
        {"title": "v0.5.40", "state": "closed"},
    ]) == "(none)"


def _advance_milestones(monkeypatch, milestones):
    """Patch the ONE subprocess seam with the Milestone list the idle
    advance reads; the error lines below are the published contract."""
    monkeypatch.setattr(
        seam, "run_command",
        lambda command, **kwargs: _milestone_responses(milestones),
    )


def test_advance_missing_title_error_stays_byte_identical(
    monkeypatch, tmp_path,
):
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    _advance_milestones(monkeypatch, [
        {"title": "v0.5.40", "state": "closed"},
        {"title": "v0.5.41", "state": "open", "open_issues": 8},
    ])

    with pytest.raises(RuntimeError) as excinfo:
        milestone.advance_active_milestone_on_idle(
            "owner/repo", "v9.9.9", config,
            parse_version_title=runner._parse_version_title,
        )

    assert str(excinfo.value) == (
        "active_milestone_missing current=v9.9.9; "
        "open milestones: v0.5.41(8)"
    )
    assert config.read_text() == 'active_milestone = "v0.5.40"\n'


def test_advance_ambiguous_title_error_stays_byte_identical(
    monkeypatch, tmp_path,
):
    config = tmp_path / "orbi.toml"
    config.write_text('active_milestone = "v0.5.40"\n', encoding="utf-8")
    _advance_milestones(monkeypatch, [
        {"title": "v0.5.40", "state": "open", "open_issues": 1},
        {"title": "v0.5.40", "state": "closed", "number": 2},
    ])

    with pytest.raises(RuntimeError) as excinfo:
        milestone.advance_active_milestone_on_idle(
            "owner/repo", "v0.5.40", config,
            parse_version_title=runner._parse_version_title,
        )

    assert str(excinfo.value) == (
        "active_milestone v0.5.40: ambiguous exact-title match in "
        "owner/repo, refusing to guess"
    )
