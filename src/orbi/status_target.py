"""The status view's safer activity-target path rule (Issue #2692 split)."""
from __future__ import annotations

import os
from pathlib import Path

from orbi.progress_summary import safe_target as shared_safe_target


def safe_target(worktree: Path, raw: object, *,
                exclude_paths: frozenset[str] = frozenset()) -> str | None:
    """Return a repository-relative safe activity target, or null.

    The shared path policy, not a second copy of it: the containment
    rule, the internal `RUNNER_RUNTIME_EXCLUDES` paths, `.git`
    metadata, the `<`/`>` and control characters and the length cap
    all come from `progress_summary.safe_target`, the single
    implementation the published activity uses. This function keeps the
    stricter rule that `.git` metadata nested in a subdirectory is
    null as well, and adds the configured credential/provider file; the
    known activity kind and time are kept by the caller.
    """
    if isinstance(raw, str):
        raw = raw.strip()
    target = shared_safe_target(worktree, raw)
    if target is None or ".git" in Path(target).parts:
        return None
    if os.path.abspath(os.path.join(str(worktree), target)) in exclude_paths:
        return None
    return target
