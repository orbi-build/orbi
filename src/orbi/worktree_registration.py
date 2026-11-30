"""One linked worktree's registration: restore a missing `.git` pointer.

A linked worktree is registered by its own admin directory
(`<git-common-dir>/worktrees/<id>`), whose `gitdir` file names the
worktree's `.git` pointer. When that pointer is gone but the directory
remains (deleted by hand, or recreated empty), real git refuses
`git worktree remove` and leaves the `prunable` entry behind (Issue
#2541). Writing the pointer back from that ONE registration lets the
ordinary removal accept it; no other entry is touched and no global
`git worktree prune` runs.

The seam is `orbi.journal.run_command` (CONSTITUTION Article 3.4).
"""
import os
from pathlib import Path

from orbi.journal import run_command


def restore_missing_git_file(repo_dir: Path, path: Path) -> None:
    """Recreate ONE linked worktree's missing `.git` pointer file.

    The worktree's own admin `gitdir` file still names the pointer path,
    so matching it writes the pointer back for exactly this registration;
    a registration that cannot be matched is corrupt state and fails fast.
    """
    if not path.is_dir() or os.path.lexists(path / ".git"):
        return
    # A relative answer (the normal `.git`) joins `repo_dir`; an absolute
    # one wins the join, so both layouts need no separate branch.
    common = (repo_dir / run_command(
        ["git", "rev-parse", "--git-common-dir"], cwd=repo_dir,
    )).resolve()
    target = os.path.realpath(path / ".git")
    admins = {
        os.path.realpath(pointer.read_text(encoding="utf-8").strip()):
        pointer.parent
        for pointer in (common / "worktrees").glob("*/gitdir")
    }
    # The registration exists (git just listed it), so its own admin
    # `gitdir` file must name this pointer; a missing match is corrupt
    # state and fails fast.
    admin = admins[target]
    (path / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
