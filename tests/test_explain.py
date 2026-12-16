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
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import orbi.claim as claim
import orbi.claim_race as claim_race
import orbi.cli as cli
import orbi.delivery_comment as delivery_comment
import orbi.delivery_labels as delivery_labels
import orbi.explain as explain
import orbi.failure as failure
import orbi.github as github
import orbi.pilot_slots as pilot_slots
import orbi.requeue as requeue
import orbi.scheduler as scheduler
import orbi.scene as scene
from orbi.config import RunnerConfig
from seam import seam
from tests.fakes.github import FakeGh, install_run_command

REPO_ROOT = Path(__file__).resolve().parent.parent
REPO = "acme/shop"
ACTIVE = "v2026.1"
OTHER = "v2026.0"


def _gh_script() -> str:
    return f"""#!{sys.executable}
import base64
import json
import os
import re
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

if args[0] == "pr" and args[1] == "view":
    number = int(args[2])
    pr = state.get("prs", {{}}).get(str(number))
    if pr is None:
        fail(f"gh: Could not resolve to a PullRequest with the number of {{number}}.")
    fields = args[args.index("--json") + 1].split(",")
    defaults = {{
        "state": "OPEN", "url": f"https://github.com/{{state['repo']}}/pull/{{number}}",
        "headRefOid": "a" * 40, "statusCheckRollup": [],
        "baseRefName": "main", "baseRefOid": "b" * 40,
        "headRefName": "orbi/branch", "isCrossRepository": False,
        "number": number,
    }}
    out = {{}}
    for field in fields:
        out[field] = pr.get(field, defaults.get(field))
    print(json.dumps(out))
    sys.exit(0)

if args[0] == "pr" and args[1] == "list":
    fields = args[args.index("--json") + 1].split(",")
    head = None
    if "--head" in args:
        head = args[args.index("--head") + 1]
    rows = []
    for key, pr in state.get("prs", {{}}).items():
        number = int(pr.get("number", key))
        row = {{
            "state": "OPEN", "url": f"https://github.com/{{state['repo']}}/pull/{{number}}",
            "headRefOid": "a" * 40, "baseRefName": "main",
            "baseRefOid": "b" * 40, "headRefName": "orbi/branch",
            "isCrossRepository": False, "number": number,
        }}
        row.update(pr)
        if head is not None and row.get("headRefName") != head:
            continue
        rows.append({{field: row.get(field) for field in fields}})
    print(json.dumps(rows))
    sys.exit(0)

if args[0] == "auth" and args[1] == "status":
    login = state.get("login", "orbi-bot")
    print(
        "github.com\\n"
        f"  ✓ Logged in to github.com account {{login}} (keyring)\\n"
        "  - Active account: true\\n"
    )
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
    collaborators = re.fullmatch(
        r"repos/[^/]+/[^/]+/collaborators/(.+)/permission", path,
    )
    if collaborators:
        login = collaborators.group(1)
        if state.get("permission_failure") == login:
            fail("gh: fake permission read failed")
        permission = state.get("permissions", {{}}).get(login)
        if permission is None:
            fail(f"gh: {{login}} is not a user (HTTP 404)")
        print(json.dumps({{"permission": permission, "role_name": permission}}))
        sys.exit(0)
    if re.fullmatch(r"repos/[^/]+/[^/]+/issues/\\d+/comments", path):
        if state.get("comments_failure"):
            fail("gh: fake comment read failed")
        comments = []
        for comment in state.get("comments", []):
            comments.append({{
                "id": comment.get("id", 1000 + len(comments)),
                "body": comment.get("body"),
                "user": comment.get(
                    "author",
                    {{"login": comment.get("login", "orbi-bot")}},
                ),
                "created_at": comment.get("createdAt"),
                "author_association": comment.get(
                    "authorAssociation", "MEMBER"
                ),
            }})
        print(json.dumps([comments]))
        sys.exit(0)
    fail(f"fake gh: unsupported api path {{path}}")

fail(f"fake gh: unsupported command {{args}}")
"""


def _write_config(tmp_path: Path, *, active: str | None = ACTIVE,
                  repos: tuple[str, ...] = (REPO,)) -> Path:
    checkout = tmp_path / "checkout"
    (checkout / "prompts").mkdir(parents=True, exist_ok=True)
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
    """One really installed unit naming `config_path` on this machine.

    The config resolution reads the installed units through the detected
    scheduler (systemd on Linux, launchd on macOS), so the fixture is
    rendered from that scheduler's own template for the deployment
    directory that holds `config_path` (`<repo_dir>/orbi.toml`): the
    same unit `orbi install-units` writes on this platform.
    """
    sched = scheduler.detect()
    template_name, installed_name = sched.unit_pairs(None, 1)[0]
    template = (
        REPO_ROOT / sched.template_dir / template_name
    ).read_text(encoding="utf-8")
    (unit_dir / installed_name).write_text(
        sched.render_unit(template, config_path.parent, None, instance=1),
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
    delivery_labels_present = {
        delivery_labels.IN_PROGRESS_LABEL,
        delivery_labels.PR_OPENED_LABEL,
        delivery_labels.FIX_NEEDED_LABEL,
        delivery_labels.AWAITING_MERGE_LABEL,
    } & set(labels)
    if delivery_labels_present:
        assert document["claim"] is None
        assert document["resume"]["state"] in {
            "not_resumable", "to_dispatch_blocked",
        }
        assert document["resume"]["reasons"]
    else:
        assert document["claim"]["claimable"] is claimed, (
            f"{name}: explain={document['claim']} claim={picked}"
        )
        assert document["resume"] is None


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
    assert document["version"] == 3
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
    document = json.loads(capsys.readouterr().out)
    assert document["claim"] is None
    assert document["resume"] == {
        "state": "not_resumable",
        "reasons": [
            {"code": "no_local_run_state"},
            {"code": "scene_not_claimable"},
        ],
        "keep": {"pr_url": None, "worktree": False},
    }
    assert cli.main(
        ["explain", "49", "--config", str(config), "--json"],
    ) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["claim"] == {
        "claimable": True, "reasons": [],
    }
    assert document["resume"] is None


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



# --- delivery attempts (Issue #2690) --------------------------------------


def _run_marker(run_id: str) -> str:
    return f"<!-- orbi:run={run_id} -->"


def _attempt_comment(login: str, body: str,
                     created: str = "2026-12-01T08:00:00Z") -> dict:
    return {
        "author": {"login": login},
        "createdAt": created,
        "body": body,
    }


def _started_body(run_id: str) -> str:
    return (
        f"{_run_marker(run_id)}\n"
        "<!-- orbi:comment=started -->\n"
        f"Orbi started Pi: run_id={run_id} priority=normal"
    )


def _failure_body(run_id: str | None, *,
                  reason: str = "provider_quota") -> str:
    record = failure.Failure(
        reason_code=reason, action_code="wait_quota", retry_safe=True,
        outcome="blocked",
    )
    prefix = (
        f"{_run_marker(run_id)}\n<!-- orbi:comment=failure -->\n"
        if run_id is not None else ""
    )
    return prefix + failure.render(record) + (
        "\n\nOrbi: blocked — the delivery stopped"
    )


def _requeued_body(run_id: str) -> str:
    return requeue.comment_body(
        run_id=run_id, reason="github_transient", language_code="en",
        status_url=None, issue=47, title="Restore checkout",
    )


def _merged_body(run_id: str, pr_url: str, rounds: int = 2) -> str:
    return delivery_comment.merged_pr_comment_body(
        run_id, pr_url, "deadbeef", rounds, 0, 1, "main",
        "pass, no findings", language_code="en",
    )


def _review_round_body(run_id: str, pr_url: str, round_no: int = 1) -> str:
    return (
        f"{_run_marker(run_id)}\n"
        "<!-- orbi:comment=review-round -->\n"
        f"Orbi review round {round_no} for PR #51:\n\n"
        + scene.render(scene.Scene(
            run_id=run_id, base_branch="main", base_sha="abc123",
            pr_url=pr_url, review_round=round_no,
        ))
    )


def _attempt_state(comments: list[dict], *, login: str = "orbi-bot",
                   permissions: dict[str, str] | None = None) -> dict:
    state = _issue_state(47, labels=(delivery_labels.READY_LABEL,))
    state["comments"] = comments
    state["login"] = login
    known = {
        comment["author"]["login"] for comment in comments
        if isinstance(comment.get("author"), dict)
    }
    perms = {account: "write" for account in known}
    perms.update(permissions or {})
    state["permissions"] = perms
    return state


def _run_attempts(tmp_path: Path, state: dict, *,
                  json_output: bool = True) -> tuple[subprocess.CompletedProcess,
                                                     dict | None]:
    config = _write_config(tmp_path)
    args = ("47", "--json") if json_output else ("47",)
    result = _run_explain(tmp_path, state, args=args, config=config)
    document = (
        json.loads(result.stdout)
        if json_output and result.returncode == 0 else None
    )
    return result, document


def test_explain_lists_failed_attempt_then_merged_retry(tmp_path):
    pr_url = f"https://github.com/{REPO}/pull/51"
    state = _attempt_state([
        _attempt_comment(
            "orbi-bot", _started_body("86b57234"),
            "2026-12-01T08:00:00Z",
        ),
        _attempt_comment(
            "orbi-bot", _failure_body("86b57234"),
            "2026-12-01T08:05:00Z",
        ),
        _attempt_comment(
            "orbi-bot", _started_body("1c2d3e4f"),
            "2026-12-01T09:10:00Z",
        ),
        _attempt_comment(
            "orbi-bot", _merged_body("1c2d3e4f", pr_url, rounds=2),
            "2026-12-01T09:20:00Z",
        ),
    ])
    result, document = _run_attempts(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert document["version"] == 3
    assert document["attempts"] == [
        {
            "by": "orbi-bot", "run_id": "86b57234",
            "started_at": "2026-12-01T08:00:00Z", "ended": "failed",
            "reason_code": "provider_quota", "pr_url": None,
            "review_rounds": None,
        },
        {
            "by": "orbi-bot", "run_id": "1c2d3e4f",
            "started_at": "2026-12-01T09:10:00Z", "ended": "merged",
            "reason_code": None, "pr_url": pr_url, "review_rounds": 2,
        },
    ]
    text_result = _run_explain(
        tmp_path, state, args=("47",), config=_write_config(tmp_path),
    )
    assert text_result.returncode == 0, text_result.stderr
    assert [
        line for line in text_result.stdout.splitlines()
        if line.startswith("  attempts:") or line.startswith("    by=")
    ] == [
        "  attempts:",
        "    by=orbi-bot run=86b57234 started=2026-12-01T08:00:00Z "
        "ended=failed reason=provider_quota",
        "    by=orbi-bot run=1c2d3e4f started=2026-12-01T09:10:00Z "
        f"ended=merged pr={pr_url} review_rounds=2",
    ]


def test_explain_requeue_ends_first_attempt_and_merge_ends_second(tmp_path):
    pr_url = f"https://github.com/{REPO}/pull/52"
    state = _attempt_state([
        _attempt_comment(
            "orbi-bot", _started_body("aaaa1111"),
            "2026-12-01T08:00:00Z",
        ),
        _attempt_comment(
            "orbi-bot", _requeued_body("aaaa1111"),
            "2026-12-01T08:01:00Z",
        ),
        _attempt_comment(
            "orbi-bot", _started_body("bbbb2222"),
            "2026-12-01T08:10:00Z",
        ),
        _attempt_comment(
            "orbi-bot", _merged_body("bbbb2222", pr_url, rounds=1),
            "2026-12-01T08:20:00Z",
        ),
    ])
    result, document = _run_attempts(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert [(
        attempt["run_id"], attempt["ended"], attempt["reason_code"],
        attempt["pr_url"], attempt["review_rounds"],
    ) for attempt in document["attempts"]] == [
        ("aaaa1111", "requeued", None, None, None),
        ("bbbb2222", "merged", None, pr_url, 1),
    ]


def test_explain_two_accounts_racing_shows_the_later_start_yielded(tmp_path):
    pr_url = f"https://github.com/{REPO}/pull/53"
    state = _attempt_state([
        _attempt_comment(
            "cloud", _started_body("aaaa1111"),
            "2026-12-01T08:00:00Z",
        ),
        _attempt_comment(
            "selfhosted", _started_body("bbbb2222"),
            "2026-12-01T08:01:00Z",
        ),
        _attempt_comment(
            "cloud", _merged_body("aaaa1111", pr_url, rounds=1),
            "2026-12-01T08:10:00Z",
        ),
    ])
    result, document = _run_attempts(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert [(
        attempt["by"], attempt["run_id"], attempt["ended"],
    ) for attempt in document["attempts"]] == [
        ("cloud", "aaaa1111", "merged"),
        ("selfhosted", "bbbb2222", "yielded"),
    ]


def test_explain_resumed_run_with_edited_started_is_one_attempt(tmp_path):
    pr_url = f"https://github.com/{REPO}/pull/54"
    state = _attempt_state([
        _attempt_comment(
            "orbi-bot", _started_body("cccc3333"),
            "2026-12-01T08:00:00Z",
        ),
        _attempt_comment(
            "orbi-bot", _failure_body("cccc3333"),
            "2026-12-01T08:05:00Z",
        ),
        _attempt_comment(
            "orbi-bot", _review_round_body("cccc3333", pr_url, round_no=1),
            "2026-12-01T08:40:00Z",
        ),
        _attempt_comment(
            "orbi-bot", _merged_body("cccc3333", pr_url, rounds=2),
            "2026-12-01T09:00:00Z",
        ),
    ])
    result, document = _run_attempts(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert len(document["attempts"]) == 1
    assert document["attempts"][0]["run_id"] == "cccc3333"
    assert document["attempts"][0]["ended"] == "merged"
    assert document["attempts"][0]["pr_url"] == pr_url
    assert document["attempts"][0]["review_rounds"] == 2


def test_explain_markerless_failure_ends_same_accounts_attempt(tmp_path):
    state = _attempt_state([
        _attempt_comment(
            "orbi-bot", _started_body("dddd4444"),
            "2026-12-01T08:00:00Z",
        ),
        _attempt_comment(
            "orbi-bot", _failure_body(None),
            "2026-12-01T08:01:00Z",
        ),
    ])
    result, document = _run_attempts(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert document["attempts"] == [{
        "by": "orbi-bot", "run_id": "dddd4444",
        "started_at": "2026-12-01T08:00:00Z", "ended": "failed",
        "reason_code": "provider_quota", "pr_url": None,
        "review_rounds": None,
    }]


def test_explain_failed_attempt_keeps_the_pr_from_its_scene(tmp_path):
    pr_url = f"https://github.com/{REPO}/pull/55"
    state = _attempt_state([
        _attempt_comment(
            "orbi-bot", _started_body("eeee5555"),
            "2026-12-01T08:00:00Z",
        ),
        _attempt_comment(
            "orbi-bot", _review_round_body("eeee5555", pr_url, round_no=1),
            "2026-12-01T08:10:00Z",
        ),
        _attempt_comment(
            "orbi-bot", _failure_body("eeee5555", reason="review_budget_exhausted"),
            "2026-12-01T08:20:00Z",
        ),
    ])
    result, document = _run_attempts(tmp_path, state)
    assert result.returncode == 0, result.stderr
    attempt = document["attempts"][0]
    assert attempt["ended"] == "failed"
    assert attempt["reason_code"] == "review_budget_exhausted"
    assert attempt["pr_url"] == pr_url
    assert attempt["review_rounds"] is None


def test_explain_ignores_tick_sweep_and_clarification_stop_markers(tmp_path):
    state = _attempt_state([
        _attempt_comment(
            "orbi-bot",
            f"{_run_marker('aaaa0001')}\nOrbi: open-PR sweep complete",
            "2026-12-01T08:00:00Z",
        ),
        _attempt_comment(
            "orbi-bot",
            f"@maintainer\n{_run_marker('bbbb0002')}\n"
            f"<!-- orbi:clarify-stop:{'a' * 64} -->\n\n"
            "The ticket needs more detail.",
            "2026-12-01T08:01:00Z",
        ),
    ])
    result, document = _run_attempts(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert document["attempts"] == []


def test_explain_ignores_untrusted_copied_and_fenced_markers(tmp_path):
    state = _attempt_state(
        [
            _attempt_comment(
                "orbi-bot",
                f"```\n{_started_body('aaaa9999')}\n```",
                "2026-12-01T08:00:00Z",
            ),
            _attempt_comment(
                "orbi-bot",
                f"> {_run_marker('bbbb8888')}\n"
                "> <!-- orbi:comment=started -->",
                "2026-12-01T08:01:00Z",
            ),
            _attempt_comment(
                "stranger", _started_body("cccc7777"),
                "2026-12-01T08:02:00Z",
            ),
            _attempt_comment(
                "orbi-bot", _started_body("dddd6666"),
                "2026-12-01T08:03:00Z",
            ),
        ],
        permissions={"stranger": "none"},
    )
    result, document = _run_attempts(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert [attempt["run_id"] for attempt in document["attempts"]] == [
        "dddd6666",
    ]
    assert document["attempts"][0]["ended"] is None


def test_explain_historical_english_headings_are_read(tmp_path):
    pr_url = f"https://github.com/{REPO}/pull/56"
    legacy_merged = (
        f"{_run_marker('eeee1111')}\n"
        f"Orbi merged PR: {pr_url} (merge_commit=deadbeef "
        "review_rounds=2 external_commits=0 commits=1 base_branch=main "
        "run_id=eeee1111)\n"
        "review: pass, no findings"
    )
    state = _attempt_state([
        _attempt_comment(
            "orbi-bot",
            f"{_run_marker('eeee1111')}\n"
            "Orbi started Pi: run_id=eeee1111 priority=normal",
            "2026-12-01T08:00:00Z",
        ),
        _attempt_comment(
            "orbi-bot", legacy_merged, "2026-12-01T08:10:00Z",
        ),
        _attempt_comment(
            "orbi-bot",
            f"{_run_marker('ffff2222')}\nOrbi started Pi: "
            "run_id=ffff2222 priority=normal",
            "2026-12-01T09:00:00Z",
        ),
        _attempt_comment(
            "orbi-bot",
            "<!-- orbi:failure:v1 {\"schema\":1,\"outcome\":\"blocked\","
            "\"reason_code\":\"provider_quota\","
            "\"action_code\":\"wait_quota\",\"retry_safe\":true} -->\n\n"
            "Orbi: blocked — waiting on a human decision",
            "2026-12-01T09:05:00Z",
        ),
    ])
    result, document = _run_attempts(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert [(
        attempt["run_id"], attempt["ended"], attempt["reason_code"],
        attempt["pr_url"], attempt["review_rounds"],
    ) for attempt in document["attempts"]] == [
        ("eeee1111", "merged", None, pr_url, 2),
        ("ffff2222", "failed", "provider_quota", None, None),
    ]


def test_explain_attempt_open_ending_agrees_with_the_claim_race(
    tmp_path, monkeypatch,
):
    fake = FakeGh(REPO)
    fake.add_issue(47, title="Restore checkout",
                   labels=(delivery_labels.READY_LABEL,))
    fake.add_collaborator("cloud", "admin")
    fake.comment(47, _started_body("aaaa1111"), login="cloud")
    install_run_command(monkeypatch, fake)
    comments = github.issue_comments(47, repo=REPO)
    live = claim_race.other_executor_live_started(
        comments, repo=REPO, require_trust=True,
    )
    assert live is not None
    assert live["body"] == _started_body("aaaa1111")
    state = _attempt_state([_attempt_comment(
        "cloud", _started_body("aaaa1111"),
        "2026-12-01T08:00:00Z",
    )])
    result, document = _run_attempts(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert document["attempts"][0]["ended"] is None

    fake.comment(47, _failure_body("aaaa1111"), login="cloud")
    comments = github.issue_comments(47, repo=REPO)
    assert claim_race.other_executor_live_started(
        comments, repo=REPO, require_trust=True,
    ) is None
    closed = [
        _attempt_comment(
            "cloud", _started_body("aaaa1111"),
            "2026-12-01T08:00:00Z",
        ),
        _attempt_comment(
            "cloud", _failure_body("aaaa1111"),
            "2026-12-01T08:05:00Z",
        ),
    ]
    result, document = _run_attempts(
        tmp_path, _attempt_state(closed),
    )
    assert result.returncode == 0, result.stderr
    assert document["attempts"][0]["ended"] == "failed"


def test_explain_failed_comment_read_ends_with_explain_failed(tmp_path):
    state = _attempt_state([])
    state["comments_failure"] = True
    result, _document = _run_attempts(tmp_path, state)
    assert result.returncode == 1
    assert result.stdout == ""
    assert any(
        line.startswith(f"explain_failed repo={REPO} issue=47 reason=")
        for line in result.stderr.splitlines()
    )


def test_explain_reads_comments_once_and_writes_nothing(tmp_path):
    state = _attempt_state([
        _attempt_comment(
            "orbi-bot", _started_body("aaaa1111"),
            "2026-12-01T08:00:00Z",
        ),
        _attempt_comment(
            "orbi-bot", _failure_body("aaaa1111"),
            "2026-12-01T08:01:00Z",
        ),
    ])
    result, document = _run_attempts(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert document["attempts"]
    logged = [
        json.loads(line)
        for line in (tmp_path / "gh-log.txt").read_text(
            encoding="utf-8").splitlines()
    ]
    comment_reads = [
        command for command in logged
        if command[0] == "api" and command[1].endswith("/issues/47/comments")
    ]
    assert len(comment_reads) == 1
    for command in logged:
        assert not ({"POST", "PATCH", "PUT", "DELETE"} & set(command)), command


def test_render_text_attempt_with_missing_start_time_and_no_ending():
    document = {
        "version": 2, "repo": REPO,
        "issue": {
            "number": 47, "title": "Restore checkout",
            "url": "", "state": "open", "labels": [],
        },
        "claim": {"claimable": True, "reasons": []},
        "attempts": [{
            "by": "orbi-bot", "run_id": "aaaa1111",
            "started_at": None, "ended": None, "reason_code": None,
            "pr_url": None, "review_rounds": None,
        }],
    }
    assert explain.render_text(document).splitlines()[-2:] == [
        "  attempts:",
        "    by=orbi-bot run=aaaa1111 started=- ended=-",
    ]
    document["attempts"][0].update({
        "ended": "merged",
        "reason_code": "provider_quota",
        "pr_url": "https://github.com/acme/shop/pull/51",
        "review_rounds": 2,
    })
    assert explain.render_text(document).splitlines()[-1] == (
        "    by=orbi-bot run=aaaa1111 started=- ended=merged "
        "reason=provider_quota pr=https://github.com/acme/shop/pull/51 "
        "review_rounds=2"
    )
    document["attempts"][0].update({"run_id": None, "ended": None})
    assert explain.render_text(document).splitlines()[-1].startswith(
        "    by=orbi-bot run=- started=- ended=-",
    )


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
