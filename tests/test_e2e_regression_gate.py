"""The e2e regression gate compares one run with the committed baseline
(Issue #1115): a metric above its baseline value by more than its tolerance
fails, a metric the baseline never recorded (`null`) is skipped, and a run
that compared nothing is not a pass.
"""
import importlib.util
import json
import runpy
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "e2e_regression_gate.py"


def load_tool():
    spec = importlib.util.spec_from_file_location("e2e_regression_gate", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BASELINE = {
    "totals": {
        "review_rounds": {"value": 3, "tolerance": 1},
        "seconds_ready_to_merged": {"value": 1800.0, "tolerance": 300},
        "steering_rounds": {"value": 0, "tolerance": 0},
        "startup_failed_count": {"value": None, "tolerance": 0},
    },
}
INSIDE = {
    "review_rounds": 4,
    "seconds_ready_to_merged": 2100.0,
    "steering_rounds": 0,
    "startup_failed_count": 7,
}


def write(path, data):
    path.write_text(
        data if isinstance(data, str) else json.dumps(data), encoding="utf-8"
    )
    return str(path)


def run(tmp_path, totals, baseline=None):
    new = write(tmp_path / "new.json", {"deliveries": [], "totals": totals})
    base = write(tmp_path / "baseline.json", baseline or BASELINE)
    return load_tool().main(["gate", new, base])


def test_numbers_inside_tolerance_exit_zero_and_report_each_metric(
    tmp_path, capsys,
):
    assert run(tmp_path, INSIDE) == 0
    out = capsys.readouterr().out
    assert "review_rounds: new 4 <= baseline 3 + tolerance 1" in out
    assert "e2e regression gate passed: 3 compared, 1 skipped" in out


def test_review_rounds_one_above_tolerance_exits_one_and_names_the_metric(
    tmp_path, capsys,
):
    assert run(tmp_path, {**INSIDE, "review_rounds": 5}) == 1
    out = capsys.readouterr().out
    assert "e2e regression gate FAILED" in out
    assert "review_rounds: new 5 > baseline 3 + tolerance 1" in out
    assert "seconds_ready_to_merged: new" not in out.split("FAILED", 1)[1]


def test_a_null_baseline_value_is_skipped_whatever_the_run_reports(
    tmp_path, capsys,
):
    assert run(tmp_path, {**INSIDE, "startup_failed_count": 999}) == 0
    assert (
        "startup_failed_count: skipped, the baseline recorded no value"
        in capsys.readouterr().out
    )


@pytest.mark.parametrize("value", [None, "4", True])
def test_a_baseline_metric_the_run_did_not_measure_fails(tmp_path, capsys, value):
    totals = {**INSIDE, "review_rounds": value}
    assert run(tmp_path, totals) == 1
    assert "review_rounds: the run reports no number" in capsys.readouterr().out


def test_a_baseline_metric_absent_from_the_run_fails(tmp_path, capsys):
    totals = {name: number for name, number in INSIDE.items()
              if name != "steering_rounds"}
    assert run(tmp_path, totals) == 1
    assert "steering_rounds: the run reports no number" in capsys.readouterr().out


@pytest.mark.parametrize("totals", [
    {},
    {"review_rounds": {"value": None, "tolerance": 1}},
])
def test_a_baseline_that_compares_nothing_is_not_a_pass(tmp_path, capsys, totals):
    assert run(tmp_path, INSIDE, baseline={"totals": totals}) == 1
    assert "compared no metric" in capsys.readouterr().out


@pytest.mark.parametrize("entry", [
    3,
    {"value": 3},
    {"value": 3, "tolerance": None},
    {"value": 3, "tolerance": -1},
    {"value": "3", "tolerance": 1},
    {"value": True, "tolerance": 1},
])
def test_a_malformed_baseline_entry_fails_with_its_name(tmp_path, capsys, entry):
    baseline = {"totals": {"review_rounds": entry}}
    assert run(tmp_path, INSIDE, baseline=baseline) == 1
    assert "review_rounds" in capsys.readouterr().err


@pytest.mark.parametrize("content", ["not json", "[]", '{"totals": []}', "{}"])
def test_an_unreadable_result_file_fails(tmp_path, capsys, content):
    tool = load_tool()
    new = write(tmp_path / "new.json", content)
    base = write(tmp_path / "baseline.json", BASELINE)
    assert tool.main(["gate", new, base]) == 1
    assert tool.main(["gate", base, new]) == 1
    assert tool.main(["gate", str(tmp_path / "missing.json"), base]) == 1
    assert "e2e regression gate:" in capsys.readouterr().err


@pytest.mark.parametrize("arguments", [[], ["one.json"], ["a", "b", "c"]])
def test_the_gate_takes_exactly_two_files(arguments, capsys):
    assert load_tool().main(["gate", *arguments]) == 1
    assert "usage:" in capsys.readouterr().err


def test_script_entrypoint_exits_with_the_gate_result(tmp_path):
    new = write(tmp_path / "new.json", {"totals": {**INSIDE, "review_rounds": 5}})
    base = write(tmp_path / "baseline.json", BASELINE)
    saved = sys.argv
    sys.argv = [str(TOOL), new, base]
    try:
        with pytest.raises(SystemExit) as excinfo:
            runpy.run_path(str(TOOL), run_name="__main__")
    finally:
        sys.argv = saved
    assert excinfo.value.code == 1
