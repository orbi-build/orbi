"""Contract tests for the twice-daily self-hosted e2e workflow (Issue #2526).

.github/workflows/e2e-self-hosted.yml runs the documented self-hosted path
on hosted Linux and macOS: install this commit on the token-only HTTPS path,
orbi setup (including the systemd timer / launchd agent), one Issue through
PR, review and merge, then a release from a release ticket.

The job is DELIBERATELY only scheduled twice a day and manually dispatchable:
running on every push or pull request is too often and spends a real model key
and real repository state. These tests fail when the workflow disappears, when
a trigger is added or moved, when a runner image, the per-OS concurrency group,
one of the three secrets or the 45-minute budget drifts, when the install step
stops installing exactly this commit on the token-only path, when a named step
disappears, or when the docs stop stating the hosted-macOS boundary.
"""
import os
import re
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_FILE = REPO_ROOT / ".github" / "workflows" / "e2e-self-hosted.yml"

SCHEDULES = ["15 22 * * *", "15 10 * * *"]
SECRETS = ["E2E_DEEPSEEK_API_KEY", "E2E_APP_ID", "E2E_APP_PRIVATE_KEY"]
OS_ENTRIES = {"ubuntu-latest", "macos-15"}
BUDGET_MINUTES = 45


def load_workflow() -> dict:
    assert WORKFLOW_FILE.is_file(), f"missing self-hosted e2e workflow: {WORKFLOW_FILE}"
    workflow = yaml.safe_load(WORKFLOW_FILE.read_text(encoding="utf-8"))
    assert isinstance(workflow, dict), "workflow file is not a YAML mapping"
    return workflow


def on_section(workflow: dict) -> dict:
    """The 'on:' key (YAML 1.1 parses the bare word 'on' as boolean True)."""
    section = workflow.get("on", workflow.get(True))
    assert isinstance(section, dict), "workflow has no 'on:' trigger section"
    return section


def job_of(workflow: dict) -> dict:
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict) and len(jobs) == 1, (
        f"exactly one job carries the flow, got: {sorted(jobs or {})}"
    )
    return next(iter(jobs.values()))


def steps_of(workflow: dict) -> list[dict]:
    steps = job_of(workflow).get("steps")
    assert isinstance(steps, list) and steps, "the job has no steps"
    return steps


def run_commands(workflow: dict) -> list[str]:
    return [step["run"] for step in steps_of(workflow) if step.get("run")]


def step_named(workflow: dict, keyword: str) -> dict:
    matches = [
        step for step in steps_of(workflow)
        if keyword in str(step.get("name", ""))
    ]
    assert len(matches) == 1, (
        f"exactly one step named after {keyword!r}, got: "
        f"{[step.get('name') for step in steps_of(workflow)]}"
    )
    return matches[0]


def test_workflow_triggers_only_twice_daily_and_manually():
    section = on_section(load_workflow())
    assert set(section) == {"schedule", "workflow_dispatch"}, (
        "the job must run only on its twice-daily schedule and manual "
        f"dispatch (never push/pull_request), got: {sorted(section)}"
    )
    assert section["schedule"] == [{"cron": cron} for cron in SCHEDULES], (
        f"the schedule must be exactly {SCHEDULES!r} (06:15/18:15 Beijing, "
        f"outside DeepSeek peak hours), got: {section['schedule']!r}"
    )


def test_matrix_runs_hosted_linux_and_macos():
    job = job_of(load_workflow())
    assert job.get("runs-on") == "${{ matrix.os }}", (
        f"the runner must come from the matrix, got: {job.get('runs-on')!r}"
    )
    matrix = job.get("strategy", {}).get("matrix", {})
    include = matrix.get("include")
    assert isinstance(include, list), "the matrix must name its OS entries"
    entries = [entry for entry in include if isinstance(entry, dict)]
    assert {entry.get("os") for entry in entries} == OS_ENTRIES, (
        f"the matrix must run ubuntu-latest and macos-15, got: {include!r}"
    )
    task_repos = {entry.get("task_repo") for entry in entries}
    assert task_repos == {
        "orbi-build/orbi-e2e-linux", "orbi-build/orbi-e2e-macos",
    }, f"one task repository per OS, got: {task_repos!r}"
    assert job.get("strategy", {}).get("fail-fast") is False, (
        "one OS must not stop the other OS's result"
    )
    assert "macos-latest" not in WORKFLOW_FILE.read_text(encoding="utf-8")


def test_per_os_concurrency_never_cancels_a_running_job():
    concurrency = job_of(load_workflow()).get("concurrency")
    assert isinstance(concurrency, dict), "the job must declare a concurrency group"
    assert "matrix.os" in str(concurrency.get("group")), (
        f"same-OS runs must share a group, got: {concurrency!r}"
    )
    assert concurrency.get("cancel-in-progress") is False, (
        f"a running job is never cancelled, got: {concurrency!r}"
    )


def test_missing_secret_fails_the_first_step_and_names_it():
    steps = steps_of(load_workflow())
    first = steps[0]
    assert first.get("name") == "Check required secrets", (
        f"the secret check must be the FIRST step, got: {first.get('name')!r}"
    )
    command = str(first.get("run", ""))
    assert "missing required secret" in command
    for name in SECRETS:
        assert name in command, f"the first step must check {name}"
    text = WORKFLOW_FILE.read_text(encoding="utf-8")
    for name in SECRETS:
        assert name in text, f"the workflow must reference the {name} secret"


def test_orbi_home_is_exported_from_a_step_not_the_job_env():
    # Issue #2554: the `runner` context is not available in a job-level
    # `env` — GitHub rejected the whole file at dispatch with
    # "Unrecognized named-value: 'runner'". A step exports it through
    # $GITHUB_ENV, which every later step sees.
    job = job_of(load_workflow())
    env = job.get("env") or {}
    assert "ORBI_HOME" not in env, (
        f"ORBI_HOME must not live in the job-level env, got: {env!r}"
    )
    for name, value in env.items():
        assert "runner." not in str(value), (
            f"the runner context is not available in job-level env {name!r}: "
            f"{value!r}"
        )
    commands = "\n".join(run_commands(load_workflow()))
    assert 'echo "ORBI_HOME=$RUNNER_TEMP/orbi-home" >> "$GITHUB_ENV"' in commands, (
        "a step must export ORBI_HOME through $GITHUB_ENV"
    )


def test_job_budget_and_installation_token_scope():
    job = job_of(load_workflow())
    assert job.get("timeout-minutes") == BUDGET_MINUTES, (
        f"the run must finish inside the 45-minute budget (the App token "
        f"lives one hour), got: {job.get('timeout-minutes')!r}"
    )
    token = [
        step for step in steps_of(load_workflow())
        if str(step.get("uses", "")).startswith("actions/create-github-app-token")
    ]
    assert len(token) == 1, "exactly one installation-token step"
    config = token[0].get("with", {})
    assert config.get("app-id") == "${{ secrets.E2E_APP_ID }}"
    assert config.get("private-key") == "${{ secrets.E2E_APP_PRIVATE_KEY }}"
    assert config.get("owner") == "orbi-build"
    assert set(str(config.get("repositories", "")).split(",")) == {
        "orbi-e2e-linux", "orbi-e2e-macos",
    }, f"the token must be limited to the two task repositories, got: {config!r}"


def test_the_four_steps_are_separately_named():
    names = [str(step.get("name", "")) for step in steps_of(load_workflow())]
    for keyword in (
        "Install from this commit",
        "Set up Orbi",
        "Deliver one Issue",
        "Close the run's milestone",
    ):
        assert any(keyword in name for name in names), (
            f"a red run must name which step failed; {keyword!r} is missing "
            f"from {names!r}"
        )


def test_workflow_installs_a_gh_that_meets_the_setup_floor():
    # macos-15 currently ships gh 2.98.0 while orbi setup refuses anything
    # below 2.99.0 (Issue #2497), so the job must install the official release.
    commands = "\n".join(run_commands(load_workflow()))
    assert "cli/cli/releases/latest" in commands
    assert "gh_${version}_linux_amd64.tar.gz" in commands
    assert "gh_${version}_macOS_arm64.zip" in commands
    assert "$GITHUB_PATH" in commands


def runner_os_case_arms(text: str) -> list[str]:
    """Every arm of every `case "$RUNNER_OS-…"` block, in file order."""
    arms: list[str] = []
    in_case = False
    for line in text.splitlines():
        if not in_case:
            in_case = re.search(r'case\s+"\$RUNNER_OS-[^"]*"\s+in\b', line) is not None
            continue
        if re.match(r"^\s*esac\b", line):
            in_case = False
            continue
        match = re.match(r"^\s*([A-Za-z0-9_.*-]+)\)", line)
        if match:
            arms.append(match.group(1))
    return arms


def test_gh_install_case_arms_use_the_github_runner_os_names():
    # Issue #2556: GitHub sets RUNNER_OS to Linux / Windows / macOS — never
    # Darwin. The macOS arms said Darwin-ARM64 / Darwin-X64, so the hosted
    # macOS job fell into *) and failed with "unsupported runner: macOS-ARM64"
    # (run 46565153968) before the gh install completed.
    text = WORKFLOW_FILE.read_text(encoding="utf-8")
    arms = runner_os_case_arms(text)
    assert arms, 'the gh install must pick its asset with case "$RUNNER_OS-…"'
    assert {"macOS-ARM64", "macOS-X64"} <= set(arms), (
        f"the macOS arms must be the RUNNER_OS name, got: {arms!r}"
    )
    for arm in arms:
        if arm == "*":
            continue
        assert arm.startswith(("Linux-", "macOS-")), (
            f"case arm {arm!r} cannot match a GitHub runner: RUNNER_OS is "
            f"Linux, Windows or macOS, never Darwin; arms: {arms!r}"
        )
    assert '"Darwin"' not in text, (
        "RUNNER_OS is never Darwin: the comparisons must use macOS"
    )


def test_install_step_installs_this_commit_on_the_token_only_path():
    step = step_named(load_workflow(), "Install from this commit")
    command = str(step.get("run", ""))
    # The installer's own source path holds THIS commit, so install.sh keeps it.
    assert '"$ORBI_HOME/src"' in command
    assert '"$GITHUB_SHA"' in command
    assert "https://github.com/orbi-build/orbi.git" in command
    # The token-only transport: gh credential helper, no SSH URL anywhere.
    assert "gh auth login --hostname github.com --with-token" in command
    assert "gh auth setup-git" in command
    assert "git@github.com" not in WORKFLOW_FILE.read_text(encoding="utf-8"), (
        "a hosted runner has no SSH key: the workflow must never clone over SSH"
    )
    # The only pre-placed config is the example with the three required changes.
    assert 'cp "$ORBI_HOME/src/src/orbi/example_config.toml"' in command
    assert 'git_transport = "https"' in command
    assert "engine_source_track" in command and "sha:$GITHUB_SHA" in command
    for line in (
        'pi_provider = "deepseek"',
        'pi_model = "deepseek-flash"',
        'review_pi_provider = "deepseek"',
        'review_pi_model = "deepseek-flash"',
    ):
        assert line in command, f"the install step must select {line!r}"
    # The example's repository placeholders stay; the installer rewrites them.
    assert "source_repos =" not in command
    assert 'repo_dir = "' not in command
    # The task repository is cloned over HTTPS where the installer expects it.
    assert 'https://github.com/$TASK_REPO.git' in command
    assert '"$ORBI_HOME/repos/$TASK_REPO"' in command
    # The documented unattended form: this commit's install.sh, ORBI_TASK_REPO.
    assert "install.sh" in command
    assert "ORBI_TASK_REPO" in command
    assert "| ORBI_TASK_REPO=" in command or (
        '| ORBI_TASK_REPO="$2" bash' in command
    )


def test_setup_step_drives_ticks_itself_and_asserts_setup_ok():
    step = step_named(load_workflow(), "Set up Orbi")
    command = str(step.get("run", ""))
    assert "setup=ok" in command
    assert "systemctl --user disable --now" in command
    assert "launchctl disable" in command
    # The boundary every launchctl operation depends on is checked explicitly.
    prepare = "\n".join(run_commands(load_workflow()))
    assert 'launchctl print "gui/$(id -u)"' in prepare
    # The engine is driven tick by tick by the job.
    journey = step_named(load_workflow(), "Deliver one Issue")
    assert "timeout 1800 orbi" in str(journey.get("run", ""))


def test_journey_fails_on_blocked_states_and_the_45_minute_budget():
    command = str(step_named(load_workflow(), "Deliver one Issue").get("run", ""))
    assert "gh issue list --repo" in command and "--state open" in command
    assert "gh api" in command and "milestones" in command
    assert 'milestone="v0.${GITHUB_RUN_NUMBER}.0"' in command
    assert "--label ai-release" in command, "the release ticket must carry ai-release"
    assert "ai-blocked" in command
    assert "ai-needs-detail" in command
    assert "ai-merged" in command
    assert "gh release view" in command
    assert "SECONDS + 2400" in command, "the loop must enforce the run budget"


def test_close_milestone_step_is_deterministic():
    command = str(step_named(load_workflow(), "Close the run's milestone").get("run", ""))
    assert "milestones?state=all" in command
    assert "state=closed" in command


def test_no_step_swallows_a_failure():
    text = WORKFLOW_FILE.read_text(encoding="utf-8")
    assert "continue-on-error" not in text
    assert "|| true" not in text
    assert "|| echo" not in text


def test_docs_state_what_the_hosted_macos_job_proves_and_does_not():
    en = (REPO_ROOT / "docs" / "testing.mdx").read_text(encoding="utf-8")
    zh = (REPO_ROOT / "docs" / "zh" / "testing.mdx").read_text(encoding="utf-8")
    for text in (en, zh):
        assert "e2e-self-hosted.yml" in text, (
            "testing must name the self-hosted e2e workflow file"
        )
        assert "ubuntu-latest" in text and "macos-15" in text
        assert "launchd" in text
    assert "logged-in GUI session" in en, (
        "the EN page must state the real-Mac GUI boundary"
    )
    assert "real Mac hardware" in en
    assert "GUI 会话" in zh and "真实 Mac 硬件" in zh, (
        "the Chinese page must carry the same hosted-macOS boundary"
    )


# Issue #2559: one engine tick exiting non-zero must not end the job. A
# deployment's timer runs the next tick regardless; the job's verdict stays
# on the Issue labels, the release and the 45-minute budget. The test runs
# the delivery step's real script with a stubbed PATH: `orbi` fails once and
# then succeeds, `gh` only reports ai-merged/released after that success, and
# `timeout` is a pass-through (vanilla macOS has none, Issue #868).
TICK_STUB = """#!/bin/sh
state="$STUB_STATE"
if [ ! -f "$state/tick-failed" ]; then
  : > "$state/tick-failed"
  echo "stub engine tick failed (network)" >&2
  exit 1
fi
: > "$state/merged"
exit 0
"""

GH_STUB = """#!/bin/sh
state="$STUB_STATE"
case "$1 $2" in
  "issue list") exit 0 ;;
  "issue create")
    n=$(( $(cat "$state/creates" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$state/creates"
    echo "https://github.com/orbi-build/orbi-e2e-linux/issues/$((10 + n))"
    ;;
  "issue edit") exit 0 ;;
  "issue view")
    if [ "$3" = "11" ] && [ -f "$state/merged" ]; then
      echo ai-merged
    else
      echo ai-ready
    fi
    ;;
  "release view")
    [ -f "$state/merged" ] || exit 1
    ;;
  "api "*)
    case "$*" in
      *"state=all"*) exit 0 ;;
      *milestones*) echo 1 ;;
      *) exit 0 ;;
    esac
    ;;
  *) exit 1 ;;
esac
"""


def test_a_failed_tick_is_logged_and_the_loop_carries_on(tmp_path):
    command = str(step_named(load_workflow(), "Deliver one Issue").get("run", ""))
    stubs = tmp_path / "bin"
    stubs.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    (tmp_path / "home").mkdir()
    (stubs / "timeout").write_text('#!/bin/sh\nshift\nexec "$@"\n', encoding="utf-8")
    (stubs / "orbi").write_text(TICK_STUB, encoding="utf-8")
    (stubs / "gh").write_text(GH_STUB, encoding="utf-8")
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    script = tmp_path / "deliver.sh"
    script.write_text(command, encoding="utf-8")
    env = {
        **os.environ,
        "PATH": f"{stubs}{os.pathsep}{os.environ.get('PATH', '')}",
        # A throwaway HOME keeps a real ~/.local/bin/orbi from shadowing the stub.
        "HOME": str(tmp_path / "home"),
        "STUB_STATE": str(state),
        "TASK_REPO": "orbi-build/orbi-e2e-linux",
        "ORBI_HOME": str(tmp_path / "orbi-home"),
        "GITHUB_RUN_NUMBER": "2559",
        "GITHUB_RUN_ID": "1",
        "E2E_APP_TOKEN": "stub-token",
    }
    result = subprocess.run(
        ["/bin/bash", str(script)], env=env,
        capture_output=True, text=True, timeout=120,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, (
        f"a failing tick aborted the delivery loop: rc={result.returncode}, "
        f"output={output!r}"
    )
    assert "stub engine tick failed (network)" in output, (
        f"the failed tick's own output must stay in the log: {output!r}"
    )
    assert "tick exited 1" in output, (
        f"the failed tick's exit status must be logged: {output!r}"
    )
    assert (state / "merged").is_file(), (
        f"the loop never ran a second tick after the failure: {output!r}"
    )
    assert "e2e passed" in output, (
        f"the job's verdict must still come from the labels and release: {output!r}"
    )
