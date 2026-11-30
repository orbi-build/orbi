import json
import logging
import math
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

import orbi.runner as runner
import orbi.pi_session as pi_session
import orbi.steering as steering
from orbi import config as config_domain
from orbi.delivery_scene import RunContext
from orbi.pi_process import PiWatchOptions
from seam import seam
from tests.fakes.bootstrap_pi import make_fake_pi


@pytest.fixture(autouse=True)
def _repository_permissions(monkeypatch):
    """Issue #1806: the steering authors here can write to the
    repository (`alice`/`bob`); `bad` cannot. The read is answered
    here so the steering scan never reaches real GitHub."""
    permission = Mock(
        side_effect=lambda login, *, repo: "none" if login == "bad" else "admin",
    )
    monkeypatch.setattr(seam, "repository_permission", permission)
    monkeypatch.setattr(
        seam, "authenticated_github_login", lambda: "orbi-bot[bot]",
    )
    return permission



def _config(tmp_path: Path, **kwargs):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("system", encoding="utf-8")
    return config_domain.RunnerConfig(prompt=prompt, repo_dir=tmp_path,
        source_repos=("owner/repo",), workspace_root=tmp_path,
        context_files=(), skills=(), base_branch="main", base_sha="abc123def456",
        run_id="abc12345", **kwargs)


def _snapshot(comments, body="body", state="OPEN"):
    """The per-poll payload the steering check reads (Issues #1094, #2468):
    the same `gh issue view` that lists the comments also returns the body
    and the Issue state."""
    snapshot = {"comments": comments, "state": state}
    if body is not None:
        snapshot["body"] = body
    return snapshot


@pytest.fixture
def body_reads(monkeypatch):
    read = Mock()
    monkeypatch.setattr(seam, "run_gh_read_command", read)
    return read


def _editor_response(body, login):
    return json.dumps({"data": {"repository": {"issue": {
        "body": body, "editor": None if login is None else {"login": login},
    }}}})


@pytest.fixture
def body_steering_check(monkeypatch, tmp_path):
    def start(*snapshots):
        polls = iter(snapshots)
        current = {}

        def view(*args, **kwargs):
            current["snapshot"] = next(polls)
            return current["snapshot"]

        monkeypatch.setitem(pi_session.__dict__, "issue_view", view)
        monkeypatch.setitem(
            pi_session.__dict__, "issue_comments",
            lambda *a, **k: current["snapshot"].get("comments", []),
        )
        monkeypatch.setitem(pi_session.__dict__, "changed_files", lambda *a, **k: [])
        monkeypatch.setitem(pi_session.__dict__, "activity_snapshot", lambda *a, **k: None)
        captured = {}
        monkeypatch.setitem(pi_session.__dict__, "stream_pi",
            lambda command, **kw: captured.update(kw) or "done")
        issue = {"number": 2, "title": "title", "body": "original body"}
        ctx = RunContext("abc12345", 2, "branch", tmp_path, "owner/repo")
        assert pi_session.run_pi(issue, ctx, _config(tmp_path)) == "done"
        return captured["watch"].steering_check

    return start


def _new_steering_comment():
    future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 10))
    return {"id": "new", "createdAt": future, "author": {"login": "alice"},
            "body": "correct this"}


def test_a_steering_image_that_cannot_be_read_stops_the_session(tmp_path):
    """Issue #2390: an unreadable correction is the attachment stop.

    The poll never swallows it as a bypass: the session fails so the
    delivery's failure path reports the ONE `attachment_unavailable` stop.
    """
    from orbi import issue_images

    def check():
        raise issue_images.Unreadable(("shot",))

    with pytest.raises(issue_images.Unreadable, match="shot"):
        pi_session.stream_pi(
            make_fake_pi(tmp_path, session_records=[], sleep=0.2),
            ctx=RunContext("abc12345", 2, "branch", tmp_path, "o/r"),
            cwd=tmp_path, timeout=10,
            watch=PiWatchOptions(
                poll_interval=0.01, steering_poll_seconds=0.001,
                steering_check=check,
            ),
        )


def test_run_pi_steering_callback_filters_and_deduplicates(monkeypatch, tmp_path):
    future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 10))
    comments = [
        {"id": "old", "createdAt": "2000-01-01T00:00:00Z", "authorAssociation": "MEMBER", "author": {"login": "old"}, "body": "old"},
        {"id": "bad", "createdAt": future, "authorAssociation": "NONE", "author": {"login": "bad"}, "body": "ignore"},
        {"id": "new", "createdAt": future, "authorAssociation": "MEMBER", "author": {"login": "alice"}, "body": "correct this"},
    ]
    monkeypatch.setitem(pi_session.__dict__, "issue_view",
        lambda *a, **k: _snapshot(comments))
    monkeypatch.setitem(
        pi_session.__dict__, "issue_comments", lambda *a, **k: comments)
    monkeypatch.setitem(pi_session.__dict__, "comment_is_trusted", lambda c, *, repo: c["id"] == "new")
    monkeypatch.setitem(pi_session.__dict__, "changed_files", lambda *a, **k: [])
    monkeypatch.setitem(pi_session.__dict__, "activity_snapshot", lambda *a, **k: None)
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 2, "title": "title", "body": "body"}
    assert pi_session.run_pi(issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"), _config(tmp_path)) == "done"
    request = captured["watch"].steering_check()
    assert request.comment_ids == ("new",)
    assert "alice: correct this" in request.context
    assert captured["watch"].steering_check() is None


def _steering_check_for(monkeypatch, tmp_path, comments):
    """Start one run_pi session over `comments`; return its steering check."""
    monkeypatch.setitem(
        pi_session.__dict__, "issue_view", lambda *a, **k: _snapshot(comments),
    )
    monkeypatch.setitem(
        pi_session.__dict__, "issue_comments", lambda *a, **k: comments,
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
    issue = {"number": 2, "title": "title", "body": "body"}
    assert pi_session.run_pi(
        issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"),
        _config(tmp_path),
    ) == "done"
    return captured["watch"].steering_check


def _same_instant(epoch: float) -> dict[str, str]:
    """One whole second spelled the ways a producer may spell it."""
    moment = datetime.fromtimestamp(epoch, timezone.utc)
    return {
        "Z": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "+00:00": moment.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
        "+08:00": moment.astimezone(timezone(timedelta(hours=8))).strftime(
            "%Y-%m-%dT%H:%M:%S+08:00",
        ),
    }


def _stamped_comments(forms: dict[str, str]) -> list[dict]:
    return [
        {"id": key, "createdAt": stamp, "author": {"login": "alice"},
         "body": f"correction written as {key}"}
        for key, stamp in forms.items()
    ]


def test_the_same_instant_in_any_offset_gets_the_same_steering_decision(
    monkeypatch, tmp_path,
):
    """Issue #2398 acceptance 1: a comment stamped in the session's start
    second is no post-start correction, whichever offset spells it.

    Compared as strings, `…T08:00:00+08:00` sorts after `…T00:00:00Z` and
    the same instant became a "new" correction while its `Z` spelling was
    already seen — one instant, two decisions.
    """
    started = math.floor(time.time())
    comments = _stamped_comments(_same_instant(started))
    check = _steering_check_for(monkeypatch, tmp_path, comments)
    assert check() is None


def test_a_correction_after_the_start_second_steers_in_any_offset(
    monkeypatch, tmp_path,
):
    """The other half of acceptance 1: a post-start comment is a correction
    whatever offset it is written with."""
    forms = _same_instant(math.floor(time.time()) + 5)
    check = _steering_check_for(
        monkeypatch, tmp_path, _stamped_comments(forms),
    )
    request = check()
    assert request is not None
    assert request.comment_ids == tuple(forms)


def test_a_comment_without_a_usable_stamp_is_never_a_correction(
    monkeypatch, tmp_path,
):
    """No stamp means no trustworthy "after the start" decision (Issue #2398):
    the comment is decided as seen, never replayed as a correction."""
    comments = [{"id": "nostamp", "author": {"login": "alice"},
                 "body": "no timestamp"}]
    check = _steering_check_for(monkeypatch, tmp_path, comments)
    assert check() is None


def test_run_pi_steering_permission_read_failure_leaves_comment_for_next_poll(
    monkeypatch, tmp_path,
):
    """Issue #1996: a transient permission read failure must not consume
    the comment. Poll 1 raises (the caller logs `steering_poll_failed`
    and continues); poll 2 decides the trust and returns the comment."""
    future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 10))
    comments = [{
        "id": "new", "createdAt": future, "authorAssociation": "MEMBER",
        "author": {"login": "alice"}, "body": "correct this",
    }]
    monkeypatch.setitem(pi_session.__dict__, "issue_view",
        lambda *a, **k: _snapshot(comments))
    monkeypatch.setitem(
        pi_session.__dict__, "issue_comments", lambda *a, **k: comments)
    attempts = []
    def flaky_trust(comment, *, repo):
        attempts.append(comment["id"])
        if len(attempts) == 1:
            raise RuntimeError("gh: HTTP 502")
        return True
    monkeypatch.setitem(pi_session.__dict__, "comment_is_trusted", flaky_trust)
    monkeypatch.setitem(pi_session.__dict__, "changed_files", lambda *a, **k: [])
    monkeypatch.setitem(pi_session.__dict__, "activity_snapshot", lambda *a, **k: None)
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 2, "title": "title", "body": "body"}
    assert pi_session.run_pi(issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"), _config(tmp_path)) == "done"
    check = captured["watch"].steering_check
    # The failed trust read propagates to the poller, which bypasses it.
    with pytest.raises(RuntimeError, match="HTTP 502"):
        check()
    request = check()
    assert request is not None
    assert request.comment_ids == ("new",)
    assert "alice: correct this" in request.context
    assert attempts == ["new", "new"]


def test_run_pi_steering_untrusted_comment_is_decided_once(monkeypatch, tmp_path):
    """Issue #1996: an untrusted comment is seen after its trust decision,
    so later polls do not read its author's permission again."""
    future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 10))
    comments = [{
        "id": "bad", "createdAt": future, "authorAssociation": "NONE",
        "author": {"login": "bad"}, "body": "ignore",
    }]
    monkeypatch.setitem(pi_session.__dict__, "issue_view",
        lambda *a, **k: _snapshot(comments))
    monkeypatch.setitem(
        pi_session.__dict__, "issue_comments", lambda *a, **k: comments)
    attempts = []
    def untrusted(comment, *, repo):
        attempts.append(comment["id"])
        return False
    monkeypatch.setitem(pi_session.__dict__, "comment_is_trusted", untrusted)
    monkeypatch.setitem(pi_session.__dict__, "changed_files", lambda *a, **k: [])
    monkeypatch.setitem(pi_session.__dict__, "activity_snapshot", lambda *a, **k: None)
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 2, "title": "title", "body": "body"}
    assert pi_session.run_pi(issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"), _config(tmp_path)) == "done"
    check = captured["watch"].steering_check
    assert check() is None
    assert check() is None
    assert attempts == ["bad"]


def test_run_pi_steering_later_failure_keeps_earlier_comments_for_next_poll(
    monkeypatch, tmp_path,
):
    """Issue #1996: a poll whose trust read fails leaves EVERY comment it
    read undecided. Comment A is decided before B's read raises, so the
    poll's result is discarded by the poller and A must steer on the next
    poll instead of staying silently "seen"."""
    future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 10))
    comments = [
        {"id": "a", "createdAt": future, "authorAssociation": "MEMBER",
         "author": {"login": "alice"}, "body": "use tabs"},
        {"id": "b", "createdAt": future, "authorAssociation": "NONE",
         "author": {"login": "bad"}, "body": "ignore me"},
    ]
    monkeypatch.setitem(pi_session.__dict__, "issue_view",
        lambda *a, **k: _snapshot(comments))
    monkeypatch.setitem(
        pi_session.__dict__, "issue_comments", lambda *a, **k: comments)
    attempts = []
    def flaky_trust(comment, *, repo):
        attempts.append(comment["id"])
        if len(attempts) == 2:
            raise RuntimeError("gh: HTTP 502")
        return comment["id"] == "a"
    monkeypatch.setitem(pi_session.__dict__, "comment_is_trusted", flaky_trust)
    monkeypatch.setitem(pi_session.__dict__, "changed_files", lambda *a, **k: [])
    monkeypatch.setitem(pi_session.__dict__, "activity_snapshot", lambda *a, **k: None)
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 2, "title": "title", "body": "body"}
    assert pi_session.run_pi(issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"), _config(tmp_path)) == "done"
    check = captured["watch"].steering_check
    # Poll 1: A is decided trusted, then B's read raises — the poller drops
    # the whole poll (pi_process's `steering_poll_failed` bypass).
    with pytest.raises(RuntimeError, match="HTTP 502"):
        check()
    # Poll 2 decides both again; A was never consumed by the failed poll.
    request = check()
    assert request is not None
    assert request.comment_ids == ("a",)
    assert "alice: use tabs" in request.context
    assert "bad" not in request.context
    assert attempts == ["a", "b", "a", "b"]
    # Poll 3: both are decided and seen — no further read, no restart.
    assert check() is None
    assert attempts == ["a", "b", "a", "b"]


def test_run_pi_steering_poll_failure_is_bypassed(monkeypatch, tmp_path):
    monkeypatch.setitem(pi_session.__dict__, "issue_view", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 2, "title": "title", "body": "body"}
    assert pi_session.run_pi(issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"), _config(tmp_path)) == "done"
    assert captured["watch"].steering_check() is None


def test_stream_pi_steers_and_restarts(tmp_path):
    from tests.fakes.bootstrap_pi import make_fake_pi
    from orbi.pi_process import SteeringRequest
    calls = []
    command = make_fake_pi(tmp_path, session_records=[], stdout="ok", sleep=0.2)
    # Issue #1997: the context reaches Pi as a FILE named by the command's
    # `@<path>` argument; the steering restart rewrites that file.
    context_file = tmp_path / "task-context.md"
    context_file.write_text("initial context", encoding="utf-8")
    command.append(f"@{context_file}")
    def check():
        calls.append(1)
        if len(calls) == 1:
            return SteeringRequest("corrected", ("c1",), "alice")
        if len(calls) == 2:
            raise RuntimeError("offline")
        return None
    result = pi_session.stream_pi(command, ctx=RunContext("deadbeef", 24, "branch", tmp_path, "owner/repo"),
        watch=PiWatchOptions(poll_interval=0.01, steering_poll_seconds=0.01, steering_check=check), cwd=tmp_path)
    assert result == "ok"
    assert len(calls) >= 2
    # The corrected context replaced the FILE's content and the command's
    # argv is untouched: no restart re-sends the context as one string.
    assert context_file.read_text(encoding="utf-8") == "corrected"
    assert command[-1] == f"@{context_file}"


def test_steering_validation_and_limit(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="must be a number"):
        config_domain._positive_seconds({"x": "bad"}, "x", 1.0)
    with pytest.raises(ValueError, match="must be a positive number of seconds"):
        config_domain._positive_seconds({"x": 0}, "x", 1.0)
    assert config_domain._positive_seconds({}, "x", 2.0) == 2.0
    config = _config(tmp_path, steering_max_rounds=0)
    monkeypatch.setitem(pi_session.__dict__, "issue_view",
        lambda *a, **k: _snapshot([], body="b"))
    monkeypatch.setitem(pi_session.__dict__, "issue_comments", lambda *a, **k: [])
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 3, "title": "t", "body": "b"}
    pi_session.run_pi(issue, RunContext("abc12345", 3, "branch", tmp_path, "owner/repo"), config)
    assert captured["watch"].steering_check() is None
    assert captured["watch"].steering_check() is None


def test_run_pi_steering_body_edit_restarts(monkeypatch, tmp_path, body_reads):
    """A body edit between claim and poll steers exactly like a new
    comment (Issue #1094): the request carries the 「正文已更新」 header and
    the edited text, and the SAME edited body on the next poll is inert —
    the recorded body became the edited one."""
    monkeypatch.setitem(pi_session.__dict__, "issue_view",
        lambda *a, **k: _snapshot([], body="edited body"))
    monkeypatch.setitem(pi_session.__dict__, "issue_comments", lambda *a, **k: [])
    body_reads.return_value = _editor_response("edited body", "alice")
    monkeypatch.setitem(pi_session.__dict__, "changed_files", lambda *a, **k: [])
    monkeypatch.setitem(pi_session.__dict__, "activity_snapshot", lambda *a, **k: None)
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 2, "title": "title", "body": "original body"}
    assert pi_session.run_pi(issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"), _config(tmp_path)) == "done"
    request = captured["watch"].steering_check()
    assert request is not None
    assert request.comment_ids == ()
    assert request.body_revision is True
    assert "正文已更新" in request.context
    assert "edited body" in request.context
    assert captured["watch"].steering_check() is None
    assert body_reads.call_count == 1


def test_run_pi_steering_untrusted_body_reported_once_then_trusted_edit_steers(
    body_steering_check, body_reads, caplog,
):
    untrusted = _snapshot([], "untrusted direction")
    trusted = _snapshot([], "maintainer direction")
    check = body_steering_check(untrusted, untrusted, trusted)
    body_reads.side_effect = [
        _editor_response("untrusted direction", "bad"),
        _editor_response("maintainer direction", "alice"),
    ]

    assert check() is None
    assert check() is None
    request = check()
    assert request is not None and request.body_revision is True
    assert "maintainer direction" in request.context
    assert "untrusted direction" not in request.context
    assert body_reads.call_count == 2
    warnings = [
        (record.levelno, record.getMessage())
        for record in caplog.records
        if "steering_body_untrusted" in record.getMessage()
    ]
    assert warnings == [
        (logging.WARNING, "steering_body_untrusted issue=owner/repo#2 editor=bad"),
    ]


def test_run_pi_steering_body_without_editor_is_ignored(
    body_steering_check, body_reads, caplog,
):
    check = body_steering_check(_snapshot([], "unattributed direction"))
    body_reads.return_value = _editor_response("unattributed direction", None)

    assert check() is None
    assert "steering_body_untrusted issue=owner/repo#2 editor=-" in caplog.messages


def test_run_pi_steering_untrusted_body_and_trusted_comment_steers_comment_only(
    body_steering_check, body_reads,
):
    snapshot = _snapshot([_new_steering_comment()], "untrusted direction")
    check = body_steering_check(snapshot, snapshot)
    body_reads.return_value = _editor_response("untrusted direction", "bad")

    request = check()
    assert request is not None
    assert request.comment_ids == ("new",)
    assert request.body_revision is False
    assert "alice: correct this" in request.context
    assert "untrusted direction" not in request.context
    assert check() is None
    assert body_reads.call_count == 1


@pytest.mark.parametrize("failure", ["editor read", "editor permission", "comment permission"])
def test_run_pi_steering_body_read_failure_consumes_nothing(
    failure, body_steering_check, body_reads, _repository_permissions,
):
    snapshot = _snapshot([_new_steering_comment()], "polled direction")
    check = body_steering_check(
        snapshot, snapshot, _snapshot(snapshot["comments"], "maintainer direction"),
    )
    response = _editor_response("maintainer direction", "bob")
    error = RuntimeError("gh: HTTP 502")
    body_reads.return_value = response
    if failure == "editor read":
        body_reads.side_effect = [error, response]
    else:
        failed_login = "bob" if failure == "editor permission" else "alice"

        def permission(login, *, repo):
            if login == failed_login:
                _repository_permissions.side_effect = None
                raise error
            return "admin"

        _repository_permissions.side_effect = permission
        _repository_permissions.return_value = "admin"

    with pytest.raises(RuntimeError, match="HTTP 502"):
        check()
    request = check()
    assert request is not None and request.body_revision is True
    assert request.comment_ids == ("new",)
    assert "maintainer direction" in request.context
    assert check() is None
    assert body_reads.call_count == 2


@pytest.mark.parametrize("body", ["verified direction", "original body"])
def test_run_pi_steering_uses_body_returned_with_editor(body, body_steering_check, body_reads):
    check = body_steering_check(_snapshot([], "unchecked direction"))
    body_reads.return_value = _editor_response(body, "alice")

    request = check()
    if body == "original body":
        assert request is None
    else:
        assert request is not None and request.body_revision is True
        assert body in request.context
        assert "unchecked direction" not in request.context


def test_run_pi_steering_unchanged_body_stays_silent(monkeypatch, tmp_path):
    """Body unchanged and no new comments: no request, no restart
    (today's behaviour, Issue #1094)."""
    monkeypatch.setitem(pi_session.__dict__, "issue_view",
        lambda *a, **k: _snapshot([]))
    monkeypatch.setitem(pi_session.__dict__, "issue_comments", lambda *a, **k: [])
    monkeypatch.setitem(pi_session.__dict__, "changed_files", lambda *a, **k: [])
    monkeypatch.setitem(pi_session.__dict__, "activity_snapshot", lambda *a, **k: None)
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 2, "title": "title", "body": "body"}
    assert pi_session.run_pi(issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"), _config(tmp_path)) == "done"
    assert captured["watch"].steering_check() is None


def test_run_pi_steering_body_edit_and_comment_is_one_request(monkeypatch, tmp_path, body_reads):
    """A body edit and a trusted new comment in the same poll produce ONE
    request carrying both — one restart, never two (Issue #1094)."""
    future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 10))
    comments = [
        {"id": "new", "createdAt": future, "authorAssociation": "MEMBER", "author": {"login": "alice"}, "body": "and this"},
    ]
    monkeypatch.setitem(pi_session.__dict__, "issue_view",
        lambda *a, **k: _snapshot(comments, body="edited body"))
    monkeypatch.setitem(pi_session.__dict__, "issue_comments", lambda *a, **k: comments)
    body_reads.return_value = _editor_response("edited body", "alice")
    monkeypatch.setitem(pi_session.__dict__, "comment_is_trusted", lambda c, *, repo: c["id"] == "new")
    monkeypatch.setitem(pi_session.__dict__, "changed_files", lambda *a, **k: [])
    monkeypatch.setitem(pi_session.__dict__, "activity_snapshot", lambda *a, **k: None)
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 2, "title": "title", "body": "original body"}
    assert pi_session.run_pi(issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"), _config(tmp_path)) == "done"
    request = captured["watch"].steering_check()
    assert request is not None
    assert request.comment_ids == ("new",)
    assert request.body_revision is True
    assert "正文已更新" in request.context
    assert "edited body" in request.context
    assert "alice: and this" in request.context
    assert captured["watch"].steering_check() is None


def test_run_pi_steering_body_edit_respects_round_limit(monkeypatch, tmp_path, body_reads):
    """At `steering_max_rounds` a body edit is ignored with the existing
    `steering_limit_reached` event — no restart (Issue #1094)."""
    polls = iter([
        _snapshot([], body="first edit"),
        _snapshot([], body="second edit"),
        _snapshot([], body="second edit"),
    ])
    current = {}

    def view(*args, **kwargs):
        current["snapshot"] = next(polls)
        return current["snapshot"]

    monkeypatch.setitem(pi_session.__dict__, "issue_view", view)
    monkeypatch.setitem(
        pi_session.__dict__, "issue_comments",
        lambda *a, **k: current["snapshot"].get("comments", []),
    )
    body_reads.side_effect = [
        _editor_response("first edit", "alice"),
        _editor_response("second edit", "alice"),
    ]
    notice = Mock()
    monkeypatch.setitem(steering.__dict__, "comment_issue", notice)
    events = []
    monkeypatch.setitem(pi_session.__dict__, "event",
                      lambda kind, **kw: events.append(kind))
    monkeypatch.setitem(steering.__dict__, "event",
                      lambda kind, **kw: events.append(kind))
    monkeypatch.setitem(pi_session.__dict__, "changed_files", lambda *a, **k: [])
    monkeypatch.setitem(pi_session.__dict__, "activity_snapshot", lambda *a, **k: None)
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 2, "title": "title", "body": "original body"}
    config = _config(tmp_path, steering_max_rounds=1)
    assert pi_session.run_pi(issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"), config) == "done"
    check = captured["watch"].steering_check
    first = check()
    assert first is not None and first.body_revision is True
    assert check() is None
    assert "steering_limit_reached" in events
    notice.assert_called_once()


def test_run_pi_steering_limit_notifies_once_for_late_comment(monkeypatch, tmp_path):
    future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 10))
    polls = iter([
        _snapshot([{
            "id": "late-1", "createdAt": future,
            "authorAssociation": "MEMBER", "author": {"login": "alice"},
            "body": "please use the new direction",
        }]),
        _snapshot([{
            "id": "late-1", "createdAt": future,
            "authorAssociation": "MEMBER", "author": {"login": "alice"},
            "body": "please use the new direction",
        }, {
            "id": "late-2", "createdAt": future,
            "authorAssociation": "MEMBER", "author": {"login": "bob"},
            "body": "another correction",
        }]),
    ])
    current = {}

    def view(*args, **kwargs):
        current["snapshot"] = next(polls)
        return current["snapshot"]

    monkeypatch.setitem(pi_session.__dict__, "issue_view", view)
    monkeypatch.setitem(
        pi_session.__dict__, "issue_comments",
        lambda *a, **k: current["snapshot"].get("comments", []),
    )
    monkeypatch.setitem(pi_session.__dict__, "changed_files", lambda *a, **k: [])
    monkeypatch.setitem(pi_session.__dict__, "activity_snapshot", lambda *a, **k: None)
    comments = []
    monkeypatch.setitem(steering.__dict__, "comment_issue",
        lambda number, *, repo, body: comments.append((number, repo, body)))
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 2, "title": "title", "body": "body"}
    config = _config(tmp_path, steering_max_rounds=0)
    assert pi_session.run_pi(issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"), config) == "done"
    check = captured["watch"].steering_check
    assert check() is None
    assert check() is None
    assert len(comments) == 1
    assert "<!-- orbi:run=abc12345 -->" in comments[0][2]
    assert "steering limit" in comments[0][2]
    assert "not applied" in comments[0][2]
    assert "run_id=abc12345" in comments[0][2]


def test_run_pi_steering_limit_notice_follows_the_language(monkeypatch, tmp_path):
    """Issue #1702: the steering-limit notice is catalog text rendered
    with the run's bound message language; the run marker and the
    visible run_id field stay raw."""
    future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 10))
    late = _snapshot([{
        "id": "late", "createdAt": future, "authorAssociation": "MEMBER",
        "author": {"login": "alice"}, "body": "correction",
    }])
    monkeypatch.setitem(pi_session.__dict__, "issue_view",
                        lambda *a, **k: late)
    monkeypatch.setitem(
        pi_session.__dict__, "issue_comments",
        lambda *a, **k: late["comments"],
    )
    monkeypatch.setitem(pi_session.__dict__, "changed_files", lambda *a, **k: [])
    monkeypatch.setitem(pi_session.__dict__, "activity_snapshot", lambda *a, **k: None)
    comments = []
    monkeypatch.setitem(steering.__dict__, "comment_issue",
        lambda number, *, repo, body: comments.append((number, repo, body)))
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 2, "title": "title", "body": "body"}
    config = _config(
        tmp_path, steering_max_rounds=0, message_language="zh",
        status_url="https://tasks.example.org/status?repo=o%2Fr",
    )
    assert pi_session.run_pi(issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"), config) == "done"
    assert captured["watch"].steering_check() is None
    assert len(comments) == 1
    assert "<!-- orbi:run=abc12345 -->" in comments[0][2]
    assert "已达到修正次数上限，因此这条修正未被执行。" in comments[0][2]
    assert "run_id=abc12345" in comments[0][2]
    # Issue #1826: the notice carries the task identity and the
    # operator's fixed project status link in the bound language.
    assert "**#2 title**" in comments[0][2]
    assert (
        "**项目状态：**[查看项目状态]"
        "(https://tasks.example.org/status?repo=o%2Fr)"
    ) in comments[0][2]


def test_run_pi_steering_limit_notice_failure_is_bypassed(monkeypatch, tmp_path):
    future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 10))
    late = _snapshot([{
        "id": "late", "createdAt": future, "authorAssociation": "MEMBER",
        "author": {"login": "alice"}, "body": "correction",
    }])
    monkeypatch.setitem(pi_session.__dict__, "issue_view",
                        lambda *a, **k: late)
    monkeypatch.setitem(
        pi_session.__dict__, "issue_comments",
        lambda *a, **k: late["comments"],
    )
    events = []
    monkeypatch.setitem(pi_session.__dict__, "event",
                      lambda kind, **kw: events.append(kind))
    monkeypatch.setitem(steering.__dict__, "event",
                      lambda kind, **kw: events.append(kind))
    monkeypatch.setitem(steering.__dict__, "comment_issue",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 2, "title": "title", "body": "body"}
    config = _config(tmp_path, steering_max_rounds=0)
    assert pi_session.run_pi(issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"), config) == "done"
    assert captured["watch"].steering_check() is None
    assert "steering_limit_notice_failed" in events


def test_run_pi_steering_snapshot_without_body_stays_inert(monkeypatch, tmp_path):
    """A payload without a body field cannot prove a body edit: body
    steering stays inert for that poll, comment steering unchanged."""
    monkeypatch.setitem(pi_session.__dict__, "issue_view",
        lambda *a, **k: _snapshot([], body=None))
    monkeypatch.setitem(pi_session.__dict__, "issue_comments", lambda *a, **k: [])
    monkeypatch.setitem(pi_session.__dict__, "changed_files", lambda *a, **k: [])
    monkeypatch.setitem(pi_session.__dict__, "activity_snapshot", lambda *a, **k: None)
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 2, "title": "title", "body": "body"}
    assert pi_session.run_pi(issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"), _config(tmp_path)) == "done"
    assert captured["watch"].steering_check() is None


def test_run_pi_steering_malformed_payload_is_bypassed(monkeypatch, tmp_path):
    """A payload whose comments field is not an array fails the poll the
    same way a fetch error does: the steering_poll_failed bypass, never
    a restart (Issue #1094 keeps #1002's bypass shape)."""
    events = []
    monkeypatch.setitem(pi_session.__dict__, "issue_view",
        lambda *a, **k: {"body": "body"})
    monkeypatch.setitem(
        pi_session.__dict__, "issue_comments",
        lambda *a, **k: (_ for _ in ()).throw(
            ValueError("issue comments must be a JSON array")),
    )
    monkeypatch.setitem(pi_session.__dict__, "event",
                      lambda kind, **kw: events.append(kind))
    monkeypatch.setitem(steering.__dict__, "event",
                      lambda kind, **kw: events.append(kind))
    monkeypatch.setitem(pi_session.__dict__, "changed_files", lambda *a, **k: [])
    monkeypatch.setitem(pi_session.__dict__, "activity_snapshot", lambda *a, **k: None)
    captured = {}
    monkeypatch.setitem(pi_session.__dict__, "stream_pi", lambda command, **kw: captured.update(kw) or "done")
    issue = {"number": 2, "title": "title", "body": "body"}
    assert pi_session.run_pi(issue, RunContext("abc12345", 2, "branch", tmp_path, "owner/repo"), _config(tmp_path)) == "done"
    assert captured["watch"].steering_check() is None
    assert "steering_poll_failed" in events


def test_resume_context_renders_body_revision(tmp_path, monkeypatch):
    """The body revision renders under the 「正文已更新」 header with the full
    edited body; a comment rides the same resume context under its own
    「新评论」 header (Issue #1094)."""
    from seam import seam
    monkeypatch.setattr(seam, "run_command", lambda *a, **k: "")
    monkeypatch.setitem(pi_session.__dict__, "activity_snapshot", lambda *a, **k: None)
    context = pi_session.resume_context(
        tmp_path, body_revision={"issue": 9, "body": "new direction"},
    )
    assert context is not None
    assert "正文已更新" in context
    assert "Issue #9" in context
    assert "new direction" in context
    combined = pi_session.resume_context(
        tmp_path,
        [{"issue": 9, "author": {"login": "alice"}, "body": "note"}],
        body_revision={"issue": 9, "body": "new direction"},
    )
    assert "正文已更新" in combined
    assert "新评论" in combined
    assert "new direction" in combined
    assert "alice: note" in combined


def test_load_config_rejects_invalid_steering_values(tmp_path):
    path = tmp_path / "orbi.toml"
    path.write_text('source_repos = ["owner/repo"]\nsteering_enabled = "yes"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="steering_enabled"):
        config_domain.load_config(path)
    path.write_text('source_repos = ["owner/repo"]\nsteering_max_rounds = true\n', encoding="utf-8")
    with pytest.raises(ValueError, match="steering_max_rounds"):
        config_domain.load_config(path)
