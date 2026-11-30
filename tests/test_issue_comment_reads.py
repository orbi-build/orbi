"""One paginated Issue-comment read for every reader (Issue #2406).

GitHub serves Issue comments 30 per REST page. The progress publisher used
to parse a bare `--paginate` concatenation with one `json.loads` (which
fails past the first page), `github.issue_comments` read GraphQL (one
100-comment page), and the steering poll read the comments inside its
`gh issue view` snapshot. Every reader now consumes
`github.issue_comments`: one `--paginate --slurp` REST read, complete and
identical for all of them.
"""
import json
import time
from pathlib import Path

import orbi.gh_response as gh_response
import orbi.github as github
import orbi.pi_session as pi_session
import orbi.progress as progress
import orbi.ticket_command as ticket_command
from orbi import comment_trust
from orbi import config as config_domain
from orbi.delivery_scene import RunContext
from seam import seam
from tests.fakes.github import FakeGh

REPO = "owner/repo"
ISSUE = 5
RUN_ID = "abc12345"
OLD = "2000-01-01T00:00:00Z"


def _future() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 10))


def _fake_gh():
    """The shared GitHub fake, its comments split over two REST pages.

    The real API serves 30 comments per page; splitting the fake's one
    stored page proves the reader follows every page.
    """
    gh = FakeGh(REPO, login="orbi-bot")
    gh.add_issue(ISSUE, title="title", body="body")
    gh.comment(ISSUE, "first page", login="alice", association="MEMBER")
    gh.comment(
        ISSUE, "second page correction", login="bob", association="MEMBER",
    )
    gh.add_collaborator("alice", "admin")
    gh.add_collaborator("bob", "admin")
    gh.issues[ISSUE]["comments"][0]["createdAt"] = OLD

    def run(command, **kwargs):
        answer = gh_response.response_parts(gh(command, **kwargs))[2]
        if command[2].endswith("/comments") and "--method" not in command:
            page = json.loads(answer)[0]
            return json.dumps([page[:1], page[1:]])
        return answer

    run.gh = gh
    return run


def test_issue_comments_reads_every_rest_page_in_order(monkeypatch):
    monkeypatch.setattr(seam, "run_command", _fake_gh())
    comments = github.issue_comments(ISSUE, repo=REPO)
    assert [comment["body"] for comment in comments] == [
        "first page", "second page correction",
    ]
    # REST's own names are normalized to the shape every reader uses.
    assert comments[0]["author"] == {"login": "alice"}
    assert comments[0]["createdAt"] == OLD
    assert comments[0]["authorAssociation"] == "MEMBER"


def test_progress_publisher_reads_the_same_complete_list(monkeypatch):
    monkeypatch.setattr(seam, "run_command", _fake_gh())
    publisher = progress.ProgressPublisher(
        ISSUE, REPO, RUN_ID, run_command=_fake_gh(), language_code="en",
    )
    assert publisher.list_comments() == github.issue_comments(
        ISSUE, repo=REPO,
    )


def test_comment_trust_sees_the_comments_of_every_page(monkeypatch):
    monkeypatch.setattr(seam, "run_command", _fake_gh())
    block = comment_trust.trusted_issue_comments_block(
        github.issue_comments(ISSUE, repo=REPO), limit=20, repo=REPO,
    )
    assert "first page" in block
    assert "second page correction" in block


def _steering_check(monkeypatch, tmp_path: Path):
    """A run_pi whose steering poll reads the body/state snapshot and the
    one paginated comment read."""
    fake = _fake_gh()
    # The correction must be newer than THIS poll's session start.
    fake.gh.issues[ISSUE]["comments"][1]["createdAt"] = _future()
    monkeypatch.setattr(seam, "run_command", fake)
    monkeypatch.setitem(
        pi_session.__dict__, "issue_view",
        lambda *a, **k: {"body": "body", "state": "OPEN"},
    )
    monkeypatch.setitem(pi_session.__dict__, "changed_files", lambda *a, **k: [])
    monkeypatch.setitem(
        pi_session.__dict__, "activity_snapshot", lambda *a, **k: None,
    )
    captured = {}
    monkeypatch.setitem(
        pi_session.__dict__, "stream_pi",
        lambda command, **kw: captured.update(kw) or "done",
    )
    prompt = tmp_path / "prompt.md"
    prompt.write_text("system", encoding="utf-8")
    config = config_domain.RunnerConfig(
        prompt=prompt, repo_dir=tmp_path, source_repos=(REPO,),
        workspace_root=tmp_path, context_files=(), skills=(),
        base_branch="main", run_id=RUN_ID,
    )
    issue = {"number": ISSUE, "title": "title", "body": "body"}
    ctx = RunContext(RUN_ID, ISSUE, "branch", tmp_path, REPO)
    assert pi_session.run_pi(issue, ctx, config) == "done"
    return captured["watch"].steering_check


def test_steering_reads_the_comment_on_the_second_page(monkeypatch, tmp_path):
    check = _steering_check(monkeypatch, tmp_path)
    request = check()
    assert request is not None
    assert len(request.comment_ids) == 1
    assert "bob: second page correction" in request.context


# One REST comment record as GitHub returns it: ``url`` is the API
# address, ``html_url`` the page a person opens, and ``node_id`` the same
# global id the GraphQL read reported as ``id``.
REST_COMMENT = {
    "id": 123456,
    "node_id": "IC_kwDOABCDEF5abcdef",
    "url": "https://api.github.com/repos/owner/repo/issues/comments/123456",
    "html_url": "https://github.com/owner/repo/issues/5#issuecomment-123456",
    "body": "run it",
    "user": {"login": "maintainer", "type": "User"},
    "created_at": OLD,
    "author_association": "MEMBER",
}
# The same comment as the GraphQL read used to hand every reader.
GRAPHQL_COMMENT = {
    "id": "IC_kwDOABCDEF5abcdef",
    "url": "https://github.com/owner/repo/issues/5#issuecomment-123456",
    "body": "run it",
    "author": {"login": "maintainer"},
    "createdAt": OLD,
    "authorAssociation": "MEMBER",
}


def test_the_receipt_links_the_human_permalink_of_the_command_comment():
    """The receipt's ``- command comment:`` line names the comment a person
    can open. REST puts the API address in ``url`` and the permalink in
    ``html_url``, so the shared read must not turn that link into JSON.
    """
    comment = github._issue_comment(REST_COMMENT)
    assert ticket_command._command_comment_ref(comment, "en") == (
        "https://github.com/owner/repo/issues/5#issuecomment-123456"
    )


def test_a_receipt_posted_before_the_one_read_still_matches_its_command():
    """The receipt marker's ``comment=`` key is what stops a command being
    carried out twice. Every receipt already on a ticket stores the GraphQL
    node id, which REST still reports as ``node_id``, so the same command
    comment keeps the same key across the one read.
    """
    assert ticket_command.command_comment_key(
        github._issue_comment(REST_COMMENT)
    ) == ticket_command.command_comment_key(GRAPHQL_COMMENT) == (
        "IC_kwDOABCDEF5abcdef"
    )


def test_the_unused_node_id_resolver_is_gone():
    assert not hasattr(github, "issue_comment_rest_id")
