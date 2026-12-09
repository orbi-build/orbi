"""Tick-start activation of the weekly delivery-insights schedule.

Issue #2642: a self-hosted deployment that upgrades to a release carrying
the weekly insights unit never runs `orbi setup`, so the tick start is the
only place that can enable the schedule. This module owns that one
operation and the per-deployment record behind it:

- :func:`ensure_insights_timer` runs at every tick start (the clean and the
  self-healed branch of :func:`orbi.scheduler.check_unit_drift` /
  :func:`orbi.scheduler.sync_drifted_units`). With `insights_timer = true`
  and no marker yet it enables the installed schedule ONCE through the
  platform hook and writes the marker.
- :func:`insights_enabled_marker` names that record
  (`.<prefix>-insights-enabled` in the unit directory, one per `unit_name`),
  so two deployments sharing a unit directory never read or clear each
  other's state.
- A marker means Orbi already enabled it: a later operator
  `systemctl --user disable` / `launchctl disable` is kept (Issue #1364).
  `insights_timer = false` clears the marker and enables nothing.

No database and no second state store: the marker is one file beside the
installed units, and the platform scheduler stays the source of enablement.
"""
from __future__ import annotations

from pathlib import Path

from orbi.scheduler_units import unit_prefix


def insights_enabled_marker(installed_dir: Path,
                            unit_name: str | None = None) -> Path:
    """The per-deployment record that Orbi enabled the insights timer once."""
    return Path(installed_dir) / (
        f".{unit_prefix(unit_name)}-insights-enabled"
    )


def ensure_insights_timer(installed_dir: Path | None = None,
                          unit_name: str | None = None, *,
                          run_command,
                          insights: bool = True,
                          sched) -> bool:
    """Tick-start activation of the weekly insights timer (Issue #2642).

    Returns True only when THIS call enabled the schedule. A marker means
    Orbi already did so and a later operator disable must be kept. With
    ``insights=False`` the marker is cleared (the switch can be turned back
    on) and nothing is enabled.
    """
    if installed_dir is None:
        installed_dir = sched.installed_unit_dir()
    installed_dir = Path(installed_dir)
    marker = insights_enabled_marker(installed_dir, unit_name)
    if not insights:
        if marker.is_file():
            marker.unlink()
        return False
    if marker.is_file():
        return False
    if not sched.enable_insights_timer(run_command, installed_dir, unit_name):
        return False
    mark_insights_enabled(installed_dir, unit_name)
    return True


def mark_insights_enabled(installed_dir: Path,
                          unit_name: str | None = None) -> None:
    """Record that Orbi enabled the schedule (setup/install-units path)."""
    insights_enabled_marker(installed_dir, unit_name).write_text(
        "enabled\n", encoding="utf-8",
    )


def remove_insights_units(sched, installed_dir: Path,
                          unit_name: str | None) -> list[str]:
    """Remove the managed insights units the config switched off, and the
    marker with them (turning the switch back on enables them again)."""
    installed_dir = Path(installed_dir)
    removed: list[str] = []
    for _, name in sched.insights_pairs(unit_name):
        path = installed_dir / name
        if path.is_file():
            path.unlink()
            removed.append(name)
    marker = insights_enabled_marker(installed_dir, unit_name)
    if marker.is_file():
        marker.unlink()
    return removed


def disabled_insights_entries(sched, repo_dir: Path, installed_dir: Path,
                              unit_name: str | None) -> list[dict]:
    """Drift entries for insights units a switched-off config must remove."""
    entries: list[dict] = []
    for template_name, name in sched.insights_pairs(unit_name):
        installed_path = Path(installed_dir) / name
        if not installed_path.is_file():
            continue
        entries.append({
            "unit": name,
            "repo_path": Path(repo_dir) / sched.template_dir / template_name,
            "installed_path": installed_path,
            "repo_sha256": None,
            "installed_sha256": sched.installed_sha(installed_path),
            "missing": False,
            "drifted": True,
        })
    return entries
