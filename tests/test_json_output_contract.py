"""The shared --json output contract (Issue #2701).

Every command offering --json prints one indented JSON document with an
integer version, reports a handled failure as one <command>_failed line
on stderr with empty stdout, and describes --json with the same sentence
apart from its named command-specific effect.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from orbi import json_output
from orbi.cli_parser import build_parser

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMANDS = ("setup", "suggest", "insights", "status", "explain")


def _assert_document(proc: subprocess.CompletedProcess) -> dict:
    assert proc.returncode == 0, proc.stderr
    document = json.loads(proc.stdout)
    assert isinstance(document, dict)
    assert type(document.get("version")) is int, document
    assert proc.stdout == json.dumps(
        document, indent=2, ensure_ascii=False,
    ) + "\n"
    return document


def _assert_failed(proc: subprocess.CompletedProcess, command: str) -> str:
    assert proc.returncode != 0
    assert proc.stdout == ""
    lines = [
        line for line in proc.stderr.splitlines()
        if line.startswith(f"{command}_failed")
    ]
    assert len(lines) == 1, proc.stderr
    assert "reason=" in lines[0]
    return lines[0]


# --- the shared entry point itself ----------------------------------------


def test_render_document_is_one_indented_object_with_integer_version():
    rendered = json_output.render_document(
        3, {"repo": "o/r", "why": "中文"},
    )
    assert rendered == (
        '{\n  "version": 3,\n  "repo": "o/r",\n'
        '  "why": "中文"\n}'
    )
    document = json.loads(rendered)
    assert document["version"] == 3
    assert "中文" in rendered
    preserved = json_output.render_document(
        5, {"setup": "ok", "version": 9, "base_branch": "main"},
    )
    assert preserved == (
        '{\n  "setup": "ok",\n  "version": 5,\n'
        '  "base_branch": "main"\n}'
    )


@pytest.mark.parametrize("version", [True, "1", None])
def test_render_document_rejects_a_non_integer_version(version):
    with pytest.raises(TypeError, match="integer"):
        json_output.render_document(version, {})


def test_print_document_writes_to_stdout_or_a_given_stream(capsys):
    json_output.print_document(1, {"a": 1})
    assert capsys.readouterr().out == '{\n  "version": 1,\n  "a": 1\n}\n'
    stream = io.StringIO()
    json_output.print_document(2, {"b": 2}, stream=stream)
    assert stream.getvalue() == '{\n  "version": 2,\n  "b": 2\n}\n'


def test_fail_prints_one_structured_line_with_fields(capsys):
    assert json_output.fail(
        "explain", "line one\nline two",
        fields={"repo": "acme/shop", "issue": 47},
    ) == 1
    assert capsys.readouterr().err == (
        "explain_failed repo=acme/shop issue=47 "
        "reason=line one line two\n"
    )
    assert json_output.fail("setup", "boom") == 1
    assert capsys.readouterr().err == "setup_failed reason=boom\n"


def test_json_help_sentence_is_shared_and_names_only_the_effect():
    parser = build_parser("description")
    choices = parser._subparsers._group_actions[0].choices
    helps = {}
    for command in COMMANDS:
        action = next(
            item for item in choices[command]._actions
            if item.option_strings == ["--json"]
        )
        helps[command] = action.help
    base = json_output.JSON_HELP
    assert helps == {
        "setup": f"{base} (no suggestion prompt)",
        "suggest": f"{base} (writes nothing)",
        "insights": base,
        "status": base,
        "explain": base,
    }


# --- subprocess success and failure paths for all five commands -----------

# The child driver uses the suite's existing fakes in a fresh interpreter
# and calls the real CLI entry point, so stdout/stderr/exit code are the
# process's own.
_CHILD_DRIVER = r'''
import os
import shutil
import sys
from pathlib import Path

from seam import seam
import orbi.cli as cli


class _MonkeyPatch:
    def setattr(self, target, name, value):
        setattr(target, name, value)

    def setenv(self, name, value):
        os.environ[name] = value

    def delenv(self, name, raising=True):
        os.environ.pop(name, None)


command, mode, root_arg = sys.argv[1:4]
root = Path(root_arg)
mp = _MonkeyPatch()

if command == "setup":
    from test_pilot_setup import (
        fake_run_factory, make_config, make_run_state,
    )
    import orbi.pilot_setup as pilot_setup
    import orbi.scheduler as scheduler
    from orbi import setup_checks

    # The setup fixture world is systemd-shaped (test_pilot_setup pins
    # the same seam in tests/conftest.py), so a macOS host must dispatch
    # to the systemd fixtures here instead of its own launchd session.
    real_detect = scheduler.detect
    mp.setattr(
        scheduler, "detect", lambda system=None: real_detect("Linux"),
    )
    repo, installed, state = make_run_state(root)
    prompts = root / "prompts"
    prompts.mkdir(exist_ok=True)
    (prompts / "prompt.md").write_text("prompt", encoding="utf-8")
    (prompts / "prompt_review.md").write_text("prompt", encoding="utf-8")
    fake_run, _ = fake_run_factory(state)
    mp.setattr(seam, "run_command", fake_run)
    mp.setattr(setup_checks.shutil, "which", lambda name: f"/usr/bin/{name}")
    config = make_config(root, repo)
    if mode == "fail":
        def fail(*args, **kwargs):
            raise pilot_setup.SetupError("fake setup failure")
        mp.setattr(pilot_setup, "run_setup", fail)
    argv = [
        "setup", "--json", "--config", str(config),
        "--installed-dir", str(installed),
    ]
elif command == "suggest":
    import test_suggest as ts

    world = ts._world(root, mp)
    world.gh.add_issue(5, title="Existing", body="body", labels=())
    answer = (
        ts._answer_json(ts.EXISTING) if mode == "success" else "not json"
    )
    mp.setattr(ts.seam, "stream_pi", ts.PiStub(answer))
    argv = ["suggest", "--json", "--config", str(world.config_path)]
elif command == "insights":
    import test_insights as ti
    from tests.fakes.insights import REPO, freeze_clock, remote_path

    repo, _fake, _config = ti.install_fixture(mp, root)
    freeze_clock(mp, ti.NOW)
    prompts = root / "prompts"
    prompts.mkdir(exist_ok=True)
    for name in ("prompt.md", "prompt_review.md"):
        (prompts / name).write_text("prompt", encoding="utf-8")
    config = root / "orbi.toml"
    config.write_text(
        f'source_repos = ["{REPO}"]\n'
        f'repo_dir = "{repo}"\n'
        f'deploy_home = "{root}"\n',
        encoding="utf-8",
    )
    if mode == "fail":
        shutil.rmtree(remote_path(repo))
    argv = [
        "insights", "--json", "--dry-run", "--repo", REPO,
        "--config", str(config),
    ]
else:
    raise SystemExit(f"unsupported child command: {command}")

sys.exit(cli.main(argv))
'''


def _run_child(command: str, mode: str, tmp_path: Path):
    env = os.environ.copy()
    pytest_site = Path(pytest.__file__).resolve().parent.parent
    env["PYTHONPATH"] = os.pathsep.join(
        str(path)
        for path in (
            REPO_ROOT / "src", REPO_ROOT, REPO_ROOT / "tests", pytest_site,
        )
    )
    env["COLUMNS"] = "80"
    env.pop("ORBI_CONFIG", None)
    return subprocess.run(
        [sys.executable, "-c", _CHILD_DRIVER, command, mode, str(tmp_path)],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=60,
    )


def test_setup_json_success_and_failure_through_the_shared_entry_point(
    tmp_path,
):
    success = _run_child("setup", "success", tmp_path / "ok")
    document = _assert_document(success)
    assert document["setup"] == "ok"
    assert document["version"] == 5

    failed = _run_child("setup", "fail", tmp_path / "fail")
    assert _assert_failed(failed, "setup").startswith(
        "setup_failed reason=fake setup failure",
    )


def test_suggest_json_success_and_failure_through_the_shared_entry_point(
    tmp_path,
):
    success = _run_child("suggest", "success", tmp_path / "ok")
    document = _assert_document(success)
    assert document["version"] == 1
    assert set(document) == {
        "version", "repo", "base_sha", "session_dir", "suggestions",
    }

    failed = _run_child("suggest", "fail", tmp_path / "fail")
    _assert_failed(failed, "suggest")


def test_insights_json_success_and_failure_through_the_shared_entry_point(
    tmp_path,
):
    success = _run_child("insights", "success", tmp_path / "ok")
    document = _assert_document(success)
    assert document["version"] == 1
    assert document["deliveries"]

    failed = _run_child("insights", "fail", tmp_path / "fail")
    _assert_failed(failed, "insights")


def test_status_json_success_and_failure_through_the_shared_entry_point(
    tmp_path,
):
    from test_status_observe import _run_cli_status, _status_world

    _checkout, config, env, state_file, _log = _status_world(
        tmp_path, {"issues": [], "active": []}, capacity=1,
    )
    success = _run_cli_status(config, env, "--json")
    document = _assert_document(success)
    assert document["version"] == 1
    assert set(document) == {"version", "capacity", "slots", "repositories"}

    state_file.write_text(
        json.dumps({"issues": [], "active": [],
                    "fail_contains": "label:ai-ready,ai-in-progress,"}),
        encoding="utf-8",
    )
    failed = _run_cli_status(config, env, "--json")
    assert _assert_failed(failed, "status").startswith(
        "status_failed scope=acme/shop reason=",
    )


def test_explain_json_success_and_failure_through_the_shared_entry_point(
    tmp_path,
):
    from test_explain import _issue_state, _run_explain, _write_config

    config = _write_config(tmp_path)
    success = _run_explain(
        tmp_path,
        _issue_state(47, labels=("ai-ready",)),
        args=("47", "--json"), config=config,
    )
    document = _assert_document(success)
    assert document["version"] == 3
    assert set(document) == {
        "version", "repo", "issue", "claim", "resume", "attempts",
    }

    failed = _run_explain(
        tmp_path,
        _issue_state(47, labels=("ai-ready",)),
        args=("99", "--json"), config=config,
    )
    assert _assert_failed(failed, "explain").startswith(
        "explain_failed repo=acme/shop issue=99 reason=",
    )
