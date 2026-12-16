"""Behavioral tests for `orbi explain <issue>` (Issue #2672).

The answer is the claim's own decision: parity cases run the real
`pick_ready_issue` and the real CLI subprocess (`orbi explain N --json`)
against the same Issue state and assert they agree on `claimable`.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import plistlib
import platform
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import orbi.claim as claim
import orbi.cli as cli
import orbi.delivery_labels as delivery_labels
import orbi.explain as explain
import orbi.pilot_slots as pilot_slots
import orbi.scheduler as scheduler
from orbi.config import RunnerConfig
from seam import seam
from tests.fakes.github import FakeGh

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO = "acme/shop"
ACTIVE = "v2026.1"
OTHER = "v2026.0"


def _gh_script() -> str:
    return f"""#!{sys.executable}
import base64
import json
import os
import sys

state = json.load(open(os.environ["FAKE_GH_STATE"], encoding="utf-8"))
args = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")

def fail(message):
    sys.stderr.write(message + "\\n")
    sys.exit(1)

if args[0] == "issue" and args[1] == "view":
    number = int(args[2])
    issue = state.get("issues", {{}}).get(str(number))
    if issue is None:
        fail(f"gh: Could not resolve to an Issue with the number of {{number}}.")
    fields = args[args.index("--json") + 1].split(",")
    out = {{}}
    for field in fields:
        if field == "labels":
            out[field] = [{{"name": name}} for name in issue.get("labels", [])]
        elif field == "milestone":
            title = issue.get("milestone")
            out[field] = {{"title": title}} if title else None
        elif field == "blockedBy":
            nodes = [
                {{"number": blocker, "state": "OPEN"}}
                for blocker in issue.get("blocked_by", [])
            ]
            out[field] = {{"nodes": nodes, "totalCount": len(nodes)}}
        elif field == "state":
            out[field] = issue.get("state", "open").upper()
        elif field == "url":
            out[field] = issue.get(
                "url", f"https://github.com/{{state['repo']}}/issues/{{number}}"
            )
        elif field == "number":
            out[field] = number
        else:
            out[field] = issue.get(field, "")
    print(json.dumps(out))
    sys.exit(0)

if args[0] == "api":
    path = next(arg for arg in args[1:] if not arg.startswith("--"))
    if "/contents/" in path:
        if state.get("policy_failure"):
            fail("gh: fake policy read failed")
        policy = state.get("policy")
        if policy is None:
            fail("gh: HTTP 404: not found")
        print(json.dumps({{
            "sha": "deadbeef",
            "content": base64.b64encode(policy.encode("utf-8")).decode("ascii"),
        }}))
        sys.exit(0)
    if "/milestones?state=open" in path:
        if state.get("milestone_failure"):
            fail("gh: fake milestone read failed")
        print(json.dumps([state.get("milestones", [])]))
        sys.exit(0)
    fail(f"fake gh: unsupported api path {{path}}")

fail(f"fake gh: unsupported command {{args}}")
"""


def _write_config(tmp_path: Path, *, active: str | None = ACTIVE,
                  repos: tuple[str, ...] = (REPO,)) -> Path:
    checkout = tmp_path / "checkout"
    (checkout / "prompts").mkdir(parents=True)
    for name in ("prompt.md", "prompt_review.md"):
        (checkout / "prompts" / name).write_text("prompt", encoding="utf-8")
    lines = [
        f"source_repos = {json.dumps(list(repos))}",
        f'repo_dir = "{checkout}"',
        f'deploy_home = "{checkout}"',
    ]
    if active is not None:
        lines.append(f'active_milestone = "{active}"')
    config = tmp_path / "orbi.toml"
    config.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return config


def _install_fake_gh(tmp_path: Path) -> tuple[Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "gh"
    if not script.exists():
        script.write_text(_gh_script(), encoding="utf-8")
        script.chmod(0o755)
    state = tmp_path / "gh-state.json"
    log = tmp_path / "gh-log.txt"
    return bin_dir, state, log


def _subprocess_env(bin_dir: Path, state: Path, log: Path,
                    *, unit_dir: Path | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["FAKE_GH_STATE"] = str(state)
    env["FAKE_GH_LOG"] = str(log)
    env.pop("ORBI_CONFIG", None)
    if unit_dir is not None:
        env["ORBI_UNIT_DIR"] = str(unit_dir)
    return env


def _write_installed_unit(unit_dir: Path, config_path: Path) -> None:
    """One installed unit naming `config_path`, in this platform's form.

    The config resolution reads the installed units through the detected
    scheduler (systemd on Linux, launchd on macOS), so the fixture must be
    the shape that scheduler parses: a systemd service's
    `Environment=ORBI_CONFIG=...` line on Linux, a launchd plist's
    `EnvironmentVariables` on macOS.
    """
    if platform.system() == "Darwin":
        (unit_dir / "org.orbi.example.plist").write_bytes(plistlib.dumps({
            "Label": "org.orbi.example",
            "EnvironmentVariables": {"ORBI_CONFIG": str(config_path)},
        }))
        return
    (unit_dir / "orbi@1.service").write_text(
        f"[Service]\nEnvironment=ORBI_CONFIG={config_path}\n",
        encoding="utf-8",
    )


def _run_explain(tmp_path: Path, state: dict, *, args: tuple[str, ...],
                 installed: bool = False, cwd: Path | None = None,
                 config: Path | None = None) -> subprocess.CompletedProcess:
    bin_dir, state_path, log_path = _install_fake_gh(tmp_path)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    log_path.write_text("", encoding="utf-8")
    unit_dir = None
    if installed:
        unit_dir = tmp_path / "units"
        unit_dir.mkdir(exist_ok=True)
        config_path = config or _write_config(tmp_path)
        _write_installed_unit(unit_dir, config_path)
    run_cwd = cwd or tmp_path
    run_cwd.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-m", "orbi.cli", "explain", *args]
    if config is not None and not installed:
        argv += ["--config", str(config)]
    return subprocess.run(
        argv, cwd=run_cwd,
        env=_subprocess_env(bin_dir, state_path, log_path, unit_dir=unit_dir),
        capture_output=True, text=True, timeout=30,
    )


def _issue_state(number: int, *, labels: tuple[str, ...] = (),
                 milestone: str | None = ACTIVE, state: str = "open",
                 blocked_by: tuple[int, ...] = (), body: str = "",
                 title: str = "Restore checkout") -> dict:
    return {
        "repo": REPO,
        "issues": {
            str(number): {
                "number": number, "title": title, "body": body,
                "state": state, "labels": list(labels),
                "milestone": milestone, "blocked_by": list(blocked_by),
            },
        },
        "milestones": [
            {"number": 1, "title": ACTIVE, "open_issues": 1, "state": "open"},
            {"number": 2, "title": OTHER, "open_issues": 1, "state": "open"},
        ],
    }


def _claim_config(tmp_path: Path) -> RunnerConfig:
    return RunnerConfig(
        source_repos=(REPO,), repo_dir=tmp_path, base_branch="main",
        max_concurrency=1, slot_dir=tmp_path / ".orbi" / "slots",
        active_milestone=ACTIVE,
    )


def _seed_fake_issue(fake: FakeGh, issue: dict) -> None:
    milestone = None
    if issue.get("milestone"):
        number = 1 if issue["milestone"] == ACTIVE else 2
        fake.add_milestone(number, title=issue["milestone"], open_issues=1)
        milestone = number
    fake.add_issue(
        issue["number"], title=issue.get("title", "Issue"),
        body=issue.get("body", ""), labels=tuple(issue.get("labels", ())),
        milestone=milestone, state=issue.get("state", "open"),
    )
    for blocker in issue.get("blocked_by", ()):
        fake.add_blocker(issue["number"], blocker)


# --- parity with the claim's own decision ----------------------------------


def _fixtures() -> list[pytest.param]:
    queue = delivery_labels.READY_LABEL
    cases = [
        pytest.param(
            "eligible", (queue,), ACTIVE, "open", (), "", 1, True,
            id="eligible",
        ),
        pytest.param(
            "not-queued", (), ACTIVE, "open", (), "", 1, False,
            id="not-queued",
        ),
        pytest.param(
            "closed", (queue,), ACTIVE, "closed", (), "", 1, False,
            id="closed",
        ),
    ]
    for role in ("IN_PROGRESS_LABEL", "PR_OPENED_LABEL", "FIX_NEEDED_LABEL",
                 "MERGED_LABEL", "BLOCKED_LABEL", "AWAITING_MERGE_LABEL"):
        label = getattr(delivery_labels, role)
        cases.append(pytest.param(
            role.lower(), (queue, label), ACTIVE, "open", (), "",
            1, False, id=role.lower(),
        ))
    for label in (
        delivery_labels.P0_LABEL,
        delivery_labels.CONTENT_ONLY_LABEL,
        delivery_labels.OPS_LABEL,
        delivery_labels.HUMAN_REVIEW_LABEL,
        delivery_labels.NEEDS_DETAIL_LABEL,
        "bug",
    ):
        cases.append(pytest.param(
            f"label-{label}", (queue, label), ACTIVE, "open", (), "",
            1, True, id=f"label-{label}",
        ))
    marker = "<!-- orbi:external-pr:12 -->"
    cases.extend([
        pytest.param(
            "external-outside", (queue,), OTHER, "open", (), marker,
            1, True, id="external-outside",
        ),
        pytest.param(
            "external-no-milestone", (queue,), None, "open", (), marker,
            1, True, id="external-no-milestone",
        ),
        pytest.param(
            "external-inside", (queue,), ACTIVE, "open", (), marker,
            1, True, id="external-inside",
        ),
        pytest.param(
            "external-release-outside", (queue, delivery_labels.RELEASE_LABEL),
            OTHER, "open", (), marker, 1, False,
            id="external-release-outside",
        ),
        pytest.param(
            "external-release-inside", (queue, delivery_labels.RELEASE_LABEL),
            ACTIVE, "open", (), marker, 1, True,
            id="external-release-inside",
        ),
        pytest.param(
            "release-complete", (queue, delivery_labels.RELEASE_LABEL),
            ACTIVE, "open", (), "", 1, True, id="release-complete",
        ),
        pytest.param(
            "release-incomplete", (queue, delivery_labels.RELEASE_LABEL),
            ACTIVE, "open", (), "", 2, False, id="release-incomplete",
        ),
        pytest.param(
            "epic", (queue, delivery_labels.EPIC_LABEL),
            ACTIVE, "open", (), "", 1, False, id="epic",
        ),
        pytest.param(
            "blocked", (queue,), ACTIVE, "open", (2669,), "",
            1, False, id="blocked",
        ),
    ])
    return cases


@pytest.mark.parametrize(
    "name,labels,issue_milestone,state,blockers,body,milestone_open,expected_claim",
    _fixtures(),
)
def test_explain_agrees_with_the_claim_scan(
    tmp_path, monkeypatch, name, labels, issue_milestone, state, blockers,
    body, milestone_open, expected_claim,
):
    issue = {
        "number": 47, "title": "Restore checkout", "body": body,
        "state": state, "labels": labels, "milestone": issue_milestone,
        "blocked_by": blockers,
    }
    fake = FakeGh(REPO)
    _seed_fake_issue(fake, issue)
    if issue_milestone:
        number = 1 if issue_milestone == ACTIVE else 2
        fake.add_milestone(number, title=issue_milestone,
                           open_issues=milestone_open)
    if delivery_labels.RELEASE_LABEL in labels:
        active_number = 1
        if fake.milestones.get(active_number):
            fake.milestones[active_number]["open_issues"] = milestone_open
    monkeypatch.setattr(seam, "run_command", fake)
    picked = claim.pick_ready_issue(
        REPO, ACTIVE, _claim_config(tmp_path),
    )
    claimed = picked is not None and picked["number"] == 47
    assert claimed is expected_claim, f"{name}: claim picked {picked}"

    state_doc = _issue_state(
        47, labels=labels, milestone=issue_milestone, state=state,
        blocked_by=blockers, body=body,
    )
    state_doc["milestones"][0]["open_issues"] = milestone_open
    if issue_milestone == OTHER:
        state_doc["milestones"][1]["open_issues"] = milestone_open
    config = _write_config(tmp_path, active=ACTIVE)
    result = _run_explain(
        tmp_path, state_doc, args=("47", "--json"), config=config,
    )
    assert result.returncode == 0, result.stderr
    document = json.loads(result.stdout)
    assert document["claim"]["claimable"] is claimed, (
        f"{name}: explain={document['claim']} claim={picked}"
    )


# --- multiple reasons in table order ---------------------------------------


def test_explain_lists_every_reason_with_its_facts_in_text_and_json(tmp_path):
    state = _issue_state(
        47, labels=(delivery_labels.NEEDS_DETAIL_LABEL,),
        milestone=OTHER, blocked_by=(2669,),
    )
    state["issues"]["47"]["milestone"] = "v0.7.90"
    state["milestones"][1]["title"] = "v0.7.90"
    state["milestones"][0]["title"] = "v0.7.91"
    config_text = _write_config(tmp_path, active="v0.7.91")
    binary = tmp_path / "bin"
    binary.mkdir()
    script = binary / "gh"
    script.write_text(_gh_script(), encoding="utf-8")
    script.chmod(0o755)
    state_path = tmp_path / "gh-state.json"
    log_path = tmp_path / "gh-log.txt"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    log_path.write_text("", encoding="utf-8")
    env = _subprocess_env(binary, state_path, log_path)
    argv = [sys.executable, "-m", "orbi.cli", "explain", "47",
            "--config", str(config_text)]
    result = subprocess.run(
        [*argv, "--json"], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    document = json.loads(result.stdout)
    assert document["version"] == 1
    assert document["repo"] == REPO
    assert document["issue"]["number"] == 47
    assert document["issue"]["title"] == "Restore checkout"
    assert document["issue"]["state"] == "open"
    assert document["claim"] == {
        "claimable": False,
        "reasons": [
            {"code": "not_queued", "queue": delivery_labels.READY_LABEL,
             "needs_detail": delivery_labels.NEEDS_DETAIL_LABEL},
            {"code": "outside_active_milestone", "milestone": "v0.7.90",
             "active": "v0.7.91"},
            {"code": "blocked_by", "issues": [2669]},
        ],
    }
    text_result = subprocess.run(
        argv, cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=30,
    )
    assert text_result.returncode == 0, text_result.stderr
    assert text_result.stdout.splitlines() == [
        "issue: acme/shop#47 Restore checkout "
        "https://github.com/acme/shop/issues/47 state=open "
        f"labels={delivery_labels.NEEDS_DETAIL_LABEL}",
        "claim: not claimable",
        "  not_queued: queue=ai-ready needs_detail=ai-needs-detail",
        "  outside_active_milestone: milestone=v0.7.90 active=v0.7.91",
        "  blocked_by: #2669",
    ]


def test_explain_outputs_the_user_flow_example_text(tmp_path):
    state = _issue_state(47, labels=(delivery_labels.READY_LABEL,), milestone=OTHER)
    state["issues"]["47"]["milestone"] = "v0.7.90"
    state["milestones"][1]["title"] = "v0.7.90"
    state["milestones"][0]["title"] = "v0.7.91"
    state["issues"]["47"]["blocked_by"] = [2669]
    config = _write_config(tmp_path, active="v0.7.91")
    result = _run_explain(
        tmp_path, state, args=("47",), config=config,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "issue: acme/shop#47 Restore checkout "
        "https://github.com/acme/shop/issues/47 state=open labels=ai-ready",
        "claim: not claimable",
        "  outside_active_milestone: milestone=v0.7.90 active=v0.7.91",
        "  blocked_by: #2669",
    ]


# --- held by a live runner ------------------------------------------------


def test_explain_reports_the_live_slot_holding_the_issue(tmp_path):
    config = _write_config(tmp_path)
    repo_dir = tmp_path / "checkout"
    slot_dir = repo_dir / ".orbi" / "slots"
    slot = pilot_slots.acquire_slot(slot_dir, 1, os.getpid())
    assert slot is not None
    pilot_slots.mark_slot_delivery(slot, REPO, 47)
    try:
        state = _issue_state(47, labels=(delivery_labels.READY_LABEL,))
        result = _run_explain(
            tmp_path, state, args=("47", "--json"), config=config,
        )
    finally:
        slot.release()
    assert result.returncode == 0, result.stderr
    document = json.loads(result.stdout)
    assert document["claim"] == {
        "claimable": False,
        "reasons": [{"code": "held_by_live_runner", "slot": 1}],
    }


# --- failures, reads and argument errors ----------------------------------


def test_explain_missing_issue_fails_with_explain_failed(tmp_path):
    state = _issue_state(47, labels=(delivery_labels.READY_LABEL,))
    config = _write_config(tmp_path)
    result = _run_explain(tmp_path, state, args=("99", "--json"), config=config)
    assert result.returncode == 1
    assert result.stdout == ""
    assert any(
        line.startswith(f"explain_failed repo={REPO} issue=99 reason=")
        for line in result.stderr.splitlines()
    )


def test_explain_failed_release_milestone_read_fails_the_answer(tmp_path):
    state = _issue_state(
        47,
        labels=(delivery_labels.READY_LABEL, delivery_labels.RELEASE_LABEL),
    )
    state["milestone_failure"] = True
    config = _write_config(tmp_path)
    result = _run_explain(tmp_path, state, args=("47", "--json"), config=config)
    assert result.returncode == 1
    assert result.stdout == ""
    assert any(
        line.startswith(f"explain_failed repo={REPO} issue=47 reason=")
        for line in result.stderr.splitlines()
    )


def test_explain_policy_read_failure_fails_the_answer(tmp_path):
    state = _issue_state(47, labels=(delivery_labels.READY_LABEL,))
    state["policy_failure"] = True
    config = _write_config(tmp_path)
    result = _run_explain(tmp_path, state, args=("47", "--json"), config=config)
    assert result.returncode == 1
    assert result.stdout == ""
    assert any(
        line.startswith(f"explain_failed repo={REPO} issue=47 reason=")
        for line in result.stderr.splitlines()
    )


@pytest.mark.parametrize("args", [
    ("0",), ("-1",), ("abc",), ("47", "--repo", "other/repo"),
])
def test_explain_rejects_bad_arguments_before_any_read(tmp_path, args):
    state = _issue_state(47, labels=(delivery_labels.READY_LABEL,))
    config = _write_config(tmp_path)
    result = _run_explain(tmp_path, state, args=args, config=config)
    assert result.returncode == 2
    assert result.stdout == ""
    log = tmp_path / "gh-log.txt"
    assert log.read_text(encoding="utf-8") == ""


def test_explain_requires_repo_when_several_repositories_are_configured(tmp_path):
    state = _issue_state(47, labels=(delivery_labels.READY_LABEL,))
    config = _write_config(tmp_path, repos=(REPO, "acme/blog"))
    result = _run_explain(tmp_path, state, args=("47",), config=config)
    assert result.returncode == 2
    assert result.stdout == ""
    assert (tmp_path / "gh-log.txt").read_text(encoding="utf-8") == ""


def test_explain_writes_nothing(tmp_path):
    state = _issue_state(47, labels=(delivery_labels.READY_LABEL,),
                         blocked_by=(2669,))
    config = _write_config(tmp_path)
    result = _run_explain(tmp_path, state, args=("47", "--json"), config=config)
    assert result.returncode == 0, result.stderr
    logged = [
        json.loads(line)
        for line in (tmp_path / "gh-log.txt").read_text(encoding="utf-8").splitlines()
    ]
    assert logged
    for command in logged:
        assert not ({"POST", "PATCH", "PUT", "DELETE"} & set(command)), command
        assert command[0] in {"issue", "api"}, command
        if command[0] == "issue":
            assert command[1] == "view", command


# --- config resolution like orbi status -----------------------------------


def test_explain_without_config_resolves_the_installed_unit_config(tmp_path):
    config = _write_config(tmp_path)
    state = _issue_state(47, labels=(delivery_labels.READY_LABEL,))
    empty = tmp_path / "cwd"
    empty.mkdir()
    result = _run_explain(
        tmp_path, state, args=("47", "--json"), installed=True,
        cwd=empty, config=config,
    )
    assert result.returncode == 0, result.stderr
    document = json.loads(result.stdout)
    assert document["repo"] == REPO
    assert document["claim"] == {"claimable": True, "reasons": []}
    missing = _run_explain(
        tmp_path, state, args=("99", "--json"), installed=True,
        cwd=empty, config=config,
    )
    assert missing.returncode == 1
    assert missing.stdout == ""
    assert any(
        line.startswith(f"explain_failed repo={REPO} issue=99 reason=")
        for line in missing.stderr.splitlines()
    )


def test_explain_without_config_resolves_through_the_same_resolver(tmp_path,
                                                                  monkeypatch,
                                                                  caplog):
    config_path = _write_config(tmp_path)
    monkeypatch.delenv("ORBI_CONFIG", raising=False)
    empty = tmp_path / "cwd"
    empty.mkdir()
    monkeypatch.chdir(empty)
    installed = tmp_path / "units"
    installed.mkdir()
    unit = installed / "orbi@1.service"
    unit.write_text("unit", encoding="utf-8")
    fake_scheduler = SimpleNamespace(
        installed_unit_dir=lambda: installed,
        unit_config=lambda path: config_path if path == unit else None,
    )
    monkeypatch.setattr(scheduler, "detect", lambda: fake_scheduler)
    fake = FakeGh(REPO)
    fake.add_issue(47, title="Restore checkout",
                   labels=(delivery_labels.READY_LABEL,))
    fake.add_milestone(1, title=ACTIVE, open_issues=1)
    fake.issues[47]["milestone"] = 1
    monkeypatch.setattr(seam, "run_command", fake)
    caplog.set_level(logging.INFO, logger="orbi.cli")
    assert cli.main(["explain", "47", "--json"]) == 0
    assert "config_resolved_from_unit" in caplog.text


# --- in-process command edges (line/branch coverage of the command) ---------


def _stub_gh(monkeypatch, run_command) -> None:
    monkeypatch.setattr(seam, "run_command", run_command)


def test_explain_in_process_closed_and_not_queued_text(tmp_path, monkeypatch,
                                                      capsys):
    config = _write_config(tmp_path, active=None)
    fake = FakeGh(REPO)
    fake.add_issue(47, title="Restore checkout", state="closed")
    _stub_gh(monkeypatch, fake)
    assert cli.main(["explain", "47", "--config", str(config)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "issue: acme/shop#47 Restore checkout "
        "https://github.com/acme/shop/issues/47 state=closed labels=",
        "claim: not claimable",
        "  closed",
        "  not_queued: queue=ai-ready",
    ]


def test_explain_in_process_multiple_reasons_json_and_text(tmp_path,
                                                           monkeypatch,
                                                           capsys):
    config = _write_config(tmp_path, active="v0.7.91")
    fake = FakeGh(REPO)
    fake.add_milestone(1, title="v0.7.91", open_issues=1)
    fake.add_issue(
        47, title="Restore checkout",
        labels=(delivery_labels.NEEDS_DETAIL_LABEL,),
    )
    fake.add_blocker(47, 2669)
    _stub_gh(monkeypatch, fake)
    assert cli.main(
        ["explain", "47", "--config", str(config), "--json"],
    ) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["claim"] == {
        "claimable": False,
        "reasons": [
            {"code": "not_queued", "queue": delivery_labels.READY_LABEL,
             "needs_detail": delivery_labels.NEEDS_DETAIL_LABEL},
            {"code": "outside_active_milestone",
             "milestone": None, "active": "v0.7.91"},
            {"code": "blocked_by", "issues": [2669]},
        ],
    }
    assert cli.main(["explain", "47", "--config", str(config)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "issue: acme/shop#47 Restore checkout "
        "https://github.com/acme/shop/issues/47 state=open "
        f"labels={delivery_labels.NEEDS_DETAIL_LABEL}",
        "claim: not claimable",
        "  not_queued: queue=ai-ready "
        f"needs_detail={delivery_labels.NEEDS_DETAIL_LABEL}",
        "  outside_active_milestone: milestone=null active=v0.7.91",
        "  blocked_by: #2669",
    ]


def test_explain_in_process_in_delivery_epic_and_external_candidate(
    tmp_path, monkeypatch, capsys,
):
    config = _write_config(tmp_path, active=ACTIVE)
    fake = FakeGh(REPO)
    fake.add_milestone(1, title=ACTIVE, open_issues=1)
    fake.add_issue(
        48, title="Stuck",
        labels=(
            delivery_labels.READY_LABEL,
            delivery_labels.IN_PROGRESS_LABEL,
            delivery_labels.EPIC_LABEL,
        ),
        milestone=1,
    )
    fake.add_issue(
        49, title="External takeover",
        labels=(delivery_labels.READY_LABEL,),
        body="<!-- orbi:external-pr:12 -->",
    )
    _stub_gh(monkeypatch, fake)
    assert cli.main(
        ["explain", "48", "--config", str(config), "--json"],
    ) == 0
    assert json.loads(capsys.readouterr().out)["claim"] == {
        "claimable": False,
        "reasons": [
            {"code": "in_delivery",
             "label": delivery_labels.IN_PROGRESS_LABEL},
            {"code": "epic_not_claimed"},
        ],
    }
    assert cli.main(
        ["explain", "49", "--config", str(config), "--json"],
    ) == 0
    assert json.loads(capsys.readouterr().out)["claim"] == {
        "claimable": True, "reasons": [],
    }


def test_explain_in_process_reports_held_slot(tmp_path, monkeypatch, capsys):
    config = _write_config(tmp_path, active=ACTIVE)
    slot_dir = tmp_path / "checkout" / ".orbi" / "slots"
    slot = pilot_slots.acquire_slot(slot_dir, 1, os.getpid())
    assert slot is not None
    pilot_slots.mark_slot_delivery(slot, REPO, 47)
    try:
        fake = FakeGh(REPO)
        fake.add_milestone(1, title=ACTIVE, open_issues=1)
        fake.add_issue(
            47, labels=(delivery_labels.READY_LABEL,), milestone=1,
        )
        _stub_gh(monkeypatch, fake)
        assert cli.main(
            ["explain", "47", "--config", str(config), "--json"],
        ) == 0
    finally:
        slot.release()
    assert json.loads(capsys.readouterr().out)["claim"] == {
        "claimable": False,
        "reasons": [{"code": "held_by_live_runner", "slot": 1}],
    }


def test_live_slot_holding_without_a_slot_directory(tmp_path):
    config = RunnerConfig(
        source_repos=(REPO,), repo_dir=tmp_path, base_branch="main",
        max_concurrency=1, slot_dir=None,
    )
    assert explain._live_slot_holding(config, REPO, 47) is None


def test_explain_in_process_release_gate_complete_and_incomplete(
    tmp_path, monkeypatch, capsys,
):
    config = _write_config(tmp_path, active=ACTIVE)
    fake = FakeGh(REPO)
    fake.add_milestone(1, title=ACTIVE, open_issues=1)
    fake.add_issue(
        50, title="Ship",
        labels=(delivery_labels.READY_LABEL, delivery_labels.RELEASE_LABEL),
        milestone=1,
    )
    _stub_gh(monkeypatch, fake)
    assert cli.main(["explain", "50", "--config", str(config)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "issue: acme/shop#50 Ship https://github.com/acme/shop/issues/50 "
        "state=open labels=ai-ready,ai-release",
        "claim: claimable",
    ]
    fake.milestones[1]["open_issues"] = 2
    assert cli.main(
        ["explain", "50", "--config", str(config), "--json"],
    ) == 0
    assert json.loads(capsys.readouterr().out)["claim"] == {
        "claimable": False,
        "reasons": [{
            "code": "release_milestone_incomplete",
            "milestone": ACTIVE, "open_issues": 2,
        }],
    }


def test_explain_in_process_missing_issue_prints_explain_failed(
    tmp_path, monkeypatch, capsys,
):
    config = _write_config(tmp_path, active=ACTIVE)
    fake = FakeGh(REPO)
    _stub_gh(monkeypatch, fake)
    assert cli.main(["explain", "99", "--config", str(config)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert any(
        line.startswith(f"explain_failed repo={REPO} issue=99 reason=")
        for line in captured.err.splitlines()
    )


@pytest.mark.parametrize("mode", ["read-failure", "invalid-json"])
def test_explain_in_process_policy_failure_prints_explain_failed(
    tmp_path, monkeypatch, capsys, mode,
):
    config = _write_config(tmp_path, active=ACTIVE)

    def run(command, **kwargs):
        if mode == "read-failure":
            raise subprocess.CalledProcessError(
                1, command, stderr="gh: fake policy read failed",
            )
        return "not json"

    _stub_gh(monkeypatch, run)
    assert cli.main(["explain", "47", "--config", str(config)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert any(
        line.startswith(f"explain_failed repo={REPO} issue=47 reason=")
        for line in captured.err.splitlines()
    )


def test_explain_rejects_bad_arguments_in_process(tmp_path):
    config = _write_config(tmp_path)
    for argv in (
        ["explain", "abc", "--config", str(config)],
        ["explain", "0", "--config", str(config)],
        ["explain", "47", "--repo", "other/repo", "--config", str(config)],
    ):
        with pytest.raises(SystemExit) as excinfo:
            cli.main(argv)
        assert excinfo.value.code == 2


def test_safe_reason_empty_detail_falls_back_to_exception_name():
    assert explain._safe_reason(ValueError("")) == "ValueError"


def test_render_text_without_url_and_claimable():
    document = {
        "version": 1, "repo": REPO,
        "issue": {
            "number": 47, "title": "Restore checkout",
            "url": "", "state": "open", "labels": [],
        },
        "claim": {"claimable": True, "reasons": []},
    }
    assert explain.render_text(document).splitlines() == [
        "issue: acme/shop#47 Restore checkout state=open labels=",
        "claim: claimable",
    ]


# --- docs / help surface ---------------------------------------------------


def test_explain_help_and_status_help_pointer(tmp_path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["COLUMNS"] = "80"
    env.pop("ORBI_CONFIG", None)
    help_result = subprocess.run(
        [sys.executable, "-m", "orbi.cli", "--help"], cwd=REPO_ROOT,
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert help_result.returncode == 0
    assert "explain" in help_result.stdout
    status_help = subprocess.run(
        [sys.executable, "-m", "orbi.cli", "status", "--help"], cwd=REPO_ROOT,
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert status_help.returncode == 0
    assert "orbi explain" in status_help.stdout
