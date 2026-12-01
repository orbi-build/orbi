"""Regression tests for the GitHub Actions CI workflow (Issue #56).

The repository contract (AGENTS.md) says the full pytest suite must run
with the tiered coverage gate (Issue #234: whole repository line >= 95%
and branch >= 95% checked separately, changed Python code at 100%
line/branch). Until now that only happened on the local Runner machine.
The workflow in `.github/workflows/ci.yml` runs the same contract
remotely on every `pull_request` and `push` to `main`, so the gate is
visible on GitHub.

These tests fail when the workflow file is missing, when it stops
enforcing the contract (triggers, pinned Python, requirements install,
contract test commands, tiered coverage gate), or when it drifts into
the extras the Issue explicitly forbids (lint, matrix, cache). The
docs (docs/testing.mdx — the README homepage keeps only the summary
plus the link, Issue #241) must keep documenting what the remote CI is
and when it runs.
"""
import re
import tomllib
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_FILE = REPO_ROOT / ".github" / "workflows" / "ci.yml"
TEST_ENTRY = REPO_ROOT / "scripts" / "test"
PYPROJECT_FILE = REPO_ROOT / "pyproject.toml"
# Issue #1955: the Pi extension contract runs under Node's own runner. The
# positional argument is the test FILE glob — a bare directory is treated
# as a test file by Node 24 and fails there.
NODE_TEST_DIR = REPO_ROOT / "tests" / "js"
NODE_EXTENSION_TEST = "timeout 120 node --test tests/js/*.test.mjs"

# Issue #569: the repository carries NO local test chain — the CI
# environment declaration belongs to ci.yml (the Actions territory) and
# runs the contract commands directly.
CONTRACT_RUN = "coverage run --branch -m pytest tests/ -q"
CONTRACT_REPORT = "coverage report"


def load_workflow() -> dict:
    """Parse the workflow YAML; fail fast when it is missing or invalid."""
    assert WORKFLOW_FILE.is_file(), f"missing CI workflow: {WORKFLOW_FILE}"
    workflow = yaml.safe_load(WORKFLOW_FILE.read_text(encoding="utf-8"))
    assert isinstance(workflow, dict), "workflow file is not a YAML mapping"
    return workflow


def on_section(workflow: dict) -> dict:
    """The `on:` key (YAML 1.1 parses the bare word `on` as boolean True)."""
    section = workflow.get("on", workflow.get(True))
    assert isinstance(section, dict), "workflow has no `on:` trigger section"
    return section


def steps_of(workflow: dict) -> list[dict]:
    """All steps of the (single) job, flattened."""
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict) and jobs, "workflow has no jobs"
    flattened: list[dict] = []
    for job in jobs.values():
        assert isinstance(job, dict) and job.get("steps"), f"job without steps: {job!r}"
        flattened.extend(job["steps"])
    return flattened


def step_commands(steps: list[dict]) -> list[str]:
    """The shell commands of all steps (setup steps have no `run:`)."""
    return [
        str(step.get("run", "")).strip()
        for step in steps
        if step.get("run")
    ]


def test_repository_carries_no_local_test_entry_point():
    """Issue #569: the repository has no locally maintained test chain.
    How a contributor runs the tests is the contributor's business, not
    a repository contract; the CI environment declaration lives in
    ci.yml."""
    assert not TEST_ENTRY.exists(), (
        f"the local test chain must stay deleted: {TEST_ENTRY}"
    )
    project = tomllib.loads(PYPROJECT_FILE.read_text(encoding="utf-8"))
    assert "optional-dependencies" not in project["project"], (
        "the pyproject [test] extra existed only for the deleted "
        "scripts/test entry point (Issue #569)"
    )


def test_ci_workflow_exists_at_repository_root():
    assert WORKFLOW_FILE.is_file(), f"missing CI workflow: {WORKFLOW_FILE}"


def test_ci_workflow_runs_on_pull_request_and_push_to_main():
    section = on_section(load_workflow())
    assert "pull_request" in section, "CI must run on every pull_request"
    push = section.get("push")
    assert push is not None, "CI must run on push to the protected branch"
    assert push.get("branches") == ["main"], (
        f"push trigger must be limited to main, got: {push!r}"
    )


def test_ci_workflow_keeps_one_job_without_lint_matrix_or_cache():
    workflow = load_workflow()
    jobs = workflow["jobs"]
    assert len(jobs) == 1, f"KISS: exactly one job, got {len(jobs)}: {sorted(jobs)}"
    job = next(iter(jobs.values()))
    assert "strategy" not in job, "KISS: no test matrix"
    for step in job["steps"]:
        uses = str(step.get("uses", ""))
        assert "actions/cache" not in uses, "KISS: no cache step"
    for command in step_commands(steps_of(workflow)):
        assert not re.search(r"\b(ruff|flake8|pylint|bandit|lint)\b", command), (
            f"KISS: no lint in CI, got: {command!r}"
        )


def test_ci_workflow_checkout_fetches_all_tags_and_base_history():
    """The release docs tests (tests/test_docs_releases.py) verify every
    released tag's docs page against the REAL tag objects with `git
    rev-parse` / `git cat-file` against the checkout, and the default
    shallow checkout (fetch-depth: 1) runs `git fetch --no-tags`
    (verified against the official actions/checkout@v5 source:
    git-command-manager.ts), so the tag objects would be absent in the
    CI environment and the tests would fail with `could not get object
    info`. Issue #910 removed the full-history reconciliation tests
    (tests/test_release_v01.py), so `fetch-depth: 0` is gone;
    `fetch-tags: true` (official input: "Whether to fetch tags, even if
    fetch-depth > 0") fetches every tag ref shallowly — all the tag
    objects the tests read, no full history."""
    steps = steps_of(load_workflow())
    checkout = [
        step for step in steps
        if str(step.get("uses", "")).startswith("actions/checkout")
    ]
    assert checkout, "CI must check out the repository via actions/checkout"
    assert len(checkout) == 1, f"exactly one checkout step, got {len(checkout)}"
    with_options = checkout[0].get("with", {})
    assert str(with_options.get("fetch-tags")).lower() == "true", (
        "CI checkout must fetch all tags (fetch-tags: true) so the "
        f"annotated tag objects exist for the release docs tests, "
        f"got: {with_options!r}"
    )
    assert "fetch-depth" not in with_options or (
        str(with_options.get("fetch-depth")) != "0"
    ), (
        "Issue #910 removed the full-history reconciliation tests: the "
        f"checkout no longer needs fetch-depth: 0, got: {with_options!r}"
    )
    tag_fetches = [
        command for command in step_commands(steps)
        if "refs/tags/*:refs/tags/*" in command
    ]
    assert len(tag_fetches) == 1, (
        "CI must explicitly fetch tag refs for the release docs tests"
    )
    assert re.search(r"\btimeout\s+\d+\s+git fetch\b", tag_fetches[0]), (
        "the tag fetch must be bounded"
    )
    assert "--unshallow" in tag_fetches[0], (
        "the diff coverage gate requires the base ancestry"
    )
    assert "refs/heads/main:refs/remotes/origin/main" in tag_fetches[0], (
        "the diff coverage gate requires the origin/main base ref"
    )


def test_workflows_use_node_24_compatible_actions():
    workflow_dir = REPO_ROOT / ".github"
    workflow_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in workflow_dir.rglob("*")
        if path.is_file()
    )
    assert "actions/checkout@v4" not in workflow_text
    assert "actions/setup-python@v5" not in workflow_text
    assert "actions/checkout@v5" in workflow_text
    assert "actions/setup-python@v6" in workflow_text


def test_ci_workflow_pins_python_3_14_like_production():
    steps = steps_of(load_workflow())
    setup = [
        step for step in steps
        if str(step.get("uses", "")).startswith("actions/setup-python")
    ]
    assert setup, "CI must install Python via actions/setup-python"
    assert len(setup) == 1, f"exactly one setup-python step, got {len(setup)}"
    with_options = setup[0].get("with", {})
    assert str(with_options.get("python-version")) == "3.14", (
        f"CI must pin the production minor version 3.14, got: {with_options!r}"
    )


def test_ci_workflow_declares_its_own_environment_and_runs_the_contract():
    """Issue #569: CI is self-contained — the workflow installs its own
    toolchain (requirements + pytest/coverage/pyyaml) and runs the
    contract test command directly; no repository-owned script sits in
    between."""
    commands = step_commands(steps_of(load_workflow()))
    assert any(CONTRACT_RUN in command for command in commands), (
        f"CI must run the contract test command {CONTRACT_RUN!r}, "
        f"steps run: {commands!r}"
    )
    installs = [command for command in commands if "pip install" in command]
    assert any("-r requirements.txt" in command for command in installs), (
        "CI must install the declared requirements itself, "
        f"steps run: {commands!r}"
    )
    assert any(
        "pip install pytest coverage pyyaml" in command for command in installs
    ), (
        "CI must install its own test toolchain (pytest coverage pyyaml), "
        f"steps run: {commands!r}"
    )
    assert not any(
        command.strip() == "scripts/test" for command in commands
    ), f"CI must not delegate to the deleted local test chain, steps run: {commands!r}"


def test_ci_workflow_installs_the_cli_and_verifies_the_entry():
    """Issue #140: the CI gate includes a clean-environment install of
    the console script and a real entry check (`orbi --help` /
    `orbi --version`, exit 0) — the acceptance `orbi
    --help` in a clean environment is a permanent gate, not a one-time
    local check. The install must use the DOCUMENTED production flow
    (`uv tool install`, the uv-tool console script): it places the
    self-contained executable at the unit's ExecStart path
    (`~/.local/bin/orbi`), so the real `systemd-analyze --user
    verify` test resolves the unit's absolute ExecStart against the
    real executable on the runner (a plain `pip install .` would put
    the script in the venv bin, where the unit's %h path does not
    point)."""
    commands = step_commands(steps_of(load_workflow()))
    uv_installs = [
        command for command in commands
        if any(
            line.strip() == "python3 -m pip install uv"
            for line in command.splitlines()
        )
    ]
    assert uv_installs, (
        "CI must install uv (the documented CLI installer) in a clean "
        f"environment, steps run: {commands!r}"
    )
    cli_installs = [
        command for command in commands
        if any(
            line.lstrip().startswith("uv tool install")
            for line in command.splitlines()
        )
    ]
    assert cli_installs, (
        "CI must install the CLI with the documented `uv tool install` "
        f"flow, steps run: {commands!r}"
    )
    assert any(
        line.lstrip().startswith("uv tool install") and line.rstrip().endswith(" .")
        for command in cli_installs
        for line in command.splitlines()
    ), (
        "CI must install the CLI from the checkout (uv tool install .) "
        f"so the console script is built from the PEP 621 packaging, "
        f"steps run: {cli_installs!r}"
    )
    entry = [
        command for command in commands
        if "orbi --help" in command
    ]
    assert entry, (
        "CI must verify the installed CLI entry (orbi --help), "
        f"steps run: {commands!r}"
    )
    assert any(
        "orbi --version" in command for command in entry
    ), "CI must also check the version entry (orbi --version)"
    assert any(
        "~/.local/bin/orbi" in command for command in entry
    ), (
        "CI must verify the entry at the unit's ExecStart path "
        "(~/.local/bin/orbi), not a venv bin copy: "
        f"{entry!r}"
    )


def test_ci_workflow_installs_the_cli_editable_and_verifies_the_import_source():
    """Issue #152: the CI install is the REAL editable uv tool install
    (`--editable`: the tool env imports `orbi` from the
    checkout, the official local deployment) and the CI verifies the
    IMPORT SOURCE (`orbi.__file__` inside the checkout path) —
    a non-editable install would silently copy the source into
    site-packages and the ExecStartPre sync could never reach it."""
    commands = step_commands(steps_of(load_workflow()))
    editable_installs = [
        command for command in commands
        if any(
            line.lstrip().startswith("uv tool install")
            and "--editable" in line
            for line in command.splitlines()
        )
    ]
    assert editable_installs, (
        "CI must install the CLI with the EDITABLE uv tool install "
        "(uv tool install --editable), steps run: {commands!r}"
    )
    # The import-source verification: the tool env's python must report
    # `orbi.__file__` and the step must check it against the
    # checkout path (GITHUB_WORKSPACE).
    source_checks = [
        command for command in commands
        if "orbi.__file__" in command
    ]
    assert source_checks, (
        "CI must verify the editable import source "
        "(orbi.__file__), steps run: {commands!r}"
    )
    assert any(
        "GITHUB_WORKSPACE" in command for command in source_checks
    ), (
        "the import-source check must compare against the checkout "
        f"path (GITHUB_WORKSPACE), got: {source_checks!r}"
    )
    # The probe must run from a NEUTRAL cwd: `python -c` puts the cwd
    # first on sys.path, so run from the checkout the checkout's own
    # `orbi.py` shadows the tool env's import (editable finder
    # and site-packages alike) and the check would pass even for a
    # non-editable install (verified against a real non-editable
    # install). The probe line must `cd /` before the interpreter.
    probe_lines = [
        line
        for command in source_checks
        for line in command.splitlines()
        if "orbi.__file__" in line
    ]
    assert probe_lines, (
        f"no probe line for orbi.__file__ in: {source_checks!r}"
    )
    for line in probe_lines:
        assert "cd / &&" in line, (
            "the import-source probe must run from a neutral cwd "
            "(`cd / &&`), otherwise the checkout's own orbi.py "
            f"shadows the tool env's import and the check is a no-op: "
            f"{line!r}"
        )


def test_ci_workflow_runs_the_contract_test_command():
    commands = step_commands(steps_of(load_workflow()))
    assert any(CONTRACT_RUN in command for command in commands), (
        f"CI must run the contract test command {CONTRACT_RUN!r}, steps run: {commands!r}"
    )


def test_ci_workflow_builds_the_package_and_smokes_the_wheel():
    """Issue #163: the PyPI artifact shape is the WHEEL — CI builds the
    sdist+wheel on every PR/push and smoke-installs the wheel into a
    clean venv (never the source checkout): the entry works and the
    import source is site-packages. The tag-triggered publish.yml owns
    the full release pipeline on top of this."""
    commands = step_commands(steps_of(load_workflow()))
    assert any(
        re.search(r"python3 -m build\b", command) for command in commands
    ), f"CI must build the sdist and the wheel, steps run: {commands!r}"
    assert any("dist/*.whl" in command for command in commands), (
        f"CI must install the built WHEEL in a clean venv, steps run: {commands!r}"
    )
    assert any(
        "python3 -m venv" in command for command in commands
    ), "the wheel smoke runs in a clean venv, not the workflow environment"
    wheel_source_checks = [
        command for command in commands
        if "site-packages" in command
    ]
    assert wheel_source_checks, (
        "the wheel smoke must verify the import source is site-packages "
        f"(a clean environment never imports the checkout), steps run: {commands!r}"
    )


def test_ci_workflow_enforces_the_tiered_coverage_gate():
    """Issue #234: the CI gate is tiered — the whole repository keeps
    line >= 95% and branch >= 95% (tools/coverage_gate.py checks the two tiers
    SEPARATELY from the coverage JSON totals, never a merged single
    percentage), and the changed Python code keeps 100% line/branch
    (tools/diff_coverage_gate.py against origin/main; a doc-only PR has no
    changed Python and passes). The old --fail-under=100 gate checked
    only the merged percentage and is gone."""
    commands = step_commands(steps_of(load_workflow()))
    contract = commands
    global_gate = [
        command for command in contract
        if "tools/coverage_gate.py" in command
    ]
    assert global_gate, (
        "CI must enforce the tiered global gate (tools/coverage_gate.py: line "
        f">= 95% and branch >= 95% checked separately), steps run: "
        f"{commands!r}"
    )
    diff_gate = [
        command for command in contract
        if "tools/diff_coverage_gate.py origin/main" in command
    ]
    assert diff_gate, (
        "CI must enforce the changed-code gate (tools/diff_coverage_gate.py "
        f"origin/main: changed Python at 100% line/branch), steps run: "
        f"{commands!r}"
    )
    assert not any("--fail-under" in command for command in contract), (
        "CI must not keep the old --fail-under merged-percentage gate "
        f"(Issue #234), steps run: {commands!r}"
    )
    assert any(
        CONTRACT_REPORT in command and "--show-missing" in command
        for command in contract
    ), (
        "CI must keep the coverage report with --show-missing as "
        f"evidence (both real numbers), steps run: {commands!r}"
    )


def test_ci_workflow_runs_the_node_extension_test():
    """Issue #1955: the clarification gate's Pi extension is TypeScript the
    Pi runtime loads, so CI runs its contract with Node's own runner
    (`node --test tests/js/*.test.mjs`) — the coverage gate only sees
    Python. The validator (`typebox`) is pinned to the version Pi itself
    resolves and validates extension tool arguments with; an unpinned
    install would let a schema test pass against a different library than
    production."""
    commands = step_commands(steps_of(load_workflow()))
    # The exact command, never a bare directory argument: a loose match on
    # "node --test tests/js" passes while Node 24 treats that positional
    # path as a test FILE and fails with a module-not-found error for the
    # directory (its red CI run on the first head). The glob is what runs.
    assert NODE_EXTENSION_TEST in commands, (
        "CI must run the Node extension test over the test files, "
        f"steps run: {commands!r}"
    )
    assert list(NODE_TEST_DIR.glob("*.test.mjs")), (
        f"{NODE_TEST_DIR} must carry the extension test files"
    )
    assert any(
        re.search(r"\btypebox@[0-9]+\.[0-9]+\.[0-9]+\b", command)
        for command in commands
    ), (
        "the extension test validator must pin an exact typebox version, "
        f"steps run: {commands!r}"
    )


def test_ci_workflow_runs_the_mintlify_docs_build_smoke():
    """Issue #116: the docs build smoke runs in CI with the official
    Mintlify CLI — `mint validate` (strict build validation, non-zero
    exit on any warning or error) in the SAME single job (KISS: no
    second job, no cache, no matrix)."""
    commands = step_commands(steps_of(load_workflow()))
    assert any(
        re.search(r"npm (i|install)( -g)? mint\b", command) for command in commands
    ), (
        "CI must install the official Mintlify CLI (mint), "
        f"steps run: {commands!r}"
    )
    assert any(
        re.search(r"^mint validate$|\bmint validate\b", command) and "--" not in command
        for command in commands
    ), (
        "CI must run the Mintlify build smoke `mint validate`, "
        f"steps run: {commands!r}"
    )


def test_ci_workflow_pins_the_mintlify_cli_version():
    """Issue #744: the Mintlify CLI install pins an exact version. An
    unpinned `npm install -g mint` resolves the freshest manifest on
    every run; when Mintlify publishes, the manifest's sub-package
    versions race the registry replicas (2026-09-12: ETARGET on
    `@mintlify/link-rot@3.0.1345`, step 9 red after the full test step,
    every open PR red). A pin resolves a tree that propagated long ago
    and also blocks a genuinely broken release; upgrading is a
    deliberate one-line ci.yml change."""
    commands = step_commands(steps_of(load_workflow()))
    installs = [
        command for command in commands
        if re.search(r"npm (i|install)( -g)? mint\b", command)
    ]
    assert installs, (
        "CI must install the official Mintlify CLI (mint), "
        f"steps run: {commands!r}"
    )
    for command in installs:
        assert re.search(r"\bmint@[0-9]+\.[0-9]+\.[0-9]+\b", command), (
            "the Mintlify CLI install must pin an exact version "
            f"(npm install -g mint@<semver>, Issue #744), got: {command!r}"
        )


# Issue #1983: `mint@4.2.890` validates through @mintlify/previewing's
# `is-online@10` connectivity probe: three got requests raced under a
# `pTimeout`, and when the timeout fired it called `.cancel()` on every
# probe — got's p-cancelable throws "The `onCancel` handler was attached
# after the promise settled." for a probe that had already settled, inside
# the `.catch()` handler, so the throw is uncaught and kills the CLI
# (2026-10-28, run 40708890646: one slow probe on a GitHub runner). The
# newer @mintlify/previewing pulls no `is-online`/`got` probe at all: its
# own `local-preview/is-online.js` uses native `fetch` under an
# AbortController and `catch { return false }`, so a slow probe can no
# longer terminate the process. `mint@4.2.1157` is the pinned version of
# that fixed tree; the pin is a FLOOR (bumping further is the deliberate
# one-line change #744 describes, a downgrade comes back to the crash).
MINTLIFY_MIN_VERSION = (4, 2, 1157)


def test_ci_workflow_pins_the_mintlify_cli_without_the_fragile_connectivity_probe():
    """Issue #1983: the docs build smoke must not run a Mintlify CLI whose
    `validate` ships the p-cancelable/is-online probe that aborts the whole
    process when a connectivity probe is slow. A slow probe is runner
    weather, not a docs defect, and it turned `main` red."""
    commands = step_commands(steps_of(load_workflow()))
    installs = [
        command for command in commands
        if re.search(r"npm (i|install)( -g)? mint\b", command)
    ]
    assert installs, (
        "CI must install the official Mintlify CLI (mint), "
        f"steps run: {commands!r}"
    )
    for command in installs:
        match = re.search(r"\bmint@([0-9]+)\.([0-9]+)\.([0-9]+)\b", command)
        assert match, (
            "the Mintlify CLI install must pin an exact version "
            f"(npm install -g mint@<semver>, Issue #744), got: {command!r}"
        )
        pinned = tuple(int(part) for part in match.groups())
        assert pinned >= MINTLIFY_MIN_VERSION, (
            "the pinned Mintlify CLI must be at least "
            f"{'.'.join(str(part) for part in MINTLIFY_MIN_VERSION)}: older "
            "versions ship the is-online/got connectivity probe that crashes "
            f"`mint validate` on a slow probe (Issue #1983), got: {command!r}"
        )


def test_ci_workflow_runs_pinned_actionlint_on_the_workflows():
    """Issue #2554: a workflow file that uses the `runner` context in a
    job-level `env` does not parse — GitHub answers every dispatch with
    HTTP 422 and the schedule never starts a job, while a YAML/text check
    stays green. actionlint reports those context-availability errors, so
    the existing CI job pins it and runs it over .github/workflows/."""
    commands = "\n".join(step_commands(steps_of(load_workflow())))
    assert 'version="1.7.12"' in commands, (
        "the actionlint version must be pinned"
    )
    assert "actionlint/releases/download/v" in commands, (
        "the pinned actionlint release must be the official download"
    )
    assert (
        'timeout 120 "$RUNNER_TEMP/actionlint/actionlint" '
        '-shellcheck= -pyflakes=' in commands
    ), "CI must run the pinned actionlint over the workflow files"


def test_testing_documents_remote_ci():
    """Issue #241: the remote CI contract lives in docs/testing.mdx
    (the README homepage keeps only the summary plus the docs link):
    GitHub Actions runs the same contract on every pull request and
    every push to main, with the pinned Python 3.14."""
    testing = (REPO_ROOT / "docs" / "testing.mdx").read_text(encoding="utf-8")
    assert "GitHub Actions" in testing, "testing must name the remote CI"
    assert "pull_request" in testing, "testing must say CI runs on pull requests"
    assert re.search(r"push[^\n]*main|main[^\n]*push", testing), (
        "testing must say CI runs on push to main"
    )
    assert "3.14" in testing, "testing must document the pinned CI Python version"
