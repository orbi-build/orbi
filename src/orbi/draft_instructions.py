#!/usr/bin/env python3
"""The repository instructions a draft must follow (Issue #2595, #2599).

A delivery loads the target repository's `AGENTS.md` and `CLAUDE.md`
itself (Pi discovers both in the worktree, `--no-context-files` disables
them) and receives the `context_files` of its deployment config and of the
repository's `.github/orbi.toml` (`src/orbi/pi_session.py`). `orbi draft`
runs its session in a separate run directory with `--no-context-files`
(Issue #1576), so the engine hands that same text to the drafting session
explicitly. Every file is read from the draft view of `origin/<base>`
(Issue #2276): the deployment checkout can be weeks behind the base a
delivery is built from.
"""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from orbi.config import RunnerConfig
from orbi.repo_config import (
    parse_repo_config,
    repository_config_path,
    validate_context_file,
)

# The files Pi discovers for a delivery session, in discovery order.
INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md")
SECTION_TITLE = "Repository instructions this draft must follow:"


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _relative_in(path: Path, root: Path) -> str | None:
    """The repository-relative form of `path` when it lives in `root`."""
    try:
        return path.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return None


def _repository_context_files(
    config: RunnerConfig, repo: str, repo_view: Path,
) -> tuple[str, ...]:
    """The repository's declared `context_files`, from the draft view.

    A declared list wins over the caller's fallback, the same per-key
    precedence a delivery's config gets from `resolve_policy`.
    """
    text = _read_text(repo_view / repository_config_path(config, repo))
    if text is None:
        return config.repo_context_files
    declared = parse_repo_config(text).context_files
    return declared if declared is not None else config.repo_context_files


def _sources(
    config: RunnerConfig, repo: str, repo_view: Path,
) -> Iterator[tuple[str, Path]]:
    """`(label, path)` of every instruction file, deduplicated by path."""
    entries: list[tuple[str, Path]] = []
    for name in INSTRUCTION_FILES:
        path = repo_view / name
        if path.is_file():
            entries.append((name, path))
    for path in config.context_files:
        relative = _relative_in(path, config.repo_dir)
        if relative is None:
            entries.append((str(path), path))
        else:
            entries.append((relative, repo_view / relative))
    for relative in _repository_context_files(config, repo, repo_view):
        entries.append((
            relative, validate_context_file(repo_view, relative),
        ))
    seen: set[Path] = set()
    for label, path in entries:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        yield label, path


def repository_instructions(
    config: RunnerConfig, repo: str, repo_view: Path,
) -> str:
    """The instruction block one drafting round adds to its session input.

    An empty block is a repository with no `AGENTS.md`, no `CLAUDE.md`
    and no declared context files: the draft then behaves exactly as before
    (Issue #2595).
    """
    sections = []
    for label, path in _sources(config, repo, repo_view):
        text = _read_text(path)
        if text is None:
            continue
        sections.append(f"--- {label} ---\n{text.rstrip()}")
    if not sections:
        return ""
    return "\n\n".join((SECTION_TITLE, *sections))
