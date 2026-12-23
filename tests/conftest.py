"""Shared test fixtures for the Orbi suite.

The deployment preflights (Issue #158 CLI install refresh, Issue #103
unit drift, Issue #114 git transport) read the REAL machine state (the
tool env, the user unit directory, the checkout's ``origin`` remote,
SSH connectivity); the in-process dispatch tests use tmp repo_dirs
that carry no tool env, no ``systemd/`` templates and no git checkout,
so they run with all three preflights stubbed to a passing no-op by
default. The preflight tests and the wiring/e2e suites stub or
exercise the real checks explicitly (a ``monkeypatch`` always wins
over this default).
"""
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import orbi.journal as journal
import orbi.runner as runner
from orbi.gh_read_surface import SESSION_ENV
from external_guard import (
    ExternalCallGuard, assert_no_offline_sentinel_calls, mirror_installed_cli,
)
from seam import seam


def rendered_prompt(command: list[str]) -> str:
    """The system prompt Pi loads from one built argv (Issue #1634).

    `build_pi_command` hands Pi a PATH — the rendered prompt is written
    to `<session_dir>/system-prompt.md` because Linux caps one argv
    string at 131072 bytes — and Pi's own `resolvePromptInput` reads the
    file when the flag value is an existing path, falling back to the
    string itself when it is not. This helper mirrors that contract for
    the tests that inspect the prompt CONTENT.
    """
    value = command[command.index("--system-prompt") + 1]
    path = Path(value)
    return path.read_text(encoding="utf-8") if path.is_file() else value


def task_context(command: list[str]) -> str:
    """The task context Pi receives from one built argv (Issue #1997).

    The context travels as a FILE — one argv string is capped at 131072
    bytes (MAX_ARG_STRLEN) and a full Issue body passes that on its own —
    so the last argument is Pi's file form `@<path>`. This helper mirrors
    that contract for the tests that inspect the context CONTENT.
    """
    value = command[-1]
    return Path(value.removeprefix("@")).read_text(encoding="utf-8")


def git(repo: Path, *args: str) -> str:
    """The one fail-fast git scaffold for the smoke/e2e suites (Issue
    #908): a non-zero exit is an AssertionError carrying the rc, stdout
    and stderr, never a silent pass. Guarded by
    ``tests/test_suite_hygiene.py``."""
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"git {args} failed rc={result.returncode} "
            f"stdout={result.stdout.strip()} stderr={result.stderr.strip()}"
        )
    return result.stdout.strip()


@pytest.fixture(scope="session", autouse=True)
def offline_external_sentinel(tmp_path_factory):
    """An offline `gh` on PATH under a private HOME (Issue #2253).

    The seam guard refuses an unstubbed call before any process starts, but a
    bypass that calls `subprocess.run(["gh", ...])` directly would skip it.
    This sentinel owns the `gh` name for the whole session: a bypass runs a
    script that records its argv and exits 127, and the session fails when the
    log is non-empty. The private HOME means even an absolute-path bypass of
    that name finds no stored login.

    Tests that install their own fake executables prepend their directory to
    `os.environ["PATH"]`, so their fake still wins over this one.
    """
    patch = pytest.MonkeyPatch()
    bin_dir = tmp_path_factory.mktemp("offline-bin")
    home = tmp_path_factory.mktemp("offline-home")
    log = bin_dir.parent / "external-calls.log"
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> {shlex.quote(str(log))}\n"
        "exit 127\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    # The private HOME carries no gh config, so even an absolute-path bypass
    # of the sentinel name finds no stored login. The systemd template tests
    # verify the unit against the installed CLI at ~/.local/bin/orbi, so the
    # private HOME mirrors that one executable (Issue #2253).
    mirror_installed_cli(home, shutil.which("orbi"))
    patch.setenv(
        "PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
    )
    patch.setenv("HOME", str(home))
    yield SimpleNamespace(bin_dir=bin_dir, home=home, log=log, gh=gh)
    patch.undo()
    assert_no_offline_sentinel_calls(log)


@pytest.fixture(autouse=True)
def _refuse_unstubbed_external_commands(monkeypatch, tmp_path_factory):
    """Refuse an unstubbed `gh`/network Git call at the seam (Issue #2253).

    Every GitHub read and write funnels through `orbi.journal.run_command`;
    so does every network Git operation. This autouse fixture wraps that one
    seam for each test, so a test whose stub no longer matches the call path
    (or a test that never stubbed a read) fails with the command named and no
    process started. The teardown check catches a call the code under test
    swallowed, which would otherwise let the test pass.
    """
    guard = ExternalCallGuard(
        seam.run_command, temp_root=tmp_path_factory.getbasetemp(),
    )
    # The suite itself frequently runs inside a delivery session, where the
    # seam refuses GitHub writes (Issue #2572). The tests' own fake gh
    # paths below the seam are not session writes, so the marker is cleared
    # for every test; the boundary's own test sets it explicitly.
    monkeypatch.delenv(SESSION_ENV, raising=False)
    monkeypatch.setattr(seam, "run_command", guard.run)
    yield guard
    guard.assert_no_unexpected_calls()


@pytest.fixture
def allow_external_commands(_refuse_unstubbed_external_commands):
    """Opt one test into real process execution (Issue #2253).

    Only a test that exercises the subprocess boundary itself — a fake
    executable on PATH, a local bare repository — uses this. A test that
    merely forgot to stub the read/write under test must fail instead.
    """
    with _refuse_unstubbed_external_commands.allowed():
        yield


@pytest.fixture(autouse=True)
def _default_cli_install_preflight(monkeypatch):
    """Default: the editable CLI install refresh (Issue #158) is a
    no-op that reports "unchanged" — the in-process dispatch tests use
    tmp repo_dirs that carry no tool env, and the real `uv tool
    install` must never run in them. The refresh's own tests and the
    wiring tests stub or exercise it explicitly (a ``monkeypatch``
    always wins over this default). The seam fan-out already reaches
    every module that binds `refresh_cli_install` (`orbi.runner`,
    `orbi.release_run`), so one patch covers the call each makes
    (Issue #2009)."""
    monkeypatch.setattr(seam, "refresh_cli_install", lambda *a, **k: "unchanged",
    )


@pytest.fixture(autouse=True)
def _default_unit_drift_preflight(monkeypatch):
    """Default: the unit drift preflight passes (no-op)."""
    monkeypatch.setattr(runner, "check_unit_drift", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _default_transport_preflight(monkeypatch):
    """Default: the git transport preflight passes (no-op)."""
    monkeypatch.setattr(runner, "check_transport", lambda *a, **k: {})


@pytest.fixture(autouse=True)
def _default_runner_source_preflight(monkeypatch):
    """Default: the runner source freshness gate (Issue #525) passes.

    The in-process dispatch tests run inside THIS worktree, whose HEAD
    is a task branch — exactly the scene the real gate must reject — so
    the gate's own tests stub or exercise it explicitly (a
    `monkeypatch` always wins over this default).

    Issue #1650: the gate lives in `orbi.runner_source` and the tick
    holds the module object, so the stub patches THAT module's global —
    the binding `main()` actually reads."""
    import orbi.runner_source as runner_source

    monkeypatch.setattr(
        runner_source, "check_runner_source_freshness", lambda *a, **k: {},
    )


@pytest.fixture(autouse=True)
def _default_health_check_preflight(monkeypatch):
    """Default: the tick-start self-health check (Issue #266) is a no-op.

    The in-process dispatch tests use tmp repo_dirs and strict
    `run_command` fakes that reject anything but their own traffic; the
    health check's own tests (`tests/test_runner_health.py`) and the
    wiring tests exercise it explicitly (a `monkeypatch` always wins over
    this default)."""
    import orbi.runner_health as runner_health

    monkeypatch.setattr(
        runner_health, "run_health_check", lambda *a, **k: [],
    )


@pytest.fixture(autouse=True)
def _default_storage_capacity(monkeypatch):
    """Default: the worktree filesystem measures healthy free space.

    The preflight capacity gate and the pressure-reclaim branch (Issue
    #2759) read the REAL host filesystem with `os.statvfs`; the
    in-process dispatch tests use tmp repo_dirs and must not depend on how
    much free space the machine running the suite has (a disk-tight host
    would otherwise trip the hold and fail every tick test). The storage
    policy tests patch `os.statvfs` or `measure_capacity` themselves —
    a test-level `monkeypatch` always wins over this default."""
    import orbi.storage_capacity as storage_capacity

    class _Healthy:
        f_bsize = 4096
        f_frsize = 4096
        f_bavail = (100 * 1024 * 1024 * 1024) // 4096
        f_files = 10_000_000
        f_ffree = 10_000_000
        f_favail = 10_000_000

    monkeypatch.setattr(
        storage_capacity.os, "statvfs", lambda path: _Healthy(),
    )


@pytest.fixture(autouse=True)
def _no_open_tick_reads():
    """Default: a test starts OUTSIDE a tick's shared-read scope.

    `tick_reads.begin` makes one tick answer every caller from one read of
    a repository's `.github/orbi.toml` and of its `ai-blocked` state
    (Issue #2218), and the scope is a module global. A test process runs
    many ticks, so a test that opened it — or called `runner.main`,
    through `_preflight` — must not decide what the next test reads.
    `tick_reads.end` is the scope's own boundary, so no test writes the
    module's internals.
    """
    from orbi import tick_reads

    tick_reads.end()
    yield
    tick_reads.end()


@pytest.fixture(autouse=True)
def _reset_notify_binding(monkeypatch, tmp_path):
    """Default: unbind Telegram notification state between tests.

    `notify.tick_start` binds one tick's config and bot token in module
    globals (Issue #1673), so a test that bound a live configuration
    would otherwise make every later label test read a title or reach an
    endpoint. The reset is the adapter's own entry point — a tick with no
    chat id — so no test writes `notify` internals (Issue #1698); a
    test-level `monkeypatch` still wins over it."""
    from tests.fakes.telegram import reset_notify_state

    reset_notify_state(monkeypatch, tmp_path)


@pytest.fixture
def systemd_scheduler(monkeypatch):
    """Pin `scheduler.detect()` to the systemd impl on any host.

    The deployment/health suites contract the SYSTEMD behavior over
    systemd-shaped fixtures (fake `run_command`, tmp unit dirs). Left
    to the running platform, a macOS host dispatches to the launchd
    impl (Issue #849) and the same fixtures miss its plist template.
    `detect(system)` is the documented override seam, and `detect` is
    bound only in `orbi.scheduler` (every consumer reads the module
    attribute), so one patch here pins install/drift/doctor/setup/
    health checks alike. The launchd impl keeps its own explicit tests
    (`tests/fakes/launchd.py`); a test-level `monkeypatch` always wins
    over this pin.
    """
    from orbi import scheduler

    real_detect = scheduler.detect
    monkeypatch.setattr(
        scheduler, "detect", lambda system=None: real_detect("Linux"),
    )


@pytest.fixture(autouse=True)
def bind_run_id():
    """Bind the journal run id through its public setters (Issue #1865).

    A test that needs a tick's run id bound — the `[run_id]` prefix on
    every journal line, a run marker in a comment — calls
    ``bind_run_id("a1b2c3d4")``; ``bind_run_id(None)`` unbinds. The
    binding goes through `journal.set_run_id` / `journal.clear_run_id`,
    never the private `journal._CURRENT_RUN_ID` global: the patch
    ratchet counts a test that writes an orbi global as internal
    coupling, and the public setters are the contract the Runner itself
    uses.

    The fixture is autouse because it also owns the isolation: whatever
    was bound when the test started is restored when it ends, so a test
    (or a fake helper) that binds a run id cannot decide what the next
    module's journal lines look like — Issue #1647 was that leak, patched
    file by file before this fixture existed.
    """
    previous = journal.current_run_id()
    # Capture the public setters at setup (Issue #1882). A test may patch
    # `seam.set_run_id`, which fans the fake out to `journal.set_run_id`,
    # and pytest tears this fixture down BEFORE it undoes `monkeypatch`:
    # reading the module attribute here would call the test's fake and
    # leave the test's binding in place. The captured originals still
    # write the real binding through the public API.
    set_run_id = journal.set_run_id
    clear_run_id = journal.clear_run_id

    def bind(value: str | None) -> None:
        if value is None:
            clear_run_id()
        else:
            set_run_id(value)

    yield bind
    # Restore through the same entry: both branches are exercised by the
    # call sites above, so the fixture adds no uncovered branch.
    bind(previous)


@pytest.fixture
def permissions(monkeypatch):
    """Author login -> repository permission for the trust gates.

    Issue #1806: a comment is trusted — and an in-ticket command accepted
    — from the repository permission GitHub reports for its author, so a
    test that needs a maintainer grants one here. An ungranted login reads
    as `"none"` (GitHub's answer for a user with no access), so nothing
    is trusted by accident. The authenticated identity is pinned to a bot
    nobody's comment names, so the own-account fallback of
    `comment_is_trusted` stays out of these tests (a test that exercises
    it patches the login itself, which wins over this default).
    """
    grants: dict[str, str] = {}
    monkeypatch.setattr(
        seam, "repository_permission",
        lambda login, *, repo: grants.get(login, "none"),
    )
    monkeypatch.setattr(seam, "authenticated_github_login",
                        lambda: "orbi-bot[bot]")
    return grants
