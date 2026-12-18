"""Read-only deployment inventory for `orbi doctor` (Issues #1519, #2689).

Discovers every installed deployment from the user's Orbi scheduler units,
compares task pools, lists each deployment with its local capacity and held
slots, and resolves a missing read-only config from the current Git checkout.
Reads only ``source_repos``, ``repo_dir`` and ``max_concurrency`` from sibling
configs — never their env/provider files — and runs no gh command or
per-deployment git command (checkout selection only probes the current
working-tree root locally).
"""
from __future__ import annotations

import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from orbi import config as config_domain
from orbi import pilot_slots, scheduler
from orbi.slot_display import held_slot_lines


def installed_unit_configs(
    installed_dir: Path | None = None,
    sched: scheduler.Scheduler | None = None,
) -> tuple[tuple[Path, str], ...]:
    """Return the ORBI_CONFIG values declared by installed units.

    This is deliberately a filesystem read: resolving a missing default must
    not invoke a scheduler command or mutate the user's installation. The
    optional ``sched`` is a test seam; production callers let it default to
    the detected scheduler.
    """
    sched = sched or scheduler.detect()
    installed_dir = installed_dir or sched.installed_unit_dir()
    if not installed_dir.is_dir():
        return ()
    found: dict[Path, list[str]] = {}
    for unit in sorted(installed_dir.iterdir(), key=lambda path: path.name):
        # Only inspect files belonging to Orbi's scheduler namespace.  User
        # unit directories commonly contain unrelated services; accepting an
        # arbitrary service's ORBI_CONFIG could select the wrong deployment.
        is_systemd_unit = (
            unit.name.startswith("orbi")
            and unit.name.endswith((".service", ".timer"))
        )
        is_launchd_unit = (
            unit.name.startswith("org.orbi.") and unit.name.endswith(".plist")
        )
        if not unit.is_file() or not (is_systemd_unit or is_launchd_unit):
            continue
        config = sched.unit_config(unit)
        if config is not None:
            found.setdefault(config, []).append(unit.name)
    return tuple(
        (path, ", ".join(units))
        for path, units in sorted(found.items(), key=lambda item: str(item[0]))
    )


# The repair direction for a discovered config this comparison cannot
# read: the operator either makes it readable or drops the unit's
# ORBI_CONFIG reference (Issue #1519).
SOURCE_POOL_CONFIG_FIX = (
    "fix or remove the ORBI_CONFIG reference in the installed unit; the "
    "doctor cannot read this deployment's task pool"
)
# The one-deployment-per-pool rule: concurrency belongs to the deployment
# chosen for the pool.
SOURCE_POOL_CONFLICT_FIX = (
    "choose one deployment for that pool and use its max_concurrency "
    "for concurrency"
)
# A discovered deployment whose slot directory cannot be listed: doctor
# never reports its held slots as free and never dies on it (Issue #2689).
SOURCE_POOL_SLOTS_FIX = (
    "make <repo_dir>/.orbi/slots readable for this user; doctor cannot "
    "list this deployment's slots"
)


class _InvalidDiscovered(ValueError):
    """A discovered config key failed its shared validation rule."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class Deployment:
    config_path: Path
    source_repos: tuple[str, ...]
    repo_dir: Path
    max_concurrency: int


def _parse_field(reason: str, parse):
    try:
        return parse()
    except ValueError as exc:
        raise _InvalidDiscovered(reason, str(exc)) from exc


def _discovered_deployment(path: Path) -> Deployment:
    """Read only the inventory keys from a sibling deployment config.

    Deliberately NOT ``load_config``: no env file, provider secrets or
    provider validation are loaded, and no gh/git runs (Issues #1519,
    #2689). Each key is judged by its shared ``config.parse_*`` rule.
    """
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    base = path.resolve().parent
    return Deployment(
        config_path=path.resolve(),
        source_repos=_parse_field(
            "invalid_source_repos",
            lambda: config_domain.parse_source_repos(data.get("source_repos")),
        ),
        max_concurrency=_parse_field(
            "invalid_max_concurrency",
            lambda: config_domain.parse_max_concurrency(
                data.get("max_concurrency", 1),
            ),
        ),
        repo_dir=_parse_field(
            "invalid_repo_dir",
            lambda: config_domain.parse_repo_dir(data.get("repo_dir", "."), base),
        ),
    )


def _discovered_source_repos(path: Path) -> tuple[str, ...]:
    """The task-pool declaration of one sibling deployment (Issue #2002)."""
    return _discovered_deployment(path).source_repos


GIT_CHECKOUT_ROOT_TIMEOUT_SECONDS = 5


def git_checkout_root(cwd: Path | None = None) -> Path | None:
    """Return ``cwd``'s canonical Git working-tree root, or None.

    A local read-only Git probe; no network, GitHub or worker process.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd, capture_output=True, text=True, check=False,
            timeout=GIT_CHECKOUT_ROOT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    root = result.stdout.strip()
    if result.returncode != 0 or not root:
        return None
    return Path(root).resolve()


def select_installed_config(
    candidates: tuple[tuple[Path, str], ...], *,
    checkout_match: bool = True,
    cwd: Path | None = None,
) -> tuple[Path, str] | None:
    """Pick the one installed config a missing implicit default may use.

    One distinct existing config keeps the existing single-installed-config
    behavior. Several distinct existing configs are disambiguated only when
    ``checkout_match`` is true and exactly one config's resolved ``repo_dir``
    equals the canonical Git working-tree root. Repeated unit references and
    symlink aliases of one config are one deployment; any unreadable or invalid
    existing candidate refuses the decision so uniqueness is proven, never
    guessed.
    """
    grouped: dict[Path, list[str]] = {}
    for path, units in candidates:
        if not path.is_file():
            continue
        grouped.setdefault(path.resolve(), []).append(units)
    if not grouped:
        return None
    if len(grouped) == 1:
        path, units = next(iter(grouped.items()))
        return path, ", ".join(units)
    if not checkout_match:
        return None
    root = git_checkout_root(cwd)
    if root is None:
        return None
    matches: list[tuple[Path, str]] = []
    for path, units in grouped.items():
        try:
            deployment = _discovered_deployment(path)
        except (OSError, ValueError):
            return None
        if deployment.repo_dir == root:
            matches.append((path, ", ".join(units)))
    if len(matches) != 1:
        return None
    return matches[0]


def _deployment_lines(
    deployments: list[Deployment], this_config: Path,
) -> tuple[list[Path], list[str]]:
    """Return ``(unlistable configs, listing lines)``.

    A slot directory that cannot be listed is never reported as
    ``held=0``: its configs come back unlistable so the caller reports
    them as ``INCOMPLETE`` instead of hiding a held slot behind an error.
    """
    groups: dict[Path, list[Deployment]] = {}
    for deployment in deployments:
        key = pilot_slots.slot_dir_for(deployment.repo_dir).resolve()
        groups.setdefault(key, []).append(deployment)
    group_info = {}
    unlistable: list[Path] = []
    for key, members in groups.items():
        capacity = max(d.max_concurrency for d in members)
        try:
            slots = pilot_slots.slot_states(key, capacity)
        except OSError:
            unlistable.extend(d.config_path for d in members)
            continue
        group_info[key] = (
            members[0],
            len(members) > 1,
            len({d.max_concurrency for d in members}) > 1,
            sum(1 for slot in slots if slot.held),
            held_slot_lines(slots),
        )
    lines: list[str] = []
    for deployment in deployments:
        key = pilot_slots.slot_dir_for(deployment.repo_dir).resolve()
        if key not in group_info:
            continue
        first, shared, conflict, held, details = group_info[key]
        fields = [
            str(deployment.config_path),
            f"repos={','.join(deployment.source_repos)}",
            f"capacity={deployment.max_concurrency}",
            f"held={held}",
        ]
        if deployment.config_path == this_config:
            fields.append("(this)")
        if shared and deployment.config_path != first.config_path:
            fields.append(f"slots=shared with {first.config_path}")
        if conflict:
            fields.append("capacity_conflict")
        lines.append("  " + " ".join(fields))
        if deployment.config_path == first.config_path:
            lines.extend(f"    {line}" for line in details)
    return unlistable, lines
