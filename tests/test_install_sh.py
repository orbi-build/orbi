"""The install.sh platform gate (Issue #849).

The installer is the FIRST user path on a new machine: on macOS it must
require ``launchctl`` (present by default), on Linux ``systemctl``; on a
machine with neither scheduler it must fail with an honest
platform-limitation message carrying the issue link — never the old
opaque ``required command missing: systemctl``. The tests run the real
script with a stubbed PATH (no network, no real clone), so the gate
logic is exercised exactly as a user's shell would.
"""
import fcntl
import os
import pty
import shlex
import shutil
import subprocess
import sys
import termios
import tomllib
from pathlib import Path

import pytest

from conftest import git

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "install.sh"

ISSUE_URL = "https://github.com/orbi-build/orbi/issues/849"

# The coreutils the script needs beyond the stubs, symlinked into the
# stub PATH so no real systemctl/launchctl can leak in through the
# host PATH. Each tool is resolved on the HOST (`shutil.which`): macOS
# keeps mkdir/rm/cp/cat/chmod in /bin while Linux's merged /usr puts
# them in /usr/bin — the old hardcoded /usr/bin link dangled on a Mac
# and install.sh died with an opaque 127 at the first direct call
# (evidenced on the hosted runner, Issue #894). `timeout` is never
# symlinked: a vanilla macOS (and the hosted runner, Issue #868) has
# none, and the stub dir always carries the bounded-exec stub below
# instead, on every host.
CORE_TOOLS = (
    "mkdir", "sed", "grep", "mktemp", "rm", "cp", "cat", "uname",
    "chmod",
)
TIMEOUT_STUB = "#!/bin/sh\nshift\nexec \"$@\"\n"


def make_stub_dir(
    tmp_path: Path, stubs: dict[str, str], without: tuple[str, ...] = (),
    link_extra: tuple[str, ...] = (),
) -> Path:
    """One PATH entry: stub scripts win, host tools are symlinks.

    ``link_extra`` names host tools beyond ``CORE_TOOLS`` that a scene
    needs for real (``git`` in the install -> setup flow, Issue #2494):
    the stub PATH replaces the host PATH, so an unlinked tool would be
    the opaque ``127: command not found`` inside install.sh.
    """
    bin_dir = tmp_path / "stubbin"
    bin_dir.mkdir()
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(0o755)
    for tool in dict.fromkeys(CORE_TOOLS + tuple(link_extra)):
        if tool in stubs or tool in without:
            continue  # a stub with this name wins (e.g. the uname shim)
        host = shutil.which(tool)
        if host is None:
            pytest.fail(
                f"core tool {tool!r} not found on the host PATH: the "
                "stub dir would carry a dangling symlink"
            )
        (bin_dir / tool).symlink_to(host)
    if "timeout" not in stubs and "timeout" not in without:
        stub = bin_dir / "timeout"
        stub.write_text(TIMEOUT_STUB, encoding="utf-8")
        stub.chmod(0o755)
    return bin_dir


def run_install(
    tmp_path: Path, bin_dir: Path, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "PATH": str(bin_dir),
        "ORBI_HOME": str(tmp_path / "orbi-home"),
        **(env_extra or {}),
    }
    return subprocess.run(
        ["/bin/bash", str(INSTALL_SH)],
        env=env, capture_output=True, text=True, timeout=60,
    )


# The Pi step contract (Issue #1080). Pi is the uv-shaped case: a single
# user-scope CLI the installer provides when missing. Node is its engine
# and stays the user's prerequisite (the way gh is), floor 22.19.0 —
# verified against the real npm registry on 2026-09-18:
# `engines = { node: '>=22.19.0' }` for @earendil-works/pi-coding-agent.
PI_INSTALL_CMD = "npm install -g --ignore-scripts @earendil-works/pi-coding-agent"
PI_REPO_URL = "https://github.com/earendil-works/pi"
NODE_FLOOR = "22.19.0"
NODE_INSTALL_URL = "https://nodejs.org/en/download"


def npm_stub(args_file: Path, global_prefix: Path, fallback_bin: Path) -> str:
    """npm as the Pi step meets it (Issue #2493).

    `npm prefix -g` prints `global_prefix` (the documented source of
    the global prefix, npm-prefix(1)); every install call is logged and,
    like a real npm, links a working `pi` into the install's bin: the
    `--prefix` value's `bin/` when one is given, else `fallback_bin`
    (the PATH entry a plain global install already links into).
    """
    return (
        "#!/bin/sh\n"
        f'if [ "$1" = prefix ] && [ "$2" = -g ]; then'
        f" echo {global_prefix}; exit 0; fi\n"
        f'printf "%s\\n" "$@" > {args_file}\n'
        "prefix=\n"
        "prev=\n"
        'for arg in "$@"; do\n'
        '  [ "$prev" = --prefix ] && prefix=$arg\n'
        "  prev=$arg\n"
        "done\n"
        "bin=\n"
        'if [ -n "$prefix" ]; then\n'
        '  mkdir -p "$prefix/bin"\n'
        '  bin="$prefix/bin"\n'
        "else\n"
        f"  bin={fallback_bin}\n"
        "fi\n"
        "printf '#!/bin/sh\\nexit 0\\n' > \"$bin/pi\"\n"
        'chmod 755 "$bin/pi"\n'
        "exit 0\n"
    )


def pass_stubs() -> dict[str, str]:
    """The commands before the scheduler gate must be present."""
    return {
        "git": "#!/bin/sh\nexit 0\n",
        "gh": "#!/bin/sh\nexit 0\n",
        "curl": "#!/bin/sh\nexit 0\n",
        "uv": "#!/bin/sh\nexit 0\n",
        # The installer provides pi itself (Issue #1080): a working
        # `pi --version` is the skip condition, so the pre-existing
        # scheduler/clone tests carry the stub to keep walking past it.
        "pi": "#!/bin/sh\nexit 0\n",
    }


def test_linux_without_systemctl_reports_platform_limitation(tmp_path):
    # The acceptance scene: a LINUX machine (the uname shim pins the
    # platform — the real `uname` would make this scene host-dependent)
    # with NO systemctl on the machine.
    stubs = pass_stubs()
    stubs["uname"] = "#!/bin/sh\necho Linux\n"
    bin_dir = make_stub_dir(tmp_path, stubs)
    result = run_install(tmp_path, bin_dir)
    assert result.returncode == 1
    assert "systemctl" in result.stderr
    assert "launchd" in result.stderr and "macOS" in result.stderr
    assert ISSUE_URL in result.stderr
    # The old opaque message must not come back.
    assert "required command missing: systemctl" not in result.stderr


def test_macos_without_launchctl_reports_platform_limitation(tmp_path):
    stubs = pass_stubs()
    stubs["uname"] = "#!/bin/sh\necho Darwin\n"
    bin_dir = make_stub_dir(tmp_path, stubs)
    result = run_install(tmp_path, bin_dir)
    assert result.returncode == 1
    assert "launchctl" in result.stderr
    assert ISSUE_URL in result.stderr


def test_macos_with_launchctl_passes_the_scheduler_gate(tmp_path):
    # uname says Darwin, launchctl exists: the gate must pass and the
    # install must move on to the NEXT step (the git clone, stubbed to
    # leave a marker and fail fast — never a real network clone).
    marker = tmp_path / "git-reached"
    stubs = pass_stubs()
    stubs["uname"] = "#!/bin/sh\necho Darwin\n"
    stubs["launchctl"] = "#!/bin/sh\nexit 0\n"
    stubs["git"] = (
        "#!/bin/sh\n"
        f"echo reached > {marker}\n"
        "echo 'stub: clone step (out of scope)' >&2\n"
        "exit 1\n"
    )
    bin_dir = make_stub_dir(tmp_path, stubs)
    result = run_install(tmp_path, bin_dir)
    # A missing marker is an INSTALLER failure scene: the message carries
    # the captured rc/stdout/stderr so the log shows where the walk died.
    assert marker.exists(), (
        f"the installer never reached the clone step: "
        f"rc={result.returncode} stdout={result.stdout!r} "
        f"stderr={result.stderr!r} "
        f"stub_dir={sorted(p.name for p in bin_dir.iterdir())!r}"
    )
    assert marker.read_text().strip() == "reached"
    # The scheduler gate said nothing: no platform-limitation output.
    assert ISSUE_URL not in result.stderr
    assert "required command missing" not in result.stderr


def test_unsupported_platform_names_the_limitation(tmp_path):
    stubs = pass_stubs()
    stubs["uname"] = "#!/bin/sh\necho FreeBSD\n"
    bin_dir = make_stub_dir(tmp_path, stubs)
    result = run_install(tmp_path, bin_dir)
    assert result.returncode == 1
    assert "FreeBSD" in result.stderr
    assert ISSUE_URL in result.stderr


def test_macos_without_timeout_reaches_the_clone_step(tmp_path):
    # Issue #868: a vanilla macOS PATH has no coreutils `timeout`
    # (Homebrew installs it as gtimeout) and no `uv` — uv is exactly
    # what this script installs. After the launchctl gate the install
    # must walk the uv-install branch (the first timed steps) and reach
    # the clone step: `timeout: command not found` under set -e must
    # never surface. HOME is redirected so the stub installer's uv
    # lands in the redirected ~/.local/bin, like the real installer.
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    marker = tmp_path / "git-reached"
    stubs = {
        "uname": "#!/bin/sh\necho Darwin\n",
        "launchctl": "#!/bin/sh\nexit 0\n",
        "gh": "#!/bin/sh\nexit 0\n",
        "curl": "#!/bin/sh\nexit 0\n",
        # A working pi skips the Pi step (Issue #1080) — this scene is
        # about the timeout walk, not the Pi gate.
        "pi": "#!/bin/sh\nexit 0\n",
        # The stub installer provides uv the way the real one does.
        "sh": (
            "#!/bin/sh\n"
            "printf '#!/bin/sh\\nexit 0\\n' > \"$HOME/.local/bin/uv\"\n"
            "chmod 755 \"$HOME/.local/bin/uv\"\n"
            "exit 0\n"
        ),
        "git": (
            "#!/bin/sh\n"
            f"echo reached > {marker}\n"
            "exit 1\n"
        ),
        # No uv on PATH (it gets installed) and, via `without`, no timeout.
    }
    bin_dir = make_stub_dir(tmp_path, stubs, without=("timeout",))
    env = {
        **os.environ,
        "PATH": str(bin_dir),
        "ORBI_HOME": str(tmp_path / "orbi-home"),
        "HOME": str(home),
    }
    result = subprocess.run(
        ["/bin/bash", str(INSTALL_SH)],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert marker.exists(), (
        f"the installer never reached the clone step: "
        f"rc={result.returncode} stdout={result.stdout!r} "
        f"stderr={result.stderr!r} "
        f"stub_dir={sorted(p.name for p in bin_dir.iterdir())!r}"
    )
    assert marker.read_text().strip() == "reached"
    assert "command not found" not in result.stderr


# The task-pool checkout (Issue #322). The Orbi checkout is the
# deployment home; `orbi setup` requires `repo_dir` to be a clone of the
# first configured source repo. The installer used to write the user's
# repository into `source_repos` and leave `repo_dir = "."`, so setup
# ended `origin remote repo mismatch` for every repository except
# orbi-build/orbi (reproduced on a clean Ubuntu 24.04 VM, 2026-11-16).
EXAMPLE_CONFIG = REPO_ROOT / "src" / "orbi" / "example_config.toml"
GIT_CLONE_STUB = """#!/bin/sh
echo "$*" >> "{log}"
[ "$1" = clone ] || exit 0
[ "$2" != git@github.com:acme/broken.git ] || exit 128
mkdir -p "$3/.git"
case "$2" in
  *orbi-build/orbi.git)
    mkdir -p "$3/src/orbi"
    cp "{example}" "$3/src/orbi/example_config.toml" ;;
esac
"""
ORBI_SETUP_STUB = '#!/bin/sh\necho "$*" > "{marker}"\n'


def spawn_install(
    env: dict[str, str], typed: str | None, *, timeout: int = 60,
) -> subprocess.CompletedProcess:
    """Run the real script with a controlling terminal that types
    `typed`: the repository prompt reads /dev/tty, never stdin. With
    `typed=None` the script gets a new session and no terminal at all.

    The ONE implementation of the pty dance for every typed scene: the
    input is written to the master side before the prompt prints (a pty
    buffers it) and the child becomes the terminal's foreground group.
    """
    master, slave = pty.openpty()
    try:
        process = subprocess.Popen(
            ["/bin/bash", str(INSTALL_SH)],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, start_new_session=True,
            preexec_fn=None if typed is None else (
                lambda: fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
            ),
        )
        os.write(master, (typed or "").encode())
        stdout, stderr = process.communicate(timeout=timeout)
    finally:
        os.close(master)
        os.close(slave)
    return subprocess.CompletedProcess(
        process.args, process.returncode, stdout, stderr,
    )


def run_piped_install(
    env: dict[str, str], task_repo: str, *, timeout: int = 60,
) -> subprocess.CompletedProcess:
    """Run the documented unattended form literally:

        printf '' | ORBI_TASK_REPO=OWNER/REPO bash install.sh

    The variable sits on `bash`, never on the command before the pipe.
    `start_new_session=True` detaches the controlling terminal, so the
    script has no /dev/tty to open — a tty read fails instead of hanging.
    """
    pipeline = (
        f"printf '' | ORBI_TASK_REPO={shlex.quote(task_repo)} "
        f"bash {shlex.quote(str(INSTALL_SH))}"
    )
    return subprocess.run(
        ["/bin/bash", "-c", pipeline], env=env,
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
        timeout=timeout, start_new_session=True,
    )


def install_flow_harness(tmp_path: Path):
    """The stubbed clone/setup contract of the repository-collection
    scenes: the environment, the installed home, the clone log and the
    setup marker. The scheduler stub pins Linux like the typed scenes do;
    `orbi setup` itself is stubbed here, so these scenes are
    platform-independent."""
    home = tmp_path / "home"
    home.mkdir()
    git_log = tmp_path / "git.log"
    setup_marker = tmp_path / "setup-ran"
    stubs = {
        **pass_stubs(),
        "uname": "#!/bin/sh\necho Linux\n",
        "systemctl": "#!/bin/sh\nexit 0\n",
        "git": GIT_CLONE_STUB.format(log=git_log, example=EXAMPLE_CONFIG),
        "orbi": ORBI_SETUP_STUB.format(marker=setup_marker),
    }
    # The documented form runs `bash` from PATH: the stub PATH replaces
    # the host PATH, so the real bash is linked in beside the stubs.
    bin_dir = make_stub_dir(tmp_path, stubs, link_extra=("bash",))
    orbi_home = tmp_path / "orbi-home"
    env = {
        **os.environ,
        "PATH": str(bin_dir),
        "ORBI_HOME": str(orbi_home),
        "HOME": str(home),
    }
    return env, orbi_home, git_log, setup_marker


def flow_result(result, orbi_home, git_log, setup_marker):
    clones = [
        line.split()[1:] for line in git_log.read_text().splitlines()
        if line.startswith("clone ")
    ]
    return result.returncode, result.stderr, orbi_home, clones, setup_marker


def run_install_at_a_terminal(tmp_path: Path, typed: str | None):
    """`spawn_install` with the stubbed clone/setup contract."""
    env, orbi_home, git_log, setup_marker = install_flow_harness(tmp_path)
    return flow_result(
        spawn_install(env, typed), orbi_home, git_log, setup_marker,
    )


def run_install_with_task_repo_env(tmp_path: Path, task_repo: str):
    """The unattended form with the stubbed clone/setup contract."""
    env, orbi_home, git_log, setup_marker = install_flow_harness(tmp_path)
    return flow_result(
        run_piped_install(env, task_repo),
        orbi_home, git_log, setup_marker,
    )


# Typing into the pty hangs on the hosted macos-15 runner: `read
# </dev/tty` never returns, even when the input is typed after the prompt
# or the child takes the terminal's foreground group (PR #2483, cause not
# yet found). These scenes fake a Linux host (`uname`, `systemctl`
# stubs), so Linux CI keeps them authoritative.
_typed_terminal_linux_only = pytest.mark.skipif(
    sys.platform == "darwin",
    reason="typed input on a pty hangs on hosted macOS (PR #2483); "
           "these scenes fake a Linux host",
)


@_typed_terminal_linux_only
def test_the_task_pool_repository_gets_its_own_checkout(tmp_path):
    returncode, stderr, orbi_home, clones, setup_marker = (
        run_install_at_a_terminal(tmp_path, "acme/widgets\n")
    )
    assert returncode == 0, stderr
    task_checkout = orbi_home / "repos" / "acme" / "widgets"
    assert clones == [
        ["git@github.com:orbi-build/orbi.git", str(orbi_home / "src")],
        ["git@github.com:acme/widgets.git", str(task_checkout)],
    ]
    config = (orbi_home / "src" / "orbi.toml").read_text(encoding="utf-8")
    lines = config.splitlines()
    assert '  "acme/widgets",' in lines
    assert "OWNER/" not in config.split("\nrepo_dir", 1)[0]
    assert f'repo_dir = "{task_checkout}"' in lines
    assert f'deploy_home = "{orbi_home / "src"}"' in lines
    assert f'workspace_root = "{orbi_home / "repos" / "acme"}"' in lines
    assert 'repo_dir = "."' not in lines
    assert setup_marker.read_text().strip() == "setup"


def test_the_task_pool_repository_can_come_from_the_environment(tmp_path):
    # Issue #2525: the unattended form `printf '' | ORBI_TASK_REPO=... bash`
    # has no controlling terminal. The installer must do exactly what the
    # typed answer does — clone the task-pool repository into the same
    # path, rewrite the same orbi.toml lines, run setup — and never open
    # /dev/tty.
    returncode, stderr, orbi_home, clones, setup_marker = (
        run_install_with_task_repo_env(tmp_path, "acme/widgets")
    )
    assert returncode == 0, stderr
    assert "/dev/tty" not in stderr
    task_checkout = orbi_home / "repos" / "acme" / "widgets"
    assert clones == [
        ["git@github.com:orbi-build/orbi.git", str(orbi_home / "src")],
        ["git@github.com:acme/widgets.git", str(task_checkout)],
    ]
    config = (orbi_home / "src" / "orbi.toml").read_text(encoding="utf-8")
    lines = config.splitlines()
    assert '  "acme/widgets",' in lines
    assert "OWNER/" not in config.split("\nrepo_dir", 1)[0]
    assert f'repo_dir = "{task_checkout}"' in lines
    assert f'deploy_home = "{orbi_home / "src"}"' in lines
    assert f'workspace_root = "{orbi_home / "repos" / "acme"}"' in lines
    assert 'repo_dir = "."' not in lines
    assert setup_marker.read_text().strip() == "setup"


def test_an_invalid_task_repo_from_the_environment_fails_like_typed(tmp_path):
    # Acceptance 2: the same validation, message and exit code as the
    # typed path — before any task-pool clone and before setup.
    returncode, stderr, orbi_home, clones, setup_marker = (
        run_install_with_task_repo_env(tmp_path, "acme")
    )
    assert returncode == 1
    assert "orbi install: invalid GitHub repository: acme" in stderr
    assert "/dev/tty" not in stderr
    assert clones == [
        ["git@github.com:orbi-build/orbi.git", str(orbi_home / "src")],
    ]
    config = (orbi_home / "src" / "orbi.toml").read_text(encoding="utf-8")
    assert "OWNER/PILOT-REPO" in config
    assert not setup_marker.exists()


@_typed_terminal_linux_only
def test_a_failed_task_pool_clone_leaves_the_prompt_for_the_next_run(tmp_path):
    returncode, _stderr, orbi_home, clones, setup_marker = (
        run_install_at_a_terminal(tmp_path, "acme/broken\n")
    )
    assert returncode == 128
    assert clones[-1][0] == "git@github.com:acme/broken.git"
    config = (orbi_home / "src" / "orbi.toml").read_text(encoding="utf-8")
    assert "OWNER/PILOT-REPO" in config
    assert not setup_marker.exists()


def test_no_terminal_names_the_terminal_instead_of_a_raw_open_error(tmp_path):
    # Issue #322: `[ -r /dev/tty ]` only reads the device node's
    # permission bits, which are world-readable with or without a
    # controlling terminal, so the guard never fired and the prompt died
    # with bash's own `/dev/tty: No such device or address`.
    returncode, stderr, orbi_home, _clones, setup_marker = (
        run_install_at_a_terminal(tmp_path, None)
    )
    assert returncode == 1
    assert (
        "orbi install: cannot collect the GitHub repository without a "
        "terminal" in stderr
    )
    assert "/dev/tty:" not in stderr
    assert "GitHub task-pool repository" not in stderr
    config = (orbi_home / "src" / "orbi.toml").read_text(encoding="utf-8")
    assert "OWNER/PILOT-REPO" in config
    assert not setup_marker.exists()


def test_sed_in_place_uses_the_bsd_compatible_form():
    # Issue #868: BSD sed (macOS) requires a backup suffix right after
    # -i; the bare GNU form `sed -i "s#…"` makes BSD sed treat the
    # config file as the sed script, so the placeholder edit fails. The
    # portable form is `sed -i.bak … file && rm -f file.bak` — locked here.
    body = INSTALL_SH.read_text(encoding="utf-8")
    assert 'sed -i "' not in body
    assert "sed -i.bak" in body
    assert "rm -f orbi.toml.bak" in body


# ---------------------------------------------------------------------------
# The Pi step (Issue #1080). Pi is the uv-shaped case: the installer
# provides it when missing and names the prerequisite when it cannot.
# The behavioral tests run the real script on the stub PATH above, so a
# "reachable clone" marker doubles as the proof that the Pi step let the
# flow through (the Pi step sits before the clone, and the clone is the
# first step after it that the stubs stop).
# ---------------------------------------------------------------------------


def test_install_sh_declares_the_pi_step_contract():
    # Acceptance 5: the Pi install command string is present, the Node
    # floor 22.19.0 appears with a comparison, and the Pi step precedes
    # the `uv tool install` line. Text contract — no network.
    body = INSTALL_SH.read_text(encoding="utf-8")
    assert PI_INSTALL_CMD in body
    assert f'"{NODE_FLOOR}"' in body, (
        f"the Node floor {NODE_FLOOR} must appear as a quoted constant"
    )
    assert " -lt " in body, (
        "the floor must be enforced by a numeric comparison (the "
        "equal and above branches are behavior-locked by the "
        "exact-floor and above-floor tests)"
    )
    assert body.index(PI_INSTALL_CMD) < body.index("uv tool install"), (
        "the Pi step must precede the `uv tool install` line"
    )
    # Issue #2493: which prefix a global install writes into is read from
    # npm itself (npm-prefix(1)), never guessed from a path.
    assert "npm prefix -g" in body, (
        "the writable-prefix decision must come from `npm prefix -g`"
    )


def reached_clone_stubs(
    tmp_path: Path, extra: dict[str, str], with_pi: bool = False
) -> tuple[dict, Path]:
    """pass_stubs (pi removed unless with_pi), plus a git stub marking
    the clone step.

    The platform is pinned to a Linux host WITH systemd (the same uname
    shim pattern as the scheduler-gate tests) so the walk to the clone
    never depends on the machine running the tests.
    """
    marker = tmp_path / "git-reached"
    stubs = pass_stubs()
    if not with_pi:
        del stubs["pi"]  # the caller decides whether pi exists
    stubs["uname"] = "#!/bin/sh\necho Linux\n"
    stubs["systemctl"] = "#!/bin/sh\nexit 0\n"
    stubs["git"] = (
        "#!/bin/sh\n"
        f"echo reached > {marker}\n"
        "exit 1\n"
    )
    stubs.update(extra)
    return stubs, marker


def test_pi_step_skipped_when_pi_already_executes(tmp_path):
    # Acceptance 4: reruns stay idempotent — a working `pi --version`
    # prints a skip line and npm is never invoked.
    npm_called = tmp_path / "npm-called"
    stubs, marker = reached_clone_stubs(
        tmp_path, {"npm": f"#!/bin/sh\necho called > {npm_called}\nexit 1\n"},
        with_pi=True,
    )
    bin_dir = make_stub_dir(tmp_path, stubs)
    result = run_install(tmp_path, bin_dir)
    assert marker.exists(), (
        f"the installer never passed the Pi step: rc={result.returncode} "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert "skip" in result.stderr
    assert not npm_called.exists(), "a working pi must not invoke npm"


def test_pi_installed_with_npm_when_missing(tmp_path):
    # Acceptance 1: pi absent → the exact npm command → re-verified
    # `pi --version` → the flow continues to the clone. node here is
    # ABOVE the floor (26.8.1), covering the greater-than branch of the
    # version gate; the exact-floor case has its own test below. The
    # global prefix is writable (nvm/Homebrew/nodejs.org tarball), so the
    # command stays the plain global one (Issue #2493 acceptance 2).
    stubs, marker = reached_clone_stubs(tmp_path, {})
    stubs["node"] = "#!/bin/sh\necho v26.8.1\n"
    npm_args = tmp_path / "npm-args"
    global_prefix = tmp_path / "global-prefix"
    global_prefix.mkdir()
    bin_dir = tmp_path / "stubbin"
    stubs["npm"] = npm_stub(npm_args, global_prefix, bin_dir)
    bin_dir = make_stub_dir(tmp_path, stubs)
    result = run_install(tmp_path, bin_dir)
    assert marker.exists(), (
        f"the installer never passed the Pi step: rc={result.returncode} "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    args = npm_args.read_text(encoding="utf-8")
    # `npm` itself is argv[0] and never part of "$@" — the tokens that
    # matter are the install flags and the package.
    for token in ("install", "-g", "--ignore-scripts",
                  "@earendil-works/pi-coding-agent"):
        assert token in args, f"npm must be called with {token!r}, got {args!r}"
    assert "--prefix" not in args, (
        f"a writable global prefix keeps today's command, got {args!r}"
    )


def test_node_at_the_exact_floor_passes_the_gate(tmp_path):
    # v22.19.0 itself satisfies `>= 22.19.0`: the gate must let the
    # install through to npm (the equality branch of the comparison).
    # The npm stub provides pi so the flow continues to the clone.
    npm_args = tmp_path / "npm-args"
    global_prefix = tmp_path / "global-prefix"
    global_prefix.mkdir()
    stubs, marker = reached_clone_stubs(tmp_path, {})
    bin_dir = tmp_path / "stubbin"
    stubs["node"] = f"#!/bin/sh\necho v{NODE_FLOOR}\n"
    stubs["npm"] = npm_stub(npm_args, global_prefix, bin_dir)
    bin_dir = make_stub_dir(tmp_path, stubs)
    result = run_install(tmp_path, bin_dir)
    assert marker.exists(), (
        f"node at the exact floor was rejected: rc={result.returncode} "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert npm_args.exists(), "npm must be invoked at the exact floor"
    assert ".npm-global" not in result.stderr, (
        "a writable global prefix must not trigger the fallback message"
    )


def test_node_missing_stops_before_any_configuration(tmp_path):
    # Acceptance 2 + the failure path: no node → named exit carrying the
    # floor and the official Node link; the clone (and everything after
    # it, up to the unit-enabling setup) never runs.
    stubs, marker = reached_clone_stubs(tmp_path, {})
    bin_dir = make_stub_dir(tmp_path, stubs)
    result = run_install(tmp_path, bin_dir)
    assert result.returncode == 1
    assert "node" in result.stderr
    assert NODE_FLOOR in result.stderr
    assert NODE_INSTALL_URL in result.stderr
    assert not marker.exists(), "a missing node must stop before the clone"


def test_node_too_old_prints_found_and_required_versions(tmp_path):
    # The debian:trixie scene: distro node 20 installs Pi without error
    # and every later pi call crashes. The gate must exit with BOTH
    # versions before anything is configured.
    stubs, marker = reached_clone_stubs(
        tmp_path, {"node": "#!/bin/sh\necho v20.19.0\n"}
    )
    bin_dir = make_stub_dir(tmp_path, stubs)
    result = run_install(tmp_path, bin_dir)
    assert result.returncode == 1
    assert "20.19.0" in result.stderr, "the found version must be printed"
    assert NODE_FLOOR in result.stderr, "the required version must be printed"
    assert NODE_INSTALL_URL in result.stderr
    assert not marker.exists()


def test_npm_missing_names_npm_and_the_pi_repository(tmp_path):
    # Acceptance 3: npm absent → exit naming npm and the Pi repository
    # link, never a package-manager install attempt.
    stubs, marker = reached_clone_stubs(
        tmp_path, {"node": f"#!/bin/sh\necho v{NODE_FLOOR}\n"}
    )
    bin_dir = make_stub_dir(tmp_path, stubs)
    result = run_install(tmp_path, bin_dir)
    assert result.returncode == 1
    assert "npm" in result.stderr
    assert PI_REPO_URL in result.stderr
    assert not marker.exists()


def test_pi_install_failure_fails_fast_before_the_clone(tmp_path):
    # Acceptance 1's re-verify: an npm "success" that does not produce a
    # working `pi --version` must stop the install (the Debian Node-20
    # trap installs fine and crashes on every call — the re-verify is
    # the guard), not walk into the clone with a broken agent.
    stubs, marker = reached_clone_stubs(
        tmp_path,
        {
            "node": f"#!/bin/sh\necho v{NODE_FLOOR}\n",
            "npm": "#!/bin/sh\nexit 0\n",  # "succeeds", no working pi
        },
    )
    bin_dir = make_stub_dir(tmp_path, stubs)
    result = run_install(tmp_path, bin_dir)
    assert result.returncode == 1
    assert "pi --version" in result.stderr
    assert PI_REPO_URL in result.stderr
    assert not marker.exists()


def test_pi_install_falls_back_to_a_user_prefix_when_the_global_prefix_is_not_writable(
    tmp_path,
):
    # Issue #2493 acceptance 1, the Ubuntu 24.04 scene: Node comes from
    # the distribution, so the npm global prefix belongs to root and
    # today's `npm install -g` stops the whole install with
    # `EACCES ... mkdir '/usr/local/lib/node_modules/@earendil-works'`.
    # The installer must install Pi into ~/.npm-global, make that bin
    # reachable for the rest of the run, and print the one profile line —
    # never with sudo.
    home = tmp_path / "home"
    home.mkdir()
    # A prefix nobody can write: `[ -w ]` is false for a missing path
    # even when the tests run as root (it needs the path to exist), so
    # the scene is deterministic on every CI host.
    root_owned_prefix = tmp_path / "root-owned-prefix"
    sudo_called = tmp_path / "sudo-called"
    npm_args = tmp_path / "npm-args"
    stubs, marker = reached_clone_stubs(tmp_path, {})
    stubs["node"] = "#!/bin/sh\necho v26.8.1\n"
    stubs["sudo"] = f"#!/bin/sh\necho called > {sudo_called}\nexit 1\n"
    # The fallback bin is NOT on PATH: the re-verified `pi --version`
    # passes only if the installer exported the user-owned prefix.
    stubs["npm"] = npm_stub(npm_args, root_owned_prefix, tmp_path / "system-bin")
    bin_dir = make_stub_dir(tmp_path, stubs)
    result = run_install(tmp_path, bin_dir, {"HOME": str(home)})
    user_prefix = home / ".npm-global"
    assert marker.exists(), (
        f"the installer never passed the Pi step: rc={result.returncode} "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    args = npm_args.read_text(encoding="utf-8").split()
    assert args[:3] == ["install", "-g", "--prefix"], (
        f"the fallback must install under an explicit prefix, got {args!r}"
    )
    assert str(user_prefix) in args, (
        f"the fallback prefix must be the user-owned {user_prefix}, got {args!r}"
    )
    assert "@earendil-works/pi-coding-agent" in args
    assert str(root_owned_prefix) in result.stderr, (
        "the message must name the prefix that is not writable"
    )
    assert f'export PATH="{user_prefix}/bin:$PATH"' in result.stderr, (
        f"the profile line must be printed, got {result.stderr!r}"
    )
    assert "shell profile" in result.stderr
    assert not sudo_called.exists(), "npm is never run with sudo"


@pytest.mark.parametrize("name", ["install.sh"])
def test_install_script_exists(name):
    assert INSTALL_SH.is_file()


def test_the_e2e_stubs_follow_the_platform_under_test():
    # The real-setup scene must run setup's OWN platform branch: macOS
    # CI needs launchctl (the launchd path), Linux needs the systemd
    # stubs, and neither fakes `uname` since scheduler.detect reads
    # platform.system() in-process.
    linux = install_e2e_stubs("linux")
    assert "systemctl" in linux and "loginctl" in linux
    assert "launchctl" not in linux
    darwin = install_e2e_stubs("darwin")
    assert "launchctl" in darwin
    assert "systemctl" not in darwin and "loginctl" not in darwin
    for stubs in (linux, darwin):
        assert "uname" not in stubs


def test_docs_show_the_unattended_installer_form():
    # Acceptance 5: both getting-started pages document the one-line
    # unattended form next to the interactive one.
    for page in ("getting-started.mdx", "zh/getting-started.mdx"):
        text = (REPO_ROOT / "docs" / page).read_text(encoding="utf-8")
        assert "ORBI_TASK_REPO=OWNER/REPO bash" in text, page
        assert "ORBI_TASK_REPO" in text, page


def test_make_stub_dir_fails_loudly_when_the_host_lacks_a_core_tool(
        tmp_path, monkeypatch):
    # A host without one of the core tools must fail the sandbox setup
    # LOUDLY — a dangling symlink would only surface later as an
    # opaque `127: command not found` inside install.sh (the hosted
    # macOS /bin vs /usr/bin scene, Issue #894).
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(pytest.fail.Exception, match="core tool 'mkdir'"):
        make_stub_dir(tmp_path, pass_stubs())


# ---------------------------------------------------------------------------
# The real install -> setup flow (Issue #2494). The installer's own tests
# stopped at the branches they stubbed and `orbi setup` was tested apart, so
# the two sides together were never run: from early September to 2026-11-29
# install.sh wrote `repo_dir = "."` and the real setup ended
# `origin remote repo mismatch` for every task-pool repository except
# orbi-build/orbi (#322, fixed by #2483). This scene runs the REAL setup
# install.sh calls, against a task-pool repository that is not Orbi's, with
# no secrets: the network and GitHub stay local (a bare repo reached through
# a `url.<base>.insteadOf` rewrite — git-config(1), the repository's e2e
# mechanism — plus the `gh` stub below).
# ---------------------------------------------------------------------------

E2E_TASK_REPO = "acme/widgets"

# The stub `uv` cannot perform the editable tool install offline, so `orbi`
# is the REAL console entry the install produces, started through the
# documented direct-execution form (`python -m orbi.cli`) with the installed
# checkout's `src/` on PYTHONPATH: the setup code under test is the one in
# the checkout install.sh cloned, exactly like the editable tool install.
E2E_ORBI_STUB = (
    "#!/bin/sh\n"
    'exec {python} -m orbi.cli "$@"\n'
)

# The setup's GitHub reads and writes, answered locally: `gh --version`
# reports a gh above the documented minimum (Issue #2497), `gh repo view`
# reports the task-pool repo with a write permission, `gh label list`
# reports no labels (so the alignment creates the platform set) and
# `gh label create` accepts every write. (Verified against the calls
# setup_checks/setup_config make: --version, auth status, repo view
# --json, label list --json, label create --force.)
E2E_GH_STUB = """#!/bin/sh
case "$1 $2" in
  "--version "*) echo 'gh version 2.104.0 (2025-05-01)' ;;
  "auth status") exit 0 ;;
  "repo view") echo '{"nameWithOwner":"acme/widgets","viewerPermission":"ADMIN","defaultBranchRef":{"name":"main"}}' ;;
  "label list") echo '[]' ;;
  "label create") exit 0 ;;
esac
exit 0
"""

# The systemd user-bus answers the real setup reads: the session probe
# (`show -p LoadState`), the deployment guard (`FragmentPath`), the
# instance report (`list-timers`, `is-enabled`, `ActiveState`) and the
# idempotent install (`daemon-reload`, `enable`/`disable`) — which writes
# into $ORBI_UNIT_DIR, never the user's real unit directory.
E2E_SYSTEMCTL_STUB = """#!/bin/sh
case "$*" in
  *"show -p LoadState"*) echo not-found ;;
  *FragmentPath*) printf '' ;;
  *list-timers*) printf '' ;;
  *is-enabled*) echo enabled ;;
  *ActiveState*) echo active ;;
esac
exit 0
"""

# The launchd side of setup (macOS CI): every launchctl query the adapter
# makes (the gui-domain probe, print-disabled, the per-instance print,
# enable and bootstrap) answers successfully. A `print` with no
# `state =` line is the adapter's "not loaded yet" answer, so the setup
# walks its own enable + bootstrap path without touching a real launchd.
E2E_LAUNCHCTL_STUB = "#!/bin/sh\nexit 0\n"


def make_task_pool_and_orbi_remotes(tmp_path: Path) -> Path:
    """The local GitHub the flow talks to; returns the data-plane root.

    - <root>/orbi-build/orbi.git: a bare repo whose commit is a copy of
      THIS working tree (run artifacts and `.git` excluded), so the `orbi`
      the installer installs is the code under test — not a stale clone of
      some other checkout.
    - <root>/acme/widgets.git: the task-pool repository (NOT Orbi's),
      one commit on `main`.
    """
    work = tmp_path / "orbi-source"
    shutil.copytree(
        REPO_ROOT, work, symlinks=True,
        ignore=shutil.ignore_patterns(
            ".git", ".orbi", ".worktrees", ".pi-session", "node_modules",
            "__pycache__", "dist", "build", ".pytest_cache",
        ),
    )
    git(work, "init", "--quiet", "--initial-branch=main")
    git(work, "add", "-A")
    git(work, "-c", "user.email=install@test.local",
        "-c", "user.name=Orbi install", "commit", "--quiet", "-m",
        "the Orbi source under test")
    remotes = tmp_path / "remotes"
    orbi_bare = remotes / "orbi-build" / "orbi.git"
    orbi_bare.parent.mkdir(parents=True)
    git(tmp_path, "clone", "--bare", "--quiet", str(work), str(orbi_bare))

    task_bare = remotes / "acme" / "widgets.git"
    task_bare.parent.mkdir(parents=True)
    git(tmp_path, "init", "--quiet", "--bare", "--initial-branch=main",
        str(task_bare))
    seed = tmp_path / "task-pool-seed"
    git(tmp_path, "init", "--quiet", "--initial-branch=main", str(seed))
    (seed / "README.md").write_text("# widgets\n", encoding="utf-8")
    git(seed, "add", "-A")
    git(seed, "-c", "user.email=install@test.local",
        "-c", "user.name=Orbi install", "commit", "--quiet", "-m",
        "the task-pool repository's first commit")
    git(seed, "push", "--quiet", str(task_bare), "main")
    return remotes


def install_e2e_stubs(platform: str | None = None) -> dict[str, str]:
    """Every outside command of the install -> setup flow, stubbed or
    local: the real `git`/`uname` are linked from the host by
    `make_stub_dir`. The scheduler stub follows the platform the test
    runs on (setup detects it with `platform.system()`), so macOS CI
    exercises the launchd setup path instead of a faked Linux one.
    `platform` is the test seam for both branches on any host."""
    platform = platform or sys.platform
    stubs = {
        "gh": E2E_GH_STUB,
        "curl": "#!/bin/sh\nexit 0\n",
        "uv": "#!/bin/sh\nexit 0\n",
        "pi": "#!/bin/sh\nexit 0\n",
        "orbi": E2E_ORBI_STUB.format(python=shlex.quote(sys.executable)),
    }
    if platform == "darwin":
        stubs["launchctl"] = E2E_LAUNCHCTL_STUB
    else:
        stubs["systemctl"] = E2E_SYSTEMCTL_STUB
        stubs["loginctl"] = "#!/bin/sh\necho Linger=yes\n"
    return stubs


def test_the_real_setup_accepts_a_non_orbi_task_pool_repository(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    orbi_home = tmp_path / "orbi-home"
    remotes = make_task_pool_and_orbi_remotes(tmp_path)
    # The data plane for the real `git@github.com:` URLs install.sh clones
    # from and setup fetches: git-config(1) `url.<base>.insteadOf` rewrites
    # them onto the local bare repos — no network, no SSH key.
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        f'[url "{remotes.as_uri()}/"]\n\tinsteadOf = git@github.com:\n',
        encoding="utf-8",
    )
    bin_dir = make_stub_dir(
        tmp_path, install_e2e_stubs(), link_extra=("git", "bash"),
    )
    env = {
        **os.environ,
        "PATH": str(bin_dir),
        "HOME": str(home),
        "ORBI_HOME": str(orbi_home),
        "GIT_CONFIG_GLOBAL": str(gitconfig),
        # The unit install lands in a temp dir (the documented
        # ORBI_UNIT_DIR seam): the host's real user units are untouched.
        "ORBI_UNIT_DIR": str(tmp_path / "units"),
        # `orbi` runs the checkout install.sh installed (see E2E_ORBI_STUB).
        "PYTHONPATH": str(orbi_home / "src" / "src"),
    }
    # A Runner host exports its own deployment config; the flow under test
    # must read the config install.sh WROTE, never the caller's.
    env.pop("ORBI_CONFIG", None)
    # The unattended form from the Issue, literally: the variable sits on
    # bash, there is no controlling terminal, and the real `orbi setup`
    # runs without /dev/tty as stdin.
    result = run_piped_install(env, E2E_TASK_REPO, timeout=180)
    # The failure message carries what the user saw: a regression reports
    # `setup_failed reason=... origin remote repo mismatch` here.
    assert result.returncode == 0, (
        "install.sh + the real `orbi setup` failed for a non-Orbi "
        f"task-pool repository: rc={result.returncode} "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert "setup=ok" in result.stdout, result.stdout
    assert "setup_failed" not in result.stderr, result.stderr
    task_checkout = orbi_home / "repos" / "acme" / "widgets"
    config = tomllib.loads(
        (orbi_home / "src" / "orbi.toml").read_text(encoding="utf-8"),
    )
    assert config["source_repos"] == [E2E_TASK_REPO]
    assert Path(config["repo_dir"]) == task_checkout
    assert Path(config["deploy_home"]) == orbi_home / "src"
    assert (task_checkout / "README.md").is_file(), (
        "the task-pool checkout must be a real clone of the task repository"
    )
    # The check that used to fail (the #322 scene) ran against the TASK
    # checkout: setup fetched acme/widgets' origin/main there.
    checkout_lines = [
        line for line in result.stdout.splitlines()
        if line.startswith("checkout=")
    ]
    assert checkout_lines, f"setup printed no checkout line: {result.stdout!r}"
    assert f"remote_url=git@github.com:{E2E_TASK_REPO}.git" in checkout_lines[0]
    assert "base_fresh=true" in checkout_lines[0]
