"""`orbi check` — the read-only prerequisite gate (Issue #163).

One lightweight executable entry verifies every deployment precondition
from the Issue: Python version, the required commands + the systemd
the scheduler session, `gh auth`, the `pi` CLI, the config file (existence, parse,
validation), per-source-repo access + permission, the git transport,
and the model provider — WITHOUT printing any secret value. The gate is
read-only (no labels, no units, no git mutation, no config creation)
and fails fast on the FIRST missing prerequisite with a structured
`check_failed check=... reason=... fix=... docs=<official-link>` line;
it never raises a traceback at the user.

The checks reuse the setup primitives (REQUIRED_COMMANDS,
COMMAND_INSTALL_HINTS, check_auth, check_repo, check_transport,
model_provider_status) so the gate and `orbi setup` can never disagree
about what a prerequisite is.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from orbi import cli, cli_commands
from orbi import pilot_setup, setup_checks, setup_config

# The systemd-shape deployment/setup contract, pinned to the systemd
# impl on every host (the conftest fixture documents the seam).
pytestmark = pytest.mark.usefixtures("systemd_scheduler")

REPO_ROOT = Path(__file__).resolve().parent.parent

REPO = "octocat/hello-world"
ORIGIN_URL = f"git@github.com:{REPO}.git"
REPO_VIEW_OK = (
    '{"nameWithOwner":"' + REPO + '",'
    '"viewerPermission":"ADMIN",'
    '"defaultBranchRef":{"name":"main"}}'
)


def make_world(tmp_path: Path) -> Path:
    """A minimal valid deployment layout; returns the deploy home.

    The config lives in a sibling `run` dir, `deploy_home` is explicit
    (so the prompt defaults resolve inside the home like the external
    single-repo mode does) and carries the provider file, the provider
    key env file and the prompt files `validate_config` requires.
    """
    home = tmp_path / "home"
    (home / "prompts").mkdir(parents=True)
    (home / "prompts" / "prompt.md").write_text("prompt\n", encoding="utf-8")
    (home / "prompts" / "prompt_review.md").write_text(
        "review\n", encoding="utf-8")
    (home / "pi-providers.json").write_text(
        json.dumps(setup_config.PROVIDER_STARTER), encoding="utf-8")
    (home / ".orbi").mkdir()
    (home / ".orbi" / "env").write_text(
        "PROVIDER_API_KEY=check-test-key\n", encoding="utf-8",
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "orbi.toml").write_text(
        f'source_repos = ["{REPO}"]\n'
        f'deploy_home = "{home}"\n'
        'pi_provider = "openai"\n'
        'pi_model = "your-model"\n'
        f'pi_providers = "{home / "pi-providers.json"}"\n',
        encoding="utf-8",
    )
    return home


def fake_run_factory(state: dict):
    """A run_command double answering the check probes from `state`."""

    def fake_run(command, **kwargs):
        head = list(command)
        if head[:3] == ["systemctl", "--user", "show"]:
            if not state.get("bus_down"):
                return "loaded"
            raise subprocess.CalledProcessError(
                1, command, stderr="Failed to connect to bus",
            )
        if head[:2] == ["gh", "--version"]:
            return state.get("gh_version", "gh version 2.104.0 (2025-05-01)\n")
        if head[:2] == ["gh", "auth"]:
            if state.get("gh_logged_out"):
                raise subprocess.CalledProcessError(
                    4, command, stderr="not logged in",
                )
            return ""
        if head[:3] == ["gh", "repo", "view"]:
            if state.get("repo_missing"):
                raise subprocess.CalledProcessError(
                    1, command, stderr="HTTP 404: Not Found",
                )
            return state.get("repo_view", REPO_VIEW_OK)
        if head[:2] == ["git", "config"]:
            if state.get("no_origin"):
                raise subprocess.CalledProcessError(
                    1, command, stderr="error: key 'remote.origin.url' not found",
                )
            return state.get("origin_url", ORIGIN_URL)
        if head[:2] == ["git", "ls-remote"]:
            if state.get("transport_down"):
                raise subprocess.CalledProcessError(
                    128, command,
                    stderr="git@github.com: Permission denied (publickey).",
                )
            return "abc\tHEAD"
        if head[:2] == ["pi", "--version"]:
            if state.get("pi_broken"):
                raise subprocess.CalledProcessError(
                    1, command,
                    stderr="SyntaxError: Unexpected token 'export'",
                )
            return "0.85.1"
        raise AssertionError(f"unexpected command in check world: {command}")

    return fake_run


@pytest.fixture(autouse=True)
def _commands_found(monkeypatch):
    """The check must not depend on the host's real PATH contents."""
    monkeypatch.setattr(
        setup_checks.shutil, "which", lambda name: f"/usr/bin/{name}",
    )


@pytest.fixture(autouse=True)
def _isolate_provider_key_env(monkeypatch):
    """`load_config` merges the deploy env file into os.environ
    (setdefault); keep that merge test-local so no key value leaks into
    other tests of the session."""
    monkeypatch.delenv("PROVIDER_API_KEY", raising=False)


# --- the individual check steps -----------------------------------------------


def test_unsupported_platform_is_a_platform_finding_with_the_issue_link(
    monkeypatch,
):
    """Issue #849: a machine that is neither Linux nor macOS is a
    `platform` finding carrying the honest limitation message and the
    issue link — never a traceback from the scheduler dispatch."""
    from orbi import scheduler

    def refuse(system=None):
        raise scheduler.UnsupportedPlatformError(
            "orbi has no scheduler support for platform 'FreeBSD': it "
            "runs on Linux (systemd) and macOS (launchd); see "
            + scheduler.ISSUE_URL
        )

    monkeypatch.setattr(scheduler, "detect", refuse)
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(
            Path("/absent/orbi.toml"), run_command=lambda c, **k: "",
        )
    failure = excinfo.value
    assert failure.check == "platform"
    assert "FreeBSD" in failure.reason
    assert scheduler.ISSUE_URL in failure.docs


def test_python_version_ok_on_the_supported_runtime():
    setup_checks.check_python_version()


def test_python_version_fails_fast_with_official_link(monkeypatch):
    monkeypatch.setattr(sys, "version_info", (3, 13, 0, "final", 0))
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        setup_checks.check_python_version()
    failure = excinfo.value
    assert failure.check == "python"
    assert "3.13" in failure.reason and "3.14" in failure.reason
    assert failure.docs == "https://www.python.org/downloads/"


# --- the pi prerequisite (Issue #1079) ---------------------------------------


def _fake_executable(tmp_path: Path, name: str = "pi-bolt") -> Path:
    path = tmp_path / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_check_gate_probes_the_configured_pi_executable(tmp_path):
    """Issue #2182: `orbi check` reads `pi_executable` from the config
    and reports the executable it probed."""
    make_world(tmp_path)
    executable = _fake_executable(tmp_path)
    config = tmp_path / "run" / "orbi.toml"
    config.write_text(
        config.read_text(encoding="utf-8")
        + f'pi_executable = "{executable}"\n',
        encoding="utf-8",
    )
    world = fake_run_factory({})

    def run(command, **kwargs):
        if command == [str(executable), "--version"]:
            return "1.5.2"
        return world(command, **kwargs)

    lines = pilot_setup.run_checks(config, run_command=run)
    assert f"check=pi ok executable={executable}" in lines
    assert lines[-1] == "prerequisites=ok checks=12"


@pytest.mark.parametrize("value", ['""', "5"])
def test_check_gate_rejects_an_invalid_pi_executable_without_probing(
    tmp_path, value,
):
    """Issue #2188: `pi_executable = ""` / `= 5` is the config finding —
    the gate must not probe the default `pi` first."""
    make_world(tmp_path)
    config = tmp_path / "run" / "orbi.toml"
    config.write_text(
        config.read_text(encoding="utf-8") + f"pi_executable = {value}\n",
        encoding="utf-8",
    )
    calls = []
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(
            config,
            run_command=lambda command, **kwargs: calls.append(list(command)),
        )
    failure = excinfo.value
    assert failure.check == "config"
    assert failure.reason == (
        "invalid orbi.toml: pi_executable must be a non-empty string"
    )
    assert calls == []


def test_gate_reports_a_broken_pi_with_the_node_floor_in_the_fix_line():
    """The failure path: pi present but not executable → the structured
    `check_failed check=pi` line carries the Node floor in `fix=`."""
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        setup_checks.run_machine_checks(
            run_command=fake_run_factory({"pi_broken": True}),
        )
    failure = excinfo.value
    assert failure.check == "pi"
    assert "22.19" in failure.fix
    line = pilot_setup.format_check_failure(failure)
    assert line.startswith("check_failed check=pi ")
    assert "22.19" in line


def test_machine_collection_reports_all_independent_failures(monkeypatch):
    """The missing-config path must not stop at the first machine defect."""
    from orbi import scheduler

    monkeypatch.setattr(
        setup_checks, "check_python_version",
        lambda: (_ for _ in ()).throw(pilot_setup.CheckError(
            "python", "old", "upgrade", "https://docs.python.org",
        )),
    )
    monkeypatch.setattr(
        scheduler, "detect",
        lambda: (_ for _ in ()).throw(
            scheduler.UnsupportedPlatformError("unsupported"),
        ),
    )
    monkeypatch.setattr(setup_checks.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        setup_checks, "check_auth",
        lambda _run: (_ for _ in ()).throw(pilot_setup.SetupError("logged out")),
    )

    _, failures = setup_checks.run_machine_checks(
        run_command=lambda *_args, **_kwargs: "", collect_failures=True,
    )

    assert {failure.check for failure in failures} == {
        "python", "platform", "commands", "gh_auth", "pi",
    }


def test_machine_collection_reports_scheduler_session_failure(monkeypatch):
    from types import SimpleNamespace
    from orbi import scheduler

    sched = SimpleNamespace(
        name="systemd", display="systemd",
        probe_args=lambda _unit: ["systemctl"],
    )
    monkeypatch.setattr(scheduler, "detect", lambda: sched)
    monkeypatch.setattr(setup_checks.shutil, "which", lambda _name: "/bin/tool")
    monkeypatch.setattr(setup_checks, "check_auth", lambda _run: None)

    # Only the scheduler probe fails; the gh version probe (Issue #2497)
    # and the pi version probe (Issue #1079) are separate checks and
    # succeed here.
    def run(command, **_kwargs):
        if list(command) == ["pi", "--version"]:
            return "0.85.1"
        if list(command) == ["gh", "--version"]:
            return "gh version 2.104.0 (2025-05-01)\n"
        raise RuntimeError("user bus unavailable")

    _, failures = setup_checks.run_machine_checks(
        run_command=run,
        collect_failures=True,
    )

    assert [failure.check for failure in failures] == ["systemd_session"]


def test_missing_command_carries_the_install_hint_and_link(monkeypatch):
    monkeypatch.setattr(
        setup_checks.shutil, "which", lambda name: None if name == "gh" else "/usr/bin/x",
    )
    home = Path("/")
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(home / "orbi.toml", run_command=lambda c, **k: "")
    failure = excinfo.value
    assert failure.check == "commands"
    assert "required command missing: gh" in failure.reason
    assert setup_checks.install_hint("gh") in failure.fix
    assert failure.docs == "https://cli.github.com/"


def test_gate_refuses_a_gh_older_than_the_documented_minimum():
    """Issue #2497: a distribution `gh` (Ubuntu 24.04 ships 2.45.0) used to
    pass `orbi check` and then fail every tick; the gate names the installed
    version and the minimum in one structured finding."""
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        setup_checks.run_machine_checks(
            run_command=fake_run_factory(
                {"gh_version": "gh version 2.45.0 (2024-05-01)\n"},
            ),
        )
    failure = excinfo.value
    assert failure.check == "gh"
    assert "2.45.0" in failure.reason
    assert "2.99.0" in failure.reason
    line = pilot_setup.format_check_failure(failure)
    assert line.startswith("check_failed check=gh ")
    assert "2.45.0" in line and "2.99.0" in line


def test_orbi_install_hint_uses_the_selected_interpreter():
    """Issue #861: the actionable `orbi` install hint names the SAME
    interpreter the CLI editable step actually passes (cli_source's
    compatible selection: system python3 when it satisfies the floor,
    uv-provisioned 3.14 otherwise) — never a hardcoded
    /usr/bin/python3 that fails on Ubuntu 24.04. Issue #2001: the hint
    is built when it is reported, never at import."""
    from orbi import cli_source

    hint = setup_checks.install_hint("orbi")
    assert f"--python {cli_source.select_python_interpreter()}" in hint
    assert "/usr/bin/python3" not in hint


def test_user_bus_failure_names_the_session_and_the_systemd_docs(tmp_path):
    state: dict = {"bus_down": True}
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(f'source_repos = ["{REPO}"]\n', encoding="utf-8")
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(
            config_path, run_command=fake_run_factory(state),
        )
    failure = excinfo.value
    assert failure.check == "systemd_session"
    assert "systemd user session" in failure.reason
    assert failure.docs == (
        "https://www.freedesktop.org/software/systemd/man/systemctl.html"
    )


def test_gh_auth_failure_points_at_gh_auth_login(tmp_path):
    state: dict = {"gh_logged_out": True}
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(f'source_repos = ["{REPO}"]\n', encoding="utf-8")
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(
            config_path, run_command=fake_run_factory(state),
        )
    failure = excinfo.value
    assert failure.check == "gh_auth"
    assert "gh auth login" in failure.fix
    assert failure.docs == "https://docs.github.com/en/authentication"


def test_missing_pi_cli_fails_with_the_pi_docs_link(tmp_path, monkeypatch):
    monkeypatch.setattr(
        setup_checks.shutil, "which", lambda name: None if name == "pi" else "/usr/bin/x",
    )
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(f'source_repos = ["{REPO}"]\n', encoding="utf-8")
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(
            config_path, run_command=fake_run_factory({}),
        )
    failure = excinfo.value
    assert failure.check == "pi"
    assert failure.docs == "https://github.com/earendil-works/pi"


def test_missing_config_is_a_structured_finding_not_a_traceback(tmp_path):
    missing = tmp_path / "orbi.toml"
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(missing, run_command=fake_run_factory({}))
    failure = excinfo.value
    assert failure.check == "config"
    assert str(missing) in failure.reason
    assert "orbi setup" in failure.fix
    assert failure.docs == "https://docs.orbi.build/getting-started"


def test_invalid_config_toml_is_a_config_finding(tmp_path):
    config_path = tmp_path / "orbi.toml"
    config_path.write_text("not toml at all [", encoding="utf-8")
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(
            config_path, run_command=fake_run_factory({}),
        )
    failure = excinfo.value
    assert failure.check == "config"
    assert "invalid orbi.toml" in failure.reason


def test_config_pointing_at_a_missing_deploy_home_fails(tmp_path):
    make_world(tmp_path)
    config_path = tmp_path / "run" / "orbi.toml"
    config_path.write_text(
        f'source_repos = ["{REPO}"]\n'
        f'deploy_home = "{tmp_path / "gone"}"\n',
        encoding="utf-8",
    )
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(
            config_path, run_command=fake_run_factory({}),
        )
    failure = excinfo.value
    assert failure.check == "config"
    assert "required path missing" in failure.reason


def test_repo_access_failure_names_the_repo(tmp_path):
    make_world(tmp_path)
    state: dict = {"repo_missing": True}
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(
            tmp_path / "run" / "orbi.toml", run_command=fake_run_factory(state),
        )
    failure = excinfo.value
    assert failure.check == "repo_access"
    assert REPO in failure.reason
    assert failure.docs == "https://cli.github.com/"


def test_insufficient_repo_permission_fails(tmp_path):
    make_world(tmp_path)
    state: dict = {
        "repo_view": (
            '{"nameWithOwner":"' + REPO + '",'
            '"viewerPermission":"READ",'
            '"defaultBranchRef":{"name":"main"}}'
        ),
    }
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(
            tmp_path / "run" / "orbi.toml", run_command=fake_run_factory(state),
        )
    failure = excinfo.value
    assert failure.check == "repo_access"
    assert "insufficient permission" in failure.reason


def test_check_with_installation_token_is_read_only_and_unverified(
    tmp_path, monkeypatch, capsys,
):
    """Issue #2685: `orbi check` under an installation token (empty
    viewerPermission) exits clean, names the unverified label capability
    and sends no write request to GitHub."""
    make_world(tmp_path)
    base_run = fake_run_factory({
        "repo_view": (
            '{"nameWithOwner":"' + REPO + '",'
            '"viewerPermission":"",'
            '"defaultBranchRef":{"name":"main"}}'
        ),
    })
    calls = []

    def fake_run(command, **kwargs):
        calls.append(list(command))
        if list(command) == ["gh", "auth", "token"]:
            return "ghs_installationtoken"
        return base_run(command, **kwargs)

    lines = pilot_setup.run_checks(
        tmp_path / "run" / "orbi.toml", run_command=fake_run,
    )
    assert f"check=repo ok repo={REPO} label_capability=unverified" in lines
    assert lines[-1] == "prerequisites=ok checks=12"
    monkeypatch.setattr(cli_commands, "run_command", fake_run)
    assert cli.main([
        "check", "--config", str(tmp_path / "run" / "orbi.toml"),
    ]) == 0
    captured = capsys.readouterr()
    assert f"check=repo ok repo={REPO} label_capability=unverified" in (
        captured.out.splitlines()
    )
    assert captured.err == ""
    assert [c for c in calls if c[:2] == ["gh", "api"]] == []
    writes = [
        command for command in calls
        if any(verb in command for verb in ("POST", "PATCH", "PUT", "DELETE"))
    ]
    assert writes == []


def test_docs_name_the_unverified_label_capability_for_check():
    """Issue #2685: both language mirrors document the field and that
    `orbi setup` verifies the capability."""
    for slug in ("operations.mdx", "zh/operations.mdx"):
        text = (REPO_ROOT / "docs" / slug).read_text(encoding="utf-8")
        assert "label_capability=unverified" in text, slug
        assert "`orbi setup`" in text, slug


def test_transport_mismatch_fails_with_the_ssh_docs_link(tmp_path):
    make_world(tmp_path)
    state: dict = {
        "origin_url": f"https://github.com/{REPO}.git",
    }
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(
            tmp_path / "run" / "orbi.toml", run_command=fake_run_factory(state),
        )
    failure = excinfo.value
    assert failure.check == "transport"
    assert failure.docs == (
        "https://docs.github.com/en/authentication/connecting-to-github-with-ssh"
    )


def test_missing_origin_remote_fails_as_a_transport_finding(tmp_path):
    make_world(tmp_path)
    state: dict = {"no_origin": True}
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(
            tmp_path / "run" / "orbi.toml", run_command=fake_run_factory(state),
        )
    failure = excinfo.value
    assert failure.check == "transport"
    assert "no origin remote" in failure.reason


def test_check_world_rejects_unexpected_commands():
    """The factory double fails loudly on a command the check flow
    should never run, instead of silently answering it."""
    with pytest.raises(AssertionError, match="unexpected command"):
        fake_run_factory({})(["some", "unexpected", "command"])


def test_unreachable_transport_fails(tmp_path):
    make_world(tmp_path)
    state: dict = {"transport_down": True}
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(
            tmp_path / "run" / "orbi.toml", run_command=fake_run_factory(state),
        )
    failure = excinfo.value
    assert failure.check == "transport"
    assert "ls-remote" in failure.reason


def test_unconfigured_provider_fails_without_leaking_secrets(tmp_path):
    home = make_world(tmp_path)
    # The env file carries a secret; the pi_providers selection is
    # incomplete (no pi_provider/pi_model), so the Path B provider
    # check must fail WITHOUT ever printing a secret value.
    (home / ".orbi" / "env").write_text(
        "CHECK_TEST_SECRET=supersecret-value\n", encoding="utf-8",
    )
    config_path = tmp_path / "run" / "orbi.toml"
    config_path.write_text(
        f'source_repos = ["{REPO}"]\n'
        f'deploy_home = "{home}"\n'
        f'pi_providers = "{home / "pi-providers.json"}"\n',
        encoding="utf-8",
    )
    with pytest.raises(pilot_setup.CheckError) as excinfo:
        pilot_setup.run_checks(
            config_path, run_command=fake_run_factory({}),
        )
    failure = excinfo.value
    assert failure.check == "model_provider"
    assert "supersecret-value" not in failure.reason
    assert "supersecret-value" not in failure.fix
    provider_heading = next(
        (
            line.removeprefix("## ").strip()
            for line in (REPO_ROOT / "docs" / "getting-started.mdx")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.startswith("## ")
            and line.removeprefix("## ").strip()
            == "4. Configure the model provider"
        ),
        None,
    )
    assert provider_heading is not None
    github_slug = re.sub(r"[^\w\s-]", "", provider_heading.lower())
    github_slug = re.sub(r"[\s-]+", "-", github_slug).strip("-")
    expected_docs = (
        "https://docs.orbi.build/getting-started#" + github_slug
    )
    assert failure.docs == expected_docs
    assert pilot_setup.format_check_failure(failure).endswith(
        f"docs={expected_docs}"
    )


# --- the success path ----------------------------------------------------------


def test_run_checks_success_reports_every_step(tmp_path):
    make_world(tmp_path)
    lines = pilot_setup.run_checks(
        tmp_path / "run" / "orbi.toml", run_command=fake_run_factory({}),
    )
    assert f"check=repo ok repo={REPO}" in lines
    assert "check=model_provider ok provider=openai" in lines[-2]
    assert "key=PROVIDER_API_KEY=set" in lines[-2]
    assert lines[-1] == "prerequisites=ok checks=12"
    joined = "\n".join(lines)
    assert "check=python ok" in joined
    assert "check=command ok name=git" in joined
    assert "check=systemd_session ok" in joined
    assert "check=gh_auth ok" in joined
    assert "check=pi ok" in joined
    assert "check=config ok" in joined
    assert "check=transport ok" in joined
    assert "supersecret" not in joined


@pytest.mark.parametrize(("selection", "expected"), [
    ("", "provider=- model=-"),
    ('pi_provider = "openai"\npi_model = "gpt"\n', "provider=openai model=gpt"),
])
def test_path_a_provider_passes_check_without_pi_providers(
    tmp_path, selection, expected,
):
    home = make_world(tmp_path)
    config_path = tmp_path / "run" / "orbi.toml"
    config_path.write_text(
        f'source_repos = ["{REPO}"]\n'
        f'deploy_home = "{home}"\n' + selection,
        encoding="utf-8",
    )
    lines = pilot_setup.run_checks(
        config_path, run_command=fake_run_factory({}),
    )
    assert lines[-2] == (
        f"check=model_provider ok source=pi {expected} auth=unverified"
    )
    assert lines[-1] == "prerequisites=ok checks=12"
    assert not any("NOT CONFIGURED" in line for line in lines)


# --- the failure rendering -----------------------------------------------------


def test_format_check_failure_is_one_parseable_line():
    failure = pilot_setup.CheckError(
        "config", "config file not found: /x/orbi.toml",
        "run `orbi setup`", "https://docs.orbi.build/getting-started",
    )
    line = pilot_setup.format_check_failure(failure)
    assert line == (
        "check_failed check=config "
        'reason="config file not found: /x/orbi.toml" '
        'fix="run `orbi setup`" '
        "docs=https://docs.orbi.build/getting-started"
    )


# --- the CLI entry -------------------------------------------------------------


def test_cli_check_success_prints_the_report_and_exits_zero(
    tmp_path, monkeypatch, capsys,
):
    make_world(tmp_path)
    monkeypatch.setattr(
        cli_commands, "run_command", fake_run_factory({}),
    )
    assert cli.main([
        "check", "--config", str(tmp_path / "run" / "orbi.toml"),
    ]) == 0
    out = capsys.readouterr().out
    assert "prerequisites=ok" in out


def test_cli_check_failure_prints_one_structured_line_and_exits_one(
    tmp_path, monkeypatch, capsys,
):
    state: dict = {"gh_logged_out": True}
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(f'source_repos = ["{REPO}"]\n', encoding="utf-8")
    monkeypatch.setattr(
        cli_commands, "run_command", fake_run_factory(state),
    )
    assert cli.main(["check", "--config", str(config_path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    err = captured.err
    assert err.startswith("check_failed check=gh_auth ")
    assert "reason=" in err and "fix=" in err and "docs=" in err
    assert "Traceback" not in err


def test_cli_check_fails_when_implementation_key_missing_and_review_resolves(
    tmp_path, monkeypatch, capsys,
):
    """Issue #2687: a resolved review key no longer masks a missing
    implementation key — the model step fails with the implementation key."""
    home = make_world(tmp_path)
    implement_key = "ORBI_CHECK_IMPLEMENT_KEY"
    providers = {"providers": {
        "implement": {
            "baseUrl": "https://implement.example.test/v1",
            "api": "openai-completions",
            "apiKey": f"${implement_key}",
            "models": [{"id": "m"}],
        },
        "review": {
            "baseUrl": "https://review.example.test/v1",
            "api": "openai-completions",
            "apiKey": "review-literal",
            "models": [{"id": "m"}],
        },
    }}
    (home / "pi-providers.json").write_text(
        json.dumps(providers), encoding="utf-8",
    )
    config_path = tmp_path / "run" / "orbi.toml"
    config_path.write_text(
        f'source_repos = ["{REPO}"]\n'
        f'deploy_home = "{home}"\n'
        'pi_provider = "implement"\n'
        'pi_model = "m"\n'
        'review_pi_provider = "review"\n'
        'review_pi_model = "m"\n'
        f'pi_providers = "{home / "pi-providers.json"}"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv(implement_key, raising=False)
    monkeypatch.setattr(cli_commands, "run_command", fake_run_factory({}))
    assert cli.main(["check", "--config", str(config_path)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("check_failed check=model_provider ")
    assert implement_key in captured.err
    assert "review-literal" not in captured.err


def test_cli_check_missing_config_reports_prerequisites_before_config(
    tmp_path, monkeypatch, capsys,
):
    """A first run reports independent machine failures and the config hint."""
    config_path = tmp_path / "orbi.toml"
    monkeypatch.setattr(cli_commands, "run_command", fake_run_factory({}))
    monkeypatch.setattr(
        setup_checks.shutil, "which",
        lambda name: None if name in {"gh", "pi"} else "/usr/bin/x",
    )
    assert cli.main(["check", "--config", str(config_path)]) == 1
    err = capsys.readouterr().err
    lines = err.splitlines()
    assert lines[0].startswith("check_failed check=commands ")
    assert any(line.startswith("check_failed check=pi ") for line in lines)
    assert lines[-1].startswith("config_not_found path=")
    assert "reason=no Orbi config at this path" in err
    assert "fix=run from the deployment directory" in err
    assert "Traceback" not in err


def test_cli_setup_missing_deployment_path_fails_structured(
    tmp_path, monkeypatch, capsys,
):
    """Issue #163: the PyPI first run — `orbi setup` in a fresh dir with
    the config just created from the shipped example — fails validation
    on a missing deployment path with the structured setup_failed line,
    never a bare FileNotFoundError traceback."""
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(f'source_repos = ["{REPO}"]\n', encoding="utf-8")
    monkeypatch.setattr(
        cli_commands, "run_command", fake_run_factory({}),
    )
    assert cli.main([
        "setup", "--config", str(config_path),
    ]) == 1
    captured = capsys.readouterr()
    err = captured.err
    assert re.fullmatch(r"setup_failed reason=required path missing: .+", err.strip())
    assert "Traceback" not in err


def test_cli_setup_first_run_reports_the_starter_config_it_wrote(
    tmp_path, monkeypatch, capsys,
):
    """Issue #2286: the first `orbi setup` in a fresh directory writes the
    starter `orbi.toml` and then fails validation on the missing prompt.
    stderr names BOTH the starter THIS run wrote and the missing prompt,
    plus the two recovery routes (configure the new deployment, or inspect
    a known existing one). The repeat run never claims a creation again and
    leaves the starter untouched."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ORBI_CONFIG", raising=False)
    config_path = tmp_path / "orbi.toml"
    prompt_path = tmp_path / "prompts" / "prompt.md"
    assert not config_path.exists()

    assert cli.main(["setup"]) == 1
    err = capsys.readouterr().err
    assert err.startswith(
        f"setup_failed reason=required path missing: {prompt_path}"
    ), err
    assert f"starter_config_created={config_path.resolve()}" in err, err
    assert "configure this new deployment" in err, err
    assert "orbi status --config <deployment-config>" in err, err
    written = config_path.read_bytes()
    written_at = config_path.stat().st_mtime_ns

    assert cli.main(["setup"]) == 1
    repeat = capsys.readouterr().err
    assert repeat == (
        f"setup_failed reason=required path missing: {prompt_path}\n"
    ), repeat
    assert config_path.read_bytes() == written
    assert config_path.stat().st_mtime_ns == written_at


def test_cli_setup_missing_repo_dir_names_the_clone_command(
    tmp_path, capsys,
):
    """Issue #2012: a missing `repo_dir` fails with ONE actionable line
    — the repo to clone (`source_repos[0]`), the path and the exact
    clone command for the configured transport. "create the missing
    path" would only leave an empty directory behind and walk into the
    next failure."""
    config_path = tmp_path / "orbi.toml"
    repo_dir = tmp_path / "not-cloned-yet"
    config_path.write_text(
        f'source_repos = ["{REPO}"]\n'
        f'repo_dir = "{repo_dir}"\n',
        encoding="utf-8",
    )
    # No command runs: the config validation fails before any setup step,
    # so the line is the real entry's output, not a stubbed one.
    assert cli.main([
        "setup", "--config", str(config_path),
    ]) == 1
    err = capsys.readouterr().err
    assert err.startswith("setup_failed reason="), err
    assert REPO in err
    assert "source_repos[0]" in err
    assert str(repo_dir) in err
    assert "clone" in err
    assert f"git clone {ORIGIN_URL} {repo_dir}" in err
    assert "Traceback" not in err


def test_cli_setup_missing_repo_dir_clones_over_the_configured_https(
    tmp_path, capsys,
):
    """Issue #2012: the printed clone command follows `git_transport`;
    an https deployment must never be handed the SSH URL."""
    config_path = tmp_path / "orbi.toml"
    repo_dir = tmp_path / "not-cloned-yet"
    config_path.write_text(
        f'source_repos = ["{REPO}"]\n'
        f'repo_dir = "{repo_dir}"\n'
        'git_transport = "https"\n',
        encoding="utf-8",
    )
    assert cli.main([
        "setup", "--config", str(config_path),
    ]) == 1
    err = capsys.readouterr().err
    assert f"git clone https://github.com/{REPO}.git {repo_dir}" in err
    assert "git@github.com" not in err
