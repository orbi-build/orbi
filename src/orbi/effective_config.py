"""One source repo's effective config: entry fallback + repository policy.

A source repo's effective configuration is its `[[repositories]]` entry
fallback fused with its `.github/orbi.toml` policy — `orbi.repo_config`
owns that file, its strict schema and the per-key merge;
:func:`resolve_source_base_branch` is the ONE fusion, and every consumer
reads `config.base_branch` from its result instead of re-deriving it from
the raw entry (the raw entry skips the policy layer).

Issue #2522 gave it a second consumer outside the dispatch: the human
acceptance gate is asked by BOTH the opened-PR scan and the review round,
and both must judge the same delivery with the same base branch. The
dispatch resolves it in `runner.main` before the round; the scan used to
be handed the host config, so a repository whose policy base branch differs
from the host's made the scan's acceptance checklist diff against the wrong
base. A failed diff is MISSING evidence in column 2, so the scan skipped a
delivery the review round would have reviewed.

This module imports nothing from `orbi.runner` (CONSTITUTION Article 3.3),
so the scan can reach the same one implementation the dispatch uses. It is
not part of `repo_config` because that module is at its Article 3.5
size-ratchet ceiling and may only shrink.
"""
from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING

from orbi.repo_config import RepoPolicy, resolve_policy

if TYPE_CHECKING:
    # Annotation-only: the config domain the fusion is applied to.
    from orbi.config import RunnerConfig


def repository_base_branch(config: "RunnerConfig", source_repo: str) -> str:
    """The fallback base branch of one source repo.

    A repository config that omits `base_branch` falls back to its
    `[[repositories]]` entry's `base_branch` when one matches the source
    repo, else the host `base_branch`.
    """
    for repo in config.repositories:
        if repo.get("github") == source_repo:
            return repo["base_branch"]
    return config.base_branch


def resolve_source_base_branch(config: "RunnerConfig", source_repo: str,
                               policy: RepoPolicy | None) -> "RunnerConfig":
    """Fuse one source repo's base branch unconditionally: the
    `[[repositories]]` entry fallback first, then the repository
    policy's override when a policy file exists. Every consumer
    (dev path AND the release state machine) reads `config.base_branch`
    and must never re-derive it from the raw entry — the raw entry
    skips the policy layer."""
    fused = dataclasses.replace(
        config,
        base_branch=repository_base_branch(config, source_repo),
    )
    if policy is None:
        return fused
    return resolve_policy(fused, policy)
