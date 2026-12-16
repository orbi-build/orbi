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

import base64
import dataclasses
import json
import logging
import math
import tomllib
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Callable, cast

from orbi import __version__, gh_response, language, tick_reads
from orbi import delivery_labels
from orbi.journal import event, run_command

if TYPE_CHECKING:
    # Annotation-only: `orbi.runner` imports this module at runtime, so a
    # real import here would be circular.
    from orbi.config import RunnerConfig

# Decision D1: one location, `.github/` (the GitHub automation-config
# convention shared by CODEOWNERS / dependabot.yml / labeler).
REPO_CONFIG_PATH = ".github/orbi.toml"

# A config file larger than this is not a hand-written policy file; it is
# rejected instead of parsed (the contents API also omits `content` for
# files over 1 MiB, which would otherwise silently drop the policy).
MAX_REPO_CONFIG_BYTES = 64 * 1024

# Decision D2 (`context_files`): a repository-relative context file above
# this cap is not injected into the prompt (the file would dominate the
# context window and the run artifacts).
MAX_REPO_CONTEXT_BYTES = 256 * 1024

# Decision D2: the whitelist — the delivery-policy keys a repository
# file may declare. Everything else is rejected.
POLICY_KEYS = (
    "base_branch",
    "active_milestone",
    "auto_next_milestone",
    "context_files",
    "dispatch_label",
    "steering_enabled",
    "steering_poll_seconds",
    "steering_max_rounds",
    "release_confirmation",
    "clarify_thin_tickets",
    # Issue #1660: the repository's explicit message language. It follows
    # the delivery to the repository's default branch, so it is delivery
    # policy (not host-only) -- and its absence inherits the host value.
    language.MESSAGE_LANGUAGE_KEY,
)

# `test_command` left the whitelist — the merge gate reads
# the GitHub Actions check runs and the agent infers the test method
# itself, so the config must not teach it. A file that still declares
# the removed key keeps delivering: it is ignored, never rejected and
# never stored (orbi-cloud / orbi-website still carry the legacy line).
LEGACY_IGNORED_KEYS = frozenset({"test_command"})

# Decision D2: permanently host-only keys (identity/security). These are a
# subset of "every non-whitelist key is rejected"; they are listed so the
# failure names them explicitly (the credential-routing red line).
HOST_ONLY_KEYS = frozenset({
    # cross-repository / workspace identity.
    "source_repos",
    "repo_dir",
    "deploy_home",
    "workspace_root",
    # prompt injection channel.
    "prompt",
    "prompt_review",
    "skills",
    "issue_comments_limit",
    # credential routing (the red line): provider/model/endpoint/keys.
    "pi_provider", "pi_executable",
    "pi_model",
    "pi_thinking",
    "review_pi_provider",
    "review_pi_model",
    "review_pi_thinking",
    "pi_providers",
    "pi_extensions",
    "model_wait_dead_seconds",
    "model_wait_probe_url",
    "model_wait_probe_seconds",
    # host scheduling / transport / recovery semantics.
    "max_concurrency",
    "unit_name",
    "git_transport",
    # Worktree upkeep (reclamation, terminal-failure retention, #2175).
    "worktree_retain_hours",
    "keep_failed_worktrees",
    # Engine source update channel: a deploy-home decision,
    # never a repository policy.
    "engine_source_track",
    "allow_stale_runner",
    "human_review_gate",
    "release_ci_wait_seconds",
    "release_deliveries_wait_seconds",
    "health_alert_repo",
})


class RepoConfigError(ValueError):
    """A repository config file exists but violates the strict schema."""


@dataclasses.dataclass(frozen=True)
class RepoPolicy:
    """The validated repository delivery policy.

    One field per whitelisted ``.github/orbi.toml`` key: a key the
    repository file declares carries its validated value, an omitted key
    stays ``None`` (the host config is the fallback, per key). ``sha`` is
    the blob sha of the file the policy was read from — ``None`` until a
    reader (the contents API or a previous run's blob read) binds it, and
    excluded from :func:`policy_diff` (it is the file's version, not a
    policy key). ``ignored_keys`` carries the keys this engine did not
    know (Issue #1329) and is excluded from :func:`policy_diff` for the
    same reason.
    """

    base_branch: str | None = None
    active_milestone: str | None = None
    auto_next_milestone: bool | None = None
    context_files: tuple[str, ...] | None = None
    dispatch_label: str | None = None
    steering_enabled: bool | None = None
    steering_poll_seconds: float | None = None
    steering_max_rounds: int | None = None
    release_confirmation: bool | None = None
    clarify_thin_tickets: bool | None = None
    message_language: str | None = None
    sha: str | None = None
    ignored_keys: tuple[str, ...] = ()


def parse_repo_config(text: str, *, source: str = REPO_CONFIG_PATH) -> RepoPolicy:
    """Parse and strictly validate one repository policy file.

    Returns the validated :class:`RepoPolicy` (only whitelisted keys,
    validated values). A TOML error, a host-only key or a wrong type
    raises :class:`RepoConfigError` naming the offending key(s) — the
    claim then fails fast with a readable reason (Issue #527
    acceptance). A key in :data:`LEGACY_IGNORED_KEYS` is skipped instead
    of rejected.

    Issue #1329: a key that is neither whitelisted nor host-only is
    ignored with one WARNING journal line naming it and the engine
    version, and lands in ``RepoPolicy.ignored_keys`` for the policy
    audit comment. The file is read by whatever engine version the
    delivery host runs, which is often older than the code that wrote
    the file. Rejecting a newer key deadlocks delivery: the release that
    knows the key cannot ship, because shipping it goes through a claim
    the key blocks. Failing open is safe because every policy key
    defaults to the pre-feature behavior, so a new policy key must stay
    safe for an older engine to ignore.
    """
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise RepoConfigError(f"{source}: invalid TOML: {exc}") from exc
    host_only = sorted(key for key in data if key in HOST_ONLY_KEYS)
    if host_only:
        raise RepoConfigError(
            f"{source}: host-only key(s) are not allowed: "
            + ", ".join(host_only)
        )
    ignored = tuple(sorted(
        key for key in data
        if key not in POLICY_KEYS and key not in LEGACY_IGNORED_KEYS
    ))
    if ignored:
        event(
            "repo_config_keys_ignored", level=logging.WARNING,
            source=source, keys=",".join(ignored), engine_version=__version__,
        )
    values = {
        key: _validate_value(key, data[key], source=source)
        for key in POLICY_KEYS
        if key in data
    }
    # The casts are sound: `_validate_value` enforced the per-key type.
    context_files = values.get("context_files")
    return RepoPolicy(
        base_branch=cast("str | None", values.get("base_branch")),
        active_milestone=cast("str | None", values.get("active_milestone")),
        auto_next_milestone=cast(
            "bool | None", values.get("auto_next_milestone")
        ),
        context_files=(
            tuple(cast("list[str]", context_files))
            if context_files is not None
            else None
        ),
        dispatch_label=cast("str | None", values.get("dispatch_label")),
        steering_enabled=cast("bool | None", values.get("steering_enabled")),
        steering_poll_seconds=cast(
            "float | None", values.get("steering_poll_seconds")
        ),
        steering_max_rounds=cast(
            "int | None", values.get("steering_max_rounds")
        ),
        release_confirmation=cast(
            "bool | None", values.get("release_confirmation")
        ),
        clarify_thin_tickets=cast(
            "bool | None", values.get("clarify_thin_tickets")
        ),
        message_language=cast(
            "str | None", values.get(language.MESSAGE_LANGUAGE_KEY)
        ),
        ignored_keys=ignored,
    )


def _validate_value(key: str, value: object, *, source: str) -> object:
    """Validate one whitelisted value; fail fast with the concrete reason."""
    if key == "steering_enabled":
        if not isinstance(value, bool):
            raise RepoConfigError(f"{source}: steering_enabled must be a boolean")
        return value
    if key == "auto_next_milestone":
        # Issue #1342: the idle auto-advance switch is delivery policy; a
        # boolean so a mistyped string never silently freezes the advance.
        if not isinstance(value, bool):
            raise RepoConfigError(
                f"{source}: auto_next_milestone must be a boolean"
            )
        return value
    if key == "release_confirmation":
        # Issue #856: opt-in per repository — the finished-Milestone
        # release-confirmation notice. A boolean so a mistyped string
        # never silently enables or disables the wait.
        if not isinstance(value, bool):
            raise RepoConfigError(
                f"{source}: release_confirmation must be a boolean"
            )
        return value
    if key == "clarify_thin_tickets":
        # Issue #1088: the thin-ticket clarification gate is opt-in per
        # repository — a boolean so a mistyped string never silently
        # turns the gate on or off.
        if not isinstance(value, bool):
            raise RepoConfigError(
                f"{source}: clarify_thin_tickets must be a boolean"
            )
        return value
    if key == language.MESSAGE_LANGUAGE_KEY:
        # A bad repository value blocks the claim like every other invalid
        # policy value (the claim's fail-fast precondition path), while the
        # message keeps the host wording: file, key, value, allowed values.
        try:
            return language.normalize_language(value, source=source)
        except language.LanguageError as exc:
            raise RepoConfigError(str(exc)) from exc
    if key == "steering_poll_seconds":
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise RepoConfigError(
                f"{source}: steering_poll_seconds must be a positive finite number"
            )
        return float(value)
    if key == "steering_max_rounds":
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < 0
        ):
            raise RepoConfigError(
                f"{source}: steering_max_rounds must be a non-negative integer"
            )
        return value
    if key == "context_files":
        if not isinstance(value, list) or not value:
            raise RepoConfigError(
                f"{source}: context_files must be a non-empty array of "
                "repository-relative paths"
            )
        paths: list[str] = []
        for index, item in enumerate(value):
            if not isinstance(item, str) or not item:
                raise RepoConfigError(
                    f"{source}: context_files[{index}] must be a non-empty "
                    "string"
                )
            if item.startswith("/") or PurePosixPath(item).is_absolute():
                raise RepoConfigError(
                    f"{source}: context_files[{index}] must be a "
                    f"repository-relative path, got {item!r}"
                )
            if ".." in PurePosixPath(item).parts:
                raise RepoConfigError(
                    f"{source}: context_files[{index}] must stay inside the "
                    f"repository, got {item!r}"
                )
            paths.append(item)
        return paths
    if not isinstance(value, str) or not value:
        raise RepoConfigError(
            f"{source}: {key} must be a non-empty string"
        )
    if key == "dispatch_label" and value in (
            (delivery_labels.LIFECYCLE_STATES | delivery_labels.NON_LIFECYCLE_LABELS) - {delivery_labels.READY_LABEL}):
        # Issue #2309 + #2347: every role comes from labels.toml, and the
        # queue is its only overridable role. The claim REMOVES the queue
        # label, so a name another role owns would be removed and re-added
        # by the engine's own transitions.
        raise RepoConfigError(
            f"{source}: dispatch_label must not be a delivery lifecycle, "
            f"type, priority or control label ({value!r})"
        )
    return value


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


def _command_output_detail(exc: Exception) -> str:
    """One-line stdout/stderr detail of a failed read (empty when absent)."""
    parts = []
    for name in ("stdout", "stderr"):
        text = (getattr(exc, name, "") or "").strip().replace("\n", "\\n")
        if text:
            parts.append(f"{name}={text}")
    return (" " + " ".join(parts)) if parts else ""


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
    endpoint = f"repos/{repo}/contents/{path}"
    try:
        raw = run_command(
            ["gh", "api", endpoint], timeout=30,
            failure_log_level=logging.DEBUG,
        )
    except Exception as exc:
        if not gh_response.not_found(exc):
            event(
                "repo_config_read_failed", level=logging.ERROR,
                repo=repo, path=path, error=exc,
                detail=_command_output_detail(exc),
                reason=("policy read failed" if strict
                        else "falling back to the host config"),
            )
            if strict:
                raise RepoConfigError(f"{path}: read failed: {exc}") from exc
        return None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        event(
            "repo_config_read_failed", level=logging.WARNING,
            repo=repo, path=path, error=exc,
            reason=("policy read failed" if strict
                    else "falling back to the host config"),
        )
        if strict:
            raise RepoConfigError(f"{path}: invalid JSON: {exc}") from exc
        return None
    if not isinstance(data, dict) or "sha" not in data or "content" not in data:
        # Not a file object (e.g. a directory listing or an empty answer):
        # the repository has no readable policy file.
        return None
    size = data.get("size")
    if isinstance(size, int) and size > MAX_REPO_CONFIG_BYTES:
        raise RepoConfigError(
            f"{path}: file is too large ({size} bytes > "
            f"{MAX_REPO_CONFIG_BYTES})"
        )
    try:
        content = base64.b64decode(data["content"])
    except (ValueError, TypeError) as exc:
        raise RepoConfigError(
            f"{path}: contents API returned undecodable content: {exc}"
        ) from exc
    if len(content) > MAX_REPO_CONFIG_BYTES:
        raise RepoConfigError(
            f"{path}: file is too large ({len(content)} bytes > "
            f"{MAX_REPO_CONFIG_BYTES})"
        )
    text = content.decode("utf-8")
    return dataclasses.replace(
        parse_repo_config(text, source=path),
        sha=str(data["sha"]),
    )


def read_repo_config_at(repo: str, sha: str, *, path: str = REPO_CONFIG_PATH,
                        run_command: Callable[..., str]) -> RepoPolicy | None:
    """Read the policy of a previous run's config blob for the D4 diff.

    Uses the git blobs API (`/git/blobs/{sha}`), which accepts the file
    blob sha recorded on the previous run comment. Best-effort: any read
    or parse failure returns `None` so the change is still reported, just
    without the diff summary.
    """
    try:
        raw = run_command(
            ["gh", "api", f"repos/{repo}/git/blobs/{sha}"], timeout=30,
        )
        data = json.loads(raw)
    except Exception:
        event(
            "repo_config_previous_read_failed", level=logging.WARNING,
            repo=repo, path=path, sha=sha,
        )
        return None
    if not isinstance(data, dict) or not isinstance(data.get("content"), str):
        return None
    try:
        text = base64.b64decode(data["content"]).decode("utf-8")
        return dataclasses.replace(parse_repo_config(text), sha=sha)
    except (ValueError, TypeError):
        return None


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
    key = (source_repo, repository_config_path(config, source_repo))
    return tick_reads.once(key, lambda: read_repo_config(
        source_repo, path=key[1], run_command=run_command, strict=strict,
    ))
