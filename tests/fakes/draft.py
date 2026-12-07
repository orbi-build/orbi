"""The drafting fakes (Issue #2041).

They live in tests/fakes/ because the patch ratchet excludes it: a test
that drives orbi draft patches two session leaves, one subprocess seam and
the pre-work judgment, and those patches are contract, not coupling.
"""
from __future__ import annotations

import contextlib
import json
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from orbi import clarify, draft, pi_session
from seam import seam

from tests.fakes.github import FakeGh


class GhRecorder:
    """The seam fake: gh is FakeGh, and every argv is recorded in order."""

    def __init__(self, gh: FakeGh) -> None:
        self.gh = gh
        self.commands: list[list[str]] = []
        self.kwargs: list[dict] = []

    def __call__(self, command, **kwargs):
        self.commands.append(list(command))
        self.kwargs.append(dict(kwargs))
        return self.gh(list(command), **kwargs)

    def issues_commands(self) -> list[list[str]]:
        return [c for c in self.commands if c[:2] == ["gh", "issue"]]


def structured_question(question: str, *, header: str = "Choice") -> dict:
    """One question in the object shape the engine accepts (Issue #2136).

    No option carries the recommended mark, so the question is the person's
    to answer: a question WITH one is taken by the engine and never returned
    (Issue #2198).
    """
    return {
        "question": question,
        "header": header,
        "options": [
            {"label": "Local store",
             "description": "Keeps everything in one file."},
            {"label": "Remote store",
             "description": "Reads and writes through a server."},
        ],
    }


REPOSITORY_VIEW_PREFIX = "Repository checkout: "


def repo_view(context: str) -> Path:
    """The repository view the engine's context hands the session (Issue
    #2276): the path after `Repository checkout: `, with its aside
    stripped. The line is contract — a context without exactly one fails
    the test that reads it instead of hiding a missing view."""
    line, = [
        line for line in context.splitlines()
        if line.startswith(REPOSITORY_VIEW_PREFIX)
    ]
    return Path(line.removeprefix(REPOSITORY_VIEW_PREFIX).split(" (")[0])


@contextlib.contextmanager
def local_repository_view(config, *, run_id):
    """The engine's fetched view, stood in by the fixture checkout.

    A round that runs without a real remote reads the checkout the test
    built, exactly like the pre-#2276 engine did; the view's own behavior is
    covered by `tests/test_draft_repo_view.py` over real git repositories.
    """
    yield Path(config.repo_dir)


def stop_repo_view(monkeypatch) -> None:
    """Every round reads the fixture checkout instead of fetching origin."""
    monkeypatch.setattr(draft, "draft_repo_view", local_repository_view)

@contextlib.contextmanager
def fixed_repository_view(path: Path):
    """One fixed repository view stood in for the fetched base (Issue #2595)."""
    yield path


def use_view(monkeypatch, path: Path) -> None:
    """Every round reads one fixed view instead of fetching origin."""
    monkeypatch.setattr(
        draft, "draft_repo_view",
        lambda config, *, run_id: fixed_repository_view(path),
    )


def fail_view_cleanup(monkeypatch) -> None:
    """The draft's view cannot be removed once the round is done."""
    real = draft.remove_draft_view

    def fail(repo_dir, path):
        real(repo_dir, path)
        raise subprocess.CalledProcessError(1, ["git", "worktree", "remove"])

    monkeypatch.setattr(draft, "remove_draft_view", fail)


class FakeSessions:
    """The drafting and fidelity sessions, answered from queues."""

    def __init__(self) -> None:
        self.rounds: list[object] = []
        self.calls: list[SimpleNamespace] = []
        # What each session SAW of the repository it was pointed at: the
        # view path and every file in it, read while the round is live.
        self.views: list[SimpleNamespace] = []
        self.fidelity: list[object] = []
        self.fidelity_calls: list[SimpleNamespace] = []

    def queue(self, *answers: object) -> None:
        self.rounds.extend(answers)

    def queue_draft(self, *issues: dict,
                    reply: str = "It will change X.") -> None:
        self.rounds.append(
            {"kind": "draft", "reply": reply, "issues": list(issues)},
        )

    def queue_questions(self, *questions: object) -> None:
        self.rounds.append({
            "kind": "questions",
            "reply": "Which store should it read?",
            "questions": [
                question if isinstance(question, dict)
                else structured_question(question)
                for question in questions
            ] or [structured_question("Q?")],
        })

    def session(self, config, repo, *, session_root, system_prompt, context,
                run_id, out_path, resume=False, attached=None):
        self.calls.append(SimpleNamespace(
            session_root=Path(session_root), system_prompt=system_prompt,
            context=context, resume=resume, out_path=Path(out_path),
            attached=attached,
        ))
        view = repo_view(context)
        self.views.append(SimpleNamespace(
            path=view,
            files=sorted(
                path.relative_to(view).as_posix()
                for path in view.rglob("*")
                if path.is_file() and ".git" not in path.relative_to(
                    view,
                ).parts
            ),
        ))
        (Path(session_root) / draft.DRAFT_SESSION_DIR).mkdir(
            parents=True, exist_ok=True,
        )
        # A session file, the way Pi leaves one: the next round sees it.
        (Path(session_root) / draft.DRAFT_SESSION_DIR / "s.jsonl").write_text(
            "{}\n", encoding="utf-8",
        )
        answer = self.rounds.pop(0)
        if isinstance(answer, tuple):
            payload, error = answer
            if payload is not None:
                Path(out_path).write_text(
                    json.dumps(payload), encoding="utf-8",
                )
            raise error
        Path(out_path).write_text(json.dumps(answer), encoding="utf-8")

    def fidelity_session(self, config, repo, *, session_root, system_prompt,
                         context, run_id, attached=None):
        self.fidelity_calls.append(SimpleNamespace(
            session_root=Path(session_root), system_prompt=system_prompt,
            context=context, attached=attached,
        ))
        if self.fidelity:
            answer = self.fidelity.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return json.dumps({"issues": json.loads(context)["issues"]})


def _record_fidelity(sessions, *, session_root, system_prompt, context):
    """Record one fidelity call and return the payload the pass received."""
    sessions.fidelity_calls.append(SimpleNamespace(
        session_root=Path(session_root), system_prompt=system_prompt,
        context=context,
    ))
    return json.loads(context)


def fidelity_echoes_request(monkeypatch, sessions) -> None:
    """The fidelity pass answers with the request it was given.

    A test reads the request back out of the returned draft, so the
    assertion covers the words that actually reached the pass, not only
    the recorded context.
    """

    def echo(config, repo, *, session_root, system_prompt, context, run_id,
             attached=None):
        payload = _record_fidelity(
            sessions, session_root=session_root,
            system_prompt=system_prompt, context=context,
        )
        return json.dumps({"issues": [
            {"title": "Echo", "body": payload["request"]},
        ]})

    monkeypatch.setattr(seam, "run_fidelity_session", echo)


def _mentioned(line: str, request: str) -> bool:
    """Whether the request names this body line, markdown aside."""
    text = line.strip().lstrip("-* ").strip().rstrip(".").lower()
    return bool(text) and text in request


def fidelity_removes_unmentioned_lines(monkeypatch, sessions) -> None:
    """The fidelity pass drops every body line the request does not name.

    That is the pass's own job — remove what the person did not ask for —
    reduced to the one deterministic rule a test can assert on: headings
    stay, and a body line stays only when the request mentions it
    verbatim.
    """

    def strip(config, repo, *, session_root, system_prompt, context, run_id,
              attached=None):
        payload = _record_fidelity(
            sessions, session_root=session_root,
            system_prompt=system_prompt, context=context,
        )
        request = payload["request"].lower()
        issues = []
        for entry in payload["issues"]:
            kept = [
                line for line in entry["body"].splitlines()
                if line.lstrip().startswith("#")
                or not line.strip()
                or _mentioned(line, request)
            ]
            issues.append({**entry, "body": "\n".join(kept)})
        return json.dumps({"issues": issues})

    monkeypatch.setattr(seam, "run_fidelity_session", strip)


# --- one heading language for the whole draft (Issue #2433) --------------

# The two sections the fidelity pass adds, and how the pass names them: in
# the person's language once its rules say so, copied from the English
# section names in the rules when they do not (the defect of Issue #2433).
ADDED_SECTIONS = (
    {"en": ("Not included (suggestions)", "- Also export the note."),
     "zh": ("未包含（建议）", "- 另外导出备注。")},
    {"en": ("Assumptions", "- The smallest reading of the request."),
     "zh": ("假设", "- 采用最小的读法。")},
)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def request_language(request: str) -> str:
    """The language the person wrote in: Chinese text means `zh`."""
    return "zh" if CJK_RE.search(request) else "en"


def fidelity_moves_an_item_to_the_suggestions_section(monkeypatch,
                                                      sessions) -> None:
    """A fidelity pass that moves an item to the sections it adds.

    It writes those headings in the person's language only when the rules it
    was handed mention headings at all, and otherwise copies the English
    section names out of them — the way the real pass did before Issue #2433,
    when `Not included (suggestions)` was the only name it had.
    """

    def revise(config, repo, *, session_root, system_prompt, context, run_id,
               attached=None):
        payload = _record_fidelity(
            sessions, session_root=session_root,
            system_prompt=system_prompt, context=context,
        )
        language = request_language(payload["request"])
        told = "heading" in system_prompt.lower()
        entry = {**payload["issues"][0]}
        sections = [
            section[language if told else "en"] for section in ADDED_SECTIONS
        ]
        entry["body"] = "\n\n".join((
            entry["body"],
            *(f"## {heading}\n\n{item}" for heading, item in sections),
        ))
        return json.dumps({"issues": [entry]})

    monkeypatch.setattr(seam, "run_fidelity_session", revise)


def install_gh(monkeypatch, gh: FakeGh) -> GhRecorder:
    """Route the one subprocess seam to the in-memory GitHub."""
    route = GhRecorder(gh)
    monkeypatch.setattr(seam, "run_command", route)
    return route


def install_sessions(monkeypatch) -> FakeSessions:
    """Replace the drafting session and the fidelity pass."""
    fake = FakeSessions()
    monkeypatch.setattr(seam, "run_draft_session", fake.session)
    monkeypatch.setattr(seam, "run_fidelity_session", fake.fidelity_session)
    return fake


def judge_sequence(monkeypatch, verdicts=()) -> list[dict]:
    """Answer the pre-work check from a (passed, missing) list.

    An empty list passes every Issue; the list is consumed in call order,
    so a test scripts "fails, then passes after the rewrite". The judged
    payloads are returned.
    """
    queue = list(verdicts)
    judged: list[dict] = []

    def judge(issue_payload, config, repo, run_id):
        judged.append(issue_payload)
        if not queue:
            return clarify.ClarifyVerdict(passed=True, missing=())
        passed, missing = queue.pop(0)
        return clarify.ClarifyVerdict(
            passed=passed, missing=tuple(missing),
        )

    monkeypatch.setattr(clarify, "judge_issue_body", judge)
    return judged


def judge_passing(monkeypatch) -> list[dict]:
    """Every drafted Issue passes; returns the judged payloads."""
    return judge_sequence(monkeypatch)


def judge_failing(monkeypatch, *missing: str) -> list[dict]:
    """Every drafted Issue fails the named checks."""
    judged: list[dict] = []

    def judge(issue_payload, config, repo, run_id):
        judged.append(issue_payload)
        return clarify.ClarifyVerdict(passed=False, missing=tuple(missing))

    monkeypatch.setattr(clarify, "judge_issue_body", judge)
    return judged


def judge_unavailable(monkeypatch) -> None:
    """The judgment is unavailable (a model error): the check fails open."""
    monkeypatch.setattr(
        clarify, "judge_issue_body", lambda *args, **kwargs: None,
    )


def stub_login(monkeypatch, login: str = "orbi-bot") -> None:
    """The account this runner authenticates as."""
    monkeypatch.setattr(seam, "authenticated_github_login", lambda: login)


def stub_login_error(monkeypatch) -> None:
    """The account read fails (a broken gh credential)."""
    def boom() -> str:
        raise RuntimeError("gh auth status failed")

    monkeypatch.setattr(seam, "authenticated_github_login", boom)


def session_ends_after_a_rejection(monkeypatch, reason: str) -> None:
    """The tools refused the model's answer and the session ended (Issue #2303).

    The reason is recorded where the extension writes it, next to the answer
    file it refused to write, and the session itself times out.
    """

    def session(_config, _repo, *, out_path, **_kwargs):
        draft.rejection_path(Path(out_path)).write_text(
            reason, encoding="utf-8",
        )
        raise subprocess.TimeoutExpired("pi", draft.DRAFT_TIMEOUT_SECONDS)

    monkeypatch.setattr(draft, "run_draft_session", session)


def session_ends_with_no_answer(monkeypatch) -> None:
    """The session ends having written nothing at all (no rejection either)."""

    def session(_config, _repo, **_kwargs):
        raise subprocess.TimeoutExpired("pi", draft.DRAFT_TIMEOUT_SECONDS)

    monkeypatch.setattr(draft, "run_draft_session", session)


def session_returns_after_a_rejection(monkeypatch, reason: str) -> None:
    """The tools refused the answer and Pi ended the session normally.

    A model that stops answering instead of calling the tool again leaves Pi
    exiting cleanly with no answer file, the third way a rejected answer ends
    a session (Issue #2303), next to the timeout and the Pi failure.
    """

    def session(_config, _repo, *, out_path, **_kwargs):
        draft.rejection_path(Path(out_path)).write_text(
            reason, encoding="utf-8",
        )

    monkeypatch.setattr(draft, "run_draft_session", session)


def session_returns_with_no_answer(monkeypatch) -> None:
    """The session ends cleanly having written nothing and refused nothing."""

    def session(_config, _repo, **_kwargs):
        return None

    monkeypatch.setattr(draft, "run_draft_session", session)


def stub_stream_pi(monkeypatch, output: str = "") -> list[dict]:
    """Replace the Pi process: record one session call, answer output."""
    calls: list[dict] = []

    def stream(command, **kwargs):
        calls.append({"command": command, **kwargs})
        return output

    monkeypatch.setattr(seam, "stream_pi", stream)
    return calls


def stub_stream_pi_with_context(monkeypatch, output: str = "") -> list[dict]:
    """Like 'stub_stream_pi', and read the context the session was handed.

    An Issue session's context file lives in a transient directory that is
    gone once the session returns, so the text is captured while it runs
    (Issue #2390 pins what the clarify/ticket session actually sees).
    """
    calls: list[dict] = []

    def stream(command, **kwargs):
        context_path = Path(command[-1].removeprefix("@"))
        calls.append({
            "command": command,
            "context": context_path.read_text(encoding="utf-8"),
            **kwargs,
        })
        return output

    monkeypatch.setattr(seam, "stream_pi", stream)
    return calls


def stub_steering_snapshot(monkeypatch) -> None:
    """A steering poll sees no changed file and no previous session.

    The steering restart test drives the real `run_pi` callback; this keeps
    its resume section to the new correction alone (Issue #2390).
    """
    monkeypatch.setitem(
        pi_session.__dict__, "changed_files", lambda *a, **k: [],
    )
    monkeypatch.setitem(
        pi_session.__dict__, "activity_snapshot", lambda *a, **k: None,
    )


def stub_agent_dir(monkeypatch, path: Path) -> None:
    """A configured provider file: the per-run agent dir is materialized."""
    monkeypatch.setattr(
        seam, "prepare_pi_agent_dir", lambda *args, **kwargs: path,
    )


# One small PNG and one small HTML document: the attached bytes a test
# hands through the network boundary (Issue #2364).
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"0" * 16
HTML_BYTES = b"<html><body><h1>spec</h1></body></html>"


class FakeResponse:
    """The minimal `urlopen` answer: `read()` inside a `with` block."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    def read(self) -> bytes:
        return self.data

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class FakeDownloads:
    """The network boundary of an attached-image download (Issue #2364)."""

    # A native attachment's BARE address answers 404 to a download carrying
    # no person's token; only GitHub's rendered private-user-images address
    # carries one (measured 2026-11-25, Issue #2387). A test that wants a
    # public native asset answered puts the address in `answers`.
    BARE_NATIVE_PREFIX = "https://github.com/user-attachments/assets/"

    def __init__(self) -> None:
        self.requests: list[SimpleNamespace] = []
        self.answers: dict[str, bytes] = {}
        self.failures: dict[str, Exception] = {}

    def urlopen(self, url, **kwargs):
        # A Request carries the url AND the headers the process really sends;
        # a plain address is the no-header call (Issue #2377).
        request = url if isinstance(url, urllib.request.Request) else None
        address = request.full_url if request is not None else url
        self.requests.append(SimpleNamespace(
            url=address,
            headers=dict(request.headers) if request is not None else {},
            kwargs=kwargs,
        ))
        if address in self.failures:
            raise self.failures[address]
        if address in self.answers:
            return FakeResponse(self.answers[address])
        if address.startswith(self.BARE_NATIVE_PREFIX):
            raise urllib.error.HTTPError(address, 404, "Not Found", None, None)
        return FakeResponse(PNG_BYTES)

    def urls(self) -> list[str]:
        """Every URL asked for, in order."""
        return [request.url for request in self.requests]


def install_downloads(monkeypatch) -> FakeDownloads:
    """Answer every image download; nothing leaves the process."""
    fake = FakeDownloads()
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)
    return fake


def stub_pi_answers(monkeypatch, *answers: object, fidelity=None) -> list[dict]:
    """The REAL drafting session build, with a fake Pi that answers.

    The engine's own argv, agent directory and environment are built — what
    an attachment test asserts — and Pi answers from the queue through the
    answer-file variable instead of starting a process. The fidelity pass
    returns `fidelity` (nothing by default, which keeps the draft).
    """
    calls: list[dict] = []
    queue = list(answers)

    def stream(command, **kwargs):
        calls.append({"command": command, **kwargs})
        out_path = (kwargs.get("pi_env") or {}).get(draft.DRAFT_OUT_ENV)
        if out_path is None:
            return fidelity if fidelity is not None else ""
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        answer = queue.pop(0) if queue else {"kind": "reply", "reply": ""}
        Path(out_path).write_text(json.dumps(answer), encoding="utf-8")
        return ""

    monkeypatch.setattr(seam, "stream_pi", stream)
    return calls


def stub_create_error(monkeypatch, error: Exception) -> None:
    """Creation fails with the given exception."""

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(draft, "create_issues", fail)
