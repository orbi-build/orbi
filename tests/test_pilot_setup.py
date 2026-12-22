"""One-time setup tests (Issue #117).

`orbi.py setup` is the config-driven, idempotent, fail-fast
initialization entry: it verifies gh auth and repo permissions, aligns
the platform labels from the repo-managed `labels.toml` (the single
source of truth for name/color/description), installs the repo's
systemd user units, and checks the local checkout read-only. Core
failures raise `SetupError` with a concrete reason before any later
mutation.
"""
from orbi import config as config_domain
import json
import shlex
import subprocess
import threading
import tomllib
from pathlib import Path

import pytest
import dataclasses

import orbi.cli as cli
import orbi.cli_commands as cli_commands
import orbi.runner as runner
from orbi import github, journal
from orbi import labels as label_data
from orbi import pilot_setup, setup_checks, setup_config
from orbi import systemd_deploy
from tests.test_linger import invocations, login_user, stub_loginctl

# The systemd-shape deployment/setup contract, pinned to the systemd
# impl on every host (the conftest fixture documents the seam).
pytestmark = pytest.mark.usefixtures("systemd_scheduler")

@pytest.fixture(autouse=True)
def _default_command_lookup(monkeypatch):
    """Issue #140: the installed `orbi` CLI is a required
    command; the orchestration tests must not depend on whether the
    CLI happens to be installed on the test machine. The dedicated
    `check_commands` tests re-stub `shutil.which` themselves."""
    monkeypatch.setattr(
        setup_checks.shutil, "which",
        lambda name: f"/usr/bin/{name}",
    )


@pytest.fixture(autouse=True)
def _cli_source_world(monkeypatch, tmp_path):
    """Issue #152: the setup's CLI step checks the RUNNING process's
    `orbi` import source. The test world simulates a CLI
    running from its own checkout (an editable install of
    `make_repo`'s `tmp_path/repo`); a test that needs a drifted
    source re-points `world["module_file"]` before calling
    `run_setup`."""
    import types

    world = {"module_file": tmp_path / "repo" / "src" / "orbi" / "__init__.py"}
    stub = types.SimpleNamespace(
        module_file=lambda: world["module_file"],
        PACKAGE_DIR=Path("src") / "orbi",
        reinstall_args=lambda repo_dir: [
            "uv", "tool", "install", "--force", "--reinstall",
            "--editable", "--python", "python3", str(repo_dir),
        ],
        reinstall_command=lambda repo_dir: (
            "uv tool install --force --reinstall --editable "
            f"--python python3 {repo_dir}"
        ),
    )
    monkeypatch.setattr(pilot_setup, "cli_source", stub)
    return world


VALID_DEFS = [
    {"role": "queue", "name": "ai-ready", "color": "1d76db", "description": "dispatched"},
    {"role": "in_progress", "name": "ai-in-progress", "color": "fbca04", "description": "work"},
    {"role": "pr_opened", "name": "ai-pr-opened", "color": "0e8a16", "description": "pr"},
    {"role": "fix_needed", "name": "ai-fix-needed", "color": "fbca04", "description": "fix"},
    {"role": "merged", "name": "ai-merged", "color": "0e8a16", "description": "merged"},
    {"role": "blocked", "name": "ai-blocked", "color": "d73a4a", "description": "blocked"},
    {"role": "awaiting_merge", "name": "ai-awaiting-merge", "color": "5319e7", "description": "awaiting merge"},
    {"role": "priority", "name": "p0", "color": "fbca04", "description": "urgent"},
    # Issue #93: the Epic marker is platform state (the claim scan
    # skips `ai-epic`), so it is part of the platform label set.
    {"role": "epic", "name": "ai-epic", "color": "bfdadc", "description": "epic"},
    # Issue #98: the Release task marker is platform state (the ready
    # scan routes `ai-ready`+`ai-release` to the release state machine),
    # so it is part of the platform label set.
    {"role": "release", "name": "ai-release", "color": "5319e7", "description": "release"},
    # Issue #209/#537: ticket-only content is a separately dispatched
    # type; the content marker moved off the ops name to its own label.
    {"role": "content_only", "name": "ai-content-only", "color": "d4c5f9", "description": "content"},
    {"role": "ops_only", "name": "ai-ops-only", "color": "0e8a16", "description": "ops"},
    # Issue #763: the human acceptance gate — a human-only label the
    # Runner never touches; setup provisions it so the gate is ready.
    {"role": "human_review", "name": "ai-human-review", "color": "d93f0b", "description": "human"},
    # Issue #1088: the thin-ticket clarification gate's waiting state —
    # the Runner swaps `ai-ready` for it when the ticket is too thin.
    {"role": "needs_detail", "name": "ai-needs-detail", "color": "fbca04", "description": "detail"},
]


def write_labels_toml(tmp_path: Path, defs: list[dict]) -> Path:
    lines = []
    for entry in defs:
        lines.append("[[label]]")
        for key in ("role", "name", "color", "description"):
            lines.append(f'{key} = "{entry[key]}"')
        lines.append("")
    lines.append("[reserved]")
    lines.append('bug = "bug"')
    lines.append("")
    path = tmp_path / "labels.toml"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def make_repo(tmp_path: Path) -> Path:
    """A deployment checkout carrying unit templates and labels.toml."""
    repo = tmp_path / "repo"
    systemd = repo / "systemd"
    systemd.mkdir(parents=True)
    (systemd / "orbi@.service").write_text(
        "[Service]\nExecStart=/usr/bin/python3 bootstrap_runner.py\n",
        encoding="utf-8",
    )
    (systemd / "orbi@.timer").write_text(
        "[Timer]\nOnCalendar=*-*-* *:00/5\n", encoding="utf-8",
    )
    # Issue #2609: the weekly insights unit pair of the same deployment.
    (systemd / "orbi-insights@.service").write_text(
        "[Service]\nExecStart=%h/.local/bin/orbi insights\n",
        encoding="utf-8",
    )
    (systemd / "orbi-insights@.timer").write_text(
        "[Timer]\nOnCalendar=Mon *-*-* 04:00:00\nPersistent=true\n"
        "Unit=orbi-insights@%i.service\n", encoding="utf-8",
    )
    write_labels_toml(repo, VALID_DEFS)
    return repo


def make_config(tmp_path: Path, repo_dir: Path,
                source_repos: list[str] | None = None,
                max_concurrency: int = 1) -> Path:
    config = tmp_path / "orbi.toml"
    config.write_text(
        "source_repos = ["
        + ", ".join(f'"{r}"' for r in (source_repos or ["owner.invalid/repo"]))
        + f']\nrepo_dir = "{repo_dir}"\nbase_branch = "main"\n'
        + f'max_concurrency = {max_concurrency}\n',
        encoding="utf-8",
    )
    return config


def fake_run_factory(state: dict):
    """A run_command double driven by `state` (a dict of call counters)."""
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        head = list(command)
        if head[:3] == ["git", "rev-parse", "HEAD"]:
            return "0123456789abcdef0123456789abcdef01234567"
        if head[:2] == ["git", "config"]:
            return state.get(
                "origin_url", "git@github.com:owner.invalid/repo.git",
            )
        if head[:2] == ["git", "ls-remote"]:
            if state.get("ssh_down"):
                raise subprocess.CalledProcessError(
                    128, command,
                    stderr="git@github.com: Permission denied (publickey).",
                )
            return "abc\tHEAD"
        if head[:2] == ["git", "remote"]:
            return "origin"
        if head[:3] == ["git", "branch", "--show-current"]:
            return "main"
        if head[:2] == ["git", "status"]:
            return ""
        if head[:3] == ["git", "check-ignore", "--quiet"]:
            # `.orbi/` counts as untracked until the setup pins it in the
            # local exclude (Issue #1367).
            raise subprocess.CalledProcessError(1, command)
        if head[:4] == ["git", "rev-parse", "--git-path", "info/exclude"]:
            return ".git/info/exclude"
        if head[:3] == ["git", "fetch", "origin"]:
            return ""
        if head[:3] == ["git", "rev-parse", "origin/main"]:
            return "0123456789abcdef0123456789abcdef01234567"
        if head[:2] == ["gh", "--version"]:
            return "gh version 2.104.0 (2025-05-01)\n"
        if head[:2] == ["gh", "auth"]:
            return ""
        if head[:3] == ["gh", "repo", "view"]:
            return (
                '{"nameWithOwner":"owner.invalid/repo",'
                '"viewerPermission":"ADMIN",'
                '"defaultBranchRef":{"name":"main"}}'
            )
        if head[:3] == ["gh", "label", "list"]:
            existing = state.get("existing_labels", [])
            # Real gh prints zero bytes with exit 0 for an empty label set.
            return json.dumps(existing) if existing else ""
        if head[:3] == ["gh", "label", "create"]:
            return ""
        if head[:3] == ["systemctl", "--user", "show"]:
            if "-p" in command and command[command.index("-p") + 1] == "ActiveState":
                unit = command[-1]
                return state.get(
                    f"active_state:{unit}", state.get("active_state", "active"),
                )
            return "loaded"
        if head[:3] == ["systemctl", "--user", "enable"]:
            state[f"is_enabled:{command[-1]}"] = "enabled"
            state[f"active_state:{command[-1]}"] = "active"
            return ""
        if head[:3] == ["systemctl", "--user", "disable"]:
            state[f"is_enabled:{command[-1]}"] = "disabled"
            state[f"active_state:{command[-1]}"] = "inactive"
            return ""
        if head[:3] == ["systemctl", "--user", "is-enabled"]:
            unit = command[-1]
            value = state.get(
                f"is_enabled:{unit}", state.get("is_enabled", "enabled"),
            )
            if value == "enabled":
                return value
            # Real systemctl: a not-enabled unit exits 1 with the state
            # word on stdout (Issue #339).
            raise subprocess.CalledProcessError(
                1, command, output=value,
            )
        if head[:3] == ["systemctl", "--user", "list-timers"]:
            return state.get(
                "list_timers",
                "NEXT\n"
                "Thu 2026-08-27 10:00:00 +08        1min "
                "Thu 2026-08-27 09:45:00 +08    15min ago "
                "orbi@1.timer                orbi@1.service\n"
                "Fri 2026-08-27 10:05:00 +08        6min "
                "Thu 2026-08-27 10:00:00 +08     5min ago "
                "orbi@2.timer                orbi@2.service\n",
            )
        # An already-lingering user; the off state and the refusal run
        # a REAL stubbed loginctl on PATH (tests/test_linger.py).
        if head[:2] == ["loginctl", "show-user"]:
            return state.get("linger", "Linger=yes")
        if head[:2] == ["systemctl", "--user"] and head[2] in (
            "daemon-reload", "enable",
        ):
            return ""
        # Issue #152: the editable tool install (uv tool install ...).
        if head[:2] == ["uv", "tool"]:
            return ""
        # The compatible-interpreter selection probes the system python3
        # through the same seam when a reinstall is actually about to
        # happen (Issue #2001): report the probe interpreter compatible.
        if list(command[1:3]) == ["-S", "-c"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(f"unexpected command: {command}")

    return fake_run, calls


def ok_command(command, **kwargs):
    """A run_command double for the setup gates whose probes succeed.

    `gh --version` reports a `gh` above the documented minimum
    (Issue #2497); every other command answers with the generic word the
    older doubles returned.
    """
    if list(command) == ["gh", "--version"]:
        return "gh version 2.104.0 (2025-05-01)\n"
    return "loaded"


def test_fake_run_factory_rejects_an_unexpected_command():
    fake_run, _ = fake_run_factory({})
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run(["definitely", "not", "a", "known", "command"])


# --- labels.toml: the single source of truth -------------------------------


def test_awaiting_merge_label_matches_resumable_workflow_direction():
    labels = tomllib.loads(
        (Path(__file__).resolve().parent.parent / "src" / "orbi" / "labels.toml").read_text(
            encoding="utf-8",
        ),
    )["label"]
    awaiting_merge = next(
        label for label in labels if label["name"] == "ai-awaiting-merge"
    )
    workflow = " ".join(
        (Path(__file__).resolve().parent.parent / "docs" / "workflow.mdx")
        .read_text(encoding="utf-8")
        .split(),
    )

    assert awaiting_merge["description"] == (
        "Reviewed PR delivered; Orbi merges once the maintainer clears the named blocker"
    )
    # Issue #1745: the label still promises the merge ("once the maintainer
    # clears the blocker") and the workflow page says who merges and when —
    # including the deferral cost, so the two do not drift apart.
    assert "comment names the maintainer action" in workflow
    assert "then Orbi merges the named PR head" in workflow
    assert "tick whose queue is otherwise empty" in workflow


def test_load_label_defs_parses_all_platform_labels(tmp_path):
    path = write_labels_toml(tmp_path, VALID_DEFS)
    defs = pilot_setup.load_label_defs(path)
    assert [entry["name"] for entry in defs] == [
        "ai-ready", "ai-in-progress", "ai-pr-opened",
        "ai-fix-needed", "ai-merged", "ai-blocked", "ai-awaiting-merge",
        "p0", "ai-epic",
        "ai-release", "ai-content-only", "ai-ops-only",
        "ai-human-review", "ai-needs-detail",
    ]
    assert defs[0] == {
        "name": "ai-ready", "color": "1d76db", "description": "dispatched",
    }


def test_load_label_defs_rejects_a_missing_platform_label(tmp_path):
    """Issue #2347: every role appears exactly once; a missing role is a
    fail-fast error naming it, so no delivery state silently disappears."""
    defs = [entry for entry in VALID_DEFS if entry["role"] != "priority"]
    path = write_labels_toml(tmp_path, defs)
    with pytest.raises(pilot_setup.SetupError, match="priority"):
        pilot_setup.load_label_defs(path)


def test_load_label_defs_rejects_an_unknown_role(tmp_path):
    defs = VALID_DEFS + [
        {"role": "ai-unknown", "name": "ai-unknown", "color": "bfdadc",
         "description": "x"},
    ]
    path = write_labels_toml(tmp_path, defs)
    with pytest.raises(pilot_setup.SetupError, match="unknown label role"):
        pilot_setup.load_label_defs(path)


def test_load_label_defs_rejects_a_missing_queue_role(tmp_path):
    """The queue role is required: without it nothing is claimable."""
    defs = [entry for entry in VALID_DEFS if entry["role"] != "queue"]
    path = write_labels_toml(tmp_path, defs)
    with pytest.raises(pilot_setup.SetupError, match="missing label roles"):
        pilot_setup.load_label_defs(path)


def test_load_label_defs_rejects_duplicate_names(tmp_path):
    defs = [dict(entry) for entry in VALID_DEFS]
    defs[1]["name"] = defs[0]["name"]
    path = write_labels_toml(tmp_path, defs)
    with pytest.raises(pilot_setup.SetupError, match="duplicate"):
        pilot_setup.load_label_defs(path)


def test_load_label_defs_rejects_a_bad_color(tmp_path):
    defs = [dict(entry) for entry in VALID_DEFS]
    defs[0]["color"] = "red"
    path = write_labels_toml(tmp_path, defs)
    with pytest.raises(pilot_setup.SetupError, match="color"):
        pilot_setup.load_label_defs(path)


def test_load_label_defs_rejects_an_empty_description(tmp_path):
    defs = [dict(entry) for entry in VALID_DEFS]
    defs[0]["description"] = ""
    path = write_labels_toml(tmp_path, defs)
    with pytest.raises(pilot_setup.SetupError, match="description"):
        pilot_setup.load_label_defs(path)


def test_load_label_defs_rejects_a_missing_file(tmp_path):
    with pytest.raises(pilot_setup.SetupError, match="labels.toml"):
        pilot_setup.load_label_defs(tmp_path / "labels.toml")


def test_load_label_defs_rejects_malformed_toml(tmp_path):
    path = tmp_path / "labels.toml"
    path.write_text("label = 3\n", encoding="utf-8")
    with pytest.raises(pilot_setup.SetupError, match="labels.toml"):
        pilot_setup.load_label_defs(path)


def test_committed_labels_toml_covers_every_platform_label():
    """The packaged labels.toml defines exactly the platform roles, once
    each (Issue #2347), with valid colors and non-empty descriptions."""
    path = Path(__file__).resolve().parent.parent / "src" / "orbi" / "labels.toml"
    defs = pilot_setup.load_label_defs(path)
    assert len(defs) == len(label_data.PLATFORM_ROLES)
    assert len({entry["name"] for entry in defs}) == len(defs)


def test_committed_labels_toml_descriptions_fit_the_github_limit():
    """Issue #530: labels.toml is the source of truth `orbi setup` syncs
    to GitHub, and the real GitHub API rejects a description longer than
    100 characters (`gh label edit` → HTTP 422 "description is too long"
    on the live repos). A longer description would fail every setup run."""
    path = Path(__file__).resolve().parent.parent / "src" / "orbi" / "labels.toml"
    for entry in pilot_setup.load_label_defs(path):
        assert len(entry["description"]) <= 100, entry["name"]


def test_committed_labels_toml_points_at_the_real_setup_entry():
    """Issue #298: the labels.toml header is the usage note of the single
    source of truth — it must name the real `orbi setup --config orbi.toml`
    entry, never the phantom `orbi.py` (the checkout root deliberately
    carries no such file; a flat file named like the package would shadow
    the installed package, Issue #168)."""
    path = Path(__file__).resolve().parent.parent / "src" / "orbi" / "labels.toml"
    text = path.read_text(encoding="utf-8")
    assert "orbi.py" not in text, (
        "labels.toml references the non-existent `orbi.py` entry "
        "(Issue #298)"
    )
    assert "orbi setup --config orbi.toml" in text, (
        "labels.toml must name the real setup entry "
        "`orbi setup --config orbi.toml`"
    )


# --- prerequisites: commands and auth ---------------------------------------


def test_check_commands_reports_the_required_commands(monkeypatch):
    monkeypatch.setattr(
        setup_checks.shutil, "which",
        lambda name: f"/usr/bin/{name}",
    )
    result = pilot_setup.check_commands(run_command=ok_command)
    assert result == {
        "git": "/usr/bin/git",
        "gh": "/usr/bin/gh",
        # Issue #156: setup calls `uv tool install` in the CLI editable
        # step (Issue #152), so uv is a checked prerequisite too.
        "uv": "/usr/bin/uv",
        # Issue #140: the installed CLI is a prerequisite too (the
        # systemd entry it documents must exist on the machine).
        "orbi": "/usr/bin/orbi",
        "systemd": "session-ok",
    }


def test_check_commands_refuses_a_gh_older_than_the_documented_minimum():
    """Issue #2497: Ubuntu 24.04's packaged `gh` is 2.45.0 and setup used
    to pass it; the commands step now refuses it with one line naming the
    installed version and the 2.99.0 minimum."""
    with pytest.raises(pilot_setup.SetupError) as excinfo:
        pilot_setup.check_commands(
            run_command=lambda command, **kwargs: (
                "gh version 2.45.0 (2024-05-01)\n"
            ),
        )
    reason = str(excinfo.value)
    assert "2.45.0" in reason
    assert "2.99.0" in reason


def test_check_commands_fails_fast_on_a_missing_command(monkeypatch):
    monkeypatch.setattr(
        setup_checks.shutil, "which",
        lambda name: None if name == "gh" else f"/usr/bin/{name}",
    )
    with pytest.raises(pilot_setup.SetupError, match="gh"):
        pilot_setup.check_commands(
            run_command=lambda command, **kwargs: "loaded",
        )


def test_check_commands_fails_fast_when_uv_is_missing(monkeypatch):
    """Issue #156: a machine with the CLI but no uv used to fail only in
    the later CLI editable install step with an indirect error. The
    prerequisite check must fail fast at the commands step, name uv and
    carry actionable install guidance (the official uv installer, verified
    against https://docs.astral.sh/uv/getting-started/installation/)."""
    monkeypatch.setattr(
        setup_checks.shutil, "which",
        lambda name: None if name == "uv" else f"/usr/bin/{name}",
    )
    with pytest.raises(pilot_setup.SetupError) as excinfo:
        pilot_setup.check_commands(run_command=ok_command)
    reason = str(excinfo.value)
    assert "uv" in reason
    assert "curl -LsSf https://astral.sh/uv/install.sh | sh" in reason
    assert "https://docs.astral.sh/uv/" in reason


def test_check_commands_fails_fast_on_an_unsupported_platform(monkeypatch):
    """Issue #849: the platform dispatch raises the honest limitation
    error; the setup gate reports it as a SetupError, never a
    traceback."""
    from orbi import scheduler

    def refuse(system=None):
        raise scheduler.UnsupportedPlatformError(
            "orbi has no scheduler support for platform 'FreeBSD'"
        )

    monkeypatch.setattr(scheduler, "detect", refuse)
    with pytest.raises(pilot_setup.SetupError, match="FreeBSD"):
        pilot_setup.check_commands(run_command=lambda c, **k: "")


def test_check_commands_fails_fast_without_a_user_bus(monkeypatch):
    monkeypatch.setattr(
        setup_checks.shutil, "which",
        lambda name: f"/usr/bin/{name}",
    )
    def no_user_bus(command, **kwargs):
        if list(command) == ["gh", "--version"]:
            return "gh version 2.104.0 (2025-05-01)\n"
        raise subprocess.CalledProcessError(
            1, command, stderr="Failed to connect to user scope bus",
        )

    with pytest.raises(
        pilot_setup.SetupError, match="user session unavailable",
    ):
        pilot_setup.check_commands(run_command=no_user_bus)


def test_check_auth_passes_when_gh_is_logged_in():
    pilot_setup.check_auth(run_command=lambda command, **kwargs: "")
    # no exception: logged in


def test_check_auth_fails_fast_when_gh_is_not_logged_in():
    with pytest.raises(pilot_setup.SetupError, match="gh auth"):
        pilot_setup.check_auth(
            run_command=lambda command, **kwargs: (
                (_ for _ in ()).throw(
                    subprocess.CalledProcessError(
                        1, command, stderr="not logged in",
                    )
                )
            ),
        )


# --- repo permission check ---------------------------------------------------


def test_check_repo_reports_permission_and_default_branch():
    result = pilot_setup.check_repo(
        "owner.invalid/repo",
        run_command=lambda command, **kwargs: (
            json.dumps({
                "nameWithOwner": "owner.invalid/repo",
                "viewerPermission": "WRITE",
                "defaultBranchRef": {"name": "main"},
            })
        ),
    )
    assert result == {
        "repo": "owner.invalid/repo",
        "permission": "WRITE",
        "default_branch": "main",
    }


def test_check_repo_parses_json_after_a_wrapper_preamble():
    raw = (
        "mise ~/.config/mise/config.toml tools: gh@2.100.0\n"
        "0\n"
        '{"nameWithOwner":"owner.invalid/repo",'
        '"viewerPermission":"WRITE",'
        '"defaultBranchRef":{"name":"main"}}'
    )
    result = pilot_setup.check_repo(
        "owner.invalid/repo",
        run_command=lambda command, **kwargs: raw,
    )
    assert result == {
        "repo": "owner.invalid/repo",
        "permission": "WRITE",
        "default_branch": "main",
    }


def test_check_repo_fails_fast_on_a_read_only_repo():
    with pytest.raises(pilot_setup.SetupError, match="permission"):
        pilot_setup.check_repo(
            "owner.invalid/repo",
            run_command=lambda command, **kwargs: (
                json.dumps({
                    "nameWithOwner": "owner.invalid/repo",
                    "viewerPermission": "READ",
                    "defaultBranchRef": {"name": "main"},
                })
            ),
        )


def test_check_repo_fails_fast_when_the_repo_is_missing():
    with pytest.raises(pilot_setup.SetupError, match="no-such"):
        pilot_setup.check_repo(
            "nobody/no-such",
            run_command=lambda command, **kwargs: (
                (_ for _ in ()).throw(
                    subprocess.CalledProcessError(
                        1, command,
                        stderr="Could not resolve to a Repository",
                    )
                )
            ),
        )


def test_check_repo_fails_fast_on_unparseable_output():
    with pytest.raises(pilot_setup.SetupError, match="parse"):
        pilot_setup.check_repo(
            "owner.invalid/repo",
            run_command=lambda command, **kwargs: "not-json",
        )


# Issue #613: an installation token (ghs_) has no meaningful
# `viewerPermission` (always empty), but the App's issues:write does
# manage labels — check_repo must probe the real capability instead of
# failing on the empty field.


def _installation_run_factory(permission="", token="ghs_installationtoken"):
    """Build a fake run_command: repo view returns `permission`, auth
    token returns `token`, gh api create/delete succeed (real API
    verified 2026-09-09: create → 201 JSON, delete → 204)."""
    def fake_run(command, **kwargs):
        if command[:3] == ["gh", "repo", "view"]:
            return json.dumps({
                "nameWithOwner": "owner.invalid/repo",
                "viewerPermission": permission,
                "defaultBranchRef": {"name": "main"},
            })
        if command == ["gh", "auth", "token"]:
            return token
        if command[:2] == ["gh", "api"]:
            return ""
        raise AssertionError(f"unexpected command: {command}")
    return fake_run


def test_check_repo_probes_labels_for_an_installation_token():
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return _installation_run_factory()(command, **kwargs)

    result = pilot_setup.check_repo("owner.invalid/repo", run_command=fake_run)
    assert result == {
        "repo": "owner.invalid/repo",
        "permission": "INSTALLATION",
        "default_branch": "main",
    }
    api_calls = [c for c in calls if c[:2] == ["gh", "api"]]
    assert len(api_calls) == 2
    create, delete = api_calls
    assert create[:5] == ["gh", "api", "-X", "POST", "repos/owner.invalid/repo/labels"]
    name_args = [arg for arg in create if arg.startswith("name=")]
    assert len(name_args) == 1
    probe_name = name_args[0][len("name="):]
    assert probe_name.startswith("orbi-setup-probe-")
    # Issue #2586: the probe runs through the shared GitHub write retry,
    # whose `gh api` calls carry gh's documented `--include` so a 5xx is
    # classified from the response status.
    assert "--include" in create
    assert delete == [
        "gh", "api", "-X", "DELETE",
        f"repos/owner.invalid/repo/labels/{probe_name}", "--include",
    ]


def test_installation_fake_rejects_an_unexpected_command():
    with pytest.raises(AssertionError, match="unexpected command"):
        _installation_run_factory()(["gh", "surprise"])


def test_check_repo_fails_fast_when_an_installation_token_cannot_write_labels():
    def fake_run(command, **kwargs):
        if command[:2] == ["gh", "api"]:
            raise subprocess.CalledProcessError(
                1, command,
                stderr="Resource not accessible by integration",
            )
        return _installation_run_factory()(command, **kwargs)

    with pytest.raises(pilot_setup.SetupError, match="installation token"):
        pilot_setup.check_repo("owner.invalid/repo", run_command=fake_run)


def test_check_repo_fails_fast_when_the_probe_label_delete_fails():
    created_names = []

    def fake_run(command, **kwargs):
        if command[:2] == ["gh", "api"]:
            if command[3] == "POST":
                for arg in command:
                    if arg.startswith("name="):
                        created_names.append(arg[len("name="):])
                return ""
            raise subprocess.CalledProcessError(1, command, stderr="boom")
        return _installation_run_factory()(command, **kwargs)

    with pytest.raises(pilot_setup.SetupError, match="probe cleanup") as excinfo:
        pilot_setup.check_repo("owner.invalid/repo", run_command=fake_run)
    # The readable failure names the probe label a human may have to
    # delete by hand.
    assert created_names[0] in str(excinfo.value)


def test_check_repo_fails_fast_on_an_empty_permission_for_a_user_token():
    fake_run = _installation_run_factory(token="gho_usertoken")
    with pytest.raises(pilot_setup.SetupError, match="insufficient permission"):
        pilot_setup.check_repo("owner.invalid/repo", run_command=fake_run)


def test_check_repo_treats_an_unreadable_token_as_a_user_token():
    def fake_run(command, **kwargs):
        if command == ["gh", "auth", "token"]:
            raise subprocess.CalledProcessError(
                1, command, stderr="not logged in",
            )
        return _installation_run_factory()(command, **kwargs)

    with pytest.raises(pilot_setup.SetupError, match="insufficient permission"):
        pilot_setup.check_repo("owner.invalid/repo", run_command=fake_run)


def test_check_repo_without_probe_reports_unverified_label_capability():
    """Issue #2685: the read-only `orbi check` path reports an empty
    installation-token viewerPermission as unverified without issuing
    the create+delete label probe."""
    calls = []

    def fake_run(command, **kwargs):
        calls.append(list(command))
        return _installation_run_factory()(command, **kwargs)

    result = pilot_setup.check_repo(
        "owner.invalid/repo", run_command=fake_run, probe_labels=False,
    )
    assert result == {
        "repo": "owner.invalid/repo",
        "permission": "INSTALLATION",
        "default_branch": "main",
        "label_capability": "unverified",
    }
    assert [c for c in calls if c[:2] == ["gh", "api"]] == []


def test_run_setup_still_probes_labels_for_an_installation_token(tmp_path):
    """Issue #2685: `orbi setup` keeps the create+delete probe."""
    repo, installed, state = make_run_state(tmp_path)
    base_run, _ = fake_run_factory(state)
    calls = []

    def fake_run(command, **kwargs):
        calls.append(list(command))
        head = list(command)
        if head == ["gh", "auth", "token"]:
            return "ghs_installationtoken"
        if head[:3] == ["gh", "repo", "view"]:
            return json.dumps({
                "nameWithOwner": "owner.invalid/repo",
                "viewerPermission": "",
                "defaultBranchRef": {"name": "main"},
            })
        if head[:2] == ["gh", "api"]:
            return ""
        return base_run(command, **kwargs)

    config = config_domain.load_config(make_config(tmp_path, repo))
    result = pilot_setup.run_setup(
        config, installed, run_command=fake_run,
    )
    assert result["repos"][0]["permission"] == "INSTALLATION"
    api_calls = [c for c in calls if c[:2] == ["gh", "api"]]
    assert len(api_calls) == 2
    assert api_calls[0][:4] == ["gh", "api", "-X", "POST"]
    assert api_calls[1][:4] == ["gh", "api", "-X", "DELETE"]


def test_run_setup_still_fails_when_an_installation_token_cannot_write_labels(
    tmp_path,
):
    """Issue #2685: a failing probe still stops setup with the existing
    repair message."""
    repo, installed, state = make_run_state(tmp_path)
    base_run, _ = fake_run_factory(state)

    def fake_run(command, **kwargs):
        head = list(command)
        if head == ["gh", "auth", "token"]:
            return "ghs_installationtoken"
        if head[:3] == ["gh", "repo", "view"]:
            return json.dumps({
                "nameWithOwner": "owner.invalid/repo",
                "viewerPermission": "",
                "defaultBranchRef": {"name": "main"},
            })
        if head[:2] == ["gh", "api"]:
            raise subprocess.CalledProcessError(
                1, command, stderr="Resource not accessible by integration",
            )
        return base_run(command, **kwargs)

    config = config_domain.load_config(make_config(tmp_path, repo))
    with pytest.raises(pilot_setup.SetupError, match="installation token cannot manage labels"):
        pilot_setup.run_setup(config, installed, run_command=fake_run)


# --- label alignment ---------------------------------------------------------


def test_align_labels_creates_missing_and_edits_drifted(tmp_path):
    state = {"existing_labels": [
        dict(entry) for entry in VALID_DEFS
    ] + [
        {"name": "bug", "color": "d73a4a",
         "description": "Something isn't working"},
    ]}
    # p0 is drifted (color and description), ai-ready already matches.
    state["existing_labels"] = [
        entry
        for entry in state["existing_labels"]
        if entry["name"] != "p0"
    ] + [
        {"name": "p0", "color": "000000", "description": "old"},
    ]
    fake_run, calls = fake_run_factory(state)
    repo = make_repo(tmp_path)
    result = pilot_setup.align_labels(
        "owner.invalid/repo",
        pilot_setup.load_label_defs(repo / "labels.toml"),
        run_command=fake_run,
    )
    assert result["repo"] == "owner.invalid/repo"
    assert result["aligned"] == 14
    assert result["total"] == 14
    # Only the drifted p0 label is written; ai-ready already matches and
    # the business label `bug` is never touched.
    creates = [c for c in calls if c[:3] == ["gh", "label", "create"]]
    assert len(creates) == 1
    assert creates[0][:3] == ["gh", "label", "create"]
    assert creates[0][3] == "p0"
    assert "--force" in creates[0]
    assert "--color" in creates[0]
    assert "--description" in creates[0]
    assert "--repo" in creates[0]


def test_align_labels_is_idempotent_when_everything_matches(tmp_path):
    state = {"existing_labels": [dict(entry) for entry in VALID_DEFS]}
    fake_run, calls = fake_run_factory(state)
    repo = make_repo(tmp_path)
    result = pilot_setup.align_labels(
        "owner.invalid/repo",
        pilot_setup.load_label_defs(repo / "labels.toml"),
        run_command=fake_run,
    )
    assert result["aligned"] == 14
    assert [c for c in calls if c[:3] == ["gh", "label", "create"]] == []


def test_align_labels_reports_partial_alignment(tmp_path):
    state = {"existing_labels": []}
    fake_run, calls = fake_run_factory(state)
    repo = make_repo(tmp_path)
    result = pilot_setup.align_labels(
        "owner.invalid/repo",
        pilot_setup.load_label_defs(repo / "labels.toml"),
        run_command=fake_run,
    )
    assert result["aligned"] == 14
    assert result["total"] == 14
    assert len([c for c in calls if c[:3] == ["gh", "label", "create"]]) == 14


def test_align_labels_treats_empty_gh_label_list_output_as_empty_set(tmp_path):
    """Issue #2754: a fresh repo with an empty label set makes gh print
    zero bytes and exit 0; setup must create every platform label."""
    state = {"existing_labels": []}
    fake_run, calls = fake_run_factory(state)
    repo = make_repo(tmp_path)
    defs = pilot_setup.load_label_defs(repo / "labels.toml")

    result = pilot_setup.align_labels(
        "owner.invalid/repo", defs, run_command=fake_run,
    )

    assert result == {
        "repo": "owner.invalid/repo",
        "aligned": len(defs),
        "total": len(defs),
    }
    creates = [c for c in calls if c[:3] == ["gh", "label", "create"]]
    assert len(creates) == len(defs)
    assert all("--force" in command for command in creates)


def test_align_labels_fails_fast_on_a_label_write_error(tmp_path):
    state = {"existing_labels": []}
    fake_run, calls = fake_run_factory(state)

    def failing(command, **kwargs):
        if command[:3] == ["gh", "label", "create"]:
            raise subprocess.CalledProcessError(
                1, command, stderr="boom",
            )
        return fake_run(command, **kwargs)

    repo = make_repo(tmp_path)
    with pytest.raises(pilot_setup.SetupError, match="label"):
        pilot_setup.align_labels(
            "owner.invalid/repo",
            pilot_setup.load_label_defs(repo / "labels.toml"),
            run_command=failing,
        )


def test_align_labels_creates_concurrently_with_at_most_six_in_flight(
    tmp_path,
):
    """Contention evidence (Issue #1599): six creates meet a barrier of
    six, so the creates really overlap and never exceed 6 in flight."""
    state = {"existing_labels": []}
    fake_run, calls = fake_run_factory(state)
    repo = make_repo(tmp_path)
    lock = threading.Lock()
    barrier = threading.Barrier(6, timeout=5)
    inflight = 0
    peak = 0
    first = True

    def tracking_run(command, **kwargs):
        nonlocal inflight, peak, first
        # The single `gh label list` read is the first call; every
        # create afterwards blocks on the barrier.
        if first:
            first = False
            return fake_run(command, **kwargs)
        with lock:
            inflight += 1
            peak = max(peak, inflight)
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass
        finally:
            with lock:
                inflight -= 1
        return ""

    result = pilot_setup.align_labels(
        "owner.invalid/repo",
        pilot_setup.load_label_defs(repo / "labels.toml"),
        run_command=tracking_run,
    )
    assert result["aligned"] == 14
    # Exactly 6: sequential would peak at 1, unbounded at 14.
    assert peak == 6


def test_align_labels_names_the_first_failure_by_definition_order(tmp_path):
    """Issue #1599: when several creates fail, the reported label is the
    first one in definition order, with the unchanged message format."""
    state = {"existing_labels": []}
    calls = []

    def failing(command, **kwargs):
        calls.append(command)
        # The single `gh label list` read is the first call; every
        # create afterwards fails.
        if len(calls) == 1:
            return json.dumps(state["existing_labels"])
        raise subprocess.CalledProcessError(1, command, stderr="boom")

    repo = make_repo(tmp_path)
    defs = pilot_setup.load_label_defs(repo / "labels.toml")
    with pytest.raises(pilot_setup.SetupError) as excinfo:
        pilot_setup.align_labels("owner.invalid/repo", defs, run_command=failing)
    first = defs[0]["name"]
    assert str(excinfo.value).startswith(
        f"label alignment failed for owner.invalid/repo: {first} "
        "(gh label create failed: ",
    )


# --- Issue #2586: setup retries a transient GitHub 5xx -----------------------


# The exact sentence a `gh label create` failure carried in the release gate
# run of 2026-12-06 that aborted setup.
TRANSIENT_502 = (
    "HTTP 502: Server Error "
    "(https://api.github.com/repos/owner.invalid/repo/labels)"
)


@pytest.mark.parametrize("status", [403, 422])
def test_align_labels_does_not_retry_a_permission_or_validation_failure(
    tmp_path, status,
):
    """Issue #2586: a 403/422 is not transient — one attempt, same message."""
    repo = make_repo(tmp_path)
    defs = pilot_setup.load_label_defs(repo / "labels.toml")
    attempts = []

    def failing(command, **kwargs):
        if list(command)[:3] == ["gh", "label", "list"]:
            return "[]"
        attempts.append(list(command))
        raise subprocess.CalledProcessError(
            1, command, stderr=f"HTTP {status}: failure",
        )

    with pytest.raises(pilot_setup.SetupError) as excinfo:
        pilot_setup.align_labels(
            "owner.invalid/repo", defs, run_command=failing,
        )

    assert str(excinfo.value).startswith(
        f"label alignment failed for owner.invalid/repo: {defs[0]['name']} "
        "(gh label create failed: ",
    )
    # Every label was attempted exactly once (no retry of the write).
    assert len(attempts) == len({call[3] for call in attempts})


def test_align_labels_fails_after_bounded_retries_on_a_persistent_502(
    tmp_path,
):
    """Issue #2586: an always-502 still fails, after the bounded retries."""
    repo = make_repo(tmp_path)
    defs = pilot_setup.load_label_defs(repo / "labels.toml")
    first_name = defs[0]["name"]
    attempts = []

    def failing(command, **kwargs):
        head = list(command)
        if head[:3] == ["gh", "label", "list"]:
            return "[]"
        if head[3] == first_name:
            attempts.append(head)
            raise subprocess.CalledProcessError(
                1, command, stderr=TRANSIENT_502,
            )
        return ""

    with pytest.raises(pilot_setup.SetupError) as excinfo:
        pilot_setup.align_labels(
            "owner.invalid/repo", defs, run_command=failing,
        )

    assert str(excinfo.value).startswith(
        f"label alignment failed for owner.invalid/repo: {first_name} "
        "(gh label create failed: ",
    )
    assert len(attempts) == github.GH_WRITE_MAX_ATTEMPTS


# --- units -------------------------------------------------------------------


def test_install_units_step_reports_install_state(tmp_path):
    state = {}
    fake_run, calls = fake_run_factory(state)
    repo = make_repo(tmp_path)
    installed = tmp_path / "units"
    result = pilot_setup.install_units_step(
        repo, installed, max_concurrency=1, run_command=fake_run,
    )
    assert result["service"]["installed"] is True
    assert result["service"]["installed_path"] == str(
        installed / "orbi@.service",
    )
    assert result["service"]["sha256"] == systemd_deploy.sha256_hex(
        installed / "orbi@.service",
    )
    # Issue #189/#827: setup reports the CONFIGURED timer set — the
    # capacity, never a fixed instance list.
    instances = result["timer"]["instances"]
    assert sorted(instances) == ["orbi@1.timer"]
    assert instances["orbi@1.timer"]["enabled"] is True
    assert instances["orbi@1.timer"]["active"] is True
    assert instances["orbi@1.timer"]["next"] == (
        "Thu 2026-08-27 10:00:00 +08"
    )
    # The install itself is the systemd_deploy idempotent install:
    # @1 enabled, the surplus @2..@5 disabled.
    assert ["systemctl", "--user", "daemon-reload"] in calls
    assert [
        "systemctl", "--user", "enable", "--now", "orbi@1.timer",
    ] in calls
    for index in (2, 3, 4, 5):
        assert [
            "systemctl", "--user", "disable", "--now", f"orbi@{index}.timer",
        ] in calls


def test_install_units_step_reports_three_instances_at_capacity_three(tmp_path):
    """Issue #827: setup reports the CONFIGURED set — three instances at
    capacity three, each enabled by the install."""
    state = {}
    fake_run, calls = fake_run_factory(state)
    repo = make_repo(tmp_path)
    result = pilot_setup.install_units_step(
        repo, tmp_path / "units", max_concurrency=3, run_command=fake_run,
    )
    instances = result["timer"]["instances"]
    assert sorted(instances) == [
        "orbi@1.timer", "orbi@2.timer", "orbi@3.timer",
    ]
    for index in (1, 2, 3):
        assert instances[f"orbi@{index}.timer"]["enabled"] is True
        assert instances[f"orbi@{index}.timer"]["active"] is True
        assert [
            "systemctl", "--user", "enable", "--now", f"orbi@{index}.timer",
        ] in calls


def test_install_units_step_disables_the_surplus_timers(tmp_path):
    """Issue #827: the whole 1..MAX universe converges onto the
    configured capacity — at capacity one the surplus @2..@5 are
    disabled while the report covers only the configured instance."""
    state = {}
    fake_run, calls = fake_run_factory(state)
    repo = make_repo(tmp_path)
    result = pilot_setup.install_units_step(
        repo, tmp_path / "units", max_concurrency=1, run_command=fake_run,
    )
    assert sorted(result["timer"]["instances"]) == ["orbi@1.timer"]
    assert result["timer"]["instances"]["orbi@1.timer"]["enabled"] is True
    assert result["timer"]["instances"]["orbi@1.timer"]["active"] is True
    for index in (2, 3, 4, 5):
        assert [
            "systemctl", "--user", "disable", "--now", f"orbi@{index}.timer",
        ] in calls


def test_install_units_step_treats_is_enabled_exit_1_disabled_as_not_enabled(
    tmp_path,
):
    """Regression (Issue #339): ``is-enabled`` exits 1 with stdout
    ``disabled`` for the surplus instance — that is the expected state,
    not a command failure; setup must report ``enabled=False`` instead of
    dying with a traceback."""
    state = {}
    fake_run, calls = fake_run_factory(state)
    repo = make_repo(tmp_path)

    def disabled(command, **kwargs):
        # The real systemctl shape for a NOT-enabled unit: exit 1 with
        # the state word on stdout.
        if (
            command[:3] == ["systemctl", "--user", "is-enabled"]
            and command[-1] == "orbi@1.timer"
        ):
            raise subprocess.CalledProcessError(
                1, command, output="disabled",
            )
        return fake_run(command, **kwargs)

    result = pilot_setup.install_units_step(
        repo, tmp_path / "units", max_concurrency=1, run_command=disabled,
    )
    assert result["timer"]["instances"]["orbi@1.timer"]["enabled"] is False
    assert [
        "systemctl", "--user", "disable", "--now", "orbi@2.timer",
    ] in calls


def test_install_units_step_is_enabled_exit_1_masked_is_not_enabled(tmp_path):
    state = {}
    fake_run, _ = fake_run_factory(state)
    repo = make_repo(tmp_path)

    def masked(command, **kwargs):
        if command[:3] == ["systemctl", "--user", "is-enabled"]:
            raise subprocess.CalledProcessError(
                1, command, output="masked",
            )
        return fake_run(command, **kwargs)

    result = pilot_setup.install_units_step(
        repo, tmp_path / "units", max_concurrency=1, run_command=masked,
    )
    for instance in systemd_deploy.timer_instances(count=1):
        assert result["timer"]["instances"][instance]["enabled"] is False


def test_install_units_step_fails_fast_on_a_genuine_is_enabled_failure(
    tmp_path,
):
    """A genuine systemctl failure (no user bus: exit 1, empty stdout)
    must still fail fast with a structured SetupError (never a raw
    traceback — the #339 scene), not be swallowed as "not enabled"."""
    state = {}
    fake_run, _ = fake_run_factory(state)
    repo = make_repo(tmp_path)

    def failing(command, **kwargs):
        if command[:3] == ["systemctl", "--user", "is-enabled"]:
            raise subprocess.CalledProcessError(
                1, command,
                stderr="Failed to connect to bus: No such file or directory",
            )
        return fake_run(command, **kwargs)

    with pytest.raises(
        pilot_setup.SetupError, match="status query failed for the instances",
    ) as excinfo:
        pilot_setup.install_units_step(
            repo, tmp_path / "units", max_concurrency=1, run_command=failing,
        )
    assert isinstance(excinfo.value.__cause__, subprocess.CalledProcessError)


def test_install_units_step_reports_a_missing_next_trigger(tmp_path):
    state = {"list_timers": "NEXT\n"}
    fake_run, calls = fake_run_factory(state)
    repo = make_repo(tmp_path)
    result = pilot_setup.install_units_step(
        repo, tmp_path / "units", max_concurrency=1, run_command=fake_run,
    )
    instances = result["timer"]["instances"]
    for instance in systemd_deploy.timer_instances(count=1):
        assert instances[instance]["next"] == "-"


def test_install_units_step_fails_fast_on_an_install_error(tmp_path):
    repo = make_repo(tmp_path)

    def failing(command, **kwargs):
        if command[:3] == ["systemctl", "--user", "enable"]:
            raise subprocess.CalledProcessError(1, command, stderr="no bus")
        return ""

    with pytest.raises(pilot_setup.SetupError, match="units"):
        pilot_setup.install_units_step(
            repo, tmp_path / "units", max_concurrency=1, run_command=failing,
        )


def test_timer_next_trigger_parses_the_list_timers_row():
    raw = (
        "NEXT                                   LEFT LAST\n"
        "Thu 2026-08-27 10:00:00 +08        1min 46s "
        "Thu 2026-08-27 09:18:18 +08    28min ago "
        "orbi@1.timer                orbi@1.service\n"
    )
    assert systemd_deploy.timer_next_trigger(
        raw, "orbi@1.timer",
    ) == "Thu 2026-08-27 10:00:00 +08"


def test_timer_next_trigger_returns_dash_when_the_timer_is_absent():
    assert systemd_deploy.timer_next_trigger(
        "NEXT\n", "orbi@1.timer",
    ) == "-"


def test_timer_next_trigger_ignores_other_timers():
    raw = (
        "NEXT                                   LEFT LAST\n"
        "Thu 2026-08-27 10:00:00 +08        1min 46s "
        "Thu 2026-08-27 09:18:18 +08    28min ago "
        "other.timer                         other.service\n"
    )
    assert systemd_deploy.timer_next_trigger(
        raw, "orbi@1.timer",
    ) == "-"


def test_timer_next_trigger_distinguishes_the_two_instances():
    # Issue #149: the two instances have independent next triggers.
    raw = (
        "NEXT                                   LEFT LAST\n"
        "Thu 2026-08-27 10:00:00 +08        1min 46s "
        "Thu 2026-08-27 09:18:18 +08    28min ago "
        "orbi@1.timer                orbi@1.service\n"
        "Fri 2026-08-27 10:05:00 +08        6min 46s "
        "Thu 2026-08-27 10:00:00 +08     5min ago "
        "orbi@2.timer                orbi@2.service\n"
    )
    assert systemd_deploy.timer_next_trigger(
        raw, "orbi@1.timer",
    ) == "Thu 2026-08-27 10:00:00 +08"
    assert systemd_deploy.timer_next_trigger(
        raw, "orbi@2.timer",
    ) == "Fri 2026-08-27 10:05:00 +08"


# --- checkout check (read-only) ----------------------------------------------


def test_check_checkout_reports_remote_branch_clean_and_fresh(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()

    def fake_run(command, **kwargs):
        if command[:2] == ["git", "config"]:
            return "git@github.com:owner.invalid/repo.git"
        if command[:2] == ["git", "ls-remote"]:
            return "abc\tHEAD"
        if command[:3] == ["git", "rev-parse", "origin/main"]:
            return "0123456789abcdef0123456789abcdef01234567"
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return "0123456789abcdef0123456789abcdef01234567"
        if command[:3] == ["git", "branch", "--show-current"]:
            return "main"
        return ""

    result = pilot_setup.check_checkout(
        repo, "main", ["owner.invalid/repo"], run_command=fake_run,
    )
    assert result == {
        "remote": "origin",
        "branch": "main",
        "clean": True,
        "base_fresh": True,
        "remote_url": "git@github.com:owner.invalid/repo.git",
        "remote_protocol": "ssh",
        "migrated": False,
        "ssh_reachable": True,
        "transport_reachable": True,
    }


def test_check_checkout_fails_fast_on_a_dirty_checkout(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()

    def fake_run(command, **kwargs):
        if command[:2] == ["git", "config"]:
            return "git@github.com:owner.invalid/repo.git"
        if command[:2] == ["git", "ls-remote"]:
            return "abc\tHEAD"
        if command[:2] == ["git", "status"]:
            return " M bootstrap_runner.py"
        return ""

    with pytest.raises(pilot_setup.SetupError, match="not clean"):
        pilot_setup.check_checkout(
            repo, "main", ["owner.invalid/repo"], run_command=fake_run,
        )


def test_check_checkout_reports_a_stale_base(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()

    def fake_run(command, **kwargs):
        if command[:2] == ["git", "config"]:
            return "git@github.com:owner.invalid/repo.git"
        if command[:2] == ["git", "ls-remote"]:
            return "abc\tHEAD"
        if command[:3] == ["git", "rev-parse", "origin/main"]:
            return "1111111111111111111111111111111111111111"
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return "2222222222222222222222222222222222222222"
        return ""

    result = pilot_setup.check_checkout(
        repo, "main", ["owner.invalid/repo"], run_command=fake_run,
    )
    assert result["base_fresh"] is False


def test_check_checkout_missing_head_names_fetch_and_checkout_of_the_base(
    tmp_path,
):
    """Issue #2034: a checkout whose HEAD does not resolve is repaired by
    fetching and checking out the base branch — `git clone` refuses the
    non-empty directory that is already there."""
    repo = tmp_path / "checkout"
    repo.mkdir()

    def fake_run(command, **kwargs):
        if command == ["git", "config", "remote.origin.url"]:
            return "https://github.com/owner.invalid/repo.git"
        if command == [
            "git", "ls-remote", "https://github.com/owner.invalid/repo.git",
        ]:
            return "abc\\tHEAD"
        if command == ["git", "rev-parse", "HEAD"]:
            raise subprocess.CalledProcessError(
                128, command, stderr="fatal: ambiguous argument 'HEAD'"
            )
        return ""

    with pytest.raises(pilot_setup.SetupError) as error:
        pilot_setup.check_checkout(
            repo, "main", ["owner.invalid/repo"], run_command=fake_run,
            mode="https",
        )
    message = str(error.value)
    assert "fetch" in message
    assert "checkout" in message
    assert "main" in message
    assert "git clone" not in message


def test_check_checkout_fails_fast_without_an_origin_remote(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    with pytest.raises(pilot_setup.SetupError, match="remote"):
        pilot_setup.check_checkout(
            repo, "main", ["owner.invalid/repo"],
            run_command=lambda command, **kwargs: (
                (_ for _ in ()).throw(
                    subprocess.CalledProcessError(1, command, stderr="no remote")
                )
            ),
        )


def test_check_checkout_fails_fast_on_a_git_error(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    with pytest.raises(pilot_setup.SetupError, match="checkout"):
        pilot_setup.check_checkout(
            repo, "main", ["owner.invalid/repo"],
            run_command=lambda command, **kwargs: (
                (_ for _ in ()).throw(
                    subprocess.CalledProcessError(1, command, stderr="boom")
                )
            ),
        )


def test_check_checkout_wraps_a_missing_head_with_fetch_and_checkout(
    tmp_path,
):
    """Issue #2034: a checkout with an unresolvable HEAD names fetching
    and checking out the base branch, never cloning over the existing
    directory. The Docker-only mount remedy stays in the Docker
    entrypoint — a plain machine can never act on it."""
    repo = tmp_path / "checkout"
    repo.mkdir()

    def fake_run(command, **kwargs):
        if command == ["git", "config", "remote.origin.url"]:
            return "git@github.com:owner.invalid/repo.git"
        if command == [
            "git", "ls-remote", "git@github.com:owner.invalid/repo.git",
        ]:
            return "abc\\tHEAD"
        if command == ["git", "rev-parse", "HEAD"]:
            raise subprocess.CalledProcessError(
                128, command, stderr="fatal: ambiguous argument 'HEAD'"
            )
        return ""

    with pytest.raises(pilot_setup.SetupError) as error:
        pilot_setup.check_checkout(
            repo, "main", ["owner.invalid/repo"], run_command=fake_run,
        )
    message = str(error.value)
    assert "must be a git checkout" in message
    assert "owner.invalid/repo" in message
    assert str(repo) in message
    assert "fetch" in message
    assert "checkout" in message
    assert "main" in message
    assert "git clone" not in message
    assert "docker run" not in message


def test_check_checkout_missing_head_quotes_a_repo_dir_with_a_space(
    tmp_path,
):
    """Issue #2034: the printed repair is runnable as written —
    `shlex.split` yields the spaced path as one argument."""
    repo = tmp_path / "Orbi Work" / "checkout"
    repo.mkdir(parents=True)

    def fake_run(command, **kwargs):
        if command == ["git", "config", "remote.origin.url"]:
            return "git@github.com:owner.invalid/repo.git"
        if command == [
            "git", "ls-remote", "git@github.com:owner.invalid/repo.git",
        ]:
            return "abc\\tHEAD"
        if command == ["git", "rev-parse", "HEAD"]:
            raise subprocess.CalledProcessError(
                128, command, stderr="fatal: ambiguous argument 'HEAD'"
            )
        return ""

    with pytest.raises(pilot_setup.SetupError) as error:
        pilot_setup.check_checkout(
            repo, "main", ["owner.invalid/repo"], run_command=fake_run,
        )
    command = str(error.value).split("there: ", 1)[1]
    tokens = shlex.split(command)
    assert tokens[:3] == ["git", "-C", str(repo)]
    assert str(repo) in tokens
    assert tokens[3:6] == ["fetch", "origin", "main"]


# --- git transport in the checkout check (Issue #114) -------------------------


def test_check_checkout_migrates_an_https_remote_to_ssh(tmp_path):
    """Issue #114: the setup entry is the human-authorized migration
    path: an existing HTTPS `origin` is rewritten to the SSH URL of
    the first configured source repo with the plain
    `git remote set-url origin <ssh-url>` (never a remote read from a
    comment or Issue)."""
    repo = tmp_path / "checkout"
    repo.mkdir()
    state = {"url": "https://github.com/owner.invalid/repo.git"}

    def fake_run(command, **kwargs):
        if command[:2] == ["git", "config"]:
            return state["url"]
        if command[:3] == ["git", "remote", "set-url"]:
            state["url"] = command[4]
            return ""
        if command[:2] == ["git", "ls-remote"]:
            return "abc\tHEAD"
        if command[:3] == ["git", "branch", "--show-current"]:
            return "main"
        return ""

    result = pilot_setup.check_checkout(
        repo, "main", ["owner.invalid/repo"], run_command=fake_run,
    )
    assert state["url"] == "git@github.com:owner.invalid/repo.git"
    assert result["remote_url"] == "git@github.com:owner.invalid/repo.git"
    assert result["remote_protocol"] == "ssh"
    assert result["migrated"] is True
    assert result["ssh_reachable"] is True


def test_check_checkout_https_mode_is_fully_green_over_https(tmp_path):
    """Issue #580: with `git_transport = "https"` the setup checkout
    check stays fully on HTTPS — the origin is kept, the probe is
    `git ls-remote <https-url>` (gh credential helper), the report
    says protocol=https / transport_reachable=true and NO SSH probe
    ran."""
    repo = tmp_path / "checkout"
    repo.mkdir()

    def fake_run(command, **kwargs):
        if command[:2] == ["git", "config"]:
            return "https://github.com/owner.invalid/repo.git"
        if command[:2] == ["git", "ls-remote"]:
            return "abc\tHEAD"
        if command[:3] == ["git", "rev-parse", "origin/main"]:
            return "0123456789abcdef0123456789abcdef01234567"
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return "0123456789abcdef0123456789abcdef01234567"
        if command[:3] == ["git", "branch", "--show-current"]:
            return "main"
        return ""

    result = pilot_setup.check_checkout(
        repo, "main", ["owner.invalid/repo"], run_command=fake_run, mode="https",
    )
    assert result["remote_url"] == "https://github.com/owner.invalid/repo.git"
    assert result["remote_protocol"] == "https"
    assert result["migrated"] is False
    assert result["transport_reachable"] is True
    # The https mode never touches SSH: no SSH probe result.
    assert result["ssh_reachable"] is None


def test_check_checkout_https_mode_fails_with_the_transport_reason(tmp_path):
    """Issue #580 failure path: a broken HTTPS transport (bad/absent gh
    token) fails the setup with the structured transport_unreachable
    reason, never an ssh_unreachable one."""
    repo = tmp_path / "checkout"
    repo.mkdir()

    def fake_run(command, **kwargs):
        if command[:2] == ["git", "config"]:
            return "https://github.com/owner.invalid/repo.git"
        if command[:2] == ["git", "ls-remote"]:
            raise subprocess.CalledProcessError(
                128, command,
                stderr="fatal: Authentication failed for "
                       "'https://github.com/owner.invalid/repo.git/'",
            )
        raise AssertionError(f"unexpected command: {command}")

    with pytest.raises(
        pilot_setup.SetupError, match="transport_unreachable",
    ) as exc:
        pilot_setup.check_checkout(
            repo, "main", ["owner.invalid/repo"], run_command=fake_run, mode="https",
        )
    message = str(exc.value)
    assert "git ls-remote https://github.com/owner.invalid/repo.git" in message
    assert "Authentication failed" in message
    # The fake is strict: an unexpected command fails loudly.
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run(["git", "worktree", "add"])


def test_check_checkout_fails_fast_when_ssh_is_unreachable(tmp_path):
    """Issue #114: a failed SSH probe fails the setup with the
    structured reason (the exact probe command and git stderr) — no
    HTTPS fallback, no silent skip."""
    repo = tmp_path / "checkout"
    repo.mkdir()

    def fake_run(command, **kwargs):
        if command[:2] == ["git", "config"]:
            return "git@github.com:owner.invalid/repo.git"
        if command[:2] == ["git", "ls-remote"]:
            raise subprocess.CalledProcessError(
                128, command,
                stderr="git@github.com: Permission denied (publickey).",
            )
        raise AssertionError(f"unexpected command: {command}")

    with pytest.raises(
        pilot_setup.SetupError, match="ssh_unreachable",
    ) as exc:
        pilot_setup.check_checkout(
            repo, "main", ["owner.invalid/repo"], run_command=fake_run,
        )
    message = str(exc.value)
    assert "git ls-remote git@github.com:owner.invalid/repo.git" in message
    assert "Permission denied (publickey)" in message
    # The fake is strict: an unexpected command fails loudly.
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run(["git", "worktree", "add"])


def test_check_checkout_fails_fast_on_a_generic_git_error(tmp_path):
    """A non-git failure of a checkout command (e.g. a spawn error)
    fails the setup with the checkout reason — never a guessed state."""
    repo = tmp_path / "checkout"
    repo.mkdir()

    def fake_run(command, **kwargs):
        if command[:2] == ["git", "config"]:
            return "git@github.com:owner.invalid/repo.git"
        if command[:2] == ["git", "ls-remote"]:
            return "abc\tHEAD"
        if command[:3] == ["git", "branch", "--show-current"]:
            raise OSError("spawn failed")
        raise AssertionError(f"unexpected command: {command}")

    with pytest.raises(pilot_setup.SetupError, match="checkout"):
        pilot_setup.check_checkout(
            repo, "main", ["owner.invalid/repo"], run_command=fake_run,
        )
    # The fake is strict: an unexpected command fails loudly.
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run(["git", "worktree", "add"])


def test_check_checkout_fails_fast_on_a_remote_repo_mismatch(tmp_path):
    """Issue #114: the checkout's remote must match the configured
    source repo — a clone of a different repo fails fast with both
    URLs (no migration of a mismatching remote)."""
    repo = tmp_path / "checkout"
    repo.mkdir()

    def fake_run(command, **kwargs):
        if command[:2] == ["git", "config"]:
            return "git@github.com:other/repo.git"
        raise AssertionError(f"unexpected command: {command}")

    with pytest.raises(pilot_setup.SetupError, match="mismatch"):
        pilot_setup.check_checkout(
            repo, "main", ["owner.invalid/repo"], run_command=fake_run,
        )
    # The fake is strict: an unexpected command fails loudly.
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run(["git", "worktree", "add"])


# --- CLI editable install (Issue #152) ----------------------------------------


def test_install_cli_step_verifies_an_existing_editable_install(tmp_path):
    """The running CLI already imports `orbi` from the
    configured checkout (the editable install): setup verifies it
    WITHOUT any uv call (idempotent re-run, no per-setup reinstall)."""
    repo = tmp_path / "checkout"
    repo.mkdir()
    calls: list = []
    result = pilot_setup.install_cli_step(
        repo, repo / "src" / "orbi" / "__init__.py",
        run_command=lambda command, **kwargs: calls.append(command) or "",
    )
    assert calls == []
    assert result == {
        "action": "verified",
        "source": str((repo / "src" / "orbi" / "__init__.py").resolve()),
    }


def test_install_cli_step_installs_the_editable_tool_when_drifted(tmp_path):
    """A non-editable (site-packages) or stale source triggers the
    EXACT editable force reinstall from the configured checkout
    (the flags verified against the real `uv tool install --help`:
    `--force`, `--reinstall`, `--editable`, `--python`)."""
    repo = tmp_path / "checkout"
    repo.mkdir()
    calls: list = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return ""

    result = pilot_setup.install_cli_step(
        repo,
        "/home/u/.local/share/uv/tools/orbi/"
        "lib/python3.14/site-packages/orbi.py",
        run_command=fake_run,
    )
    assert calls == [[
        "uv", "tool", "install", "--force", "--reinstall", "--editable",
        "--python", "python3", str(repo),
    ]]
    assert result == {
        "action": "installed",
        "source": str((repo / "src" / "orbi").resolve()),
    }


def test_install_cli_step_fails_fast_on_a_failed_reinstall(tmp_path):
    """A failing `uv tool install` fails the setup with the concrete
    reason (fail fast, no fallback, no half-initialized state)."""
    repo = tmp_path / "checkout"
    repo.mkdir()

    def failing(command, **kwargs):
        raise subprocess.CalledProcessError(
            1, command, stderr="uv boom",
        )

    with pytest.raises(
        pilot_setup.SetupError, match="editable tool install",
    ):
        pilot_setup.install_cli_step(
            repo, "/elsewhere/orbi.py", run_command=failing,
        )


# --- run_setup orchestration ---------------------------------------------------


def make_run_state(tmp_path: Path):
    repo = make_repo(tmp_path)
    installed = tmp_path / "units"
    state = {
        "existing_labels": [dict(entry) for entry in VALID_DEFS],
    }
    return repo, installed, state


def test_run_setup_success_reports_all_steps(tmp_path):
    repo, installed, state = make_run_state(tmp_path)
    fake_run, calls = fake_run_factory(state)
    config = config_domain.load_config(make_config(tmp_path, repo))
    result = pilot_setup.run_setup(
        config, installed,
        run_command=fake_run,
    )
    assert result["setup"] == "ok"
    assert result["version"] == pilot_setup.SETUP_VERSION
    assert result["base_branch"] == "main"
    assert result["repos"] == [
        {
            "repo": "owner.invalid/repo",
            "permission": "ADMIN",
            "default_branch": "main",
            "labels": {"aligned": 14, "total": 14},
        },
    ]
    assert result["service"]["installed"] is True
    # Issue #189/#827: setup reports the configured timer set — here the
    # default capacity one.
    instances = result["timer"]["instances"]
    assert sorted(instances) == ["orbi@1.timer"]
    assert instances["orbi@1.timer"]["enabled"] is True
    assert instances["orbi@1.timer"]["active"] is True
    assert result["checkout"]["clean"] is True
    assert result["checkout"]["base_fresh"] is True
    # Issue #2582: the optional 18082 proxy probe is gone from setup.
    assert "optional_proxy" not in result
    assert [c for c in calls if c[:1] == ["curl"]] == []
    # Issue #152: the CLI step reports the editable install verified
    # (the test process imports orbi from the repo world).
    assert result["cli"]["action"] == "verified"
    assert result["cli"]["source"] == str(
        (repo / "src" / "orbi" / "__init__.py").resolve(),
    )
    # No uv call: an existing editable install is never reinstalled.
    assert [c for c in calls if c[:2] == ["uv", "tool"]] == []


def test_run_setup_retries_one_transient_label_create_failure(tmp_path):
    """Issue #2586: a single GitHub 502 on a label write no longer aborts
    setup — the user sees the same `setup: ok` as on a clean run."""
    repo, installed, state = make_run_state(tmp_path)
    state["existing_labels"] = []
    fake_run, calls = fake_run_factory(state)
    failures = []

    def flaky_run(command, **kwargs):
        head = list(command)
        if head[:4] == ["gh", "label", "create", "ai-ready"] and not failures:
            failures.append(head)
            raise subprocess.CalledProcessError(
                1, command, stderr=TRANSIENT_502,
            )
        return fake_run(command, **kwargs)

    config = config_domain.load_config(make_config(tmp_path, repo))
    result = pilot_setup.run_setup(config, installed, run_command=flaky_run)

    assert result["setup"] == "ok"
    assert result["repos"] == [
        {
            "repo": "owner.invalid/repo",
            "permission": "ADMIN",
            "default_branch": "main",
            "labels": {"aligned": 14, "total": 14},
        },
    ]
    assert len(failures) == 1
    assert len([c for c in calls if c[:3] == ["gh", "label", "create"]]) == 14


def test_run_setup_retries_one_transient_label_list_and_repo_view_failure(
    tmp_path,
):
    """Issue #2586: the reads setup makes are retried on one 502 too."""
    repo, installed, state = make_run_state(tmp_path)
    fake_run, calls = fake_run_factory(state)
    failures = {"repo view": False, "label list": False}

    def flaky_run(command, **kwargs):
        head = list(command)
        if head[:3] == ["gh", "repo", "view"] and not failures["repo view"]:
            failures["repo view"] = True
            raise subprocess.CalledProcessError(
                1, command, stderr=TRANSIENT_502,
            )
        if (
            head[:3] == ["gh", "label", "list"]
            and not failures["label list"]
        ):
            failures["label list"] = True
            raise subprocess.CalledProcessError(
                1, command, stderr=TRANSIENT_502,
            )
        return fake_run(command, **kwargs)

    config = config_domain.load_config(make_config(tmp_path, repo))
    result = pilot_setup.run_setup(config, installed, run_command=flaky_run)

    assert result["setup"] == "ok"
    assert failures == {"repo view": True, "label list": True}
    assert result["repos"][0]["labels"] == {"aligned": 14, "total": 14}
    assert len([c for c in calls if c[:3] == ["gh", "repo", "view"]]) == 1


# --- lingering keeps the timer running after logout (Issue #2496) ----------


def setup_run_command(tmp_path, monkeypatch, fake_run, **stub_kwargs):
    """The setup's run_command with a REAL stubbed `loginctl` on PATH.

    Only `loginctl` leaves the process (through
    :func:`orbi.journal.run_command` and the stub script); every other
    command stays the in-process fake. ``monkeypatch`` is handed in so
    the PATH override is undone with the test.
    """
    record = stub_loginctl(tmp_path, monkeypatch, **stub_kwargs)

    def run_command(command, **kwargs):
        if command[0] == "loginctl":
            return journal.run_command(command, **kwargs)
        return fake_run(command, **kwargs)

    return run_command, record


def test_run_setup_enables_linger_when_logind_reports_it_off(tmp_path, monkeypatch):
    """Acceptance 1: Linger=no is the Ubuntu default — without it the
    user timer stops at logout and a self-hosted Runner silently stops
    ticking. Setup enables it for the current user."""
    repo, installed, _state = make_run_state(tmp_path)
    fake_run, _ = fake_run_factory(_state)
    run_command, record = setup_run_command(
        tmp_path, monkeypatch, fake_run, report="no",
    )
    config = config_domain.load_config(make_config(tmp_path, repo))
    result = pilot_setup.run_setup(config, installed, run_command=run_command)
    user = login_user()
    assert invocations(record) == [
        ["show-user", user, "-p", "Linger"],
        ["enable-linger", user],
    ]
    assert result["linger"] == {
        "user": user,
        "state": "enabled",
        "action": "enable-linger",
        "reason": None,
        "fix": None,
    }
    assert (
        f"linger=enabled user={user} action=enable-linger"
        in pilot_setup.format_setup(result)
    )


def test_run_setup_reports_a_refused_linger_and_still_finishes(
    tmp_path, monkeypatch, capsys,
):
    """Acceptance 2: a refused enable-linger (polkit wants an
    administrator) is a warning — setup names the command to run and
    still exits 0."""
    repo, installed, _state = make_run_state(tmp_path)
    fake_run, _ = fake_run_factory(_state)
    run_command, record = setup_run_command(
        tmp_path, monkeypatch, fake_run, report="no", refuse=True,
    )
    config_path = make_config(tmp_path, repo)
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    for name in ("prompt.md", "prompt_review.md"):
        (prompts / name).write_text("prompt", encoding="utf-8")
    monkeypatch.setattr(cli_commands, "run_command", run_command)
    assert cli.main([
        "setup", "--config", str(config_path),
        "--installed-dir", str(installed),
    ]) == 0
    user = login_user()
    assert invocations(record) == [
        ["show-user", user, "-p", "Linger"],
        ["enable-linger", user],
    ]
    linger_lines = [
        line for line in capsys.readouterr().out.splitlines()
        if line.startswith("linger=")
    ]
    assert linger_lines == [
        f'linger=off user={user} action=enable-linger '
        f'reason="Could not enable linger: Access denied" '
        f'fix="sudo loginctl enable-linger {user}"'
    ]


def test_run_setup_does_not_enable_linger_that_is_already_on(
    tmp_path, monkeypatch,
):
    """Acceptance 3: an already-lingering user is never re-enabled."""
    repo, installed, _state = make_run_state(tmp_path)
    fake_run, _ = fake_run_factory(_state)
    run_command, record = setup_run_command(
        tmp_path, monkeypatch, fake_run, report="yes",
    )
    config = config_domain.load_config(make_config(tmp_path, repo))
    result = pilot_setup.run_setup(config, installed, run_command=run_command)
    user = login_user()
    assert invocations(record) == [["show-user", user, "-p", "Linger"]]
    assert result["linger"] == {
        "user": user, "state": "enabled", "action": None,
        "reason": None, "fix": None,
    }
    assert f"linger=enabled user={user}" in pilot_setup.format_setup(result)


def test_run_setup_capacity_two_enables_both_timers(tmp_path):
    repo, installed, state = make_run_state(tmp_path)
    fake_run, calls = fake_run_factory(state)
    config = config_domain.load_config(make_config(tmp_path, repo, max_concurrency=2))
    config = dataclasses.replace(config, unit_name="website")
    result = pilot_setup.run_setup(config, installed, run_command=fake_run)
    for instance in systemd_deploy.timer_instances("website", 2):
        assert result["timer"]["instances"][instance]["enabled"] is True
        assert result["timer"]["instances"][instance]["active"] is True
        assert ["systemctl", "--user", "enable", "--now", instance] in calls
    # The surplus timers beyond the configured capacity are disabled;
    # no configured instance is ever disabled (Issue #827).
    surplus = [
        ["systemctl", "--user", "disable", "--now",
         f"orbi-website@{index}.timer"]
        for index in (3, 4, 5)
    ]
    configured = [
        ["systemctl", "--user", "disable", "--now",
         f"orbi-website@{index}.timer"]
        for index in (1, 2)
    ]
    assert all(command in calls for command in surplus)
    assert not any(command in calls for command in configured)


def test_run_setup_repo_override_limits_the_target(tmp_path):
    repo, installed, state = make_run_state(tmp_path)
    fake_run, calls = fake_run_factory(state)
    config = config_domain.load_config(make_config(
        tmp_path, repo,
        source_repos=["owner.invalid/repo", "owner.invalid/repo-backlog"],
    ))
    result = pilot_setup.run_setup(
        config, installed,
        repos=["owner.invalid/repo"],
        run_command=fake_run,
    )
    assert [entry["repo"] for entry in result["repos"]] == [
        "owner.invalid/repo",
    ]
    views = [
        c for c in calls if c[:3] == ["gh", "repo", "view"]
    ]
    assert len(views) == 1


def test_run_setup_rejects_a_repo_outside_the_config(tmp_path):
    repo, installed, state = make_run_state(tmp_path)
    config = config_domain.load_config(make_config(tmp_path, repo))
    with pytest.raises(pilot_setup.SetupError, match="--repo"):
        pilot_setup.run_setup(
            config, installed,
            repos=["other/repo"],
            run_command=lambda command, **kwargs: "",
        )


def test_run_setup_fails_fast_on_auth_before_any_mutation(tmp_path):
    repo, installed, state = make_run_state(tmp_path)
    fake_run, calls = fake_run_factory(state)

    def failing(command, **kwargs):
        if command[:2] == ["gh", "auth"]:
            raise subprocess.CalledProcessError(1, command, stderr="nope")
        return fake_run(command, **kwargs)

    config = config_domain.load_config(make_config(tmp_path, repo))
    with pytest.raises(pilot_setup.SetupError, match="gh auth"):
        pilot_setup.run_setup(
            config, installed, run_command=failing,
        )
    # No label mutation, no unit install happened before the failure.
    assert [c for c in calls if c[:3] == ["gh", "label", "create"]] == []
    assert [c for c in calls if c[:3] == ["systemctl", "--user", "daemon-reload"]] == []


def test_run_setup_fails_fast_on_a_label_error_before_units(tmp_path):
    repo, installed, state = make_run_state(tmp_path)
    state["existing_labels"] = []
    fake_run, calls = fake_run_factory(state)

    def failing(command, **kwargs):
        if command[:3] == ["gh", "label", "create"]:
            raise subprocess.CalledProcessError(1, command, stderr="boom")
        return fake_run(command, **kwargs)

    config = config_domain.load_config(make_config(tmp_path, repo))
    with pytest.raises(pilot_setup.SetupError, match="label"):
        pilot_setup.run_setup(
            config, installed, run_command=failing,
        )
    assert [c for c in calls if c[:3] == ["systemctl", "--user", "daemon-reload"]] == []


def test_run_setup_installs_the_editable_cli_when_drifted(tmp_path,
                                                        _cli_source_world):
    """Issue #152: a non-editable (site-packages) or stale CLI source
    is reinstalled with the editable force reinstall BEFORE any unit
    install — the #152 deadlock was that the old CLI could never run
    the new migration code, so the source fix must precede the unit
    work."""
    repo, installed, state = make_run_state(tmp_path)
    _cli_source_world["module_file"] = (
        "/home/u/.local/share/uv/tools/orbi/"
        "lib/python3.14/site-packages/orbi.py"
    )
    fake_run, calls = fake_run_factory(state)
    config = config_domain.load_config(make_config(tmp_path, repo))
    result = pilot_setup.run_setup(
        config, installed, run_command=fake_run,
    )
    assert result["setup"] == "ok"
    assert result["cli"]["action"] == "installed"
    assert result["cli"]["source"] == str(
        (repo / "src" / "orbi").resolve(),
    )
    uv_calls = [c for c in calls if c[:2] == ["uv", "tool"]]
    assert uv_calls == [[
        "uv", "tool", "install", "--force", "--reinstall", "--editable",
        "--python", "python3", str(repo),
    ]]
    # The reinstall precedes the unit install (daemon-reload).
    uv_index = calls.index(uv_calls[0])
    reload_index = next(
        i for i, c in enumerate(calls)
        if c[:3] == ["systemctl", "--user", "daemon-reload"]
    )
    assert uv_index < reload_index


def test_run_setup_fails_fast_on_a_failed_cli_reinstall(
    tmp_path, _cli_source_world,
):
    """Issue #152: a failing editable reinstall fails the setup
    before any unit install (fail fast, no half-initialized state)."""
    repo, installed, state = make_run_state(tmp_path)
    _cli_source_world["module_file"] = "/elsewhere/orbi.py"
    fake_run, calls = fake_run_factory(state)

    def failing(command, **kwargs):
        if command[:2] == ["uv", "tool"]:
            raise subprocess.CalledProcessError(
                1, command, stderr="uv boom",
            )
        return fake_run(command, **kwargs)

    config = config_domain.load_config(make_config(tmp_path, repo))
    with pytest.raises(pilot_setup.SetupError, match="editable tool install"):
        pilot_setup.run_setup(
            config, installed, run_command=failing,
        )
    assert [c for c in calls if c[:3] == ["systemctl", "--user", "daemon-reload"]] == []


def test_run_setup_migrates_an_https_checkout_remote(tmp_path):
    """Issue #114: the full setup entry migrates the deployment
    checkout's HTTPS `origin` to SSH (the human-authorized path) and
    reports it in the checkout result."""
    repo, installed, state = make_run_state(tmp_path)
    state["origin_url"] = "https://github.com/owner.invalid/repo.git"
    fake_run, calls = fake_run_factory(state)
    config = config_domain.load_config(make_config(tmp_path, repo))
    result = pilot_setup.run_setup(
        config, installed, run_command=fake_run,
    )
    assert result["checkout"]["remote_url"] == (
        "git@github.com:owner.invalid/repo.git"
    )
    assert result["checkout"]["remote_protocol"] == "ssh"
    assert result["checkout"]["migrated"] is True
    assert result["checkout"]["ssh_reachable"] is True
    assert result["checkout"]["transport_reachable"] is True
    assert [
        "git", "remote", "set-url", "origin",
        "git@github.com:owner.invalid/repo.git",
    ] in calls


def test_run_setup_fails_fast_when_ssh_is_unreachable(tmp_path):
    """Issue #114: a failed SSH probe fails the setup (structured
    reason) — no HTTPS fallback, no silent skip."""
    repo, installed, state = make_run_state(tmp_path)
    state["ssh_down"] = True
    fake_run, calls = fake_run_factory(state)
    config = config_domain.load_config(make_config(tmp_path, repo))
    with pytest.raises(pilot_setup.SetupError, match="ssh_unreachable"):
        pilot_setup.run_setup(
            config, installed, run_command=fake_run,
        )
    # No migration happened (the remote was already SSH).
    assert [c for c in calls if c[:3] == ["git", "remote", "set-url"]] == []


def test_run_setup_reads_the_engine_packaged_label_definitions():
    """Issue #2347: `orbi setup` aligns from the engine's own labels.toml,
    the same data the Runner reads at start — never a deployment copy."""
    path = pilot_setup.label_data.default_path()
    assert path.is_file()
    defs = pilot_setup.load_label_defs(path)
    assert [entry["name"] for entry in defs] == [
        entry["name"] for entry in VALID_DEFS
    ]


# --- output rendering -----------------------------------------------------------


def sample_result() -> dict:
    return {
        "setup": "ok",
        # Issue #152 bumped the setup output contract (the cli line).
        "version": 2,
        "base_branch": "main",
        "repos": [
            {
                "repo": "owner.invalid/repo",
                "permission": "ADMIN",
                "default_branch": "main",
                "labels": {"aligned": 10, "total": 10},
            },
        ],
        "service": {
            "installed": True,
            "installed_path": (
                "/home/u/.config/systemd/user/orbi@.service"
            ),
            "sha256": "ab" * 32,
        },
        "timer": {
            "instances": {
                "orbi@1.timer": {
                    "enabled": True,
                    "active": True,
                    "next": "Thu 2026-08-27 10:00:00 +08",
                },
                "orbi@2.timer": {
                    "enabled": True,
                    "active": True,
                    "next": "Fri 2026-08-27 10:05:00 +08",
                },
            },
        },
        # Issue #2609: the weekly insights timer's own state.
        "insights": {
            "installed": True,
            "timer": {
                "unit": "orbi-insights@1.timer",
                "enabled": True,
                "active": False,
                "next": "Mon 2026-08-31 04:00:00 +08",
            },
        },
        "checkout": {
            "remote": "origin",
            "branch": "main",
            "clean": True,
            "base_fresh": True,
            "remote_url": "git@github.com:owner.invalid/repo.git",
            "remote_protocol": "ssh",
            "migrated": False,
            "ssh_reachable": True,
            "transport_reachable": True,
        },
        # Issue #152: the CLI editable-install step result.
        "cli": {
            "action": "verified",
            "source": "/home/u/repo/src/orbi/__init__.py",
        },
    }


def test_format_setup_renders_stable_key_value_lines():
    lines = pilot_setup.format_setup(sample_result())
    assert lines[0] == "setup=ok version=2 base_branch=main"
    # Issue #152: the CLI line reports the editable install state and
    # the import source (the checkout package `src/orbi/`).
    assert lines[1] == (
        "cli=verified source=/home/u/repo/src/orbi/__init__.py"
    )
    assert (
        "repo=owner.invalid/repo permission=ADMIN "
        "default_branch=main labels=10/10" in lines
    )
    assert (
        "service=installed path=/home/u/.config/systemd/user/"
        "orbi@.service sha256=" + "ab" * 32 in lines
    )
    # Issue #149: one line per timer instance; the NEXT field carries
    # spaces, so it is quoted (quote_value).
    assert (
        'timer=orbi@1.timer enabled active=true '
        'next="Thu 2026-08-27 10:00:00 +08"'
    ) in lines
    assert (
        'timer=orbi@2.timer enabled active=true '
        'next="Fri 2026-08-27 10:05:00 +08"'
    ) in lines
    assert (
        "checkout=remote=origin branch=main clean=true base_fresh=true "
        "remote_url=git@github.com:owner.invalid/repo.git protocol=ssh "
        "migrated=false ssh_reachable=true transport_reachable=true"
    ) in lines
    # Issue #2609: the weekly insights timer is reported like a timer.
    assert (
        'insights=orbi-insights@1.timer enabled active=false '
        'next="Mon 2026-08-31 04:00:00 +08"'
    ) in lines


def test_format_setup_reports_the_insights_timer_switched_off():
    result = sample_result()
    result["insights"] = {"installed": False, "timer": None}
    lines = pilot_setup.format_setup(result)
    assert "insights=none (insights_timer = false)" in lines


def test_format_setup_quotes_values_with_spaces():
    result = sample_result()
    result["timer"]["instances"]["orbi@1.timer"]["next"] = (
        "Thu 2026 08-27 10:00:00"
    )
    lines = pilot_setup.format_setup(result)
    assert (
        'timer=orbi@1.timer enabled active=true '
        'next="Thu 2026 08-27 10:00:00"'
    ) in lines


def test_format_setup_renders_multiple_repos():
    result = sample_result()
    result["repos"].append(
        {
            "repo": "owner.invalid/repo-backlog",
            "permission": "WRITE",
            "default_branch": "main",
            "labels": {"aligned": 6, "total": 10},
        },
    )
    lines = pilot_setup.format_setup(result)
    repo_lines = [line for line in lines if line.startswith("repo=")]
    assert len(repo_lines) == 2
    assert repo_lines[1].startswith("repo=owner.invalid/repo-backlog ")
    assert "labels=6/10" in repo_lines[1]


def test_install_units_step_result_is_json_serializable(tmp_path):
    """Regression: install_units_step returns a Path for the installed
    unit; the --json contract requires the result document to stay
    JSON-serializable."""
    state = {}
    fake_run, calls = fake_run_factory(state)
    repo = make_repo(tmp_path)
    result = pilot_setup.install_units_step(
        repo, tmp_path / "units", max_concurrency=1, run_command=fake_run,
    )
    assert isinstance(result["service"]["installed_path"], str)
    json.loads(pilot_setup.to_json(result))


def test_json_output_round_trips_the_result():
    payload = pilot_setup.to_json(sample_result())
    assert json.loads(payload) == sample_result()


def test_setup_error_is_a_runtime_error():
    assert issubclass(pilot_setup.SetupError, RuntimeError)


# --- remaining defensive branches ---------------------------------------------


def test_load_label_defs_rejects_broken_toml_syntax(tmp_path):
    path = tmp_path / "labels.toml"
    path.write_text('label = ["\n', encoding="utf-8")
    with pytest.raises(pilot_setup.SetupError, match="malformed"):
        pilot_setup.load_label_defs(path)


def test_load_label_defs_rejects_a_non_table_entry(tmp_path):
    path = tmp_path / "labels.toml"
    path.write_text("label = [1]\n", encoding="utf-8")
    with pytest.raises(
        pilot_setup.SetupError, match="must be a table",
    ):
        pilot_setup.load_label_defs(path)


def test_load_label_defs_rejects_an_entry_without_a_name(tmp_path):
    path = tmp_path / "labels.toml"
    path.write_text(
        "[[label]]\nrole = \"queue\"\ncolor = \"1d76db\"\n"
        "description = \"x\"\n"
        + "\n".join(
            f'[[label]]\nrole = \"{e["role"]}\"\nname = \"{e["name"]}\"\n'
            f'color = \"{e["color"]}\"\ndescription = \"{e["description"]}\"'
            for e in VALID_DEFS[1:]
        )
        + "\n[reserved]\nbug = \"bug\"\n",
        encoding="utf-8",
    )
    with pytest.raises(pilot_setup.SetupError, match="no non-empty name"):
        pilot_setup.load_label_defs(path)


def test_check_repo_fails_fast_on_non_object_json():
    with pytest.raises(pilot_setup.SetupError, match="parse"):
        pilot_setup.check_repo(
            "owner.invalid/repo",
            run_command=lambda command, **kwargs: "[1, 2]",
        )


def test_check_repo_fails_fast_without_name_with_owner():
    with pytest.raises(pilot_setup.SetupError, match="nameWithOwner"):
        pilot_setup.check_repo(
            "owner.invalid/repo",
            run_command=lambda command, **kwargs: (
                json.dumps({
                    "viewerPermission": "WRITE",
                    "defaultBranchRef": {"name": "main"},
                })
            ),
        )


def test_check_repo_fails_fast_without_default_branch():
    with pytest.raises(pilot_setup.SetupError, match="defaultBranchRef"):
        pilot_setup.check_repo(
            "owner.invalid/repo",
            run_command=lambda command, **kwargs: (
                json.dumps({
                    "nameWithOwner": "owner.invalid/repo",
                    "viewerPermission": "WRITE",
                })
            ),
        )


def test_align_labels_fails_fast_on_unparseable_label_list():
    with pytest.raises(pilot_setup.SetupError) as excinfo:
        pilot_setup.align_labels(
            "owner.invalid/repo",
            VALID_DEFS,
            run_command=lambda command, **kwargs: "not-json",
        )
    assert str(excinfo.value) == (
        "cannot parse gh label list output for owner.invalid/repo: "
        "'not-json'"
    )


def test_align_labels_fails_fast_on_non_array_label_list():
    with pytest.raises(pilot_setup.SetupError, match="label list"):
        pilot_setup.align_labels(
            "owner.invalid/repo",
            VALID_DEFS,
            run_command=lambda command, **kwargs: '{"name": "bug"}',
        )


def test_timer_next_trigger_falls_back_to_the_first_column():
    # A timer row without the two-space column separator (defensive
    # fallback): the first column is reported as-is.
    raw = "X orbi@1.timer orbi@1.service\n"
    assert systemd_deploy.timer_next_trigger(
        raw, "orbi@1.timer",
    ) == "X"


def test_check_checkout_fails_fast_when_origin_is_missing(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    with pytest.raises(pilot_setup.SetupError, match="origin remote"):
        pilot_setup.check_checkout(
            repo, "main", ["owner.invalid/repo"],
            run_command=lambda command, **kwargs: (
                (_ for _ in ()).throw(
                    subprocess.CalledProcessError(
                        128, command, stderr="No remote configured",
                    )
                )
            ),
        )


def test_run_setup_rejects_an_empty_repo_list(tmp_path):
    repo = make_repo(tmp_path)
    config = config_domain.load_config(make_config(tmp_path, repo))
    with pytest.raises(pilot_setup.SetupError, match="--repo"):
        pilot_setup.run_setup(
            config, tmp_path / "units",
            repos=[],
            run_command=lambda command, **kwargs: "",
        )


def test_run_setup_routes_home_files_to_deploy_home(tmp_path, monkeypatch):
    """Issue #330: with deploy_home set, the CLI editable install and the
    unit templates come from the deployment home; the delivery checkout
    (repo_dir) is only the transport-checked repo. Issue #2347: the label
    definitions always come from the engine package."""
    repo, installed, state = make_run_state(tmp_path)
    fake_run, calls = fake_run_factory(state)
    home = tmp_path / "home"
    home.mkdir()
    config = config_domain.load_config(make_config(tmp_path, repo))
    config = dataclasses.replace(config, deploy_home=home)

    seen: dict = {}

    def spy_load(path):
        seen["labels"] = Path(path)
        return [dict(entry) for entry in VALID_DEFS]

    def spy_cli(repo_dir, module_file, *, run_command):
        seen["cli"] = Path(repo_dir)
        return {"action": "verified", "source": str(repo_dir)}

    def spy_units(repo_dir, installed_dir, *, max_concurrency, run_command,
                  insights=True):
        seen["units"] = Path(repo_dir)
        return {
            "service": {
                "installed": True,
                "installed_path": str(installed_dir / "orbi@.service"),
                "sha256": "deadbeef",
            },
            "timer": {"instances": {}},
            "insights": {"installed": insights, "timer": None},
        }

    def spy_checkout(repo_dir, base_branch, source_repos, *,
                     run_command, mode):
        seen["checkout"] = Path(repo_dir)
        return {
            "remote": "origin", "branch": "main", "clean": True,
            "base_fresh": True, "remote_url": "git@github.com:x/orbi.git",
            "remote_protocol": "ssh", "migrated": False,
            "ssh_reachable": True,
        }

    monkeypatch.setattr(pilot_setup, "load_label_defs", spy_load)
    monkeypatch.setattr(pilot_setup, "install_cli_step", spy_cli)
    monkeypatch.setattr(pilot_setup, "install_units_step", spy_units)
    monkeypatch.setattr(pilot_setup, "check_checkout", spy_checkout)

    result = pilot_setup.run_setup(config, installed, run_command=fake_run)
    assert result["setup"] == "ok"
    assert seen["labels"] == pilot_setup.label_data.default_path()
    assert seen["cli"] == home
    assert seen["units"] == home
    # The delivery checkout stays the transport-checked repo.
    assert seen["checkout"] == repo


def test_ensure_config_reports_whether_this_call_created_the_starter(
    tmp_path,
):
    """Issue #2286: `ensure_config` reports whether THIS invocation wrote
    the starter, so a first-run failure can name the file it created (and
    a repeat run can stay silent about creation)."""
    example = tmp_path / ".orbi.example.toml"
    example.write_text(
        'source_repos = ["OWNER/REPO"]\n', encoding="utf-8",
    )
    config = tmp_path / "orbi.toml"

    assert setup_config.ensure_config(config) == (config, True)
    assert setup_config.ensure_config(config) == (config, False)


def test_ensure_config_creates_example_without_overwriting(tmp_path):
    """An adjacent example that CHOOSES its message language wins
    (Issue #1660): the created config preserves the explicit value."""
    example = tmp_path / ".orbi.example.toml"
    example.write_text(
        'source_repos = ["OWNER/REPO"]\nmessage_language = "en"\n',
        encoding="utf-8",
    )
    config = tmp_path / "orbi.toml"

    assert setup_config.ensure_config(config) == (config, True)
    assert config.read_text(encoding="utf-8") == example.read_text(encoding="utf-8")

    config.write_text('source_repos = ["existing/repo"]\n', encoding="utf-8")
    assert setup_config.ensure_config(config) == (config, False)
    assert "existing/repo" in config.read_text(encoding="utf-8")
    # An EXISTING file is never touched, not even to add the new key.
    assert "message_language" not in config.read_text(encoding="utf-8")


def test_ensure_config_seeds_a_top_level_key_before_a_trailing_table(
    tmp_path, monkeypatch,
):
    """Issue #1687 acceptance 4: the real setup entry point seeds a
    top-level `message_language` even when the adjacent example has no
    such line and ends with a `[[repositories]]` table — the key used to
    land INSIDE that table and be ignored, so the created config silently
    fell back to `en`."""
    example = tmp_path / ".orbi.example.toml"
    example.write_text(
        'source_repos = ["OWNER/REPO"]\n'
        '\n[[repositories]]\nname = "repo"\ngithub = "OWNER/REPO"\n',
        encoding="utf-8",
    )
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LANG", "zh_CN.UTF-8")
    config = tmp_path / "orbi.toml"
    assert setup_config.ensure_config(config) == (config, True)
    parsed = tomllib.loads(config.read_text(encoding="utf-8"))
    assert parsed["message_language"] == "zh"
    assert parsed["repositories"] == [
        {"name": "repo", "github": "OWNER/REPO"},
    ]
    assert parsed["source_repos"] == ["OWNER/REPO"]


def test_ensure_config_seeds_zh_when_the_commented_default_follows_a_table(
    tmp_path, monkeypatch,
):
    """Issue #2271: the Issue's own example — a commented default placed
    after `[[repositories]]` — used to be activated in place, so the key
    landed INSIDE the repository entry and the new host config silently
    selected English under a Chinese locale. Through the real new-config
    setup path the parsed config must carry the TOP-LEVEL key only, and
    `load_config` must read `zh`."""
    example = tmp_path / ".orbi.example.toml"
    example.write_text(
        'source_repos = ["owner/repo"]\n'
        'repo_dir = "."\n'
        '[[repositories]]\n'
        'name = "repo"\n'
        'path = "."\n'
        'github = "owner/repo"\n'
        'base_branch = "main"\n'
        '# message_language = "en"\n',
        encoding="utf-8",
    )
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LANG", "zh_CN.UTF-8")
    config = tmp_path / "orbi.toml"

    assert setup_config.ensure_config(config) == (config, True)
    parsed = tomllib.loads(config.read_text(encoding="utf-8"))
    assert parsed["message_language"] == "zh"
    assert parsed["repositories"] == [{
        "name": "repo", "path": ".", "github": "owner/repo",
        "base_branch": "main",
    }]
    assert "message_language" not in parsed["repositories"][0]
    assert config_domain.load_config(config).message_language == "zh"


@pytest.mark.parametrize("locale,expected", [
    ({"LC_ALL": "zh_CN.UTF-8"}, "zh"),
    ({"LC_MESSAGES": "zh"}, "zh"),
    ({"LANG": "zh_TW"}, "zh"),
    ({"LANG": "en_US.UTF-8"}, "en"),
    ({"LANG": "C"}, "en"),
    ({}, "en"),
])
def test_ensure_config_seeds_the_new_configs_language_from_the_locale(
    tmp_path, monkeypatch, locale, expected,
):
    """AC2 (Issue #1660): a NEW config under a Chinese/English/C/no
    locale carries the intended initial value; the commented packaged
    default documents it without deciding it."""
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(name, raising=False)
    for name, value in locale.items():
        monkeypatch.setenv(name, value)
    config = tmp_path / "orbi.toml"
    assert setup_config.ensure_config(config) == (config, True)
    body = config.read_text(encoding="utf-8")
    assert f'message_language = "{expected}"' in body
    assert "# message_language" not in body


def test_ensure_config_falls_back_to_the_shipped_example(tmp_path):
    """Issue #163: a PyPI install has no checkout-adjacent example —
    the example SHIPPED IN THE PACKAGE is used (Issue #1660: with its
    documented, commented default activated only by the locale)."""
    import importlib.resources

    config = tmp_path / "orbi.toml"
    assert setup_config.ensure_config(config) == (config, True)
    packaged = (
        importlib.resources.files("orbi")
        .joinpath("example_config.toml")
        .read_bytes()
    )
    assert b'# message_language = "en"' in packaged
    assert config.read_bytes() != packaged
    assert config.read_bytes() == packaged.replace(
        b'# message_language = "en"', b'message_language = "en"', 1,
    )


def test_ensure_config_fails_when_no_example_is_available(tmp_path, monkeypatch):
    """No adjacent example AND no usable packaged example is a broken
    install: fail fast with a readable reason, never a partial config."""
    def broken_packaged():
        raise FileNotFoundError("no packaged example in this install")

    monkeypatch.setattr(setup_config, "packaged_example_bytes", broken_packaged)
    with pytest.raises(pilot_setup.SetupError, match="example config unavailable"):
        setup_config.ensure_config(tmp_path / "orbi.toml")
    assert not (tmp_path / "orbi.toml").exists()


def test_ensure_config_reports_write_failure(tmp_path, monkeypatch):
    example = tmp_path / ".orbi.example.toml"
    example.write_text("source_repos = [\"OWNER/REPO\"]\n", encoding="utf-8")
    monkeypatch.setattr(Path, "write_bytes", lambda *_: (_ for _ in ()).throw(OSError("read-only")))
    with pytest.raises(pilot_setup.SetupError, match="config creation failed"):
        setup_config.ensure_config(tmp_path / "orbi.toml")


def test_scaffold_model_config_is_idempotent_and_private(tmp_path):
    config = config_domain.RunnerConfig(deploy_home=tmp_path, pi_providers=None)
    first = pilot_setup.scaffold_model_config(config)
    provider = Path(first["provider_file"])
    env = Path(first["env_file"])
    assert provider == tmp_path / ".orbi" / "pi-providers.json"
    assert json.loads(provider.read_text())["providers"]["openai"]["apiKey"] == "$PROVIDER_API_KEY"
    assert "PROVIDER_API_KEY=" in env.read_text()
    assert oct(env.stat().st_mode & 0o777) == "0o600"
    provider.write_text('{"providers": {"custom": {}}}\n', encoding="utf-8")
    env.write_text("EXISTING=value\n", encoding="utf-8")
    second = pilot_setup.scaffold_model_config(config)
    assert second["provider_created"] is False
    assert provider.read_text() == '{"providers": {"custom": {}}}\n'
    assert env.read_text().startswith("EXISTING=value\n")
    assert "PROVIDER_API_KEY=" in env.read_text()


def test_format_setup_reports_model_provider_pointer(tmp_path):
    result = sample_result()
    result["model_provider"] = {
        "state": "NOT CONFIGURED",
        "provider_file": str(tmp_path / ".orbi" / "pi-providers.json"),
        "env_file": str(tmp_path / ".orbi" / "env"),
        "env_variable": "PROVIDER_API_KEY",
    }
    lines = pilot_setup.format_setup(result)
    line = next(line for line in lines if line.startswith("model_provider="))
    assert "NOT CONFIGURED" in line
    assert "orbi.toml" in line
    assert "PROVIDER_API_KEY" in line
    assert str(tmp_path / ".orbi" / "env") in line
    assert (
        "model_provider_guide=See "
        "https://docs.orbi.build/getting-started"
        "#4-configure-the-model-provider"
    ) in lines


def test_scaffold_model_config_preserves_existing_content_without_newline(tmp_path):
    env = tmp_path / ".orbi" / "env"
    env.parent.mkdir()
    env.write_text("EXISTING=value", encoding="utf-8")
    result = pilot_setup.scaffold_model_config(config_domain.RunnerConfig(deploy_home=tmp_path))
    assert env.read_text() == "EXISTING=value\n# API key for the starter provider\nPROVIDER_API_KEY=\n"
    assert result["env_created"] is True


def test_model_provider_status_reports_missing_key_without_secret(tmp_path):
    path = tmp_path / "providers.json"
    finding = {"variable": "GROQ_API_KEY", "state": "is not set"}
    result = pilot_setup.model_provider_status(config_domain.RunnerConfig(deploy_home=tmp_path, pi_providers=path, pi_provider="groq", pi_model="model", pi_providers_data={"providers": {"groq": {}}}, pi_provider_key_finding=finding))
    assert result["state"] == "NOT CONFIGURED"
    assert result["key"] == "GROQ_API_KEY=is not set"


def test_model_provider_status_reports_configured_provider_and_model(tmp_path):
    result = pilot_setup.model_provider_status(config_domain.RunnerConfig(deploy_home=tmp_path, pi_providers=tmp_path / "providers.json", pi_provider="openai", pi_model="gpt", pi_providers_data={"providers": {
            "openai": {"apiKey": "${OPENAI_API_KEY}"},
        }}))
    assert result["state"] == "ok"
    assert result["provider"] == "openai"
    assert result["model"] == "gpt"
    assert result["key"] == "OPENAI_API_KEY=set"


def test_model_provider_status_reports_literal_key_as_set(tmp_path):
    result = pilot_setup.model_provider_status(config_domain.RunnerConfig(deploy_home=tmp_path, pi_providers=tmp_path / "providers.json", pi_provider="local", pi_model="model", pi_providers_data={"providers": {"local": {"apiKey": "local"}}}))
    assert result["key"] == "literal=set"


@pytest.mark.parametrize(("provider", "model", "expected_provider", "expected_model"), [
    (None, None, "-", "-"),
    ("openai", "gpt", "openai", "gpt"),
])
def test_model_provider_status_path_a_uses_pis_own_providers(
    tmp_path, provider, model, expected_provider, expected_model,
):
    result = pilot_setup.model_provider_status(config_domain.RunnerConfig(
        deploy_home=tmp_path, pi_provider=provider, pi_model=model,
    ))
    assert result == {
        "state": "ok",
        "source": "pi",
        "provider": expected_provider,
        "model": expected_model,
        "auth": "unverified",
    }


def test_scaffold_model_config_does_not_append_existing_key(tmp_path):
    env = tmp_path / ".orbi" / "env"
    env.parent.mkdir()
    env.write_text("PROVIDER_API_KEY=already-set\n", encoding="utf-8")
    result = pilot_setup.scaffold_model_config(config_domain.RunnerConfig(deploy_home=tmp_path))
    assert result["env_created"] is False
    assert env.read_text() == "PROVIDER_API_KEY=already-set\n"


def test_format_setup_reports_configured_model_provider(tmp_path):
    result = sample_result()
    result["model_provider"] = {
        "state": "ok", "provider": "openai", "model": "gpt",
        "key": "OPENAI_API_KEY=set",
    }
    assert "model_provider=ok provider=openai model=gpt key=OPENAI_API_KEY=set" in pilot_setup.format_setup(result)


@pytest.mark.parametrize(("provider", "model"), [
    (None, None), ("openai", "gpt"),
])
def test_format_setup_reports_path_a_model_provider(tmp_path, provider, model):
    result = sample_result()
    result["model_provider"] = {
        "state": "ok", "source": "pi",
        "provider": provider or "-", "model": model or "-",
        "auth": "unverified",
    }
    lines = pilot_setup.format_setup(result)
    expected = (
        f"model_provider=ok source=pi provider={provider or '-'} "
        f"model={model or '-'} auth=unverified"
    )
    assert expected in lines
    assert not any("NOT CONFIGURED" in line for line in lines)
    assert not any(line.startswith("model_provider_guide=") for line in lines)
