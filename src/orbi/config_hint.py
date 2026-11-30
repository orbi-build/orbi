"""The config diagnostics `orbi` and the Runner print (Issues #2190/#2403).

`cli.py` owns config path resolution and loading; this module owns the text
of the config diagnostics, shared by every caller so one host condition has
exactly one message (Issue #2403): the `config_not_found` line, and the
installed-unit repair hint an INVALID config carries — which config files
the Orbi units installed for this user reference, and how a read-only
command is pointed at one of them. It is deliberately pure text — the scan
is `source_pool.installed_unit_configs` — and selecting a deployment stays
the user's decision (Issue #1001): an invalid local config names the
candidates next to itself, it is never replaced by one of them.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from orbi.source_pool import installed_unit_configs


def missing_config_message(
    path: Path, candidates: tuple[tuple[Path, str], ...],
) -> str:
    """The one `config_not_found` line `orbi` and the Runner both print.

    Issue #2403: the Runner kept its own copy without the installed-unit
    candidates, so a direct `python -m orbi.runner` start showed a shorter
    hint than the CLI.
    """
    return (
        f"config_not_found path={path.resolve()}; "
        "reason=no Orbi config at this path "
        "(the default is `orbi.toml` in the current directory); "
        "fix=run from the deployment directory, or point at the config: "
        "`ORBI_CONFIG=~/orbi-deploy/<dir>/orbi.toml orbi <command>` "
        "(`--config <path>` also works, after the subcommand). "
        "The source checkout is not a deployment directory and has no "
        f"orbi.toml.{candidate_lines(candidates)}"
    )


def candidate_lines(candidates: tuple[tuple[Path, str], ...]) -> str:
    """The `candidate=<path> units=<units>` tail a config hint carries."""
    return "".join(
        f"; candidate={candidate} units={units}"
        for candidate, units in candidates
    )


def config_selected_explicitly(argv: list[str] | None) -> bool:
    """The caller already chose a config: the `--config` flag or the variable."""
    values = sys.argv[1:] if argv is None else argv
    flagged = any(
        value == "--config" or value.startswith("--config=")
        for value in values
    )
    return flagged or "ORBI_CONFIG" in os.environ


def invalid_config_candidates(
    args, argv: list[str] | None, read_only: bool,
) -> tuple[tuple[Path, str], ...]:
    """The installed-unit configs an INVALID implicit config names.

    Only a read-only command that picked up an implicit `./orbi.toml` names
    them: an explicit `--config` / `ORBI_CONFIG` already made that choice,
    and a mutating command never resolves another deployment. `read_only`
    is the caller's `args.command in READ_ONLY_COMMANDS` decision, kept at
    the CLI so this module stays importable by the Runner (Issue #2403).
    """
    if config_selected_explicitly(argv) or not read_only:
        return ()
    return installed_unit_configs(getattr(args, "installed_dir", None))


def invalid_config_message(args, argv: list[str] | None, detail: str,
                           read_only: bool) -> str:
    """The `config_invalid` line, plus the unit hint when one is installed.

    Without an installed candidate the line is exactly the diagnosis a
    build before Issue #2190 printed.
    """
    candidates = invalid_config_candidates(args, argv, read_only)
    if not candidates:
        return f"config_invalid {detail}"
    return (
        f"config_invalid {detail}; "
        "an invalid config is never replaced by another deployment; "
        "fix=select the installed deployment config explicitly: "
        "`--config <path>` (after the subcommand) or "
        "`ORBI_CONFIG=<path> orbi <command>`"
        f"{candidate_lines(candidates)}"
    )
