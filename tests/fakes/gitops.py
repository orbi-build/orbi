"""In-memory git fake at the adapter seam (Issue #789).

``FakeGit`` replaces the ``git`` process for the ``orbi.gitops``
adapter: branches (local + ``origin/*``), worktrees, and a commit DAG
for the ancestor checks. The test patches the ONE subprocess seam
(``monkeypatch.setattr(seam, "run_command", fake)``), grows the DAG
and refs with the helpers, runs the real gitops entry points
(``create_worktree``, ``freeze_base``, ``fetch_base_ref``,
``create_release_worktree``, ``is_ancestor``), and asserts the public
surface (returned paths, branch heads, call records).

Real git semantics the fake preserves:

- ``git merge-base --is-ancestor a b`` exits 0 when `a` is reachable
  from `b`, exits 1 (empty stderr) when it is not, and exits 128 for
  an unknown object — the exact distinction `is_ancestor` relies on;
- ``git worktree add -b`` on an existing branch exits 255 (the
  Issue #662 orphan-branch reuse contract);
- ``git worktree add <path> <branch>`` (no `--force`) on a branch
  already checked out in another worktree exits 128 (the Issue #2441
  leftover scene), while `--force` allows it (the open-PR continuation);
- ``git worktree remove --force <path>`` drops the registration and
  the directory, ``git branch -D <name>`` deletes the local branch;
- ``git cat-file -e`` answers the object-existence probe with a status
  (exit 128 for a commit outside the DAG), and ``git merge <commit>``
  grows a merge commit carrying both heads (Issue #2273);
- ``git ls-remote`` prints ``<sha>\\trefs/heads/<name>`` only for
  branches that exist on origin;
- every dispatched command is recorded in ``calls`` so a test can
  assert which data operations ran.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def _key(path) -> str:
    return str(Path(path).absolute())


def remote_head_answer(command, sha):
    """Answer the ``git ls-remote --heads`` remote-head read (Issue #898).

    Returns the ``<sha>\trefs/heads/<name>`` line for the requested ref,
    or ``None`` for any other command so a fake dispatcher falls through.
    The shape check lives here, in the excluded fakes package, so it is
    not re-asserted across the test corpus (Issue #789 ratchet).
    """
    if command[:3] != ["git", "ls-remote", "--heads"]:
        return None
    return f"{sha}\t{command[-1]}\n"


class FakeGit:
    """One repository's git state: DAG, branches, worktrees."""

    def __init__(self, repo_dir, *, base_branch: str = "main"):
        self.repo_dir = Path(repo_dir)
        self.parents: dict[str, list[str]] = {}
        self.local: dict[str, str] = {}
        self.origin: dict[str, str] = {}
        self.pull_heads: dict[str, str] = {}
        self.worktrees: dict[str, dict] = {}
        self.calls: list[list[str]] = []
        self.base_branch = base_branch
        self.base_sha = self.commit()
        self.local[base_branch] = self.base_sha
        self.origin[base_branch] = self.base_sha

    # --- state arrangement -------------------------------------------------

    def commit(self, parents: list[str] | None = None) -> str:
        """Grow the DAG with one commit (child of `parents`) and return
        its sha. Deterministic names keep failure output readable."""
        parents = parents or []
        sha = f"c{len(self.parents) + 1:04d}"
        self.parents[sha] = list(parents)
        return sha

    def branch(self, name: str, sha: str) -> None:
        """Create the LOCAL branch `name` at `sha` (no worktree) — the
        orphan-branch scene a SIGKILLed run leaves behind (Issue #662)."""
        self.local[name] = sha

    # --- the git process seam ------------------------------------------------

    def __call__(self, command: list[str], *, cwd=None,
                 timeout=None, **_kwargs):
        self.calls.append(list(command))
        if command[:1] != ["git"] or len(command) < 2:
            self._unsupported(command)
        verb = command[1]
        handler = {
            "ls-remote": self._ls_remote,
            "branch": self._branch_dispatch,
            "fetch": self._fetch,
            "rev-parse": self._rev_parse,
            "merge-base": self._merge_base,
            "cat-file": self._cat_file,
            "merge": self._merge,
            "worktree": self._worktree,
            "reset": self._reset,
        }.get(verb)
        if handler is None:
            self._unsupported(command)
        return handler(command[2:], cwd=cwd)

    def _ls_remote(self, args: list[str], cwd) -> str:
        if args[:2] != ["--heads", "origin"] or len(args) != 3:
            self._unsupported(["git", "ls-remote", *args])
        ref = args[2]
        name = ref.removeprefix("refs/heads/")
        if name in self.origin and f"refs/heads/{name}" == ref:
            return f"{self.origin[name]}\t{ref}\n"
        return ""

    def _branch_dispatch(self, args: list[str], cwd) -> str:
        if args and args[0] == "--force":
            return self._branch(args, cwd)
        if args and args[0] == "-D":
            return self._branch_delete(args, cwd)
        return self._branch_list(args, cwd)

    def _branch_delete(self, args: list[str], cwd) -> str:
        if len(args) != 2:
            self._unsupported(["git", "branch", *args])
        name = args[1]
        if name not in self.local:
            self._fail(1, f"error: branch '{name}' not found")
        del self.local[name]
        return ""

    def _branch(self, args: list[str], cwd) -> str:
        if len(args) != 3 or args[0] != "--force":
            self._unsupported(["git", "branch", *args])
        _, name, start = args
        if not start.startswith("origin/"):
            self._unsupported(["git", "branch", *args])
        remote = start[len("origin/"):]
        if name not in self.local or remote not in self.origin:
            self._fail(128, f"fatal: invalid reference: {start}")
        self.local[name] = self.origin[remote]
        return ""

    def _branch_list(self, args: list[str], cwd) -> str:
        if args == ["--show-current"]:
            # `git branch --show-current` inside a worktree (verify_pr's
            # branch-identity read). The seam strips stdout, so the
            # bare name is the faithful answer.
            return str(self._worktree_state(cwd)["branch"])
        if len(args) != 2 or args[0] != "--list":
            self._unsupported(["git", "branch", *args])
        name = args[1]
        return f"  {name}\n" if name in self.local else ""

    def _fetch(self, args: list[str], cwd) -> str:
        if (len(args) == 2 and args[0] == "origin"
                and not args[1].startswith("+")
                and ":" not in args[1]):
            name = args[1]
            if name not in self.origin:
                self._fail(
                    128, f"fatal: couldn't find remote ref refs/heads/{name}"
                )
            return ""
        # A destination is part of the same refspec as its source.  The
        # historical two-position-argument shape makes Git look for the
        # destination as another remote source and must fail like real git.
        if (len(args) == 3 and args[0] == "origin"
                and args[1].startswith("pull/")
                and args[1].endswith("/head")
                and args[2].startswith("refs/remotes/origin/")):
            self._fail(
                128, f"fatal: couldn't find remote ref {args[2]}"
            )
        if len(args) == 2 and args[0] == "origin":
            refspec = args[1]
            forced = refspec.startswith("+")
            refspec = refspec.removeprefix("+")
            source, separator, destination = refspec.partition(":")
            if (separator and source.startswith("pull/")
                    and source.endswith("/head")
                    and destination.startswith("refs/remotes/origin/")):
                pr_number = source.removeprefix("pull/").removesuffix("/head")
                if pr_number not in self.pull_heads:
                    self._fail(
                        128, f"fatal: couldn't find remote ref {source}"
                    )
                branch = destination.removeprefix("refs/remotes/origin/")
                # `+` permits a repeated takeover to replace a non-FF ref.
                # The fake has no non-forced update rejection because the
                # production command always uses the forced form.
                if forced or branch not in self.origin:
                    self.origin[branch] = self.pull_heads[pr_number]
                    return ""
            if (separator and source.startswith("refs/heads/")
                    and destination == "refs/remotes/origin/"
                    + source.removeprefix("refs/heads/")):
                # The destination is named explicitly (Issue #898): a
                # bare `git fetch origin <branch>` writes FETCH_HEAD
                # only and creates no remote-tracking ref.
                name = source.removeprefix("refs/heads/")
                if name not in self.origin:
                    self._fail(
                        128, f"fatal: couldn't find remote ref {source}"
                    )
                return ""
        self._unsupported(["git", "fetch", *args])

    def _rev_parse(self, args: list[str], cwd) -> str:
        if args == ["HEAD"]:
            # `git rev-parse HEAD` inside a worktree (verify_pr's local
            # head read). The seam strips stdout: the bare sha.
            return str(self._worktree_state(cwd)["head"])
        if len(args) != 1:
            self._unsupported(["git", "rev-parse", *args])
        ref = args[0]
        if ref.startswith("origin/") and ref[len("origin/"):] in self.origin:
            return self.origin[ref[len("origin/"):]]
        if ref in self.local:
            return self.local[ref]
        self._fail(128, f"fatal: ambiguous argument '{ref}'")

    def _resolve_ref(self, ref: str, cwd) -> str:
        """Resolve `HEAD` to the head of the worktree the command runs in."""
        if ref != "HEAD":
            return ref
        state = self.worktrees.get(_key(cwd) if cwd else "")
        if state is None:
            self._fail(128, f"fatal: not a git repository: {_key(cwd)}")
        return state["head"]

    def _worktree_state(self, cwd) -> dict:
        key = _key(cwd) if cwd is not None else "<no cwd>"
        state = self.worktrees.get(key)
        if state is None:
            self._fail(128, f"fatal: not a git repository: {key}")
        return state

    def _cat_file(self, args: list[str], cwd) -> subprocess.CompletedProcess:
        # `git cat-file -e <sha>^{commit}` — the object-existence probe of
        # the PR-head reconciliation (Issue #2261). It answers a STATUS (the
        # caller passes `check=False`), so a missing object is exit 128.
        if args[:1] != ["-e"] or len(args) != 2:
            self._unsupported(["git", "cat-file", *args])
        sha = args[1].removesuffix("^{commit}")
        return subprocess.CompletedProcess(
            ["git", "cat-file", *args],
            0 if sha in self.parents else 128, stdout="", stderr="",
        )

    def _merge(self, args: list[str], cwd) -> str:
        # `git merge <commit>` — the divergent-head absorb (Issue #2273):
        # a merge commit with both heads as parents, both sides kept.
        if len(args) != 1 or args[0] not in self.parents:
            self._unsupported(["git", "merge", *args])
        state = self._worktree_state(cwd)
        merged = self.commit([state["head"], args[0]])
        state["head"] = merged
        self.local[state["branch"]] = merged
        return ""

    def _merge_base(self, args: list[str], cwd) -> str:
        if args[:1] != ["--is-ancestor"] or len(args) != 3:
            self._unsupported(["git", "merge-base", *args])
        ancestor, descendant = (
            self._resolve_ref(ref, cwd) for ref in args[1:3]
        )
        if ancestor not in self.parents or descendant not in self.parents:
            self._fail(
                128, f"fatal: unknown object: {ancestor} or {descendant}"
            )
        if self.is_ancestor(ancestor, descendant):
            return ""
        # Real git answers the normal negative with exit code 1 and no
        # output — the case `is_ancestor` maps to False.
        self._fail(1, "")

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        seen: set[str] = set()
        stack = [descendant]
        while stack:
            sha = stack.pop()
            if sha == ancestor:
                return True
            if sha in seen:
                continue
            seen.add(sha)
            stack.extend(self.parents.get(sha, []))
        return False

    def _worktree(self, args: list[str], cwd) -> str:
        if args[:1] == ["list"]:
            if args[1:] == ["--porcelain"]:
                return self._worktree_list()
            self._unsupported(["git", "worktree", *args])
        if args[:2] == ["remove", "--force"]:
            return self._worktree_remove(args[2:])
        if args[:1] != ["add"] or len(args) < 3:
            self._unsupported(["git", "worktree", *args])
        if "-b" in args:
            return self._worktree_add_new(args, cwd)
        return self._worktree_add_existing(args, cwd)

    def _worktree_list(self) -> str:
        blocks = [
            f"worktree {path}\nHEAD {state['head']}\n"
            f"branch refs/heads/{state['branch']}"
            for path, state in self.worktrees.items()
        ]
        return "\n\n".join(blocks) + ("\n" if blocks else "")

    def _worktree_add_new(self, args: list[str], cwd) -> str:
        # `git worktree add [--force] -b <branch> <path> <start-point>`
        # (fresh branch from the frozen base or from origin/<branch>;
        # the --force clears a stale missing-but-registered entry left
        # by a deleted worktree, Issue #807).
        rest = args[2:] if args[1:2] == ["--force"] else args[1:]
        if len(rest) != 4 or rest[0] != "-b":
            self._unsupported(["git", "worktree", *args])
        _, branch, path, start = rest
        if branch in self.local:
            # git exits 255 on an existing branch (Issue #608/#662).
            self._fail(
                255, f"fatal: a branch named '{branch}' already exists"
            )
        sha = self._start_point(start)
        self.local[branch] = sha
        self._register(path, branch, sha)
        return ""

    def _worktree_add_existing(self, args: list[str], cwd) -> str:
        # `git worktree add [--force] <path> <branch>` (reuse a branch
        # that already exists — the orphan/resume/takeover scenes).
        force = args[1:2] == ["--force"]
        rest = args[2:] if force else args[1:]
        if len(rest) != 2:
            self._unsupported(["git", "worktree", *args])
        path, branch = rest
        if branch not in self.local:
            self._fail(128, f"fatal: invalid reference: {branch}")
        holding = self._worktree_holding(branch)
        if holding is not None and not force:
            self._fail(
                128,
                f"fatal: '{branch}' is already used by worktree at "
                f"'{holding}'",
            )
        self._register(path, branch, self.local[branch])
        return ""

    def _worktree_holding(self, branch: str) -> str | None:
        return next(
            (path for path, state in self.worktrees.items()
             if state["branch"] == branch),
            None,
        )

    def _worktree_remove(self, args: list[str]) -> str:
        if len(args) != 1:
            self._unsupported(["git", "worktree", "remove", "--force", *args])
        path = _key(args[0])
        if path not in self.worktrees:
            self._fail(128, f"fatal: '{args[0]}' is not a working tree")
        del self.worktrees[path]
        shutil.rmtree(path, ignore_errors=True)
        return ""

    def _start_point(self, start: str) -> str:
        if start.startswith("origin/"):
            name = start[len("origin/"):]
            if name in self.origin:
                return self.origin[name]
            self._fail(128, f"fatal: invalid reference: {start}")
        if start in self.parents:
            return start
        self._fail(128, f"fatal: invalid reference: {start}")

    def _register(self, path, branch: str, sha: str) -> None:
        key = _key(path)
        self.worktrees[key] = {"branch": branch, "head": sha}
        Path(key).mkdir(parents=True, exist_ok=True)
        # Real git writes the linked worktree's `.git` pointer file; the
        # worktree lifecycle reads it (Issue #2541).
        (Path(key) / ".git").write_text(
            f"gitdir: {self.repo_dir}/.git/worktrees/{Path(key).name}\n",
            encoding="utf-8",
        )

    def _reset(self, args: list[str], cwd) -> str:
        if len(args) != 2 or args[0] != "--hard" or cwd is None:
            self._unsupported(["git", "reset", *args])
        target = args[1]
        if target not in self.parents:
            self._fail(128, f"fatal: ambiguous argument '{target}'")
        state = self.worktrees.get(_key(cwd))
        if state is None:
            self._fail(
                128, f"fatal: not a git repository: {_key(cwd)}"
            )
        state["head"] = target
        return ""

    # --- shared helpers -------------------------------------------------------

    def _fail(self, code: int, stderr: str):
        raise subprocess.CalledProcessError(
            code, ["git"], output="", stderr=stderr
        )

    def _unsupported(self, command: list[str]):
        self._fail(
            2, "fake-git: unsupported command: " + " ".join(command)
        )
