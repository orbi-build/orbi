"""The systemd scheduler implementation (Linux).

The repo templates ``systemd/orbi@.service`` and
``systemd/orbi@.timer`` are the single source of truth for the
user-level units on Linux. This module is the systemd member of the
scheduler layer (:mod:`orbi.scheduler` owns the interface, the platform
dispatch and the platform-independent orchestration); every
``systemctl``/``journalctl`` literal in ``src/orbi/`` lives here.

Platform hooks (see :class:`orbi.scheduler.Scheduler`):

- an idempotent install (copy the templates into the user unit
  directory after confirming an existing deployment uses the same
  config, ``systemctl --user daemon-reload``, enable timer
  instances through the configured ``max_concurrency`` and disable
  surplus timers) that NEVER starts/stops/restarts the service: a currently running
  Runner keeps running, and the new config takes effect at the next
  service start. An install never deletes or ``systemctl``-touches a
  non-templated unit file: a user's own ``orbi.service`` /
  ``orbi.timer`` is not Orbi's state (Issue #2067);
- a pre-start consistency check (the layer's ``check_unit_drift``
  running on this class's raw-byte content identity) that fails fast
  with a structured ``unit_drift`` line when the installed units
  drift from the templates.

No database, queue, daemon or second state store: the installed files
and systemd itself are the only state.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
from pathlib import Path

from orbi.scheduler_units import (
    MAX_RUNNER_INSTANCES,
    REPO_DIR_PLACEHOLDER,
    insights_timer_instance,
    insights_unit_names,
    service_instances,
    timer_instances,
    unit_names,
)


SERVICE_UNIT = "orbi@.service"
TIMER_UNIT = "orbi@.timer"
UNIT_NAMES = (SERVICE_UNIT, TIMER_UNIT)
# The weekly delivery-insights run (Issue #2609): one service/timer
# template pair, installed under the deployment's unit prefix.
INSIGHTS_SERVICE_UNIT = "orbi-insights@.service"
INSIGHTS_TIMER_UNIT = "orbi-insights@.timer"
INSIGHTS_UNIT_NAMES = (INSIGHTS_SERVICE_UNIT, INSIGHTS_TIMER_UNIT)


def repo_unit_dir(repo_dir: Path) -> Path:
    """The deployment checkout's unit template directory."""
    return Path(repo_dir) / "systemd"


def installed_unit_dir(unit_dir: str | None = None) -> Path:
    """The user unit directory of this machine.

    An explicit ``unit_dir`` (or ``$ORBI_UNIT_DIR``, the
    test/e2e seam) wins; then ``$XDG_CONFIG_HOME/systemd/user``; then
    ``~/.config/systemd/user`` (the standard systemd user unit
    location).
    """
    override = unit_dir or os.environ.get("ORBI_UNIT_DIR")
    if override:
        return Path(override).expanduser()
    xdg_config_home = os.environ.get("XDG_CONFIG_HOME")
    if xdg_config_home:
        return Path(xdg_config_home).expanduser() / "systemd" / "user"
    return Path.home() / ".config" / "systemd" / "user"


def sha256_hex(path: Path) -> str:
    """The sha256 of one file's content (the unit's identity)."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def render_unit_template(template_text: str, repo_dir: Path,
                         unit_name: str | None = None) -> str:
    """Render a template for the deployment's installed unit name."""
    rendered = template_text.replace(
        REPO_DIR_PLACEHOLDER, str(Path(repo_dir).resolve()),
    )
    if unit_name is not None:
        rendered = rendered.replace(
            "orbi@%i.service", f"orbi-{unit_name}@%i.service",
        )
        # The insights timer triggers its own prefixed service, so a named
        # deployment never starts another deployment's insights run.
        rendered = rendered.replace(
            "orbi-insights@%i.service",
            f"orbi-{unit_name}-insights@%i.service",
        )
    return rendered


def installed_config(unit_path: Path) -> Path | None:
    """Return the ORBI_CONFIG value from an installed service unit."""
    if not unit_path.is_file():
        return None
    text = unit_path.read_text(encoding="utf-8")
    match = re.search(
        r"\bORBI_CONFIG=(?:\"([^\"]+)\"|([^\s\"]+))", text,
    )
    if match is None:
        return None
    value = match.group(1) or match.group(2)
    # Older templates used systemd's %h specifier in ORBI_CONFIG.  Resolve
    # it before comparing with the absolute path used by current templates;
    # otherwise a reinstall of the same deployment is mistaken for a conflict.
    value = value.replace("%h", str(Path.home()))
    return Path(value).expanduser().resolve()


def unmanaged_units(installed_dir: Path) -> list[dict]:
    """List the orbi unit files no deployment's drift check can see.

    Every managed orbi unit is an installed template (``orbi@.service``,
    ``orbi-<unit_name>@.service``, and their ``@`` instances):
    the layer's drift check compares exactly those names. A hand-written
    orbi unit WITHOUT the ``@`` template form (``orbi-core.service``,
    a user's own ``orbi.timer``, ...) is invisible to every
    ``unit_names()`` set — it never drift-checks and never self-heals.
    One entry per such file, sorted by name: the unit
    name and the ``ORBI_CONFIG`` the unit points at (``None`` when the
    file carries none — timers never do). A missing unit dir has
    nothing to scan (the missing managed units are ``unit_drift``'s
    report, not this one).
    """
    installed_dir = Path(installed_dir)
    if not installed_dir.is_dir():
        return []
    entries: list[dict] = []
    for path in sorted(installed_dir.iterdir(), key=lambda p: p.name):
        name = path.name
        if not (
            path.is_file()
            and name.startswith("orbi")
            and (name.endswith(".service") or name.endswith(".timer"))
        ):
            continue
        if "@" in name:
            continue
        entries.append({"unit": name, "config": installed_config(path)})
    return entries


def timer_next_trigger(list_timers_output: str, unit_name: str) -> str:
    """The NEXT column of the given timer instance's row, or ``-``.

    ``systemctl --user list-timers --no-pager`` prints a header line
    (``NEXT  LEFT ...``) followed by one row per timer; the row whose
    UNIT column is the given instance (e.g. ``orbi@1.timer``)
    carries the next trigger time.
    """
    for line in list_timers_output.splitlines():
        columns = line.split()
        if len(columns) >= 2 and columns[-2] == unit_name:
            # NEXT is the first fixed-width column and itself contains
            # spaces ("Thu 2026-08-27 10:00:00 +08"): it ends where the
            # all-whitespace column separator begins, so take the line
            # up to the first run of two or more spaces.
            match = re.match(r"^(\S+(?: \S+)*?)  ", line)
            if match:
                return match.group(1)
            return columns[0]
    return "-"


class SystemdScheduler:
    """The Linux member of the scheduler layer (systemd user units).

    The bare ``timer_instances``/``service_instances`` names used in
    the methods below resolve to the MODULE functions (a class
    namespace is not in the lookup chain of its methods' bodies).
    """

    name = "systemd"
    display = "systemd"
    template_dir = "systemd"

    def template_units(self) -> tuple[str, ...]:
        return UNIT_NAMES + INSIGHTS_UNIT_NAMES

    def unit_pairs(self, unit_name: str | None,
                   count: int) -> list[tuple[str, str]]:
        # systemd ships TWO count-independent template files; the
        # instances are systemd-side instantiations of them.
        return list(zip(UNIT_NAMES, unit_names(unit_name)))

    def timer_instances(self, unit_name: str | None = None,
                        count: int = 1) -> tuple[str, ...]:
        return timer_instances(unit_name, count)

    def service_instances(self, unit_name: str | None = None,
                          count: int = 1) -> tuple[str, ...]:
        return service_instances(unit_name, count)

    def insights_pairs(self, unit_name: str | None) -> list[tuple[str, str]]:
        """The weekly insights service/timer pair of this deployment."""
        return list(zip(INSIGHTS_UNIT_NAMES, insights_unit_names(unit_name)))

    def insights_status(self, run_command,
                        unit_name: str | None = None) -> dict:
        """The weekly insights timer's state: enabled, active, next trigger."""
        instance = insights_timer_instance(unit_name)
        list_timers = run_command([
            "systemctl", "--user", "list-timers", "--no-pager",
        ])
        return {
            "unit": instance,
            "enabled": self.unit_enabled(run_command, instance),
            "active": self.unit_state(run_command, instance) == "active",
            "next": timer_next_trigger(list_timers, instance),
        }

    def installed_unit_dir(self, override: str | None = None) -> Path:
        return installed_unit_dir(override)

    def render_unit(self, template_text: str, repo_dir: Path,
                    unit_name: str | None = None,
                    instance: int = 1) -> str:
        # systemd instantiates instances from one template (%i); the
        # install renders the same text for every instance.
        return render_unit_template(template_text, repo_dir, unit_name)

    def content_sha(self, rendered: str) -> str:
        # The systemd drift identity is the rendered text's raw bytes.
        return hashlib.sha256(rendered.encode("utf-8")).hexdigest()

    def installed_sha(self, path: Path) -> str | None:
        path = Path(path)
        return sha256_hex(path) if path.is_file() else None

    def unit_config(self, path: Path) -> Path | None:
        return installed_config(path)

    def loaded_unit_config(self, run_command,
                           unit_name: str | None = None) -> Path | None:
        """The ORBI_CONFIG of the unit systemd actually loads.

        Activation runs through ``systemctl``, which resolves the unit
        on its own search path (the user unit directory), never the
        caller's ``--installed-dir``. ``FragmentPath`` names that file;
        systemd reports an empty path for a unit it cannot find, which
        means there is nothing to conflict with. The first instance's
        service is the probe — every instance of one template shares the
        same ``FragmentPath``.
        """
        instance = service_instances(unit_name, 1)[0]
        fragment = run_command([
            "systemctl", "--user", "show", instance,
            "-p", "FragmentPath", "--value",
        ]).strip()
        if not fragment:
            return None
        return installed_config(Path(fragment))

    def probe_args(self, unit_name: str | None = None) -> list[str]:
        """The `systemctl --user` probe command proving the user bus.

        Probes an INSTANCE name (verified against the real CLI: `systemctl
        show` rejects the bare template name `orbi@.timer` but accepts
        instance names, exiting 0 with `not-found` before the units are
        installed — the probe only needs the user bus).
        """
        return [
            "systemctl", "--user", "show", "-p", "LoadState", "--value",
            timer_instances(unit_name, 1)[0],
        ]

    def unit_enabled(self, run_command, instance: str) -> bool:
        """Whether the systemd unit is enabled.

        ``systemctl --user is-enabled`` exits non-zero with the state word on
        stdout (``disabled``, ``masked``, ...) for a unit that is NOT enabled —
        that non-zero exit is documented systemd behavior, not a command
        failure. A genuine systemctl failure (no user bus: empty
        stdout, error on stderr) re-raises so setup fails fast.
        """
        try:
            state = run_command(["systemctl", "--user", "is-enabled", instance])
        except subprocess.CalledProcessError as exc:
            state = (exc.stdout or "").strip()
            if state not in ("disabled", "masked", "static", "indirect"):
                raise
        return state == "enabled"

    def unit_state(self, run_command, instance: str) -> str:
        """The instance's ActiveState via `systemctl --user show`."""
        return run_command([
            "systemctl", "--user", "show", "-p", "ActiveState",
            "--value", instance,
        ])

    def instances_status(self, run_command, unit_name: str | None = None,
                         *, max_concurrency: int) -> dict[str, dict]:
        """One report entry per configured timer instance.

        The enabled state (``is-enabled``), the active state
        (``show -p ActiveState``) and the next trigger time
        (``list-timers``, read once).
        """
        list_timers = run_command([
            "systemctl", "--user", "list-timers", "--no-pager",
        ])
        instances: dict[str, dict] = {}
        for instance in timer_instances(unit_name, max_concurrency):
            instances[instance] = {
                "enabled": self.unit_enabled(run_command, instance),
                "active": self.unit_state(run_command, instance) == "active",
                "next": timer_next_trigger(list_timers, instance),
            }
        return instances

    def journal_lines(self, run_command, repo_dir: Path | None = None,
                      unit_name: str | None = None, *,
                      max_concurrency: int,
                      since_minutes: int | None = None,
                      lines: int | None = None) -> list[str]:
        """One bounded `journalctl` query per service instance.

        ``since_minutes`` bounds the window (the crash scan);
        ``lines`` bounds the tail (the doctor report). ``repo_dir``
        is the file-backed implementations' anchor; journalctl needs
        nothing from it.
        """
        collected: list[str] = []
        for unit in service_instances(unit_name, max_concurrency):
            command = ["timeout", "30", "journalctl", "--user", "-u", unit]
            if since_minutes is not None:
                command += ["--since", f"-{since_minutes}min"]
            if lines is not None:
                command += ["-n", str(lines)]
            output = run_command(command + ["--no-pager", "-q"])
            collected.extend(output.splitlines())
        return collected

    def restart_hint(self, unit_name: str | None = None) -> str:
        return f"systemctl --user start {service_instances(unit_name, 1)[0]}"

    def _insights_timer(self, run_command, installed_dir: Path,
                        unit_name: str | None, *, insights: bool) -> None:
        """Enable the weekly insights timer, or disable it when off.

        `insights` is the config switch (insights_timer): true enables
        the instance (the timer fires on its own weekly calendar; the
        service is never started here), false disables it before the
        caller removes the managed files. Only the OFF direction runs
        on the self-heal path (callers pass `enable=False` there), so
        the Issue #1364 rule — a self-heal never re-enables a timer —
        still holds; turning the switch ON is `orbi setup` /
        `orbi install-units`. It reads the installed timer file, so a
        deployment without that unit issues no systemctl command.
        """
        timer = insights_unit_names(unit_name)[1]
        if not (Path(installed_dir) / timer).is_file():
            return
        run_command([
            "systemctl", "--user", "enable" if insights else "disable",
            "--now", insights_timer_instance(unit_name),
        ])

    def activate_instances(self, run_command, installed_dir: Path,
                           unit_name: str | None = None, *,
                           max_concurrency: int,
                           enable: bool = True,
                           insights: bool = True) -> None:
        """daemon-reload, then converge the timer instances.

        With ``enable`` (the normal install), enables instances through
        ``max_concurrency`` and disables the surplus up to
        ``MAX_RUNNER_INSTANCES`` (Issue #827: the whole 1..MAX universe
        converges onto the configured capacity, so a downscale disables
        the surplus instance). With ``enable=False`` (the pre-start
        self-heal) only ``daemon-reload`` runs: an instance the operator
        disabled is never re-enabled (Issue #1364). These operations
        activate or stop only timers, never services. The services are
        NEVER started, stopped or restarted: a currently running
        Runner keeps running, and the new config takes effect at the
        next service start.
        """
        run_command(["systemctl", "--user", "daemon-reload"])
        if enable:
            instances = timer_instances(unit_name, MAX_RUNNER_INSTANCES)
            for instance in instances[:max_concurrency]:
                run_command(
                    ["systemctl", "--user", "enable", "--now", instance],
                )
            for instance in instances[max_concurrency:]:
                run_command(
                    ["systemctl", "--user", "disable", "--now", instance],
                )
        # Issue #2609: the insights switch is the CONFIG's decision, so
        # turning it OFF runs on the self-heal path too; turning it ON
        # never re-enables a timer behind the operator (Issue #1364).
        if enable or not insights:
            self._insights_timer(
                run_command, installed_dir, unit_name, insights=insights,
            )

    def unmanaged_entries(self, installed_dir: Path) -> list[dict]:
        return unmanaged_units(installed_dir)
