#!/usr/bin/env python3
"""Regression gate for the zero-intervention e2e run (Issue #1115).

A change can keep every test green and still make deliveries worse: more
review rounds, more steering, a longer wait from `ai-ready` to `ai-merged`.
This gate compares one e2e result with the committed baseline and exits
non-zero when a run total exceeds its baseline value by more than its
tolerance.

Both files are JSON objects with a `totals` object. In the result file each
total is a number. In the baseline each total carries its own tolerance:

    {"totals": {"review_rounds": {"value": 3, "tolerance": 1}}}

The gate compares exactly the totals the baseline names:

- `new > value + tolerance` is a regression; the metric is named.
- A baseline `value` of `null` was never recorded; the metric is skipped.
- A baseline metric the run reports no number for fails: an unmeasured
  metric is not a metric that stayed inside tolerance.
- A baseline that compares no metric at all fails for the same reason.

The gate is advisory. It belongs to the release path, prints its result for
a human to decide on, and never runs inside a delivery tick. Moving the
baseline is a separate commit that changes only the baseline file.

Usage: python3 tools/e2e_regression_gate.py <new.json> <baseline.json>
"""
import json
import sys
from pathlib import Path

NAME = "e2e regression gate"


def is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def read_totals(path: str) -> dict:
    """The `totals` object of one result or baseline file."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    totals = data.get("totals") if isinstance(data, dict) else None
    if not isinstance(totals, dict):
        raise ValueError(f"{path}: expected a JSON object with a `totals` object")
    return totals


def baseline_entry(name: str, entry: object) -> tuple[object, float]:
    """The `(value, tolerance)` of one baseline total; value may be None."""
    if not isinstance(entry, dict) or "value" not in entry:
        raise ValueError(
            f"baseline total {name!r} must be an object with `value` and "
            f"`tolerance`, got {entry!r}"
        )
    value, tolerance = entry["value"], entry.get("tolerance")
    if value is not None and not is_number(value):
        raise ValueError(f"baseline total {name!r}: `value` must be a number or null")
    if not is_number(tolerance) or tolerance < 0:
        raise ValueError(
            f"baseline total {name!r}: `tolerance` must be a number >= 0"
        )
    return value, tolerance


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(f"usage: {Path(argv[0]).name} <new.json> <baseline.json>",
              file=sys.stderr)
        return 1
    try:
        new = read_totals(argv[1])
        baseline = {
            name: baseline_entry(name, entry)
            for name, entry in read_totals(argv[2]).items()
        }
    except (OSError, ValueError) as error:
        print(f"{NAME}: {error}", file=sys.stderr)
        return 1

    compared = skipped = 0
    failures: list[str] = []
    for name, (value, tolerance) in baseline.items():
        if value is None:
            skipped += 1
            print(f"  {name}: skipped, the baseline recorded no value")
            continue
        compared += 1
        measured = new.get(name)
        if not is_number(measured):
            failures.append(
                f"{name}: the run reports no number (got {measured!r}); "
                f"baseline {value} + tolerance {tolerance}"
            )
        elif measured > value + tolerance:
            failures.append(
                f"{name}: new {measured} > baseline {value} + tolerance {tolerance}"
            )
        else:
            print(
                f"  {name}: new {measured} <= baseline {value} + "
                f"tolerance {tolerance}"
            )
    if not compared:
        print(
            f"{NAME} FAILED: the baseline compared no metric "
            f"({skipped} skipped); an empty comparison is not a pass"
        )
        return 1
    if failures:
        print(f"{NAME} FAILED:")
        for failure in failures:
            print(f"  {failure}")
        return 1
    print(f"{NAME} passed: {compared} compared, {skipped} skipped")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
