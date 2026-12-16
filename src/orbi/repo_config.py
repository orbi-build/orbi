#!/usr/bin/env python3
"""Repository-level config-as-code.

A repository may carry a delivery-policy file at ``.github/orbi.toml`` on its
**default branch**. At claim time the Runner reads it through the GitHub
contents API (never the task branch, never the local worktree) and applies
its whitelisted policy keys **per key** over the host ``orbi.toml``
(delivery decision D3): the repository file wins for the keys it declares,
the host config fills in every key it omits, and there is no whole-file
override.

Only delivery-policy keys are allowed (decision D2). Identity and security
keys — everything that routes credentials or crosses repositories — are
permanently host-only: a repository file that carries one fails the claim
fast with the offending key names. Any other unrecognized key is ignored
with a warning (Issue #1329), because the reading engine is often older
than the code that wrote the file — a new policy key must be safe for an
older engine to ignore. This module owns the strict schema, the
pure per-key merge/diff helpers and the `gh api` read; the decision to block
a claim lives in the claim loop in ``runner.main``.

The read is deliberately fail-open: a repository with no such file (404)
and an API/network failure both degrade to the host config — the safe
direction, because host-only keys can never be reached through it.
"""
from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Callable

from orbi import tick_reads
from orbi.journal import run_command
from orbi.repo_config_read import (
    HOST_ONLY_KEYS,  # noqa: F401 - re-exported schema surface
    LEGACY_IGNORED_KEYS,  # noqa: F401
    MAX_REPO_CONFIG_BYTES,  # noqa: F401
    MAX_REPO_CONTEXT_BYTES,  # noqa: F401
    POLICY_KEYS,  # noqa: F401
    REPO_CONFIG_PATH,
    RepoConfigError,
    RepoConfigRead,
    RepoPolicy,
    parse_repo_config,  # noqa: F401
    read_repo_config_at as _read_repo_config_at,
    read_repo_config_state,
)

if TYPE_CHECKING:
    # Annotation-only: `orbi.runner` imports this module at runtime, so a
    # real import here would be circular.
    from orbi.config import RunnerConfig


def resolve_policy(config: RunnerConfig, policy: RepoPolicy) -> RunnerConfig:
    """Apply a validated repository policy over the host config (D3).

    Per key, never whole-file: only a policy key the repository file
    declares overrides the corresponding host value. `context_files` is
    additive under a separate field (`repo_context_files`) because the
    host entries are already-resolved absolute paths; the repository
    entries stay repository-relative and are resolved against the task
    worktree in `run_pi`.
    """
    return dataclasses.replace(
        config,
        base_branch=(
            policy.base_branch
            if policy.base_branch is not None
            else config.base_branch
        ),
        active_milestone=(
            policy.active_milestone
            if policy.active_milestone is not None
            else config.active_milestone
        ),
        auto_next_milestone=(
            policy.auto_next_milestone
            if policy.auto_next_milestone is not None
            else config.auto_next_milestone
        ),
        repo_context_files=(
            policy.context_files
            if policy.context_files is not None
            else config.repo_context_files
        ),
        dispatch_label=(
            policy.dispatch_label
            if policy.dispatch_label is not None
            else config.dispatch_label
        ),
        steering_enabled=(
            policy.steering_enabled
            if policy.steering_enabled is not None
            else config.steering_enabled
        ),
        steering_poll_seconds=(
            policy.steering_poll_seconds
            if policy.steering_poll_seconds is not None
            else config.steering_poll_seconds
        ),
        steering_max_rounds=(
            policy.steering_max_rounds
            if policy.steering_max_rounds is not None
            else config.steering_max_rounds
        ),
        clarify_thin_tickets=(
            policy.clarify_thin_tickets
            if policy.clarify_thin_tickets is not None
            else config.clarify_thin_tickets
        ),
        # Issue #1660: the repository's explicit language wins per key; an
        # absent repository key inherits the host value (never a copy of
        # the default).
        message_language=(
            policy.message_language
            if policy.message_language is not None
            else config.message_language
        ),
    )


def _format_value(value: object) -> str:
    if value is None:
        return "(none)"
    if isinstance(value, (list, tuple)):
        return ",".join(str(item) for item in value) or "(none)"
    return str(value)


def policy_diff(old: RepoPolicy | None, new: RepoPolicy) -> str | None:
    """Compact `key=old->new` summary of the changed policy keys.

    ``None`` when no effective policy key changed (the file sha may still
    differ, e.g. a comment-only edit). Spaces are allowed here: the
    summary is rendered as its own comment field, never spliced into the
    space-separated `run_info`. The `sha` and `ignored_keys` fields are
    the file version and the read observation, not policy keys, and never
    appear.
    """
    parts = []
    for field in sorted(
        item.name for item in dataclasses.fields(RepoPolicy)
        if item.name not in ("sha", "ignored_keys")
    ):
        old_value = getattr(old, field) if old is not None else None
        new_value = getattr(new, field)
        if old_value != new_value:
            parts.append(
                f"{field}={_format_value(old_value)}"
                f"->{_format_value(new_value)}"
            )
    return " ".join(parts) if parts else None


def repo_config_audit(sha: str | None, policy: RepoPolicy, *,
                      previous_sha: str | None,
                      previous_policy: RepoPolicy | None) -> dict:
    """The D4 change-visibility fields for the run comment.

    Always carries nothing (the caller adds `repo_config: <sha>` to the
    run info). A key this engine did not know lands as
    `repo_config_ignored` (Issue #1329). When the previous run recorded a
    different sha, adds the `repo_config_changed` marker and, when the
    previous content was readable, the effective policy diff summary.
    """
    fields: dict = {}
    if policy.ignored_keys:
        fields["repo_config_ignored"] = ",".join(policy.ignored_keys)
    if not previous_sha or previous_sha == sha:
        return fields
    fields["repo_config_changed"] = f"{previous_sha}..{sha}"
    diff = policy_diff(previous_policy, policy)
    if diff:
        fields["repo_config_diff"] = diff
    return fields


def _policy_from_read(read: RepoConfigRead, *,
                       strict: bool = False) -> RepoPolicy | None:
    """The Runner's fail-open view of one structured policy read."""
    if read.state == "file":
        return read.policy
    if read.state == "absent":
        return None
    if (
        read.state == "invalid" or read.raises
        or (strict and read.strict_raises)
    ):
        raise RepoConfigError(read.reason)
    return None


def read_repo_config(repo: str, *, path: str = REPO_CONFIG_PATH,
                     run_command: Callable[..., str],
                     strict: bool = False) -> RepoPolicy | None:
    """Read `<repo>@<default-branch>` `path` through the contents API.

    Returns the validated :class:`RepoPolicy` with the file's blob sha
    bound, or `None` when the repository has no such file (the 404) or
    the read failed for any other transport reason. A file that exists
    but violates the schema raises :class:`RepoConfigError` — the caller
    blocks the claim.

    The 404 is the designed no-op (a `None` return, not a failure): the
    read passes `failure_log_level=logging.DEBUG` so `run_command`'s
    generic `command_failed` line never reaches the INFO journal, and this
    handler owns the real outcome — silent for the 404, an ERROR carrying
    the command output for any other failure.
    """
    return _policy_from_read(
        read_repo_config_state(
            repo, path=path, run_command=run_command, strict=strict,
        ),
        strict=strict,
    )


def read_repo_config_at(repo: str, sha: str, *, path: str = REPO_CONFIG_PATH,
                        run_command: Callable[..., str]) -> RepoPolicy | None:
    """Read the policy of a previous run's config blob for the D4 diff.

    Uses the git blobs API (`/git/blobs/{sha}`), which accepts the file
    blob sha recorded on the previous run comment. Best-effort: any read
    or parse failure returns `None` so the change is still reported, just
    without the diff summary.
    """
    return _read_repo_config_at(
        repo, sha, path=path, run_command=run_command,
    )


def validate_context_file(worktree, relative: str, *,
                          source: str = REPO_CONFIG_PATH):
    """Resolve one repository `context_files` entry inside the worktree.

    Existence and the size cap are enforced before injection (D2); a
    missing or oversized file raises :class:`RepoConfigError`, which the
    run's failure path reports with the concrete path.
    """
    path = worktree / relative
    if not path.is_file():
        raise RepoConfigError(
            f"{source}: context_files entry {relative!r} does not exist in "
            "the delivery worktree"
        )
    size = path.stat().st_size
    if size > MAX_REPO_CONTEXT_BYTES:
        raise RepoConfigError(
            f"{source}: context_files entry {relative!r} is too large "
            f"({size} bytes > {MAX_REPO_CONTEXT_BYTES})"
        )
    return path


def merged_repo_language(config: RunnerConfig, source_repo: str) -> str:
    """The effective message language of one source repo (Issue #1687).

    The repository's `.github/orbi.toml` wins per key; an absent file
    falls back to the host value. Claim-time comments are written before
    `runner.main` merges the policy, so they resolve it here with the
    same fail-open read the claim scans use (a malformed file falls back
    to the host language -- the claim itself then blocks the Issue).
    """
    try:
        policy = load_repo_policy(config, source_repo)
    except RepoConfigError:
        policy = None
    if policy is None:
        return config.message_language
    return resolve_policy(config, policy).message_language


def repository_config_path(config: RunnerConfig, source_repo: str) -> str:
    """The repository config path of one source repo.

    The optional `[[repositories]].config_path` wins when its `github`
    entry matches the source repo; otherwise the single default location
    `.github/orbi.toml` applies.
    """
    for repo in config.repositories:
        if repo.get("github") == source_repo:
            return repo.get("config_path", REPO_CONFIG_PATH)
    return REPO_CONFIG_PATH


def load_repo_policy(config: RunnerConfig,
                     source_repo: str,
                     *, strict: bool = False) -> RepoPolicy | None:
    """Read and validate one source repo's policy file.

    Returns the validated :class:`RepoPolicy` with the file's blob sha
    bound, or `None` when the repository has no policy file. A
    malformed/forbidden file raises :class:`RepoConfigError` — the caller
    fails the claim fast. A tick reads the file once
    (:func:`orbi.tick_reads.once`, Issue #2218).
    """
    return _policy_from_read(
        load_repo_policy_state(config, source_repo, strict=strict),
        strict=strict,
    )


def load_repo_policy_state(config: RunnerConfig,
                           source_repo: str, *,
                           strict: bool = False) -> RepoConfigRead:
    """The structured policy read of one source repo (Issue #2692).

    `orbi config` reports the read's state (file / absent / read_failed /
    invalid) while the Runner reads the same cached outcome through
    `load_repo_policy`; one tick (or one status cycle) pays one read.
    """
    key = (source_repo, repository_config_path(config, source_repo))
    return tick_reads.once(key, lambda: read_repo_config_state(
        source_repo, path=key[1], run_command=run_command, strict=strict,
    ))
