"""Behavioral tests for the Runner self-health check (Issue #266).

The two 2026-09-04 incidents (#246: three identical delivery failures on one
Issue, #262: the service crash loop) were both found by humans reading the
journal. These tests pin the active detection contract:

- three consecutive failed runs on one Issue with the SAME conservative
  failure fingerprint -> a structured `health_degraded` journal line and ONE
  comment on the Issue carrying the latest failing run's marker (never one
  comment per tick);
- the service unit crashing >= 3 times in the last 60 minutes -> a structured
  `health_degraded` line and ONE deduplicated bug+ai-ready Issue (the #106
  body-marker mechanism);
- a stale pickup (last successful claim > 24 h ago) with a CLAIMABLE ticket
  -> an alarm; a queue with nothing claimable (every ticket blocked by an
  open Issue, an Epic, or outside the active Milestone) is idle, not a
  failure (no alarm) — the claim's own ready decision answers the question
  (Issue #2663);
- normal multi-round review/fix cycles (different fingerprints, a successful
  run breaking the streak) never produce a finding.
"""
from orbi import config as config_domain
import base64
import fcntl
import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from subprocess import CalledProcessError

import orbi.failure_report as failure_report
from orbi import cli_status, health_state, runner
import orbi.pi_session as pi_session
from orbi import runner_health
from seam import seam
import orbi.journal as journal

# The systemd-shape deployment/setup contract, pinned to the systemd
# impl on every host (the conftest fixture documents the seam).
pytestmark = pytest.mark.usefixtures("systemd_scheduler")

# Captured at import time (before any monkeypatch): the conftest default
# stubs `run_health_check` for the dispatch tests, and this module
# exercises the REAL implementation (the fixture below restores it).
_REAL_RUN_HEALTH_CHECK = runner_health.run_health_check


@pytest.fixture(autouse=True)
def _use_real_health_check(monkeypatch):
    monkeypatch.setattr(
        runner_health, "run_health_check", _REAL_RUN_HEALTH_CHECK,
    )


@pytest.fixture(autouse=True)
def _repository_policy_read(monkeypatch):
    """Default: the repository policy read answers "no such file".

    The repeated-failure comment resolves its language through
    `repo_config.merged_repo_language` (Issue #1703), which reads
    `.github/orbi.toml` through the shared seam -- not through the fake
    handed to `run_health_check`. The default is the contents API's
    no-such-file answer, so every other health test stays on the host
    language and off the network; a test seeds a file with
    `seed_repository_policy`."""
    fake = FakeRunCommand({"/contents/": json.dumps({})})
    monkeypatch.setattr(seam, "run_command", fake)
    return fake


def seed_repository_policy(fake, text: str) -> None:
    """Seed one repository `.github/orbi.toml` through the shared seam.

    The same global channel `tests/test_bootstrap_runner_reconcile.py`
    uses for claim-time comments: the contents API's file object,
    base64-encoded."""
    fake.routes["/contents/"] = json.dumps({
        "sha": "a" * 40,
        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
    })


class FakeRunCommand:
    """Records every call and answers from a substring route table.

    Routes are checked in insertion order (first match wins); an
    Exception-valued answer is raised. A `gh issue create` answers the URL
    real gh prints (the adapter parses its number, Issue #2394); an
    unmatched command returns ""."""

    def __init__(self, routes=None):
        self.calls: list[list[str]] = []
        self.call_kwargs: list[dict] = []
        self.routes = routes or {}

    def __call__(self, command, **kwargs):
        self.calls.append(list(command))
        self.call_kwargs.append(dict(kwargs))
        joined = " ".join(command)
        if joined.startswith("gh issue create"):
            # Real gh prints the created Issue's URL, never a listing
            # payload (the adapter parses its number, Issue #2394).
            return f"https://github.com/{REPO}/issues/{900 + len(self.calls)}"
        for needle, answer in self.routes.items():
            if needle in joined:
                if isinstance(answer, BaseException):
                    raise answer
                return answer
        return ""

    def commands(self, needle: str) -> list[list[str]]:
        return [c for c in self.calls if needle in " ".join(c)]

    def kwargs_for(self, needle: str) -> list[tuple[list[str], dict]]:
        return [(c, kw) for c, kw in zip(self.calls, self.call_kwargs)
                if needle in " ".join(c)]


REPO = "owner/repo"
ORBI_REPO = "orbi-build/orbi"


def make_config(tmp_path: Path, *, health_alert_repo=None,
                unit_name: str | None = None,
                message_language: str = "en",
                active_milestone: str | None = None) -> dict:
    return config_domain.RunnerConfig(repo_dir=tmp_path, source_repos=(REPO,), deploy_home=tmp_path, health_alert_repo=health_alert_repo, unit_name=unit_name, max_concurrency=2, message_language=message_language, active_milestone=active_milestone)


def origin_route(url: str = f"git@github.com:{ORBI_REPO}.git") -> dict:
    """A FakeRunCommand route answering the deploy-home origin query."""
    return {"remote get-url origin": url}


def write_state(tmp_path: Path, state: dict) -> Path:
    path = runner_health.health_state_path(tmp_path)
    runner_health.save_health_state(path, state)
    return path


def run_entry(repo: str, issue: int, run_id: str, fingerprint: str,
              outcome: str = "failed", ts: float | None = None) -> dict:
    return {
        "repo": repo, "issue": issue, "run_id": run_id,
        "outcome": outcome, "fingerprint": fingerprint,
        "ts": time.time() if ts is None else ts,
    }


# ---------------------------------------------------------------------------
# Failure fingerprint (conservative: only highly similar errors match)
# ---------------------------------------------------------------------------

def test_failure_fingerprint_is_stable_hex():
    fp = runner_health.failure_fingerprint(
        RuntimeError("delivery_no_commit: nothing to commit"),
    )
    assert len(fp) == 16
    assert all(c in "0123456789abcdef" for c in fp)


def test_failure_fingerprint_same_for_same_error_text():
    exc_a = RuntimeError("delivery_no_commit: ?? .orbi/ run_id=8ecac198")
    exc_b = RuntimeError("delivery_no_commit: ?? .orbi/ run_id=abcd1234")
    # The volatile 8-hex run ids are stripped: same error, same fingerprint.
    assert runner_health.failure_fingerprint(exc_a) == \
        runner_health.failure_fingerprint(exc_b)


def test_failure_fingerprint_differs_for_different_errors():
    exc_a = RuntimeError("delivery_no_commit: ?? .orbi/")
    exc_b = RuntimeError("verify_pr_failed: PR base mismatch")
    assert runner_health.failure_fingerprint(exc_a) != \
        runner_health.failure_fingerprint(exc_b)


def test_failure_fingerprint_differs_for_different_exception_classes():
    exc_a = RuntimeError("the same message")
    exc_b = ValueError("the same message")
    assert runner_health.failure_fingerprint(exc_a) != \
        runner_health.failure_fingerprint(exc_b)


def test_failure_fingerprint_strips_timestamps_and_long_shas():
    exc_a = RuntimeError(
        "boom at 2026-09-04 11:41:02 commit "
        "bfb10fb2acd00c77c8c360cdd6d3e6d9771025db",
    )
    exc_b = RuntimeError(
        "boom at 2026-09-05 09:00:00 commit "
        "0000000000000000000000000000000000000000",
    )
    assert runner_health.failure_fingerprint(exc_a) == \
        runner_health.failure_fingerprint(exc_b)


def test_failure_fingerprint_uses_first_line_only():
    exc_a = RuntimeError("first line\nsecond line differs A")
    exc_b = RuntimeError("first line\nsecond line differs B")
    assert runner_health.failure_fingerprint(exc_a) == \
        runner_health.failure_fingerprint(exc_b)


def test_failure_fingerprint_normalizes_drifting_durations():
    # model_wait / idle-recovery failures embed format_duration output
    # ("30m", "1h5m") that drifts by one poll interval for the SAME pit;
    # the fingerprint must not change with it.
    assert runner_health.failure_fingerprint(
        RuntimeError("model_wait dead: frozen session for 30m"),
    ) == runner_health.failure_fingerprint(
        RuntimeError("model_wait dead: frozen session for 31m"),
    )
    assert runner_health.failure_fingerprint(
        RuntimeError("pi stayed idle for 1h5m"),
    ) == runner_health.failure_fingerprint(
        RuntimeError("pi stayed idle for 1h40m"),
    )
    # Plain integers stay meaningful: a different retry count is a
    # different failure, not the same pit with a drifting duration.
    assert runner_health.failure_fingerprint(
        RuntimeError("attempt 3 failed"),
    ) != runner_health.failure_fingerprint(
        RuntimeError("attempt 4 failed"),
    )


def test_failure_fingerprint_ignores_the_ip_address_and_the_port():
    """Issue #2443: GitHub reports the same outage from a different address
    (and a host from a different port) between two rounds; the fingerprint
    must not restart the streak on it."""
    assert runner_health.failure_fingerprint(RuntimeError(
        "gh api repos/o/r failed: dial tcp 140.82.121.6:443: i/o timeout",
    )) == runner_health.failure_fingerprint(RuntimeError(
        "gh api repos/o/r failed: dial tcp 140.82.112.5:443: i/o timeout",
    ))
    assert runner_health.failure_fingerprint(RuntimeError(
        "ssh: connect to host github.com port 22: Connection timed out",
    )) == runner_health.failure_fingerprint(RuntimeError(
        "ssh: connect to host github.com port 2222: Connection timed out",
    ))
    assert runner_health.failure_fingerprint(RuntimeError(
        "dial [2606:4700::6810:85e5]:443: i/o timeout",
    )) == runner_health.failure_fingerprint(RuntimeError(
        "dial [2606:4700::6810:85e4]:443: i/o timeout",
    ))


# ---------------------------------------------------------------------------
# State file (the lightweight file in the existing state dir)
# ---------------------------------------------------------------------------

def test_health_state_path_lives_in_state_dir(tmp_path):
    assert runner_health.health_state_path(tmp_path) == \
        tmp_path / ".orbi" / "health.json"


def test_state_roundtrip(tmp_path):
    path = write_state(tmp_path, {
        "runs": [run_entry(REPO, 41, "00000001", "fp1")],
        "last_pickup_ts": 1234.5,
        "alerted": ["owner/repo#41:fp1"],
    })
    state = runner_health.load_health_state(path)
    assert state["runs"][0]["run_id"] == "00000001"
    assert state["last_pickup_ts"] == 1234.5
    assert state["alerted"] == ["owner/repo#41:fp1"]


def test_load_missing_state_returns_fresh(tmp_path):
    state = runner_health.load_health_state(
        runner_health.health_state_path(tmp_path),
    )
    assert state == {"runs": [], "last_pickup_ts": None, "alerted": []}


def test_load_corrupt_state_returns_fresh(tmp_path):
    path = runner_health.health_state_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    state = runner_health.load_health_state(path)
    assert state == {"runs": [], "last_pickup_ts": None, "alerted": []}


def test_load_non_dict_state_returns_fresh(tmp_path):
    path = runner_health.health_state_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[1, 2, 3]", encoding="utf-8")
    state = runner_health.load_health_state(path)
    assert state == {"runs": [], "last_pickup_ts": None, "alerted": []}


def test_load_state_with_invalid_fields_falls_back_to_fresh(tmp_path):
    path = write_state(tmp_path, {
        "runs": "not-a-list",
        "last_pickup_ts": True,
        "alerted": ["ok", 42],
    })
    state = runner_health.load_health_state(path)
    assert state == {"runs": [], "last_pickup_ts": None, "alerted": []}


def test_record_run_attempt_bounds_history(tmp_path):
    path = write_state(tmp_path, {"runs": [], "last_pickup_ts": None,
                                  "alerted": []})
    for i in range(60):
        runner_health.record_run_attempt(
            path, repo=REPO, issue=41, run_id=f"r{i:02d}",
            outcome="failed", fingerprint="fp",
        )
    state = runner_health.load_health_state(path)
    assert len(state["runs"]) == runner_health.RECENT_RUNS_KEEP
    assert state["runs"][-1]["run_id"] == "r59"


# ---------------------------------------------------------------------------
# Repeated same-fingerprint failure detection
# ---------------------------------------------------------------------------

def test_three_consecutive_same_fingerprint_failures_are_a_finding():
    state = {
        "runs": [
            run_entry(REPO, 41, "00000001", "fp1"),
            run_entry(REPO, 41, "00000002", "fp1"),
            run_entry(REPO, 41, "00000003", "fp1"),
        ],
        "last_pickup_ts": None, "alerted": [],
    }
    findings = runner_health.repeated_failure_findings(state)
    assert len(findings) == 1
    finding = findings[0]
    assert finding["repo"] == REPO
    assert finding["issue"] == 41
    assert finding["fingerprint"] == "fp1"
    assert finding["count"] == 3
    # Newest failing run first (its marker goes on the alert comment).
    assert finding["run_ids"] == ["00000003", "00000002", "00000001"]


def test_two_failures_are_below_threshold():
    state = {
        "runs": [
            run_entry(REPO, 41, "00000001", "fp1"),
            run_entry(REPO, 41, "00000002", "fp1"),
        ],
        "last_pickup_ts": None, "alerted": [],
    }
    assert runner_health.repeated_failure_findings(state) == []


def test_success_breaks_the_streak():
    state = {
        "runs": [
            run_entry(REPO, 41, "00000001", "fp1"),
            run_entry(REPO, 41, "00000002", "fp1"),
            run_entry(REPO, 41, "00000003", "fp1"),
            # The delivery eventually succeeded: the old streak is history.
            run_entry(REPO, 41, "00000004", "fp1", outcome="pr_opened"),
        ],
        "last_pickup_ts": None, "alerted": [],
    }
    assert runner_health.repeated_failure_findings(state) == []


def test_different_fingerprints_are_not_the_same_pit():
    # Normal multi-round review/fix: every round fails differently.
    state = {
        "runs": [
            run_entry(REPO, 41, "00000001", "fp1"),
            run_entry(REPO, 41, "00000002", "fp2"),
            run_entry(REPO, 41, "00000003", "fp3"),
        ],
        "last_pickup_ts": None, "alerted": [],
    }
    assert runner_health.repeated_failure_findings(state) == []


def test_other_issues_do_not_break_the_streak():
    state = {
        "runs": [
            run_entry(REPO, 41, "00000001", "fp1"),
            run_entry(REPO, 42, "10000001", "fp9"),
            run_entry(REPO, 41, "00000002", "fp1"),
            run_entry(REPO, 41, "00000003", "fp1"),
        ],
        "last_pickup_ts": None, "alerted": [],
    }
    findings = runner_health.repeated_failure_findings(state)
    assert len(findings) == 1
    assert findings[0]["issue"] == 41
    assert findings[0]["count"] == 3


def test_a_new_streak_after_an_old_one_is_counted_from_the_newest():
    state = {
        "runs": [
            run_entry(REPO, 41, "00000001", "fp1"),
            run_entry(REPO, 41, "00000002", "fp1"),
            run_entry(REPO, 41, "00000003", "fp1"),
            run_entry(REPO, 41, "00000004", "fp1", outcome="pr_opened"),
            run_entry(REPO, 41, "00000005", "fp2"),
            run_entry(REPO, 41, "00000006", "fp2"),
            run_entry(REPO, 41, "00000007", "fp2"),
        ],
        "last_pickup_ts": None, "alerted": [],
    }
    findings = runner_health.repeated_failure_findings(state)
    assert len(findings) == 1
    assert findings[0]["fingerprint"] == "fp2"
    assert findings[0]["run_ids"] == ["00000007", "00000006", "00000005"]


# ---------------------------------------------------------------------------
# Crash counting from the systemd journal
# ---------------------------------------------------------------------------

CRASH_LINE = (
    "Sep 04 11:41:02 host systemd[1015]: orbi@1.service: Main process "
    "exited, code=exited, status=1/FAILURE"
)
# The result line of the SAME crash as CRASH_LINE (same unit, same
# second) — review round 1: "Failed with result" must count, deduped.
CRASH_RESULT_LINE = (
    "Sep 04 11:41:02 host systemd[1015]: orbi@1.service: Failed with "
    "result 'exit-code'."
)
# Distinct crash events need distinct clocks: one unit cannot crash twice
# in the same second, and count_crashes dedupes the same-second pair.
CRASH_LINE_2 = (
    "Sep 04 11:42:10 host systemd[1015]: orbi@1.service: Main process "
    "exited, code=exited, status=1/FAILURE"
)
CRASH_LINE_3 = (
    "Sep 04 11:43:30 host systemd[1015]: orbi@1.service: Main process "
    "exited, code=exited, status=1/FAILURE"
)
THREE_CRASH_JOURNAL = f"{CRASH_LINE}\n{CRASH_LINE_2}\n{CRASH_LINE_3}\n"


def test_count_crashes_counts_real_systemd_exit_lines():
    second_crash = (
        "Sep 04 11:43:10 host systemd[1015]: orbi@1.service: Main process "
        "exited, code=exited, status=216/GROUP"
    )
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service":
            f"{CRASH_LINE}\n{CRASH_RESULT_LINE}\n{second_crash}\n",
        "journalctl --user -u orbi@2.service": "",
    })
    # Two distinct crashes (11:41:02 and 11:43:10); the result line of
    # the first is a pair half, not a third event.
    assert runner_health.count_crashes(fake, max_concurrency=1) == 2


def test_count_crashes_ignores_clean_exits_and_term_stops():
    clean_exit = (
        "Sep 04 11:40:00 host systemd[1015]: orbi@1.service: Main process "
        "exited, code=exited, status=0/SUCCESS (success)"
    )
    stopped_by_systemd = (
        "Sep 04 11:41:00 host systemd[1015]: orbi@1.service: Main process "
        "exited, code=killed, status=15/TERM"
    )
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service":
            f"{clean_exit}\n{stopped_by_systemd}\n",
        "journalctl --user -u orbi@2.service": "",
    })
    # status=0 is a healthy tick exit; status=15/TERM is a systemd/human
    # stop. Neither is a crash.
    assert runner_health.count_crashes(fake, max_concurrency=1) == 0


def test_count_crashes_counts_oom_kills():
    # Review round 1: code=killed status=9/KILL is the OOM killer (and
    # TimeoutStopSec) — a textbook crash loop; it must count.
    oom_kill = (
        "Sep 04 11:42:00 host systemd[1015]: orbi@1.service: Main process "
        "exited, code=killed, status=9/KILL"
    )
    oom_result = (
        "Sep 04 11:42:00 host systemd[1015]: orbi@1.service: Failed with "
        "result 'oom'."
    )
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": f"{oom_kill}\n{oom_result}\n",
        "journalctl --user -u orbi@2.service": "",
    })
    assert runner_health.count_crashes(fake, max_concurrency=1) == 1


def test_count_crashes_counts_exec_start_pre_failures():
    # Review round 1: an ExecStartPre failure (dirty checkout, broken CLI
    # install, SSH transport down) leaves ONLY the result line — the main
    # process never started. This is the never-starts class the alert
    # exists for; dropping "Failed with result" would silence it forever.
    preflight_only = (
        "Sep 04 11:44:00 host systemd[1015]: orbi@1.service: Failed with "
        "result 'exit-code'."
    )
    other_unit_same_second = (
        "Sep 04 11:44:00 host systemd[1015]: orbi@2.service: Failed with "
        "result 'exit-code'."
    )
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": f"{preflight_only}\n",
        "journalctl --user -u orbi@2.service": f"{other_unit_same_second}\n",
    })
    # Counts once per unit: the dedupe key is unit+clock, so two units
    # failing in the same second are two events.
    assert runner_health.count_crashes(fake, max_concurrency=2) == 2


def test_count_crashes_dedupes_a_second_boundary_straddle():
    straddled_result = (
        "Sep 04 11:41:03 host systemd[1015]: orbi@1.service: Failed with "
        "result 'exit-code'."
    )
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service":
            f"{CRASH_LINE}\n{straddled_result}\n",
        "journalctl --user -u orbi@2.service": "",
    })
    # The exit line at 11:41:02 and the result line at 11:41:03 are the
    # same crash (CRASH_PAIR_WINDOW_SECONDS covers the straddle).
    assert runner_health.count_crashes(fake, max_concurrency=1) == 1


def test_count_crashes_counts_each_crash_once():
    crashed_then_failed = f"{CRASH_LINE}\n{CRASH_RESULT_LINE}\n"
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": crashed_then_failed,
        "journalctl --user -u orbi@2.service": "",
    })
    # One real crash emits BOTH the exit line and the Failed-with-result
    # line; the count must stay 1 so the threshold keeps its meaning.
    assert runner_health.count_crashes(fake, max_concurrency=1) == 1


def test_count_crashes_counts_core_dumps():
    dumped = (
        "Sep 04 11:42:00 host systemd[1015]: orbi@1.service: Main process "
        "exited, code=dumped, status=11/SEGV"
    )
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": f"{dumped}\n",
        "journalctl --user -u orbi@2.service": "",
    })
    assert runner_health.count_crashes(fake, max_concurrency=1) == 1


def test_count_crashes_ignores_non_crash_lines():
    noise = (
        "Sep 04 11:40:00 host orbi[123]: INFO [abc12345] heartbeat "
        "issue=owner/repo#41 role=implement phase=test\n"
        "Sep 04 11:40:01 host orbi[123]: INFO [abc12345] command=gh issue "
        'list --search "Main process exited"\n'
    )
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": noise,
        "journalctl --user -u orbi@2.service": "",
    })
    assert runner_health.count_crashes(fake, max_concurrency=1) == 0


def test_count_crashes_uses_a_bounded_window():
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
    })
    runner_health.count_crashes(fake, max_concurrency=1)
    for call in fake.calls:
        assert call[0] == "timeout"
        assert "--since" in call
        assert "-60min" in call


def journal_units(fake: FakeRunCommand) -> list[str]:
    """The unit each journalctl call received (the `-u` argument)."""
    return [
        call[call.index("-u") + 1] for call in fake.commands("journalctl")
    ]


def test_count_crashes_queries_the_configured_unit_name():
    # Issue #616: a deployment with unit_name installs orbi-x@*.service;
    # the health check must query THOSE units (the old hardcode queried
    # nonexistent orbi@*.service and never saw a crash).
    fake = FakeRunCommand({
        "journalctl --user -u orbi-x@1.service": "",
        "journalctl --user -u orbi-x@2.service": "",
    })
    runner_health.count_crashes(fake, unit_name="x", max_concurrency=2)
    assert journal_units(fake) == ["orbi-x@1.service", "orbi-x@2.service"]


def test_count_crashes_follows_the_configured_capacity():
    """Issue #827: the crash scan queries one journal per service
    instance @1..@N for the CONFIGURED capacity (3 = the incident
    config) — the capacity, never a hardcoded instance count."""
    fake = FakeRunCommand()
    runner_health.count_crashes(fake, max_concurrency=3)
    assert journal_units(fake) == [
        "orbi@1.service", "orbi@2.service", "orbi@3.service",
    ]


def test_count_crashes_default_unit_name_unchanged():
    fake = FakeRunCommand()
    runner_health.count_crashes(fake, max_concurrency=2)
    assert journal_units(fake) == ["orbi@1.service", "orbi@2.service"]


# ---------------------------------------------------------------------------
# Stale pickup (queue idle vs system stuck)
# ---------------------------------------------------------------------------

def test_stale_pickup_finding_requires_an_old_pickup():
    fresh = {"runs": [], "last_pickup_ts": time.time(), "alerted": []}
    assert runner_health.stale_pickup_finding(fresh) is False
    old = {"runs": [], "last_pickup_ts": time.time() - 48 * 3600,
           "alerted": []}
    assert runner_health.stale_pickup_finding(old) is True
    never = {"runs": [], "last_pickup_ts": None, "alerted": []}
    assert runner_health.stale_pickup_finding(never) is False


# ---------------------------------------------------------------------------
# run_health_check: the tick-start orchestrator
# ---------------------------------------------------------------------------

def test_healthy_tick_produces_no_alerts_and_no_github_traffic(tmp_path):
    write_state(tmp_path, {"runs": [], "last_pickup_ts": time.time(),
                           "alerted": []})
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
    })
    alerts = runner_health.run_health_check(
        make_config(tmp_path), run_command=fake,
    )
    assert alerts == []
    assert fake.commands("gh issue") == []


def test_repeated_failure_alerts_once_with_the_latest_run_marker(tmp_path):
    write_state(tmp_path, {
        "runs": [
            run_entry(REPO, 41, "00000001", "fp1"),
            run_entry(REPO, 41, "00000002", "fp1"),
            run_entry(REPO, 41, "00000003", "fp1"),
        ],
        "last_pickup_ts": time.time(), "alerted": [],
    })
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
    })
    alerts = runner_health.run_health_check(
        make_config(tmp_path), run_command=fake,
    )
    assert alerts == [f"repeated_failure:{REPO}#41"]
    comments = fake.commands("gh issue comment")
    assert len(comments) == 1
    comment = comments[0]
    assert comment[0:3] == ["gh", "issue", "comment"]
    assert "41" in comment
    assert "--repo" in comment and REPO in comment
    body = comment[comment.index("--body") + 1]
    assert "<!-- orbi:run=00000003 -->" in body
    assert "run_id=00000003" in body
    assert "fp1" in body

    # The next tick must NOT comment again (deduped via the state file).
    alerts = runner_health.run_health_check(
        make_config(tmp_path), run_command=fake,
    )
    assert alerts == []
    assert len(fake.commands("gh issue comment")) == 1


@pytest.mark.parametrize("message_language,expected,unexpected", [
    ("zh", "Orbi 健康巡检：", "Orbi health check:"),
    ("en", "Orbi health check:", "Orbi 健康巡检"),
])
def test_repeated_failure_comment_follows_the_host_language(
    tmp_path, message_language, expected, unexpected,
):
    """Issue #1687 item 3: the repeated-failure escalation comment used to
    be an English-only literal; it follows the configured language now."""
    write_state(tmp_path, {
        "runs": [
            run_entry(REPO, 41, "00000001", "fp1"),
            run_entry(REPO, 41, "00000002", "fp1"),
            run_entry(REPO, 41, "00000003", "fp1"),
        ],
        "last_pickup_ts": time.time(), "alerted": [],
    })
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
    })
    assert runner_health.run_health_check(
        make_config(tmp_path, message_language=message_language),
        run_command=fake,
    ) == [f"repeated_failure:{REPO}#41"]
    comment = fake.commands("gh issue comment")[0]
    body = comment[comment.index("--body") + 1]
    assert expected in body
    assert unexpected not in body
    assert "<!-- orbi:run=00000003 -->" in body


def test_repeated_failure_comment_follows_the_repository_language(
    _repository_policy_read, tmp_path,
):
    """Issue #1703 acceptance 1: the health-check comment uses the
    repository's merged message language, like every other comment since
    #1687 -- a zh host whose repository sets `message_language = "en"`
    posts an English escalation."""
    write_state(tmp_path, {
        "runs": [
            run_entry(REPO, 41, "00000001", "fp1"),
            run_entry(REPO, 41, "00000002", "fp1"),
            run_entry(REPO, 41, "00000003", "fp1"),
        ],
        "last_pickup_ts": time.time(), "alerted": [],
    })
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
    })
    seed_repository_policy(_repository_policy_read, 'message_language = "en"\n')
    assert runner_health.run_health_check(
        make_config(tmp_path, message_language="zh"), run_command=fake,
    ) == [f"repeated_failure:{REPO}#41"]
    comment = fake.commands("gh issue comment")[0]
    body = comment[comment.index("--body") + 1]
    assert "Orbi health check:" in body
    assert "Orbi 健康巡检" not in body
    assert "<!-- orbi:run=00000003 -->" in body
    # The language came from the repository config read of the comment's
    # repo -- the one global channel, no second language source.
    assert _repository_policy_read.commands("/contents/") == [
        ["gh", "api", f"repos/{REPO}/contents/.github/orbi.toml"],
    ]


def test_repeated_failure_comment_keeps_the_host_language_without_override(
    _repository_policy_read, tmp_path,
):
    """Issue #1703 acceptance 2: a repository file that does not set
    `message_language` keeps the host language -- the merge is per key,
    exactly like the claim-time comments."""
    write_state(tmp_path, {
        "runs": [
            run_entry(REPO, 41, "00000001", "fp1"),
            run_entry(REPO, 41, "00000002", "fp1"),
            run_entry(REPO, 41, "00000003", "fp1"),
        ],
        "last_pickup_ts": time.time(), "alerted": [],
    })
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
    })

    seed_repository_policy(_repository_policy_read, 'base_branch = "main"\n')
    assert runner_health.run_health_check(
        make_config(tmp_path, message_language="zh"), run_command=fake,
    ) == [f"repeated_failure:{REPO}#41"]
    comment = fake.commands("gh issue comment")[0]
    body = comment[comment.index("--body") + 1]
    assert "Orbi 健康巡检：" in body
    assert "Orbi health check:" not in body


def test_record_run_attempt_clears_alerted_keys_on_a_streak_break(tmp_path):
    path = write_state(tmp_path, {
        "runs": [], "last_pickup_ts": time.time(),
        "alerted": [f"{REPO}#41:fp1", f"{REPO}#42:fp9"],
    })
    runner_health.record_run_attempt(
        path, repo=REPO, issue=41, run_id="00000009",
        outcome="pr_opened", fingerprint="",
    )
    state = runner_health.load_health_state(path)
    # A success on the issue breaks the streak: the issue's alert history
    # must turn a fresh page so a NEW 3-failure streak can alert again.
    assert state["alerted"] == [f"{REPO}#42:fp9"]


def test_repeated_failure_alerts_again_after_drifting_failures_and_a_break(
    tmp_path,
):
    """同一坑的浮动时长失败必须累计成 streak；被成功打断后再次累计
    必须再次告警——修复前时长漂移让 streak 反复清零、alerted 只增不
    清让第二次累计永静默。"""
    path = write_state(tmp_path, {
        "runs": [], "last_pickup_ts": time.time(), "alerted": [],
    })
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
    })

    def fail(run_id, stale_text):
        runner_health.record_run_attempt(
            path, repo=REPO, issue=41, run_id=run_id, outcome="failed",
            fingerprint=runner_health.failure_fingerprint(
                RuntimeError(f"model_wait dead: frozen session {stale_text}"),
            ),
        )

    fail("00000001", "for 30m")
    fail("00000002", "for 31m")
    fail("00000003", "for 45m")
    alerts = runner_health.run_health_check(
        make_config(tmp_path), run_command=fake,
    )
    assert alerts == [f"repeated_failure:{REPO}#41"]

    runner_health.record_run_attempt(
        path, repo=REPO, issue=41, run_id="00000004",
        outcome="pr_opened", fingerprint="",
    )
    fail("00000005", "for 30m")
    fail("00000006", "for 32m")
    fail("00000007", "for 44m")
    alerts = runner_health.run_health_check(
        make_config(tmp_path), run_command=fake,
    )
    assert alerts == [f"repeated_failure:{REPO}#41"]
    assert len(fake.commands("gh issue comment")) == 2


def test_crash_loop_creates_one_deduplicated_bug_issue(tmp_path):
    write_state(tmp_path, {"runs": [], "last_pickup_ts": time.time(),
                           "alerted": []})
    journal = THREE_CRASH_JOURNAL
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": journal,
        "journalctl --user -u orbi@2.service": "",
        **origin_route(),
        # No health Issue exists yet.
        'in:body "orbi-health-fingerprint:': "[]",
    })
    alerts = runner_health.run_health_check(
        make_config(tmp_path), run_command=fake,
    )
    assert alerts == ["crash_loop"]
    creates = fake.commands("gh issue create")
    assert len(creates) == 1
    create = creates[0]
    assert "--label" in create and "bug" in create and "ai-ready" in create
    # Issue #345: the alert routes to the orbi repo (deploy-home origin),
    # never the delivery repo.
    assert create[create.index("--repo") + 1] == ORBI_REPO
    body = create[create.index("--body") + 1]
    marker = runner_health.health_marker("crash_loop")
    assert marker in body
    assert "3" in body  # the crash count is evidence

    # The next tick finds the open Issue: no second create.
    fake.routes['in:body "orbi-health-fingerprint:'] = json.dumps(
        [{"number": 99, "url": "https://github.com/owner/repo/issues/99"}],
    )
    alerts = runner_health.run_health_check(
        make_config(tmp_path), run_command=fake,
    )
    assert alerts == ["crash_loop"]
    assert len(fake.commands("gh issue create")) == 1


def test_run_health_check_with_unit_name_watches_the_renamed_units(tmp_path):
    # Issue #616: with unit_name="x" the installed units are
    # orbi-x@{1,2}.service — a crash loop seen in THEIR journal must fire
    # the alert, and no query may target the nonexistent default units.
    write_state(tmp_path, {"runs": [], "last_pickup_ts": time.time(),
                           "alerted": []})
    journal = THREE_CRASH_JOURNAL
    fake = FakeRunCommand({
        "journalctl --user -u orbi-x@1.service": journal,
        "journalctl --user -u orbi-x@2.service": "",
        **origin_route(),
        # No health Issue exists yet.
        'in:body "orbi-health-fingerprint:': "[]",
    })
    alerts = runner_health.run_health_check(
        make_config(tmp_path, unit_name="x"), run_command=fake,
    )
    assert alerts == ["crash_loop"]
    assert set(journal_units(fake)) == {"orbi-x@1.service", "orbi-x@2.service"}


# Issue #2663: the stale-pickup check asks the CLAIM's ready decision
# (`claim.pick_ready_issue`, the same function `orbi status` reads) whether a
# ticket is claimable now, so the queue it judges is the claim's candidate
# scan — one `gh issue list --search` per scan carrying the blockedBy field.
CLAIM_SCAN_NEEDLE = "--json number,title,body,labels,blockedBy"


def queue_issue(number: int, *, labels=("ai-ready",), blockers=(),
                milestone: str | None = None) -> dict:
    """One Issue payload exactly as the claim's scans read it."""
    issue = {
        "number": number,
        "title": f"task {number}",
        "labels": [{"name": name} for name in labels],
        "blockedBy": {
            "nodes": [{"number": blocked, "state": "OPEN"}
                      for blocked in blockers],
            "totalCount": len(blockers),
        },
    }
    if milestone is not None:
        issue["milestone"] = {"title": milestone}
    return issue


def stale_pickup_state(tmp_path: Path) -> None:
    """The #2663 scene: the pickup clock is older than the 24 h threshold."""
    write_state(tmp_path, {"runs": [],
                           "last_pickup_ts": time.time() - 48 * 3600,
                           "alerted": []})


def stale_queue_fake(*, queue: list[dict],
                     active_milestone: str | None = None) -> FakeRunCommand:
    """A deployment whose ready queue is `queue`.

    The claim reads that queue through the subprocess seam
    (`seam.run_command`), not through the injected `run_command` fake, so
    callers patch the seam with this same fake
    (`run_checked_stale_pickup`).

    With a configured Milestone the scoped searches answer like GitHub does —
    the query's `milestone:"..."` qualifier is the scope, so an Issue of
    another Milestone never enters their result — while the one milestone-free
    scan (external takeover) still sees the queued ticket.
    """
    answers: dict = {
        "/contents/": json.dumps({}),
        # The pre-#2663 read ran its own queue-label query, which DID see
        # these tickets (the false alarm of #2660). The claim's decision
        # never asks it, so nothing here uses this route any more.
        "--label ai-ready": json.dumps(queue),
    }
    if active_milestone is not None:
        answers[f'milestone:"{active_milestone}"'] = "[]"
    answers[CLAIM_SCAN_NEEDLE] = json.dumps(queue)
    return FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
        **origin_route(),
        **answers,
        'in:body "orbi-health-fingerprint=': "[]",
    })


@pytest.fixture
def patch_seam(monkeypatch):
    """Put ONE fake behind the shared subprocess seam for a test.

    The claim's reads (the ready decision, the repository policy) go through
    `orbi.journal.run_command`, not through `run_health_check`'s injected
    `run_command` fake, so a scenario installs the same fake on both.
    """
    def install(fake):
        monkeypatch.setattr(seam, "run_command", fake)
        return fake
    return install


def run_checked_stale_pickup(tmp_path, patch_seam, fake, **config_kwargs):
    """Run the REAL check with ONE fake behind every read.

    Returns the fired alerts and the config, so a test can ask `orbi status`
    the same question about the same queue."""
    patch_seam(fake)
    config = make_config(tmp_path, **config_kwargs)
    return runner_health.run_health_check(config, run_command=fake), config


def test_stale_pickup_with_ready_issues_alarms(
    tmp_path, patch_seam, caplog,
):
    stale_pickup_state(tmp_path)
    fake = stale_queue_fake(queue=[queue_issue(7)])
    with caplog.at_level("INFO"):
        alerts, _config = run_checked_stale_pickup(
            tmp_path, patch_seam, fake,
        )
    assert alerts == ["stale_pickup"]
    # The observer read claims nothing (the tick's own claim logs the pickup).
    assert "picked" not in caplog.text
    creates = fake.commands("gh issue create")
    assert len(creates) == 1
    assert creates[0][creates[0].index("--repo") + 1] == ORBI_REPO


def test_stale_pickup_with_empty_queue_is_idle_not_a_failure(
    tmp_path, patch_seam,
):
    stale_pickup_state(tmp_path)
    fake = stale_queue_fake(queue=[])
    alerts, _config = run_checked_stale_pickup(tmp_path, patch_seam, fake)
    assert alerts == []
    assert fake.commands("gh issue create") == []


def test_recorded_pickup_clears_staleness(tmp_path):
    write_state(tmp_path, {"runs": [],
                           "last_pickup_ts": time.time() - 48 * 3600,
                           "alerted": []})
    runner_health.record_pickup(tmp_path)
    state = runner_health.load_health_state(
        runner_health.health_state_path(tmp_path),
    )
    assert runner_health.stale_pickup_finding(state) is False


def test_run_health_check_saves_state_even_when_a_check_fails(tmp_path):
    write_state(tmp_path, {"runs": [], "last_pickup_ts": None,
                           "alerted": []})
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": RuntimeError("boom"),
    })
    with pytest.raises(RuntimeError, match="boom"):
        runner_health.run_health_check(make_config(tmp_path),
                                       run_command=fake)
    # The state file still exists (fresh, untouched).
    state = runner_health.load_health_state(
        runner_health.health_state_path(tmp_path),
    )
    assert state["runs"] == []


def _health_alert_title_and_body(create: list[str]) -> tuple[str, str]:
    return (
        create[create.index("--title") + 1],
        create[create.index("--body") + 1],
    )


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text)


# Issue #2267: a health alert is a NEW Issue in the English ledger. Its title
# and heading identify the check in English, and the closing verdict says
# whether Orbi will handle it or a person must repair the configuration and
# restart — never the Chinese strings that filed #1842/#1846.
def test_dispatchable_health_alert_issue_is_english():
    fake = FakeRunCommand({'in:body "orbi-health-fingerprint:': "[]"})
    runner_health.create_health_issue(
        ORBI_REPO, "stale_pickup",
        "no ticket pickup for 90000 seconds while the queue is non-empty",
        run_command=fake, dispatch_label="ai-ready",
    )
    create = fake.commands("gh issue create")[0]
    title, body = _health_alert_title_and_body(create)
    assert "stale_pickup" in title
    assert not _has_cjk(title + body)
    assert "Orbi will handle this" in body
    assert "Operator action required" not in body
    # Preserved: the dedup marker, the evidence and the dispatch labels.
    assert runner_health.health_marker("stale_pickup") in body
    assert "no ticket pickup for 90000 seconds" in body
    assert "bug" in create and "ai-ready" in create
    # Dedup preserved: a matching alert returns the existing Issue, no create.
    fake.routes['in:body "orbi-health-fingerprint:'] = json.dumps(
        [{"number": 12,
          "url": "https://github.com/orbi-build/orbi/issues/12"}],
    )
    url = runner_health.create_health_issue(
        ORBI_REPO, "stale_pickup",
        "no ticket pickup for 90000 seconds while the queue is non-empty",
        run_command=fake, dispatch_label="ai-ready",
    )
    assert url == "https://github.com/orbi-build/orbi/issues/12"
    assert len(fake.commands("gh issue create")) == 1


def test_configuration_health_alert_issue_is_english_operator_action():
    fake = FakeRunCommand({'in:body "orbi-health-fingerprint:': "[]"})
    runner_health.create_health_issue(
        ORBI_REPO, "crash_loop",
        "service crashed 3 times in the last 30 minutes",
        run_command=fake, dispatchable=False, dispatch_label="ai-ready",
    )
    create = fake.commands("gh issue create")[0]
    title, body = _health_alert_title_and_body(create)
    assert "crash_loop" in title
    assert not _has_cjk(title + body)
    assert "Operator action required" in body
    assert "repair" in body and "restart" in body
    assert "Orbi will handle this" not in body
    # Preserved: the dedup marker, the evidence and the label difference.
    assert runner_health.health_marker("crash_loop") in body
    assert "service crashed 3 times" in body
    assert "bug" in create and "ai-ready" not in create


def test_create_health_issue_bad_search_json_still_creates(tmp_path):
    fake = FakeRunCommand({
        'in:body "orbi-health-fingerprint:': "{bad json",
    })
    runner_health.create_health_issue(
        REPO, "crash_loop", "detail", run_command=fake,
    )
    assert len(fake.commands("gh issue create")) == 1


def test_stale_pickup_bad_queue_json_is_idle_not_a_failure(
    tmp_path, patch_seam, caplog,
):
    """A queue read that cannot be parsed files nothing (Issue #2663: the
    claim fails open, journals the failed read and the next tick retries)."""
    stale_pickup_state(tmp_path)
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
        **origin_route(),
        CLAIM_SCAN_NEEDLE: "{bad json",
        'in:body "orbi-health-fingerprint=': "[]",
    })
    with caplog.at_level("INFO"):
        alerts, _config = run_checked_stale_pickup(tmp_path, patch_seam, fake)
    assert alerts == []
    assert fake.commands("gh issue create") == []
    assert "blocked_by_check_failed" in caplog.text


def test_health_marker_is_stable_per_check():
    assert runner_health.health_marker("crash_loop") == \
        runner_health.health_marker("crash_loop")
    assert runner_health.health_marker("crash_loop") != \
        runner_health.health_marker("stale_pickup")


# ---------------------------------------------------------------------------
# Issue #345: routing (orbi repo) and config-vs-bug classification
# ---------------------------------------------------------------------------

CONFIG_REASON_LINE = (
    "ERROR [abc12345] Runner failed to start: API key for provider "
    "'opencode' references missing environment variable OPENCODE_API_KEY"
)
BUG_REASON_LINE = (
    "ERROR [abc12345] delivery_no_commit: nothing to commit in worktree"
)


def test_classify_crash_config_caused():
    lines = [
        CRASH_LINE,
        CONFIG_REASON_LINE,
        CRASH_LINE,
    ]
    kind, reason = runner_health.classify_crash(lines)
    assert kind == "config"
    assert reason == CONFIG_REASON_LINE


def test_classify_crash_bug_caused():
    lines = [
        CRASH_LINE,
        BUG_REASON_LINE,
        CRASH_LINE,
    ]
    kind, reason = runner_health.classify_crash(lines)
    assert kind == "bug"
    assert reason == BUG_REASON_LINE


def test_classify_crash_unknown_is_bug_with_empty_reason():
    lines = [CRASH_LINE, CRASH_LINE]
    assert runner_health.classify_crash(lines) == ("bug", "")


def test_classify_crash_prefers_most_recent_config_marker():
    # A config marker beats an earlier bug marker (newest cause wins).
    lines = [BUG_REASON_LINE, CONFIG_REASON_LINE]
    kind, reason = runner_health.classify_crash(lines)
    assert kind == "config"
    assert reason == CONFIG_REASON_LINE


def test_classify_crash_active_milestone_missing_is_config():
    """Issue #614: the idle advance's missing-milestone error names a
    deployment-config problem a human must fix — never a dispatchable bug."""
    line = (
        "ERROR [abc12345] Runner failed to start: RuntimeError: "
        "active_milestone_missing current=v0.4.0; open milestones: v0.5.0(2)"
    )
    assert runner_health.classify_crash([CRASH_LINE, line]) == (
        "config",
        line,
    )


def test_classify_crash_ambiguous_exact_title_is_config():
    """Issue #614: the ambiguous exact-title refusal is the advance's
    second config-caused raise (its actual wording — there is no
    `active_milestone_ambiguous` literal)."""
    line = (
        "ERROR [abc12345] Runner failed to start: RuntimeError: "
        "active_milestone v0.4.0: ambiguous exact-title match in "
        "owner/repo, refusing to guess"
    )
    assert runner_health.classify_crash([CRASH_LINE, line]) == (
        "config",
        line,
    )


def test_crash_reason_fingerprint_is_stable_and_empty_for_blank():
    fp = runner_health.crash_reason_fingerprint(CONFIG_REASON_LINE)
    assert fp == runner_health.crash_reason_fingerprint(CONFIG_REASON_LINE)
    assert len(fp) == 16
    assert runner_health.crash_reason_fingerprint("") == ""


def test_orbi_repo_from_origin_url_ssh_and_https():
    assert runner_health.orbi_repo_from_origin_url(
        f"git@github.com:{ORBI_REPO}.git",
    ) == ORBI_REPO
    assert runner_health.orbi_repo_from_origin_url(
        f"https://github.com/{ORBI_REPO}.git",
    ) == ORBI_REPO
    assert runner_health.orbi_repo_from_origin_url(
        f"https://github.com/{ORBI_REPO}",
    ) == ORBI_REPO


def test_orbi_repo_from_origin_url_rejects_garbage():
    assert runner_health.orbi_repo_from_origin_url("") is None
    assert runner_health.orbi_repo_from_origin_url("not a url") is None


def test_orbi_repo_from_deploy_home_reads_the_origin(tmp_path):
    fake = FakeRunCommand(origin_route())
    assert runner_health.orbi_repo_from_deploy_home(
        tmp_path, fake,
    ) == ORBI_REPO


def test_orbi_repo_from_deploy_home_query_failure_is_none(tmp_path):
    fake = FakeRunCommand({"remote get-url origin": RuntimeError("no git")})
    assert runner_health.orbi_repo_from_deploy_home(tmp_path, fake) is None


def test_config_caused_crash_loop_is_non_dispatchable(tmp_path):
    """Issue #345: a config-caused crash loop must NOT create an ai-ready
    task — it is a `bug`-only alert in the orbi repo naming the cause."""
    write_state(tmp_path, {"runs": [], "last_pickup_ts": time.time(),
                           "alerted": []})
    journal = (
        f"{CRASH_LINE}\n{CONFIG_REASON_LINE}\n{CRASH_LINE_2}\n{CRASH_LINE_3}\n"
    )
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": journal,
        "journalctl --user -u orbi@2.service": "",
        **origin_route(),
        'in:body "orbi-health-fingerprint:': "[]",
    })
    alerts = runner_health.run_health_check(
        make_config(tmp_path), run_command=fake,
    )
    assert alerts == ["crash_loop"]
    creates = fake.commands("gh issue create")
    assert len(creates) == 1
    create = creates[0]
    # Routes to the orbi repo, NOT the delivery repo.
    assert create[create.index("--repo") + 1] == ORBI_REPO
    # Non-dispatchable: `bug` only, NO `ai-ready`.
    assert "bug" in create
    assert "ai-ready" not in create
    body = create[create.index("--body") + 1]
    assert "OPENCODE_API_KEY" in body  # the config cause is named
    assert "Operator action required" in body  # Issue #2267: English verdict
    assert "ai-ready" not in create  # no dispatch label on a config alarm


def test_bug_caused_crash_loop_is_dispatchable_with_reason(tmp_path):
    """Issue #345: a Runner-bug crash loop produces a bug+ai-ready issue in
    the orbi repo carrying the journal root cause."""
    write_state(tmp_path, {"runs": [], "last_pickup_ts": time.time(),
                           "alerted": []})
    journal = (
        f"{CRASH_LINE}\n{BUG_REASON_LINE}\n{CRASH_LINE_2}\n{CRASH_LINE_3}\n"
    )
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": journal,
        "journalctl --user -u orbi@2.service": "",
        **origin_route(),
        'in:body "orbi-health-fingerprint:': "[]",
    })
    alerts = runner_health.run_health_check(
        make_config(tmp_path), run_command=fake,
    )
    assert alerts == ["crash_loop"]
    create = fake.commands("gh issue create")[0]
    assert create[create.index("--repo") + 1] == ORBI_REPO
    assert "bug" in create and "ai-ready" in create
    body = create[create.index("--body") + 1]
    assert BUG_REASON_LINE in body  # the journal root cause is in the body
    assert "crash reason fingerprint:" in body
    assert "Orbi will handle this" in body  # Issue #2267: English verdict


def test_health_alert_repo_override_wins(tmp_path):
    """Issue #345: the configured override routes the alert and skips the
    deploy-home origin lookup (fork/private deployments)."""
    write_state(tmp_path, {"runs": [], "last_pickup_ts": time.time(),
                           "alerted": []})
    journal = THREE_CRASH_JOURNAL
    override = "fork-owner/orbi-fork"
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": journal,
        "journalctl --user -u orbi@2.service": "",
        'in:body "orbi-health-fingerprint:': "[]",
    })
    alerts = runner_health.run_health_check(
        make_config(tmp_path, health_alert_repo=override), run_command=fake,
    )
    assert alerts == ["crash_loop"]
    create = fake.commands("gh issue create")[0]
    assert create[create.index("--repo") + 1] == override
    # No origin lookup was needed.
    assert fake.commands("remote get-url origin") == []


def test_empty_health_alert_repo_keeps_detection_without_filing(tmp_path, caplog):
    """Issue #1985: `health_alert_repo = ""` turns alert FILING off — the
    crash loop is still detected and journaled, but no alert-repository
    lookup runs and no alert Issue is filed."""
    write_state(tmp_path, {"runs": [], "last_pickup_ts": time.time(),
                           "alerted": []})
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": THREE_CRASH_JOURNAL,
        "journalctl --user -u orbi@2.service": "",
    })
    with caplog.at_level("INFO"):
        alerts = runner_health.run_health_check(
            make_config(tmp_path, health_alert_repo=""), run_command=fake,
        )
    assert alerts == []
    assert "health_degraded check=crash_loop" in caplog.text
    assert fake.commands("gh issue") == []
    assert fake.commands("remote get-url origin") == []


def test_stale_pickup_empty_health_alert_repo_detects_without_filing(
    tmp_path, patch_seam, caplog,
):
    """Issue #1985: a stale pickup with `health_alert_repo = ""` is still
    detected (the ready-queue probe on the delivery repo stays) and
    journaled, but no alert-repository lookup and no alert Issue happen."""
    stale_pickup_state(tmp_path)
    fake = stale_queue_fake(queue=[queue_issue(7)])
    with caplog.at_level("INFO"):
        alerts, _config = run_checked_stale_pickup(
            tmp_path, patch_seam, fake, health_alert_repo="",
        )
    assert alerts == []
    assert "health_degraded check=stale_pickup" in caplog.text
    # The detection probe stays: the claim's ready scan on the delivery repo.
    assert fake.commands(CLAIM_SCAN_NEEDLE)
    assert fake.commands("gh issue create") == []
    assert fake.commands("remote get-url origin") == []


def test_undeterminable_alert_repo_skips_the_issue(tmp_path, caplog):
    """Issue #345: when the orbi repo cannot be determined the alert is
    skipped (bypass) — never filed in the delivery repo, never guessed."""
    write_state(tmp_path, {"runs": [], "last_pickup_ts": time.time(),
                           "alerted": []})
    journal = THREE_CRASH_JOURNAL
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": journal,
        "journalctl --user -u orbi@2.service": "",
        "remote get-url origin": "",
    })
    with caplog.at_level("INFO"):
        alerts = runner_health.run_health_check(
            make_config(tmp_path), run_command=fake,
        )
    assert alerts == []
    assert fake.commands("gh issue create") == []
    assert "health_alert_repo_undetermined" in caplog.text


def test_stale_pickup_undeterminable_alert_repo_skips(
    tmp_path, patch_seam, caplog,
):
    """Issue #345: a stale pickup with an undeterminable orbi repo is
    skipped (bypass) — never filed in the delivery repo."""
    stale_pickup_state(tmp_path)
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
        "remote get-url origin": "",
        "/contents/": json.dumps({}),
        CLAIM_SCAN_NEEDLE: json.dumps([queue_issue(7)]),
    })
    with caplog.at_level("INFO"):
        alerts, _config = run_checked_stale_pickup(tmp_path, patch_seam, fake)
    assert alerts == []
    assert fake.commands("gh issue create") == []
    assert "health_alert_repo_undetermined check=stale_pickup" in caplog.text


# ---------------------------------------------------------------------------
# process_issue recording hooks: pure bypass (never fail the delivery)
# ---------------------------------------------------------------------------

def test_process_issue_pickup_record_failure_is_bypass(
    monkeypatch, tmp_path, caplog,
):
    """Issue #266: a health-state write failure at claim time must never
    fail the delivery (bypass) — the claim and the run go on."""
    import orbi.runner as runner
    from tests.test_bootstrap_runner_outcome import _gh_api
    from tests.test_progress_wiring import make_fake_gh

    monkeypatch.setattr(seam, "edit_issue", lambda *args, **kwargs: None)
    monkeypatch.setattr(seam, "freeze_base", lambda repo_dir, base_branch: "abc123def456",
    )
    monkeypatch.setattr(seam, "new_run_id", lambda: "a1b2c3d4")
    monkeypatch.setattr(seam, "create_worktree", lambda *args, **kwargs: tmp_path / "wt",
    )
    monkeypatch.setattr(pi_session, "run_pi", lambda *args, **kwargs: "done")
    monkeypatch.setattr(
        runner, "deliver_pr",
        lambda *args, **kwargs: "https://github.com/orbi-build/orbi/pull/4",
    )
    monkeypatch.setattr(seam, "comment_issue", lambda *args, **kwargs: None,
    )
    gh_calls, posted = make_fake_gh(monkeypatch)

    def fake_run(command, **kwargs):
        if command[:2] == ["gh", "api"]:
            return _gh_api(command, posted)
        if command[:3] == ["gh", "issue", "view"]:
            # Fresh claim: no ai-in-progress (Issue #658 direct read).
            return json.dumps({"labels": [{"name": "ai-ready"}]})
        if command[:3] == ["gh", "issue", "list"]:
            return "[]"
        return "0123456789abcdef0123456789abcdef01234567"

    monkeypatch.setattr(seam, "run_command", fake_run)
    monkeypatch.setattr(
        runner_health, "record_pickup",
        lambda repo_dir: (_ for _ in ()).throw(
            RuntimeError("state dir read-only"),
        ),
    )
    with caplog.at_level("INFO"):
        result = runner.process_issue(
            {"number": 4, "title": "Fix", "body": "Body"},
            config_domain.RunnerConfig(repo_dir=tmp_path, prompt=tmp_path / "prompt.md", base_branch="main"),
            "owner.invalid/repo-backlog",
        )
    assert result.url == "https://github.com/orbi-build/orbi/pull/4"
    assert "health_pickup_record_failed" in caplog.text


def test_process_issue_failure_record_failure_is_bypass(
    monkeypatch, tmp_path, caplog,
):
    """Issue #266: a health-state write failure in the terminal failure
    path must never change the delivery outcome (bypass) — the Issue is
    still marked ai-blocked and the tick ends cleanly."""
    import orbi.runner as runner
    from tests.test_bootstrap_runner_outcome import _gh_api
    from tests.test_progress_wiring import make_fake_gh

    monkeypatch.setattr(seam, "edit_issue", lambda *args, **kwargs: None)
    monkeypatch.setattr(seam, "freeze_base", lambda repo_dir, base_branch: "abc123def456",
    )
    monkeypatch.setattr(seam, "new_run_id", lambda: "a1b2c3d4")
    monkeypatch.setattr(seam, "create_worktree",
        Mock(side_effect=RuntimeError("git failed")),
    )
    monkeypatch.setattr(
        failure_report, "activity_snapshot", lambda session_dir: None,
    )
    gh_calls, posted = make_fake_gh(monkeypatch)

    def fake_run(command, **kwargs):
        if command[:2] == ["gh", "api"]:
            return _gh_api(command, posted)
        if command[:3] == ["gh", "issue", "view"]:
            # Fresh claim: no ai-in-progress (Issue #658 direct read).
            return json.dumps({"labels": [{"name": "ai-ready"}]})
        if command[:3] == ["gh", "issue", "list"]:
            return "[]"
        return ""

    monkeypatch.setattr(seam, "run_command", fake_run)
    monkeypatch.setattr(
        runner_health, "record_run_attempt",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("state dir read-only"),
        ),
    )
    with caplog.at_level("INFO"):
        result = runner.process_issue(
            {"number": 4, "title": "Fix", "body": "Body"},
            config_domain.RunnerConfig(repo_dir=tmp_path, prompt=tmp_path / "prompt.md", base_branch="main"),
            "owner.invalid/repo-backlog",
        )
    assert result.kind == "failed"
    assert "health_failure_record_failed" in caplog.text


# ---------------------------------------------------------------------------
# main() wiring: the check runs every tick and is a pure bypass
# ---------------------------------------------------------------------------

def idle_tick_fake_run() -> FakeRunCommand:
    """A run_command fake for a full `main()` tick with an empty queue."""
    return FakeRunCommand({"gh issue list": "[]"})


def test_main_runs_the_health_check_every_tick(monkeypatch, tmp_path):
    import orbi.runner as runner

    _write_config(tmp_path)
    calls: list[dict] = []

    def recording_health_check(config, *, run_command):
        calls.append(config)
        return []

    monkeypatch.setattr(
        runner_health, "run_health_check", recording_health_check,
    )
    monkeypatch.setattr(seam, "run_command", idle_tick_fake_run())
    assert runner.main(["--config", str(tmp_path / "orbi.toml")]) == 0
    assert len(calls) == 1
    assert calls[0].repo_dir == tmp_path / "orbi"


def test_main_health_check_failure_never_fails_the_tick(
    monkeypatch, tmp_path, caplog,
):
    import orbi.runner as runner

    _write_config(tmp_path)

    def exploding_health_check(config, *, run_command):
        raise RuntimeError("journalctl missing")

    monkeypatch.setattr(
        runner_health, "run_health_check", exploding_health_check,
    )
    monkeypatch.setattr(seam, "run_command", idle_tick_fake_run())
    with caplog.at_level("INFO"):
        assert runner.main(["--config", str(tmp_path / "orbi.toml")]) == 0
    assert "health_check_failed" in caplog.text
    assert "no_ready_issue" in caplog.text


def _write_config(tmp_path: Path) -> None:
    repo_dir = tmp_path / "orbi"
    repo_dir.mkdir()
    (tmp_path / "prompts").mkdir()
    for name in ("prompt.md", "prompt_review.md"):
        (tmp_path / "prompts" / name).write_text("prompt", encoding="utf-8")
    (tmp_path / "orbi.toml").write_text(
        'source_repos = ["owner/repo"]\n'
        f'repo_dir = "{repo_dir}"\n',
        encoding="utf-8",
    )


def test_count_crashes_counts_unparseable_clock_lines_conservatively():
    # A crash-shaped line whose clock (or unit) cannot be parsed must
    # still count: dedupe can never be allowed to hide a real crash.
    no_clock = (
        "host systemd[1015]: orbi@1.service: Main process exited, "
        "code=exited, status=1/FAILURE"
    )
    no_unit = (
        "Sep 04 11:50:00 host systemd[1015]: orbi.service: Failed with "
        "result 'exit-code'."
    )
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": f"{no_clock}\n{no_unit}\n",
        "journalctl --user -u orbi@2.service": "",
    })
    assert runner_health.count_crashes(fake, max_concurrency=1) == 2


def test_save_health_state_tmp_is_pid_scoped(tmp_path, monkeypatch):
    """Issue #710 (R5): the atomic-write tmp name must be pid-scoped.
    The old shared `health.tmp` let two instances save concurrently onto
    the same tmp inode — interleaved truncate/write tore the JSON and
    the read side then silently reset every alert/counter."""
    captured = {}

    def fake_replace(self, target):
        captured["tmp"] = self
        raise RuntimeError("stop before the rename")

    monkeypatch.setattr("pathlib.Path.replace", fake_replace)
    with pytest.raises(RuntimeError):
        runner_health.save_health_state(tmp_path / "health.json", {"a": 1})
    assert captured["tmp"].name.startswith("health.json.")
    assert captured["tmp"].name.endswith(".tmp")
    # NOT the shared suffix name two instances would collide on.
    assert captured["tmp"] != tmp_path / "health.tmp"


def test_record_pickup_blocks_behind_a_busy_health_lock(tmp_path):
    """Issue #710 (R6): record_pickup's read-modify-write takes the leaf
    lock — while another instance holds it, the record WAITS instead of
    racing (the unlocked RMW is exactly the mechanism behind the false
    stale_pickup alarm)."""
    (tmp_path / ".orbi").mkdir(exist_ok=True)
    path = runner_health.health_state_path(tmp_path)
    lock_fd = os.open(str(runner_health._lock_path(path)),
                      os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)  # a foreign instance holds it
    done: list[bool] = []
    thread = threading.Thread(
        target=lambda: (runner_health.record_pickup(tmp_path), done.append(True)),
    )
    thread.start()
    try:
        time.sleep(0.4)
        assert done == [], "record_pickup must wait for the lock"
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        thread.join(timeout=5)
        os.close(lock_fd)
    assert done == [True]
    state = runner_health.load_health_state(path)
    assert state["last_pickup_ts"] is not None


def test_run_health_check_skips_when_the_lock_stays_busy(
    tmp_path, monkeypatch,
):
    """Issue #710: a lock held by another instance skips this tick's
    check (documented pure bypass, same semantics as a check failure) —
    no journal/gh command may run, nothing may be recorded."""
    (tmp_path / ".orbi").mkdir(exist_ok=True)
    path = runner_health.health_state_path(tmp_path)
    lock_fd = os.open(str(runner_health._lock_path(path)),
                      os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    try:
        monkeypatch.setattr(health_state, "HEALTH_LOCK_TIMEOUT_S", 0.2)
        probe = Mock(side_effect=AssertionError("must not run any command"))
        alerts = runner_health.run_health_check(
            make_config(tmp_path), run_command=probe,
        )
        assert alerts == []
        probe.assert_not_called()
    finally:
        os.close(lock_fd)


def test_repeated_failure_alert_retries_when_the_comment_fails(tmp_path):
    """The dedup key must be recorded only AFTER the alert comment ships:
    the state is saved unconditionally in the finally block, so a failed
    `gh issue comment` (one network blip, one 5xx) would otherwise burn
    the key and the escalation comment would never be re-sent — the
    loudest moment (threshold reached) silently loses its only signal."""
    write_state(tmp_path, {
        "runs": [
            run_entry(REPO, 41, "00000001", "fp1"),
            run_entry(REPO, 41, "00000002", "fp1"),
            run_entry(REPO, 41, "00000003", "fp1"),
        ],
        "last_pickup_ts": time.time(), "alerted": [],
    })
    failing = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
        "gh issue comment": CalledProcessError(1, "gh"),
    })
    with pytest.raises(CalledProcessError):
        runner_health.run_health_check(
            make_config(tmp_path), run_command=failing,
        )
    persisted = json.loads(
        runner_health.health_state_path(tmp_path).read_text(
            encoding="utf-8",
        ),
    )
    assert persisted["alerted"] == [], (
        "a failed ship must not burn the dedup key"
    )
    retrying = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
    })
    alerts = runner_health.run_health_check(
        make_config(tmp_path), run_command=retrying,
    )
    assert alerts == [f"repeated_failure:{REPO}#41"]
    assert len(retrying.commands("gh issue comment")) == 1


def test_repeated_failure_alert_still_dedups_after_a_successful_ship(
        tmp_path):
    write_state(tmp_path, {
        "runs": [
            run_entry(REPO, 41, "00000001", "fp1"),
            run_entry(REPO, 41, "00000002", "fp1"),
            run_entry(REPO, 41, "00000003", "fp1"),
        ],
        "last_pickup_ts": time.time(), "alerted": [],
    })
    healthy = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
    })
    assert runner_health.run_health_check(
        make_config(tmp_path), run_command=healthy,
    ) == [f"repeated_failure:{REPO}#41"]
    assert runner_health.run_health_check(
        make_config(tmp_path), run_command=healthy,
    ) == []
    assert len(healthy.commands("gh issue comment")) == 1


def test_health_github_calls_pass_timeout_via_run_command(tmp_path):
    """The gh calls in runner_health must not shell out to the GNU
    `timeout` binary: macOS (#851/#894) has no such binary (coreutils
    installs `gtimeout`), so every alert path dies with FileNotFoundError
    before reaching gh, swallowed as one `health_check_failed` log line.
    The bound travels through run_command's `timeout=` parameter instead
    (subprocess-native, portable)."""
    write_state(tmp_path, {
        "runs": [
            run_entry(REPO, 41, "00000001", "fp1"),
            run_entry(REPO, 41, "00000002", "fp1"),
            run_entry(REPO, 41, "00000003", "fp1"),
        ],
        "last_pickup_ts": time.time(), "alerted": [],
    })
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
    })
    alerts = runner_health.run_health_check(
        make_config(tmp_path), run_command=fake,
    )
    assert alerts == [f"repeated_failure:{REPO}#41"]
    gh_calls = fake.commands("gh issue")
    assert gh_calls, "the alert path must reach gh"
    for call in gh_calls:
        assert call[0] != "timeout", (
            "GNU `timeout` is hardcoded as argv[0]; macOS has none"
        )
    timed = fake.kwargs_for("gh issue")
    assert timed
    for _, kwargs in timed:
        assert kwargs.get("timeout") == runner_health.GH_TIMEOUT_SECONDS


def test_create_health_issue_passes_timeout_via_run_command():
    fake = FakeRunCommand({
        "in:body": "[]",
    })
    url = runner_health.create_health_issue(
        ORBI_REPO, "crash_loop", "detail", run_command=fake,
    )
    assert url is None
    commands = fake.commands("gh issue")
    assert fake.commands("gh issue list")
    assert fake.commands("gh issue create")
    for call, kwargs in fake.kwargs_for("gh issue"):
        assert call[0] != "timeout"
        assert kwargs.get("timeout") == runner_health.GH_TIMEOUT_SECONDS


def test_orbi_repo_from_deploy_home_passes_timeout_via_run_command(tmp_path):
    fake = FakeRunCommand({})
    runner_health.orbi_repo_from_deploy_home(tmp_path, run_command=fake)
    git_calls = fake.commands("git")
    assert git_calls
    for call, kwargs in fake.kwargs_for("git"):
        assert call[0] != "timeout"
        assert kwargs.get("timeout") == 30


# Issue #2309: the stale-pickup check judges QUEUED work through the claim's
# ready scan, so the scan carries the repository's RESOLVED claim label — and
# a malformed policy file fails open to the host value, exactly like the claim.
@pytest.mark.parametrize(("policy_text", "queue_label"), [
    ('dispatch_label = "ship"\n', "ship"),
    # A rejected policy (Issue #2309: a reserved label) fails open to the
    # host value; the claim then blocks the Issue with the readable reason.
    ('dispatch_label = "p0"\n', "ai-ready"),
])
def test_stale_pickup_counts_the_repositorys_resolved_queue_label(
    tmp_path, patch_seam, policy_text, queue_label,
):
    """Issue #2309: the stale-pickup check counts QUEUED work, so it reads
    the repository's resolved claim label — a custom `dispatch_label`
    repository is judged against its own queue, never the host default."""
    stale_pickup_state(tmp_path)
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
        **origin_route(),
        "contents/.github/orbi.toml": json.dumps({
            "sha": "x" * 40,
            "content": base64.b64encode(policy_text.encode()).decode(),
        }),
        # The queued ticket carries the repository's OWN queue label.
        CLAIM_SCAN_NEEDLE: json.dumps(
            [queue_issue(7, labels=(queue_label,))],
        ),
        'in:body "orbi-health-fingerprint=': "[]",
    })
    alerts, _config = run_checked_stale_pickup(tmp_path, patch_seam, fake)
    assert alerts == ["stale_pickup"]
    # Every ready scan reads the repository's own queue label.
    queue_reads = [
        call for call in fake.calls
        if call[:3] == ["gh", "issue", "list"]
        and CLAIM_SCAN_NEEDLE in " ".join(call)
    ]
    assert queue_reads
    for call in queue_reads:
        search = call[call.index("--search") + 1]
        assert f"label:{queue_label}" in search, search


# ---------------------------------------------------------------------------
# Issue #2663: an unclaimable queue is idle, not a stale pickup
# ---------------------------------------------------------------------------

# The four queues of the ticket: the scenario, the config it runs with, the
# ready queue, and whether the claim would pick a ticket from it.
READY_QUEUES = [
    ("blocked", {}, [queue_issue(7, blockers=[8])], False),
    ("epic", {}, [queue_issue(7, labels=("ai-ready", "ai-epic"))], False),
    ("outside_active_milestone", {"active_milestone": "v1.0"},
     [queue_issue(9, milestone="v2.0")], False),
    ("claimable", {}, [queue_issue(7)], True),
]


def test_stale_pickup_ignores_a_queue_of_blocked_tickets(
    tmp_path, patch_seam, caplog,
):
    """The #2660 scene: every queued ticket waits on an open blocker (a
    blockedBy chain whose head waits for a human merge). The Runner is
    healthy and idle — the old label-only read alarmed the opposite."""
    stale_pickup_state(tmp_path)
    fake = stale_queue_fake(queue=[queue_issue(7, blockers=[8])])
    with caplog.at_level("INFO"):
        alerts, _config = run_checked_stale_pickup(
            tmp_path, patch_seam, fake,
        )
    assert alerts == []
    assert fake.commands("gh issue create") == []
    assert "health_degraded" not in caplog.text
    assert "health_check_queue_empty" in caplog.text
    # The observer read claims nothing: no `picked` line for a ticket the
    # tick will not claim.
    assert "picked" not in caplog.text


def test_stale_pickup_ignores_a_queue_holding_only_an_epic(
    tmp_path, patch_seam, caplog,
):
    """An Epic is never claimed (the ai-epic label), so a queue holding only
    one has nothing claimable: idle, no alarm."""
    stale_pickup_state(tmp_path)
    fake = stale_queue_fake(
        queue=[queue_issue(7, labels=("ai-ready", "ai-epic"))],
    )
    with caplog.at_level("INFO"):
        alerts, _config = run_checked_stale_pickup(
            tmp_path, patch_seam, fake,
        )
    assert alerts == []
    assert fake.commands("gh issue create") == []
    assert "health_degraded" not in caplog.text
    assert "picked" not in caplog.text


def test_stale_pickup_ignores_ready_tickets_outside_the_active_milestone(
    tmp_path, patch_seam, caplog,
):
    """With an `active_milestone` configured, a ready ticket of another
    Milestone is outside the claim scope: the scans never return it, and the
    one unscoped scan (external takeover) rejects it for the missing marker."""
    stale_pickup_state(tmp_path)
    fake = stale_queue_fake(
        queue=[queue_issue(9, milestone="v2.0")],
        active_milestone="v1.0",
    )
    with caplog.at_level("INFO"):
        alerts, _config = run_checked_stale_pickup(
            tmp_path, patch_seam, fake, active_milestone="v1.0",
        )
    assert alerts == []
    assert fake.commands("gh issue create") == []
    assert "health_degraded" not in caplog.text
    # The ordinary scans carried the Milestone scope in the query itself.
    assert fake.commands('milestone:"v1.0"')
    assert "picked" not in caplog.text


@pytest.mark.parametrize(
    ("case", "config_kwargs", "queue", "claimable"), READY_QUEUES,
    ids=[case[0] for case in READY_QUEUES],
)
def test_stale_pickup_and_orbi_status_agree_on_readiness(
    tmp_path, patch_seam, case, config_kwargs, queue, claimable,
):
    """Issue #2663: the health check asks the SAME ready decision `orbi
    status` reads (#1773), so the same queue gets the same answer."""
    stale_pickup_state(tmp_path)
    fake = stale_queue_fake(
        queue=queue, active_milestone=config_kwargs.get("active_milestone"),
    )
    alerts, config = run_checked_stale_pickup(
        tmp_path, patch_seam, fake, **config_kwargs,
    )
    assert ("stale_pickup" in alerts) is claimable
    ready = cli_status.ready_issue(REPO, config)
    assert (ready is not None) is claimable


def test_tick_with_a_queue_of_blocked_tickets_files_no_alert(
    patch_seam, tmp_path, caplog,
):
    """The operator path (#2660): one Runner tick on a deployment whose whole
    queue waits on an open blocker files no health alert and stays idle."""
    import orbi.runner as runner

    _write_config(tmp_path)
    stale_pickup_state(tmp_path / "orbi")
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
        "/contents/": json.dumps({}),
        # The claim's scans see the blocked ticket; every other Issue list
        # (ticket commands, milestone checks) is idle.
        CLAIM_SCAN_NEEDLE: json.dumps([queue_issue(7, blockers=[8])]),
        **origin_route(),
        # The pre-#2663 health read: its own queue-label query DID see the
        # blocked ticket, which is what raised the false alarm.
        "--label ai-ready": json.dumps([queue_issue(7, blockers=[8])]),
        "gh issue list": "[]",
    })
    patch_seam(fake)
    with caplog.at_level("INFO"):
        assert runner.main(["--config", str(tmp_path / "orbi.toml")]) == 0
    assert fake.commands("gh issue create") == []
    assert fake.commands("--label ai-ready") == []
    assert "health_degraded" not in caplog.text
    assert "no_ready_issue" in caplog.text


def test_tick_claiming_first_ticket_after_quiet_period_does_not_alarm(
    monkeypatch, patch_seam, tmp_path, caplog,
):
    """Issue #2726: a queue that sat longer than the stale threshold, then
    got one eligible ticket claimed by the SAME tick, is not a stale pickup:
    no health_degraded check=stale_pickup and no alert Issue."""
    import orbi.runner as runner

    _write_config(tmp_path)
    stale_pickup_state(tmp_path / "orbi")
    fake = stale_queue_fake(queue=[queue_issue(7)])
    fake.routes["gh issue list"] = "[]"
    patch_seam(fake)
    monkeypatch.setattr(
        runner, "process_issue",
        lambda *args, **kwargs: runner.IssueResult(
            "pr", "https://github.com/owner/repo/pull/7",
        ),
    )
    with caplog.at_level("INFO"):
        assert runner.main(["--config", str(tmp_path / "orbi.toml")]) == 0
    assert fake.commands("gh issue create") == []
    assert "health_degraded check=stale_pickup" not in caplog.text


def test_tick_pickup_record_failure_is_bypass(
    monkeypatch, patch_seam, tmp_path, caplog,
):
    """Issue #266/#2726: a health-state write failure at pickup never
    fails the tick."""
    import orbi.runner as runner

    _write_config(tmp_path)
    stale_pickup_state(tmp_path / "orbi")
    fake = stale_queue_fake(queue=[queue_issue(7)])
    fake.routes["gh issue list"] = "[]"
    patch_seam(fake)
    monkeypatch.setattr(
        runner, "process_issue",
        lambda *args, **kwargs: runner.IssueResult(
            "pr", "https://github.com/owner/repo/pull/7",
        ),
    )
    monkeypatch.setattr(
        runner_health, "record_pickup",
        lambda repo_dir: (_ for _ in ()).throw(
            RuntimeError("state dir read-only"),
        ),
    )
    with caplog.at_level("INFO"):
        assert runner.main(["--config", str(tmp_path / "orbi.toml")]) == 0
    assert "health_pickup_record_failed" in caplog.text


def test_tick_failed_claim_of_eligible_ticket_still_alarms_stale_pickup(
    monkeypatch, patch_seam, tmp_path, caplog,
):
    """Issue #2726: an eligible Issue that stays unclaimed because its claim
    failed still emits stale_pickup and files the deduplicated alert."""
    import orbi.runner as runner

    _write_config(tmp_path)
    stale_pickup_state(tmp_path / "orbi")
    fake = stale_queue_fake(queue=[queue_issue(7)])
    fake.routes["gh issue list"] = "[]"
    patch_seam(fake)
    monkeypatch.setattr(
        runner, "process_issue",
        lambda *args, **kwargs: runner.IssueResult("failed", None),
    )
    with caplog.at_level("INFO"):
        assert runner.main(["--config", str(tmp_path / "orbi.toml")]) == 0
    assert "health_degraded check=stale_pickup" in caplog.text
    assert len(fake.commands("gh issue create")) == 1


def test_tick_unclaimed_eligible_ticket_after_quiet_period_still_alarms(
    monkeypatch, patch_seam, tmp_path, caplog,
):
    """Issue #2726: when the tick picks nothing while an eligible Issue
    waits, stale_pickup still fires and files the alert Issue."""
    import orbi.claim as claim
    import orbi.runner as runner

    _write_config(tmp_path)
    stale_pickup_state(tmp_path / "orbi")
    fake = stale_queue_fake(queue=[queue_issue(7)])
    fake.routes["gh issue list"] = "[]"
    patch_seam(fake)
    monkeypatch.setattr(
        claim, "pick_next_delivery", lambda *args, **kwargs: None,
    )
    with caplog.at_level("INFO"):
        assert runner.main(["--config", str(tmp_path / "orbi.toml")]) == 0
    assert "health_degraded check=stale_pickup" in caplog.text
    assert len(fake.commands("gh issue create")) == 1


def test_tick_empty_queue_after_quiet_period_logs_queue_empty(
    patch_seam, tmp_path, caplog,
):
    """Issue #2726: an empty queue keeps logging health_check_queue_empty and
    never files an alert."""
    import orbi.runner as runner

    _write_config(tmp_path)
    stale_pickup_state(tmp_path / "orbi")
    fake = stale_queue_fake(queue=[])
    fake.routes["gh issue list"] = "[]"
    patch_seam(fake)
    with caplog.at_level("INFO"):
        assert runner.main(["--config", str(tmp_path / "orbi.toml")]) == 0
    assert "health_check_queue_empty" in caplog.text
    assert "health_degraded" not in caplog.text
    assert fake.commands("gh issue create") == []
