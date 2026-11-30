"""Thin-ticket clarification gate (Issue #1088, trimmed in #1379).

The gate is a model judgment, so the unit tests stub the seam
(`seam.run_ticket_agent`, `seam.judge_issue_body`, `seam.comment_issue`,
`seam.edit_issue`) and the end-to-end tests run the REAL runner against a
real local git clone with a fake `pi` and a stateful fake `gh`: a thin
ticket stops with one comment and a label swap (and no worktree, branch,
session or PR), a ticket the gate accepts is delivered normally, and a
failed judgment is a bypass (model error).
"""
from __future__ import annotations

import dataclasses
import json
import re
import subprocess
from pathlib import Path

import pytest

from conftest import git

from orbi import claim, clarify, config as config_domain
from orbi import delivery_labels, failure, failure_report, language, progress

import orbi.acceptance_section as acceptance_section
import orbi.issue_images as issue_images
import orbi.runner as runner
import orbi.split_apply as split_apply
from seam import seam

from tests.fakes import draft as draft_fakes
from tests.fakes.clarify import (
    FakeGate, fail_github, fix_run_id, install_github, interrupt_github,
    record_stop_notifications, stop_comment_entry, stub_judgment,
    stub_runner_login, stub_stop_history, verdict_agent,
)
from tests.fakes.github import FakeGh, install_empty_issue_comments
from tests.fakes.pi import install_fake_pi

from tests.test_run_id_e2e import (
    ISSUE_NUMBER,
    PR_URL,
    REPO,
    config_for,
    install_fake_gh,
    worktree_for,
)

ISSUE = {"number": 7, "title": "Thin ticket", "body": "Make it better."}
RUN_ID = "a1b2c3d4"
# The ticket the gate applies a split proposal on (Issue #2207).
SPLIT_PARENT = 100


# --- Issue #1831: the six ticket texts the judgment is replayed on ---------

@dataclasses.dataclass(frozen=True)
class ClarifyCase:
    """One real ticket text and the judgment Issue #1831 expects for it.

    The gate is a model judgment, so a stub cannot prove the semantics and
    the real-prompt replay stays with the maintainer (Issue #1831 assigns
    it there). `expectation` is the behavior that replay must show and
    `expected_missing` is the same answer as check identifiers — an
    expectation, never a measured one: no model runs in this test. The test
    below pins what the sandbox can prove — the author's text reaches the
    judgment untouched (no rewrite, no splitting) and the expected answer
    drives the documented stop/proceed path.
    """
    name: str
    title: str
    body: str
    expectation: str
    expected_missing: tuple[str, ...]


CLARIFY_CASES = (
    ClarifyCase(
        name="k8e_668_runtime_failures",
        title="warm pool churn and flaky regression rounds",
        body=(
            "- warm pool 抖动：约每 60s 一次 trim surplus warm pod "
            "(pool above target)——补一个再裁一个。来自上游 b68aef26，"
            "我的 PR 未触及。它是那些 PVC 绑定冲突"
            "（VolumeBinding: the object has been modified）的来源。\n"
            "- 连续多轮回归偶发失败：节点残留上一轮 session pod/PVC 时，"
            "下一轮会出 1~2 个 SandboxUnreachableException。清理残留后即恢复 "
            "44/44，L6 隔离跑 3/3 通过——属资源竞争，非功能缺陷。"
        ),
        # Observable runtime behavior is NOT absent here; acceptance or
        # scope clarification may still be requested.
        expectation="reports no missing observable_result",
        expected_missing=("acceptance_condition", "single_outcome"),
    ),
    ClarifyCase(
        name="runtime_failure_with_implied_correction",
        title="GET /health returns 500",
        body=(
            "GET /health returns 500; it should return 200, verified by a "
            "regression test."
        ),
        expectation="proceeds without requiring template headings",
        expected_missing=(),
    ),
    ClarifyCase(
        name="one_behavior_in_two_bullets",
        title="Login session lost after submit",
        body=(
            "- The login page reloads after submitting valid credentials.\n"
            "- Keep the user signed in after that submit; verify with a "
            "browser regression test."
        ),
        expectation="proceeds: both bullets specify one behavior",
        expected_missing=(),
    ),
    ClarifyCase(
        name="no_delivery_requirement",
        title="Thin ticket",
        body="Make it better.",
        expectation="requests the missing details",
        expected_missing=("observable_result", "acceptance_condition"),
    ),
    ClarifyCase(
        name="two_unrelated_deliveries",
        title="Password reset and CSV export",
        body=(
            "Add password reset and CSV export; verify both with regression "
            "tests."
        ),
        # Both deliverables name a user-visible result and "verify both
        # with regression tests" is already the acceptance condition, so
        # the bundled deliverables are the only missing piece.
        expectation="requests a single delivery outcome",
        expected_missing=("single_outcome",),
    ),
    ClarifyCase(
        name="historical_count_is_not_a_condition",
        title="Improve performance",
        body="The benchmark passed 44/44 yesterday; improve performance.",
        expectation="requests a completion condition, not the past count",
        expected_missing=("observable_result", "acceptance_condition"),
    ),
)

# A thin `ai-ready` ticket as the claim scan sees it. `author` is the
# `gh issue list --json author` shape: the gate reads `author.login`
# from the same payload the claim already fetched (Issue #1336).
THIN_ISSUE = {
    "number": ISSUE_NUMBER,
    "title": "Thin ticket",
    "body": "Make the thing better somehow.",
    "labels": [{"name": delivery_labels.READY_LABEL}],
    "author": {"login": "alice"},
}

# The clarify session is the isolated `clarify_verdict` tool call
# (Issue #1955: `--no-builtin-tools --no-extensions --extension <shipped>`);
# the delivery session is the ordinary one. The two-faced fake answers both:
# a verdict through the tool's file for the gate, a real commit for the
# implementer. The gate half is a parameter, so one script plays any verdict
# and every gate test uses the same delivery path.
_TWO_FACED_FAKE_PI = """#!/usr/bin/env python3
import os, re, subprocess, sys
args = sys.argv[1:]
if "--no-builtin-tools" in args:
%s    sys.exit(0)
prompt_arg = args[args.index("--system-prompt") + 1]
# Issue #1634: --system-prompt carries a FILE path; Pi reads the
prompt = (open(prompt_arg, encoding="utf-8").read()
          if os.path.exists(prompt_arg) else prompt_arg)
run_id = re.search(r"Run id: `([0-9a-f]{8})`", prompt).group(1)
cwd = os.getcwd()
os.makedirs(os.path.join(cwd, ".pi-session"), exist_ok=True)
with open(os.path.join(cwd, ".orbi", "plan.md"), "w",
          encoding="utf-8") as handle:
    handle.write(f"<!-- orbi:run={run_id} -->\\n# Plan\\n\\nrun_id={run_id}\\n")
with open(os.path.join(cwd, "impl.py"), "w", encoding="utf-8") as handle:
    handle.write("# impl\\n\\nagent delivery\\n")
for command in (
    ["git", "add", "."],
    ["git", "commit", "-m", f"delivery for run {run_id}"],
):
    subprocess.run(command, cwd=cwd, check=True, capture_output=True)
sys.stdout.write("done")
"""


def fake_pi_with_verdict(answer: dict) -> str:
    """The two-faced fake, its gate half writing `answer` as the verdict."""
    gate = (
        '    with open(os.environ["ORBI_CLARIFY_OUT"], "w", '
        'encoding="utf-8") as out:\n'
        f"        out.write({json.dumps(answer)!r})\n"
    )
    return _TWO_FACED_FAKE_PI % gate


FAKE_PI_PASSING_GATE = fake_pi_with_verdict({"missing": []})


# The same fake, but the gate's verdict is the thin-ticket failure. Built
# per missing set so each check is exercised by a real run.
def fake_pi_thin(missing: list[str]) -> str:
    verdict = json.dumps({"missing": missing})
    return (
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "with open(os.environ['ORBI_CLARIFY_OUT'], 'w',\n"
        "          encoding='utf-8') as handle:\n"
        f"    handle.write({verdict!r})\n"
        "sys.stdout.write('verdict sent')\n"
    )


# The gate's model call fails (non-zero exit); the delivery session is the
# ordinary one. Issue #1088: the failure is a bypass, so the delivery runs.
FAKE_PI_MODEL_ERROR = """#!/usr/bin/env python3
import os, re, subprocess, sys
args = sys.argv[1:]
if "--no-builtin-tools" in args:
    sys.stderr.write("model unreachable")
    sys.exit(1)
prompt_arg = args[args.index("--system-prompt") + 1]
# Issue #1634: --system-prompt carries a FILE path; Pi reads the
prompt = (open(prompt_arg, encoding="utf-8").read()
          if os.path.exists(prompt_arg) else prompt_arg)
run_id = re.search(r"Run id: `([0-9a-f]{8})`", prompt).group(1)
cwd = os.getcwd()
os.makedirs(os.path.join(cwd, ".pi-session"), exist_ok=True)
with open(os.path.join(cwd, ".orbi", "plan.md"), "w",
          encoding="utf-8") as handle:
    handle.write(f"<!-- orbi:run={run_id} -->\\n# Plan\\n\\nrun_id={run_id}\\n")
with open(os.path.join(cwd, "impl.py"), "w", encoding="utf-8") as handle:
    handle.write("# impl\\n")
for command in (
    ["git", "add", "."],
    ["git", "commit", "-m", f"delivery for run {run_id}"],
):
    subprocess.run(command, cwd=cwd, check=True, capture_output=True)
sys.stdout.write("done")
"""


@pytest.fixture()
def clone(tmp_path: Path) -> Path:
    """Local bare origin plus a clone with one commit on main."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    git(origin, "init", "--bare", "-b", "main")
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", str(origin), str(clone)],
        capture_output=True, text=True, check=True,
    )
    git(clone, "config", "user.email", "pilot@test.local")
    git(clone, "config", "user.name", "Pilot")
    (clone / "a.txt").write_text("a", encoding="utf-8")
    git(clone, "add", ".")
    git(clone, "commit", "-m", "first")
    git(clone, "push", "origin", "main")
    return clone


@pytest.fixture(autouse=True)
def _reset_run_id(bind_run_id):
    """Each test starts without a bound run id."""
    bind_run_id(None)


def gate_config(clone: Path, tmp_path: Path, **overrides):
    return dataclasses.replace(
        config_for(clone, tmp_path), clarify_thin_tickets=True, **overrides,
    )


# --- parse_verdict ---------------------------------------------------------

def test_parse_verdict_reads_the_missing_list():
    """One field carries the verdict: empty passes, non-empty fails.

    Since Issue #1955 the input is the DECODED JSON the shipped
    `clarify_verdict` tool wrote, never a line of model prose: Pi
    validated the arguments against the tool schema before `execute`.
    """
    assert clarify.parse_verdict({"missing": []}) == clarify.ClarifyVerdict(
        passed=True, missing=(),
    )
    assert clarify.parse_verdict(
        {"missing": ["single_outcome", "observable_result"]}
    ) == clarify.ClarifyVerdict(
        passed=False, missing=("single_outcome", "observable_result"),
    )
    # The `satisfied` field is no longer read (Issue #1379): a stale one
    # must not change the verdict the `missing` list gives.
    assert clarify.parse_verdict(
        {"satisfied": False, "missing": []}
    ) == clarify.ClarifyVerdict(passed=True, missing=())


@pytest.mark.parametrize("payload", [
    None,
    [],
    "not a verdict",
    {},
    {"missing": True},
    {"missing": [7]},
    {"missing": ["whatever"]},
])
def test_parse_verdict_rejects_unusable_payloads(payload):
    assert clarify.parse_verdict(payload) is None


# --- judge_issue_body ------------------------------------------------------

def test_judge_issue_body_asks_the_shared_helper_for_the_verdict_tool(
    monkeypatch,
):
    """The judgment is the isolated extension session (Issue #1955): the
    shipped `clarify_verdict` tool plus the file it writes, never stdout."""
    calls = []
    verdict_agent(monkeypatch, {"missing": []}, calls=calls)
    config = config_domain.RunnerConfig()
    verdict = clarify.judge_issue_body(ISSUE, config, REPO, RUN_ID)
    assert verdict == clarify.ClarifyVerdict(passed=True, missing=())
    issue, got_config, repo, kwargs = calls[0]
    assert (issue, got_config, repo) == (ISSUE, config, REPO)
    assert kwargs["run_id"] == RUN_ID
    assert kwargs["timeout"] == clarify.CLARIFY_TIMEOUT_SECONDS
    assert kwargs["system_prompt"] == clarify.render_system_prompt("en")
    assert ISSUE["body"] in kwargs["context"]
    # Exactly the shipped extension loads, and the tool writes to the path
    # the engine names in the environment.
    assert Path(kwargs["extension"]) == clarify.CLARIFY_EXTENSION
    assert clarify.CLARIFY_EXTENSION.is_file()
    out = kwargs["env"][clarify.CLARIFY_VERDICT_ENV]
    assert Path(out).name == "verdict.json"


def test_judge_issue_body_asks_for_the_repository_language(monkeypatch):
    """A zh repository's gate session is told to write Chinese (Issue
    #1971): the reading point is the same `message_language` the stop
    comment itself is rendered in."""
    calls = []
    verdict_agent(monkeypatch, {"missing": []}, calls=calls)
    config = config_domain.RunnerConfig(message_language="zh")

    clarify.judge_issue_body(ISSUE, config, REPO, RUN_ID)

    assert calls[0][3]["system_prompt"] == clarify.render_system_prompt("zh")


# Acceptance 1 (Issue #1955): the verdict file the tool writes reaches the
# comment. The beta dropped every proposal because the answer lived in
# stdout where the parser never looked; this is the same answer read from
# the file the schema-checked tool wrote.
def test_judge_issue_body_reads_the_verdict_tool_file(monkeypatch):
    verdict_agent(monkeypatch, {
        "missing": ["single_outcome"],
        "suggestion": {
            "kind": "split",
            "items": [
                {
                    "result": "Users can tag a note",
                    "acceptance": "filtering by the tag finds the note",
                },
                {
                    "result": "Users can export a note as Markdown",
                    "acceptance": "export downloads a .md file",
                    "after": 1,
                },
            ],
        },
    })
    verdict = clarify.judge_issue_body(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    )
    assert verdict == clarify.ClarifyVerdict(
        passed=False, missing=("single_outcome",),
        suggestion=clarify.Suggestion(
            kind=clarify.SUGGESTION_SPLIT,
            items=(
                clarify.SuggestionItem(
                    text="Users can tag a note",
                    acceptance="filtering by the tag finds the note",
                ),
                clarify.SuggestionItem(
                    text="Users can export a note as Markdown",
                    acceptance="export downloads a .md file",
                    after=1,
                ),
            ),
        ),
    )
    body = clarify.render_comment(ISSUE, verdict, RUN_ID, language_code="en")
    assert f"{clarify.SUGGESTION_START}split -->" in body
    assert "1. Users can tag a note" in body
    assert "2. Users can export a note as Markdown (after 1)" in body
    # The public parser reads the rendered section back: `/orbi split`
    # consumes this exact contract.
    assert clarify.parse_suggestion(body) == verdict.suggestion


def test_judge_issue_body_fails_open_when_the_agent_raises(
    monkeypatch, caplog,
):
    def boom(*args, **kwargs):
        raise RuntimeError("model unreachable")

    monkeypatch.setattr(seam, "run_ticket_agent", boom)
    caplog.set_level("INFO")
    assert clarify.judge_issue_body(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is None
    assert "clarify_check_skipped" in caplog.text
    assert "reason=RuntimeError" in caplog.text


def test_judge_issue_body_fails_open_on_a_timeout(monkeypatch, caplog):
    def timeout(*args, **kwargs):
        raise TimeoutError("judgment timed out")

    monkeypatch.setattr(seam, "run_ticket_agent", timeout)
    caplog.set_level("INFO")
    assert clarify.judge_issue_body(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is None
    assert "clarify_check_skipped" in caplog.text
    assert "reason=TimeoutError" in caplog.text


# Acceptance 1 (Issue #1955): a missing or invalid verdict file fails
# open exactly as a missing answer always did.
@pytest.mark.parametrize("raw", [None, "not json", '{"missing": ["unknown"]}'])
def test_judge_issue_body_fails_open_without_a_usable_verdict_file(
    monkeypatch, caplog, raw,
):
    verdict_agent(monkeypatch, raw=raw)
    caplog.set_level("INFO")
    assert clarify.judge_issue_body(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is None
    assert "clarify_check_skipped" in caplog.text
    assert "reason=no_verdict" in caplog.text


def _gate_fake_pi(argv_path: Path) -> str:
    """A fake `pi` that records its argv and answers through the tool file."""
    payload = json.dumps({"missing": ["single_outcome"]})
    return (
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"with open({str(argv_path)!r}, 'w', encoding='utf-8') as handle:\n"
        "    json.dump(sys.argv[1:], handle)\n"
        "with open(os.environ['ORBI_CLARIFY_OUT'], 'w',\n"
        "          encoding='utf-8') as handle:\n"
        f"    handle.write({payload!r})\n"
        "sys.stdout.write('verdict sent')\n"
    )


# Acceptance 2 (Issue #1955): the gate's Pi command loads exactly the
# shipped extension and no built-in tools.
def test_the_gate_pi_command_loads_only_the_shipped_extension(
    monkeypatch, tmp_path,
):
    argv_path = tmp_path / "argv.json"
    install_fake_pi(monkeypatch, tmp_path, _gate_fake_pi(argv_path))
    install_empty_issue_comments(monkeypatch)
    verdict = clarify.judge_issue_body(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    )
    argv = json.loads(argv_path.read_text(encoding="utf-8"))
    assert argv.count("--extension") == 1
    assert argv[argv.index("--extension") + 1] == str(clarify.CLARIFY_EXTENSION)
    assert "--no-extensions" in argv
    assert "--no-builtin-tools" in argv
    assert "--no-tools" not in argv
    assert verdict == clarify.ClarifyVerdict(
        passed=False, missing=("single_outcome",),
    )


# --- Issue #2390: the judgment sees the Issue's images ---------------------

NATIVE_IMAGE = "https://github.com/user-attachments/assets/abc-123"
SIGNED_IMAGE = (
    "https://private-user-images.githubusercontent.com/1/1.png?jwt=signed-1"
)
# The shipped provider template declares image input for its models.
DEEPSEEK_TEMPLATE = json.loads(
    (Path(__file__).resolve().parent.parent
     / "templates" / "pi-providers" / "deepseek.json").read_text("utf-8")
)


def image_config(**overrides) -> config_domain.RunnerConfig:
    """One run whose selected model declares image input."""
    values = {
        "pi_provider": "deepseek", "pi_model": "deepseek-flash",
        "pi_providers_data": DEEPSEEK_TEMPLATE, "source_repos": (REPO,),
    }
    values.update(overrides)
    return config_domain.RunnerConfig(**values)


def _image_gate_fake_pi(record_path: Path, answer: dict) -> str:
    """A fake gate session that records what it SAW before it answers.

    The session's context and staged images live in a transient directory
    that is gone when the gate returns, so the fake reads them while it
    runs — exactly what the real model receives (Issue #2390).
    """
    payload = json.dumps(answer)
    return (
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"record = {str(record_path)!r}\n"
        "argv = sys.argv[1:]\n"
        "context = ''\n"
        "images = []\n"
        "if argv and argv[-1].startswith('@'):\n"
        "    context = open(argv[-1][1:], encoding='utf-8').read()\n"
        "for arg in argv:\n"
        "    if arg.startswith('@') and arg.endswith('.png'):\n"
        "        images.append(list(open(arg[1:], 'rb').read()))\n"
        "with open(record, 'w', encoding='utf-8') as handle:\n"
        "    json.dump({'argv': argv, 'context': context,\n"
        "               'images': images}, handle)\n"
        "with open(os.environ['ORBI_CLARIFY_OUT'], 'w',\n"
        "          encoding='utf-8') as handle:\n"
        f"    handle.write({payload!r})\n"
        "sys.stdout.write('verdict sent')\n"
    )


def _screenshot_issue(gh: FakeGh) -> dict:
    """The repro's shape: the text points at the screenshot, the image
    states the result and the acceptance."""
    body = (
        "The option described in the attached screenshot works.\n\n"
        f"![shot]({NATIVE_IMAGE})"
    )
    gh.add_issue(7, title="Screenshot option", body=body)
    return {"number": 7, "title": "Screenshot option", "body": body}


def test_the_gate_judges_the_issue_with_its_image_in_view(
    monkeypatch, tmp_path,
):
    """Acceptance 1 (Issue #2390): the image reaches the clarify session.

    The repro (owner.invalid/repo-e2e-new-2611242209#3) put the flag and its output
    in the screenshot; the gate read only the text and stopped the ticket.
    The session now receives the staged image as a Pi file argument and the
    ticket's images are named in its context, so a passing verdict is
    reachable and the gate does not stop the ticket.
    """
    record = tmp_path / "session.json"
    install_fake_pi(
        monkeypatch, tmp_path, _image_gate_fake_pi(record, {"missing": []}),
    )
    gh = FakeGh(REPO, login="orbi-bot")
    draft_fakes.install_gh(monkeypatch, gh)
    downloads = draft_fakes.install_downloads(monkeypatch)
    issue = _screenshot_issue(gh)

    verdict = clarify.judge_issue_body(issue, image_config(), REPO, RUN_ID)

    assert verdict == clarify.ClarifyVerdict(passed=True, missing=())
    session = json.loads(record.read_text(encoding="utf-8"))
    staged = [arg for arg in session["argv"] if arg.endswith(".png")]
    assert len(staged) == 1
    # The image rides in front of the context file, as Pi's file form.
    assert session["argv"][-2] == staged[0]
    assert session["argv"][-1].startswith("@")
    assert session["images"] == [list(draft_fakes.PNG_BYTES)]
    assert "The person attached: 1.png = shot" in session["context"]
    assert "The option described in the attached screenshot works." in (
        session["context"]
    )
    # A private Issue's native image downloads through GitHub's gfm render.
    assert gh.markdown_calls == [NATIVE_IMAGE]
    assert downloads.urls() == [SIGNED_IMAGE]
    # Nothing was stopped: no comment, no label swap.
    assert gh.issues[7]["comments"] == []


def test_a_model_without_image_input_judges_the_text_alone(
    monkeypatch, tmp_path,
):
    """Acceptance 2: an image cannot reach a text-only model.

    The same Issue is judged exactly as today — no download, no naming line
    and no file argument — so the behavior of a text-only deployment is
    unchanged.
    """
    record = tmp_path / "session.json"
    install_fake_pi(
        monkeypatch, tmp_path, _image_gate_fake_pi(record, {"missing": []}),
    )
    gh = FakeGh(REPO, login="orbi-bot")
    draft_fakes.install_gh(monkeypatch, gh)
    downloads = draft_fakes.install_downloads(monkeypatch)
    issue = _screenshot_issue(gh)

    verdict = clarify.judge_issue_body(
        issue, config_domain.RunnerConfig(source_repos=(REPO,)), REPO, RUN_ID,
    )

    assert verdict == clarify.ClarifyVerdict(passed=True, missing=())
    session = json.loads(record.read_text(encoding="utf-8"))
    assert not [arg for arg in session["argv"] if arg.endswith(".png")]
    assert "The person attached" not in session["context"]
    assert issue["body"] in session["context"]
    assert gh.markdown_calls == []
    assert downloads.urls() == []


def test_an_unreadable_image_stops_the_gate_as_an_attachment_stop(
    monkeypatch, tmp_path,
):
    """Acceptance 3: the existing unreadable-attachment rule, not a verdict.

    An unreadable file cannot become readable by itself, so the gate never
    judges without it and never reports "missing details": the stop carries
    the attachment_unavailable failure record, which the delivery's failure
    handler already reports once.
    """
    record = tmp_path / "session.json"
    install_fake_pi(
        monkeypatch, tmp_path,
        _image_gate_fake_pi(record, {"missing": ["observable_result"]}),
    )
    gh = FakeGh(REPO, login="orbi-bot")
    draft_fakes.install_gh(monkeypatch, gh)
    downloads = draft_fakes.install_downloads(monkeypatch)
    downloads.failures[SIGNED_IMAGE] = OSError("no route")
    issue = _screenshot_issue(gh)

    with pytest.raises(issue_images.Unreadable, match="shot") as raised:
        clarify.judge_issue_body(issue, image_config(), REPO, RUN_ID)

    assert raised.value.failure_record.reason_code == "attachment_unavailable"
    assert failure_report.is_unrecoverable_failure(raised.value) is True
    # The judgment never ran and the gate wrote nothing (no thin stop).
    assert not record.exists()
    assert gh.issues[7]["comments"] == []


def test_enforce_never_turns_an_unreadable_image_into_a_thin_stop(
    monkeypatch, tmp_path,
):
    """Acceptance 3 at the gate's entry point: the stop is not a verdict.

    enforce lets the unreadable attachment out to the failure-stop path
    instead of writing the missing-details comment: an unreadable image is
    repaired by the FILE, never by editing the ticket text.
    """
    record = tmp_path / "session.json"
    install_fake_pi(
        monkeypatch, tmp_path, _image_gate_fake_pi(record, {"missing": []}),
    )
    gh = FakeGh(REPO, login="orbi-bot")
    draft_fakes.install_gh(monkeypatch, gh)
    downloads = draft_fakes.install_downloads(monkeypatch)
    downloads.failures[SIGNED_IMAGE] = OSError("no route")
    issue = _screenshot_issue(gh)
    gate = FakeGate(monkeypatch, judge=False)

    with pytest.raises(issue_images.Unreadable):
        clarify.enforce(issue, image_config(), REPO, RUN_ID)

    assert not record.exists()
    assert gate.comments == []
    assert gate.edits == []
    assert gate.notified == []


def test_a_thin_issue_with_an_image_still_stops(monkeypatch, tmp_path):
    """Acceptance 4: an image carrying no result or acceptance changes none.

    The image reaches the session and the verdict still fails, so the ticket
    is stopped with the same ONE missing-details comment and label swap.
    """
    record = tmp_path / "session.json"
    install_fake_pi(
        monkeypatch, tmp_path,
        _image_gate_fake_pi(
            record,
            {"missing": ["observable_result", "acceptance_condition"]},
        ),
    )
    gh = FakeGh(REPO, login="orbi-bot")
    draft_fakes.install_gh(monkeypatch, gh)
    downloads = draft_fakes.install_downloads(monkeypatch)
    issue = _screenshot_issue(gh)
    gate = FakeGate(monkeypatch, judge=False)

    assert clarify.enforce(issue, image_config(), REPO, RUN_ID) is False

    session = json.loads(record.read_text(encoding="utf-8"))
    assert [arg for arg in session["argv"] if arg.endswith(".png")]
    assert "The person attached: 1.png = shot" in session["context"]
    assert downloads.urls() == [SIGNED_IMAGE]
    assert len(gate.comments) == 1
    assert gate.edits == [(
        7, REPO, delivery_labels.NEEDS_DETAIL_LABEL, delivery_labels.READY_LABEL,
    )]
    body = gate.comments[0][2]
    assert clarify.missing_text("observable_result", "en") in body
    assert clarify.missing_text("acceptance_condition", "en") in body


def test_the_gate_prompt_judges_the_attached_images():
    """Issue #2390: the prompt names the images as part of the ticket.

    With "judge only the Issue text" a model could ignore the screenshot the
    ticket points at, so the judgment names both halves of the Issue.
    """
    assert "its text and the images attached to it" in (
        clarify.CLARIFY_SYSTEM_PROMPT
    )


# --- enforce / mention -----------------------------------------------------

def _record_writes(monkeypatch):
    comments: list = []
    edits: list = []

    def fake_comment(number, *, repo, body):
        comments.append((number, repo, body))

    def fake_patch(number, *, repo, event, ready_label=None):
        edits.append((
            number, repo, delivery_labels.NEEDS_DETAIL_LABEL, ready_label,
        ))

    monkeypatch.setattr(seam, "comment_issue", fake_comment)
    monkeypatch.setattr(seam, "apply_label_patch", fake_patch)
    return comments, edits


def test_enforce_removes_the_repositorys_dispatch_label(monkeypatch, caplog):
    """Issue #1088/#527: the stop removes the label the claim scan reads.

    A custom-label repository's tickets never carry `ai-ready`; removing
    a hardcoded `ai-ready` would leave the ticket claimable and the gate
    would judge (and comment) again on every tick instead of stopping.
    """
    verdict = clarify.ClarifyVerdict(
        passed=False, missing=("observable_result", "single_outcome"),
    )
    stub_stop_history(monkeypatch, [])
    monkeypatch.setattr(seam, "judge_issue_body", lambda *a, **k: verdict)
    comments, edits = _record_writes(monkeypatch)
    caplog.set_level("INFO")

    assert clarify.enforce(
        ISSUE, config_domain.RunnerConfig(dispatch_label="ai-queue"),
        REPO, RUN_ID,
    ) is False
    assert len(comments) == 1
    body = comments[0][2]
    assert body.startswith(f"<!-- orbi:run={RUN_ID} -->")
    assert clarify.missing_text("observable_result", language_code="en") in body
    assert clarify.missing_text("single_outcome", language_code="en") in body
    assert "`ai-queue`" in body
    assert "`ai-ready`" not in body
    assert f"run_id={RUN_ID}" in body
    assert edits == [(
        ISSUE["number"], REPO,
        delivery_labels.NEEDS_DETAIL_LABEL, "ai-queue",
    )]
    assert "clarify_needs_detail" in caplog.text
    assert "clarify_check_skipped" not in caplog.text


def test_author_mention_mentions_any_login():
    """Issue #1379: any login is mentioned — no ghost/[bot] special cases."""
    assert clarify._author_mention(
        {"author": {"login": "alice"}}
    ) == "@alice"
    assert clarify._author_mention(
        {"author": {"login": "renovate[bot]"}}
    ) == "@renovate[bot]"
    assert clarify._author_mention(
        {"author": {"login": "ghost"}}
    ) == "@ghost"
    # No usable login means no mention; a malformed author never fails.
    assert clarify._author_mention({}) == ""
    assert clarify._author_mention({"author": None}) == ""
    assert clarify._author_mention({"author": {"login": "  "}}) == ""


@pytest.mark.parametrize(
    "failing_write", ["comment_issue", "apply_label_patch"],
)
def test_enforce_fails_open_when_a_write_fails(
    monkeypatch, caplog, failing_write,
):
    verdict = clarify.ClarifyVerdict(
        passed=False, missing=("observable_result",),
    )
    stub_stop_history(monkeypatch, [])
    monkeypatch.setattr(seam, "judge_issue_body", lambda *a, **k: verdict)
    comments, edits = _record_writes(monkeypatch)

    def boom(*args, **kwargs):
        raise RuntimeError("gh write failed")

    monkeypatch.setattr(seam, failing_write, boom)
    caplog.set_level("INFO")

    assert clarify.enforce(ISSUE, config_domain.RunnerConfig(), REPO,
                           RUN_ID) is True
    assert "clarify_check_skipped" in caplog.text
    assert "reason=RuntimeError" in caplog.text
    if failing_write == "comment_issue":
        assert edits == []
    else:
        assert len(comments) == 1


# --- Issue #1904: one stop per unchanged ticket text ----------------------

def _stop_comment(issue: dict, run_id: str = "deadbeef",
                 mention: str = "") -> str:
    """The stop comment a previous claim left on the Issue.

    `render_comment()` puts the optional `@author` mention line in front
    of the run marker (Issue #1336); the rest of the formal prefix is the
    run marker immediately followed by the stop marker.
    """
    prefix = f"{mention}\n" if mention else ""
    return (
        f"{prefix}"
        f"<!-- orbi:run={run_id} -->\n"
        f"{clarify.stop_marker(issue)}\n"
        "Orbi: this ticket is not ready to deliver."
    )


def test_render_comment_carries_the_judged_text_digest():
    """The stop comment records WHICH text it judged (Issue #1904)."""
    body = clarify.render_comment(
        ISSUE,
        clarify.ClarifyVerdict(
            passed=False, missing=("single_outcome",),
        ),
        RUN_ID, language_code="en",
    )
    assert clarify.stop_marker(ISSUE) in body
    # The run marker stays first: the progress contract keys on it.
    assert body.index(f"<!-- orbi:run={RUN_ID} -->") < body.index(
        clarify.stop_marker(ISSUE)
    )


@pytest.mark.parametrize("author", [None, {"login": "alice"}])
def test_the_gate_recognizes_the_stop_comment_it_wrote(monkeypatch, author):
    """The read accepts the writer's real prefix (Issue #1908).

    Round trip through `render_comment` and the renderer `comment_issue`
    posts through (`progress.format_status_comment`), never a hand-built
    fixture: the formal prefix the gate writes and the prefix it reads are
    one contract, so a change to the writer cannot silently disable the
    dedup (the repeated model call, comment and notification of #1904).
    `author=None` is the run without the optional mention line.
    """
    issue = dict(ISSUE, author=author)
    written = progress.format_status_comment(clarify.render_comment(
        issue,
        clarify.ClarifyVerdict(passed=False, missing=("single_outcome",)),
        RUN_ID, language_code="en",
    ))
    gate = FakeGate(monkeypatch, history=[stop_comment_entry(written)])

    assert clarify.enforce(
        issue, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is False
    assert (gate.judged, gate.comments, gate.notified) == ([], [], [])


@pytest.mark.parametrize("mention", ["", "@alice"])
def test_enforce_does_not_rejudge_an_unchanged_stopped_ticket(
    monkeypatch, caplog, mention,
):
    """Acceptance: no model call, no comment, no notification.

    Both stop prefixes `render_comment()` emits are recognized: with the
    `@author` mention line and without it (Issue #1908).
    """
    gate = FakeGate(
        monkeypatch,
        history=[stop_comment_entry(_stop_comment(ISSUE, mention=mention))],
    )
    caplog.set_level("INFO")

    assert clarify.enforce(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is False
    assert gate.judged == []
    assert gate.comments == []
    assert gate.notified == []
    # The stop labels are re-applied so the ticket leaves the claim queue.
    assert gate.edits == [(
        ISSUE["number"], REPO,
        delivery_labels.NEEDS_DETAIL_LABEL, delivery_labels.READY_LABEL,
    )]
    assert "clarify_already_stopped" in caplog.text
    assert "clarify_needs_detail" not in caplog.text


@pytest.mark.parametrize(
    ("field", "value"), [("body", "Make it better somehow."),
                         ("title", "A different thin ticket")],
)
def test_enforce_judges_again_after_the_text_changes(monkeypatch, field, value):
    """Acceptance: an edited title or body is judged again (#1904, #1908)."""
    stopped = dict(ISSUE, **{field: value})
    verdict = clarify.ClarifyVerdict(
        passed=False, missing=("observable_result",),
    )
    gate = FakeGate(
        monkeypatch, history=[stop_comment_entry(_stop_comment(stopped))],
        verdict=verdict,
    )

    assert clarify.enforce(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is False
    assert len(gate.judged) == 1
    assert len(gate.comments) == 1
    assert clarify.stop_marker(ISSUE) in gate.comments[0][2]
    assert gate.edits == [(
        ISSUE["number"], REPO,
        delivery_labels.NEEDS_DETAIL_LABEL, delivery_labels.READY_LABEL,
    )]


def test_enforce_judges_a_ticket_never_stopped(monkeypatch):
    """Acceptance: a ticket without a stop comment behaves as today."""
    gate = FakeGate(
        monkeypatch,
        # Malformed history entries are data, never a crash.
        history=[None, {}, {"body": None}, {"body": "a human comment"}],
        verdict=clarify.ClarifyVerdict(passed=True, missing=()),
    )

    assert clarify.enforce(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is True
    assert len(gate.judged) == 1
    assert (gate.comments, gate.edits) == ([], [])


def test_enforce_uses_the_newest_stop_comment(monkeypatch):
    """A later stop of an edited body is the one the next claim compares."""
    older = dict(ISSUE, body="first text")
    gate = FakeGate(
        monkeypatch,
        history=[
            stop_comment_entry(_stop_comment(older, "aaaaaaaa")),
            stop_comment_entry(_stop_comment(ISSUE, "bbbbbbbb")),
        ],
    )

    assert clarify.enforce(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is False
    assert gate.judged == []


def test_enforce_still_stops_when_reapplying_the_labels_fails(
    monkeypatch, caplog,
):
    """A failed label write never turns an unchanged stop into delivery."""
    gate = FakeGate(
        monkeypatch, history=[stop_comment_entry(_stop_comment(ISSUE))],
        edit_error=RuntimeError("gh write failed"),
    )
    caplog.set_level("INFO")

    assert clarify.enforce(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is False
    assert gate.judged == []
    assert gate.comments == []
    assert "clarify_already_stopped" in caplog.text
    assert "reason=RuntimeError" in caplog.text


def test_enforce_fails_open_when_the_stop_history_is_unreadable(
    monkeypatch, caplog,
):
    """A broken history read keeps today's fail-open behavior."""
    gate = FakeGate(
        monkeypatch, history_error=RuntimeError("gh read failed"),
        verdict=clarify.ClarifyVerdict(passed=True, missing=()),
    )
    caplog.set_level("INFO")

    assert clarify.enforce(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is True
    assert len(gate.judged) == 1
    assert "clarify_check_skipped" in caplog.text
    assert "reason=RuntimeError" in caplog.text


def test_enforce_ignores_a_stop_marker_from_another_author(monkeypatch, caplog):
    """The hidden marker only counts on the runner's OWN comment.

    docs/public-contracts.mdx: a hidden marker "does not authenticate an
    author, so a consumer keeps its own trusted-author rules". The digest
    is computed from public ticket text, so any commenter could forge one;
    honouring it would let a stranger stop a ticket silently — no stop
    comment, no notification.
    """
    gate = FakeGate(
        monkeypatch,
        history=[
            stop_comment_entry(_stop_comment(ISSUE), login="alice"),
            # A marker on a comment that names no author is no better.
            {"body": _stop_comment(ISSUE)},
        ],
        verdict=clarify.ClarifyVerdict(
            passed=False, missing=("single_outcome",),
        ),
    )
    caplog.set_level("INFO")

    assert clarify.enforce(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is False
    # Judged as today, and the real stop comment (with its own marker,
    # naming the missing piece) lands on the Issue.
    assert len(gate.judged) == 1
    assert len(gate.comments) == 1
    assert clarify.stop_marker(ISSUE) in gate.comments[0][2]
    assert "clarify_stop_untrusted" in caplog.text
    assert "clarify_needs_detail" in caplog.text


def test_enforce_fails_open_when_the_runner_identity_is_unreadable(
    monkeypatch, caplog,
):
    """An unreadable own-account read keeps today's judgment (fail open)."""
    gate = FakeGate(
        monkeypatch,
        history=[stop_comment_entry(_stop_comment(ISSUE))],
        login_error=ValueError("gh auth status failed"),
        verdict=clarify.ClarifyVerdict(passed=True, missing=()),
    )
    caplog.set_level("INFO")

    assert clarify.enforce(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is True
    assert len(gate.judged) == 1
    assert "clarify_check_skipped" in caplog.text
    assert "reason=ValueError" in caplog.text


# --- Issue #1908: only the formal stop prefix is stop state ---------------

def _failure_comment_quoting(quoted: str) -> str:
    """The runner's own failure comment with `quoted` in its raw output.

    The REAL reporter path (the Issue #1908 reproduction): a failed test
    prints the marker, `_failure_evidence` copies the bounded stdout into
    a code fence, and `failure_comment_body` renders the comment the
    runner posts — whose prefix is the run marker plus the `failure` kind,
    never a stop marker.
    """
    error = subprocess.CalledProcessError(1, ["pytest"], output=quoted)
    evidence = failure_report._failure_evidence(
        None, error, language_code="en",
    )
    return (
        "<!-- orbi:run=aabbccdd -->\n"
        "<!-- orbi:comment=failure -->\n"
        + failure.failure_comment_body(
            outcome="blocked", action="Repair the test", reason="Test failed",
            diagnosis="Test failed", scene="- run: `aabbccdd`",
            evidence=evidence, pr_url=None, issue="owner/project#7",
            run_id="aabbccdd", language_code="en", issue_number=7,
            issue_title=ISSUE["title"],
        )
    )


def _comment_quoting(variant: str) -> str:
    """One runner comment that mentions the stop marker without stopping."""
    marker = clarify.stop_marker(ISSUE)
    if variant == "failure_stdout":
        body = _failure_comment_quoting(marker)
    elif variant == "prose":
        body = f"<!-- orbi:run=deadbeef -->\nThe log printed {marker} once.\n"
    else:
        assert variant == "code_fence"
        body = f"<!-- orbi:run=deadbeef -->\n\n```\n{marker}\n```\n"
    # The fixture reproduces the defect: the marker IS in the body.
    assert marker in body
    return body


@pytest.mark.parametrize("variant", ["failure_stdout", "prose", "code_fence"])
def test_enforce_ignores_a_stop_marker_quoted_in_a_runner_comment(
    monkeypatch, caplog, variant,
):
    """Acceptance #1: quoted marker text is not stop state (Issue #1908).

    docs/public-contracts.mdx: official metadata is the contiguous prefix
    that begins with the run marker, so marker-shaped text quoted in prose,
    a raw log or a code fence is not metadata. A failure comment the runner
    posted earlier must not stop a ticket that was never stopped.
    """
    gate = FakeGate(
        monkeypatch, history=[stop_comment_entry(_comment_quoting(variant))],
        verdict=clarify.ClarifyVerdict(passed=True, missing=()),
    )
    caplog.set_level("INFO")

    assert clarify.enforce(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is True
    assert len(gate.judged) == 1
    assert (gate.comments, gate.edits, gate.notified) == ([], [], [])
    assert "clarify_already_stopped" not in caplog.text


@pytest.mark.parametrize("variant", ["failure_stdout", "prose", "code_fence"])
def test_enforce_still_stops_when_a_quoted_marker_is_newer(monkeypatch,
                                                          variant):
    """Acceptance #3: a newer quote never overrides an older genuine stop."""
    gate = FakeGate(
        monkeypatch,
        history=[
            stop_comment_entry(_stop_comment(ISSUE)),
            # The runner's OWN newer comment that merely quotes it.
            stop_comment_entry(_comment_quoting(variant)),
        ],
    )

    assert clarify.enforce(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is False
    assert gate.judged == []
    assert gate.comments == []
    assert gate.edits == [(
        ISSUE["number"], REPO,
        delivery_labels.NEEDS_DETAIL_LABEL, delivery_labels.READY_LABEL,
    )]


# --- the Issue #1831 ticket texts -----------------------------------------

@pytest.mark.parametrize(
    "case", CLARIFY_CASES, ids=[case.name for case in CLARIFY_CASES],
)
def test_expected_ticket_outcome_takes_the_documented_path(case, monkeypatch):
    """Each Issue #1831 text keeps its expected outcome end to end.

    The judgment itself is the model's and Issue #1831 replays it with the
    maintainer; here the expected answer proves the gate carries the
    author's text into the judgment unchanged (no rewrite, no splitting)
    and that this answer takes the documented path: a passing one delivers
    without a write, a failing one stops with ONE comment naming exactly
    the pieces the judgment named.
    """
    issue = {"number": 1831, "title": case.title, "body": case.body}
    context = clarify.build_context(issue)
    assert context.startswith(f"Issue #{issue['number']}: {case.title}")
    assert case.body in context

    verdict = clarify.ClarifyVerdict(
        passed=not case.expected_missing, missing=case.expected_missing,
    )
    stub_stop_history(monkeypatch, [])
    monkeypatch.setattr(seam, "judge_issue_body", lambda *a, **k: verdict)
    comments, edits = _record_writes(monkeypatch)

    proceed = clarify.enforce(
        issue, config_domain.RunnerConfig(), REPO, RUN_ID,
    )

    assert proceed is (case.expected_missing == ())
    if not case.expected_missing:
        assert (comments, edits) == ([], [])
        return
    assert len(comments) == 1
    body = comments[0][2]
    for piece in case.expected_missing:
        assert clarify.missing_text(piece, language_code="en") in body
    assert edits == [(
        issue["number"], REPO,
        delivery_labels.NEEDS_DETAIL_LABEL, delivery_labels.READY_LABEL,
    )]


# --- real-runner end to end ------------------------------------------------

@pytest.mark.parametrize("missing", [
    ["observable_result"],
    ["acceptance_condition"],
    ["single_outcome"],
    ["observable_result", "acceptance_condition", "single_outcome"],
])
def test_thin_ticket_stops_before_any_worktree_or_session(
    clone, tmp_path, monkeypatch, caplog, missing,
):
    """One real run per failing check: comment, label swap, nothing else."""
    monkeypatch.setattr(seam, "new_run_id", lambda: RUN_ID)
    install_fake_pi(monkeypatch, tmp_path, fake_pi_thin(missing))
    comments: list[str] = []
    labels = {ISSUE_NUMBER: [delivery_labels.READY_LABEL]}
    install_fake_gh(monkeypatch, comments, labels)
    caplog.set_level("INFO")

    result = runner.process_issue(
        THIN_ISSUE, gate_config(clone, tmp_path), REPO,
    )

    assert result == runner.IssueResult("needs-detail", None)
    # ONE comment, naming the missing pieces and the repair action.
    assert len(comments) == 1
    body = comments[0]
    # Issue #1336: the claim payload's author is mentioned so GitHub
    # notifies the person on the stopped ticket.
    assert "@alice" in body.splitlines()[0]
    assert f"<!-- orbi:run={RUN_ID} -->" in body
    assert f"run_id={RUN_ID}" in body
    for piece in missing:
        assert clarify.missing_text(piece, language_code="en") in body
    assert delivery_labels.NEEDS_DETAIL_LABEL in body
    # The labels are swapped: ai-ready off, ai-needs-detail on.
    assert labels[ISSUE_NUMBER] == [delivery_labels.NEEDS_DETAIL_LABEL]
    assert "clarify_needs_detail" in caplog.text
    # No worktree, branch, Pi session or PR for a stopped ticket.
    assert not worktree_for(clone, RUN_ID).exists()
    assert not (clone / ".worktrees").exists()
    assert not (clone / ".pi-session").exists()
    assert git(clone, "branch", "--list", "orbi/*").strip() == ""
    assert not list(clone.glob("**/impl.py"))


SPLIT_ANSWER = {
    "missing": ["single_outcome"],
    "suggestion": {
        "kind": "split",
        "items": [
            {
                "result": "Users can tag a note",
                "acceptance": (
                    "after adding a tag, filtering by it finds the note; "
                    "the tag survives a reload"
                ),
            },
            {
                "result": "Users can export a note as Markdown",
                "acceptance": (
                    "Export downloads a .md file with title, body and tags"
                ),
                "after": 1,
            },
        ],
    },
}

CRITERIA_ANSWER = {
    "missing": ["acceptance_condition"],
    "suggestion": {
        "kind": "criteria",
        "items": [
            "Adding a tag makes the note findable by filtering",
            "The tag survives a reload",
        ],
    },
}


def fake_pi_answer(answer: dict) -> str:
    """The gate session's answer: the verdict its tool writes to the file.

    Issue #1955: the gate reads `ORBI_CLARIFY_OUT`, not stdout, so the
    fake plays the `clarify_verdict` tool rather than a chat reply.
    """
    return (
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "with open(os.environ['ORBI_CLARIFY_OUT'], 'w',\n"
        "          encoding='utf-8') as handle:\n"
        f"    handle.write({json.dumps(answer)!r})\n"
        "sys.stdout.write('verdict sent')\n"
    )


@pytest.mark.parametrize("language_code", ["en", "zh"])
def test_the_real_runner_proposes_the_split_for_a_bundled_ticket(
    clone, tmp_path, monkeypatch, language_code,
):
    """Acceptance 1 (Issue #1978) at the real entry point: a ticket that
    fails `single_outcome` AND `acceptance_condition` (the evidence shape:
    owner.invalid/repo-e2e-2609260042#253) is stopped with the split plan, not with
    the generic repair block. `/orbi split` reads that very section."""
    fix_run_id(monkeypatch, RUN_ID)
    answer = {
        "missing": ["acceptance_condition", "single_outcome"],
        "suggestion": SPLIT_ANSWER["suggestion"],
    }
    install_fake_pi(monkeypatch, tmp_path, fake_pi_answer(answer))
    comments: list[str] = []
    labels = {ISSUE_NUMBER: [delivery_labels.READY_LABEL]}
    install_fake_gh(monkeypatch, comments, labels)

    result = runner.process_issue(
        THIN_ISSUE,
        gate_config(clone, tmp_path, message_language=language_code),
        REPO,
    )

    assert result == runner.IssueResult("needs-detail", None)
    assert len(comments) == 1
    body = comments[0]
    assert (FIXTURES / f"split.{language_code}.md").read_text() in body
    # The section the comment carries is exactly what `/orbi split` parses.
    assert clarify.parse_suggestion(body) == SPLIT_PROPOSAL
    assert language.text(
        language_code, clarify.SUGGESTION_REPLY[clarify.SUGGESTION_SPLIT],
    ) in body
    # One instruction: no generic repair block beside the proposal.
    assert language.text(
        language_code, "clarify.repair", ready_label="ai-ready",
    ) not in body
    assert labels[ISSUE_NUMBER] == [delivery_labels.NEEDS_DETAIL_LABEL]
    assert not worktree_for(clone, RUN_ID).exists()


@pytest.mark.parametrize("language_code", ["en", "zh"])
def test_the_real_runner_posts_the_proposal_in_the_stop_comment(
    clone, tmp_path, monkeypatch, language_code,
):
    """The user path: the claim-time gate stops the ticket and the comment
    the author reads carries the rendered section, in their language.

    A split proposal is the ticket the gate cannot complete on its own — a
    criteria proposal is applied instead (Issue #2206, proven by
    `test_the_real_runner_appends_the_criteria_and_delivers`).
    """
    fix_run_id(monkeypatch, RUN_ID)
    install_fake_pi(monkeypatch, tmp_path, fake_pi_answer(SPLIT_ANSWER))
    comments: list[str] = []
    labels = {ISSUE_NUMBER: [delivery_labels.READY_LABEL]}
    install_fake_gh(monkeypatch, comments, labels)

    result = runner.process_issue(
        dict(THIN_ISSUE),
        gate_config(clone, tmp_path, message_language=language_code),
        REPO,
    )

    assert result == runner.IssueResult("needs-detail", None)
    assert len(comments) == 1
    body = comments[0]
    # The rendered fixture IS the engine output a person may depend on.
    assert (FIXTURES / f"split.{language_code}.md").read_text() in body
    assert language.text(
        language_code, "clarify.suggestion.edit",
    ) in body
    assert labels[ISSUE_NUMBER] == [delivery_labels.NEEDS_DETAIL_LABEL]
    assert not worktree_for(clone, RUN_ID).exists()


def fake_pi_answer_dumping_prompt(answer: dict, dump: Path) -> str:
    """The gate session, recording the system prompt the engine handed it.

    Issue #1634: `--system-prompt` carries a FILE path, so the fake reads
    that file — this is the exact text Pi receives. Only the isolated gate
    session (`--no-builtin-tools`) dumps: since Issue #2206 the ticket is
    delivered in the same claim, and the delivery prompt is not what this
    test reads.
    """
    return (
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "if '--no-builtin-tools' not in args:\n"
        "    sys.exit(1)\n"
        "path = args[args.index('--system-prompt') + 1]\n"
        f"with open({str(dump)!r}, 'w', encoding='utf-8') as handle:\n"
        "    handle.write(open(path, encoding='utf-8').read())\n"
        "with open(os.environ['ORBI_CLARIFY_OUT'], 'w',\n"
        "          encoding='utf-8') as handle:\n"
        f"    handle.write({json.dumps(answer)!r})\n"
        "sys.stdout.write('verdict sent')\n"
    )


@pytest.mark.parametrize("language_code, sentence", [
    ("en", "Write every proposal value in English."),
    ("zh", "Write every proposal value in Chinese."),
])
def test_the_real_runner_tells_the_gate_which_language_to_propose_in(
    clone, tmp_path, monkeypatch, language_code, sentence,
):
    """Issue #1971 acceptance 1, at the real entry point: the session the
    claim starts for a zh repository is told to write Chinese, so the
    criteria the gate appends to the ticket cannot come out English."""
    fix_run_id(monkeypatch, RUN_ID)
    dump = tmp_path / "gate-system-prompt.txt"
    install_fake_pi(
        monkeypatch, tmp_path, fake_pi_answer_dumping_prompt(CRITERIA_ANSWER, dump),
    )
    comments: list[str] = []
    labels = {ISSUE_NUMBER: [delivery_labels.READY_LABEL]}
    bodies: dict[int, str] = {}
    install_fake_gh(monkeypatch, comments, labels, bodies=bodies)

    runner.process_issue(
        dict(THIN_ISSUE),
        gate_config(clone, tmp_path, message_language=language_code),
        REPO,
    )

    assert sentence in dump.read_text(encoding="utf-8")
    # Issue #2206: a criteria proposal is written onto the ticket, in the
    # repository's message language.
    assert acceptance_section.render_acceptance(
        tuple(item.text for item in CRITERIA_PROPOSAL.items), language_code,
    ) in bodies[ISSUE_NUMBER]


def test_ticket_the_gate_accepts_is_delivered(clone, tmp_path, monkeypatch):
    """The gate is a gate, not a wall: a passing verdict delivers.

    The ticket here already carries `ai-needs-detail` from an earlier
    thin-ticket stop (the author edited the body and re-added
    `ai-ready`); the claim must clear the stale stop label (Issue #1379).
    """
    monkeypatch.setattr(seam, "new_run_id", lambda: RUN_ID)
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI_PASSING_GATE)
    comments: list[str] = []
    labels = {ISSUE_NUMBER: [
        delivery_labels.READY_LABEL, delivery_labels.NEEDS_DETAIL_LABEL,
    ]}
    install_fake_gh(monkeypatch, comments, labels)
    repaired_issue = dict(THIN_ISSUE, labels=[
        {"name": delivery_labels.READY_LABEL},
        {"name": delivery_labels.NEEDS_DETAIL_LABEL},
    ])

    result = runner.process_issue(
        repaired_issue, gate_config(clone, tmp_path), REPO,
    )

    assert result.url == PR_URL
    assert worktree_for(clone, RUN_ID).is_dir()
    assert delivery_labels.PR_OPENED_LABEL in labels[ISSUE_NUMBER]
    # The stale gate label is gone once the ticket is claimed.
    assert delivery_labels.NEEDS_DETAIL_LABEL not in labels[ISSUE_NUMBER]
    assert all("not ready to deliver" not in body for body in comments)
    assert len(comments) == 4
    assert re.search(r"<!-- orbi:run=[0-9a-f]{8} -->", comments[0])


def test_model_error_lets_the_ticket_through(
    clone, tmp_path, monkeypatch, caplog,
):
    """A failed judgment is a bypass: the delivery proceeds (Issue #1088)."""
    monkeypatch.setattr(seam, "new_run_id", lambda: RUN_ID)
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI_MODEL_ERROR)
    comments: list[str] = []
    labels = {ISSUE_NUMBER: [delivery_labels.READY_LABEL]}
    install_fake_gh(monkeypatch, comments, labels)
    caplog.set_level("INFO")

    result = runner.process_issue(
        THIN_ISSUE, gate_config(clone, tmp_path), REPO,
    )

    assert result.url == PR_URL
    assert delivery_labels.NEEDS_DETAIL_LABEL not in labels[ISSUE_NUMBER]
    assert "clarify_check_skipped" in caplog.text


# --- Issue #1904: the real runner does not repeat an unchanged stop -------

def _pi_that_must_not_run(marker: Path) -> str:
    """A fake Pi that records any invocation and fails the run."""
    return (
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        f"pathlib.Path({str(marker)!r}).write_text('invoked')\n"
        "sys.exit(1)\n"
    )


def test_unchanged_ticket_re_labelled_ready_is_not_judged_again(
    clone, tmp_path, monkeypatch, caplog,
):
    """Acceptance #1/#2: one stop per text, the queue keeps moving.

    The repository automation re-adds `ai-ready` without editing the
    body. The next claim must make no model call, post no comment and
    send no notification, and must re-apply the stop labels so the
    ticket leaves the `label:ai-ready` scan and never starves the other
    ready tickets.
    """
    fix_run_id(monkeypatch, RUN_ID)
    install_fake_pi(monkeypatch, tmp_path, fake_pi_thin(["single_outcome"]))
    comments: list[str] = []
    labels = {ISSUE_NUMBER: [delivery_labels.READY_LABEL]}
    install_fake_gh(monkeypatch, comments, labels)
    notified = record_stop_notifications(monkeypatch)
    config = gate_config(clone, tmp_path)
    caplog.set_level("INFO")

    assert runner.process_issue(THIN_ISSUE, config, REPO) == (
        runner.IssueResult("needs-detail", None)
    )
    assert len(comments) == 1
    assert clarify.stop_marker(THIN_ISSUE) in comments[0]
    assert len(notified) == 1

    # The repository automation re-adds the claim label, body untouched.
    labels[ISSUE_NUMBER].append(delivery_labels.READY_LABEL)
    calls = tmp_path / "pi-invoked"
    install_fake_pi(monkeypatch, tmp_path, _pi_that_must_not_run(calls))
    caplog.clear()

    assert runner.process_issue(THIN_ISSUE, config, REPO) == (
        runner.IssueResult("needs-detail", None)
    )
    # NO model call, NO second comment, NO second notification.
    assert not calls.exists()
    assert len(comments) == 1
    assert len(notified) == 1
    # The ticket is stopped again, so the ai-ready scan no longer sees it
    # and the other ready tickets stay claimable.
    assert labels[ISSUE_NUMBER] == [delivery_labels.NEEDS_DETAIL_LABEL]
    assert not delivery_labels.is_pickup_eligible(labels[ISSUE_NUMBER])
    assert "clarify_already_stopped" in caplog.text
    assert "clarify_needs_detail" not in caplog.text
    assert not worktree_for(clone, RUN_ID).exists()


def test_edited_failing_ticket_is_judged_again_and_gets_a_new_comment(
    clone, tmp_path, monkeypatch,
):
    """Acceptance #3 (failing path): an edit re-runs the judgment."""
    fix_run_id(monkeypatch, RUN_ID)
    install_fake_pi(monkeypatch, tmp_path, fake_pi_thin(["single_outcome"]))
    comments: list[str] = []
    labels = {ISSUE_NUMBER: [delivery_labels.READY_LABEL]}
    install_fake_gh(monkeypatch, comments, labels)
    config = gate_config(clone, tmp_path)

    assert runner.process_issue(THIN_ISSUE, config, REPO) == (
        runner.IssueResult("needs-detail", None)
    )
    assert len(comments) == 1

    edited = dict(
        THIN_ISSUE,
        body=THIN_ISSUE["body"] + "\n\nAlso add CSV export.",
        labels=[
            {"name": delivery_labels.READY_LABEL},
            {"name": delivery_labels.NEEDS_DETAIL_LABEL},
        ],
    )
    labels[ISSUE_NUMBER].append(delivery_labels.READY_LABEL)

    assert runner.process_issue(edited, config, REPO) == (
        runner.IssueResult("needs-detail", None)
    )
    assert len(comments) == 2
    assert clarify.stop_marker(edited) in comments[1]
    assert comments[0] != comments[1]
    assert labels[ISSUE_NUMBER] == [delivery_labels.NEEDS_DETAIL_LABEL]
    assert not worktree_for(clone, RUN_ID).exists()


def test_edited_passing_ticket_is_judged_again_and_delivered(
    clone, tmp_path, monkeypatch,
):
    """Acceptance #3 (passing path): the repaired body is delivered."""
    fix_run_id(monkeypatch, RUN_ID)
    install_fake_pi(monkeypatch, tmp_path, fake_pi_thin(["single_outcome"]))
    comments: list[str] = []
    labels = {ISSUE_NUMBER: [delivery_labels.READY_LABEL]}
    install_fake_gh(monkeypatch, comments, labels)
    config = gate_config(clone, tmp_path)

    assert runner.process_issue(THIN_ISSUE, config, REPO) == (
        runner.IssueResult("needs-detail", None)
    )
    assert len(comments) == 1

    edited = dict(
        THIN_ISSUE,
        body=(
            "GET /health returns 500; it should return 200, verified by a "
            "regression test."
        ),
        labels=[
            {"name": delivery_labels.READY_LABEL},
            {"name": delivery_labels.NEEDS_DETAIL_LABEL},
        ],
    )
    labels[ISSUE_NUMBER].append(delivery_labels.READY_LABEL)
    install_fake_pi(monkeypatch, tmp_path, FAKE_PI_PASSING_GATE)

    result = runner.process_issue(edited, config, REPO)

    assert result.url == PR_URL
    assert worktree_for(clone, RUN_ID).is_dir()
    assert delivery_labels.NEEDS_DETAIL_LABEL not in labels[ISSUE_NUMBER]
    assert len(comments) > 1


# --- Issue #1926: the proposal the stop comment may carry ------------------

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "suggestion"

# The two proposals the engine renders. They are the fixtures every other
# consumer tests against, so the same values drive the renderer and the
# parser here.
SPLIT_PROPOSAL = clarify.Suggestion(kind=clarify.SUGGESTION_SPLIT, items=(
    clarify.SuggestionItem(
        text="Users can tag a note",
        acceptance=(
            "after adding a tag, filtering by it finds the note; the tag "
            "survives a reload"
        ),
    ),
    clarify.SuggestionItem(
        text="Users can export a note as Markdown",
        acceptance="Export downloads a .md file with title, body and tags",
        after=1,
    ),
))

CRITERIA_PROPOSAL = clarify.Suggestion(
    kind=clarify.SUGGESTION_CRITERIA,
    items=(
        clarify.SuggestionItem(
            text="Adding a tag makes the note findable by filtering",
        ),
        clarify.SuggestionItem(text="The tag survives a reload"),
    ),
)

# kind -> (proposal, the one missing piece it answers)
PROPOSALS = {
    clarify.SUGGESTION_SPLIT: (SPLIT_PROPOSAL, "single_outcome"),
    clarify.SUGGESTION_CRITERIA: (
        CRITERIA_PROPOSAL, "acceptance_condition",
    ),
}

LANGUAGES = ("en", "zh")


def _failing(missing, suggestion=None):
    return clarify.ClarifyVerdict(
        passed=False, missing=missing, suggestion=suggestion,
    )


def _section(lines, kind=clarify.SUGGESTION_SPLIT):
    """One proposal section around the given item lines."""
    return "\n".join([
        f"<!-- orbi:suggestion:v1 kind={kind} -->",
        *lines,
        "<!-- /orbi/suggestion -->",
    ])


@pytest.mark.parametrize("language_code", LANGUAGES)
@pytest.mark.parametrize("kind", sorted(PROPOSALS))
def test_the_rendered_proposal_matches_its_fixture(kind, language_code):
    """Acceptance 1: both kinds render in en and zh, markers included."""
    proposal, missing = PROPOSALS[kind]
    block = clarify.verdict_suggestion(
        _failing((missing,), proposal), language_code,
    )
    fixture = FIXTURES / f"{kind}.{language_code}.md"
    assert block + "\n" == fixture.read_text(encoding="utf-8")
    assert block.startswith(f"<!-- orbi:suggestion:v1 kind={kind} -->\n")
    # Every proposal names the command that acts on it: a split creates the
    # tickets (Issue #1927), criteria land in the ticket body (#1929).
    tail = language.text(language_code, "clarify.suggestion.edit")
    tail += "\n" + language.text(
        language_code, clarify.SUGGESTION_REPLY[kind],
    )
    assert block.rstrip().endswith(tail)


@pytest.mark.parametrize("language_code, expected", [
    ("en", "Reply `/orbi amend` to add these and start."),
    ("zh", "回复 `/orbi amend` 即可把这些加入工单并开始交付。"),
])
def test_the_criteria_proposal_tells_the_reader_to_reply_amend(
    language_code, expected,
):
    """Acceptance 3 (Issue #1975): the rendered stop comment names the typed
    command word `amend` in both languages."""
    assert language.text(
        language_code, clarify.SUGGESTION_REPLY[clarify.SUGGESTION_CRITERIA],
    ) == expected


@pytest.mark.parametrize("language_code", LANGUAGES)
@pytest.mark.parametrize("kind", sorted(PROPOSALS))
def test_the_stop_comment_carries_the_proposal_and_the_edit_sentence(
    kind, language_code,
):
    """Acceptance 1 and 2 (Issue #1962): a proposal comment gives ONE
    instruction — the proposal, its edit sentence and the command sentence
    that acts on it (a split creates the tickets, criteria land in the
    body). The generic repair block and its follow-up paragraph are a
    second, competing instruction and are not rendered beside a proposal.
    """
    proposal, missing = PROPOSALS[kind]
    verdict = _failing((missing,), proposal)
    body = clarify.render_comment(
        ISSUE, verdict, RUN_ID, language_code=language_code,
    )
    block = clarify.verdict_suggestion(verdict, language_code)
    assert block in body
    assert body.index(clarify.missing_text(missing, language_code)) < (
        body.index(block)
    )
    edit = language.text(language_code, "clarify.suggestion.edit")
    reply = language.text(language_code, clarify.SUGGESTION_REPLY[kind])
    assert block.rstrip().endswith(f"{edit}\n{reply}")
    assert edit in body and reply in body
    # One instruction, not two: no repair sentence, no `Outcome/Acceptance`
    # template, no follow-up paragraph.
    for key in (
        "clarify.repair", "clarify.repair_outcome",
        "clarify.repair_acceptance", "clarify.followup",
    ):
        assert language.text(
            language_code, key, ready_label="ai-ready",
            needs_detail_label=delivery_labels.NEEDS_DETAIL_LABEL,
        ) not in body
    assert "```" not in body
    # The run correlation line still closes the instruction.
    assert f"\n\nrun_id={RUN_ID}\n\n" in body


@pytest.mark.parametrize("language_code", LANGUAGES)
def test_a_stop_without_a_proposal_keeps_the_repair_block(language_code):
    """Acceptance 3 (Issue #1962): a stop the gate cannot propose for is
    unchanged — the repair sentence, the `Outcome/Acceptance` template and
    the follow-up paragraph still tell the reader how to fix the body."""
    body = clarify.render_comment(
        ISSUE,
        _failing(("observable_result", "acceptance_condition")),
        RUN_ID, language_code=language_code,
    )
    assert language.text(
        language_code, "clarify.repair", ready_label="ai-ready",
    ) in body
    assert language.text(language_code, "clarify.repair_outcome") in body
    assert language.text(language_code, "clarify.repair_acceptance") in body
    assert language.text(
        language_code, "clarify.followup",
        needs_detail_label=delivery_labels.NEEDS_DETAIL_LABEL,
    ) in body
    assert clarify.SUGGESTION_START_PREFIX not in body


@pytest.mark.parametrize("language_code", LANGUAGES)
def test_a_bundled_ticket_gets_the_split_proposal(language_code):
    """Acceptance 1 (Issue #1978): the most common broken shape — several
    unrelated goals and no acceptance condition — gets the split plan.

    Every split item carries its own acceptance line, so one split answers
    both failures; the comment still gives ONE instruction (Issue #1962):
    the proposal and the `/orbi split` sentence, never the generic repair
    block beside it."""
    verdict = _failing(
        ("acceptance_condition", "single_outcome"), SPLIT_PROPOSAL,
    )
    body = clarify.render_comment(
        ISSUE, verdict, RUN_ID, language_code=language_code,
    )
    block = clarify.verdict_suggestion(verdict, language_code)
    assert block
    assert block in body
    assert block.startswith(clarify.SUGGESTION_START + "split -->")
    # Both failed pieces are still named, and before the instruction.
    for item in ("acceptance_condition", "single_outcome"):
        assert clarify.missing_text(item, language_code) in body
        assert body.index(clarify.missing_text(item, language_code)) < (
            body.index(block)
        )
    # The split instruction, and only it: no criteria sentence, no generic
    # repair block, no `Outcome/Acceptance` template, no follow-up.
    reply = language.text(
        language_code, clarify.SUGGESTION_REPLY[clarify.SUGGESTION_SPLIT],
    )
    assert reply in body
    assert language.text(
        language_code,
        clarify.SUGGESTION_REPLY[clarify.SUGGESTION_CRITERIA],
    ) not in body
    for key in (
        "clarify.repair", "clarify.repair_outcome",
        "clarify.repair_acceptance", "clarify.followup",
    ):
        assert language.text(
            language_code, key, ready_label="ai-ready",
            needs_detail_label=delivery_labels.NEEDS_DETAIL_LABEL,
        ) not in body
    assert "```" not in body


@pytest.mark.parametrize("language_code", LANGUAGES)
def test_a_split_is_rendered_whatever_else_is_missing(language_code):
    """Issue #1978: the renderer maps a verdict that fails
    `single_outcome` to the split proposal, whatever else also failed —
    one rule, not a per-pair special case."""
    verdict = _failing(
        ("single_outcome", "observable_result"), SPLIT_PROPOSAL,
    )
    body = clarify.render_comment(
        ISSUE, verdict, RUN_ID, language_code=language_code,
    )
    assert clarify.SUGGESTION_START + "split -->" in body
    assert language.text(
        language_code, clarify.SUGGESTION_REPLY[clarify.SUGGESTION_SPLIT],
    ) in body


@pytest.mark.parametrize("language_code", LANGUAGES)
def test_an_acceptance_only_stop_still_renders_the_criteria_draft(
    language_code,
):
    """Acceptance 2 (Issue #1978): a stop for `acceptance_condition` alone
    keeps today's criteria draft and its `/orbi amend` sentence, and never
    the split instruction."""
    verdict = _failing(("acceptance_condition",), CRITERIA_PROPOSAL)
    body = clarify.render_comment(
        ISSUE, verdict, RUN_ID, language_code=language_code,
    )
    block = clarify.verdict_suggestion(verdict, language_code)
    assert block
    assert block.startswith(clarify.SUGGESTION_START + "criteria -->")
    assert block in body
    assert language.text(
        language_code, clarify.SUGGESTION_REPLY[clarify.SUGGESTION_CRITERIA],
    ) in body
    assert language.text(
        language_code, clarify.SUGGESTION_REPLY[clarify.SUGGESTION_SPLIT],
    ) not in body
    assert "```" not in body


@pytest.mark.parametrize("suggestion, missing", [
    # The model declined, or could not propose: nothing is rendered.
    (None, ("single_outcome",)),
    (None, ("acceptance_condition",)),
    # Kind mismatch: the split answers `single_outcome` and the criteria
    # draft `acceptance_condition` alone, never each other's failure.
    (SPLIT_PROPOSAL, ("acceptance_condition",)),
    (CRITERIA_PROPOSAL, ("single_outcome",)),
    (CRITERIA_PROPOSAL, ("acceptance_condition", "single_outcome")),
    (SPLIT_PROPOSAL, ("observable_result",)),
    # Unusable proposals.
    (
        clarify.Suggestion(
            kind=clarify.SUGGESTION_SPLIT,
            items=SPLIT_PROPOSAL.items[:1],
        ),
        ("single_outcome",),
    ),
    (
        clarify.Suggestion(kind=clarify.SUGGESTION_SPLIT, items=(
            clarify.SuggestionItem(text="Users can tag a note", acceptance=""),
            clarify.SuggestionItem(
                text="Users can export a note", acceptance="a", after=1,
            ),
        )),
        ("single_outcome",),
    ),
    (
        clarify.Suggestion(kind=clarify.SUGGESTION_SPLIT, items=(
            clarify.SuggestionItem(text="", acceptance="a"),
            clarify.SuggestionItem(
                text="Users can export a note", acceptance="b",
            ),
        )),
        ("single_outcome",),
    ),
    (
        clarify.Suggestion(kind=clarify.SUGGESTION_SPLIT, items=(
            clarify.SuggestionItem(
                text="Users can tag a note", acceptance="a",
            ),
            clarify.SuggestionItem(
                text="Users can export a note", acceptance="b", after=2,
            ),
        )),
        ("single_outcome",),
    ),
    (
        clarify.Suggestion(kind=clarify.SUGGESTION_CRITERIA, items=()),
        ("acceptance_condition",),
    ),
])
def test_an_unusable_proposal_keeps_the_stop_comment_byte_for_byte(
    suggestion, missing,
):
    """Acceptance 2: no section, no edit sentence, identical bytes."""
    with_proposal = clarify.render_comment(
        ISSUE, _failing(missing, suggestion), RUN_ID, language_code="en",
    )
    without = clarify.render_comment(
        ISSUE, _failing(missing), RUN_ID, language_code="en",
    )
    assert with_proposal == without
    assert "orbi:suggestion" not in with_proposal
    assert "Editing this comment" not in with_proposal


def test_the_gate_prompt_allows_the_split_when_acceptance_also_fails():
    """Acceptance 3 (Issue #1978): the split proposal is allowed whenever
    `single_outcome` fails, with or without a missing acceptance condition,
    because every split item carries its own acceptance line; the criteria
    draft keeps its "ONLY acceptance_condition" rule."""
    prompt = clarify.CLARIFY_SYSTEM_PROMPT
    assert (
        '- single_outcome failed, with or without "acceptance_condition" '
        'also failing: suggestion {"kind": "split", '
    ) in prompt
    assert '- ONLY acceptance_condition failed: suggestion {"kind": ' in prompt
    # The pre-#1978 restriction is gone: a split was proposed only when
    # `single_outcome` failed alone.
    assert "ONLY single_outcome failed" not in prompt


def test_the_gate_prompt_names_the_configured_output_language():
    """Issue #1971: the proposal's VALUES follow the repository's
    `message_language`, named from the catalog.

    The language the model has to write in comes from the configuration the
    engine already has, never from the ticket text: telling the model to
    detect the language changed the verdict itself (Issue #1971's
    evidence)."""
    en = clarify.render_system_prompt("en")
    zh = clarify.render_system_prompt("zh")
    assert "Write every proposal value in English." in en
    assert "Write every proposal value in Chinese." in zh
    assert "Write every proposal value in English." not in zh
    # The judgment protocol and the tool schema stay untouched.
    assert en.startswith(clarify.CLARIFY_SYSTEM_PROMPT)
    assert zh.startswith(clarify.CLARIFY_SYSTEM_PROMPT)


def test_the_gate_prompt_guards_the_proposal():
    """The model may propose only from the ticket text, only for the two
    documented cases, and must decline when a fact or a decision is
    missing (Issue #1926)."""
    prompt = clarify.CLARIFY_SYSTEM_PROMPT
    for marker in (
        'single_outcome failed, with or without "acceptance_condition" ',
        "ONLY acceptance_condition failed",
        "adding no goal or scope the text does not state",
        "no count cap",
        "never invent a goal",
        "omit the argument",
        "decision only a person can make",
    ):
        assert marker in prompt, marker


def test_the_criteria_proposal_is_not_limited_to_stated_acceptance_lines():
    """A ticket stopped only for a missing acceptance condition states no
    acceptance line, so requiring one in the text would leave the criteria
    proposal unreachable (Issue #1967). The split proposal keeps that
    requirement: its items restate goals the text already states."""
    prompt = clarify.CLARIFY_SYSTEM_PROMPT
    assert "every result and every acceptance line must be stated" not in prompt
    # Criteria: a concrete check over the goals the text states, invented
    # goals still forbidden.
    assert (
        "One string per acceptance condition: a concrete check that tells a "
        "finished delivery of the goals the text states from an unfinished "
        "one; never invent a goal."
    ) in prompt
    # Split: each item's result and acceptance still come from the text.
    assert (
        "One item per new ticket, each result and acceptance stated in the "
        "text:"
    ) in prompt


@pytest.mark.parametrize("answer", [
    None,
    "not a proposal",
    {},
    {"kind": "split"},
    {"kind": "plan", "items": ["Users can tag a note"]},
    {"kind": "split", "items": []},
    {"kind": "criteria", "items": []},
    {"kind": "criteria", "items": ["  "]},
    {"kind": "criteria", "items": [["nested"]]},
    # A single item is not a split of anything.
    {"kind": "split", "items": [{"result": "A", "acceptance": "a"}]},
    # A split item is an object, and it needs both lines.
    {"kind": "split", "items": ["A plain string", "Another one"]},
    {"kind": "split", "items": [{"result": "A"}, {"result": "B"}]},
    {"kind": "split", "items": [
        {"result": "A", "acceptance": "a"},
        {"result": "B", "acceptance": "b", "after": True},
    ]},
    # A multi-line value would break the one-line grammar.
    {"kind": "criteria", "items": ["first\nsecond"]},
    {"kind": "split", "items": [
        {"result": "A", "acceptance": "a"},
        {"result": "B", "acceptance": "b", "after": "1"},
    ]},
    # The dependency must name an earlier item.
    {"kind": "split", "items": [
        {"result": "A", "acceptance": "a"},
        {"result": "B", "acceptance": "b", "after": 2},
    ]},
])
def test_suggestion_answer_rejects_an_unusable_proposal(answer):
    assert clarify.suggestion_answer(answer) is None


def test_parse_verdict_reads_the_optional_proposal():
    verdict = clarify.parse_verdict({
        "missing": ["single_outcome"],
        "suggestion": {
            "kind": "split",
            "items": [
                {
                    "result": "Users can tag a note",
                    "acceptance": (
                        "after adding a tag, filtering by it finds the note; "
                        "the tag survives a reload"
                    ),
                },
                {
                    "result": "Users can export a note as Markdown",
                    "acceptance": (
                        "Export downloads a .md file with title, body and tags"
                    ),
                    "after": 1,
                },
            ],
        },
    })
    assert verdict == clarify.ClarifyVerdict(
        passed=False, missing=("single_outcome",), suggestion=SPLIT_PROPOSAL,
    )


def test_parse_verdict_reads_a_criteria_proposal():
    verdict = clarify.parse_verdict({
        "missing": ["acceptance_condition"],
        "suggestion": {
            "kind": "criteria",
            "items": [
                "Adding a tag makes the note findable by filtering",
                "The tag survives a reload",
            ],
        },
    })
    assert verdict == clarify.ClarifyVerdict(
        passed=False, missing=("acceptance_condition",),
        suggestion=CRITERIA_PROPOSAL,
    )


def test_a_broken_proposal_never_discards_the_verdict():
    """The verdict is what stops the ticket: an unusable proposal beside it
    only means today's comment, plus the one drop line (Issue #1958)."""
    verdict = clarify.parse_verdict(
        {"missing": ["single_outcome"], "suggestion": {"kind": "split"}}
    )
    assert (verdict.passed, verdict.missing) == (False, ("single_outcome",))
    assert verdict.suggestion is None
    assert verdict.suggestion_dropped == "unusable"
    assert clarify.parse_verdict(
        {"missing": [], "suggestion": "nonsense"}
    ) == clarify.ClarifyVerdict(passed=True, missing=())


# --- Issue #1958: a proposal the gate drops is journaled, never silent ----

# The answer the model really gave when the dropped proposal went unnoticed
# (orbi-build/orbi#1955): the proposal keys sit at the TOP LEVEL instead of
# under the "suggestion" key the protocol asks for. Since Issue #1955 the
# engine reads the decoded JSON its `clarify_verdict` tool wrote (the tool
# schema now refuses this shape), so this payload is what the reader must
# still handle if a verdict file ever carries it: dropped, never a crash.
MISPLACED_ANSWER = {
    "missing": ["single_outcome"],
    "kind": "split",
    "items": [
        {"result": "Users can tag a note", "acceptance": "A tag finds it"},
        {"result": "Users can export a note", "acceptance": "A .md downloads"},
    ],
}


def test_parse_verdict_records_a_misplaced_proposal():
    """Acceptance 1: the top-level proposal is dropped, the verdict stays."""
    verdict = clarify.parse_verdict(MISPLACED_ANSWER)
    assert (verdict.passed, verdict.missing) == (
        False, ("single_outcome",),
    )
    assert verdict.suggestion is None
    assert verdict.suggestion_dropped == "misplaced"


@pytest.mark.parametrize("suggestion", [
    # A split with no items at all.
    {"kind": "split"},
    # A split that would split into one ticket.
    {"kind": "split", "items": [
        {"result": "Only slice", "acceptance": "It is delivered"},
    ]},
    # Not an object, so not a proposal.
    "nonsense",
])
def test_parse_verdict_records_an_unusable_proposal(suggestion):
    """Acceptance 2: a value that fails validation is dropped as unusable."""
    verdict = clarify.parse_verdict({
        "missing": ["single_outcome"], "suggestion": suggestion,
    })
    assert (verdict.passed, verdict.missing) == (
        False, ("single_outcome",),
    )
    assert verdict.suggestion is None
    assert verdict.suggestion_dropped == "unusable"


def test_parse_verdict_records_no_drop_without_a_proposal():
    """Acceptance 2: no proposal, no event — and a usable one never drops.

    A passing verdict drops nothing either: it renders no proposal, so
    there is nothing to report.
    """
    assert clarify.parse_verdict(
        {"missing": ["single_outcome"]}
    ).suggestion_dropped is None
    assert clarify.parse_verdict({
        "missing": ["acceptance_condition"],
        "suggestion": {"kind": "criteria", "items": ["A tag finds it"]},
    }).suggestion_dropped is None
    assert clarify.parse_verdict(
        {"missing": [], "kind": "split"}
    ).suggestion_dropped is None


@pytest.mark.parametrize("answer,reason", [
    (MISPLACED_ANSWER, "misplaced"),
    ({
        "missing": ["single_outcome"], "suggestion": {"kind": "split"},
    }, "unusable"),
])
def test_judge_issue_body_journals_the_dropped_proposal(
    monkeypatch, caplog, answer, reason,
):
    """Acceptance 1+3: ONE registered event names the Issue and the reason."""
    verdict_agent(monkeypatch, answer)
    caplog.set_level("INFO")

    verdict = clarify.judge_issue_body(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    )
    assert verdict is not None and verdict.passed is False
    assert "clarify_suggestion_dropped" in caplog.text
    assert f"issue={ISSUE['number']}" in caplog.text
    assert f"reason={reason}" in caplog.text


def test_judge_issue_body_journals_nothing_without_a_proposal(
    monkeypatch, caplog,
):
    """Acceptance 2: the common answer adds no drop line."""
    verdict_agent(monkeypatch, {"missing": ["single_outcome"]})
    caplog.set_level("INFO")

    assert clarify.judge_issue_body(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ).passed is False
    assert "clarify_suggestion_dropped" not in caplog.text


def test_enforce_stops_todays_way_around_a_misplaced_proposal(
    monkeypatch, caplog,
):
    """Acceptance 1: the ticket still stops with today's comment and labels.

    The real parser runs (only the model seam is stubbed), so the proposal
    is dropped exactly as it was in production — the drop is now visible.
    """
    stub_stop_history(monkeypatch, [])
    notified = record_stop_notifications(monkeypatch)
    verdict_agent(monkeypatch, MISPLACED_ANSWER)
    comments, edits = _record_writes(monkeypatch)
    caplog.set_level("INFO")

    assert clarify.enforce(
        ISSUE, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is False
    assert len(comments) == 1
    body = comments[0][2]
    assert clarify.missing_text("single_outcome", language_code="en") in body
    # No proposal section: the draft really was dropped, not rendered.
    assert clarify.SUGGESTION_START_PREFIX not in body
    assert edits == [(
        ISSUE["number"], REPO,
        delivery_labels.NEEDS_DETAIL_LABEL, delivery_labels.READY_LABEL,
    )]
    assert len(notified) == 1
    assert "clarify_suggestion_dropped" in caplog.text
    assert "reason=misplaced" in caplog.text
    assert "clarify_needs_detail" in caplog.text


# --- the parser: rendered, edited and invalid sections --------------------

@pytest.mark.parametrize("language_code", LANGUAGES)
@pytest.mark.parametrize("kind", sorted(PROPOSALS))
def test_the_parser_reads_the_rendered_fixture(kind, language_code):
    """Acceptance 3: the parser accepts what the engine renders, both
    languages and both kinds (the fixture keeps its edit sentence)."""
    proposal, _missing = PROPOSALS[kind]
    fixture = (FIXTURES / f"{kind}.{language_code}.md").read_text(
        encoding="utf-8",
    )
    assert clarify.parse_suggestion(fixture) == proposal


def test_the_parser_accepts_an_edited_section():
    """Acceptance 3: an edit — a slice removed, renamed, reordered — still
    parses, because the grammar reads numbered lines and earlier-only
    dependencies, never the rendered text."""
    removed = _section([
        "1. Users can tag a note",
        "   Acceptance: filtering by the tag finds the note",
        "2. Users can export a note as Markdown",
        "   Acceptance: Export downloads a .md file",
    ])
    assert clarify.parse_suggestion(removed) == clarify.Suggestion(
        kind=clarify.SUGGESTION_SPLIT, items=(
            clarify.SuggestionItem(
                text="Users can tag a note",
                acceptance="filtering by the tag finds the note",
            ),
            clarify.SuggestionItem(
                text="Users can export a note as Markdown",
                acceptance="Export downloads a .md file",
            ),
        ),
    )

    renamed = _section([
        "1. Users can label a note",
        "   Acceptance: filtering by the label finds the note",
        "2. Export (after 1)",
        "   Acceptance: a .md file downloads",
    ])
    assert clarify.parse_suggestion(renamed) == clarify.Suggestion(
        kind=clarify.SUGGESTION_SPLIT, items=(
            clarify.SuggestionItem(
                text="Users can label a note",
                acceptance="filtering by the label finds the note",
            ),
            clarify.SuggestionItem(
                text="Export", acceptance="a .md file downloads", after=1,
            ),
        ),
    )

    # Reordered lines with the dependency re-pointed at an earlier slice.
    reordered = _section([
        "1. Users can tag a note",
        "   Acceptance: filtering by the tag finds the note",
        "2. Export downloads a .md file",
        "   Acceptance: the file carries title, body and tags",
        "3. Filter a note by its tag (after 1)",
        "   Acceptance: the note is listed",
    ])
    assert clarify.parse_suggestion(reordered) == clarify.Suggestion(
        kind=clarify.SUGGESTION_SPLIT, items=(
            clarify.SuggestionItem(
                text="Users can tag a note",
                acceptance="filtering by the tag finds the note",
            ),
            clarify.SuggestionItem(
                text="Export downloads a .md file",
                acceptance="the file carries title, body and tags",
            ),
            clarify.SuggestionItem(
                text="Filter a note by its tag",
                acceptance="the note is listed",
                after=1,
            ),
        ),
    )


def _dependency_text(proposal):
    """The result text of the slice the LAST slice depends on.

    The dependency itself is what matters, never the number written next
    to it: a fix is free to renumber the items (Issue #1935). A slice
    without a dependency is a failed expectation here, not a case to map.
    """
    return proposal.items[proposal.items[-1].after - 1].text


@pytest.mark.parametrize("language_code", LANGUAGES)
@pytest.mark.parametrize(
    "numbers", [(5, 9), (9, 5)], ids=["gaps", "reordered"],
)
def test_a_renumbered_proposal_keeps_each_dependency_on_its_item(
    language_code, numbers,
):
    """Acceptance 1 (Issue #1935): the contract allows removing and
    reordering items with unique numbers, so neither gaps nor a descending
    order may cost the dependency its target. The check is the target's
    text after parsing, rendering and parsing again — the rendered numbers
    are the renderer's (1..N), not the numbers the person typed."""
    def line(key, **fields):
        return language.text(language_code, key, **fields)

    first, second = numbers
    body = _section([
        line("clarify.suggestion.item", number=first,
             result="Users can tag a note"),
        line(
            "clarify.suggestion.acceptance", text="the tag survives a reload",
        ),
        " ".join((
            line("clarify.suggestion.item", number=second,
                 result="Users can export tags"),
            line("clarify.suggestion.after", number=first),
        )),
        line("clarify.suggestion.acceptance", text="the export carries tags"),
    ])
    expected = clarify.Suggestion(kind=clarify.SUGGESTION_SPLIT, items=(
        clarify.SuggestionItem(
            text="Users can tag a note",
            acceptance="the tag survives a reload",
        ),
        clarify.SuggestionItem(
            text="Users can export tags",
            acceptance="the export carries tags",
            after=1,
        ),
    ))

    proposal = clarify.parse_suggestion(body)
    assert proposal == expected
    assert _dependency_text(proposal) == "Users can tag a note"

    reparsed = clarify.parse_suggestion(
        clarify.render_suggestion(proposal, language_code),
    )
    assert reparsed == expected
    assert _dependency_text(reparsed) == "Users can tag a note"


@pytest.mark.parametrize("name, body, expected_line", [
    (
        "a dependency on an item written later across a gap",
        _section([
            "5. Users can tag a note (after 9)",
            "   Acceptance: filtering by the tag finds the note",
            "9. Users can export a note",
            "   Acceptance: a .md file downloads",
        ]),
        2,
    ),
    (
        "duplicate numbers across a gap",
        _section([
            "5. Users can tag a note",
            "   Acceptance: filtering by the tag finds the note",
            "5. Users can export a note",
            "   Acceptance: a .md file downloads",
        ]),
        4,
    ),
    (
        "a dependency on a missing item across a gap",
        _section([
            "5. Users can tag a note",
            "   Acceptance: filtering by the tag finds the note",
            "9. Users can export a note (after 7)",
            "   Acceptance: a .md file downloads",
        ]),
        4,
    ),
], ids=["later target", "duplicate numbers", "missing target"])
def test_a_numbering_gap_never_weakens_the_rejection(
    name, body, expected_line,
):
    """Acceptance 2 (Issue #1935): resolving the written number must not
    make a gap or a descending order accept a duplicate, a missing target
    or a later one; the first invalid source line is reported."""
    assert clarify.parse_suggestion(body) == expected_line, name


# The invalid examples the contract doc documents, with the line number the
# parser reports for each (Issue #1926 acceptance 3).
INVALID_SECTION_EXAMPLES = (
    (
        "missing end marker",
        "\n".join([
            "<!-- orbi:suggestion:v1 kind=split -->",
            "1. Users can tag a note",
            "   Acceptance: filtering by the tag finds the note",
        ]),
        1,
    ),
    (
        "empty section",
        "\n".join([
            "<!-- orbi:suggestion:v1 kind=criteria -->",
            "<!-- /orbi/suggestion -->",
        ]),
        2,
    ),
    (
        "item without acceptance",
        _section([
            "1. Users can tag a note",
            "   Acceptance: filtering by the tag finds the note",
            "2. Users can export a note",
        ]),
        4,
    ),
    (
        "duplicate item numbers",
        _section([
            "1. Users can tag a note",
            "   Acceptance: filtering by the tag finds the note",
            "1. Users can export a note",
            "   Acceptance: a .md file downloads",
        ]),
        4,
    ),
    (
        "after itself",
        _section([
            "1. Users can tag a note",
            "   Acceptance: filtering by the tag finds the note",
            "2. Users can export a note (after 2)",
            "   Acceptance: a .md file downloads",
        ]),
        4,
    ),
    (
        "after a later item",
        _section([
            "1. Users can tag a note (after 2)",
            "   Acceptance: filtering by the tag finds the note",
            "2. Users can export a note",
            "   Acceptance: a .md file downloads",
        ]),
        2,
    ),
    (
        "after a missing item",
        _section([
            "1. Users can tag a note",
            "   Acceptance: filtering by the tag finds the note",
            "2. Users can export a note (after 7)",
            "   Acceptance: a .md file downloads",
        ]),
        4,
    ),
    (
        "item line without a number",
        _section([
            "1. Users can tag a note",
            "   Acceptance: filtering by the tag finds the note",
            "Users can export a note",
            "   Acceptance: a .md file downloads",
        ]),
        4,
    ),
    (
        "acceptance line without its prefix",
        _section([
            "1. Users can tag a note",
            "   Receipt: filtering by the tag finds the note",
        ]),
        2,
    ),
    (
        "unknown kind",
        _section(["- Users can tag a note"], kind="plan"),
        1,
    ),
    (
        "criteria item is not a condition",
        _section(["1. Users can tag a note"], kind="criteria"),
        2,
    ),
    (
        "second start marker",
        "\n".join([
            "<!-- orbi:suggestion:v1 kind=criteria -->",
            "- The tag survives a reload",
            "<!-- orbi:suggestion:v1 kind=criteria -->",
            "<!-- /orbi/suggestion -->",
        ]),
        3,
    ),
)


@pytest.mark.parametrize(
    "name, body, expected_line",
    INVALID_SECTION_EXAMPLES,
    ids=[example[0] for example in INVALID_SECTION_EXAMPLES],
)
def test_the_parser_reports_the_first_invalid_line(name, body, expected_line):
    """Acceptance 3: every invalid example in the contract doc returns its
    line number."""
    assert clarify.parse_suggestion(body) == expected_line, name


def test_blank_lines_inside_a_section_are_ignored():
    body = _section([
        "",
        "1. Users can tag a note",
        "",
        "   Acceptance: after adding a tag, filtering by it finds the note; "
        "the tag survives a reload",
        "",
        "2. Users can export a note as Markdown (after 1)",
        "",
        "   Acceptance: Export downloads a .md file with title, body and tags",
        "",
    ])
    assert clarify.parse_suggestion(body) == SPLIT_PROPOSAL


def test_a_malformed_start_marker_is_invalid_at_its_own_line():
    assert clarify.parse_suggestion("<!-- orbi:suggestion:v1 -->") == 1
    assert clarify.parse_suggestion(
        "<!-- orbi:suggestion:v1 kind=split\n1. A"
    ) == 1


def test_invalid_line_numbers_count_the_whole_comment_body():
    """The convention the contract documents: 1-based over the body the
    parser receives, markers and prose included."""
    body = "\n".join([
        f"<!-- orbi:run={RUN_ID} -->",
        clarify.stop_marker(ISSUE),
        "**Orbi: this ticket is not ready to deliver.**",
        "",
        "<!-- orbi:suggestion:v1 kind=split -->",
        "1. Users can tag a note",
        "   Acceptance: filtering by the tag finds the note",
        "2. Users can export a note",
        "<!-- /orbi/suggestion -->",
    ])
    assert clarify.parse_suggestion(body) == 8


def test_a_body_without_a_start_marker_carries_no_proposal():
    """A missing start marker is not an error: the comment simply has no
    proposal (the same answer as a stop from before this contract)."""
    assert clarify.parse_suggestion("just prose") is None
    assert clarify.parse_suggestion("") is None
    assert clarify.parse_suggestion(None) is None
    assert clarify.parse_suggestion(
        "<!-- /orbi/suggestion -->"
    ) is None


# --- the authoritative stop comment ---------------------------------------

def _stop_body(extra="", run_id="deadbeef"):
    return "\n".join([
        f"<!-- orbi:run={run_id} -->",
        clarify.stop_marker(ISSUE),
        extra,
    ])


def test_the_newest_trusted_stop_is_authoritative_even_without_proposal(
    monkeypatch,
):
    """Acceptance: the newest trusted stop wins, and an older stop's
    proposal is never reused."""
    older = stop_comment_entry(
        _stop_body(clarify.render_suggestion(SPLIT_PROPOSAL, "en")),
    )
    newer = stop_comment_entry(_stop_body("no proposal here"))
    stub_stop_history(monkeypatch, [older, newer])
    stub_runner_login(monkeypatch)
    assert clarify.authoritative_stop(ISSUE, REPO) == newer
    assert clarify.stop_suggestion(ISSUE, REPO) is None


def test_the_authoritative_stop_carries_the_proposal(monkeypatch):
    older = stop_comment_entry(_stop_body("no proposal here"))
    newer = stop_comment_entry(
        _stop_body(clarify.render_suggestion(SPLIT_PROPOSAL, "en")),
    )
    stub_stop_history(monkeypatch, [older, newer])
    stub_runner_login(monkeypatch)
    assert clarify.stop_suggestion(ISSUE, REPO) == SPLIT_PROPOSAL


@pytest.mark.parametrize("login", ["app/orbi-bot", "orbi-bot[bot]"])
def test_both_runner_login_spellings_author_an_authoritative_stop(
    monkeypatch, login,
):
    """The stop marker is accepted from either spelling of our account.

    The credential reads as orbi-bot[bot]; the issue view reports the same
    account as app/orbi-bot (Issue #2408). Both must locate the stop.
    """
    comment = stop_comment_entry(_stop_body(), login=login)
    stub_runner_login(monkeypatch)
    assert clarify.authoritative_stop(
        ISSUE, REPO, comments=[comment],
    ) == comment


def test_an_untrusted_newer_stop_is_never_authoritative(monkeypatch, caplog):
    """The same trust rule as the stop marker: a marker on somebody else's
    comment is not stop state."""
    trusted = stop_comment_entry(
        _stop_body(clarify.render_suggestion(CRITERIA_PROPOSAL, "zh")),
    )
    forged = stop_comment_entry(
        _stop_body(clarify.render_suggestion(SPLIT_PROPOSAL, "en")),
        login="mallory",
    )
    stub_stop_history(monkeypatch, [trusted, forged])
    stub_runner_login(monkeypatch)
    caplog.set_level("INFO")
    assert clarify.stop_suggestion(ISSUE, REPO) == CRITERIA_PROPOSAL
    assert "clarify_stop_untrusted" in caplog.text


def test_a_ticket_without_a_stop_has_no_authoritative_comment(monkeypatch):
    stub_stop_history(monkeypatch, [])
    stub_runner_login(monkeypatch)
    assert clarify.authoritative_stop(ISSUE, REPO) is None
    assert clarify.stop_suggestion(ISSUE, REPO) is None


def test_an_unreadable_history_has_no_authoritative_comment(
    monkeypatch, caplog,
):
    FakeGate(monkeypatch, history_error=RuntimeError("gh down"))
    caplog.set_level("INFO")
    assert clarify.authoritative_stop(ISSUE, REPO) is None
    assert "clarify_check_skipped" in caplog.text


# --- Issue #2207: the gate applies a usable split proposal itself ----------

# The ticket the gate is claimed on: a thin one whose proposal is a split.
SPLIT_PARENT_BODY = "## Outcome\nUsers keep notes.\n"


def _github(monkeypatch):
    """The in-memory GitHub of one gate test, with the parent ticket."""
    gh = FakeGh(REPO)
    gh.add_issue(
        SPLIT_PARENT, title="Note app", body=SPLIT_PARENT_BODY,
        labels=(delivery_labels.READY_LABEL,),
    )
    install_github(monkeypatch, gh)
    return gh


def _claim_payload(gh, number: int = SPLIT_PARENT) -> dict:
    """The ticket as the claim scan hands it to the gate."""
    issue = gh.issues[number]
    return {
        "number": number, "title": issue["title"], "body": issue["body"],
        "labels": [{"name": name} for name in issue["labels"]],
        "author": dict(issue["author"]),
    }


def _children(gh, parent: int = SPLIT_PARENT) -> list[dict]:
    """Every Issue attached as a native sub-issue of `parent`."""
    return [
        issue for number, issue in sorted(gh.issues.items())
        if number != parent and issue["parent"] == parent
    ]


def _comment_bodies(gh, number: int = SPLIT_PARENT) -> list[str]:
    return [comment["body"] for comment in gh.issues[number]["comments"]]


def _verdict(answer: dict):
    return clarify.parse_verdict(answer)


def test_the_stop_ends_on_needs_detail_alone(monkeypatch):
    """Issue #2395 acceptance 1: a thin-ticket stop clears the claim label
    and every stale stage in ONE write, ending on ai-needs-detail."""
    gh = _github(monkeypatch)
    gh.issues[SPLIT_PARENT]["labels"] = [
        delivery_labels.READY_LABEL,
        delivery_labels.IN_PROGRESS_LABEL,
        delivery_labels.PR_OPENED_LABEL,
    ]
    stub_judgment(monkeypatch, clarify.ClarifyVerdict(
        passed=False, missing=("observable_result",),
    ))

    assert clarify.enforce(
        _claim_payload(gh), config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is False

    assert gh.issues[SPLIT_PARENT]["labels"] == [
        delivery_labels.NEEDS_DETAIL_LABEL,
    ]
    writes = [
        command for command in gh.commands
        if command[0:4] == ["gh", "api", "--method", "PUT"]
        and command[4].endswith(f"/issues/{SPLIT_PARENT}/labels")
    ]
    assert len(writes) == 1


def test_a_usable_split_proposal_creates_and_queues_its_children(
    monkeypatch, caplog,
):
    """Acceptance: split applied — children linked and queued, parent Epic.

    One claim: the gate judges, applies the proposal, and delivers nothing.
    The children are real Issues (dispatch label, native sub-issue and the
    `after` dependency), the parent is an Epic without its claim label, and
    ONE comment lists the children.
    """
    gh = _github(monkeypatch)
    stub_judgment(monkeypatch, _verdict(SPLIT_ANSWER))
    caplog.set_level("INFO")

    assert clarify.enforce(
        _claim_payload(gh), config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is False

    children = _children(gh)
    assert [child["title"] for child in children] == [
        "Users can tag a note", "Users can export a note as Markdown",
    ]
    # Queued: every child carries the dispatch label the claim scan reads.
    for child in children:
        assert delivery_labels.READY_LABEL in child["labels"]
        assert split_apply.parse_child_body(child["body"]) is not None
    # Linked: the native sub-issue relation and the (after 1) dependency.
    assert [node["number"] for node in children[1]["blocked_by"]] == [
        children[0]["number"],
    ]
    parent = gh.issues[SPLIT_PARENT]
    assert delivery_labels.EPIC_LABEL in parent["labels"]
    assert delivery_labels.READY_LABEL not in parent["labels"]
    assert delivery_labels.NEEDS_DETAIL_LABEL not in parent["labels"]
    # ONE comment, listing the children (the receipt the command also posts).
    bodies = _comment_bodies(gh)
    assert len(bodies) == 1
    assert bodies[0].startswith(f"<!-- orbi:run={RUN_ID} -->")
    assert f"run_id={RUN_ID}" in bodies[0]
    for child in children:
        assert f"#{child['number']} {child['title']}" in bodies[0]
    assert "clarify_split_applied" in caplog.text
    # Not delivered: the next fresh claim never picks the parent again.
    picked = claim.pick_ready_issue(REPO)
    assert picked is not None
    assert picked["number"] != SPLIT_PARENT


def test_the_split_parent_ends_on_epic_alone(monkeypatch):
    """Issue #2395 acceptance 1: a split parent leaves every stale stage
    and takes ai-epic in ONE whole-set write."""
    gh = _github(monkeypatch)
    gh.issues[SPLIT_PARENT]["labels"] = [
        delivery_labels.READY_LABEL, delivery_labels.IN_PROGRESS_LABEL,
    ]
    stub_judgment(monkeypatch, _verdict(SPLIT_ANSWER))

    assert clarify.enforce(
        _claim_payload(gh), config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is False

    assert gh.issues[SPLIT_PARENT]["labels"] == [delivery_labels.EPIC_LABEL]
    writes = [
        command for command in gh.commands
        if command[0:4] == ["gh", "api", "--method", "PUT"]
        and command[4].endswith(f"/issues/{SPLIT_PARENT}/labels")
    ]
    assert len(writes) == 1


def test_an_interrupted_split_apply_is_finished_without_a_duplicate(
    monkeypatch, caplog,
):
    """Acceptance: interrupted after the first child — no duplicate on re-run.

    The tick dies inside the apply (no rollback), so the claim label is still
    on the ticket and the next claim judges it again; the child it already
    created is ADOPTED by its marker and only the missing one is opened.
    """
    gh = _github(monkeypatch)
    verdict = _verdict(SPLIT_ANSWER)
    stub_judgment(monkeypatch, verdict)
    creates: list = []

    def second_child(command):
        if _child_create(command):
            creates.append(command)
            return len(creates) == 2
        return False

    interrupt_github(monkeypatch, gh, second_child)
    with pytest.raises(KeyboardInterrupt):
        clarify.enforce(
            _claim_payload(gh), config_domain.RunnerConfig(), REPO, RUN_ID,
        )
    assert len(creates) == 2
    # Exactly one child exists, and the claim label was never released.
    assert len(_children(gh)) == 1
    assert delivery_labels.READY_LABEL in gh.issues[SPLIT_PARENT]["labels"]

    # The next claim re-judges and finishes the same split.
    install_github(monkeypatch, gh)
    caplog.set_level("INFO")
    assert clarify.enforce(
        _claim_payload(gh), config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is False
    children = _children(gh)
    assert len(children) == 2
    markers = [
        split_apply.parse_child_body(child["body"]).item
        for child in children
    ]
    assert markers == [1, 2]
    assert delivery_labels.EPIC_LABEL in gh.issues[SPLIT_PARENT]["labels"]
    assert "clarify_split_applied" in caplog.text


def _child_create(command) -> bool:
    """A `gh issue create`: the step that opens one child ticket."""
    return {"gh", "issue", "create"} <= set(command)


def _second_child(command) -> bool:
    return _child_create(command)


def _epic_label_write(command) -> bool:
    """The parent's `ai-epic` label write, after every child exists."""
    return (
        command[0:4] == ["gh", "api", "--method", "PUT"]
        and f"labels[]={delivery_labels.EPIC_LABEL}" in command
    )


@pytest.mark.parametrize("refused", [_second_child, _epic_label_write])
def test_a_failed_split_apply_falls_back_to_the_stop(
    monkeypatch, caplog, refused,
):
    """Acceptance: a GitHub write failure stops the ticket, never delivers it.

    The half-applied split is left on GitHub for `/orbi split` to finish
    (its steps are idempotent); the ticket itself ends exactly as today's
    stop: ONE comment carrying the proposal, `ai-needs-detail` on, the claim
    label off — and the tick delivers nothing.
    """
    gh = _github(monkeypatch)
    stub_judgment(monkeypatch, _verdict(SPLIT_ANSWER))
    fail_github(monkeypatch, gh, refused)
    caplog.set_level("INFO")

    assert clarify.enforce(
        _claim_payload(gh), config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is False

    parent = gh.issues[SPLIT_PARENT]
    assert delivery_labels.NEEDS_DETAIL_LABEL in parent["labels"]
    assert delivery_labels.READY_LABEL not in parent["labels"]
    assert delivery_labels.EPIC_LABEL not in parent["labels"]
    bodies = _comment_bodies(gh)
    assert len(bodies) == 1
    body = bodies[0]
    assert f"<!-- orbi:run={RUN_ID} -->" in body
    for piece in ("single_outcome",):
        assert clarify.missing_text(piece, language_code="en") in body
    # The stop comment still carries the proposal, so /orbi split can finish.
    assert clarify.parse_suggestion(body) == SPLIT_PROPOSAL
    assert "clarify_split_failed" in caplog.text
    # Nothing else takes this ticket's place in the claim queue.
    picked = claim.pick_ready_issue(REPO)
    assert picked is None or picked["number"] != SPLIT_PARENT


# --- Issue #2206: a usable criteria proposal is applied at the claim ------
#
# The person already authorized the work by adding the claim label, so a gate
# that can write the missing acceptance conditions from the ticket's own text
# writes them and lets the SAME claim deliver; only a ticket the gate can make
# no usable proposal for still stops. The append is the one `/orbi amend`
# performs (same heading, same hidden marker), so a person who prefers the
# command keeps it and an already-amended ticket is never amended twice.

def _appended_body(body: str = ISSUE["body"], language_code: str = "en") -> str:
    """The ticket body the gate writes when it applies the proposal."""
    return acceptance_section.appended_body(
        body,
        acceptance_section.render_acceptance(
            tuple(item.text for item in CRITERIA_PROPOSAL.items),
            language_code,
        ),
    )


def _criteria_config(language_code: str = "en"):
    return dataclasses.replace(
        config_domain.RunnerConfig(), message_language=language_code,
    )


@pytest.mark.parametrize("language_code", LANGUAGES)
def test_a_criteria_proposal_is_appended_and_the_claim_proceeds(
    monkeypatch, caplog, language_code,
):
    """Acceptance 1 (Issue #2206), at the gate: the body gains the section
    under the language's acceptance heading, no `ai-needs-detail` is added,
    and `enforce` lets the same claim deliver."""
    issue = dict(ISSUE)
    gate = FakeGate(
        monkeypatch, history=[],
        verdict=_failing(("acceptance_condition",), CRITERIA_PROPOSAL),
    )
    caplog.set_level("INFO")

    proceed = clarify.enforce(
        issue, _criteria_config(language_code), REPO, RUN_ID,
    )

    assert proceed is True
    # The appended section is exactly what `/orbi amend` writes (heading,
    # conditions and the idempotency marker), so both paths agree.
    assert gate.bodies == [(
        ISSUE["number"], REPO, _appended_body(language_code=language_code),
    )]
    # The body the delivery session reads carries the new conditions.
    assert issue["body"] == _appended_body(language_code=language_code)
    heading = acceptance_section.acceptance_heading(language_code)
    assert heading in issue["body"]
    # No stop: no label swap, one comment listing what was added.
    assert gate.edits == []
    assert gate.notified == []
    assert len(gate.comments) == 1
    body = gate.comments[0][2]
    for item in CRITERIA_PROPOSAL.items:
        assert f"- {item.text}" in body
    assert language.text(
        language_code, "clarify.criteria_appended", heading=heading,
    ) in body
    assert "clarify_criteria_appended" in caplog.text
    assert "clarify_needs_detail" not in caplog.text


@pytest.mark.parametrize("verdict", [
    # No proposal at all.
    _failing(("acceptance_condition",)),
    # A split plan answers `single_outcome`, never an acceptance-only
    # failure (Issue #1978).
    _failing(("acceptance_condition",), SPLIT_PROPOSAL),
    # A criteria draft that does not answer THIS verdict: the gate renders
    # nothing for it, so it appends nothing either.
    _failing(("acceptance_condition", "single_outcome"), CRITERIA_PROPOSAL),
], ids=["no-proposal", "split-plan", "criteria-for-another-verdict"])
def test_no_usable_criteria_proposal_keeps_todays_stop(monkeypatch, caplog,
                                                       verdict):
    """Acceptance 2 (Issue #2206): without a usable proposal the stop is
    unchanged — one comment with the repair block, the label swap, no body
    write."""
    issue = dict(ISSUE)
    gate = FakeGate(monkeypatch, history=[], verdict=verdict)
    caplog.set_level("INFO")

    proceed = clarify.enforce(
        issue, config_domain.RunnerConfig(), REPO, RUN_ID,
    )

    assert proceed is False
    assert gate.bodies == []
    assert issue["body"] == ISSUE["body"]
    assert len(gate.comments) == 1
    body = gate.comments[0][2]
    assert clarify.missing_text(
        "acceptance_condition", language_code="en",
    ) in body
    assert language.text(
        "en", "clarify.repair", ready_label=delivery_labels.READY_LABEL,
    ) in body
    assert gate.edits == [(
        ISSUE["number"], REPO,
        delivery_labels.NEEDS_DETAIL_LABEL, delivery_labels.READY_LABEL,
    )]
    assert "clarify_needs_detail" in caplog.text


def test_an_already_amended_ticket_that_fails_again_stops(monkeypatch, caplog):
    """Acceptance 3 (Issue #2206): the body already carries the appended
    section, so the gate adds no second one — the ticket stops with
    `ai-needs-detail` like any other failing verdict."""
    issue = dict(ISSUE, body=_appended_body())
    gate = FakeGate(
        monkeypatch, history=[],
        verdict=_failing(("acceptance_condition",), CRITERIA_PROPOSAL),
    )
    caplog.set_level("INFO")

    proceed = clarify.enforce(
        issue, config_domain.RunnerConfig(), REPO, RUN_ID,
    )

    assert proceed is False
    assert gate.bodies == []
    assert issue["body"] == _appended_body()
    assert len(gate.comments) == 1
    # The stop comment still offers the proposal, so `/orbi amend` can add
    # it by hand.
    assert clarify.SUGGESTION_START_PREFIX in gate.comments[0][2]
    assert gate.edits == [(
        ISSUE["number"], REPO,
        delivery_labels.NEEDS_DETAIL_LABEL, delivery_labels.READY_LABEL,
    )]
    assert "clarify_needs_detail" in caplog.text
    assert "clarify_criteria_appended" not in caplog.text


def test_a_failed_criteria_append_falls_back_to_the_stop(monkeypatch, caplog):
    """The apply is one step: when its body write fails, nothing was added,
    so the ticket ends with today's stop comment (proposal included) and
    `ai-needs-detail` — `/orbi amend` can finish it."""
    gate = FakeGate(
        monkeypatch, history=[],
        verdict=_failing(("acceptance_condition",), CRITERIA_PROPOSAL),
        body_error=RuntimeError("gh write failed"),
    )
    caplog.set_level("INFO")

    proceed = clarify.enforce(
        dict(ISSUE), config_domain.RunnerConfig(), REPO, RUN_ID,
    )

    assert proceed is False
    assert gate.bodies == []
    assert len(gate.comments) == 1
    assert clarify.SUGGESTION_START_PREFIX in gate.comments[0][2]
    assert gate.edits == [(
        ISSUE["number"], REPO,
        delivery_labels.NEEDS_DETAIL_LABEL, delivery_labels.READY_LABEL,
    )]
    assert "clarify_criteria_apply_failed" in caplog.text
    assert "step=append" in caplog.text
    assert "clarify_needs_detail" in caplog.text


def test_a_failed_applied_comment_falls_back_to_the_stop(monkeypatch, caplog):
    """The body landed but its comment did not: the ticket still stops, and
    the next claim of the appended body needs no second judgment or section
    (the marker is on it)."""
    issue = dict(ISSUE)
    gate = FakeGate(
        monkeypatch, history=[],
        verdict=_failing(("acceptance_condition",), CRITERIA_PROPOSAL),
        comment_errors=1,
    )
    caplog.set_level("INFO")

    proceed = clarify.enforce(
        issue, config_domain.RunnerConfig(), REPO, RUN_ID,
    )

    assert proceed is False
    # The section is on the ticket; only the listing comment failed.
    assert issue["body"] == _appended_body()
    assert gate.bodies == [(ISSUE["number"], REPO, _appended_body())]
    assert len(gate.comments) == 1
    # The stop records the text the ticket NOW carries, so the next claim of
    # this body is the unchanged, already-stopped one: no second judgment
    # and no second section.
    assert clarify.stop_marker(issue) in gate.comments[0][2]
    assert gate.edits == [(
        ISSUE["number"], REPO,
        delivery_labels.NEEDS_DETAIL_LABEL, delivery_labels.READY_LABEL,
    )]
    assert "step=comment" in caplog.text
    assert "clarify_needs_detail" in caplog.text


def test_a_ticket_without_a_body_receives_the_section_alone(monkeypatch):
    """An Issue body the claim payload cannot read (empty) is no reason to
    skip the append: the section lands on its own, as `/orbi amend` does."""
    issue = dict(ISSUE, body=None)
    gate = FakeGate(
        monkeypatch, history=[],
        verdict=_failing(("acceptance_condition",), CRITERIA_PROPOSAL),
    )

    assert clarify.enforce(
        issue, config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is True
    assert gate.bodies == [(
        ISSUE["number"], REPO,
        acceptance_section.render_acceptance(
            tuple(item.text for item in CRITERIA_PROPOSAL.items), "en",
        ),
    )]


def test_the_real_runner_appends_the_criteria_and_delivers(
    clone, tmp_path, monkeypatch, caplog,
):
    """Acceptance 1 at the user's entry point: the claim that judged the
    ticket thin writes the conditions onto the ticket, adds no
    `ai-needs-detail`, and delivers in the same tick (worktree, PR)."""
    fix_run_id(monkeypatch, RUN_ID)
    install_fake_pi(
        monkeypatch, tmp_path, fake_pi_with_verdict(CRITERIA_ANSWER),
    )
    comments: list[str] = []
    labels = {ISSUE_NUMBER: [delivery_labels.READY_LABEL]}
    bodies: dict[int, str] = {}
    install_fake_gh(monkeypatch, comments, labels, bodies=bodies)
    caplog.set_level("INFO")

    result = runner.process_issue(
        dict(THIN_ISSUE), gate_config(clone, tmp_path), REPO,
    )

    assert result.url == PR_URL
    assert worktree_for(clone, RUN_ID).is_dir()
    # The ticket body gained the section, exactly as record the amend path
    # writes it.
    assert bodies == {
        ISSUE_NUMBER: _appended_body(THIN_ISSUE["body"]),
    }
    assert acceptance_section.acceptance_heading("en") in bodies[ISSUE_NUMBER]
    # No stop: the label went to delivery, never to `ai-needs-detail`.
    assert delivery_labels.NEEDS_DETAIL_LABEL not in labels[ISSUE_NUMBER]
    assert delivery_labels.PR_OPENED_LABEL in labels[ISSUE_NUMBER]
    assert all("not ready to deliver" not in body for body in comments)
    # ONE comment lists what was added.
    appended = [
        body for body in comments
        if language.text("en", "criteria.receipt_title") in body
    ]
    assert len(appended) == 1
    for condition in CRITERIA_ANSWER["suggestion"]["items"]:
        assert f"- {condition}" in appended[0]
    assert language.text(
        "en", "clarify.criteria_appended", heading="## Acceptance",
    ) in appended[0]


def _stop_comment_write(command) -> bool:
    """The stop comment the fallback path posts."""
    return {"gh", "issue", "comment"} <= set(command)


def test_a_half_split_ticket_is_never_delivered_when_the_stop_fails(
    monkeypatch, caplog,
):
    """Acceptance: no half-split parent is delivered, whatever else fails.

    The apply dies on a write AND the fallback stop cannot be written: the
    fail-open bypass every other write failure gets would deliver a ticket
    whose children already exist, so this claim must still deliver nothing.
    The claim label stays for the next tick, which adopts the children and
    finishes the split.
    """
    gh = _github(monkeypatch)
    stub_judgment(monkeypatch, _verdict(SPLIT_ANSWER))
    fail_github(
        monkeypatch, gh,
        lambda command: _child_create(command) or _stop_comment_write(command),
    )
    caplog.set_level("INFO")

    assert clarify.enforce(
        _claim_payload(gh), config_domain.RunnerConfig(), REPO, RUN_ID,
    ) is False

    parent = gh.issues[SPLIT_PARENT]
    # Neither the stop nor the Epic was written: the next claim owns it.
    assert delivery_labels.READY_LABEL in parent["labels"]
    assert delivery_labels.NEEDS_DETAIL_LABEL not in parent["labels"]
    assert delivery_labels.EPIC_LABEL not in parent["labels"]
    assert _children(gh) == []
    assert "clarify_split_failed" in caplog.text
    assert "clarify_check_skipped" in caplog.text
