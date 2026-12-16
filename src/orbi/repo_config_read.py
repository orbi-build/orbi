"""The one read of a repository policy file, with its observable state.

Issue #2692: the Runner needs the fail-open policy value, while
`orbi config` also reports WHY there is no policy — an absent 404, a
failed read (403, timeout, undecodable response, a path that is not a
file) or an invalid file. Both callers share this one read and its
`repo_config_read_failed` journal line; `repo_config` keeps the public
`read_repo_config` / `read_repo_config_at` / `load_repo_policy`
contracts as thin wrappers.
"""
from __future__ import annotations

import base64
import dataclasses
import json
import logging
from typing import Callable

from orbi import gh_response
from orbi.journal import event, redact_secrets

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
    from orbi import repo_config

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
    if isinstance(size, int) and size > repo_config.MAX_REPO_CONFIG_BYTES:
        reason = (
            f"{path}: file is too large ({size} bytes > "
            f"{repo_config.MAX_REPO_CONFIG_BYTES})"
        )
        return RepoConfigRead(state="invalid", reason=reason, raises=True)
    try:
        content = base64.b64decode(data["content"])
    except (ValueError, TypeError) as exc:
        reason = _one_line(
            f"{path}: contents API returned undecodable content: {exc}"
        )
        return RepoConfigRead(state="read_failed", reason=reason, raises=True)
    if len(content) > repo_config.MAX_REPO_CONFIG_BYTES:
        reason = (
            f"{path}: file is too large ({len(content)} bytes > "
            f"{repo_config.MAX_REPO_CONFIG_BYTES})"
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
            repo_config.parse_repo_config(text, source=path),
            sha=str(data["sha"]),
        )
    except repo_config.RepoConfigError as exc:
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
    from orbi import repo_config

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
        return dataclasses.replace(repo_config.parse_repo_config(text), sha=sha)
    except (ValueError, TypeError):
        return None
