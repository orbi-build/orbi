"""In-memory GitHub fake at the adapter seam (Issue #789).

``FakeGh`` replaces the ``gh`` CLI process for the ``orbi.github``
adapter: the test patches the ONE subprocess seam
(``monkeypatch.setattr(seam, "run_command", fake)`` — never
``setattr(runner, ...)``), arranges state with the ``add_*`` helpers,
runs the real public entry points, and asserts the public surface
(labels, comments, returns). The observable behavior mirrors real
GitHub: label edits are idempotent, comments append in order, issue
state is OPEN/CLOSED, ``gh issue list`` returns the requested fields
newest-created first (``sort:created-asc`` reverses that, Issue #1734),
``blockedBy`` carries ``{"nodes": [...], "totalCount":
N}`` with explicit OPEN/CLOSED node states, and the authenticated
identity comes from ``gh auth status``.

Unsupported argv fails fast with ``CalledProcessError`` whose stderr
names the command — the same contract a mistyped ``gh`` invocation
gets from the real CLI, never a silent empty success. Failure stderr
never matches the adapter's transient-error classes (401/429/5xx/rate
limit), so a fake failure is never retried; the one explicit exception
is ``refuse_nth_read_with_primary_limit``, which models GitHub's
primary limit and the exempt ``rate_limit`` probe (Issue #2757).
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
from urllib.parse import unquote

# The search qualifiers the ready scans use and the fake understands:
# `label:<name>`, `-label:<name>`, a quoted phrase (with spaces in it)
# scoped by `in:body`/`in:title`, and `milestone:"<title>"` (quoted
# titles may contain spaces — the same contract `ready_searches` pins).
_SEARCH_TOKEN_RE = re.compile(
    r'milestone:"([^"]+)"|"([^"]+)"|(\S+)'
)


def _with_response_headers(payload: str, status: int = 200,
                           reason: str = "OK") -> str:
    """The `gh api --include` shape: status line, headers, blank, body."""
    return (
        f"HTTP/2.0 {status} {reason}\r\n"
        "Content-Type: application/json; charset=utf-8\r\n"
        "X-Ratelimit-Remaining: 4999\r\n"
        "\r\n"
        f"{payload}"
    )


# GitHub's answer to the branch-rules read of a private repository on a
# plan without rulesets (Issue #1361). It is a 403 like a permission
# failure; only this documented message tells them apart.
_PLAN_LIMIT_403 = (
    "gh: Upgrade to GitHub Pro or make this repository public to enable "
    "this feature. (HTTP 403)"
)

# The REST id a comment's permalink carries (`#issuecomment-<digits>`):
# `gh issue view --json comments` reports the GraphQL node id in `id`, while
# every in-place edit takes this number (Issue #1918).
_PERMALINK_ID_RE = re.compile(r"#issuecomment-(\d+)$")


def command_is(command: list[str], *words: str) -> bool:
    """True when the argv's leading words are exactly `words`.

    The fakes own the argv contract (Issue #789): a test that dispatches a
    seam fake on `gh <verb> <sub>` names the words here instead of pinning
    a `command[:N] ==` slice in the test corpus.
    """
    return len(command) >= len(words) and all(
        command[index] == word for index, word in enumerate(words)
    )


def command_flags(command: list[str]) -> dict[str, list[str]]:
    """Split one argv into its `--flag value` pairs, in order."""
    flags: dict[str, list[str]] = {}
    index = 0
    while index < len(command):
        if command[index].startswith("--"):
            flags.setdefault(command[index], []).append(command[index + 1])
            index += 2
        else:
            index += 1
    return flags


def _permalink_id(comment: dict) -> int | None:
    """The REST id in one comment's permalink, or None."""
    url = comment.get("url")
    match = _PERMALINK_ID_RE.search(url) if isinstance(url, str) else None
    return int(match.group(1)) if match else None


class FakeGh:
    """One repository's GitHub state, answering the adapter's gh argv."""

    def __init__(self, repo: str, *, login: str = "orbi-bot"):
        self.repo = repo
        self.login = login
        self.issues: dict[int, dict] = {}
        self.prs: dict[int, dict] = {}
        self.milestones: dict[int, dict] = {}
        self.check_runs: dict[str, list] = {}
        self.repo_config: str | None = None
        self.branches: dict[str, dict] = {}
        self.rulesets_failure: str | None = None
        # The repository permission GitHub reports per user
        # (`collaborators/{login}/permission`, Issue #1806) and the one
        # login whose read fails server-side.
        self.collaborators: dict[str, str] = {}
        self.permission_failure: str | None = None
        # The remote branches deleted through `gh api -X DELETE` (#2221).
        self.deleted_branches: set[str] = set()
        # The App permission the check read needs (Issue #1918): while
        # set, `gh pr view --json state,statusCheckRollup` answers GitHub's
        # documented App refusal instead of the rollup — production's own
        # shape (a GraphQL subcommand prints no response status line).
        self.check_read_failure: str | None = None
        # The repository owner's account type (`gh api repos/<repo>` ->
        # `owner.type`), which picks the installation approval URL form.
        self.owner_type = "Organization"
        # Every argv the fake answered, in order: a test that must pin a
        # flag the answer does not otherwise change (a read scoped with
        # `--repo`, Issue #2234) reads the command line here.
        self.commands: list[list[str]] = []
        # Label edits that fail server-side, keyed as (add|remove, label).
        self.fail_label_edits: set[tuple[str, str]] = set()
        # The attached images gh refuses to upload, by their body reference
        # ("1.png" for `![x](./1.png)`, Issue #2364): gh still creates the
        # Issue with the rest and exits non-zero.
        self.refuse_attachments: set[str] = set()
        # The pull requests that closed each commit, keyed by commit SHA
        # (the per-commit `GET /commits/{sha}/pulls` read the insights
        # rework evidence uses, Issue #2608).
        self.commit_prs: dict[str, list[dict]] = {}
        # Every uploaded attachment and every Markdown rendering, in order.
        # `markdown_fields` is the request behind each rendering: GitHub's
        # endpoint only signs a native image for `mode=gfm` with `context`
        # (Issue #2387), so a test pins those fields.
        self.uploads: list[str] = []
        self.markdown_calls: list[str] = []
        self.markdown_fields: list[dict[str, str]] = []
        # `gh issue create` failing outright (no Issue, no URL printed).
        self.create_failure: str | None = None
        # A failed `gh issue view --json comments` read (Issue #2364).
        self.comment_read_failure: str | None = None
        # A failed `gh issue list` read (Issue #2756 failure path).
        self.issue_list_failure: str | None = None
        # The whole-set label replacement fails server-side (Issue #2369):
        # "before" leaves the labels untouched, "applied" is GitHub's
        # documented lost-response shape — the request DID land and the
        # answer never arrived (Issue #2426).
        self.fail_label_replace_status: int | None = None
        self.fail_label_replace_after_apply = False
        # The Nth ordinary read answers GitHub's primary-limit sentence
        # instead of its data; the exempt `rate_limit` probe answers the
        # reset (Issue #2757).
        self.primary_limit_at_read: int | None = None
        self.primary_limit_reset = 1900000000
        self.primary_limit_reads = 0
        self._clock = 0

    # --- state arrangement (what a test does instead of patching) -------

    def add_issue(self, number: int, *, title: str = "Issue", body: str = "",
                  labels: tuple[str, ...] = (), milestone: int | None = None,
                  state: str = "open", parent: int | None = None,
                  author: str = "issue-author") -> None:
        self.issues[number] = {
            "number": number, "title": title, "body": body,
            "state": state, "labels": list(labels), "milestone": milestone,
            "comments": [], "blocked_by": [], "parent": parent,
            # The claim scans fetch `author` for the thin-ticket gate
            # (Issue #1336); `login` is the field `clarify` mentions.
            "author": {"login": author},
            "_created": self._next_clock(),
        }

    def add_commit_pull_request(self, sha: str, number: int, *,
                                title: str = "Change",
                                body: str = "") -> None:
        """The pull request GitHub closes for one commit (Issue #2608)."""
        self.commit_prs[sha] = [{
            "number": number, "title": title, "body": body,
        }]

    def add_blocker(self, number: int, blocker: int, *,
                    state: str = "OPEN") -> None:
        """Record the native blockedBy relation GitHub keeps on `number`."""
        self.issues[number]["blocked_by"].append(
            {"number": blocker, "state": state}
        )

    def comment(self, number: int, body: str, *, login: str = "maintainer",
                association: str = "MEMBER") -> None:
        """Add a human comment with an explicit author association."""
        self._append_comment(
            self.issues[number], body, login=login,
            association=association,
        )

    def _append_comment(self, issue: dict, body: str, *, login: str,
                        association: str) -> dict:
        """Append one comment carrying GitHub's own id and URL.

        Every real comment has a REST id and a permalink; the in-place
        edit path (`repos/{repo}/issues/comments/{id}` PATCH) reads the
        id from the URL, so the fake must answer the same shape.
        """
        clock = self._next_clock()
        comment = {
            "id": 1000 + clock,
            "url": (
                f"https://github.com/{self.repo}/issues/{issue['number']}"
                f"#issuecomment-{1000 + clock}"
            ),
            "author": {"login": login},
            "authorAssociation": association,
            "createdAt": self._next_stamp(),
            "body": body,
        }
        issue["comments"].append(comment)
        return comment

    def add_pr(self, number: int, *, head: str, base: str = "main",
               state: str = "OPEN", oid: str = "0" * 40,
               url: str | None = None, checks: tuple[dict, ...] = (),
               merged_at: str | None = None, body: str = "",
               merge_commit: str | None = None,
               title: str = "Pull request",
               cross_repository: bool = False,
               closing_issues: tuple[int, ...] = (),
               commits: tuple[str, ...] = ()) -> None:
        owner, name = self.repo.split("/", 1)
        self.prs[number] = {
            "number": number, "title": title, "state": state,
            "headRefName": head,
            "baseRefName": base, "headRefOid": oid,
            "url": url or f"https://github.com/{self.repo}/pull/{number}",
            "statusCheckRollup": list(checks), "comments": [],
            # "gh pr view --json reviews" (the review timeline read, Issue
            # #2390's shared material includes PR feedback).
            "reviews": [],
            "mergedAt": merged_at,
            # The fields `_query_open_prs` asks for and the review gates
            # read: the PR body (run marker / Fixes keyword) and the
            # head-repo identity (`_pr_head_repo`'s same-repo check).
            "baseRefOid": "0" * 40,
            "body": body,
            "headRepository": {"name": name},
            "headRepositoryOwner": {"login": owner},
            # The merge commit (`gh pr view --json mergeCommit`): GitHub's
            # documented `{"oid": ...}` object for a merged PR, null for a
            # PR that never merged (Issue #1895).
            "mergeCommit": {"oid": merge_commit} if merge_commit else None,
            # GitHub's own "this PR's head is not in this repository"
            # (Issue #2234): a fork PR that reuses the delivery branch name.
            "isCrossRepository": cross_repository,
            # The Issue a delivery PR closes and the commits it carries
            # (`gh pr list --json closingIssuesReferences`, `gh pr view
            # --json commits`): the insights delivery read asks for both
            # (Issue #2608).
            "closingIssuesReferences": [
                {"number": issue,
                 "repository": {"owner": {"login": owner}, "name": name}}
                for issue in closing_issues
            ],
            "commits": [{"oid": sha} for sha in commits],
            "_created": self._next_clock(),
        }

    def add_milestone(self, number: int, *, title: str,
                      open_issues: int = 0, state: str = "open") -> None:
        """Seed one Milestone; `open_issues` is GitHub's OWN counter —
        the authority the release completeness gate reads (Issue #663),
        stored verbatim, never derived from the issue list. `state` is
        the milestone's lifecycle ("open"/"closed") — the idle advance
        sweep and the CLI set command read it."""
        self.milestones[number] = {
            "number": number, "title": title, "state": state,
            "open_issues": open_issues,
        }

    def add_check_runs(self, commit: str, runs: list[dict]) -> None:
        self.check_runs[commit] = runs

    def add_branch(self, name: str, *, protected: bool = False,
                   protection: dict | None = None,
                   head: str | None = None) -> None:
        """Seed one branch as the merge-gate preflight reads it: the
        branch's `protected` flag and, for a protected branch, the
        classic protection resource. `protection=None` on a protected
        branch is GitHub's 404 for protection the token cannot see
        (Issue #1174); an unseeded branch is a 404 too — the fake never
        invents protection state.

        `head` is the branch's CURRENT head (the `branches/{branch}`
        resource's `commit.sha`, Issue #1825); it stays empty unless the
        test seeds it, and an empty head never reads as a real commit."""
        self.branches[name] = {"protected": protected,
                               "protection": protection, "head": head}

    def set_rulesets_failure(self, mode: str) -> None:
        """Make the branch-rules endpoint fail as GitHub does: `plan`
        is the documented plan-limit 403 (a private repository on
        GitHub Free cannot carry rulesets, Issue #1361), `forbidden`
        the permission 403 of a token without administration
        permission."""
        self.rulesets_failure = mode

    def add_collaborator(self, login: str, permission: str = "admin") -> None:
        """Seed one user's repository permission ("admin"/"write"/...).

        An unseeded login is GitHub's 404 for a user this token cannot
        see: the fake never invents access it was not given.
        """
        self.collaborators[login] = permission

    def set_check_read_failure(
        self, enabled: bool = True, *,
        message: str = "gh: Resource not accessible by integration (HTTP 403)",
    ) -> None:
        """Refuse the PR's check read like an unapproved App permission.

        `message` is the refusal the fake raises, so a test can also model
        every OTHER failed read (a 404, a 5xx) on the same call.
        """
        self.check_read_failure = message if enabled else None

    def set_owner_type(self, account_type: str) -> None:
        """Set the repository owner's account type (User/Organization)."""
        self.owner_type = account_type

    def set_permission_failure(self, login: str) -> None:
        """Make that user's permission read fail server-side (a 5xx)."""
        self.permission_failure = login

    def refuse_nth_read_with_primary_limit(
        self, read_number: int, *, reset: int = 1900000000,
    ) -> None:
        """Answer the Nth ordinary gh read with GitHub's primary limit.

        Every command except the exempt `gh api rate_limit` probe counts
        as a read. The refusal carries GitHub's GraphQL sentence and no
        response headers, as the real CLI does for `gh pr view`; the
        probe answers `reset` for the GraphQL resource.
        """
        self.primary_limit_at_read = read_number
        self.primary_limit_reset = reset

    def fail_label_edit(self, verb: str, label: str) -> None:
        """Make one `gh issue edit --add/--remove-label` write fail."""
        self.fail_label_edits.add((verb, label))

    def fail_label_replace(self, *, status: int | None = None,
                           applied: bool = False) -> None:
        """Make the whole-set `PUT .../labels` replacement fail.

        `status` makes it a GitHub server-side failure (retried and
        settled by a read); `applied` applies the labels FIRST and still
        answers with the failure — a lost response over an executed
        mutation.
        """
        self.fail_label_replace_status = status
        self.fail_label_replace_after_apply = applied

    def set_repo_config(self, text: str) -> None:
        """Seed the repository's default `.github/orbi.toml` — the
        contents API serves it back base64-encoded, the same shape
        `read_repo_config` parses. A `config_path` override is not
        modeled: a read of any other path fails fast as unsupported."""
        self.repo_config = text

    # --- the gh process seam ---------------------------------------------

    def __call__(self, command: list[str], *, cwd=None,
                 timeout=None, **kwargs) -> str:
        self.commands.append(list(command))
        # The adapter appends `--include` to a `gh api` command so it can
        # read the response status (Issue #1760). gh prints the status line
        # and the headers in front of the body: the fake answers that same
        # documented shape, and a `--include` it was not given changes
        # nothing.
        include = command[-1:] == ["--include"]
        if include:
            command = command[:-1]
        payload = self._answer(command)
        return _with_response_headers(payload) if include else payload

    def _answer(self, command: list[str]) -> str:
        # `failure_log_level` and other adapter logging hints are not
        # command semantics — the fake answers argv, log decoration is
        # the caller's business.
        if len(command) < 2 or command[:1] != ["gh"]:
            return self._unsupported(command)
        if command[:3] == ["gh", "api", "rate_limit"]:
            # GitHub's documented endpoint exempt from the primary limit.
            return json.dumps({"resources": {
                "core": {"reset": self.primary_limit_reset},
                "graphql": {"reset": self.primary_limit_reset},
            }})
        if self.primary_limit_at_read is not None:
            self.primary_limit_reads += 1
            if self.primary_limit_reads == self.primary_limit_at_read:
                raise subprocess.CalledProcessError(
                    1, command,
                    stderr="GraphQL: API rate limit already exceeded "
                           "for user ID 1.",
                )
        verb = command[1]
        if verb == "issue" and len(command) > 2:
            return self._issue(command[2:])
        if verb == "pr" and len(command) > 2:
            return self._pr(command[2:])
        if verb == "api" and len(command) > 2:
            return self._api(command[2:])
        if verb == "auth" and command[2:4] == ["status", "--hostname"]:
            return (
                "github.com\n"
                f"  ✓ Logged in to github.com account {self.login}"
                " (keyring)\n"
                "  - Active account: true\n"
                "  - Git operations protocol: https\n"
            )
        return self._unsupported(command)

    # --- issue verbs -------------------------------------------------------

    # The flags each verb implements; anything else fails fast (real gh
    # errors on an unknown flag, and silently ignoring a filter would
    # widen the match set — the same wrong-answer class as an
    # uninterpreted search qualifier).
    _ISSUE_FLAGS = {
        "view": ("--repo", "--json"),
        "edit": ("--repo", "--add-label", "--remove-label", "--milestone",
                 "--add-sub-issue", "--add-blocked-by", "--body"),
        "comment": ("--repo", "--body"),
        "close": ("--repo", "--reason", "--comment"),
        "create": ("--repo", "--title", "--body", "--milestone", "--label",
                   "--attach"),
        "reopen": ("--repo",),
    }

    def _issue(self, args: list[str]) -> str:
        sub = args[0]
        if sub == "list":
            return self._issue_list(args[1:])
        if sub == "create":
            return self._issue_create(args[1:])
        if sub not in self._ISSUE_FLAGS:
            self._unsupported(["gh", "issue", sub])
        number = int(args[1])
        issue = self._issue_or_fail(number)
        flags = self._flags(args[2:])
        self._known_flags(
            flags, self._ISSUE_FLAGS[sub], ["gh", "issue", sub]
        )
        self._repo_or_fail((flags.get("--repo") or [self.repo])[0])
        if sub == "view":
            return json.dumps(
                self._issue_fields(issue, flags["--json"][0].split(","))
            )
        if sub == "edit":
            self._issue_edit(issue, flags)
            return ""
        if sub == "comment":
            comment = self._append_comment(
                issue, flags["--body"][0], login=self.login,
                association="NONE",
            )
            # gh 2.100.0 prints the created comment's permalink on stdout
            # (prShared.createComment); the adapter returns it so a caller
            # can link that comment (Issue #2287).
            return comment["url"]
        if sub == "reopen":
            # The documented `gh issue reopen`: a closed Issue reads OPEN
            # again and keeps its body, labels and relations.
            issue["state"] = "open"
            return ""
        # `close` — the last verb `_ISSUE_FLAGS` admits above. Its
        # `--comment` posts the closing comment as the same verb's effect
        # (the answer's receipt rides the Issue close, Issue #2337).
        issue["state"] = "closed"
        if "--comment" in flags:
            self._append_comment(
                issue, flags["--comment"][0], login=self.login,
                association="NONE",
            )
        return ""

    def _issue_create(self, args: list[str]) -> str:
        """`gh issue create` for the `orbi add`/`orbi suggest` path.

        The new Issue takes the next free number and the requested
        Milestone (by title, the way the real CLI resolves it); the
        returned URL is the observable result.
        """
        flags = self._flags(args)
        self._known_flags(
            flags, self._ISSUE_FLAGS["create"], ["gh", "issue", "create"],
        )
        if self.create_failure is not None:
            self._fail(1, self.create_failure)
        self._repo_or_fail((flags.get("--repo") or [self.repo])[0])
        title = (flags.get("--title") or [""])[0]
        body = (flags.get("--body") or [""])[0]
        refused = 0
        for reference in flags.get("--attach") or []:
            name = reference.removeprefix("./")
            if name in self.refuse_attachments:
                refused += 1
                continue
            self.uploads.append(name)
            body = body.replace(
                f"](./{name})",
                "](https://github.com/user-attachments/assets/"
                f"{len(self.uploads)})",
            )
        milestone = None
        if "--milestone" in flags:
            milestone = self._milestone_number(flags["--milestone"][0])
        number = max(self.issues) + 1 if self.issues else 1
        # `gh` creates the Issue as the authenticated account, which is
        # this runner: the author of engine-created tickets. GitHub reports
        # that account on the ISSUE as `app/<login>` (a real call against an
        # engine-created ticket answers {"is_bot": true, "login":
        # "app/orbi-build"}), while the same account's comments keep the
        # bare login (Issue #1927).
        self.add_issue(number, title=title, body=body, milestone=milestone,
                       labels=tuple(flags.get("--label") or []),
                       author=f"app/{self.login}")
        url = f"https://github.com/{self.repo}/issues/{number}"
        if refused:
            # gh 2.99 --attach: the Issue exists, one upload failed, the URL
            # is still printed and the exit code is non-zero.
            self._fail(
                1, f"gh: failed to upload {refused} attachment(s)", output=url,
            )
        return url

    def _milestone_number(self, title: str) -> int:
        for milestone in self.milestones.values():
            if milestone["title"] == title:
                return milestone["number"]
        self._fail(
            1,
            f"gh: Could not resolve to a Milestone with the title of "
            f"{title!r}.",
        )

    def _issue_list(self, args: list[str]) -> str:
        flags = self._flags(args)
        self._known_flags(
            flags,
            ("--repo", "--state", "--label", "--search", "--json",
             "--limit"),
            ["gh", "issue", "list"],
        )
        self._repo_or_fail((flags.get("--repo") or [self.repo])[0])
        if self.issue_list_failure is not None:
            self._fail(1, self.issue_list_failure)
        state = (flags.get("--state") or ["open"])[0]
        label = (flags.get("--label") or [None])[0]
        search = (flags.get("--search") or [None])[0]
        fields = flags["--json"][0].split(",")
        limit = int((flags.get("--limit") or ["30"])[0])
        (include, exclude, body_terms, title_terms, milestone_title,
         oldest_first) = self._parse_search(search)
        matches = [
            issue for issue in self.issues.values()
            if self._matches(issue, state, label, include, exclude,
                             body_terms, title_terms, milestone_title)
        ]
        matches.sort(key=lambda issue: issue["_created"],
                     reverse=not oldest_first)
        return json.dumps([
            self._issue_fields(issue, fields) for issue in matches[:limit]
        ])

    def _parse_search(self, search: str | None):
        """Split a search string into label groups, Milestone title, order.

        One `label:` qualifier may carry a comma-separated OR group
        (`label:a,b` — GitHub's documented OR within one qualifier, the
        same contract `orbi.claim` relies on); groups AND together. The
        order follows GitHub: results are newest-created first unless the
        documented `sort:created-asc` qualifier asks for the oldest first
        (Issue #1734's review scan). A quoted phrase is matched against
        the Issue BODY — the only form Orbi's scans use, the
        external-takeover prefilter `"orbi:external-pr" in:body`
        (Issue #842). An unrecognized qualifier fails fast: a scan the
        fake cannot interpret must never silently match nothing.
        """
        include: list[list[str]] = []
        exclude: list[str] = []
        body_terms: list[str] = []
        title_terms: list[str] = []
        milestone_title: str | None = None
        oldest_first = False
        if not search:
            return (include, exclude, body_terms, title_terms,
                    milestone_title, oldest_first)
        # `in:title` / `in:body` scope the quoted phrase written BEFORE
        # them (the documented GitHub qualifier the CI triage lookup
        # uses); an unscoped phrase matches the body, as before.
        pending: list[str] = []
        for qualifier, phrase, token in _SEARCH_TOKEN_RE.findall(search):
            if qualifier:
                if milestone_title is not None:
                    self._fail(
                        1, f"fake-gh: two milestone qualifiers: {search!r}"
                    )
                milestone_title = qualifier
            elif phrase:
                pending.append(phrase)
            elif token.startswith("-label:"):
                exclude.append(token[len("-label:"):])
            elif token.startswith("label:"):
                include.append(token[len("label:"):].split(","))
            elif token == "sort:created-asc":
                oldest_first = True
            elif token == "in:body":
                body_terms.extend(pending)
                pending = []
            elif token == "in:title":
                title_terms.extend(pending)
                pending = []
            else:
                self._fail(
                    1, f"fake-gh: unsupported search qualifier: {search!r}"
                )
        body_terms.extend(pending)
        return (include, exclude, body_terms, title_terms,
                milestone_title, oldest_first)

    def _matches(self, issue: dict, state: str, label: str | None,
                 include: list[list[str]], exclude: list[str],
                 body_terms: list[str], title_terms: list[str],
                 milestone_title: str | None) -> bool:
        # `--state all` lists both states (GitHub has no state filter to
        # apply); "open"/"closed" filter exactly.
        if state != "all" and issue["state"] != state:
            return False
        if label is not None and label not in issue["labels"]:
            return False
        for group in include:
            if not set(group) & set(issue["labels"]):
                return False
        if any(name in issue["labels"] for name in exclude):
            return False
        if any(term not in issue["body"] for term in body_terms):
            return False
        if any(term not in issue["title"] for term in title_terms):
            return False
        if milestone_title is not None:
            milestone = self.milestones.get(issue["milestone"])
            if milestone is None or milestone["title"] != milestone_title:
                return False
        return True

    def _issue_or_fail(self, number: int) -> dict:
        issue = self.issues.get(number)
        if issue is None:
            self._fail(
                1, f"gh: Could not resolve to an Issue with the number "
                f"of {number}."
            )
        return issue

    def _issue_edit(self, issue: dict, flags: dict) -> None:
        for verb, flag in (("add", "--add-label"),
                           ("remove", "--remove-label")):
            for label in flags.get(flag) or []:
                if (verb, label) in self.fail_label_edits:
                    self._fail(1, f"fake-gh: label edit failed: {label}")
        for label in flags.get("--add-label") or []:
            if label not in issue["labels"]:
                issue["labels"].append(label)
        for label in flags.get("--remove-label") or []:
            if label in issue["labels"]:
                issue["labels"].remove(label)
        if "--milestone" in flags:
            issue["milestone"] = self._milestone_number(
                flags["--milestone"][0]
            )
        # The documented `gh issue edit --body`: the issue keeps its
        # labels and relations and takes the new text.
        if "--body" in flags:
            issue["body"] = flags["--body"][0]
        for child_number in flags.get("--add-sub-issue") or []:
            self._issue_or_fail(int(child_number))["parent"] = issue["number"]
        for blocker_number in flags.get("--add-blocked-by") or []:
            blocker = self._issue_or_fail(int(blocker_number))
            if blocker["number"] not in {
                node["number"] for node in issue["blocked_by"]
            }:
                issue["blocked_by"].append({
                    "number": blocker["number"],
                    "state": blocker["state"].upper(),
                })

    def _issue_fields(self, issue: dict, fields: list[str]) -> dict:
        if "comments" in fields and self.comment_read_failure is not None:
            self._fail(1, self.comment_read_failure)
        rendered: dict = {}
        for field in fields:
            if field == "labels":
                rendered[field] = [
                    {"name": name} for name in issue["labels"]
                ]
            elif field == "milestone":
                milestone = self.milestones.get(issue["milestone"])
                rendered[field] = (
                    {"number": milestone["number"],
                     "title": milestone["title"]}
                    if milestone else None
                )
            elif field == "blockedBy":
                nodes = issue["blocked_by"]
                rendered[field] = {
                    "nodes": list(nodes), "totalCount": len(nodes),
                }
            elif field == "parent":
                # `gh issue view --json parent` reports the native parent
                # Issue object, or null when the Issue has none.
                parent = self.issues.get(issue.get("parent"))
                rendered[field] = None if parent is None else {
                    "number": parent["number"], "title": parent["title"],
                    "state": parent["state"].upper(),
                }
            elif field == "state":
                rendered[field] = issue["state"].upper()
            elif field == "updatedAt":
                rendered[field] = self._updated_at(issue)
            elif field == "url":
                rendered[field] = (
                    f"https://github.com/{self.repo}/issues/"
                    f"{issue['number']}"
                )
            elif field in issue:
                rendered[field] = issue[field]
            else:
                self._fail(
                    2, f"fake-gh: unsupported issue field: {field!r}"
                )
        return rendered

    # --- pr verbs -----------------------------------------------------------

    def _pr(self, args: list[str]) -> str:
        sub = args[0]
        if sub == "list":
            flags = self._flags(args[1:])
            self._known_flags(
                flags, ("--repo", "--state", "--head", "--json", "--limit"),
                ["gh", "pr", "list"],
            )
            self._repo_or_fail((flags.get("--repo") or [self.repo])[0])
            state = (flags.get("--state") or ["open"])[0]
            head = (flags.get("--head") or [None])[0]
            fields = flags["--json"][0].split(",")
            limit = int((flags.get("--limit") or ["30"])[0])
            if self.check_read_failure and "statusCheckRollup" in fields:
                self._fail(1, self.check_read_failure)
            matches = [
                pr for pr in self.prs.values()
                if pr["state"].lower() == state.lower()
                and (head is None or pr["headRefName"] == head)
            ]
            matches.sort(key=lambda pr: -pr["_created"])
            return json.dumps([
                {field: pr.get(field, False) if field == "isCrossRepository"
                 else pr[field] for field in fields}
                for pr in matches[:limit]
            ])
        number = int(args[1])
        pr = self.prs.get(number)
        if pr is None:
            self._fail(
                1, f"gh: Could not resolve to a pull request with the "
                f"number of {number}."
            )
        if sub == "comment":
            flags = self._flags(args[2:])
            self._known_flags(
                flags, ("--repo", "--body"), ["gh", "pr", "comment"]
            )
            self._repo_or_fail((flags.get("--repo") or [self.repo])[0])
            pr["comments"].append({
                "author": {"login": self.login},
                "authorAssociation": "NONE",
                "createdAt": self._next_stamp(),
                "body": flags["--body"][0],
            })
            return ""
        if sub == "edit":
            # `gh pr edit <n> --base <branch>` (Issue #2465: a delivery PR
            # follows the repository to its new base branch). The base
            # commit moves to the branch head GitHub reports, which is what
            # the real API returns on the next read.
            flags = self._flags(args[2:])
            self._known_flags(
                flags, ("--repo", "--base"), ["gh", "pr", "edit"],
            )
            self._repo_or_fail((flags.get("--repo") or [self.repo])[0])
            base = flags["--base"][0]
            pr["baseRefName"] = base
            pr["baseRefOid"] = (
                (self.branches.get(base) or {}).get("head") or "0" * 40
            )
            return ""
        if sub == "close":
            # `gh pr close <number> --repo <repo>` (Issue #2221: the stop
            # answer's close_external_pr / close_all). A PR that is already
            # closed answers like the real CLI: exit 1 with its sentence.
            flags = self._flags(args[2:])
            self._known_flags(
                flags, ("--repo", "--comment", "--delete-branch"),
                ["gh", "pr", "close"],
            )
            self._repo_or_fail((flags.get("--repo") or [self.repo])[0])
            if pr["state"].upper() == "CLOSED":
                self._fail(1, f"gh: PR #{number} is already closed")
            pr["state"] = "CLOSED"
            return ""
        flags = self._flags(args[2:])
        self._known_flags(flags, ("--repo", "--json"), ["gh", "pr", "view"])
        self._repo_or_fail((flags.get("--repo") or [self.repo])[0])
        fields = flags["--json"][0].split(",")
        if self.check_read_failure and "statusCheckRollup" in fields:
            # The App permission refusal on the check read (Issue #1918),
            # verbatim: `gh pr view` is a GraphQL subcommand, so the
            # failure carries GitHub's sentence and no response status.
            self._fail(1, self.check_read_failure)
        rendered = {}
        for field in fields:
            if field not in pr:
                self._fail(2, f"fake-gh: unsupported pr field: {field!r}")
            rendered[field] = pr[field]
        return json.dumps(rendered)

    # --- api verbs -----------------------------------------------------------

    def _markdown(self, args: list[str]) -> str:
        """`POST /markdown`: GitHub's documented render of one native image.

        Only a `gfm` render WITH the repository as `context` signs the
        image into a private-user-images address whose query IS the
        credential (Issue #2364); the endpoint's default `markdown` mode
        ignores `context` and leaves the bare
        `github.com/user-attachments/assets/...` src, which answers 404 to a
        download carrying no person's token (Issue #2387, its measurement of
        2026-11-25). A request naming another field is not modelled.
        """
        fields: dict[str, str] = {}
        index = 0
        while index < len(args):
            if args[index] not in ("-f", "--field") or index + 1 >= len(args):
                return self._unsupported(
                    ["gh", "api", "--method", "POST", "/markdown", *args]
                )
            key, _, value = args[index + 1].partition("=")
            fields[key] = value
            index += 2
        if "text" not in fields or set(fields) - {"text", "mode", "context"}:
            return self._unsupported(
                ["gh", "api", "--method", "POST", "/markdown", *args]
            )
        match = re.search(r"\((\S+)\)", fields["text"])
        if match is None:
            return self._unsupported(
                ["gh", "api", "--method", "POST", "/markdown", *args]
            )
        url = match.group(1)
        self.markdown_calls.append(url)
        self.markdown_fields.append(dict(fields))
        if fields.get("mode") != "gfm" or "context" not in fields:
            # The default `markdown` mode renders the text as written: the
            # native address stays bare and `context` is not even read.
            return f'<p><img src="{url}" alt="image" /></p>'
        self._repo_or_fail(fields["context"])
        number = len(self.markdown_calls)
        return (
            '<p><img src="https://private-user-images.githubusercontent.com/'
            f'1/{number}.png?jwt=signed-{number}" alt="image" /></p>'
        )

    def _api(self, args: list[str]) -> str:
        if args[:2] == ["--method", "POST"] and args[2:3] == ["/markdown"]:
            return self._markdown(args[3:])
        if args[:2] == ["--method", "PUT"]:
            return self._api_put(args[2:])
        if args[:2] == ["-X", "DELETE"]:
            # `gh api -X DELETE <path>`: the remote branch delete
            # (Issues #1478, #2221). Only the refs path is modelled, so a
            # mistyped delete fails fast instead of silently deleting
            # something else.
            match = (
                re.fullmatch(
                    r"repos/([^/]+/[^/]+)/git/refs/heads/(.+)", args[2],
                )
                if len(args) > 2 else None
            )
            if match is None:
                return self._unsupported(["gh", "api", *args])
            self._repo_or_fail(match.group(1))
            branch = match.group(2)
            if branch in self.deleted_branches:
                self._fail(1, "gh: Reference does not exist (HTTP 422)")
            self.deleted_branches.add(branch)
            return ""
        if "--method" in args and args[args.index("--method") + 1] == "PATCH":
            # gh accepts the flag on either side of the path; the adapter
            # writes `gh api <path> --method PATCH --field ...`.
            index = args.index("--method")
            return self._api_patch(args[:index] + args[index + 2:])
        path = args[0]
        flags = self._flags(args[1:])
        # The issue view can name an account as app/<login> (Issue #1927);
        # GitHub answers 404 for that path, as it does for any login this
        # token cannot see (Issue #2408).
        match = re.fullmatch(
            r"repos/([^/]+/[^/]+)/collaborators/((?:app/)?[^/]+)/permission",
            path,
        )
        if match:
            # The repository permission of one user (Issue #1806): the
            # documented effective permission, and GitHub's 404 for a user
            # this token cannot see.
            self._repo_or_fail(match.group(1))
            self._known_flags(flags, (), ["gh", "api", path])
            login = match.group(2)
            if self.permission_failure == login:
                self._fail(
                    1, "gh: Server Error (HTTP 500)", status=500,
                    reason="Internal Server Error",
                )
            permission = self.collaborators.get(login)
            if permission is None:
                self._fail(
                    1, f"gh: {login} is not a user (HTTP 404)", status=404,
                    reason="Not Found",
                )
            return json.dumps({"permission": permission,
                               "role_name": permission})
        match = re.fullmatch(
            r"repos/([^/]+/[^/]+)/milestones\?state=(all|open)&per_page=100",
            path,
        )
        if match:
            # The milestone LIST reads (`list_milestones` with all
            # states, `milestone_open_issue_count` with the open ones):
            # `--paginate --slurp` wraps one page as an array of arrays,
            # insertion order (GitHub returns creation order).
            self._repo_or_fail(match.group(1))
            self._known_flags(flags, ("--paginate", "--slurp"),
                              ["gh", "api", path])
            state = match.group(2)
            return json.dumps([[
                milestone for milestone in self.milestones.values()
                if state == "all" or milestone["state"] == state
            ]])
        match = re.fullmatch(
            r"repos/([^/]+/[^/]+)/commits/([^/]+)/pulls", path,
        )
        if match:
            # The per-commit pull-request read (Issue #2608): the insights
            # rework evidence names the change that reworked a delivery.
            # `--paginate` prints one array per page; the fake holds one.
            self._repo_or_fail(match.group(1))
            self._known_flags(flags, ("--paginate",),
                              ["gh", "api", path])
            return json.dumps(self.commit_prs.get(match.group(2), []))
        match = re.fullmatch(
            r"repos/([^/]+/[^/]+)/commits/([^/]+)/check-runs", path,
        )
        if match:
            # The paginated check-runs read (Issue #1993): the adapter asks
            # for `--paginate --slurp` — gh follows the Link header and
            # wraps the pages into one array, each page the REST resource
            # `{total_count, check_runs}`. The fake holds one page, so the
            # two-page merge is asserted at the seam (tests/test_github.py).
            self._repo_or_fail(match.group(1))
            self._known_flags(flags, ("--paginate", "--slurp"),
                              ["gh", "api", path])
            if not {"--paginate", "--slurp"} <= set(flags):
                self._unsupported(["gh", "api", path])
            runs = self.check_runs.get(match.group(2))
            if runs is None:
                self._fail(1, f"gh: HTTP 404: no commit {match.group(2)}")
            return json.dumps([{"total_count": len(runs), "check_runs": runs}])
        match = re.fullmatch(
            r"repos/([^/]+/[^/]+)/issues/(\d+)/comments", path,
        )
        if match:
            # The one paginated Issue-comment read (Issue #2406): gh
            # follows every REST page and `--slurp` wraps them into one
            # array of arrays. REST names the author `user` and the stamps
            # `created_at`/`author_association`; the adapter normalizes
            # them back to the shape the readers use.
            self._repo_or_fail(match.group(1))
            self._known_flags(flags, ("--paginate", "--slurp"),
                              ["gh", "api", path])
            if self.comment_read_failure is not None:
                self._fail(1, self.comment_read_failure)
            issue = self._issue_or_fail(int(match.group(2)))
            return json.dumps([[
                {
                    "id": comment.get("id"),
                    "node_id": comment.get("node_id"),
                    "url": comment.get("url"),
                    "body": comment.get("body"),
                    "user": comment.get("author"),
                    "created_at": comment.get("createdAt"),
                    "updated_at": comment.get("createdAt"),
                    "author_association": comment.get("authorAssociation"),
                }
                for comment in issue["comments"]
            ]])
        match = re.fullmatch(r"repos/([^/]+/[^/]+)", path)
        if match:
            # The repository resource: `owner.type` is what picks the
            # installation approval URL form (Issue #1918); a payload
            # without the merge-method booleans keeps the merge exec's
            # documented `--merge` fallback.
            self._repo_or_fail(match.group(1))
            return json.dumps({
                "owner": {
                    "login": match.group(1).split("/", 1)[0],
                    "type": self.owner_type,
                },
            })
        match = re.fullmatch(
            r"repos/([^/]+/[^/]+)/contents/\.github/orbi\.toml", path,
        )
        if match:
            self._repo_or_fail(match.group(1))
            if self.repo_config is None:
                self._fail(1, "gh: HTTP 404: not found")
            return json.dumps({
                "sha": hashlib.sha1(
                    self.repo_config.encode("utf-8"),
                ).hexdigest(),
                "content": base64.b64encode(
                    self.repo_config.encode("utf-8"),
                ).decode("ascii"),
            })
        match = re.fullmatch(
            r"repos/([^/]+/[^/]+)/branches/([^/]+)/protection", path,
        )
        if match:
            self._repo_or_fail(match.group(1))
            # GitHub's branch path carries the URL-encoded branch name
            # (`release%2F7`), the way the adapter quotes it.
            protection = self._branch_or_fail(
                unquote(match.group(2)))["protection"]
            if protection is None:
                self._fail(1, "gh: HTTP 404: Branch not protected")
            return json.dumps(protection)
        match = re.fullmatch(r"repos/([^/]+/[^/]+)/branches/([^/]+)", path)
        if match:
            self._repo_or_fail(match.group(1))
            branch = self._branch_or_fail(unquote(match.group(2)))
            return json.dumps({
                "protected": branch["protected"],
                "commit": {"sha": branch.get("head")},
            })
        match = re.fullmatch(
            r"repos/([^/]+/[^/]+)/rules/branches/([^/]+)", path,
        )
        if match:
            self._repo_or_fail(match.group(1))
            if self.rulesets_failure == "plan":
                self._fail(1, _PLAN_LIMIT_403)
            if self.rulesets_failure == "forbidden":
                self._fail(
                    1, "gh: Resource not accessible by integration (HTTP 403)"
                )
            # The documented empty result: no rule applies to the branch
            # (or the rulesets answered, and none blocks it).
            return "[]"
        return self._unsupported(["gh", "api", path])

    def _api_patch(self, args: list[str]) -> str:
        """The in-place Issue-comment edit (Issue #825's PATCH route).

        Only `repos/{repo}/issues/comments/{id}` with a single
        `--field body=<text>` is modelled: a mistyped write fails fast
        instead of silently editing something else.
        """
        if len(args) < 2:
            return self._unsupported(["gh", "api", "--method", "PATCH", *args])
        match = re.fullmatch(
            r"repos/([^/]+/[^/]+)/issues/comments/(\d+)", args[0],
        )
        if match is None:
            return self._unsupported(["gh", "api", "--method", "PATCH", *args])
        self._repo_or_fail(match.group(1))
        comment_id = int(match.group(2))
        flags = self._flags(args[1:])
        self._known_flags(
            flags, ("--field",), ["gh", "api", "--method", "PATCH", args[0]],
        )
        field = (flags.get("--field") or [""])[0]
        key, _, body = field.partition("=")
        if key != "body":
            return self._unsupported(["gh", "api", "--method", "PATCH", *args])
        for issue in self.issues.values():
            for comment in issue["comments"]:
                # The REST id is the id field, or the permalink's
                # `#issuecomment-<digits>` suffix: `gh issue view --json
                # comments` reports the GraphQL node id there, and the
                # PATCH route takes the REST id (Issue #1918).
                if comment_id in (comment.get("id"), _permalink_id(comment)):
                    comment["body"] = body
                    return json.dumps(comment)
        self._fail(1, f"gh: Could not resolve an Issue comment {comment_id}.")

    def _api_put_issue_labels(self, match, args: list[str]) -> str:
        """GitHub's "Set labels for an issue": the WHOLE set replaces the
        current one (`-f labels[]=name`). One request, so a failure
        changes nothing."""
        self._repo_or_fail(match.group(1))
        issue = self._issue_or_fail(int(match.group(2)))
        labels: list[str] = []
        index = 1
        while index < len(args):
            if args[index] != "-f" or index + 1 >= len(args):
                return self._unsupported(
                    ["gh", "api", "--method", "PUT", *args]
                )
            key, _separator, value = args[index + 1].partition("=")
            if key != "labels[]":
                return self._unsupported(
                    ["gh", "api", "--method", "PUT", *args]
                )
            labels.append(value)
            index += 2
        if self.fail_label_replace_status is not None                 and not self.fail_label_replace_after_apply:
            self._fail_replace()
        issue["labels"] = labels
        if self.fail_label_replace_status is not None:
            self._fail_replace()
        return json.dumps([{"name": name} for name in labels])

    def _fail_replace(self) -> None:
        """Answer the label replacement with a GitHub server-side 5xx."""
        self._fail(
            1, f"gh: Server Error (HTTP {self.fail_label_replace_status})",
            status=self.fail_label_replace_status,
            reason="Bad Gateway",
        )

    def _api_put(self, args: list[str]) -> str:
        """The contents API PUT (create/update a file) and the Issue
        whole-set label replacement (Issue #2369): `gh api --method PUT
        <path> -f key=value ...`. Only those paths are modelled, so a
        mistyped write fails fast instead of silently updating the wrong
        thing."""
        path = args[0]
        labels_match = re.fullmatch(
            r"repos/([^/]+/[^/]+)/issues/(\d+)/labels", path,
        )
        if labels_match is not None:
            return self._api_put_issue_labels(labels_match, args)
        match = re.fullmatch(
            r"repos/([^/]+/[^/]+)/contents/\.github/orbi\.toml", path,
        )
        if match is None:
            return self._unsupported(["gh", "api", "--method", "PUT", *args])
        self._repo_or_fail(match.group(1))
        fields: dict[str, str] = {}
        index = 1
        while index < len(args):
            if args[index] != "-f" or index + 1 >= len(args):
                return self._unsupported(
                    ["gh", "api", "--method", "PUT", *args]
                )
            key, _, value = args[index + 1].partition("=")
            fields[key] = value
            index += 2
        if set(fields) != {"message", "content", "sha"}:
            return self._unsupported(["gh", "api", "--method", "PUT", *args])
        try:
            self.repo_config = base64.b64decode(
                fields["content"], validate=True,
            ).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            self._fail(1, "fake-gh: content is not base64-encoded UTF-8")
        return json.dumps({
            "content": {"sha": fields["sha"]},
            "commit": {"sha": "0" * 40},
        })

    # --- shared helpers -------------------------------------------------------

    def _repo_or_fail(self, repo: str) -> None:
        if repo != self.repo:
            self._fail(
                1, f"fake-gh: repository mismatch: {repo} != {self.repo}"
            )

    def _branch_or_fail(self, name: str) -> dict:
        branch = self.branches.get(name)
        if branch is None:
            self._fail(1, f"gh: HTTP 404: Branch not found: {name}")
        return branch

    def _known_flags(self, flags: dict[str, list[str]], known,
                     context: list[str]) -> None:
        unknown = sorted(set(flags) - set(known))
        if unknown:
            self._unsupported([*context, *unknown])

    def _flags(self, args: list[str]) -> dict[str, list[str]]:
        """Group `--flag value...` argv segments. A value that itself
        starts with `--` is not supported (none of the adapter's
        payloads start that way)."""
        flags: dict[str, list[str]] = {}
        index = 0
        while index < len(args):
            argument = args[index]
            if not argument.startswith("--"):
                self._unsupported(["gh", *args])
            index += 1
            values = flags.setdefault(argument, [])
            while index < len(args) and not args[index].startswith("--"):
                values.append(args[index])
                index += 1
        return flags

    def _updated_at(self, issue: dict) -> str:
        """Issue `updatedAt`: changes whenever content is mutated."""
        content = {
            "title": issue.get("title"), "body": issue.get("body"),
            "state": issue.get("state"),
            "labels": list(issue.get("labels", [])),
            "comments": [
                (comment.get("id"), comment.get("body"))
                for comment in issue.get("comments", [])
            ],
        }
        fingerprint = hashlib.sha256(
            json.dumps(content, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        if issue.get("_content_fingerprint") != fingerprint:
            issue["_content_fingerprint"] = fingerprint
            issue["updatedAt"] = self._next_stamp()
        return issue["updatedAt"]

    def _next_clock(self) -> int:
        self._clock += 1
        return self._clock

    def _next_stamp(self) -> str:
        minutes, seconds = divmod(self._next_clock(), 60)
        return f"2026-09-13T00:{minutes:02d}:{seconds:02d}Z"

    def _fail(self, code: int, stderr: str, *,
              status: int | None = None, reason: str = "Error",
              output: str | None = None):
        """Raise a failed call; `status` also emits the response headers.

        A failed `gh api --include` prints the status line and headers
        in front of the (empty) body, which is how the adapter classifies
        the failure (Issue #1760). `output` is the stdout a real gh prints
        beside a failure (the created Issue's URL, Issue #2364).
        """
        if output is None:
            output = (
                _with_response_headers("", status, reason)
                if status is not None else ""
            )
        raise subprocess.CalledProcessError(
            code, ["gh"], output=output, stderr=stderr,
        )

    def _unsupported(self, command: list[str]):
        self._fail(
            2, "fake-gh: unsupported command: " + " ".join(command)
        )


def install_run_command(monkeypatch, fake) -> None:
    """Answer every `gh` call with `fake` at the ONE subprocess seam.

    A test that only needs a scripted answer installs it here instead of
    writing a new `monkeypatch.setattr` site in `tests/` (patch ratchet,
    Issue #789): the seam fan-out replaces `run_command` in every module
    that binds it, so the answer is the same one the `gh` CLI would give.
    """
    from seam import seam

    monkeypatch.setattr(seam, "run_command", fake)


def no_current_issue(monkeypatch) -> None:
    """Fake the `gh issue list` boundary: no current Issue is observed.

    A `doctor` report over a real loaded config reads the current Issue
    per source repo. Keeping that fake here, in the sanctioned fakes
    home, means the test patches the gh boundary once instead of adding
    an internal `cli_status.current_issue` coupling (patch ratchet,
    Issue #789).
    """
    from orbi import github

    monkeypatch.setattr(github, "run_gh_read_command", lambda *a, **k: "[]")


def live_pr_gh(real_run, *, pr_url: str, branch: str, run_id: str,
               head_of, issue_number: int = 3):
    """A `gh` responder for a REAL-git scene whose PR head moves.

    The delivery branch absorb (Issue #2273) moves the worktree's HEAD
    before the closeout push, so a fixed `headRefOid` would misreport the
    PR: `head_of()` reads it at call time. Everything that is not one of
    the two reads the closeout makes is delegated to `real_run` (git), so
    the scene keeps the real repository.
    """
    def run(command, **kwargs):
        if command[0] != "gh":
            return real_run(command, **kwargs)
        if command[1] == "issue" and command[2] == "view":
            return json.dumps({"state": "OPEN"})
        if command[1] == "api" and command[2].startswith("repos/"):
            return json.dumps({"fork": False, "parent": None})
        if command[1] == "pr" and command[2] == "list":
            return json.dumps([{
                "url": pr_url,
                "baseRefName": "main",
                "headRefName": branch,
                "headRefOid": head_of(),
                "body": (
                    f"<!-- orbi:run={run_id} -->\n\n"
                    f"Fixes #{issue_number}\n\nPlan"
                ),
            }])
        raise AssertionError(f"unexpected gh command: {command}")
    return run



def install_live_pr_gh(monkeypatch, *, real_run, pr_url: str, branch: str,
                       run_id: str, head_of, issue_number: int = 3) -> None:
    """Install the live-PR `gh` responder on the one subprocess seam.

    The patch lives here, not in the test: `tests/fakes/` is outside the
    patch ratchet (Issue #789), so a real-git scene answers GitHub without
    adding an internal patch site.
    """
    from seam import seam

    monkeypatch.setattr(
        seam, "run_command",
        live_pr_gh(
            real_run, pr_url=pr_url, branch=branch, run_id=run_id,
            head_of=head_of, issue_number=issue_number,
        ),
    )


def install_rejected_push(monkeypatch, *, stderr: str,
                          returncode: int = 1) -> None:
    """Install a rejected `git push` for the closeout's push leaf (#2273)."""
    from seam import seam

    def run(command, **kwargs):
        raise subprocess.CalledProcessError(
            returncode, command, stderr=stderr,
        )

    monkeypatch.setattr(seam, "run_git_network_command", run)


def install_broken_push(monkeypatch, *, stderr: str,
                        returncode: int = 128) -> None:
    """Install a push failure that is NOT an advanced-remote rejection."""
    install_rejected_push(monkeypatch, stderr=stderr, returncode=returncode)


def install_push_hook(monkeypatch, hook) -> None:
    """Run every network git command for real; call *hook(command)* before
    each `git push` (Issue #2530).

    A hook may raise to reject that push (the callable receives the push
    argv), so a test can advance the remote branch between the closeout's
    absorb and its push, or reject the one bounded retry, without stubbing
    Git itself. The patch site lives in `tests/fakes/` (the boundary fake
    contract), so an internal test file adds no new coupling.
    """
    from seam import seam

    real = seam.run_git_network_command

    def run(command, **kwargs):
        if command[0] == "git" and command[1] == "push":
            hook(command)
        return real(command, **kwargs)

    monkeypatch.setattr(seam, "run_git_network_command", run)


def install_rejected_delivery_push(monkeypatch, *, stderr: str,
                                   returncode: int = 1) -> None:
    """Reject the delivery `git push` while every other Git command runs.

    `install_rejected_push` raises for EVERY network command (the closeout
    pushes straight after its absorbs). The merge gate fetches and merges
    the base BEFORE its push, so its rejection needs the rest of that
    sequence intact (Issue #2401): only `git push` raises, the fetch and
    the read-backs still run for real.
    """
    from seam import seam

    real = seam.run_git_network_command

    def run(command, **kwargs):
        if command[0] == "git" and command[1] == "push":
            raise subprocess.CalledProcessError(
                returncode, command, stderr=stderr,
            )
        return real(command, **kwargs)

    monkeypatch.setattr(seam, "run_git_network_command", run)




def command_repo(command: list[str]) -> str | None:
    """The repository one gh argv names, if it names one."""
    for index, argument in enumerate(command):
        if argument in {"--repo", "-R"} and index + 1 < len(command):
            return command[index + 1]
    for argument in command:
        match = re.match(r"repos/([^/]+/[^/]+)(?:[/?]|$)", argument)
        if match:
            return match.group(1)
    return None


def install_fake_gh_repositories(monkeypatch, *repos: str) -> dict:
    """Answer each repository's gh argv from its own FakeGh (Issue #2253).

    The claim sweep can span more than one source repository; a single
    FakeGh refuses the other repository's `--repo`, so this dispatcher
    keeps one in-memory world per repository. A command that names no
    repository falls back to the first world.
    """
    fakes = {repo: FakeGh(repo) for repo in repos}
    fallback = next(iter(fakes.values()))

    def dispatch(command, **kwargs):
        fake = fakes.get(command_repo(command), fallback)
        return fake(command, **kwargs)

    install_run_command(monkeypatch, dispatch)
    return fakes


def install_absent_repo_policy(monkeypatch) -> None:
    """Answer the `.github/orbi.toml` read with GitHub's 404 (Issue #2253).

    A repository without a policy file is the host-config fallback — the
    answer the real `gh` gave for the placeholder repositories these tests
    use. The read is incidental to the scenario, so it is stubbed here;
    every other command still reaches the suite's external-command guard.
    """
    from seam import seam

    delegate = seam.run_command
    suffix = "/contents/.github/orbi.toml"

    def run(command, **kwargs):
        if (
            len(command) > 2
            and command[0:2] == ["gh", "api"]
            and command[2].endswith(suffix)
        ):
            raise subprocess.CalledProcessError(
                1, command,
                output='{"message":"Not Found","status":"404"}',
                stderr="gh: Not Found (HTTP 404)",
            )
        return delegate(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", run)



def install_progress_gh(monkeypatch, comments=None, *, comment_id: int = 77):
    """Answer the failure report's progress publisher (Issue #2253).

    Only the publisher's gh traffic is answered: the comment list read, a
    created comment and an in-place edit. Any other command fails the test
    loudly instead of reaching the subprocess seam.
    """
    from seam import seam

    calls: list[list[str]] = []

    def run(command, **kwargs):
        calls.append(list(command))
        if command[:2] == ["gh", "api"]:
            if "--method" not in command:
                return json.dumps([list(comments or [])])
            method = command[command.index("--method") + 1]
            if method == "POST":
                field = command[command.index("--field") + 1]
                body = field[len("body="):] if field.startswith("body=") else field
                return json.dumps({"id": comment_id, "body": body})
            return ""
        if command[:3] == ["gh", "issue", "view"] and command[-1:] == ["comments"]:
            return json.dumps({"comments": list(comments or [])})
        raise AssertionError(
            "unexpected external command: " + " ".join(command)
        )

    monkeypatch.setattr(seam, "run_command", run)
    return calls



def install_empty_issue_comments(monkeypatch) -> None:
    """Answer the Issue timeline read with no comments (Issue #2253).

    These scenes do not model comments; the read is a gh command like any
    other, so it is stubbed at the subprocess seam and every other command
    still reaches the suite's external-command guard.
    """
    from seam import seam

    delegate = seam.run_command

    def run(command, **kwargs):
        if command[:3] == ["gh", "issue", "view"] and command[-1:] == ["comments"]:
            return json.dumps({"comments": []})
        if (command[0] == "gh" and command[1] == "api" and "/comments" in command[2]
                and "--method" not in command):
            return json.dumps([[]])
        return delegate(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", run)



def install_pr_state_gh(monkeypatch, *, head_oid: str = "def",
                        mergeable: str = "MERGEABLE",
                        state: str = "OPEN", rollup=None) -> None:
    """Answer the merge gate's PR state read (Issue #2253).

    The review round reads the frozen PR's state, mergeability, head and
    check rollup once; this scene models a clean, mergeable head. Every
    other command still reaches the suite's external-command guard.
    """
    from seam import seam

    delegate = seam.run_command
    payload = {
        "state": state, "mergeable": mergeable, "headRefOid": head_oid,
        "statusCheckRollup": list(rollup or []),
    }

    def run(command, **kwargs):
        if command[:3] == ["gh", "pr", "view"]:
            return json.dumps(payload)
        return delegate(command, **kwargs)

    monkeypatch.setattr(seam, "run_command", run)
