"""Runner self-health check.

The two 2026-09-04 incidents (#246: three identical delivery failures on one
Issue, #262: the service crash loop) were both found by humans reading the
journal in real time. This module gives the Runner a lightweight self-check
at every tick start (a pure bypass — a check failure never fails a delivery):

- crash loop: the unit crashed >= CRASH_THRESHOLD times within the last
  CRASH_WINDOW_MINUTES (counted from the systemd journal);
- repeated same-fingerprint run failures: the same Issue failed >=
  REPEAT_FAILURE_THRESHOLD consecutive runs with a highly similar fingerprint
  (exception class + first line, volatile tokens stripped; exact match, so
  ordinary multi-round review/fix cycles never match);
- stale pickup: the last successful pickup is older than
  STALE_PICKUP_SECONDS while the claim scan would pick a ticket now (system
  stuck). A queue with nothing claimable — every ticket blocked by an open
  Issue, an Epic, or outside the active Milestone — is idle, not a failure:
  no alarm (Issue #2663).

Actions are tiered: a `health_degraded` journal line on every degraded tick,
a comment on the affected Issue for repeated failures, and one deduplicated
bug Issue for crash loops and stale pickups (`ai-ready` attached only for
bug-kind crash loops, the #106 body-marker mechanism).

State lives in ONE JSON file in the existing state dir
(`repo_dir/.orbi/health.json`) — no daemon, no database, no new dependency.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

from orbi import claim, delivery_labels
from orbi import language
# The conservative failure fingerprint moved to its own leaf (Issue #2663):
# the health check reads the claim domain now, and `orbi.failure_report`
# needs the fingerprint without importing the health checks. Re-exported
# here for the existing `runner_health.failure_fingerprint` callers.
from orbi.failure_fingerprint import failure_fingerprint  # noqa: F401
from orbi.comment_write import comment_issue
from orbi.github import create_issue
from orbi.health_state import (
    STATE_FILENAME, acquire_health_lock as _acquire_health_lock,
    fresh_state, health_state_path, load_health_state, lock_path as _lock_path,
    save_health_state,
)
from orbi.effective_config import resolve_repo_context
from orbi.repo_config import merged_repo_language
from orbi import scheduler
from orbi.journal import RunIdFilter, event
from orbi.progress import run_marker

if TYPE_CHECKING:
    # Annotation-only: `orbi.runner` imports this module at runtime.
    from orbi.config import RunnerConfig

LOGGER = logging.getLogger("orbi.health")

LOGGER.addFilter(RunIdFilter())

CRASH_WINDOW_MINUTES = 60
CRASH_THRESHOLD = 3
REPEAT_FAILURE_THRESHOLD = 3
STALE_PICKUP_SECONDS = 24 * 60 * 60
RECENT_RUNS_KEEP = 50
GH_TIMEOUT_SECONDS = 60
HEALTH_MARKER_PREFIX = "orbi-health-fingerprint:"

# Two real systemd crash line shapes (verified against the live journal):
#   systemd[1015]: orbi@1.service: Main process exited, code=exited, status=1/FAILURE
#   systemd[1015]: orbi@1.service: Failed with result 'exit-code'.
# A single crash usually emits BOTH — the exit line and the result line
# land on the same or an adjacent second — and an ExecStartPre failure
# (dirty checkout, broken CLI install, SSH transport down: the Runner
# never starts at all) emits ONLY the result line. Both shapes must count,
# and the pair must count ONCE (a raw line count would halve the crash
# threshold — that dedupe lives in count_crashes, keyed on unit+clock).
# Exclusions are by STATUS, never by code class:
# - status=0/SUCCESS is the healthy timer-tick exit (a timer-driven
#   Type=simple service exits cleanly every run — counting those would
#   fire the crash_loop alert on every healthy deployment);
# - status=15/TERM is a systemd/human stop (`orbi install-units` never
#   stops a running Runner, so a TERM is an external action);
# everything else counts, including code=killed status=9/KILL: the OOM
# killer and TimeoutStopSec land there, and an OOM crash loop must alert.
# The `.service:` prefix requirement keeps the count conservative: the
# Runner's own journal lines can echo the words "Main process exited" when
# logging a command, and those must never count as a crash.
CRASH_EXIT_RE = re.compile(
    r"\.service: Main process exited, code=(?:dumped|killed|exited), "
    r"status=(?!0/|15/TERM)\d+/"
)
CRASH_FAIL_RESULT_RE = re.compile(r"\.service: Failed with result")

# journalctl --user default ("short") line clock: "Sep 04 11:41:02 …" —
# monotonic within the bounded window EXCEPT at month boundaries (the
# naive (month*31+day) encoding jumps a day or three when a 30/28-day
# month ends), so a paired result line straddling e.g. Sep 30 -> Oct 1
# can be counted as a fresh crash; the direction is over-counting, never
# a missed crash. Within a month it tells the paired result line of the
# same crash (same or adjacent second) from a fresh crash.
_JOURNAL_CLOCK_RE = re.compile(
    r"^(?P<mon>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+"
    r"(?P<day>\d{1,2})\s+(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2})\b"
)
_UNIT_ON_LINE_RE = re.compile(r"(?P<unit>[\w.-]+@\d+\.service): ")
_MONTH_INDEX = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}
# One crash emits its exit line and its result line at most this far apart
# (same second in practice; +1s covers a second-boundary straddle).
CRASH_PAIR_WINDOW_SECONDS = 1


def _line_clock_seconds(line: str) -> int | None:
    """Monotonic-ish seconds for a journalctl short-format line (None when
    the clock cannot be parsed — the caller then counts conservatively)."""
    m = _JOURNAL_CLOCK_RE.match(line)
    if not m:
        return None
    return (
        (_MONTH_INDEX[m.group("mon")] * 31 + int(m.group("day"))) * 86400
        + int(m.group("h")) * 3600 + int(m.group("m")) * 60
        + int(m.group("s"))
    )

# Fail-fast validation errors a HUMAN must fix in the config:
# there is nothing for any agent to implement until a human edits the
# config. These are the exact messages the Runner raises at config load
# (`_pi_provider_api_key_finding`, `load_config`) and the milestone errors
# `advance_active_milestone_on_idle` raises for a misconfigured
# `active_milestone`; a crash loop whose journal carries one
# of them is a deployment-config problem, not an orbi bug.
CONFIG_CAUSE_RE = re.compile(
    r"API key for provider"
    r"|must be a non-empty"
    r"|must be a boolean"
    r"|must be a positive integer"
    r"|is not defined for provider"
    r"|active_milestone_missing"
    r"|ambiguous exact-title match",
)


def record_run_attempt(
    state_path: Path, *, repo: str, issue: int, run_id: str,
    outcome: str, fingerprint: str,
) -> None:
    """Append one run attempt to the bounded health history.

    The load..save span is a cross-instance RMW — the
    blocking lock serializes it (the critical section is pure file
    work, milliseconds).
    """
    lock_fd = _acquire_health_lock(state_path, blocking=True)
    try:
        state = load_health_state(state_path)
        if outcome != "failed":
            # A non-failure outcome breaks the repeated-failure streak. The
            # issue's alert history must turn a fresh page with it: a later
            # NEW streak on the same issue alerts again instead of staying
            # silent forever behind the key recorded for the old streak.
            prefix = f"{repo}#{issue}:"
            state["alerted"] = [
                key for key in state["alerted"]
                if not key.startswith(prefix)
            ]
        state["runs"].append({
            "repo": repo, "issue": issue, "run_id": run_id,
            "outcome": outcome, "fingerprint": fingerprint,
            "ts": time.time(),
        })
        state["runs"] = state["runs"][-RECENT_RUNS_KEEP:]
        save_health_state(state_path, state)
    finally:
        os.close(lock_fd)


def record_pickup(repo_dir: Path) -> None:
    """Record a successful ticket pickup (resets the stale-pickup clock).

    Locked like :func:`record_run_attempt`: an unlocked RMW here is the
    false `stale_pickup` mechanism (one instance's check saves an old
    pickup timestamp over another's fresh one).
    """
    path = health_state_path(repo_dir)
    lock_fd = _acquire_health_lock(path, blocking=True)
    try:
        state = load_health_state(path)
        state["last_pickup_ts"] = time.time()
        save_health_state(path, state)
    finally:
        os.close(lock_fd)


def tick_pickup_recorded(kind: str) -> bool:
    """Whether a `process_issue` result kind means this tick claimed a ticket.

    A yield, a failed or unreadable claim, or a ticket the clarify gate
    stopped without claiming leaves the Issue eligible; the stale-pickup
    check must still see it. A delivered or dispatched ticket resets the
    pickup clock.
    """
    return kind not in (
        "failed", "claim-yielded", "claim-read-failed", "rate-limited",
        "needs-detail",
    )


def run_tick_health_check(config: RunnerConfig, *, picked_up: bool,
                          run_command) -> None:
    """Record a successful pickup, then run the tick's self-health check.

    Runs once per tick after the claim decision (Issue #2726), so a stale
    pickup is judged after the same tick's claim. Pure bypass: every
    failure logs and never fails the delivery.
    """
    if picked_up:
        try:
            record_pickup(config.repo_dir)
        except Exception:
            LOGGER.exception("health_pickup_record_failed")
    try:
        run_health_check(config, run_command=run_command)
    except Exception:
        LOGGER.exception("health_check_failed")


def crash_journal_lines(
    run_command, since_minutes: int = CRASH_WINDOW_MINUTES,
    unit_name: str | None = None, *, max_concurrency: int,
    repo_dir: Path | None = None,
) -> list[str]:
    """Return the Runner output lines for every service instance in the
    window.

    Delegates to the scheduler layer (Issue #849): systemd queries the
    journal per service instance of THIS deployment through the configured
    `max_concurrency` (#827: the instance set follows the capacity, and a
    `unit_name` deployment installs `orbi-<name>@N.service`, so the query
    follows the same naming). On launchd the lines are the tails of the
    per-instance log files. They are the raw scene the alert needs.
    NOTE: the crash line patterns below are systemd journal shapes, so
    on macOS the crash-loop check stays inert by design.
    """
    sched = scheduler.detect()
    return sched.journal_lines(
        run_command, repo_dir, unit_name,
        max_concurrency=max_concurrency, since_minutes=since_minutes,
    )


def count_crashes(
    run_command, since_minutes: int = CRASH_WINDOW_MINUTES,
    unit_name: str | None = None, *, max_concurrency: int,
    repo_dir: Path | None = None,
) -> int:
    """Count crash EVENTS in the window from the systemd journal.

    Scans every service instance @1..max_concurrency of THIS deployment
    (Issue #827). Both crash shapes count (an abnormal main-process exit,
    and a "Failed with result" line — the only shape an ExecStartPre
    failure leaves). One crash usually emits both lines on the same or an
    adjacent second: per unit, a matched line within
    CRASH_PAIR_WINDOW_SECONDS of the previous matched line is the pair
    half of that crash, not a new event. A matched line whose clock or
    unit cannot be parsed counts as-is (conservative: never miss a real
    crash to dedupe).
    """
    last_matched: dict[str, int] = {}
    events = 0
    for line in crash_journal_lines(
        run_command, since_minutes, unit_name=unit_name,
        max_concurrency=max_concurrency, repo_dir=repo_dir,
    ):
        if not (CRASH_EXIT_RE.search(line) or CRASH_FAIL_RESULT_RE.search(line)):
            continue
        unit_m = _UNIT_ON_LINE_RE.search(line)
        clock = _line_clock_seconds(line)
        if unit_m is None or clock is None:
            events += 1
            continue
        unit = unit_m.group("unit")
        prev = last_matched.get(unit)
        last_matched[unit] = clock
        if prev is not None and clock - prev <= CRASH_PAIR_WINDOW_SECONDS:
            continue
        events += 1
    return events


def classify_crash(journal_lines: list[str]) -> tuple[str, str]:
    """Classify a crash loop as deployment-config or orbi-bug.

    Returns ``(kind, reason_line)``. ``kind`` is ``"config"`` when the
    journal carries a fail-fast validation error (CONFIG_CAUSE_RE) — a human
    must edit the config, no agent can fix it; otherwise ``"bug"`` (an
    orbi-internal defect orbi's own agent can fix). ``reason_line`` is the
    most recent journal line that names the cause (empty when unknown), so
    the receiving agent has the scene.
    """
    for line in reversed(journal_lines):
        if CONFIG_CAUSE_RE.search(line):
            return "config", line
    for line in reversed(journal_lines):
        if "ERROR" in line.upper() or "Traceback" in line:
            return "bug", line
    return "bug", ""


def crash_reason_fingerprint(reason_line: str) -> str:
    """Return the stable 16-hex fingerprint of one crash reason line.

    A per-crash identity for the alert body: the same fail-fast
    reason always fingerprints identically, so a recurring loop is
    recognizable at a glance. Empty reason -> empty fingerprint.
    """
    if not reason_line:
        return ""
    return hashlib.sha256(reason_line.encode("utf-8")).hexdigest()[:16]


def orbi_repo_from_origin_url(url: str) -> str | None:
    """Derive ``owner/repo`` from a git origin URL.

    Handles the two forms `git remote get-url origin` returns for the orbi
    checkout: SSH (``git@github.com:owner/repo.git``) and HTTPS
    (``https://github.com/owner/repo[.git]``). Anything else -> None
    (undeterminable; the caller logs and skips rather than guess).
    """
    url = url.strip()
    if not url:
        return None
    match = re.match(r"^[^@]+@[^:]+:(.+?)(?:\.git)?$", url)
    if match:
        return match.group(1)
    match = re.match(r"^https?://[^/]+/(.+?)(?:\.git)?/?$", url)
    if match:
        return match.group(1)
    return None


def orbi_repo_from_deploy_home(deploy_home: Path, run_command) -> str | None:
    """Derive the orbi repo from the deploy home's git origin.

    The deploy home is the orbi source checkout; its origin is
    the orbi repo the Runner-self health alerts belong in.
    A failed query or unparseable URL returns None (the caller falls back to
    the configured override or skips — never guesses a repo).
    """
    try:
        output = run_command(
            ["git", "-C", str(deploy_home), "remote", "get-url", "origin"],
            timeout=30,
        )
    except Exception:
        return None
    return orbi_repo_from_origin_url(output)


def repeated_failure_findings(state: dict) -> list[dict]:
    """Find consecutive same-fingerprint failure streaks per (repo, issue).

    Walks the history newest-first per Issue: a failed run starts or extends
    a streak only when its fingerprint matches; a different fingerprint
    restarts the streak; any non-failure outcome breaks it. A streak of >=
    REPEAT_FAILURE_THRESHOLD is one finding.
    """
    findings: list[dict] = []
    issues = sorted({
        (entry["repo"], entry["issue"])
        for entry in state["runs"]
        if isinstance(entry, dict)
    })
    for repo, issue in issues:
        fingerprint: str | None = None
        count = 0
        run_ids: list[str] = []
        for entry in reversed(state["runs"]):
            if entry.get("repo") != repo or entry.get("issue") != issue:
                continue
            if entry.get("outcome") == "failed":
                if entry.get("fingerprint") == fingerprint:
                    count += 1
                    run_ids.append(entry["run_id"])
                else:
                    fingerprint = entry.get("fingerprint")
                    count = 1
                    run_ids = [entry["run_id"]]
            else:
                break
        if count >= REPEAT_FAILURE_THRESHOLD:
            findings.append({
                "repo": repo, "issue": issue,
                "fingerprint": fingerprint, "count": count,
                "run_ids": run_ids,
            })
    return findings


def stale_pickup_finding(state: dict) -> bool:
    """True when the last successful pickup is older than the threshold."""
    pickup = state.get("last_pickup_ts")
    if not isinstance(pickup, (int, float)) or isinstance(pickup, bool):
        return False
    return time.time() - pickup > STALE_PICKUP_SECONDS


def health_marker(check: str) -> str:
    """Return the stable dedup marker for one health check type."""
    digest = hashlib.sha256(check.encode("utf-8")).hexdigest()[:16]
    return f"{HEALTH_MARKER_PREFIX}{digest}"


def create_health_issue(
    repo: str, check: str, detail: str, *, run_command, dispatchable=True,
    dispatch_label: str | None = None,
) -> str | None:
    """Create (or find) one deduplicated bug Issue for a health alarm.

    Reuses the #106 dedup: the body marker lets the search find the Issue.

    ``dispatchable``: True -> the normal bug + queue-label dispatch; False
    -> a bug-only alert no agent picks up. ``dispatch_label`` is this
    repository's resolved queue entry.
    """
    dispatch_label = delivery_labels.queue_label(dispatch_label)
    marker = health_marker(check)
    raw = run_command(
        [
            "gh", "issue", "list", "--repo", repo, "--state", "all",
            "--search", f'in:body "{marker}"', "--json", "number,url",
            "--limit", "1",
        ],
        timeout=GH_TIMEOUT_SECONDS,
    )
    try:
        existing = json.loads(raw) if raw.strip() else []
    except ValueError:
        existing = []
    if isinstance(existing, list) and existing:
        return existing[0].get("url")
    # The alert is a NEW Issue in the public English ledger (Issue #2267,
    # AGENTS.md "Language contract"): English title, heading and verdict, and
    # the verdict says who acts — Orbi or an operator.
    normal, broken = (
        f"Orbi will handle this: the normal `{dispatch_label}` → PR → "
        "review → merge flow picks it up.",
        "Operator action required: this is a deployment configuration "
        "problem — a person must repair the configuration and restart the "
        f"service. It does not enter the `{dispatch_label}` flow.",
    )
    closing = normal if dispatchable else broken
    body = "\n".join([
        "## Runner health alert",
        "",
        f"- check: `{check}`",
        f"- {marker}",
        "",
        "## Evidence",
        "",
        "```text",
        detail,
        "```",
        "",
        closing,
    ])
    create_issue(
        repo, title=f"Runner health alert: {check}", body=body,
        labels=[delivery_labels.BUG_LABEL]
        + ([dispatch_label] if dispatchable else []),
        command_runner=run_command, timeout=GH_TIMEOUT_SECONDS,
    )
    return None


def repeat_failure_comment(finding: dict, *, language_code: str) -> str:
    """Build the Issue comment for one repeated-failure finding.

    Carries the latest failing run's marker (`<!-- orbi:run=<run_id> -->`
    plus the visible `run_id=` field) per the run-correlation contract.
    """
    run_id = finding["run_ids"][0]
    return "\n".join([
        run_marker(run_id),
        language.text(
            language_code, "health.repeat_failure",
            issue=finding['issue'], count=finding['count'],
            fingerprint=finding['fingerprint'], run_id=run_id,
        ),
        "",
        f"run_id={run_id}",
    ])


def queue_label(config: RunnerConfig, repo: str) -> str:
    """The repository's RESOLVED claim label — the queue entry (Issue #2309).

    The stale-pickup alert is filed with the queue label the claim scans use,
    read through the ONE resolver (Issue #2396), never a second copy of the
    precedence. Fail-open like the claim scans: a malformed policy file falls
    back to the host value. (The queue READ itself is the claim's own ready
    decision, Issue #2663, which resolves the same label inside the scan.)
    """
    _milestone, dispatch_label, _policy = resolve_repo_context(
        config, repo, config.active_milestone,
    )
    return dispatch_label


def run_health_check(config: RunnerConfig, *, run_command) -> list[str]:
    """Run the tick-start self-health check. Returns the fired check names.

    The state read-modify-write is serialized across instances with the
    leaf health lock, acquired non-blocking with a bounded wait — the
    check is a documented pure bypass, so a lock that stays busy skips
    this tick's check with the same semantics as a check failure.

    Pure bypass: callers wrap this in try/except — a check failure logs and
    never fails the delivery. The state file is saved even when a check
    raises (the alerted-dedup set must survive partial runs).
    """
    state_path = health_state_path(config.repo_dir)
    lock_fd = _acquire_health_lock(state_path, blocking=False)
    if lock_fd is None:
        event("health_check_skipped", reason="health_lock_busy")
        return []
    try:
        return _run_health_check_locked(config, run_command=run_command)
    finally:
        os.close(lock_fd)


def _run_health_check_locked(config: RunnerConfig, *, run_command) -> list[str]:
    alerts: list[str] = []
    state_path = health_state_path(config.repo_dir)
    state = load_health_state(state_path)
    try:
        # Routing: Runner-self health alerts belong in the orbi repo, never
        # the delivery repo by default. `health_alert_repo` wins, otherwise
        # the orbi repo is derived from the deploy home's origin;
        # undeterminable -> log and skip (never guess). An explicit empty
        # string (Issue #1985) turns filing off: no lookup, while the
        # detection and its `health_degraded` event stay.
        alert_repo = config.health_alert_repo
        alerts_off = alert_repo == ""
        if alert_repo is None:
            alert_repo = orbi_repo_from_deploy_home(
                config.deploy_home, run_command,
            )
        # 1. Crash loop (#262 scene: repeated service exits, including the
        #    unit self-heal death loop — each iteration exits non-zero).
        # Watch THIS deployment's units (unit_name-aware).
        unit_name = config.unit_name
        crashes = count_crashes(
            run_command, unit_name=unit_name,
            max_concurrency=config.max_concurrency,
            repo_dir=config.deploy_home,
        )
        if crashes >= CRASH_THRESHOLD:
            journal_lines = crash_journal_lines(
                run_command, unit_name=unit_name,
                max_concurrency=config.max_concurrency,
                repo_dir=config.deploy_home,
            )
            kind, reason_line = classify_crash(journal_lines)
            event(
                "health_degraded", check="crash_loop", crashes=crashes,
                window_minutes=CRASH_WINDOW_MINUTES, kind=kind,
            )
            if alert_repo:
                detail = (
                    f"service crashed {crashes} times in the last "
                    f"{CRASH_WINDOW_MINUTES} minutes"
                )
                if reason_line:
                    detail += (
                        f"\ncrash reason (journal): {reason_line}\n"
                        f"crash reason fingerprint: "
                        f"{crash_reason_fingerprint(reason_line)}"
                    )
                create_health_issue(
                    alert_repo, "crash_loop", detail,
                    run_command=run_command,
                    dispatchable=(kind == "bug"),
                    dispatch_label=queue_label(config, alert_repo),
                )
                alerts.append("crash_loop")
            elif not alerts_off:
                event(
                    "health_alert_repo_undetermined",
                    level=logging.WARNING, check="crash_loop",
                    crashes=crashes,
                )
        # 2. Repeated same-fingerprint run failures (#246 scene).
        for finding in repeated_failure_findings(state):
            key = (
                f"{finding['repo']}#{finding['issue']}:"
                f"{finding['fingerprint']}"
            )
            if key in state["alerted"]:
                continue
            event(
                "health_degraded", check="repeated_failure",
                issue=f"{finding['repo']}#{finding['issue']}",
                count=finding["count"],
                fingerprint=finding["fingerprint"],
            )
            # The ONE comment post (Issue #2407): the shared formatting
            # (redaction and the runner fingerprint), the bounded write
            # retry and the duplicate check travel with it.
            comment_issue(
                finding["issue"], repo=finding["repo"],
                body=repeat_failure_comment(
                    finding,
                    # The repository's merged message language
                    # (Issue #1703): this tick runs before any claim
                    # merges the policy, so `language.of(config)`
                    # would silently use the host value.
                    language_code=merged_repo_language(
                        config, finding["repo"],
                    ),
                ),
                command_runner=run_command, timeout=GH_TIMEOUT_SECONDS,
            )
            # Ship-then-record: recording the dedup key before the ship
            # would let one failed call burn it, so the escalation comment
            # would never be re-sent. The `health_degraded` event stays
            # pre-ship: a retry repeats it, preserving the scene.
            state["alerted"].append(key)
            alerts.append(f"repeated_failure:{finding['repo']}#{finding['issue']}")
        # 3. Stale pickup: system stuck vs nothing claimable.
        if stale_pickup_finding(state):
            # The queue read IS the claim's ready decision (Issue #2663): the
            # same one function `orbi status` reads (Issue #1773), so the two
            # readers cannot disagree about a ticket. Its own guards answer
            # "nothing claimable" for a queue of blocked tickets, of Epics, or
            # of Issues outside the active Milestone. The observer entry keeps
            # the claim's `picked` line out of the journal (this check claims
            # nothing), and a failed read fails open — the claim's own ERROR
            # line names it — instead of alarming.
            ready = claim.observe_ready_issue(
                config.source_repos[0], config.active_milestone, config,
                timeout=GH_TIMEOUT_SECONDS,
            )
            since_pickup = int(time.time() - state["last_pickup_ts"])
            if ready is None:
                event(
                    "health_check_queue_empty",
                    since_pickup_seconds=since_pickup,
                )
            else:
                event(
                    "health_degraded", check="stale_pickup",
                    ready_issue=ready.get("number"),
                    since_pickup_seconds=since_pickup,
                )
                if alert_repo:
                    create_health_issue(
                        alert_repo, "stale_pickup",
                        (
                            f"no ticket pickup for {since_pickup} "
                            "seconds while the queue is non-empty"
                        ),
                        run_command=run_command,
                        dispatch_label=queue_label(config, alert_repo),
                    )
                    alerts.append("stale_pickup")
                elif not alerts_off:
                    event(
                        "health_alert_repo_undetermined",
                        level=logging.WARNING, check="stale_pickup",
                    )
    finally:
        save_health_state(state_path, state)
    return alerts
