"""Host configuration parsing and validation.

This module deliberately has no dependency on the delivery runner.
"""
from __future__ import annotations

import json
import math
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from orbi import engine_source, language, user_summary
from orbi.pilot_slots import slot_dir_for
# `repository_config_path` / `load_repo_policy` live in `orbi.repo_config`
# (the module that owns the policy file); the path resolver stays
# re-exported here for the modules that resolve it through the config.
from orbi.repo_config import REPO_CONFIG_PATH, repository_config_path
from orbi.scheduler_units import MAX_RUNNER_INSTANCES
from orbi.worktree_retention import (
    KEEP_FAILED_WORKTREES,
    WORKTREE_RETAIN_HOURS,
    load_keep_failed_worktrees,
    load_worktree_retain_hours,
)

ISSUE_COMMENTS_LIMIT = 200

# The Pi executable every session starts when `pi_executable` is unset
# (Issue #2182). The ONE validity rule for the key is
# :func:`read_pi_executable` (Issue #2188).
PI_EXECUTABLE_DEFAULT = "pi"

# Pi model-wait tuning and the release gate waits: defined once here,
# because this module defaults them and `orbi.pi_process` / `orbi.release`
# read them (Issue #2576). Their runtime rationale lives with them.
PI_MODEL_WAIT_DEAD_SECONDS = 1800.0
PI_MODEL_WAIT_PROBE_SECONDS = 60.0
RELEASE_CI_WAIT_SECONDS = 1800
RELEASE_DELIVERIES_WAIT_SECONDS = 1800
# Supported `version_file` declaration values: the ecosystem metadata
# files the release bump writes plus `none`, validated here.
RELEASE_VERSION_FILE_OPTIONS = (
    "pyproject.toml", "package.json", "pom.xml", "build.gradle",
    "build.gradle.kts", "gradle.properties", "Cargo.toml",
    "composer.json", "pubspec.yaml", "none",
)


def _config_path(value: str, base: Path) -> Path:
    path = Path(os.path.expandvars(os.path.expanduser(value)))
    return (path if path.is_absolute() else base / path).resolve()


def _prompt_config_path(value: str, base: Path, legacy_name: str) -> Path:
    """Resolve a prompt path, retaining explicit legacy basename configs."""
    path = _config_path(value, base)
    if Path(value).as_posix() == legacy_name and not path.exists():
        migrated = _config_path(f"prompts/{legacy_name}", base)
        if migrated.exists():
            return migrated
    return path


def _load_deploy_env_file(deploy_home: Path) -> None:
    """Merge `<deploy_home>/.orbi/env` into the process environment.

    The documented env-file-first flow (getting-started step 4) writes the
    provider key to this gitignored file, and the installed unit loads it
    via `EnvironmentFile` at service start — the CLI process does not, so
    `orbi setup` and friends must read it themselves or the documented
    step 4 -> 5 flow fails verbatim. Plain systemd EnvironmentFile syntax:
    `KEY=VALUE` lines, optional `export ` prefix, matching single/double
    quotes stripped, blank lines and `#` comments skipped. A variable
    already exported in the shell wins (`setdefault`): the shell export is
    the documented override for manual ticks. A missing file is a no-op
    (a keyless local server needs no env file at all); a line without `=`
    is a misconfiguration and fails fast.
    """
    env_file = deploy_home / ".orbi" / "env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export "):]
        if "=" not in stripped:
            raise ValueError(
                f"malformed line in env file {env_file}: {stripped!r} "
                "(expected KEY=VALUE)"
            )
        name, value = stripped.split("=", 1)
        name = name.strip()
        value = value.strip()
        if (
            len(value) >= 2
            and value[0] == value[-1]
            and value[0] in ('"', "'")
        ):
            value = value[1:-1]
        os.environ.setdefault(name, value)


@dataclass(frozen=True)
class RunnerConfig:
    """The typed host configuration.

    :func:`load_config` is the ONLY constructor from raw TOML; derived
    instances (the per-run values and the repository-policy overlay) are
    produced with :func:`dataclasses.replace`, never by re-assembly.
    Every module consumes it through attribute access. Fields the host
    config does not carry carry the same defaults the former bare dict's
    ``config.get(key, default)`` fallbacks used, so a hand-built (test)
    config keeps the exact pre-#790 behavior.
    """

    # Per-run delivery values, bound by the tick/process_issue with
    # `replace` right before the implementer/review session runs; ""
    # is the unbound placeholder (never read before the binding).
    run_id: str = ""
    base_sha: str = ""
    # Repository-policy overlay: written only by
    # `repo_config.resolve_policy` — `dispatch_label` is a
    # repository-declared key with no host equivalent.
    repo_context_files: tuple[str, ...] = ()
    dispatch_label: str | None = None
    # Host config (load_config output). The Path fields and the two
    # string identity fields below carry placeholder defaults ("." /
    # "main" / "ssh") ONLY so a hand-built partial config stays
    # constructible: load_config — the sole real constructor — sets every
    # one of them explicitly, and a path that reads a field a hand-built
    # config never set failed with a KeyError before #790.
    config_path: Path = Path(".")
    source_repos: tuple[str, ...] = ()
    repo_dir: Path = Path(".")
    deploy_home: Path = Path(".")
    unit_name: str | None = None
    health_alert_repo: str | None = None
    workspace_root: Path = Path(".")
    prompt: Path = Path(".")
    prompt_review: Path = Path(".")
    skills: tuple[Path, ...] = ()
    context_files: tuple[Path, ...] = ()
    base_branch: str = "main"
    git_transport: str = "ssh"
    engine_source_track: str | None = None
    active_milestone: str | None = None
    auto_next_milestone: bool = True
    # ``/milestone`` release-ticket generation: the version file the release
    # state machine bumps. Host-only (a repository policy cannot route a
    # release), absent -> detected in the repository -> when detection finds
    # none the release-ticket step fails with a receipt naming the fix instead
    # of guessing ``pyproject.toml``.
    version_file: str | None = None
    max_concurrency: int = 1
    allow_stale_runner: bool = False
    human_review_gate: bool = False
    # The weekly delivery-insights timer (Issue #2609): ``orbi setup``
    # installs it with the deployment's unit prefix when true (the
    # default, so a self-hosted deployment runs insights weekly with no
    # extra setup) and installs none - disabling and removing a previous
    # one - when false (Orbi Cloud schedules its runs itself).
    insights_timer: bool = True
    # Telegram notifications (Issue #1673): ON when `telegram_chat_id` is
    # set. `ORBI_TELEGRAM_BOT_TOKEN` lives in `<deploy_home>/.orbi/env`,
    # never here; the message language is the host-level
    # `message_language` (#1660), read by `notify` when it is present.
    telegram_chat_id: str | None = None
    # The message language of Orbi's own comments (Issue #1660), validated
    # to `zh`/`en` by `load_config`. `resolve_policy` replaces it with the
    # repository's explicit `.github/orbi.toml` value when the file
    # declares one; absent everywhere -> "en".
    message_language: str = language.DEFAULT_LANGUAGE
    attribution_footer: bool = True
    attribution_link: str = "https://github.com/orbi-build/orbi"
    # The operator's ONE optional project status page (Issue #1826):
    # a fixed HTTPS URL published unchanged in the run's task
    # notifications. `load_config` validates it; an absent value is the
    # normal GitHub-only case and an invalid one is ignored with a safe
    # warning, so this value never gates a delivery.
    status_url: str | None = None
    # The GitHub App installation id of this deployment (Issue #1918): the
    # page an account owner approves a newly requested permission on.
    installation_id: int | None = None
    slot_dir: Path | None = None
    # The Pi executable every session starts (Issue #2182): a command
    # name on PATH or an absolute path, e.g. `pi-bolt`. Host-only.
    pi_executable: str = PI_EXECUTABLE_DEFAULT
    pi_provider: str | None = None
    pi_model: str | None = None
    pi_thinking: str | None = None
    review_pi_provider: str | None = None
    review_pi_model: str | None = None
    review_pi_thinking: str | None = None
    pi_extensions: tuple[dict, ...] = ()
    model_wait_dead_seconds: float = PI_MODEL_WAIT_DEAD_SECONDS
    issue_comments_limit: int = ISSUE_COMMENTS_LIMIT
    worktree_retain_hours: float = WORKTREE_RETAIN_HOURS
    keep_failed_worktrees: bool = KEEP_FAILED_WORKTREES
    model_wait_probe_url: str | None = None
    model_wait_probe_seconds: float = PI_MODEL_WAIT_PROBE_SECONDS
    steering_enabled: bool = True
    steering_poll_seconds: float = 60.0
    steering_max_rounds: int = 3
    # Thin-ticket clarification gate (Issue #1088): before a fresh claim
    # starts any work, one Pi session with no built-in tools judges the
    # ticket body on the observable result, the acceptance condition and
    # the single outcome (Issue #1955: its only answer path is the shipped
    # clarify_verdict tool). OFF by default; a repository turns it on in
    # `.github/orbi.toml`. Any error fails OPEN (the delivery proceeds).
    clarify_thin_tickets: bool = False
    release_ci_wait_seconds: float = RELEASE_CI_WAIT_SECONDS
    release_deliveries_wait_seconds: float = RELEASE_DELIVERIES_WAIT_SECONDS
    pi_providers: Path | None = None
    pi_providers_data: dict | None = None
    pi_provider_key_finding: dict | None = None
    # Multi-repo registry: the explicit per-repo entries
    # (name, path, github, base_branch). Empty -> the single-repo config.
    repositories: tuple[dict, ...] = ()


def parse_source_repos(value: object) -> tuple[str, ...]:
    """Validate the task-pool declaration; the one ``source_repos`` parser.

    ``load_config`` parses the whole config through it, and the source pool
    uses it on a sibling deployment's plain TOML value (Issue #2002): the
    rule is stated once, so the two callers can never drift apart.
    """
    if not isinstance(value, list) or not value:
        raise ValueError("source_repos must be a non-empty list")
    if not all(isinstance(repo, str) and repo for repo in value):
        raise ValueError("source_repos must contain non-empty strings")
    return tuple(value)


class ConfigFileMissingError(FileNotFoundError):
    """The configured ``orbi.toml`` itself does not exist."""

    def __init__(self, path: Path):
        self.path = path.resolve()
        super().__init__(self.path)


def load_config(path: Path, *, check_provider_api_keys: bool = True,
                allow_missing_pi_providers: bool = False) -> RunnerConfig:
    """Load the human-maintained TOML config and resolve its paths.

    ``doctor`` disables the selected provider-key gate so it can report the
    configuration finding instead of being stopped by it.
    """
    base = path.resolve().parent
    if not path.exists():
        raise ConfigFileMissingError(path)
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    source_repos = parse_source_repos(data.get("source_repos"))
    unit_name = data.get("unit_name")
    if unit_name is not None and (
        not isinstance(unit_name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", unit_name)
    ):
        raise ValueError("unit_name must contain only letters, numbers, '-' or '_'")
    base_branch = data.get("base_branch", "main")
    if not isinstance(base_branch, str) or not base_branch:
        raise ValueError("base_branch must be a non-empty string")
    # Delivery transport: how the checkout's git data
    # operations (fetch/push) authenticate. Absent -> "ssh" (the exact
    # pre-#580 contract); "https" keeps the origin on the HTTPS URL and
    # authenticates via the gh credential helper (the token-only
    # sandbox path). Anything else is a misconfiguration: fail fast.
    git_transport = data.get("git_transport", "ssh")
    if git_transport not in ("ssh", "https"):
        raise ValueError("git_transport must be 'ssh' or 'https'")
    # Claim scope: the active Milestone is an EXPLICIT
    # version scope for the fresh-claim scans — it is never guessed
    # from the repo's Milestone list. Absent (None) keeps the current
    # behavior exactly (compat); present it must be a non-empty
    # string, otherwise the config is a misconfiguration and the start
    # fails fast.
    active_milestone = data.get("active_milestone")
    if active_milestone is not None and (
        not isinstance(active_milestone, str) or not active_milestone
    ):
        raise ValueError("active_milestone must be a non-empty string")
    auto_next_milestone = data.get("auto_next_milestone", True)
    if not isinstance(auto_next_milestone, bool):
        raise ValueError("auto_next_milestone must be a boolean")
    # `/milestone` release-ticket generation: the version file the release
    # state machine bumps. Absent -> detected in the repository, then the
    # release-ticket step fails when detection finds none (Issue #1307, never
    # a `pyproject.toml` guess). A declared value must be one the release
    # parser knows.
    version_file = data.get("version_file")
    if version_file is not None and version_file not in RELEASE_VERSION_FILE_OPTIONS:
        raise ValueError(
            "version_file must be one of "
            + ", ".join(RELEASE_VERSION_FILE_OPTIONS)
        )
    # Startup source freshness: the Runner refuses to claim
    # when the code it executes is not the origin/main head.
    # This flag is the EXPLICIT degraded mode for offline/restricted-
    # network deployments — it only downgrades the gate to a warning,
    # never skips it. Default False = fail fast.
    allow_stale_runner = data.get("allow_stale_runner", False)
    if not isinstance(allow_stale_runner, bool):
        raise ValueError("allow_stale_runner must be a boolean")
    # Human acceptance gate: when true, every delivery's
    # PR carries an acceptance checklist on the Issue and the review
    # round waits for the human-only `ai-human-review` label while the
    # checklist's column 2 (the machine-unverifiable minimum) is
    # non-empty. HOST-only like `allow_stale_runner`: the gate is the
    # deployment operator's trust decision (who pays for the pipeline
    # decides when a person must look), never a repository-writable
    # policy. Default False = the exact pre-#763 behavior.
    human_review_gate = data.get("human_review_gate", False)
    if not isinstance(human_review_gate, bool):
        raise ValueError("human_review_gate must be a boolean")
    # The weekly insights timer (Issue #2609, host-only): the deployment
    # operator's own choice, like the delivery units themselves. Absent ->
    # installed (a self-hosted deployment runs insights weekly); a
    # non-boolean fails the load fast.
    insights_timer = data.get("insights_timer", True)
    if not isinstance(insights_timer, bool):
        raise ValueError("insights_timer must be a boolean")
    # Notifications (Issue #1673): ON when `telegram_chat_id` is a
    # non-empty string; absent = off. A present-but-invalid value is a
    # misconfiguration and fails the load fast (Article 4.5); the bot
    # token itself is a separate, optional bypass and never fails a start.
    telegram_chat_id = data.get("telegram_chat_id")
    if telegram_chat_id is not None and (
        not isinstance(telegram_chat_id, str) or not telegram_chat_id
    ):
        raise ValueError("telegram_chat_id must be a non-empty string")
    # The message language of Orbi's comments (Issue #1660). Host-only
    # validation: an unsupported value fails the load fast naming the file,
    # the key, the value and the allowed values; the repository's explicit
    # override is validated by the repository policy reader.
    message_language = language.normalize_language(
        data.get(language.MESSAGE_LANGUAGE_KEY, language.DEFAULT_LANGUAGE),
        source=str(path.resolve()),
    )
    attribution_footer = data.get("attribution_footer", True)
    if not isinstance(attribution_footer, bool):
        raise ValueError("attribution_footer must be a boolean")
    # The single link the attribution footers carry (Issue #1537). The
    # open-source engine defaults to its own GitHub repository; a
    # self-hosted operator points it wherever they want. Reject a
    # non-string like the boolean switch above.
    attribution_link = data.get(
        "attribution_link", "https://github.com/orbi-build/orbi",
    )
    if not isinstance(attribution_link, str):
        raise ValueError("attribution_link must be a string")
    # Optional project status page (Issue #1826): host config, never an
    # Issue instruction. Validation lives in the one summary renderer;
    # an invalid optional value is ignored there with a safe warning.
    status_url = user_summary.normalize_status_url(
        data.get(user_summary.STATUS_URL_KEY), source=str(path.resolve()),
    )
    # The GitHub App installation this Runner's token belongs to (Issue
    # #1918): the id the missing-permission comment turns into the
    # approval page. Host-only — an installation is a deployment fact, not
    # a repository policy — absent -> the comment links the account's
    # installation list instead of a guessed id; a non-positive or
    # non-integer value fails the load fast.
    installation_id = _optional_positive_int(data, "installation_id")
    # Engine source update channel: what the deploy home
    # checkout follows at the next start — origin/main by default (the
    # exact pre-#535 dogfood behavior), a branch, the newest official
    # release tag, one exact tag or one exact commit. Host/deploy-only:
    # a repository's .github/orbi.toml can never carry it. An invalid
    # value fails the config load fast.
    engine_source_track = engine_source.normalize_engine_source_track(
        data.get("engine_source_track"),
    )
    # Concurrency cap: the local machine can only serve a
    # limited number of concurrent tasks, so the default is 1. Any other
    # value must be a positive integer within the MAX_RUNNER_INSTANCES
    # declaration cap (Issue #827 — the cap is a constant, never derived
    # from a unit-name list); fail fast on anything else.
    max_concurrency = data.get("max_concurrency", 1)
    if (
        isinstance(max_concurrency, bool)
        or not isinstance(max_concurrency, int)
        or not 1 <= max_concurrency <= MAX_RUNNER_INSTANCES
    ):
        # Issue #829: the error names the CURRENT value too — the
        # operator must see what the config wrote, not just the range.
        raise ValueError(
            "max_concurrency must be a positive integer no greater than "
            f"{MAX_RUNNER_INSTANCES} (MAX_RUNNER_INSTANCES); "
            f"got {max_concurrency!r}"
        )
    # Optional Pi model selection: each key is absent -> None
    # (the Pi flag is not passed, Pi keeps its own default) or a non-empty
    # string passed to Pi verbatim. Anything else fails fast.
    pi_provider = _optional_pi_string(data, "pi_provider")
    pi_model = _optional_pi_string(data, "pi_model")
    pi_thinking = _optional_pi_string(data, "pi_thinking")
    review_pi_provider = _optional_pi_string(data, "review_pi_provider")
    review_pi_model = _optional_pi_string(data, "review_pi_model")
    review_pi_thinking = _optional_pi_string(data, "review_pi_thinking")
    pi_extensions = _load_pi_extensions(data.get("pi_extensions"), base)
    # Hung-model-request threshold: the model_wait dead
    # silence is configurable; omitted -> PI_MODEL_WAIT_DEAD_SECONDS
    # (default 1800 s, 30 minutes). It measures silence between
    # complete session events, never token-level model progress.
    model_wait_dead_seconds = _positive_seconds(
        data, "model_wait_dead_seconds", PI_MODEL_WAIT_DEAD_SECONDS,
    )
    # Trusted-comment injection cap: how many of the
    # Issue's trusted comments enter the agent's task context.
    issue_comments_limit = _issue_comments_limit(data)
    worktree_retain_hours = load_worktree_retain_hours(data)
    keep_failed_worktrees = load_keep_failed_worktrees(data)
    # Swallowed-model-request probe: the /slots endpoint
    # (optional) and its sustained-idle grace (default 60 s). Absent URL
    # -> the probe is disabled (the exact pre-#233 behavior: the run is
    # bounded by model_wait_dead_seconds only).
    model_wait_probe_url = _model_wait_probe_url(data)
    model_wait_probe_seconds = _positive_seconds(
        data, "model_wait_probe_seconds", PI_MODEL_WAIT_PROBE_SECONDS,
    )
    steering_enabled = data.get("steering_enabled", True)
    if not isinstance(steering_enabled, bool):
        raise ValueError("steering_enabled must be a boolean")
    steering_poll_seconds = _positive_seconds(data, "steering_poll_seconds", 60.0)
    steering_max_rounds = data.get("steering_max_rounds", 3)
    if (isinstance(steering_max_rounds, bool)
            or not isinstance(steering_max_rounds, int)
            or steering_max_rounds < 0):
        raise ValueError("steering_max_rounds must be a non-negative integer")
    clarify_thin_tickets = data.get("clarify_thin_tickets", False)
    if not isinstance(clarify_thin_tickets, bool):
        raise ValueError("clarify_thin_tickets must be a boolean")
    # Release CI wait: the release gate's in-tick upper
    # bound for pending checks on the release commit. The DELIVERY path
    # has no CI wait anymore: a pending check defers the
    # delivery to the next tick, so this bound is the release state
    # machine's pure cap, never a delivery-wait mechanism.
    release_ci_wait_seconds = _positive_seconds(
        data, "release_ci_wait_seconds", RELEASE_CI_WAIT_SECONDS,
    )
    release_deliveries_wait_seconds = _positive_seconds(
        data, "release_deliveries_wait_seconds",
        RELEASE_DELIVERIES_WAIT_SECONDS,
    )
    # Runner-self health alert routing: the orbi repo that
    # receives the watchdog's crash_loop / stale_pickup Issues. Absent ->
    # None (the Runner derives the orbi repo from the deploy home's git
    # origin when it detects something); a string is kept verbatim — an
    # explicit empty string turns alert FILING off while the detection and
    # its `health_degraded` journal event stay (Issue #1985), any other
    # value is the `owner/repo` the alert is filed in (fork/private
    # deployments). A non-string fails the load fast.
    health_alert_repo = data.get("health_alert_repo")
    if health_alert_repo is not None and not isinstance(
        health_alert_repo, str,
    ):
        raise ValueError("health_alert_repo must be a string")
    repo_dir = _config_path(data.get("repo_dir", "."), base)
    # Deployment home: the orbi source checkout — the editable
    # CLI install source, the systemd/ unit templates and the prompt
    # defaults. Absent -> repo_dir (the orbi-bootstrap deployment,
    # home == delivery checkout, keeps its exact behavior). Present -> must
    # be a non-empty string, resolved like every other config path; the
    # delivery checkout (repo_dir) is then decoupled from the CLI
    # self-update and the startup gates act on the home only.
    deploy_home_raw = data.get("deploy_home")
    if deploy_home_raw is not None and (
        not isinstance(deploy_home_raw, str) or not deploy_home_raw
    ):
        raise ValueError("deploy_home must be a non-empty string")
    deploy_home = (
        _config_path(deploy_home_raw, base)
        if deploy_home_raw is not None
        else repo_dir
    )
    # The deploy-home env file: step 4 of getting-started
    # writes the provider key to `<deploy_home>/.orbi/env` and the
    # installed unit loads it via `EnvironmentFile` at service start —
    # the CLI process does not. Load it here so `orbi setup` (and every
    # other CLI entry) validates the key exactly like the unit would.
    _load_deploy_env_file(deploy_home)
    # Optional Pi provider file: the provider metadata
    # (baseUrl / api / apiKey / models) lives in a separate JSON file in
    # Pi's own `models.json` shape; `orbi.toml` only selects the
    # provider/model/thinking used at runtime. Absent key -> None (Pi
    # keeps using its own agent dir, the exact pre-#157 behavior).
    pi_providers = _optional_pi_string(data, "pi_providers")
    pi_providers_path = (
        _config_path(pi_providers, base) if pi_providers is not None
        else None
    )
    pi_providers_data = None
    pi_provider_key_finding = None
    if pi_providers_path is not None:
        env_file = deploy_home / ".orbi" / "env"
        try:
            pi_providers_data, pi_provider_key_finding = _load_pi_providers(
                pi_providers_path, pi_provider, pi_model, env_file,
                check_api_key=check_provider_api_keys,
            )
            # The provider file is parsed once; a distinct review
            # selection is validated against that same parsed data.
            review_provider = review_pi_provider or pi_provider
            review_model = review_pi_model or pi_model
            if (review_provider, review_model) != (pi_provider, pi_model):
                try:
                    # With the API-key gate disabled (the doctor
                    # diagnostic load) this returns the review
                    # selection's finding instead of raising; keeping it
                    # preserves the pre-#1888 field behavior (Issue #1893).
                    pi_provider_key_finding = _select_pi_provider(
                        pi_providers_data, pi_providers_path,
                        review_provider, review_model, env_file,
                        check_api_key=check_provider_api_keys,
                    )
                except ValueError as exc:
                    raise ValueError(
                        f"review provider selection invalid: {exc}"
                    ) from exc
        except FileNotFoundError:
            # A missing path is the setup/doctor diagnostic case.  Preserve
            # fail-fast behavior for an existing non-file path (for example,
            # a directory), which is an invalid provider configuration.
            if not allow_missing_pi_providers or pi_providers_path.exists():
                raise
            pi_provider_key_finding = {
                "provider": pi_provider or "-",
                "variable": "-",
                "path": pi_providers_path,
                "env_file": env_file,
                "state": "file missing",
            }
    return RunnerConfig(
        config_path=path.resolve(),
        source_repos=source_repos,
        repo_dir=repo_dir,
        deploy_home=deploy_home,
        unit_name=unit_name,
        health_alert_repo=health_alert_repo,
        workspace_root=_config_path(data.get("workspace_root", ".."), base),
        # When deploy_home is EXPLICIT the prompt defaults
        # live in the deployment home (the delivery checkout may be a
        # foreign repo without them); an explicit prompt path still
        # resolves against the config file dir. deploy_home absent ->
        # the original config-file-dir resolution (bootstrap unchanged).
        prompt=_prompt_config_path(
            data.get("prompt", "prompts/prompt.md"),
            base if "prompt" in data
            else (deploy_home if deploy_home_raw is not None else base),
            "prompt.md",
        ),
        prompt_review=_prompt_config_path(
            data.get("prompt_review", "prompts/prompt_review.md"),
            base if "prompt_review" in data
            else (deploy_home if deploy_home_raw is not None else base),
            "prompt_review.md",
        ),
        skills=tuple(_config_path(item, base) for item in data.get("skills", [])),
        context_files=tuple(
            _config_path(item, base) for item in data.get("context_files", [])
        ),
        base_branch=base_branch,
        git_transport=git_transport,
        engine_source_track=engine_source_track,
        active_milestone=active_milestone,
        auto_next_milestone=auto_next_milestone,
        version_file=version_file,
        max_concurrency=max_concurrency,
        allow_stale_runner=allow_stale_runner,
        insights_timer=insights_timer,
        human_review_gate=human_review_gate,
        telegram_chat_id=telegram_chat_id,
        message_language=message_language,
        attribution_footer=attribution_footer,
        attribution_link=attribution_link,
        status_url=status_url,
        installation_id=installation_id,
        slot_dir=slot_dir_for(repo_dir),
        pi_provider=pi_provider,
        pi_model=pi_model, pi_executable=read_pi_executable(data),
        pi_thinking=pi_thinking,
        review_pi_provider=review_pi_provider,
        review_pi_model=review_pi_model,
        review_pi_thinking=review_pi_thinking,
        pi_extensions=tuple(pi_extensions),
        model_wait_dead_seconds=model_wait_dead_seconds,
        issue_comments_limit=issue_comments_limit,
        worktree_retain_hours=worktree_retain_hours,
        keep_failed_worktrees=keep_failed_worktrees,
        model_wait_probe_url=model_wait_probe_url,
        model_wait_probe_seconds=model_wait_probe_seconds,
        steering_enabled=steering_enabled,
        steering_poll_seconds=steering_poll_seconds,
        steering_max_rounds=steering_max_rounds,
        clarify_thin_tickets=clarify_thin_tickets,
        release_ci_wait_seconds=release_ci_wait_seconds,
        release_deliveries_wait_seconds=release_deliveries_wait_seconds,
        pi_providers=pi_providers_path,
        pi_providers_data=pi_providers_data,
        pi_provider_key_finding=pi_provider_key_finding,
        # Multi-repo registry: the explicit per-repo entries
        # (name, path, github, base_branch). Absent section -> () so the
        # single-repo config keeps its exact shape and flow.
        repositories=tuple(
            parse_repositories(data.get("repositories", []), base)
        ),
    )


def _optional_positive_int(data: dict, key: str) -> int | None:
    """Read one optional positive-integer key (an id, never a count).

    Absent -> None. Anything that is not a positive integer (a string, a
    bool, zero or a negative number) fails the load fast: a guessed id
    would send the reader to another installation's page.
    """
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{key} must be a positive integer")
    return value


def read_pi_executable(data: dict) -> str:
    """The `pi_executable` a config document names, else the default.

    The ONE rule for the key (Issue #2188): absent -> the default `pi`;
    present -> a non-empty string, anything else fails fast. The config
    load and the machine-level probe that runs before validation both
    read the key through here.
    """
    return _optional_pi_string(data, "pi_executable") or PI_EXECUTABLE_DEFAULT


def _optional_pi_string(data: dict, key: str) -> str | None:
    """Read one optional Pi model key.

    Absent -> None (the corresponding `pi --provider/--model/--thinking`
    flag is not passed and Pi keeps its own default). Present -> must be a
    non-empty string, passed to Pi verbatim; anything else fails fast.
    """
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{key} must be a non-empty string")
    return value


def _load_pi_extensions(value: object, base: Path) -> list[dict]:
    """Validate the extensions owned by an Orbi Pi run.

    Package sources must be reproducible: npm sources end in a concrete
    semver and git sources carry a non-empty ref after ``#``.  Other sources
    are repository-relative local files/directories.  Values are normalized
    once at config load so implement and review cannot diverge.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("pi_extensions must be an array of tables")
    result: list[dict] = []
    seen: set[str] = set()
    env_values: dict[str, str] = {}
    semver = re.compile(r"@[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?$")
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(f"pi_extensions[{index}] must be a table")
        source = item.get("source")
        if not isinstance(source, str) or not source:
            raise ValueError(f"pi_extensions[{index}].source must be a non-empty string")
        if source.startswith("npm:"):
            if not semver.search(source):
                raise ValueError(f"pi_extensions[{index}] npm source must pin a version")
            normalized = source
        elif source.startswith("git:") or source.startswith(
            ("http://", "https://", "ssh://", "git://")
        ):
            # Pi's documented git source syntax uses an @ separator for
            # the pinned ref (for example git:github.com/org/repo@v1).
            # Require that same syntax here so validation does not accept a
            # source that Pi cannot resolve as a git package.
            if "@" not in source or not source.rsplit("@", 1)[1]:
                raise ValueError(
                    f"pi_extensions[{index}] git source must pin a ref with @"
                )
            normalized = source
        else:
            local = _config_path(source, base)
            if not local.exists():
                raise ValueError(f"pi_extensions[{index}] local source does not exist: {local}")
            normalized = str(local)
        if normalized in seen:
            raise ValueError(f"pi_extensions contains duplicate source: {source}")
        seen.add(normalized)
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"pi_extensions[{index}].enabled must be a boolean")
        env = item.get("env", {})
        if not isinstance(env, dict):
            raise ValueError(f"pi_extensions[{index}].env must be a table")
        clean_env: dict[str, str] = {}
        for name, env_value in env.items():
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError(f"pi_extensions[{index}].env has invalid variable name {name!r}")
            if not isinstance(env_value, str):
                raise ValueError(f"pi_extensions[{index}].env.{name} must be a string")
            previous = env_values.get(name)
            if previous is not None and previous != env_value:
                raise ValueError(f"pi_extensions env conflict for {name}")
            env_values[name] = env_value
            clean_env[name] = env_value
        result.append({"source": normalized, "enabled": enabled, "env": clean_env})
    return result


def _positive_seconds(data: dict, key: str, default: float) -> float:
    """Load and validate a finite positive number of seconds.

    Omitted -> `default`. Present -> must be an int or float that is
    finite and > 0; booleans, non-numeric values, NaN, infinity, zero and
    negatives fail fast at config load with the field name and the
    concrete reason. The single validator for every "seconds" host
    setting (Issue #610).
    """
    value = data.get(key, default)
    if isinstance(value, bool):
        raise ValueError(
            f"{key} must be a number, not a boolean (got {value!r})"
        )
    if not isinstance(value, (int, float)):
        raise ValueError(
            f"{key} must be a number "
            f"(got {type(value).__name__} {value!r})"
        )
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(
            f"{key} must be a finite number of seconds (got {value!r})"
        )
    if number <= 0:
        raise ValueError(
            f"{key} must be a positive number of seconds (got {value!r})"
        )
    return number


def _model_wait_probe_url(data: dict) -> str | None:
    """Load and validate the optional `model_wait_probe_url`.

    Omitted -> None (the /slots probe is disabled: the run is bounded by
    `model_wait_dead_seconds` only, the exact pre-#233 behavior). Present
    -> must be a non-empty `http://` or `https://` URL (the model's
    `/slots` endpoint, e.g. `http://127.0.0.1:8080/slots`); anything else
    fails fast at config load with the field name and the concrete reason.
    """
    value = data.get("model_wait_probe_url")
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(
            "model_wait_probe_url must be a non-empty string "
            f"(got {type(value).__name__} {value!r})"
        )
    if not value.startswith(("http://", "https://")):
        raise ValueError(
            "model_wait_probe_url must be an http:// or https:// URL "
            f"(got {value!r})"
        )
    return value


def _issue_comments_limit(data: dict) -> int:
    """Load and validate the optional `issue_comments_limit` (Issue
    #745).

    Omitted -> `ISSUE_COMMENTS_LIMIT` (default 200). Present -> must be
    a positive integer; booleans, fractional and non-numeric values
    fail fast at config load with the field name and the concrete
    reason.
    """
    value = data.get("issue_comments_limit", ISSUE_COMMENTS_LIMIT)
    if isinstance(value, bool):
        raise ValueError(
            "issue_comments_limit must be a positive integer, not a "
            f"boolean (got {value!r})"
        )
    if not isinstance(value, int):
        raise ValueError(
            "issue_comments_limit must be a positive integer "
            f"(got {type(value).__name__} {value!r})"
        )
    if value <= 0:
        raise ValueError(
            "issue_comments_limit must be a positive integer "
            f"(got {value!r})"
        )
    return value


def _load_pi_providers(path: Path, pi_provider: str | None,
                       pi_model: str | None, env_file: Path, *,
                       check_api_key: bool = True) -> tuple[dict, dict | None]:
    """Read the Pi provider file once, validate one selection.

    Returns `(data, finding)`: the parsed provider file and the
    value-free selected-provider key finding (None when the key
    resolves or the selection does not reference one). The finding is
    returned instead of stashed on the function so one call cannot
    leak its result into another (Issue #1852).
    """
    data = _read_pi_providers(path)
    finding = _select_pi_provider(
        data, path, pi_provider, pi_model, env_file,
        check_api_key=check_api_key,
    )
    return data, finding


def _read_pi_providers(path: Path) -> dict:
    """Read and structurally validate the Pi provider file.

    The file uses Pi's own `models.json` shape (`{"providers": {id:
    {baseUrl, api, apiKey, models: [...]}}}`) — verified against the
    installed Pi 0.84.3 docs (`docs/models.md`). Fail fast with a
    specific message: file missing, invalid JSON, missing `providers`
    object, or a provider entry with `models` but no `baseUrl` or no
    `api` (provider- or model-level — Pi's own schema requirement).
    """
    if not path.is_file():
        raise FileNotFoundError(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"pi_providers file {path} is not valid JSON: {exc}"
        ) from None
    if not isinstance(data, dict):
        raise ValueError(
            f"pi_providers file {path} must have a 'providers' object"
        )
    providers = data.get("providers")
    if not isinstance(providers, dict) or not providers:
        raise ValueError(
            f"pi_providers file {path} must have a 'providers' object"
        )
    for provider_id, entry in providers.items():
        if not isinstance(entry, dict):
            raise ValueError(
                f"pi_providers file {path}: provider {provider_id!r} "
                "must be an object"
            )
        models = entry.get("models")
        if models is not None:
            if not isinstance(models, list) or not models:
                raise ValueError(
                    f"pi_providers file {path}: provider {provider_id!r} "
                    "models must be a non-empty list"
                )
            if not isinstance(entry.get("baseUrl"), str) or not entry["baseUrl"]:
                raise ValueError(
                    f"pi_providers file {path}: provider {provider_id!r} "
                    "is missing baseUrl"
                )
            if not isinstance(entry.get("api"), str) or not entry["api"]:
                if not all(
                    isinstance(model, dict)
                    and isinstance(model.get("api"), str)
                    and model["api"]
                    for model in models
                ):
                    raise ValueError(
                        f"pi_providers file {path}: provider "
                        f"{provider_id!r} is missing api"
                    )
            for model in models:
                if not isinstance(model, dict) or not model.get("id"):
                    raise ValueError(
                        f"pi_providers file {path}: provider "
                        f"{provider_id!r} has a model without an id"
                    )
    return data


def _select_pi_provider(data: dict, path: Path, pi_provider: str | None,
                        pi_model: str | None, env_file: Path, *,
                        check_api_key: bool = True) -> dict | None:
    """Validate one provider/model selection against parsed provider data.

    Returns the value-free key finding for the selected provider (None when
    the key resolves), raising the same errors as before. The finding is a
    return value, never a function attribute (Issue #1852).
    """
    if pi_provider is None:
        return None
    providers = data["providers"]
    if pi_provider not in providers:
        raise ValueError(
            f"pi_provider {pi_provider!r} is not defined in "
            f"pi_providers file {path}"
        )
    entry = providers[pi_provider]
    # Only the SELECTED provider's key must resolve: an unselected
    # provider with a missing key just stays unavailable in Pi
    # (verified against real Pi 0.84.3), it never breaks the run.
    finding = _pi_provider_api_key_finding(
        path, pi_provider, entry, env_file,
    )
    if finding and check_api_key:
        raise ValueError(finding["error"])
    if pi_model is not None:
        model_ids = [
            model["id"] for model in entry.get("models", [])
        ] if isinstance(entry.get("models"), list) else []
        if pi_model not in model_ids:
            raise ValueError(
                f"pi_model {pi_model!r} is not defined for provider "
                f"{pi_provider!r} in pi_providers file {path}"
            )
    return finding


def _pi_provider_api_key_finding(path: Path, provider_id: str,
                                  entry: dict, env_file: Path) -> dict | None:
    """Return an unresolved selected-provider key finding, without key data."""
    api_key = entry.get("apiKey")
    if not isinstance(api_key, str) or not api_key:
        return None
    for match in re.finditer(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
        api_key,
    ):
        name = match.group(1) or match.group(2)
        if name not in os.environ:
            state = "is not set"
        elif os.environ[name] == "":
            state = "is set but empty"
        else:
            continue
        return {
            "provider": provider_id, "variable": name, "path": path,
            "env_file": env_file,
            "state": state,
            "error": (
                f"API key for provider {provider_id!r} references "
                f"environment variable {name} {state} "
                f"(pi_providers file {path}). Export {name} in your "
                f"shell or add it to {env_file} (the unit's EnvironmentFile)."
            ),
        }
    return None


def parse_repositories(entries: object, base: Path) -> list[dict]:
    """Parse the explicit multi-repo registry.

    Each entry is a TOML table with the required string fields `name`,
    `path`, `github` and `base_branch`; `path` is resolved relative to
    the config file's directory. A missing/empty/non-string field, a
    non-table entry or a duplicate `name` fails fast — the existence and
    Git-checkout checks happen in `validate_config`.
    """
    if not isinstance(entries, list):
        raise ValueError("repositories must be a list of tables")
    repos: list[dict] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"repositories[{index}] must be a table")
        missing = [
            field for field in ("name", "path", "github", "base_branch")
            if not isinstance(entry.get(field), str) or not entry.get(field)
        ]
        if missing:
            raise ValueError(
                f"repositories[{index}] is missing required field(s): "
                + ", ".join(missing)
            )
        if any(repo["name"] == entry["name"] for repo in repos):
            raise ValueError(
                f"duplicate repositories name: {entry['name']!r}"
            )
        # The optional repository config path (default
        # `.github/orbi.toml`) — a string, no path resolution (it is a
        # repository-relative path read through the GitHub contents API,
        # never the local checkout).
        config_path = entry.get("config_path", REPO_CONFIG_PATH)
        if not isinstance(config_path, str) or not config_path:
            raise ValueError(
                f"repositories[{index}].config_path must be a non-empty "
                "string"
            )
        repos.append({
            "name": entry["name"],
            "path": _config_path(entry["path"], base),
            "github": entry["github"],
            "base_branch": entry["base_branch"],
            "config_path": config_path,
        })
    return repos
