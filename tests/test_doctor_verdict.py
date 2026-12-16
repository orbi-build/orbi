"""The `orbi doctor` verdict line and exit codes (Issue #2688)."""
import pytest

from orbi.doctor_verdict import doctor_exit_code, verdict_line


def test_healthy_report_ends_with_doctor_ok():
    assert verdict_line(["repo: /x", "unit_drift: clean"]) == "doctor=ok"
    assert doctor_exit_code("repo: /x\ndoctor=ok") == 0


@pytest.mark.parametrize(
    ("lines", "name"),
    [
        (["engine_source: FAILED reason=tag_not_found"], "engine_source"),
        (["deploy_home: DRIFT"], "deploy_home"),
        (["transport: FAILED ssh_unreachable"], "transport"),
        (["unit_drift: DRIFT"], "unit_drift"),
        (["unmanaged_units: 1"], "unmanaged_units"),
        (["source_pool: FAILED repo=o/r"], "source_pool"),
        (["source_pool: INCOMPLETE config=/x"], "source_pool"),
        (["model_provider: NOT CONFIGURED provider_file=/x"], "model_provider"),
        (["cli_source: DRIFT"], "cli_source"),
        (["  merge_gate: FAILED repo=o/r branch=main"], "merge_gate"),
        (["orbi@1.timer: active disabled"], "timer"),
        (["orbi@1.timer: inactive enabled"], "timer"),
        (["orbi@1.timer: failed enabled"], "timer"),
        (["orbi@1.timer:  enabled"], "timer"),
        (["org.orbi.runner.1: inactive disabled"], "timer"),
    ],
)
def test_each_failed_report_state_yields_attention(lines, name):
    verdict = verdict_line(lines)
    assert verdict == f"doctor=attention failed={name}"
    assert doctor_exit_code(f"repo: /x\n{verdict}") == 3


def test_failed_names_follow_table_order_and_appear_once():
    lines = [
        "orbi@1.timer: active disabled",
        "cli_source: DRIFT",
        "model_provider: NOT CONFIGURED",
        "source_pool: FAILED repo=o/r",
        "unmanaged_units: 2",
        "unit_drift: DRIFT",
        "transport: FAILED ssh_unreachable",
        "deploy_home: DRIFT",
        "engine_source: FAILED reason=x",
        "engine_source: FAILED reason=y",
        "  merge_gate: FAILED repo=o/r",
    ]
    assert verdict_line(lines) == (
        "doctor=attention failed=engine_source,deploy_home,transport,"
        "unit_drift,unmanaged_units,source_pool,model_provider,cli_source,"
        "merge_gate,timer"
    )


def test_unknown_merge_gate_alone_is_ok_with_unknown():
    lines = ["  merge_gate: UNKNOWN cannot read target branch"]
    assert verdict_line(lines) == "doctor=ok unknown=merge_gate"
    assert doctor_exit_code(f"{verdict_line(lines)}\n") == 0


def test_unknown_is_appended_to_a_failed_verdict():
    lines = [
        "engine_source: FAILED reason=x",
        "  merge_gate: UNKNOWN cannot read target branch",
    ]
    assert verdict_line(lines) == (
        "doctor=attention failed=engine_source unknown=merge_gate"
    )
    assert doctor_exit_code("doctor=attention failed=engine_source") == 3


def test_not_counted_states_stay_ok():
    lines = [
        "engine_source: DRIFT track=main",
        "deploy_home: clean",
        "unit_drift: clean",
        "unmanaged_units: 0",
        "model_endpoint: provider=x key=Y is not set (file: /x)",
        "notify: missing token",
        "pi: none",
        "journal:",
        "  merge_gate: FAILED in a journal line",
        "  orbi@1.timer: active disabled",
        "  line",
        "orbi@1.service: inactive",
        "orbi-insights@1.timer: inactive",
        "insights_timer: disabled (insights_timer = false)",
        "  merge_gate: PASS repo=o/r branch=main protection readable",
        "org.orbi.runner.1: inactive enabled",
    ]
    assert verdict_line(lines) == "doctor=ok"
