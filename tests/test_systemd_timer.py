"""Regression tests for the systemd scheduling files (Issues #21, #33,
#51, #149).

The scheduler runs 24 hours a day: the idle polling interval is 5 minutes
across the full day (00:00, 00:05, ..., 23:55). The timer must not add a
task duration limit, must not queue catch-up ticks, and the README must
document the same schedule as the unit files.

Issue #149: the units are TEMPLATES (`orbi@.service` /
`orbi@.timer`) and the deployment enables two timer instances
(`orbi@1.timer`, `orbi@2.timer`), each triggering its own
service instance, so two independent Runner instances can run
concurrently. The service `ExecStartPre` wraps the fetch +
fast-forward in a short-lived `flock` so two instances starting in the
same tick never write the main worktree concurrently.
"""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from orbi import systemd_deploy
import orbi.journal as journal

REPO_ROOT = Path(__file__).resolve().parent.parent
# The `systemd-analyze` binary the insights template checks need (None on
# a host without systemd): the skip is decided once, so those tests carry
# no uncovered `pytest.skip` line of their own (Issue #2609).
SYSTEMD_ANALYZE = shutil.which("systemd-analyze")
TIMER_FILE = REPO_ROOT / "systemd" / "orbi@.timer"
SERVICE_FILE = REPO_ROOT / "systemd" / "orbi@.service"
README_FILE = REPO_ROOT / "README.md"
AGENTS_FILE = REPO_ROOT / "AGENTS.md"


def parse_unit(path: Path) -> dict[str, dict[str, list[str]]]:
    """Parse a systemd unit file into section -> key -> [values]."""
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] | None = None
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
            continue
        key, separator, value = line.partition("=")
        if not separator or current is None:
            raise ValueError(f"unparseable unit line: {raw_line!r}")
        current.setdefault(key.strip(), []).append(value.strip())
    return sections


def test_timer_polls_ready_issues_every_5_minutes_all_day():
    timer = parse_unit(TIMER_FILE)
    on_calendar = timer["Timer"]["OnCalendar"]
    # Triggers: 00:00, 00:05, ..., 23:55 — every tick across the full day.
    assert on_calendar == ["*-*-* *:00/5"]
    # Semantic guard: the hour field must be open (no night-window range such
    # as 01..06) and the minute field must step by 5 minutes.
    date_part, time_part = on_calendar[0].split(" ")
    assert date_part == "*-*-*"
    hour_field, minute_field = time_part.split(":")
    assert hour_field == "*"
    assert minute_field == "00/5"


def test_timer_calendar_expression_parses_with_systemd_analyze():
    # Acceptance: the systemd calendar must be parseable by systemd-analyze.
    analyze = shutil.which("systemd-analyze")
    if analyze is None:
        pytest.skip("systemd-analyze not available on this machine")
    on_calendar = parse_unit(TIMER_FILE)["Timer"]["OnCalendar"][0]
    result = subprocess.run(
        [analyze, "calendar", on_calendar],
        capture_output=True, text=True, check=True,
    )
    assert "Normalized form" in result.stdout


def test_timer_calendar_test_skips_without_systemd_analyze(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(pytest.skip.Exception):
        test_timer_calendar_expression_parses_with_systemd_analyze()


def test_timer_does_not_queue_catch_up_ticks_or_second_service():
    timer = parse_unit(TIMER_FILE)
    # While one service instance is active systemd does not start a
    # second instance of the SAME unit; Persistent=false additionally
    # means a missed tick is dropped instead of queued for a second
    # task.
    assert timer["Timer"]["Persistent"] == ["false"]
    assert timer["Timer"]["AccuracySec"] == ["30s"]
    assert timer["Install"]["WantedBy"] == ["timers.target"]


def test_timer_template_triggers_its_own_service_instance():
    """Issue #149: the timer template must name the service instance of
    the SAME instance argument (`%i`): `orbi@1.timer` starts
    `orbi@1.service`, `orbi@2.timer` starts
    `orbi@2.service` — two independent Runner instances, no
    dispatcher."""
    timer = parse_unit(TIMER_FILE)
    assert timer["Timer"]["Unit"] == ["orbi@%i.service"]


def test_timer_spreads_instances_with_a_fixed_random_delay():
    """Issue #1377: systemd spreads the instances natively.
    ``RandomizedDelaySec`` shifts each trigger; ``FixedRandomDelay=true``
    derives the delay from the machine id, user and timer name
    (man systemd.timer), so the per-instance offset is stable — no
    stagger drop-in files, nothing to drift or self-heal."""
    timer = parse_unit(TIMER_FILE)
    assert timer["Timer"]["RandomizedDelaySec"] == ["240"]
    assert timer["Timer"]["FixedRandomDelay"] == ["true"]


def test_service_keeps_running_task_without_duration_limit():
    service = parse_unit(SERVICE_FILE)
    section = service["Service"]
    assert section["Type"] == ["simple"]
    # Deployment adapter only (systemd startup kill limit), not a task timeout.
    assert section["TimeoutStartSec"] == ["infinity"]
    assert "RuntimeMaxSec" not in section
    assert "TimeoutStopSec" not in section
    # Issue #140: the service starts the installed `orbi` CLI
    # (the uv-tool console script, explicit deployable absolute entry),
    # not a hand-written Python file entry.
    assert section["ExecStart"] == ["%h/.local/bin/orbi"]


def test_service_loads_optional_provider_env_file():
    """Issue #172: the systemd-launched Runner must be able to obtain
    the provider API keys referenced by the provider file. The service
    loads the user-local env file from the gitignored state dir
    (`.orbi/env`, next to `base-sync.lock`) with the `-` optional
    prefix: a deployment without provider files starts unchanged, and
    the key itself lives only in that local file — never in the
    template, the repo, or the journal."""
    service = parse_unit(SERVICE_FILE)
    section = service["Service"]
    assert section["EnvironmentFile"] == [
        "-{{ORBI_REPO_DIR}}/.orbi/env"
    ]


def test_service_preflight_probes_and_reinstalls_the_cli():
    """Issue #248: the FIRST preflight step self-heals the editable CLI
    install outside Python (probe `orbi --version`; on failure the exact
    editable force-reinstall). It runs before the engine-source sync so
    the sync subcommand always has a working CLI."""
    service = parse_unit(SERVICE_FILE)
    pre = service["Service"]["ExecStartPre"]
    assert len(pre) == 2
    first = pre[0]
    assert first.startswith("/usr/bin/timeout 300s /usr/bin/flock ")
    assert "/.orbi/base-sync.lock" in first
    assert "orbi --version" in first
    assert "uv tool install --force --reinstall --editable" in first


def test_service_syncs_the_engine_source_channel_before_the_runner_starts():
    """Issue #52/#535: the SECOND preflight step syncs the deployment
    checkout to the configured engine source channel BEFORE the Runner
    starts (`orbi sync-engine-source`, outside the Runner process). The
    channel comes from `engine_source_track` in the deploy home's
    orbi.toml — absent/main keeps the pre-#535 origin/main fast-forward.
    A dirty checkout, a failed fetch, a missing tag/SHA or an
    unverifiable state fails this command with a structured journal
    line: the service does not start (fail fast). No new refresh
    service, worker or dispatcher: only the existing Runner service and
    timer exist. The independent exporter service is not a Runner unit."""
    service = parse_unit(SERVICE_FILE)
    section = service["Service"]
    assert "ExecStartPre" in section
    second = section["ExecStartPre"][1]
    assert second.startswith("/usr/bin/timeout 90s /usr/bin/flock ")
    assert "/.orbi/base-sync.lock" in second
    assert "orbi sync-engine-source" in second
    # The preflight runs in the deployment checkout (the unit's
    # WorkingDirectory), before the Python Runner.
    assert "WorkingDirectory" in section
    runner_units = sorted(
        path.name for path in (REPO_ROOT / "systemd").iterdir()
        if path.is_file() and path.name.startswith("orbi@")
    )
    assert runner_units == ["orbi@.service", "orbi@.timer"]


def test_service_preflight_steps_are_serialized_with_a_short_lived_flock():
    """Issue #149: two instances may run ExecStartPre in the same tick,
    so both preflight steps (the CLI self-heal and the engine-source
    sync) run under the SAME short-lived flock on the shared state-dir
    lock file (the Python-side sync in bootstrap_runner takes the SAME
    lock): the main worktree is never written concurrently. The
    deploy_home_dirty / engine_source_* fail-closed lines are the
    sync subcommand's contract (tests/test_engine_source.py)."""
    service = parse_unit(SERVICE_FILE)
    for pre in service["Service"]["ExecStartPre"]:
        assert pre.startswith("/usr/bin/timeout ")
        assert "/.orbi/base-sync.lock" in pre


def test_templates_and_instances_pass_systemd_analyze_verify(
    monkeypatch, tmp_path,
):
    """Issue #149 acceptance: `systemd-analyze --user verify` must pass
    for the service/timer TEMPLATES and the INSTANCES (verified against
    the real CLI on a machine with a user systemd). The templates are
    copied into a throwaway user unit dir (XDG_CONFIG_HOME) so the real
    user units are never touched."""
    analyze = shutil.which("systemd-analyze")
    if analyze is None:
        pytest.skip("systemd-analyze not available on this machine")
    unit_dir = tmp_path / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    # Issue #262: the templates carry the {{ORBI_REPO_DIR}} placeholder;
    # render them with a real checkout path (as `orbi install-units`
    # does) before verify — the raw template is machine-independent and
    # not a runnable unit.
    for name in ("orbi@.service", "orbi@.timer"):
        template = (REPO_ROOT / "systemd" / name).read_text(encoding="utf-8")
        rendered = systemd_deploy.render_unit_template(template, REPO_ROOT)
        (unit_dir / name).write_bytes(rendered.encode("utf-8"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for name in ("orbi@.service", "orbi@.timer",
                 "orbi@1.service", "orbi@1.timer",
                 "orbi@2.timer"):
        result = subprocess.run(
            [analyze, "--user", "verify", str(unit_dir / name)],
            capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, (
            f"systemd-analyze --user verify failed for {name}: "
            f"{result.stdout} {result.stderr}"
        )


def test_analyze_verify_skips_without_systemd_analyze(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(pytest.skip.Exception):
        test_templates_and_instances_pass_systemd_analyze_verify(
            monkeypatch, Path("/tmp"),
        )


DOCS_DIR = REPO_ROOT / "docs"


def docs_page(slug: str) -> str:
    path = DOCS_DIR / slug
    assert path.is_file(), f"missing docs page: {path}"
    return path.read_text(encoding="utf-8")


def test_operations_documents_code_update_at_next_runner_start():
    """Issue #52/#241: docs/operations.mdx must explain that code
    updates take effect at the next Runner start (the ExecStartPre
    fetch + ff-only merge), not while a task is running."""
    operations = docs_page("operations.mdx")
    assert "ExecStartPre" in operations
    assert "git merge --ff-only origin/main" in operations


def test_operations_documents_same_schedule_as_timer():
    """Issue #241: the docs (EN + ZH operations pages) document the same
    schedule as the unit files — the README homepage only summarizes
    it in one sentence plus the docs link."""
    timer = parse_unit(TIMER_FILE)
    on_calendar = timer["Timer"]["OnCalendar"][0]
    match = re.match(r"\*-\*-\* \*:\d+/(?P<minutes>\d+)", on_calendar)
    assert match is not None, f"unexpected OnCalendar format: {on_calendar}"
    minutes = match["minutes"]
    en = docs_page("operations.mdx")
    assert f"every {minutes} minutes" in en, (
        "English operations must document the same idle polling "
        f"interval as the timer unit (every {minutes} minutes)"
    )
    assert on_calendar in en, (
        "English operations must document the real OnCalendar expression"
    )
    zh = docs_page("zh/operations.mdx")
    assert f"每 {minutes} 分钟" in zh, (
        "Chinese operations must document the same idle polling "
        f"interval as the timer unit (每 {minutes} 分钟)"
    )


def test_parse_unit_rejects_unparseable_line(tmp_path):
    bad = tmp_path / "bad.service"
    bad.write_text("[Service]\nnot a key value\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unparseable unit line"):
        parse_unit(bad)


def test_parse_unit_rejects_key_before_any_section(tmp_path):
    bad = tmp_path / "bad.service"
    bad.write_text("Description=orphan\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unparseable unit line"):
        parse_unit(bad)


# --- deployment consistency contract (Issue #103) ---------------------------


def test_operations_documents_the_idempotent_install_command():
    """Issue #103/#241: docs/operations.mdx must document the
    idempotent install command (repo templates -> user systemd dir,
    daemon-reload, enable timer, deployed commit/hash output) and the
    guarantee that it never kills or restarts a running Runner (the
    new config takes effect at the next service start)."""
    operations = docs_page("operations.mdx")
    assert "orbi install-units" in operations
    assert "daemon-reload" in operations
    # The manual cp is no longer the documented install path.
    assert "cp systemd/orbi.service" not in operations
    # Deployed commit/hash output.
    assert "commit" in operations
    assert "sha256" in operations
    # The no-kill guarantee.
    assert "never" in operations and ("restart" in operations or "restarted" in operations)


def test_operations_documents_the_unit_drift_fail_fast():
    """Issue #103/#241: docs/operations.mdx must document the pre-start
    drift check: both units are compared against the repo templates,
    drift fails fast without claiming any Issue (no slot, no claim) and
    the self-heal re-verifies with the same hash check. The exact
    structured failure line's fields are the code contract
    (systemd_deploy.drift_lines). Issue #149: the templates are the
    INSTANTIATED units. Issue #2067: the docs state that a user's own
    non-templated units are never touched by the install."""
    operations = docs_page("operations.mdx")
    assert "unit_drift" in operations
    # Both template units are covered.
    assert "orbi@.service" in operations
    assert "orbi@.timer" in operations
    # The two enabled timer instances.
    assert "orbi@1.timer" in operations
    assert "orbi@2.timer" in operations
    # Issue #2067: the install never deletes a user's own non-templated
    # orbi.service/orbi.timer — the docs say so.
    assert "orbi.service" in operations
    assert "orbi.timer" in operations
    assert "never deleted, disabled or stopped" in operations
    # No claim while drifted.
    assert "no slot, no claim" in operations
    # The exact structured failure line's fields are the code contract.
    from orbi import scheduler, systemd_deploy
    line = scheduler.drift_lines([
        {"unit": "orbi@.timer", "repo_path": "r", "installed_path": "i",
         "repo_sha256": "a", "installed_sha256": "b", "drifted": True},
    ])[0]
    assert "repo_sha256=a" in line
    assert "installed_sha256=b" in line
    assert "fix=orbi install-units" in line


def test_operations_documents_the_doctor_command():
    """Issue #103/#241: docs/operations.mdx must document the read-only
    `doctor` report: repo commit, unit drift, timer/service active
    state, current Issue, Runner/Pi and recent journal activity."""
    operations = docs_page("operations.mdx")
    assert "orbi doctor" in operations
    assert "journal" in operations
    # doctor is read-only.
    assert "Read-only" in operations


def test_operations_documents_the_full_deployment_sequence():
    """Issue #103/#142/#241: docs/operations.mdx must show the complete
    sequence from a template change to the next Runner start: a
    template change needs NO human step after the merge -> the next
    timer trigger's ExecStartPre fast-forwards the checkout -> the
    pre-start unit_drift check self-heals (same idempotent install +
    re-verify, `unit_drift result=auto_synced`) -> the tick continues."""
    operations = docs_page("operations.mdx")
    assert "NO human step" in operations
    assert "next timer" in operations
    assert "ExecStartPre" in operations
    assert "unit_drift" in operations
    assert "unit_drift result=auto_synced" in operations


def test_agents_md_documents_the_deployment_consistency_contract():
    """Issue #103: AGENTS.md must carry the same contract: repo
    templates as single source of truth, the idempotent install that
    never kills/restarts a running Runner, the pre-start drift check
    (structured `unit_drift`, fail fast, no claim), and the read-only
    doctor."""
    text = AGENTS_FILE.read_text(encoding="utf-8")
    assert "single source of truth" in text
    assert "install-units" in text
    assert "unit_drift" in text
    assert "daemon-reload" in text
    assert "doctor" in text
    # The install never touches a running Runner.
    assert "never" in text
    assert "restart" in text
    # Drift blocks the start before any claim.
    assert "no claim" in text or "no slot" in text


def test_template_change_pins_the_self_healing_contract():
    """Issue #131/#142 regression: a `systemd/` template change is a
    deployment change. The 2026-08-27/#140 incidents: the timer
    template change (PR #130) and the service `ExecStart` change
    (#140) merged to main while the installed units stayed stale, so
    every service start failed the pre-start `unit_drift` check until
    a human ran the fix command — a per-tick drift loop.

    The contract must therefore be pinned in EVERY place it is
    documented — AGENTS.md and the EN/ZH operations pages (Issue #241
    moved the mechanism detail off the README homepage, which keeps a
    one-sentence summary plus the docs link) — so a future template
    change cannot merge and strand the deployment again: the change
    takes effect WITHOUT a human step (the pre-start drift check
    self-heals with the same idempotent install and re-verifies,
    `unit_drift result=auto_synced`), `install-units` stays the manual entry,
    and the fail-fast canary is unchanged for a drift the self-heal
    cannot resolve."""
    def template_change_contract(text: str) -> None:
        # The trigger: a change of either repo unit template
        # (templated units since Issue #149).
        assert "systemd/orbi@.timer" in text
        assert "systemd/orbi@.service" in text
        # The self-heal: the structured auto_synced line.
        assert "unit_drift result=auto_synced" in text
        # install-units stays the manual entry (setup, immediate sync).
        assert "install-units" in text
        # The drift check stays fail-fast for an unresolvable drift.
        assert "unit_drift" in text
        assert "fail fast" in text

    agents = AGENTS_FILE.read_text(encoding="utf-8")
    # AGENTS.md pins it inside the Base freshness / deployment
    # consistency contract.
    agents_section = agents.split("## Base freshness", 1)[-1]
    template_change_contract(agents_section)

    # EN/ZH operations pages carry the same contract (the i18n parity
    # contract: both languages document the same fact).
    for slug in ("operations.mdx", "zh/operations.mdx"):
        page = (REPO_ROOT / "docs" / slug).read_text(encoding="utf-8")
        template_change_contract(page)

# --- the weekly insights timer (Issue #2609) ---------------------------------

INSIGHTS_TIMER_FILE = REPO_ROOT / "systemd" / "orbi-insights@.timer"
INSIGHTS_SERVICE_FILE = REPO_ROOT / "systemd" / "orbi-insights@.service"


def test_insights_timer_runs_weekly_and_catches_up_after_boot():
    """The weekly insights run follows the existing unit model: an `@`
    template with its own service, one calendar run per week and
    Persistent=true so a run missed while the machine was off is not
    silently dropped."""
    timer = parse_unit(INSIGHTS_TIMER_FILE)
    assert timer["Timer"]["OnCalendar"] == [
        "Mon *-*-* 04:00:00",
    ]
    assert timer["Timer"]["Persistent"] == ["true"]
    assert timer["Timer"]["Unit"] == ["orbi-insights@%i.service"]
    assert timer["Install"]["WantedBy"] == ["timers.target"]


@pytest.mark.skipif(
    SYSTEMD_ANALYZE is None,
    reason="systemd-analyze not available on this machine",
)
def test_insights_timer_calendar_parses_with_systemd_analyze():
    on_calendar = parse_unit(INSIGHTS_TIMER_FILE)["Timer"]["OnCalendar"][0]
    result = subprocess.run(
        [SYSTEMD_ANALYZE, "calendar", on_calendar],
        capture_output=True, text=True, check=True, timeout=60,
    )
    assert "Normalized form" in result.stdout


def test_insights_service_runs_the_cli_without_a_kill_limit():
    """It runs `orbi insights` as a oneshot with the same config/env
    contract as the Runner service, and no startup kill limit: the run
    starts model sessions and can take longer than systemd's default."""
    service = parse_unit(INSIGHTS_SERVICE_FILE)
    section = service["Service"]
    assert section["Type"] == ["oneshot"]
    assert section["ExecStart"] == ["%h/.local/bin/orbi insights"]
    assert section["WorkingDirectory"] == ["{{ORBI_REPO_DIR}}"]
    assert section["TimeoutStartSec"] == ["infinity"]
    assert 'ORBI_CONFIG={{ORBI_REPO_DIR}}/orbi.toml' in " ".join(
        section["Environment"],
    )
    assert section["EnvironmentFile"] == ["-{{ORBI_REPO_DIR}}/.orbi/env"]


@pytest.mark.skipif(
    SYSTEMD_ANALYZE is None,
    reason="systemd-analyze not available on this machine",
)
def test_insights_templates_pass_systemd_analyze_verify(
    monkeypatch, tmp_path,
):
    unit_dir = tmp_path / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    for path in (INSIGHTS_SERVICE_FILE, INSIGHTS_TIMER_FILE):
        rendered = systemd_deploy.render_unit_template(
            path.read_text(encoding="utf-8"), REPO_ROOT,
        )
        (unit_dir / path.name).write_bytes(rendered.encode("utf-8"))
    # The timer names its service instance, so verify needs that file too.
    (unit_dir / "orbi-insights@1.service").write_bytes(
        (unit_dir / "orbi-insights@.service").read_bytes(),
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    for name in ("orbi-insights@.service", "orbi-insights@.timer"):
        result = subprocess.run(
            [SYSTEMD_ANALYZE, "--user", "verify", str(unit_dir / name)],
            capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, (
            f"systemd-analyze --user verify failed for {name}: "
            f"{result.stdout} {result.stderr}"
        )
