"""One source repo's effective config: entry fallback + repository policy.

A source repo's effective configuration is its `[[repositories]]` entry
fallback fused with its `.github/orbi.toml` policy — `orbi.repo_config`
owns that file, its strict schema and the per-key merge;
:func:`resolve_source_base_branch` is the ONE fusion, and every consumer
reads `config.base_branch` from its result instead of re-deriving it from
the raw entry (the raw entry skips the policy layer).

Issue #2396: `dispatch_label` and `active_milestone` have a second reader
family — the claim scans, the idle diagnostics, runner health, `orbi draft`,
`orbi suggest` and the terminal ticket command. :func:`resolve_repo_context`
is their ONE resolution: it reads the repository policy once (fail-open) and
applies the SAME per-key merge, so the two keys cannot be derived twice.
`dispatch_label` is repository-only (`docs/configuration.mdx`): the
repository's value, else the `queue` role in `labels.toml`; the host
`orbi.toml` does not read it. `active_milestone` keeps the host value as its
fallback.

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
import logging
from typing import TYPE_CHECKING

from orbi import delivery_labels
from orbi.journal import event
from orbi.repo_config import (
    RepoConfigError,
    RepoPolicy,
    load_repo_policy,
    resolve_policy,
)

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


def effective_base_branch(config: "RunnerConfig", source_repo: str) -> str:
    """One source repo's effective base branch for the read-only views."""
    try:
        policy = load_repo_policy(config, source_repo)
    except RepoConfigError:
        policy = None
    return resolve_source_base_branch(config, source_repo, policy).base_branch


def resolve_repo_context(
    config: "RunnerConfig | None", source_repo: str,
    active_milestone: str | None, *, strict_policy: bool = False,
) -> tuple[str | None, str, RepoPolicy | None]:
    """One source repo's effective `active_milestone` and `dispatch_label`.

    `active_milestone` is the host fallback of that key (every caller passes
    `config.active_milestone`). `dispatch_label` is repository-only
    (`docs/configuration.mdx`): the repository's resolved value, else the
    `queue` role in `labels.toml` — the host `orbi.toml` never reads it.
    The repository policy wins per key when its file declares it, and
    `repo_config.resolve_policy` owns that precedence — never a second copy
    of it here.

    The read is fail-open and a malformed repository file is journalled and
    ignored (the host keys keep the scan alive): the claim then blocks the
    Issue with the readable reason instead of silently claiming nothing.
    `config is None` is the status/CLI read without a host config: the
    label defaults to the queue role and no policy is read.

    Returns `(active_milestone, dispatch_label, policy)`; the policy is
    `None` when the repository has none (or it failed to load) — the idle
    path needs it to know whether the Milestone is landed in the repository
    file or in the host config.
    """
    if config is None:
        return active_milestone, delivery_labels.queue_label(), None
    try:
        # The strict read is the explain path's own flag: the default
        # claim path calls the loader exactly as before, so the fail-open
        # read (and the seam every existing caller/test stubs) is unchanged.
        policy = (
            load_repo_policy(config, source_repo, strict=True)
            if strict_policy
            else load_repo_policy(config, source_repo)
        )
    except RepoConfigError as exc:
        if strict_policy:
            raise
        event(
            "repo_config_invalid", level=logging.ERROR,
            repo=source_repo, reason=exc,
        )
        policy = None
    host = dataclasses.replace(config, active_milestone=active_milestone)
    effective = host if policy is None else resolve_policy(host, policy)
    return (
        effective.active_milestone,
        delivery_labels.queue_label(effective.dispatch_label),
        policy,
    )
