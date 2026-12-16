"""The prerequisite checks of `orbi setup` and `orbi check`.

Extracted from :mod:`orbi.pilot_setup` (Issue #1861): every independent
gate step lives here — the required commands and the `gh` version
floor (Issue #2497), the scheduler user session, `gh auth`, the
per-repo access/permission check (including the
installation-token label probe), and the machine check sequence that
`orbi check` runs first. The Pi prerequisite — its ONE probe, its
findings and the `pi_executable` read — lives in :mod:`orbi.pi_exec`
(Issue #2188).

Each step raises :class:`CheckError` (the structured finding with its
repair action and the official documentation link) or the shared
:class:`orbi.setup_config.SetupError` for a failed setup prerequisite.
The wording, the order and the `check=<step> ok` lines are the public
contract: `orbi setup` and `orbi check` must never disagree about what a
prerequisite is. This module never imports `orbi.pilot_setup` (no
reverse import) and never imports `runner` (Constitution Article 3.3).
"""
from __future__ import annotations

import json
import shutil
import sys
from uuid import uuid4

from orbi import cli_source, gh_version, github, pi_exec, scheduler
from orbi.config import PI_EXECUTABLE_DEFAULT
from orbi.journal import quote_value
from orbi.setup_config import SetupError


class CheckError(RuntimeError):
    """One failed `orbi check` prerequisite (read-only gate).

    ``check`` names the failed step, ``reason`` the concrete finding,
    ``fix`` the repair action and ``docs`` the official documentation
    link (never a secret value — the provider status stays value-free).
    """

    def __init__(self, check: str, reason: str, fix: str, docs: str):
        super().__init__(f"{check}: {reason}")
        self.check = check
        self.reason = reason
        self.fix = fix
        self.docs = docs


def format_check_failure(exc: CheckError) -> str:
    """The one parseable stderr line for a failed gate."""
    return (
        f"check_failed check={exc.check} "
        f"reason={quote_value(exc.reason)} "
        f"fix={quote_value(exc.fix)} docs={exc.docs}"
    )


# Permissions that may create/edit labels (GitHub viewerPermission).
WRITE_PERMISSIONS = frozenset({"WRITE", "MAINTAIN", "ADMIN"})


# Required local commands (checked with shutil.which). The
# the installed `orbi` CLI is a prerequisite too — the scheduler
# entry it documents (and the service's ExecStart) must exist.
# `uv` is a prerequisite too — the CLI editable step
# calls `uv tool install`, so a machine that has the CLI
# but no uv must fail HERE (with actionable install guidance), not
# mid-install with an indirect error.
REQUIRED_COMMANDS = ("git", "gh", "uv", "orbi")


def orbi_install_hint() -> str:
    """The actionable ``orbi`` install hint.

    Built when the hint is NEEDED, never at import: it names the
    interpreter the editable reinstall will actually use
    (:func:`orbi.cli_source.select_python_interpreter` — the SAME
    compatible selection the CLI editable step passes, Issue #861), and
    that selection runs a subprocess probe. Importing a module must
    never spawn one (Issue #2001).
    """
    return (
        "install the editable uv tool CLI from the deployment checkout: "
        f"uv tool install --force --reinstall --editable --python "
        f"{cli_source.select_python_interpreter()} <repo_dir>"
    )


# Actionable install guidance per required command: the
# missing-command error must tell the user how to install the
# prerequisite. The uv entry is the official installer command, verified
# against https://docs.astral.sh/uv/getting-started/installation/.
# An entry may be a callable: it is evaluated by :func:`install_hint`
# when the hint is actually reported (the ``orbi`` one decides the
# interpreter, a subprocess probe — never run at import, Issue #2001).
COMMAND_INSTALL_HINTS = {
    "git": (
        "install git (e.g. `apt-get install git` / `dnf install git` / "
        "`brew install git`)"
    ),
    "gh": (
        "install the GitHub CLI (https://cli.github.com/) and log in "
        "with `gh auth login` (setup verifies the login, it never runs "
        "it for you)"
    ),
    "python3": (
        "install Python 3.14 (the production minor version pinned by CI)"
    ),
    "uv": (
        "install uv first: curl -LsSf https://astral.sh/uv/install.sh | sh "
        "(https://docs.astral.sh/uv/getting-started/installation/)"
    ),
    "orbi": orbi_install_hint,
}


def install_hint(name: str) -> str:
    """The actionable install guidance for one missing command.

    A callable entry is evaluated HERE — the ``orbi`` hint names the
    interpreter a reinstall will use, and deciding it runs the
    interpreter probe, so it is built when a missing command is
    actually reported, never at import (Issue #2001).
    """
    hint = COMMAND_INSTALL_HINTS[name]
    return hint() if callable(hint) else hint


# The Python floor the `orbi check` gate enforces. An alias of the
# interpreter-selection floor (Issue #861) in cli_source — pinned
# against the PEP 621 `requires-python` by tests/test_cli_packaging.py:
# pip enforces the same floor at install time, the gate re-states it at
# runtime so a hand-rolled interpreter cannot silently run the CLI.
REQUIRED_PYTHON = cli_source.REQUIRED_PYTHON


# Official documentation links the check failures carry:
# every failure names its repair action AND the official doc.
DOCS_LINKS = {
    "python": "https://www.python.org/downloads/",
    "git": "https://git-scm.com/downloads",
    "gh": "https://cli.github.com/",
    "gh_auth": "https://docs.github.com/en/authentication",
    "uv": "https://docs.astral.sh/uv/getting-started/installation/",
    **scheduler.DOCS,
    "ssh": (
        "https://docs.github.com/en/authentication/"
        "connecting-to-github-with-ssh"
    ),
    "pi": "https://github.com/earendil-works/pi",
    "config": "https://docs.orbi.build/getting-started",
    "provider": (
        "https://docs.orbi.build/getting-started"
        "#4-configure-the-model-provider"
    ),
}


# The per-command official link for the gate's command step (the SET and
# the hints stay single-sourced in REQUIRED_COMMANDS /
# COMMAND_INSTALL_HINTS — setup and check cannot disagree).
CHECK_COMMAND_DOCS = {
    "git": DOCS_LINKS["git"],
    "gh": DOCS_LINKS["gh"],
    "uv": DOCS_LINKS["uv"],
    "orbi": DOCS_LINKS["config"],
}


# The scheduler-session step's per-platform repair hint (the
# launchctl/systemctl literals live in the scheduler implementations;
# only the operator-facing wording lives here).
SESSION_FIX = {
    "systemd": (
        "run orbi inside a systemd user session (log in locally or "
        "start the user session)"
    ),
    "launchd": (
        "log in to the macOS GUI session (launchd's gui domain must "
        "exist for this user)"
    ),
}


def session_unavailable_message(sched, detail: str) -> str:
    """The one human-readable line for an unreachable scheduler session."""
    return (
        f"{sched.display} user session unavailable (is a {sched.display} "
        f"session running?): {detail}"
    )


def _setup_finding(check: str, reason: str, fix: str, _docs: str) -> SetupError:
    """The setup gate's single-line finding for a check probe.

    ``SetupError`` carries no structured reason/fix/docs triple, so —
    like the missing-command guidance — the repair goes inline; the
    finding's own fix text already names the official install source.
    """
    return SetupError(f"{reason} — {fix}")


def check_commands(run_command, unit_name: str | None = None,
                   *, sched=None) -> dict:
    """Verify the required commands and the scheduler user session.

    ``git``, ``gh``, ``uv`` and the installed ``orbi`` CLI must be on
    the PATH (``uv`` is
    checked explicitly because the CLI editable step calls
    ``uv tool install``); a missing command fails fast with the
    actionable install guidance for that command (``COMMAND_INSTALL_
    HINTS``). The installed ``gh`` must also meet the documented
    minimum (Issue #2497: Ubuntu 24.04's 2.45.0 used to pass setup and
    fail every tick). The platform scheduler's user session must be
    reachable (the scheduler's ``probe_args`` must succeed — a machine
    without systemd/launchd or a headless session without a user session
    fails fast with the concrete reason).
    No mutation happens here.
    """
    try:
        sched = sched or scheduler.detect()
    except scheduler.UnsupportedPlatformError as exc:
        raise SetupError(str(exc)) from exc
    paths: dict[str, str] = {}
    for name in REQUIRED_COMMANDS:
        path = shutil.which(name)
        if path is None:
            raise SetupError(
                f"required command missing: {name} (not on PATH) — "
                f"{install_hint(name)}"
            )
        paths[name] = path
    gh_version.check_gh_version(run_command, _setup_finding, DOCS_LINKS)
    try:
        run_command(sched.probe_args(unit_name))
    except Exception as exc:
        raise SetupError(
            session_unavailable_message(sched, str(exc))
        ) from exc
    paths[sched.name] = "session-ok"
    return paths


def check_auth(run_command) -> None:
    """Verify ``gh auth status`` (logged in with a usable token)."""
    try:
        github.run_gh_read_command(
            ["gh", "auth", "status"], command_runner=run_command,
        )
    except Exception as exc:
        raise SetupError(
            f"gh auth status failed (log in with `gh auth login`): {exc}"
        ) from exc


def token_is_installation(run_command) -> bool:
    """Is the gh credential a GitHub App installation token (``ghs_``)?

    ``viewerPermission`` is only meaningful for a user
    token; an installation token reports an empty field there. The
    token prefix (verified against gh 2.100.0 ``gh auth token``) is the
    credential shape's ground truth. An unreadable token is NOT an
    installation token: the caller keeps its existing fail-fast.
    """
    try:
        token = github.run_gh_read_command(
            ["gh", "auth", "token"], command_runner=run_command,
        ).strip()
    except Exception:
        return False
    return token.startswith("ghs_")


def probe_label_capability(repo: str, run_command) -> None:
    """Prove the credential can manage labels with a one-shot probe.

    Create a uniquely-named probe label and delete it again
    (verified against the real API on 2026-09-09: create → 201 JSON,
    delete → 204, both for a user token here and for the installation
    token in the Issue scene). A create failure is a readable fail
    fast with the repair action; a delete failure still fails fast and
    names the label a human may have to remove.
    """
    name = f"orbi-setup-probe-{uuid4().hex[:8]}"
    try:
        github.run_gh_write_command([
            "gh", "api", "-X", "POST", f"repos/{repo}/labels",
            "-f", f"name={name}", "-f", "color=cccccc",
            "-f", "description=orbi setup capability probe",
        ], command_runner=run_command)
    except Exception as exc:
        raise SetupError(
            f"installation token cannot manage labels in {repo}: {exc} "
            "(the GitHub App needs the Issues read/write repository "
            f"permission and must be installed on {repo})"
        ) from exc
    try:
        github.run_gh_write_command([
            "gh", "api", "-X", "DELETE", f"repos/{repo}/labels/{name}",
        ], command_runner=run_command)
    except Exception as exc:
        raise SetupError(
            f"installation token label probe cleanup failed for {repo}: "
            f"the probe label {name!r} may be left behind: {exc}"
        ) from exc


def check_repo(repo: str, run_command, *, probe_labels: bool = True) -> dict:
    """Verify the target repo exists and the viewer may write to it.

    ``gh repo view`` (verified against the real CLI: unknown repo exits
    non-zero, a readable repo returns ``nameWithOwner``,
    ``viewerPermission`` and ``defaultBranchRef``). The viewer
    permission must allow label mutation (WRITE/MAINTAIN/ADMIN).
    An installation token (``ghs_``) reports an empty
    ``viewerPermission`` although its issues:write manages labels, so
    the empty field is decided by a one-shot create+delete label probe
    unless ``probe_labels`` is false (`orbi check`, which must never
    write); a user token keeps the exact prior behavior.
    """
    try:
        raw = github.run_gh_read_command([
            "gh", "repo", "view", repo,
            "--json", "nameWithOwner,viewerPermission,defaultBranchRef",
        ], command_runner=run_command)
    except Exception as exc:
        raise SetupError(
            f"repo not accessible: {repo} (gh repo view failed: {exc})"
        ) from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        data = None
        for line in raw.splitlines():
            try:
                candidate = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, dict):
                data = candidate
                break
        if data is None:
            raise SetupError(
                f"cannot parse gh repo view output for {repo}: {raw!r}"
            ) from exc
    if not isinstance(data, dict):
        raise SetupError(
            f"cannot parse gh repo view output for {repo}: {raw!r}"
        )
    permission = data.get("viewerPermission")
    label_capability = None
    if permission not in WRITE_PERMISSIONS:
        if not permission and token_is_installation(run_command):
            if probe_labels:
                probe_label_capability(repo, run_command)
            else:
                label_capability = "unverified"
            permission = "INSTALLATION"
        else:
            raise SetupError(
                f"insufficient permission for {repo}: viewerPermission="
                f"{permission!r} (one of {sorted(WRITE_PERMISSIONS)} "
                "required to manage labels)"
            )
    name_with_owner = data.get("nameWithOwner")
    if not isinstance(name_with_owner, str) or not name_with_owner:
        raise SetupError(
            f"cannot parse gh repo view output for {repo}: "
            "nameWithOwner missing"
        )
    default_branch = (data.get("defaultBranchRef") or {}).get("name")
    if not isinstance(default_branch, str) or not default_branch:
        raise SetupError(
            f"cannot parse gh repo view output for {repo}: "
            "defaultBranchRef.name missing"
        )
    return {
        "repo": name_with_owner,
        "permission": permission,
        "default_branch": default_branch,
        **({"label_capability": label_capability} if label_capability else {}),
    }


def check_python_version() -> None:
    """The running interpreter satisfies the packaging floor."""
    if sys.version_info[:2] < REQUIRED_PYTHON:
        floor = ".".join(str(part) for part in REQUIRED_PYTHON)
        raise CheckError(
            "python",
            f"python {sys.version_info[0]}.{sys.version_info[1]} is too "
            f"old (orbi requires >= {floor})",
            f"install Python {floor} and run orbi in that environment",
            DOCS_LINKS["python"],
        )


def run_machine_checks(*, run_command, collect_failures: bool = False, pi_executable: str = PI_EXECUTABLE_DEFAULT) -> tuple[list[str], list[CheckError]]:
    """Run the config-independent checks, optionally collecting failures.

    The normal gate remains fail-fast.  The missing-config CLI path uses the
    collection mode so independent machine problems can be shown together.
    """
    lines: list[str] = []
    failures: list[CheckError] = []

    def record(check):
        try:
            check()
        except CheckError as exc:
            if not collect_failures:
                raise
            failures.append(exc)
            return False
        return True

    if record(check_python_version):
        lines.append(
            f"check=python ok version="
            f"{sys.version_info.major}.{sys.version_info.minor}."
            f"{sys.version_info.micro}"
        )
    try:
        sched = scheduler.detect()
    except scheduler.UnsupportedPlatformError as exc:
        failure = CheckError(
            "platform", str(exc),
            "run orbi on Linux (systemd) or macOS (launchd)",
            scheduler.ISSUE_URL,
        )
        if not collect_failures:
            raise failure from exc
        failures.append(failure)
        sched = None

    present: set[str] = set()
    for name in REQUIRED_COMMANDS:
        if shutil.which(name) is None:
            failure = CheckError(
                "commands",
                f"required command missing: {name} (not on PATH)",
                install_hint(name), CHECK_COMMAND_DOCS[name],
            )
            if not collect_failures:
                raise failure
            failures.append(failure)
        else:
            present.add(name)
            lines.append(f"check=command ok name={name}")

    # Issue #2497: the installed gh must meet the documented minimum —
    # a missing gh already carried the commands finding above.
    if "gh" in present:
        record(lambda: gh_version.check_gh_version(
            run_command, CheckError, DOCS_LINKS,
        ))

    if sched is not None:
        def check_session():
            try:
                run_command(sched.probe_args(None))
            except Exception as exc:
                raise CheckError(
                    f"{sched.name}_session",
                    session_unavailable_message(sched, str(exc)),
                    SESSION_FIX[sched.name], DOCS_LINKS[sched.name],
                ) from exc

        if record(check_session):
            lines.append(f"check={sched.name}_session ok")

    def check_gh_auth():
        try:
            check_auth(run_command)
        except SetupError as exc:
            raise CheckError(
                "gh_auth", str(exc), "log in with `gh auth login`",
                DOCS_LINKS["gh_auth"],
            ) from exc

    if record(check_gh_auth):
        lines.append("check=gh_auth ok")
    if record(lambda: pi_exec.check_pi_command(run_command, pi_executable, CheckError, DOCS_LINKS)):
        lines.append(pi_exec.ok_line(pi_executable))
    return lines, failures
