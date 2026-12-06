"""One implementation for posting and editing an Orbi comment (Issue #2407).

Every path that posts or edits an Orbi Issue comment — the status writers,
the progress publisher, the runner health escalation and the slash-command
receipt — goes through the ONE comment writer (`orbi.comment_write`), so all
of them get the same rendering (`comment_format.format_status_comment`:
secret redaction and the runner fingerprint), the same bounded write retry
and the same duplicate check.

The fakes sit at the ONE subprocess seam (`seam.run_command`), so the real
argv and the adapter's real parsing are exercised.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

import pytest

from orbi import (
    comment_write, failure, github, milestone_command, progress,
    runner_health, ticket_command,
)
from seam import seam

# The health scene's own helpers and its "the REAL check runs here" fixture:
# the conftest default stubs `run_health_check` for the dispatch tests.
from tests.test_runner_health import (
    FakeRunCommand, _use_real_health_check, make_config, run_entry,
    write_state,
)

SRC = Path(__file__).resolve().parent.parent / "src" / "orbi"
REPO = "owner/repo"
ISSUE = 41
RUN_ID = "abc12345"
TOKEN = "sk-ant-api03-" + "a" * 40
REDACTED = "sk-ant-api03-<redacted>"
# The runner footer every posted or edited comment carries last.
RUNNER_MARKER_RE = re.compile(r"\n\n<!-- runner=[^>]+ -->$")


@pytest.fixture(autouse=True)
def _real_health_check(_use_real_health_check):
    """The health path's real implementation (see its own contract)."""
    return _use_real_health_check


# --- 1. one implementation: the comment verb has one owning module ---------

# The one argv a comment post may have (the comment writer's own command
# line). A module assembling it is a second implementation.
COMMENT_VERB_PATTERNS = (r'"issue",\s*"comment"',)
COMMENT_WRITER = "comment_write.py"


def _comment_verb_offenders(src_dir: Path) -> dict[str, list[str]]:
    """Every module in `src_dir` that still assembles `gh issue comment`."""
    offenders: dict[str, list[str]] = {}
    for path in sorted(src_dir.glob("*.py")):
        if path.name == COMMENT_WRITER:
            continue
        source = path.read_text(encoding="utf-8")
        found = [
            pattern for pattern in COMMENT_VERB_PATTERNS
            if re.search(pattern, source)
        ]
        if found:
            offenders[path.name] = found
    return offenders


def test_the_issue_comment_verb_lives_only_in_the_comment_writer():
    assert _comment_verb_offenders(SRC) == {}, (
        "these modules assemble a gh Issue comment instead of calling "
        f"orbi.comment_write.comment_issue: {_comment_verb_offenders(SRC)}"
    )


def test_the_comment_verb_scan_catches_a_second_implementation(tmp_path):
    """The positive control: the guard above is not vacuous."""
    (tmp_path / COMMENT_WRITER).write_text(
        '"gh", "issue", "comment"\n', encoding="utf-8",
    )
    (tmp_path / "rogue.py").write_text(
        '"gh", "issue", "comment"\n', encoding="utf-8",
    )
    assert _comment_verb_offenders(tmp_path) == {
        "rogue.py": [COMMENT_VERB_PATTERNS[0]],
    }


# --- the gh comment seam ----------------------------------------------------

def _server_error(command):
    """A transient GitHub-side failure (the retry's own trigger)."""
    return subprocess.CalledProcessError(
        1, command, stderr="gh: Server Error (HTTP 502)",
    )


def _gh_api(command) -> bool:
    """True for a `gh api` request (the create, the edit and the read)."""
    return command[0] == "gh" and command[1] == "api"


def _gh_comment_post(command) -> bool:
    """True for the delivery-record post's argv (`gh issue comment`)."""
    return command[0:3] in (["gh", "issue", "comment"],)


class CommentSeam:
    """The gh seam for comment writes: records argv and answers the reads.

    `lose_response` models the failure the duplicate check exists for: the
    write REACHED GitHub (the comment is stored) and its response was lost.
    `failures` is one entry per write attempt; `None` lets that attempt
    through.
    """

    def __init__(self, *, existing=(), failures=(), permalink=True,
                 lose_response=False, create_response=None):
        self.calls: list[list[str]] = []
        self.comments = list(existing)
        self.failures = list(failures)
        self.permalink = permalink
        self.lose_response = lose_response
        # A raw answer the create route returns instead of the record.
        self.create_response = create_response
        self.next_id = 700

    def __call__(self, command, **_kwargs):
        self.calls.append(list(command))
        if _gh_comment_post(command):
            return self._post(command)
        if _gh_api(command) and "--method" in command:
            return self._write(command)
        return self._read(command)

    def _post(self, command):
        if self.failures:
            raise self.failures.pop(0)(command)
        comment = self._append(command[command.index("--body") + 1])
        if self.lose_response:
            self.lose_response = False
            raise _server_error(command)
        return comment["url"] if self.permalink else ""

    def _write(self, command):
        if self.failures:
            raise self.failures.pop(0)(command)
        field = command[command.index("--field") + 1]
        body = field[len("body="):]
        if command[command.index("--method") + 1] == "POST":
            if self.create_response is not None:
                return self.create_response
            comment = self._append(body)
            if self.lose_response:
                self.lose_response = False
                raise _server_error(command)
            return json.dumps(comment)
        comment_id = int(command[2].rsplit("/", 1)[-1])
        for comment in self.comments:
            if comment["id"] == comment_id:
                comment["body"] = body
                return json.dumps(comment)
        return ""

    def _read(self, command):
        """The Issue's comments in the ONE shared read's real shape
        (Issue #2406): `gh api --paginate --slurp` answers an array of
        pages, each holding REST comment records (numeric `id`, `user`,
        `created_at`)."""
        assert "--paginate" in command and "--slurp" in command, command
        return json.dumps([
            [{**comment, "user": {"login": "orbi-build"},
              "created_at": "2026-01-01T00:00:00Z"}
             for comment in self.comments]
        ])

    def _append(self, body):
        self.next_id += 1
        comment = {
            "id": self.next_id, "body": body,
            "url": f"https://github.com/{REPO}/issues/{ISSUE}"
                   f"#issuecomment-{self.next_id}",
        }
        self.comments.append(comment)
        return comment

    def writes(self, verb: str = "comment") -> list[list[str]]:
        if verb == "comment":
            return [c for c in self.calls if c[:3] == ["gh", "issue", "comment"]]
        return [
            c for c in self.calls
            if c[:2] == ["gh", "api"] and verb.upper() in c
        ]


def _posted_body(seam_fake: CommentSeam) -> str:
    writes = seam_fake.writes()
    assert writes, f"no gh issue comment write: {seam_fake.calls}"
    return writes[-1][writes[-1].index("--body") + 1]


def _created_body(seam_fake: CommentSeam) -> str:
    writes = seam_fake.writes("post")
    assert writes, f"no comment create: {seam_fake.calls}"
    field = writes[-1][writes[-1].index("--field") + 1]
    return field[len("body="):]


def _edited_body(seam_fake: CommentSeam) -> str:
    writes = seam_fake.writes("patch")
    assert writes, f"no comment PATCH: {seam_fake.calls}"
    field = writes[-1][writes[-1].index("--field") + 1]
    return field[len("body="):]


def _assert_shared_rendering(body: str) -> None:
    """What every post and edit must carry: redaction + identity footer."""
    assert TOKEN not in body, body
    assert REDACTED in body, body
    assert RUNNER_MARKER_RE.search(body), body


# --- 2. every post and edit path renders through the shared writer ---------

def test_the_status_post_redacts_a_token(monkeypatch):
    fake = CommentSeam()
    monkeypatch.setattr(seam, "run_command", fake)
    comment_write.comment_issue(ISSUE, repo=REPO, body=f"Orbi failed: boom {TOKEN}")
    _assert_shared_rendering(_posted_body(fake))


def test_the_status_edit_redacts_a_token(monkeypatch):
    fake = CommentSeam(existing=[{"id": 4711, "body": "old"}])
    monkeypatch.setattr(seam, "run_command", fake)
    comment_write.update_issue_comment(
        4711, repo=REPO, body=f"Orbi failed again: boom {TOKEN}",
    )
    _assert_shared_rendering(_edited_body(fake))


def test_the_progress_comment_post_and_edit_redact_a_token(monkeypatch):
    fake = CommentSeam()
    monkeypatch.setattr(seam, "run_command", fake)
    publisher = progress.ProgressPublisher(
        ISSUE, REPO, RUN_ID, run_command=fake, language_code="en",
    )
    comment_id = publisher.ensure(
        f"{progress.run_marker(RUN_ID)}\n**Orbi progress** {TOKEN}",
    )
    _assert_shared_rendering(_created_body(fake))
    assert comment_id == fake.comments[-1]["id"]
    publisher.patch(
        f"{progress.run_marker(RUN_ID)}\n**Orbi progress** again {TOKEN}",
    )
    _assert_shared_rendering(_edited_body(fake))


def test_the_runner_health_escalation_redacts_a_token(tmp_path, monkeypatch):
    write_state(tmp_path, {
        "runs": [
            run_entry(REPO, ISSUE, "00000001", TOKEN),
            run_entry(REPO, ISSUE, "00000002", TOKEN),
            run_entry(REPO, ISSUE, "00000003", TOKEN),
        ],
        "last_pickup_ts": time.time(), "alerted": [],
    })
    # The merged repository language is read through the shared seam; no
    # repository policy means the host language.
    monkeypatch.setattr(seam, "run_command", lambda *args, **kwargs: "{}")
    fake = FakeRunCommand({
        "journalctl --user -u orbi@1.service": "",
        "journalctl --user -u orbi@2.service": "",
    })
    assert runner_health.run_health_check(
        make_config(tmp_path), run_command=fake,
    ) == [f"repeated_failure:{REPO}#{ISSUE}"]
    comments = fake.commands("gh issue comment")
    assert len(comments) == 1
    _assert_shared_rendering(comments[0][comments[0].index("--body") + 1])


def test_the_command_receipt_redacts_a_token(monkeypatch):
    fake = CommentSeam()
    monkeypatch.setattr(seam, "run_command", fake)
    ticket_command._post_command_receipt(
        REPO, 436, [], {"id": 11},
        spec=milestone_command.MILESTONE_COMMAND,
        marker="orbi-milestone-command-rejected",
        summary="**`/orbi milestone` command not applied**",
        argument="v9.9.9", reason=f"the token {TOKEN} was refused",
        language_code="en",
    )
    _assert_shared_rendering(_posted_body(fake))


def test_a_transient_502_on_a_command_receipt_is_retried_once(monkeypatch):
    """The receipt takes the shared write retry (Issue #2420): a transient
    GitHub failure on the first write is retried and posts ONE receipt."""
    fake = CommentSeam(failures=[_server_error])
    monkeypatch.setattr(seam, "run_command", fake)
    monkeypatch.setattr(github.time, "sleep", lambda _delay: None)
    ticket_command._post_command_receipt(
        REPO, 436, [], {"id": 11},
        spec=milestone_command.MILESTONE_COMMAND,
        marker="orbi-milestone-command-rejected",
        summary="**`/orbi milestone` command not applied**",
        argument="v9.9.9", reason="the milestone does not exist",
        language_code="en",
    )
    assert len(fake.writes()) == 2, "the transient receipt write was not retried"
    assert len(fake.comments) == 1, "the receipt was posted more than once"
    assert "orbi-milestone-command-rejected" in _posted_body(fake)


# --- 3. the shared write retry and the duplicate check ---------------------

def test_a_transient_502_on_a_post_is_retried(monkeypatch):
    fake = CommentSeam(failures=[_server_error])
    monkeypatch.setattr(seam, "run_command", fake)
    monkeypatch.setattr(github.time, "sleep", lambda _delay: None)

    url = comment_write.comment_issue(ISSUE, repo=REPO, body="Orbi failed: boom")

    assert url.endswith(f"#issuecomment-{fake.next_id}")
    assert len(fake.writes()) == 2, "the transient write must be retried"
    assert len(fake.comments) == 1


def test_a_lost_response_does_not_post_the_comment_twice(monkeypatch):
    """The failure the duplicate check exists for: the write landed and its
    response was lost, so the retry finds the comment instead of posting a
    second one."""
    fake = CommentSeam(lose_response=True)
    monkeypatch.setattr(seam, "run_command", fake)
    monkeypatch.setattr(github.time, "sleep", lambda _delay: None)

    url = comment_write.comment_issue(ISSUE, repo=REPO, body="Orbi failed: boom")

    assert url == "", "a settled duplicate reports no permalink"
    assert len(fake.writes()) == 1, "the duplicate was posted twice"
    assert len(fake.comments) == 1


def test_a_failed_confirmation_read_does_not_post_the_comment_twice(
    monkeypatch,
):
    """Issue #2338: a failed confirmation read is not a verified absence.

    The write landed, its response was lost, and the read that would
    confirm it keeps failing. Unknown is never absence, so the write is
    not repeated: one comment stays on the Issue, and the read failure is
    surfaced as the transient (retryable) failure it is.
    """
    class Unreadable(CommentSeam):
        """The confirmation read cannot answer: present/absent unknown."""

        def _read(self, command):
            raise subprocess.TimeoutExpired(command, 30)

    fake = Unreadable(lose_response=True)
    monkeypatch.setattr(seam, "run_command", fake)
    monkeypatch.setattr(github.time, "sleep", lambda _delay: None)

    with pytest.raises(subprocess.CalledProcessError) as raised:
        comment_write.comment_issue(ISSUE, repo=REPO, body="Orbi failed: boom")

    assert len(fake.writes()) == 1, (
        "the comment was posted again over an unknown confirmation"
    )
    assert len(fake.comments) == 1
    assert failure.classify(
        failure.failure_detail(raised.value), error=raised.value,
    ).reason_code == "github_transient"


def test_the_progress_post_returns_the_created_record(monkeypatch):
    """The create route answers the comment object, so the publisher resumes
    its own comment by the record's id (Issue #2407)."""
    fake = CommentSeam()
    monkeypatch.setattr(seam, "run_command", fake)

    record = comment_write.post_issue_comment(
        ISSUE, repo=REPO, body="**Orbi progress**",
    )

    assert record["id"] == fake.comments[-1]["id"]
    assert record["body"] == fake.comments[-1]["body"]


def test_a_transient_502_on_a_progress_post_is_retried(monkeypatch):
    fake = CommentSeam(failures=[_server_error])
    monkeypatch.setattr(seam, "run_command", fake)
    monkeypatch.setattr(github.time, "sleep", lambda _delay: None)

    record = comment_write.post_issue_comment(
        ISSUE, repo=REPO, body="**Orbi progress**",
    )

    assert len(fake.writes("post")) == 2
    assert len(fake.comments) == 1
    assert record["id"] == fake.comments[0]["id"]


def test_a_post_response_without_an_integer_id_is_rejected(monkeypatch):
    fake = CommentSeam(create_response=json.dumps({"body": "no id"}))
    monkeypatch.setattr(seam, "run_command", fake)

    with pytest.raises(ValueError, match="integer id"):
        comment_write.post_issue_comment(ISSUE, repo=REPO, body="x")


def test_a_settled_post_whose_comment_is_not_listed_is_rejected(monkeypatch):
    """The write reported no record (a settled duplicate) and the Issue does
    not carry the body: the publisher cannot resume a comment it cannot
    identify, so it fails fast instead of tracking a wrong id."""
    fake = CommentSeam(
        create_response="",
        # The list carries a foreign comment: it is not this post's
        # comment.
        existing=[{"id": 3, "body": "another comment"}],
    )
    monkeypatch.setattr(seam, "run_command", fake)

    with pytest.raises(ValueError, match="does not list it"):
        comment_write.post_issue_comment(ISSUE, repo=REPO, body="x")


def test_a_settled_post_whose_listed_comment_carries_no_rest_id_fails(
        monkeypatch,
):
    """The listed record matched the body but carries no numeric id and
    no permalink: the publisher cannot resume it, so it fails fast."""
    fake = CommentSeam(lose_response=True)
    monkeypatch.setattr(seam, "run_command", fake)
    monkeypatch.setattr(github.time, "sleep", lambda _delay: None)

    original = fake._append

    def append_without_id(body):
        comment = original(body)
        comment.pop("id")
        comment.pop("url")
        return comment

    fake._append = append_without_id

    with pytest.raises(ValueError, match="no REST id"):
        comment_write.post_issue_comment(ISSUE, repo=REPO, body="x")


def test_an_edit_of_an_unknown_comment_id_writes_nothing_back(monkeypatch):
    """A PATCH the store does not carry is still one write: the fake answers
    it and the edit raises nothing, because the response is not read."""
    fake = CommentSeam(existing=[{"id": 4711, "body": "old"}])
    monkeypatch.setattr(seam, "run_command", fake)

    comment_write.update_issue_comment(999, repo=REPO, body="new body")

    assert fake.writes("patch")
    assert [comment["body"] for comment in fake.comments] == ["old"]


def test_a_settled_post_resolves_the_rest_id_from_the_listed_record(
        monkeypatch,
):
    """The duplicate check reads the Issue through the ONE paginated read
    (Issue #2406): the record the publisher resumes must carry that record's
    numeric REST id — `int(record["id"])` reads it on the real shape."""
    fake = CommentSeam(lose_response=True)
    monkeypatch.setattr(seam, "run_command", fake)
    monkeypatch.setattr(github.time, "sleep", lambda _delay: None)

    record = comment_write.post_issue_comment(
        ISSUE, repo=REPO, body="**Orbi progress**",
    )

    assert record["id"] == fake.comments[0]["id"]
    assert isinstance(record["id"], int), record


def test_the_progress_comment_finds_its_id_after_a_lost_response(monkeypatch):
    """A settled duplicate reports no record; the publisher still resumes the
    ONE comment instead of posting a second."""
    fake = CommentSeam(lose_response=True)
    monkeypatch.setattr(seam, "run_command", fake)
    monkeypatch.setattr(github.time, "sleep", lambda _delay: None)
    publisher = progress.ProgressPublisher(
        ISSUE, REPO, RUN_ID, run_command=fake, language_code="en",
    )

    comment_id = publisher.ensure(
        f"{progress.run_marker(RUN_ID)}\n**Orbi progress**",
    )

    assert len(fake.comments) == 1
    assert comment_id == fake.comments[0]["id"]
    assert publisher.comment_id == fake.comments[0]["id"]


def test_a_transient_502_on_an_edit_is_retried(monkeypatch):
    fake = CommentSeam(
        existing=[{"id": 4711, "body": "old"}], failures=[_server_error],
    )
    monkeypatch.setattr(seam, "run_command", fake)
    monkeypatch.setattr(github.time, "sleep", lambda _delay: None)

    comment_write.update_issue_comment(4711, repo=REPO, body="new body")

    assert len(fake.writes("patch")) == 2
    assert fake.comments[-1]["body"].startswith("new body")
