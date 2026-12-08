"""The machine-local delivery-insights verdict cache (Issue #2603).

Verdicts live under `<deploy_home>/.orbi/insights/` so one delivery is
judged once. The cache is a pure convenience: a missing or corrupt file is
treated as an empty cache (the last 4 weeks are judged again), never as a
failure that blocks the insight. A write is atomic, so an interrupted run
cannot leave half a JSON document behind.

The failure counter is part of the same record: a session failure is
retried on a later run, and the third failure is recorded as `unclear`
and never retried.
"""
from __future__ import annotations

import json
from pathlib import Path

CACHE_VERSION = 1


def cache_dir(deploy_home: Path) -> Path:
    return Path(deploy_home) / ".orbi" / "insights"


def cache_path(deploy_home: Path, repo: str) -> Path:
    return cache_dir(deploy_home) / f"{repo.replace('/', '-')}.json"


def session_dir(deploy_home: Path, repo: str) -> Path:
    return cache_dir(deploy_home) / "sessions" / repo.replace("/", "-")


def load(path: Path) -> dict:
    """Return the cache, or an empty one when it is missing/corrupt."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {"version": CACHE_VERSION, "deliveries": {}}
    if (not isinstance(data, dict)
            or not isinstance(data.get("deliveries"), dict)):
        return {"version": CACHE_VERSION, "deliveries": {}}
    data.setdefault("version", CACHE_VERSION)
    return data


def save(path: Path, data: dict) -> None:
    """Write the cache atomically; a replaced file is never half-written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )
    temporary.replace(path)
