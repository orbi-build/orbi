"""The repository policy schema and its one read, with observable state.

Issue #2692: the Runner needs the fail-open policy value, while
orbi config also reports WHY there is no policy — an absent 404, a
failed read (403, timeout, undecodable response, a path that is not a
file) or an invalid file. Both callers share this one read and its
repo_config_read_failed journal line; repo_config keeps the public
read_repo_config / read_repo_config_at / load_repo_policy
contracts as thin wrappers.

The strict repository-policy schema (the whitelisted keys, their
validation and the parse) lives here with the read so the dependency
runs one way: repo_config imports this leaf and re-exports the schema
names, never the reverse (the import graph must stay acyclic).
"""
from __future__ import annotations

import base64
import dataclasses
import json
import logging
import math
import tomllib
from pathlib import PurePosixPath
from typing import Callable, cast

from orbi import __version__, gh_response, language
from orbi import delivery_labels
from orbi.journal import event, redact_secrets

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
    # Worktree upkeep (reclamation, terminal-failure retention, #2175;
    # filesystem capacity floor, #2759).
    "worktree_retain_hours",
    "keep_failed_worktrees",
    "worktree_free_floor_mb",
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
        return _validate_context_paths(value, source)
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


def _validate_context_paths(value: object, source: str) -> list[str]:
    """Validate one repository-relative context_files list."""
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


STATES = ("file", "absent", "read_failed", "invalid")


@dataclasses.dataclass(frozen=True)
class RepoConfigRead:
    """The structured outcome of one policy-file read (Issue #2692)."""

    state: str
    policy: object | None = None
    sha: str | None = None
    reason: str | None = None
    raises: bool = False
    strict_raises: bool = True


def _one_line(value: object) -> str:
    text = " ".join(str(value).split())
    return redact_secrets(text)


def _command_output_detail(exc: Exception) -> str:
    """One-line stdout/stderr detail of a failed read (empty when absent)."""
    parts = []
    for name in ("stdout", "stderr"):
        text = (getattr(exc, name, "") or "").strip().replace("\n", "\\n")
        if text:
            parts.append(f"{name}={text}")
    return (" " + " ".join(parts)) if parts else ""


def _read_failed_reason(exc: Exception, path: str, *, invalid_json: bool = False) -> str:
    detail = f"{exc}{_command_output_detail(exc)}"
    prefix = "invalid JSON" if invalid_json else "read failed"
    return _one_line(f"{path}: {prefix}: {detail}")


def read_repo_config_state(repo: str, *, path: str,
                           run_command: Callable[..., str],
                           strict: bool = False) -> RepoConfigRead:
    """Read one repository policy file and return its state.

    The read is the same `gh api repos/<repo>/contents/<path>` call the
    Runner has always made, with the same journal events. A 404 is
    `absent` (never a failure); any other transport failure, an
    invalid JSON answer, an undecodable response or a path that is not a
    file is `read_failed`; a TOML/schema/size violation is `invalid`.
    """
    endpoint = f"repos/{repo}/contents/{path}"
    try:
        raw = run_command(
            ["gh", "api", endpoint], timeout=30,
            failure_log_level=logging.DEBUG,
        )
    except Exception as exc:
        if gh_response.not_found(exc):
            return RepoConfigRead(state="absent")
        reason = _read_failed_reason(exc, path)
        event(
            "repo_config_read_failed", level=logging.ERROR,
            repo=repo, path=path, error=exc,
            detail=_command_output_detail(exc),
            reason=("policy read failed" if strict
                    else "falling back to the host config"),
        )
        return RepoConfigRead(state="read_failed", reason=reason)
    try:
        data = json.loads(raw)
    except ValueError as exc:
        reason = _read_failed_reason(exc, path, invalid_json=True)
        event(
            "repo_config_read_failed", level=logging.WARNING,
            repo=repo, path=path, error=exc,
            reason=("policy read failed" if strict
                    else "falling back to the host config"),
        )
        return RepoConfigRead(state="read_failed", reason=reason)
    if (
        not isinstance(data, dict)
        or "sha" not in data
        or "content" not in data
        or (data.get("type") not in (None, "file"))
    ):
        return RepoConfigRead(
            state="read_failed",
            reason=f"{path}: path is not a file",
            strict_raises=False,
        )
    size = data.get("size")
    if isinstance(size, int) and size > MAX_REPO_CONFIG_BYTES:
        reason = (
            f"{path}: file is too large ({size} bytes > "
            f"{MAX_REPO_CONFIG_BYTES})"
        )
        return RepoConfigRead(state="invalid", reason=reason, raises=True)
    try:
        content = base64.b64decode(data["content"])
    except (ValueError, TypeError) as exc:
        reason = _one_line(
            f"{path}: contents API returned undecodable content: {exc}"
        )
        return RepoConfigRead(state="read_failed", reason=reason, raises=True)
    if len(content) > MAX_REPO_CONFIG_BYTES:
        reason = (
            f"{path}: file is too large ({len(content)} bytes > "
            f"{MAX_REPO_CONFIG_BYTES})"
        )
        return RepoConfigRead(state="invalid", reason=reason, raises=True)
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        reason = _one_line(
            f"{path}: contents API returned undecodable content: {exc}"
        )
        return RepoConfigRead(state="read_failed", reason=reason, raises=True)
    try:
        policy = dataclasses.replace(
            parse_repo_config(text, source=path),
            sha=str(data["sha"]),
        )
    except RepoConfigError as exc:
        return RepoConfigRead(
            state="invalid", reason=_one_line(exc), raises=True,
        )
    return RepoConfigRead(
        state="file", policy=policy, sha=policy.sha,
    )


def read_repo_config_at(repo: str, sha: str, *, path: str,
                        run_command: Callable[..., str]) -> object | None:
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
