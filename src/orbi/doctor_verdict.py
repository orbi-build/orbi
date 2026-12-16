"""The `orbi doctor` verdict line and exit code (Issue #2688).

Derived from the report lines the doctor already produced — one verdict
line naming every confirmed failed check (the table order, each once)
separately from checks doctor could not verify. The exit code separates
healthy (0), needs attention (3) and doctor did not complete (1, or
argparse's usage error 2).
"""
from __future__ import annotations

import re

ATTENTION_EXIT_CODE = 3
_TIMER_LINE = re.compile(r"^(\S+): (\S*) (enabled|disabled)$")
_UNMANAGED = re.compile(r"^unmanaged_units: [1-9]\d*$")


def _any_startswith(lines: list[str], prefix: str) -> bool:
    return any(line.startswith(prefix) for line in lines)


def _timer_failed(lines: list[str]) -> bool:
    for line in lines:
        match = _TIMER_LINE.match(line)
        if match is None:
            continue
        unit, state, enabled = match.groups()
        if enabled == "disabled":
            return True
        # On systemd a Runner timer must be active (a waiting timer is
        # ``active``); any other ActiveState word (inactive, failed, ...)
        # is a timer that is not running its schedule. A launchd label
        # is the job itself and is inactive between runs, so only the
        # enabled state counts there.
        if unit.endswith(".timer") and state != "active":
            return True
    return False


def _before_journal(lines: list[str]) -> list[str]:
    if "journal:" in lines:
        return lines[:lines.index("journal:")]
    return lines


def _failed_names(lines: list[str]) -> list[str]:
    lines = _before_journal(lines)
    stripped = [line.strip() for line in lines]
    failed: list[str] = []
    if _any_startswith(lines, "engine_source: FAILED"):
        failed.append("engine_source")
    if _any_startswith(lines, "deploy_home: DRIFT"):
        failed.append("deploy_home")
    if _any_startswith(lines, "transport: FAILED"):
        failed.append("transport")
    if _any_startswith(lines, "unit_drift: DRIFT"):
        failed.append("unit_drift")
    if any(_UNMANAGED.match(line) for line in lines):
        failed.append("unmanaged_units")
    if (
        _any_startswith(lines, "source_pool: FAILED")
        or _any_startswith(lines, "source_pool: INCOMPLETE")
    ):
        failed.append("source_pool")
    if _any_startswith(lines, "model_provider: NOT CONFIGURED"):
        failed.append("model_provider")
    if _any_startswith(lines, "cli_source: DRIFT"):
        failed.append("cli_source")
    if _any_startswith(stripped, "merge_gate: FAILED"):
        failed.append("merge_gate")
    if _timer_failed(lines):
        failed.append("timer")
    return failed


def _unknown_names(lines: list[str]) -> list[str]:
    lines = _before_journal(lines)
    stripped = [line.strip() for line in lines]
    if _any_startswith(stripped, "merge_gate: UNKNOWN"):
        return ["merge_gate"]
    return []


def verdict_line(lines: list[str]) -> str:
    """The report's final verdict line."""
    failed = _failed_names(lines)
    unknown = _unknown_names(lines)
    verdict = (
        f"doctor=attention failed={','.join(failed)}"
        if failed else "doctor=ok"
    )
    if unknown:
        verdict += f" unknown={','.join(unknown)}"
    return verdict


def doctor_exit_code(report: str) -> int:
    """0 for healthy/unknown-only, 3 when the verdict needs attention."""
    if report.splitlines()[-1].startswith("doctor=attention"):
        return ATTENTION_EXIT_CODE
    return 0
