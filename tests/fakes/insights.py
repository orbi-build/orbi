"""Delivery-insights seams as test fakes (Issue #2603).

The insights command reads GitHub through `github.run_gh_read_command`,
reads git through the real `journal.run_command`, and starts one model
session through `pi_session.run_ticket_agent`. Tests never patch those
seams directly; the installers here own the patches, so the patch ratchet
sees no new internal site.
"""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from orbi import insights
from orbi.insights_grouping import INSIGHTS_GROUPS_ENV
from orbi.insights_judge import INSIGHTS_VERDICT_ENV
from seam import seam

REPO = "orbi-build/orbi"
BASE_TIME = datetime(2026, 1, 1, tzinfo=timezone.utc)


def git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True,
        timeout=30, env={**os.environ, **(env or {})},
    )
    if result.returncode != 0:
        raise AssertionError(
            f"git {args} failed rc={result.returncode} "
            f"stdout={result.stdout.strip()} stderr={result.stderr.strip()}"
        )
    return result.stdout.strip()


def remote_path(repo: Path) -> Path:
    """The bare remote `init_repo` gives a fixture repository."""
    return repo.parent / f"{repo.name}-remote.git"


def init_repo(path: Path) -> Path:
    """A fixture checkout with a bare `origin` remote (Issue #2616).

    The insights run fetches the base branch before it reads it, so a
    fixture repository needs a real remote to fetch from. `commit_file`
    keeps it in step with the checkout; a test that models a change
    pushed after the last fetch clones the remote (`clone`) and pushes
    from there.
    """
    path.mkdir(parents=True, exist_ok=True)
    git(path.parent, "init", "--bare", "-b", "main", str(remote_path(path)))
    git(path, "init", "-b", "main")
    git(path, "config", "user.email", "insights@test.local")
    git(path, "config", "user.name", "Insights")
    git(path, "remote", "add", "origin", str(remote_path(path)))
    return path


def clone(remote: Path, path: Path) -> Path:
    """A second working copy of the remote, for a push the checkout misses."""
    path.parent.mkdir(parents=True, exist_ok=True)
    git(path.parent, "clone", "--quiet", str(remote), str(path))
    git(path, "config", "user.email", "insights@test.local")
    git(path, "config", "user.name", "Insights")
    return path


def stamp(when: datetime) -> dict[str, str]:
    value = f"{int(when.timestamp())} +0000"
    return {"GIT_AUTHOR_DATE": value, "GIT_COMMITTER_DATE": value}


def commit_file(repo: Path, relative: str, content: str, message: str,
                when: datetime) -> str:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", message, env=stamp(when))
    git(repo, "push", "--quiet", "origin", "main")
    return git(repo, "rev-parse", "HEAD")


def scenario_repo(path: Path, delivered: str, later: str, *,
                  later_day: int = 2) -> tuple[Path, str, datetime]:
    """A base file, one delivery commit and one later change on main."""
    repo = init_repo(path)
    commit_file(repo, "a.txt", "alpha\nbeta\ngamma\n", "base", BASE_TIME)
    merged_at = BASE_TIME + timedelta(days=1)
    delivery = commit_file(
        repo, "a.txt", delivered, "delivery", merged_at,
    )
    commit_file(
        repo, "a.txt", later, "later change",
        BASE_TIME + timedelta(days=1 + later_day),
    )
    return repo, delivery, merged_at


def closing_reference(number: int, repo: str = REPO) -> dict:
    owner, name = repo.split("/", 1)
    return {
        "number": number,
        "repository": {"owner": {"login": owner}, "name": name},
    }


def delivery_pr(number: int, issue: int, merge_commit: str,
                merged_at: datetime, *,
                title: str = "Delivery", body: str = "body",
                commits: tuple[str, ...] | None = None) -> dict:
    return {
        "number": number, "title": title, "body": body,
        "url": f"https://github.com/{REPO}/pull/{number}",
        "headRefName": f"orbi/{REPO.replace('/', '-')}-issue-{issue}",
        "baseRefName": "main",
        "mergedAt": merged_at.isoformat(),
        "mergeCommit": {"oid": merge_commit},
        "closingIssuesReferences": [closing_reference(issue)],
        "commits": [{"oid": sha} for sha in (commits or (merge_commit,))],
    }


class FakeGhReads:
    """Answer the read-only gh calls insights makes."""

    def __init__(self, *, pull_requests=None, issues=None,
                 commit_prs=None, pr_view_payload=None, pr_views=None):
        self.pull_requests = list(pull_requests or [])
        self.issues = dict(issues or {})
        self.commit_prs = dict(commit_prs or {})
        # A payload that is not a PR object, for the shape check's test.
        self.pr_view_payload = pr_view_payload
        # A later-change PR is not a delivery, so it is not in
        # pull_requests: pr_views answers its own gh pr view read
        # (Issue #2649 reads the Issue a later change was made for).
        self.pr_views = dict(pr_views or {})
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str], **kwargs) -> str:
        self.commands.append(list(command))
        if command[:3] == ["gh", "pr", "list"]:
            return json.dumps(self.pull_requests)
        if command[:3] == ["gh", "pr", "view"]:
            if self.pr_view_payload is not None:
                return json.dumps(self.pr_view_payload)
            number = int(command[3])
            for pr in self.pull_requests:
                if pr.get("number") == number:
                    return json.dumps(pr)
            if number in self.pr_views:
                return json.dumps(self.pr_views[number])
            raise subprocess.CalledProcessError(
                1, command, stderr=f"gh: no pull request #{number}",
            )
        if command[:3] == ["gh", "issue", "view"]:
            number = int(command[3])
            issue = self.issues.get(number)
            if issue is None:
                raise subprocess.CalledProcessError(
                    1, command, stderr=f"gh: no Issue #{number}",
                )
            return json.dumps(issue)
        if command[:2] == ["gh", "api"] and \
                "/commits/" in command[2] and command[2].endswith("/pulls"):
            sha = command[2].split("/commits/", 1)[1].split("/", 1)[0]
            return json.dumps(self.commit_prs.get(sha, []))
        raise subprocess.CalledProcessError(
            1, command, stderr=f"fake-gh: unsupported read: {command!r}",
        )


def install_gh(monkeypatch, **kwargs) -> FakeGhReads:
    fake = FakeGhReads(**kwargs)
    monkeypatch.setattr(seam, "run_gh_read_command", fake)
    # `merged_repo_language` reads `.github/orbi.toml` through the raw
    # run_command seam. A repository without the file answers with an empty
    # object (no policy); git commands still run for real.
    real_run_command = seam.run_command

    def run_command(command, **call_kwargs):
        if command[:2] == ["gh", "api"] and "/contents/" in command[2]:
            return "{}"
        return real_run_command(command, **call_kwargs)

    monkeypatch.setattr(seam, "run_command", run_command)
    return fake


def freeze_clock(monkeypatch, when: datetime) -> None:
    """Pin the insights command's own clock (it runs without a `now`)."""
    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return when if tz is not None else when.replace(tzinfo=None)

    monkeypatch.setattr(insights, "datetime", FrozenDatetime)


def install_github(monkeypatch, gh) -> object:
    """Route the `gh` argv to FakeGh and every other command to git.

    `seam.run_command` is the one subprocess seam: insights reads git
    through it and GitHub through the adapter above it, so a fake that
    answers ONLY gh would break the real repository the test built.
    """
    real = seam.run_command

    def route(command, **call_kwargs):
        if command[:1] == ["gh"]:
            return gh(list(command), **call_kwargs)
        return real(command, **call_kwargs)

    monkeypatch.setattr(seam, "run_command", route)
    return gh


def install_judgment(
    monkeypatch, by_issue: dict[int, dict | None], *,
    calls: list | None = None, error: BaseException | None = None,
    raw_by_issue: dict[int, str] | None = None,
    verdicts_for=None,
    grouping: dict | None = None,
    grouping_calls: list | None = None,
    grouping_error: BaseException | None = None,
    raw_grouping: str | None = None,
    write_grouping: bool = True,
):
    """Stub the two review-role sessions as one fake Pi.

    A session whose env names the grouping file answers with `grouping`
    (an empty group list by default), the other answers with the delivery's
    verdicts, so a test that drives only one of them never needs a second
    patch. `verdicts_for` replaces the per-issue table for a delivery judgment:
    it receives the issue and the evidence that session was shown, so a
    test can answer exactly the changes in one batch (Issue #2645).
    """
    def agent(issue, config, source_repo, **kwargs):
        if INSIGHTS_GROUPS_ENV in kwargs["env"]:
            if grouping_calls is not None:
                grouping_calls.append((issue, config, source_repo, kwargs))
            if grouping_error is not None:
                raise grouping_error
            if not write_grouping:
                # A session that ended without calling the tool: no file.
                return ""
            path = Path(kwargs["env"][INSIGHTS_GROUPS_ENV])
            answer = ({"groups": []} if grouping is None else grouping)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                raw_grouping if raw_grouping is not None
                else json.dumps(answer),
                encoding="utf-8",
            )
            return ""
        if calls is not None:
            calls.append((issue, config, source_repo, kwargs))
        if error is not None:
            raise error
        path = Path(kwargs["env"][INSIGHTS_VERDICT_ENV])
        if raw_by_issue is not None and issue["number"] in raw_by_issue:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(raw_by_issue[issue["number"]], encoding="utf-8")
            return ""
        payload = (
            verdicts_for(issue, kwargs["context"])
            if verdicts_for is not None
            else by_issue.get(issue["number"])
        )
        if payload is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload), encoding="utf-8")
        return ""

    monkeypatch.setattr(seam, "run_ticket_agent", agent)
    return calls


def install_stream_pi(monkeypatch, callback):
    """Stand in for the Pi process of one ticket-agent launch."""
    monkeypatch.setattr(seam, "stream_pi", callback)
    return callback
