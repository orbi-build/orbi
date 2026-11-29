"""Keep the user's timers running after logout (Issue #2496).

A systemd *user* timer lives inside the user's session: with
`Linger=no` — the Ubuntu default — logind ends that session when the
operator logs out and the timer stops firing, so a self-hosted Runner
silently stops ticking and looks broken (#322, finding 7). On Linux
setup turns the user's linger on. launchd has no such switch (a
LaunchAgent lives in the user's gui domain and is not torn down with
the login session), so macOS setup is unchanged.

The `loginctl` literals live here; the platform is chosen by
:func:`orbi.scheduler.detect`, the one dispatch every consumer reads.
A refused `enable-linger` is NOT a setup failure: the result names the
command an administrator must run and setup carries on.
"""
from __future__ import annotations

import os
import pwd

from orbi import scheduler
from orbi.journal import quote_value

# The one-line repair when logind refuses `enable-linger` for the user's
# own account: it then needs an administrator.
LINGER_FIX = "sudo loginctl enable-linger {user}"


def current_user() -> str:
    """The login account name, in the form loginctl takes it."""
    return pwd.getpwuid(os.getuid()).pw_name


def ensure_linger(run_command, user: str | None = None, sched=None) -> dict | None:
    """Keep this user's timers running after logout (Linux only).

    ``loginctl show-user <user> -p Linger`` prints ``Linger=yes`` or
    ``Linger=no`` and exits 0; ``loginctl enable-linger <user>`` is
    allowed for one's own account under the default polkit rules, while
    another account's request exits 1 with "Access denied ... requires
    interactive authentication".

    Returns ``None`` off systemd (launchd has no linger switch).
    Already lingering runs no `enable-linger`; an unreadable state runs
    the (idempotent) enable-linger so its own failure is the reported
    reason instead of a swallowed probe error.
    """
    sched = sched or scheduler.detect()
    if sched.name != "systemd":
        return None
    user = user or current_user()
    try:
        shown = str(run_command(
            ["loginctl", "show-user", user, "-p", "Linger"],
        ))
    except Exception:
        shown = ""
    if any(line.strip() == "Linger=yes" for line in shown.splitlines()):
        return {
            "user": user, "state": "enabled", "action": None,
            "reason": None, "fix": None,
        }
    try:
        run_command(["loginctl", "enable-linger", user])
    except Exception as exc:
        reason = (getattr(exc, "stderr", None) or "").strip() or str(exc)
        return {
            "user": user, "state": "off", "action": "enable-linger",
            "reason": " ".join(reason.split()),
            "fix": LINGER_FIX.format(user=user),
        }
    return {
        "user": user, "state": "enabled", "action": "enable-linger",
        "reason": None, "fix": None,
    }


def linger_lines(linger: dict | None) -> list[str]:
    """The setup output line for the linger step (none off Linux)."""
    if linger is None:
        return []
    return [
        f"linger={linger['state']} user={linger['user']}"
        + (f" action={linger['action']}" if linger["action"] else "")
        + (f" reason={quote_value(linger['reason'])}"
           if linger["reason"] else "")
        + (f" fix={quote_value(linger['fix'])}" if linger["fix"] else "")
    ]
