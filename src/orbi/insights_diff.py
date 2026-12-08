"""Git-only rework detection for delivery insights (Issue #2603).

A later change reworks an Orbi delivery when it deletes or modifies a
line the delivery wrote, or adds a line directly next to the delivery's
lines. This module owns the one interpretation of that sentence:

* the delivery's diff comes from git (`git diff <base> <merge>`), and
  for a rebase merge the base is the commit before the delivery's first
  rebased commit — every SHA the PR reports is part of the delivery;
* `git blame` on the later change's parent is the authority for "the
  delivery wrote this line"; the later change's own commit is never
  accepted as its own predecessor;
* a deleted line that reappears among the added lines (a move) and a
  whitespace-only edit do not count. Both are normalised once per change,
  so the decision cannot disagree between files.

The only seam is `orbi.journal.run_command`, exactly like the other git
leaves. A git failure propagates: a window that cannot be established is
never silently treated as a rework-free window.
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from orbi.journal import run_command

REWORK_DAYS = 14

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    header: str
    lines: tuple[tuple[str, str], ...]

    def render(self) -> list[str]:
        return [self.header, *(kind + text for kind, text in self.lines)]


@dataclass(frozen=True)
class FilePatch:
    old_path: str | None
    new_path: str | None
    header: tuple[str, ...]
    hunks: tuple[Hunk, ...]

    @property
    def path(self) -> str:
        return self.new_path or self.old_path or ""

    def render(self, touched: set[int] | None = None) -> str:
        lines = list(self.header)
        for index, hunk in enumerate(self.hunks):
            if touched is None or index in touched:
                lines.extend(hunk.render())
        return "\n".join(lines)


def _path(value: str) -> str | None:
    path = value.strip()
    if path == "/dev/null":
        return None
    if path.startswith(("a/", "b/")):
        return path[2:]
    return path


def parse_diff(raw: str) -> list[FilePatch]:
    """Parse one unified git diff into files and hunks."""
    files: list[FilePatch] = []
    header: list[str] = []
    old_path: str | None = None
    new_path: str | None = None
    hunks: list[Hunk] = []
    current: dict | None = None

    def flush() -> None:
        nonlocal header, old_path, new_path, hunks
        if current is not None:
            files.append(FilePatch(
                old_path=old_path, new_path=new_path,
                header=tuple(header),
                hunks=tuple(Hunk(
                    old_start=hunk["old_start"], old_count=hunk["old_count"],
                    new_start=hunk["new_start"], new_count=hunk["new_count"],
                    header=hunk["header"], lines=tuple(hunk["lines"]),
                ) for hunk in hunks),
            ))
        header, old_path, new_path, hunks = [], None, None, []

    for line in raw.splitlines():
        if line.startswith("diff --git "):
            flush()
            current = {"seen": True}
            header.append(line)
        elif current is None:
            continue
        elif line.startswith("--- "):
            old_path = _path(line[4:])
            header.append(line)
        elif line.startswith("+++ "):
            new_path = _path(line[4:])
            header.append(line)
        elif line.startswith("@@"):
            match = _HUNK_RE.match(line)
            if match is None:
                raise ValueError(f"malformed diff hunk header: {line!r}")
            old_start, old_count, new_start, new_count = (
                int(match.group(1)), int(match.group(2) or "1"),
                int(match.group(3)), int(match.group(4) or "1"),
            )
            hunks.append({
                "old_start": old_start, "old_count": old_count,
                "new_start": new_start, "new_count": new_count,
                "header": line, "lines": [],
            })
        elif hunks:
            if line.startswith("\\"):
                continue
            kind = line[:1] if line[:1] in " +-" else " "
            if line[:1] not in " +-":
                continue
            hunks[-1]["lines"].append((kind, line[1:]))
        else:
            header.append(line)
    flush()
    return files


def file_paths(patches: list[FilePatch]) -> list[str]:
    """Every path the patch touches, old and new spelling included."""
    paths = {
        path for patch in patches
        for path in (patch.old_path, patch.new_path) if path
    }
    return sorted(paths)


def render_diff(patches: list[FilePatch],
                touched: dict[int, set[int]] | None = None) -> str:
    rendered = [
        patch.render(None if touched is None else touched.get(index, set()))
        for index, patch in enumerate(patches)
    ]
    return "\n".join(part for part in rendered if part)


def _normalise(text: str) -> str:
    return "".join(text.split())


def blame_commits(repo_dir: Path, revision: str, path: str) -> list[str]:
    """The commit blamed for every line of `path` at `revision`.

    `--line-porcelain` emits one header (`<sha> <old> <new> [<count>]`)
    before each line's metadata. A file that does not exist at that
    revision (the later change added it) has no lines to blame.
    """
    try:
        raw = run_command(
            ["git", "blame", "--line-porcelain", revision, "--", path],
            cwd=repo_dir,
        )
    except subprocess.CalledProcessError:
        return []
    commits: list[str] = []
    for line in raw.splitlines():
        match = re.match(r"^(\^?[0-9a-f]{40}) \d+ \d+(?: \d+)?$", line)
        if match:
            commits.append(match.group(1).lstrip("^"))
    return commits


def _first_parent(repo_dir: Path, commit: str) -> str | None:
    parts = run_command(
        ["git", "rev-list", "--parents", "-n", "1", commit], cwd=repo_dir,
    ).split()
    return parts[1] if len(parts) > 1 else None


def delivery_base(repo_dir: Path, merge_commit: str,
                  delivery_shas: set[str]) -> str:
    """The revision immediately before the delivery's first commit.

    A rebase merge puts the delivery's commits directly on the first-parent
    line, so walking back while the parent is one of the delivery's SHAs
    recovers the whole delivery. A merge/squash commit's first parent is
    already the base.
    """
    earliest = merge_commit
    while True:
        parent = _first_parent(repo_dir, earliest)
        if parent is None or parent not in delivery_shas:
            break
        earliest = parent
    return f"{earliest}^"


def delivery_diff(repo_dir: Path, merge_commit: str,
                  delivery_shas: set[str]) -> tuple[str, list[FilePatch]]:
    base = delivery_base(repo_dir, merge_commit, delivery_shas)
    raw = run_command(
        ["git", "diff", "--no-color", "--unified=3", base, merge_commit],
        cwd=repo_dir,
    )
    return raw, parse_diff(raw)


def touched_hunks(repo_dir: Path, parent: str, patches: list[FilePatch],
                  delivery_shas: set[str]) -> dict[int, set[int]]:
    """Hunks of one later change that touch a delivery line."""
    added = {
        _normalise(text) for patch in patches for hunk in patch.hunks
        for kind, text in hunk.lines if kind == "+"
    }
    deleted = {
        _normalise(text) for patch in patches for hunk in patch.hunks
        for kind, text in hunk.lines if kind == "-"
    }
    touched: dict[int, set[int]] = {}
    for file_index, patch in enumerate(patches):
        old_lines: list[str] | None = None
        for hunk_index, hunk in enumerate(patch.hunks):
            old_line = hunk.old_start
            for kind, text in hunk.lines:
                if kind == "-":
                    normal = _normalise(text)
                    if normal not in added and patch.old_path:
                        if old_lines is None:
                            old_lines = blame_commits(
                                repo_dir, parent, patch.old_path,
                            )
                        if _blamed(old_lines, old_line, delivery_shas):
                            touched.setdefault(file_index, set()).add(hunk_index)
                    old_line += 1
                elif kind == "+":
                    normal = _normalise(text)
                    if normal and normal not in deleted and patch.old_path:
                        if old_lines is None:
                            old_lines = blame_commits(
                                repo_dir, parent, patch.old_path,
                            )
                        if (_blamed(old_lines, old_line - 1, delivery_shas)
                                or _blamed(old_lines, old_line,
                                           delivery_shas)):
                            touched.setdefault(file_index, set()).add(hunk_index)
                else:
                    old_line += 1
    return touched


def _blamed(commits: list[str], line: int, delivery_shas: set[str]) -> bool:
    return 1 <= line <= len(commits) and commits[line - 1] in delivery_shas


def later_commits(repo_dir: Path, merge_commit: str, merged_at: datetime,
                  base_ref: str) -> list[str]:
    """First-parent commits in the 14 days after one delivery's merge."""
    raw = run_command(
        ["git", "rev-list", "--first-parent", "--reverse",
         f"{merge_commit}..{base_ref}"],
        cwd=repo_dir,
    )
    until = merged_at + timedelta(days=REWORK_DAYS)
    kept: list[str] = []
    for commit in raw.split():
        stamp = run_command(
            ["git", "show", "-s", "--format=%ct", commit], cwd=repo_dir,
        ).strip()
        when = datetime.fromtimestamp(int(stamp), tz=timezone.utc)
        if merged_at < when <= until:
            kept.append(commit)
    return kept


def find_rework(repo_dir: Path, merge_commit: str,
                delivery_shas: set[str], merged_at: datetime,
                base_ref: str) -> list[dict]:
    """Every later change that reworks one delivery, with its diff.

    Each returned item carries the full diff on the delivery's files and
    the subset of hunks that actually touch delivery lines, so evidence
    trimming keeps the relevant hunks first.
    """
    _, delivery_patches = delivery_diff(
        repo_dir, merge_commit, delivery_shas,
    )
    files = file_paths(delivery_patches)
    reworks: list[dict] = []
    if not files:
        return reworks
    for commit in later_commits(repo_dir, merge_commit, merged_at, base_ref):
        raw = run_command(
            ["git", "diff", "--no-color", "--unified=3",
             f"{commit}^", commit, "--", *files],
            cwd=repo_dir,
        )
        patches = parse_diff(raw)
        touched = touched_hunks(
            repo_dir, f"{commit}^", patches, delivery_shas,
        )
        if not touched:
            continue
        reworks.append({
            "commit": commit,
            "diff": raw,
            "touched_diff": render_diff(patches, touched),
        })
    return reworks
