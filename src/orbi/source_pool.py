"""Read-only task-pool overlap diagnosis across installed deployments.

Issue #1519: a Runner has no cross-deployment lock, so two differently
named Orbi deployments that serve the same GitHub repository would
compete for the same Issues. ``orbi doctor`` diagnoses that topology from
the Orbi units already installed for the current user, without loading
another deployment's env/provider secrets and without mutating anything.

Issue #2689 extends the same read to list every installed deployment's
repositories, capacity and locally held slots. The TOML/slot helpers live
in ``deployment_inventory``; discovery and the public entry point stay here.
"""
from __future__ import annotations

import tomllib
from pathlib import Path

from orbi import config as config_domain
from orbi import scheduler
from orbi.deployment_inventory import (
    SOURCE_POOL_CONFIG_FIX,
    SOURCE_POOL_CONFLICT_FIX,
    SOURCE_POOL_SLOTS_FIX,
    Deployment,
    _discovered_deployment,
    _discovered_source_repos,
    _deployment_lines,
    installed_unit_configs,
)


def source_pool_lines(
    config: config_domain.RunnerConfig,
    installed_dir: Path | None = None,
    sched: scheduler.Scheduler | None = None,
) -> list[str]:
    """Read-only overlap diagnosis and deployment inventory for doctor.

    Config paths are canonicalized so repeated service/timer instances,
    symlink aliases and the current config count as ONE deployment.
    Deterministic output: FAILED overlap lines and INCOMPLETE lines first
    (sorted by config path), then every readable deployment with
    repositories, capacity and locally held slots; or the healthy line
    followed by that listing. A deployment whose slot directory cannot be
    listed is ``INCOMPLETE reason=unreadable_slots`` and is not listed.
    """
    this_config = Path(config.config_path).resolve()
    current = Deployment(
        config_path=this_config,
        source_repos=tuple(config.source_repos),
        repo_dir=Path(config.repo_dir).resolve(),
        max_concurrency=config.max_concurrency,
    )
    discovered: dict[Path, None] = {}
    for path, _units in installed_unit_configs(installed_dir, sched):
        canonical = Path(path).resolve()
        if canonical != this_config:
            discovered[canonical] = None
    others = sorted(discovered, key=str)
    this_repos: dict[str, str] = {}
    for repo in config.source_repos:
        this_repos.setdefault(repo.lower(), repo)
    conflicts: list[str] = []
    incomplete: list[str] = []
    deployments = [current]
    for other in others:
        try:
            deployment = _discovered_deployment(other)
        except FileNotFoundError:
            reason = "missing"
        except tomllib.TOMLDecodeError:
            reason = "malformed"
        except OSError:
            reason = "unreadable"
        except ValueError as exc:
            reason = getattr(exc, "reason", "invalid_source_repos")
        else:
            deployments.append(deployment)
            seen: set[str] = set()
            for other_repo in deployment.source_repos:
                key = other_repo.lower()
                if key in seen:
                    continue
                seen.add(key)
                this_repo = this_repos.get(key)
                if this_repo is not None:
                    conflicts.append(
                        f"source_pool: FAILED repo={this_repo} "
                        f"this_config={this_config} "
                        f"other_config={deployment.config_path} "
                        f"fix={SOURCE_POOL_CONFLICT_FIX}"
                    )
            continue
        incomplete.append(
            f"source_pool: INCOMPLETE config={other} reason={reason} "
            f"fix={SOURCE_POOL_CONFIG_FIX}"
        )
    deployments.sort(key=lambda item: str(item.config_path))
    unlistable, listing = _deployment_lines(deployments, this_config)
    for config_path in unlistable:
        incomplete.append(
            f"source_pool: INCOMPLETE config={config_path} "
            f"reason=unreadable_slots fix={SOURCE_POOL_SLOTS_FIX}"
        )
    incomplete.sort()
    if conflicts or incomplete:
        return [*conflicts, *incomplete, *listing]
    return [
        f"source_pool: healthy deployments={len(deployments)}",
        *listing,
    ]
