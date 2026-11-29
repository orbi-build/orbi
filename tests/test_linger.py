"""Lingering keeps the self-hosted timer running after logout (Issue #2496).

`Linger=no` is the Ubuntu default: logind ends the user session when
the operator logs out and the `orbi@N.timer` unit stops, so a
self-hosted Runner silently stops ticking (#322, finding 7).

The acceptance is exercised against a REAL stubbed `loginctl` on PATH
(the ticket's fixture): setup calls it through
:func:`orbi.journal.run_command`, so the command shape, the exit
status and the refusal text all come from a process, not from an
in-test guess. No test in this file runs the host's `loginctl` or
`systemctl --user`: the stub directory is the whole PATH, so a call
that missed the stub fails instead of touching the machine.
"""
import os
import pwd
import subprocess
from pathlib import Path

import pytest

from orbi import journal, launchd_deploy, linger

# Pin the platform: the linger step is Linux-only, and the suite runs on
# Linux CI and the hosted macOS runner alike (tests/conftest.py).
pytestmark = pytest.mark.usefixtures("systemd_scheduler")


def login_user() -> str:
    """The account logind is asked about: the current uid's login name."""
    return pwd.getpwuid(os.getuid()).pw_name


def stub_loginctl(tmp_path: Path, monkeypatch, *, report="no",
                  refuse=False) -> Path:
    """Put a real `loginctl` executable FIRST and ONLY on PATH.

    It records every invocation (one command line per line) and answers
    `show-user ... -p Linger` with ``Linger=<report>``; with
    ``refuse=True`` `enable-linger` exits 1 with logind's own
    refusal text.
    """
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    record = tmp_path / "loginctl.calls"
    refusal = (
        "    echo 'Could not enable linger: Access denied' >&2\n"
        "    exit 1\n"
    ) if refuse else "    exit 0\n"
    stub = stub_dir / "loginctl"
    stub.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{record}"\n'
        'case "$1" in\n'
        "  show-user)\n"
        f'    echo "Linger={report}"\n'
        "    exit 0\n"
        "    ;;\n"
        "  enable-linger)\n"
        f"{refusal}"
        "    ;;\n"
        "esac\n"
        "exit 2\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(stub_dir))
    return record


def invocations(record: Path) -> list[list[str]]:
    """The argv of every call the stub recorded (one line per call)."""
    return [
        line.split(" ")
        for line in record.read_text(encoding="utf-8").splitlines()
    ]


def test_stubbed_loginctl_enables_linger_and_reports_success(tmp_path, monkeypatch):
    """Acceptance 1: `Linger=no` runs `enable-linger` for the current
    user and reports the session as lingering."""
    record = stub_loginctl(tmp_path, monkeypatch, report="no")
    user = login_user()
    result = linger.ensure_linger(journal.run_command)
    assert invocations(record) == [
        ["show-user", user, "-p", "Linger"],
        ["enable-linger", user],
    ]
    assert result == {
        "user": user, "state": "enabled", "action": "enable-linger",
        "reason": None, "fix": None,
    }
    assert linger.linger_lines(result) == [
        f"linger=enabled user={user} action=enable-linger",
    ]


def test_stubbed_loginctl_refusal_names_the_admin_command(tmp_path, monkeypatch):
    """Acceptance 2: a refused `enable-linger` (polkit wants an
    administrator) is one line naming the command to run — never a
    failure of the linger step."""
    record = stub_loginctl(tmp_path, monkeypatch, report="no", refuse=True)
    user = login_user()
    result = linger.ensure_linger(journal.run_command)
    assert invocations(record) == [
        ["show-user", user, "-p", "Linger"],
        ["enable-linger", user],
    ]
    assert result == {
        "user": user, "state": "off", "action": "enable-linger",
        "reason": "Could not enable linger: Access denied",
        "fix": f"sudo loginctl enable-linger {user}",
    }
    assert linger.linger_lines(result) == [
        f'linger=off user={user} action=enable-linger '
        f'reason="Could not enable linger: Access denied" '
        f'fix="sudo loginctl enable-linger {user}"'
    ]


def test_stubbed_loginctl_already_lingering_runs_no_enable(tmp_path, monkeypatch):
    """Acceptance 3: `Linger=yes` never calls `enable-linger`."""
    record = stub_loginctl(tmp_path, monkeypatch, report="yes")
    user = login_user()
    result = linger.ensure_linger(journal.run_command)
    assert invocations(record) == [["show-user", user, "-p", "Linger"]]
    assert result == {
        "user": user, "state": "enabled", "action": None,
        "reason": None, "fix": None,
    }
    assert linger.linger_lines(result) == [f"linger=enabled user={user}"]


def test_unreadable_linger_state_falls_through_to_enable_linger():
    """A failing state probe must not mask the real attempt: the
    idempotent enable-linger runs and its own outcome is reported."""
    calls: list[list[str]] = []

    def run_command(command, **kwargs):
        calls.append(list(command))
        if command[1] == "show-user":
            raise subprocess.CalledProcessError(1, command, stderr="no seat")
        return ""

    result = linger.ensure_linger(run_command, "orbi-user")
    assert calls == [
        ["loginctl", "show-user", "orbi-user", "-p", "Linger"],
        ["loginctl", "enable-linger", "orbi-user"],
    ]
    assert result["state"] == "enabled"
    assert result["action"] == "enable-linger"


def test_refusal_without_stderr_still_names_the_fix():
    """A silent refusal keeps the one-line instruction (the reason falls
    back to the command error, never an empty field)."""
    def run_command(command, **kwargs):
        if command[1] == "show-user":
            return "Linger=no"
        raise subprocess.CalledProcessError(1, command, stderr="")

    result = linger.ensure_linger(run_command, "orbi-user")
    assert result["state"] == "off"
    assert result["reason"].startswith(
        "Command '['loginctl', 'enable-linger', 'orbi-user']' returned"
    )
    assert result["fix"] == "sudo loginctl enable-linger orbi-user"


def test_macos_never_probes_or_runs_loginctl():
    """launchd has no linger switch (a LaunchAgent is not torn down with
    the login session): setup is unchanged there — no command runs."""
    assert linger.ensure_linger(
        lambda command, **kwargs: pytest.fail(f"ran {command}"),
        "orbi-user", sched=launchd_deploy.LaunchdScheduler(),
    ) is None
    assert linger.linger_lines(None) == []
