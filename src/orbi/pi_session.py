"""Launching one Pi session: the implement, review and ticket-only roles.

Extracted unchanged from ``runner.py`` (Issue #1262, Article 3.2): this
module owns the session boundary — the prompt rendering, the resume
context, the per-run agent directory, the Runner-owned runtime excludes
and the three launch functions (``run_pi``, ``run_review``,
``run_ticket_agent``). It imports no delivery
state machine (Article 3.3): every dependency is a leaf module, and
``runner`` imports from here, never the other way round.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from orbi import config as config_domain
from orbi import contribution_policy, language, steering, timestamps
from orbi.body_steering import ignore_untrusted_body_edit, poll_body_edit
from orbi.delivery_scene import RunContext
from orbi.comment_trust import comment_is_trusted
from orbi.github import issue_comments, issue_view
from orbi.gitops import base_sync_lock_path
from orbi.journal import LOGGER, event, issue_context, run_command
from orbi.pi_activity import (
    RETIRED_RUNNER_RUNTIME_EXCLUDES,
    RUNNER_RUNTIME_EXCLUDES,
    activity_snapshot,
)
from orbi.pi_command import (
    IMPLEMENT_EXCLUDED_SKILLS,
    REVIEW_EXCLUDED_SKILLS,
    ROLE_REVIEW,
    ROLE_TICKET,
    build_pi_command,
    skills_for,
)
from orbi.pi_process import (
    PI_RATE_LIMIT_RETRIES,
    ROLE_IMPLEMENT,
    DeliveryIssueClosed,
    PiWatchOptions,
    SteeringRequest,
    stream_pi,
)
from orbi.pi_stream_log import log_provider_config_loaded
from orbi import attachments, issue_material, model_catalog
from orbi.repo_config import validate_context_file
from orbi.comment_own import is_own_comment

# Runner-owned runtime paths inside a task worktree: created
# by the parent Runner and the Pi session machinery, never by the agent's
# delivery. The task branch's tracked `.gitignore` must NOT be the thing
# that keeps them out of the delivery commit boundary — a task may legally
# rename that file (the #246 brand-rename scene, run `b879a88c`), so the
# Runner pins its own runtime paths in the worktree's LOCAL git exclude
# (`.git/info/exclude`): git metadata that never enters an agent commit and
# never depends on the task branch's content. The #246 rename converged the
# legacy state dir onto `.orbi/`, so the migration window is closed and a
# single pattern covers it.
#
# The set covers only the DIRECTORIES the Runner and its machinery
# write: the pi-loop plugin state (#215) and the `.orbi/` run dir the
# Runner's own prompt writes its artifacts into (Issue #2588). The four
# historical dirty-gate incidents (#215/#235/#256/#301) were all
# orbi-owned artifacts blocking a finished delivery — the exemption is
# the Runner's runtime behavior, not a hand-maintained tracked blacklist.
# A file the agent writes is never in this set, whatever its name: the
# repair also DELETES the patterns an earlier version pinned
# (`RETIRED_RUNNER_RUNTIME_EXCLUDES`), so an already-pinned repository
# reports the agent's plan.md or test.log again. Excludes hide only
# untracked paths, so a modified tracked file or a committed artifact
# still fails the gate; coverage command artifacts are NOT in this set —
# the contract commands write them into the excluded `.orbi/` run dir and
# the tracked `.gitignore` stays as the fallback layer.
# The list itself is defined once in orbi.pi_activity — the leaf the
# published-activity path policy (Issue #1657) also imports — and
# imported here for the worktree exclude pinning and the dirty-worktree
# gate, so all three exclude exactly the same paths.


def runner_runtime_exclude_path(worktree: Path) -> Path:
    """The task worktree's local git exclude file (`.git/info/exclude`).

    A linked worktree's `.git` is a pointer file (`gitdir: <path>`) that
    resolves to `<common-gitdir>/worktrees/<name>`. Git applies the
    exclude file of the COMMON gitdir to every worktree of the repo (the
    worktree-specific gitdir carries no exclude of its own — verified
    against real git), so the exclude is written to
    `<common-gitdir>/info/exclude`. That is repository-local metadata:
    it never enters an agent commit and never touches the user's global
    excludes (`core.excludesFile`).
    """
    git_entry = worktree / ".git"
    if git_entry.is_file():
        for line in git_entry.read_text(encoding="utf-8").splitlines():
            if line.startswith("gitdir:"):
                git_dir = Path(line.split(":", 1)[1].strip())
                # <common-gitdir>/worktrees/<name> -> <common-gitdir>
                common_gitdir = git_dir.parent.parent
                return common_gitdir / "info" / "exclude"
        raise ValueError(
            f"worktree .git pointer {git_entry} has no gitdir entry"
        )
    return git_entry / "info" / "exclude"


def apply_runner_runtime_excludes(worktree: Path) -> None:
    """Idempotently pin the Runner-owned runtime paths in the worktree's
    local git exclude.

    Existing exclude content (including user-written patterns) is
    preserved verbatim, except the patterns an earlier version pinned and
    this one no longer does (`RETIRED_RUNNER_RUNTIME_EXCLUDES`, Issue
    #2588): they are removed, because git applies a name pattern at every
    depth, so leaving one behind keeps hiding an agent file of that name
    on every repository an earlier run already pinned. A pattern already
    present is never written twice.
    Called before every Pi launch (implement, resume, review) and before
    the delivery commit-boundary check. A directory without a `.git`
    entry (unit-test tmp dirs) is a no-op: the delivery commit boundary
    still fails fast on a real corrupted scene.
    """
    git_entry = worktree / ".git"
    if not git_entry.exists():
        event(
            "runner_runtime_exclude_skipped", level=logging.DEBUG,
            worktree=worktree, reason="no .git entry",
        )
        return
    exclude_path = runner_runtime_exclude_path(worktree)
    existing = ""
    if exclude_path.is_file():
        existing = exclude_path.read_text(encoding="utf-8")
    lines = existing.splitlines()
    kept = [
        line for line in lines
        if line.strip() not in RETIRED_RUNNER_RUNTIME_EXCLUDES
    ]
    present = {line.strip() for line in kept}
    missing = [p for p in RUNNER_RUNTIME_EXCLUDES if p not in present]
    if not missing and len(kept) == len(lines):
        return
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(kept + missing)
    exclude_path.write_text(body + "\n" if body else "", encoding="utf-8")


def _is_runner_runtime_only(status: str) -> bool:
    """True when EVERY non-empty porcelain entry is a Runner-owned runtime
    path: the delivery repair may then continue; any
    agent-owned entry keeps the `delivery_uncommitted_changes` fail fast."""
    entries = [line for line in status.splitlines() if line.strip()]
    if not entries:
        return False
    for line in entries:
        path = line[3:].strip()
        if path.startswith('"') and path.endswith('"'):
            # Porcelain quotes paths with special characters; the runner
            # paths are plain ASCII, so an unquoted match is exact.
            path = path[1:-1]
        if not any(
            path == pattern.strip("/") or path.startswith(pattern)
            for pattern in RUNNER_RUNTIME_EXCLUDES
        ):
            return False
    return True


def render_prompt(template: str, values: dict[str, str]) -> str:
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace("{{" + key + "}}", value)
    return rendered


def changed_files(worktree: Path) -> list[str]:
    """The worktree's uncommitted changes (tracked + untracked paths)."""
    raw = run_command(["git", "status", "--porcelain"], cwd=worktree)
    files: list[str] = []
    for line in raw.splitlines():
        if len(line) > 3 and line[:2].strip():
            files.append(line[3:].strip())
    return files


def resume_context(worktree: Path, steering_comments: list[dict] | None = None,
                   body_revision: dict | None = None) -> str | None:
    """The resume context for a continued run, or None.

    A worktree without uncommitted changes and without a previous
    session is a fresh scene: the agent starts from the Issue alone
    (the exact pre-#219 prompt). Otherwise the new session must
    continue the existing work: the context carries the instruction
    to continue (never redo, never discard), the previous session's
    progress and the list of changed files — the agent inspects the
    actual diff itself, it runs inside the worktree.

    `body_revision` is a steering correction carried as an edited
    Issue body (Issue #1094; keys `issue`, `body`): it renders under
    the 「正文已更新」 header before the steering comments' 「新评论」 block.
    """
    files = changed_files(worktree)
    snapshot = activity_snapshot(worktree / ".pi-session")
    if (not files and snapshot is None and not steering_comments
            and not body_revision):
        return None
    lines = [
        "Resume context (Issue #219): this worktree already carries "
        "work from an earlier session of the SAME run. Continue that "
        "work — do not start from scratch, do not discard or rewrite "
        "the existing changes, and do not create a new plan from "
        "nothing.",
    ]
    if snapshot is not None:
        lines.append(
            "Previous session progress: "
            f"session={snapshot.get('session_id') or '-'} "
            f"events={snapshot.get('events', 0)} "
            f"phase={snapshot.get('phase') or '-'} "
            f"last_action={snapshot.get('action') or '-'} "
            f"last_result={snapshot.get('result') or '-'}"
        )
    if files:
        lines.append(
            f"Uncommitted changed files ({len(files)}):"
        )
        lines.extend(f"- {path}" for path in files)
    if steering_comments or body_revision:
        if body_revision:
            lines.append(
                f"[方向修正 · 来自 Issue #{body_revision.get('issue', '-')} 的正文已更新 · "
                f"{time.strftime('%Y-%m-%d %H:%M:%S')} local time]"
            )
            lines.append(str(body_revision.get("body") or "").rstrip())
        if steering_comments:
            lines.append(
                f"[方向修正 · 来自 Issue #{steering_comments[0].get('issue', '-') } 的新评论 · "
                f"{time.strftime('%Y-%m-%d %H:%M:%S')} local time]"
            )
            for comment in steering_comments:
                author = comment.get("author")
                login = author.get("login") if isinstance(author, dict) else "unknown"
                lines.append(f"{login}: {str(comment.get('body') or '').rstrip()}")
        lines.append(
            "以上是在你开始这轮工作之后补充的说明，你的上一个会话没有看到它。"
        )
        lines.append(
            "如果它与你已完成的改动冲突，以这条为准，修正已有实现；"
            "如果只是补充信息，按原方向继续。"
        )
    return "\n".join(lines)


def _resolve_enabled_models(patterns: list, providers: dict) -> list:
    """Filter `enabledModels` patterns to the merged catalog.

    Mirrors Pi's exact reference match (`model-resolver.js`
    `findExactModelReferenceMatch`, verified against Pi 0.84.3): the
    canonical `provider/modelId` form, or a bare model id that is
    unambiguous across the catalog — case-insensitive. A pattern that
    resolves to nothing would make Pi warn `No models match pattern`
    at startup and could steer the initial model selection to a model
    the run cannot use, so the per-run settings.json keeps only what
    the per-run models.json can resolve.
    """
    canonical: set = set()
    bare_counts: dict = {}
    for provider_id, entry in providers.items():
        models = entry.get("models") if isinstance(entry, dict) else None
        if not isinstance(models, list):
            continue
        for model in models:
            model_id = model.get("id") if isinstance(model, dict) else None
            if not isinstance(model_id, str) or not model_id:
                continue
            canonical.add(f"{provider_id}/{model_id}".lower())
            key = model_id.lower()
            bare_counts[key] = bare_counts.get(key, 0) + 1
    resolved = []
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern.strip():
            continue
        reference = pattern.strip().lower()
        if reference in canonical:
            resolved.append(pattern)
        elif bare_counts.get(reference, 0) == 1:
            resolved.append(pattern)
    return resolved


def prepare_pi_agent_dir(worktree: Path, config: config_domain.RunnerConfig,
                         role: str = ROLE_IMPLEMENT) -> Path | None:
    """Materialize the per-run Pi agent dir.

    Returns None when no provider file is configured — the Pi command
    and environment keep their exact pre-#157 shape (Pi uses its own
    agent dir). Otherwise creates `<worktree>/.orbi/pi-agent/`
    (gitignored, per-run) and returns it:

    - `models.json`: the merged catalog `orbi.model_catalog` owns — the
      user agent dir's providers plus the configured file's (the file
      wins on id collision), which is what Pi loads via
      `PI_CODING_AGENT_DIR` (verified against real Pi 0.84.3);
    - `auth.json`: a SYMLINK to the user agent dir's file when it
      exists, so Pi's stored auth is unchanged; a regular file or
      symlink left by an earlier Pi session (Pi's temp-file-and-rename
      save replaces the link with a real file) is removed first, so a
      resumed run re-links it; `settings.json` is a per-run REAL file
      (see below).

    The per-run `settings.json` is a REAL file, consistent
    with the per-run catalog:

    - base: the user agent dir's settings when it exists (the user's
      other settings are preserved), `{}` otherwise — the user's global
      `~/.pi/agent/settings.json` is never modified;
    - `pi_provider`/`pi_model` configured: `defaultProvider` /
      `defaultModel` point at the selected provider/model and
      `enabledModels` is exactly that model, so the initial model
      selection (CLI flags, then scoped models, then settings defaults)
      can only land on a model of the merged catalog;
    - not configured: `enabledModels` keeps only the patterns that
      resolve in the merged catalog (Pi's exact reference match:
      canonical `provider/modelId` or unambiguous bare model id,
      case-insensitive); a pattern that resolves to nothing would make
      Pi warn `No models match pattern` at startup and could steer the
      initial model to a provider the run cannot use — an empty result
      drops the key entirely (Pi falls back to the full catalog);
    - a user `httpIdleTimeoutMs` of `0` (Pi's documented "disabled")
      is dropped: with it, a first response that never arrives hangs
      forever; without the key Pi applies its built-in default (300s)
      and the request fails with a concrete timeout error instead.

    `auth.json` stays a SYMLINK to the user agent dir's file when it
    exists: stored auth for providers present in the merged catalog is
    still valid. A stale regular file or symlink from an earlier session
    is replaced, never kept (Issue #2022: Pi's own save turns the symlink
    into a regular file, and keeping it made every resume fail with
    `FileExistsError`).

    `apiKey` env-var references (`$VAR` / `${VAR}`) are copied
    VERBATIM into the per-run catalog: Pi 1.0 interpolates them from
    the process environment it inherits at request time (Pi
    `docs/models.md`: "For an authenticated endpoint, `apiKey` and
    header values can use `$NAME` or `${NAME}` environment
    interpolation"), so the plaintext key is never written into the
    worktree. Config load still requires the SELECTED provider's
    references to resolve, so an unusable reference fails fast before
    a run starts. The user's provider file and user agent dir are
    never modified; the per-run dir is the gitignored
    `<worktree>/.orbi/pi-agent/`.
    """
    providers_data = config.pi_providers_data
    if providers_data is None:
        return None
    agent_dir = worktree / ".orbi" / "pi-agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    user_agent = Path(os.path.expanduser("~")) / ".pi" / "agent"
    # The merge lives in orbi.model_catalog, so the image-input question
    # reads the same catalog this file writes (the file wins on a collision).
    merged_providers = model_catalog.merged_providers(config)
    # The per-run catalog is written verbatim: an `apiKey` env-var
    # reference stays a reference, so no plaintext credential is ever
    # written into the worktree. Pi 1.0 interpolates `$NAME` /
    # `${NAME}` from the process environment it inherits at request
    # time (Pi `docs/models.md`).
    (agent_dir / "models.json").write_text(
        json.dumps({"providers": merged_providers}, indent=2),
        encoding="utf-8",
    )
    # Per-run settings.json: a real file consistent with
    # the merged catalog above, never a symlink to the user's global
    # settings (whose defaults/enabledModels may reference models this
    # run's catalog cannot resolve). Idempotent for a resumed run in
    # the same worktree: a stale file or symlink from an earlier
    # attempt is replaced, never kept.
    user_settings = user_agent / "settings.json"
    base_settings: dict = {}
    if user_settings.is_file():
        try:
            loaded = json.loads(user_settings.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"user agent dir settings.json {user_settings} is not "
                f"valid JSON: {exc}"
            ) from None
        if not isinstance(loaded, dict):
            raise ValueError(
                f"user agent dir settings.json {user_settings} must be "
                f"a JSON object"
            )
        base_settings = loaded
    settings = dict(base_settings)
    if role == ROLE_REVIEW:
        pi_provider = config.review_pi_provider or config.pi_provider
        pi_model = config.review_pi_model or config.pi_model
    else:
        pi_provider = config.pi_provider
        pi_model = config.pi_model
    if pi_provider is not None and pi_model is not None:
        settings["defaultProvider"] = pi_provider
        settings["defaultModel"] = pi_model
        settings["enabledModels"] = [f"{pi_provider}/{pi_model}"]
    else:
        patterns = settings.get("enabledModels")
        if isinstance(patterns, list):
            resolved = _resolve_enabled_models(patterns, merged_providers)
            if resolved:
                settings["enabledModels"] = resolved
            else:
                settings.pop("enabledModels", None)
    if settings.get("httpIdleTimeoutMs") == 0:
        settings.pop("httpIdleTimeoutMs")
    stale = agent_dir / "settings.json"
    if stale.is_symlink() or stale.is_file():
        stale.unlink()
    stale.write_text(
        json.dumps(settings, indent=2), encoding="utf-8",
    )
    # auth.json keeps its pre-#172 shape: a symlink to the user's
    # stored auth (valid for the merged catalog's providers). A stale
    # entry from an earlier session is replaced like settings.json: Pi
    # saves auth.json with a temp-file-and-rename, which turns the
    # symlink into a REGULAR file, and a resumed run must re-link it
    # instead of raising FileExistsError (Issue #2022).
    auth_source = user_agent / "auth.json"
    auth_link = agent_dir / "auth.json"
    if auth_link.is_symlink() or auth_link.is_file():
        auth_link.unlink()
    if auth_source.is_file():
        auth_link.symlink_to(auth_source)
    return agent_dir


def pi_extension_env(config: config_domain.RunnerConfig) -> dict[str, str]:
    """Return extension variables for the Pi child only; never log them."""
    values: dict[str, str] = {}
    for extension in config.pi_extensions:
        if extension["enabled"]:
            values.update(extension["env"])
    return values


def launch_pi_session(
    command: list[str], *,
    config: config_domain.RunnerConfig,
    cwd: Path,
    ctx: RunContext,
    agent_root: Path,
    role: str,
    extensions: bool,
    started: float,
    timeout: int | None = None,
    rate_limit_retries: int = PI_RATE_LIMIT_RETRIES,
    log_command: list[str] | None = None,
    progress: Callable[[dict], None] | None = None,
    env: dict[str, str] | None = None,
    steering_check: Callable[[], SteeringRequest | None] | None = None,
) -> str:
    """Launch one Pi session: THE one entry point every session starts through.

    Before Issue #2391 every starter assembled the launch itself, so each
    one set a different subset: the draft and suggest sessions wrote no
    `provider_config_loaded` line at all, and a model-start failure there
    left no provider record in the journal. The launcher owns the four
    settings that belong to the SESSION boundary, so a new launch setting
    reaches every session at once:

    - the per-run agent dir materialized under `agent_root`
      (`prepare_pi_agent_dir`, role-specific provider selection) and
      handed to the child through `PI_CODING_AGENT_DIR` only — never the
      command line or the journal;
    - the `provider_config_loaded` startup line, before the spawn
      (`elapsed` is measured from `started`);
    - the extension environment, for the sessions that load the configured
      extensions (`extensions`, the same flag they give
      `build_pi_command`); a session that disables extensions gets none;
    - the configured watch options (model_wait dead threshold, the /slots
      swallow probe and the steering cadence; `steering_check` is passed
      only by the implementer, the one session that polls).

    `command` / `log_command` are the starter's own argv pair from
    `build_pi_command` (its prompt, tool boundary and attachment
    arguments) and reach `stream_pi` unchanged. `env` adds variables for
    the Pi child only (the draft extension's output path); they are never
    logged.
    """
    agent_dir = prepare_pi_agent_dir(agent_root, config, role=role)
    log_provider_config_loaded(
        issue_ref=issue_context(ctx.source_repo, ctx.issue),
        role=role, config=config, elapsed=time.monotonic() - started,
    )
    pi_env = pi_extension_env(config) if extensions else {}
    if env:
        pi_env.update(env)
    if agent_dir is not None:
        pi_env["PI_CODING_AGENT_DIR"] = str(agent_dir)
    # An unconfigured, extension-free session keeps its exact pre-#157
    # shape: no env kwarg at all, so Pi uses its own agent dir.
    extra = {"pi_env": pi_env} if pi_env else {}
    return stream_pi(
        command,
        cwd=cwd,
        ctx=ctx,
        role=role,
        timeout=timeout,
        rate_limit_retries=rate_limit_retries,
        log_command=log_command,
        progress=progress,
        # The configured model_wait dead threshold and the /slots swallow
        # probe (absent URL -> disabled) ride the watch bundle; the real
        # config_domain.load_config always provides the keys and the module
        # constants stay the fallback for hand-built configs.
        watch=PiWatchOptions(
            model_wait_dead_seconds=config.model_wait_dead_seconds,
            model_wait_probe_url=config.model_wait_probe_url,
            model_wait_probe_seconds=config.model_wait_probe_seconds,
            steering_poll_seconds=config.steering_poll_seconds,
            steering_check=steering_check,
        ),
        **extra,
    )


def run_pi(issue: dict, ctx: RunContext, config: config_domain.RunnerConfig, *,
           timeout: int | None = None,
           progress: Callable[[dict], None] | None = None,
           resume_context: str | None = None) -> str:
    """Run the implementer Pi session for a freshly claimed Issue.

    Findings are fixed by the review session in the same session, so
    the implementer is the only user of `prompts/prompt.md`.

    `ctx` is the run-identity bundle (Issue #290): the delivery
    worktree, branch, source repo, issue number and run id travel as
    one frozen value.

    `resume_context`: when the worktree already carries
    the interrupted run's work (uncommitted changes and/or a previous
    session), the context argument gains the resume section so the NEW
    session continues the existing work instead of a fresh redo. The
    prompt template itself is untouched; absent -> the exact
    pre-#219 context.
    """
    worktree = ctx.worktree
    source_repo = ctx.source_repo
    branch: str = ctx.branch
    # Pin the Runner-owned runtime paths in the worktree's
    # local exclude BEFORE Pi starts (covers create, resume and
    # implement) — the tracked .gitignore is the agent's to rename.
    apply_runner_runtime_excludes(worktree)
    # The run artifact dir exists BEFORE the session starts,
    # so the contract commands write `.orbi/plan.md`, `.orbi/test.log`
    # and the coverage artifacts without a mkdir step (a shell redirect
    # into a missing directory fails the command outright).
    (worktree / ".orbi").mkdir(exist_ok=True)
    started = time.monotonic()
    # The repository policy's context files are
    # repository-relative; resolve them against the delivery worktree and
    # enforce existence + the size cap before injection (D2).
    context_files = list(config.context_files)
    for relative in config.repo_context_files:
        context_files.append(validate_context_file(worktree, relative))
    template = config.prompt.read_text(encoding="utf-8")
    prompt_values = {
        "SOURCE_REPO": source_repo,
        "SOURCE_REPOS": ", ".join(config.source_repos),
        "ISSUE_NUMBER": str(issue["number"]),
        "ISSUE_TITLE": issue["title"],
        "ISSUE_BODY": issue.get("body", ""),
        "WORKSPACE_ROOT": str(config.workspace_root),
        "CONTEXT_FILES": "\n".join(str(path) for path in context_files),
        "SKILLS": "\n".join(
            str(path)
            for path in skills_for(config, IMPLEMENT_EXCLUDED_SKILLS)
        ),
        "BASE_BRANCH": config.base_branch,
        "BASE_SHA": config.base_sha,
        "RUN_ID": config.run_id,
        "CONTRIBUTION_POLICY": contribution_policy.session_section(
            worktree, source_repo=source_repo),
        # The implementer prompt no longer carries the
        # base-sync lock (the base fetch is the Runner's operation);
        # the value stays available for custom prompt templates.
        "BASE_SYNC_LOCK": str(base_sync_lock_path(config.repo_dir)),
    }
    # One material for every Issue session (Issues #2364, #2390).
    with_comments = "{{ISSUE_COMMENTS}}" in template
    material = issue_material.material(
        issue, config, repo=source_repo, directory=worktree,
        with_comments=with_comments,
    )
    if with_comments:
        prompt_values["ISSUE_COMMENTS"] = material.comment_text
    # The session's natural-language fields follow the run's language
    # (Issue #1660), appended AFTER the template is rendered.
    system_prompt = language.with_model_instruction(
        render_prompt(template, prompt_values), language.of(config),
    )
    instruction = (
        f"Worktree: {worktree}\nComplete the delivery process in the "
        "system prompt."
    )
    context = material.decorate(f"{material.text()}\n\n{instruction}",
                                comments=False)
    if resume_context:
        context += f"\n{resume_context}"
    steering_seen: set[str] = set()
    steering_rounds = 0
    steering_started = time.time()
    steering_limit_logged = False
    steering_limit_notice_logged = False
    # Begin with the body already in the prompt (Issue #1094).
    steering_body = issue.get("body", "")
    material_body = material.body  # the last TRUSTED body (#1094)
    # `resume_context` is also the public parameter name of this function;
    # keep an unshadowed reference for the restart callback below.
    build_resume_context = globals()["resume_context"]

    def check_steering() -> SteeringRequest | None:
        nonlocal steering_rounds, steering_limit_logged
        nonlocal steering_limit_notice_logged, steering_body, material_body
        limit_reached = steering_rounds >= config.steering_max_rounds
        if limit_reached and not steering_limit_logged:
            steering_limit_logged = True
            event(
                "steering_limit_reached", issue=issue_context(
                    source_repo, int(issue["number"]),
                ), round=steering_rounds,
            )
        try:
            # Read the editor only when the snapshot shows a body edit.
            # The same read carries the Issue state (Issue #2468); the
            # comments come from the ONE paginated read (Issue #2406).
            snapshot = issue_view(
                int(issue["number"]), "body,state",
                repo=source_repo, timeout=30,
            )
            comments = issue_comments(int(issue["number"]), repo=source_repo)
            state = snapshot.get("state")
            if state not in ("OPEN", "CLOSED"):
                raise ValueError("issue view state must be OPEN or CLOSED")
        except Exception as exc:
            event(
                "steering_poll_failed", level=logging.WARNING,
                issue=issue_context(source_repo, int(issue["number"])),
                reason=type(exc).__name__,
            )
            return None
        if state == "CLOSED":
            # A closed Issue is not a delivery to finish (Issue #2468): the
            # session stops at this poll and the closeout pushes what it
            # committed, comments and opens no PR.
            raise DeliveryIssueClosed(
                f"issue {source_repo}#{issue['number']} was closed"
            )
        edit = poll_body_edit(
            snapshot, steering_body, number=int(issue["number"]), repo=source_repo,
        )
        body_changed = edit is not None and edit.trusted
        fresh: list[dict] = []
        # Commit decisions only after every trust read succeeds (#1996).
        decided: set[str] = set()
        # GitHub exposes comment timestamps only to whole seconds, so the
        # start is compared at whole-second precision: a comment stamped in
        # the startup second came no later than the start and is not a
        # post-start correction. Both sides are PARSED instants (Issue
        # #2398): `…Z` and `…+08:00` are the same moment, never two.
        started_second = math.floor(steering_started)
        for comment in comments:
            identifier = str(comment.get("id", ""))
            if not identifier or identifier in steering_seen:
                continue
            created = timestamps.parse_epoch(comment.get("createdAt"))
            if created is None or created <= started_second:
                decided.add(identifier)
                continue
            if is_own_comment(comment):
                # Engine output never steers its own session (#2221,
                # #2409: one decision, so a receipt or footer counts too).
                decided.add(identifier)
                continue
            # The trust decision comes BEFORE the seen mark (#1996).
            trusted = comment_is_trusted(comment, repo=source_repo)
            decided.add(identifier)
            if trusted:
                item = dict(comment)
                item["issue"] = issue["number"]
                fresh.append(item)
        # Commit decisions only after every trust read in this poll succeeds.
        steering_seen.update(decided)
        if edit is not None and not edit.trusted:
            steering_body = ignore_untrusted_body_edit(edit, issue, source_repo)
        # An answer to the stop question steers like a correction (#2221).
        amended = steering.answer_body(
            fresh, issue=issue, repo=source_repo, comments=comments,
            body=edit.body if body_changed else steering_body,
            language_code=language.of(config), run_id=config.run_id,
        )
        if amended is not None:
            body_changed, steering_body = True, amended
        if limit_reached:
            if (fresh or body_changed) and not steering_limit_notice_logged:
                steering_limit_notice_logged = True
                steering.limit_notice(config, issue, source_repo)
            return None
        if not fresh and not body_changed:
            return None
        steering_rounds += 1
        authors = []
        for comment in fresh:
            author = comment.get("author")
            authors.append(author.get("login") if isinstance(author, dict) else "unknown")
        if edit is not None and edit.trusted and amended is None:
            steering_body = edit.body
        if body_changed:
            material_body = steering_body
        resume = build_resume_context(
            worktree, fresh,
            body_revision=(
                {"issue": issue["number"], "body": steering_body}
                if body_changed else None
            ),
        ) or ""
        # Rebuild the SAME material from this poll's snapshot (#2390).
        fresh_material = issue_material.material(
            {"number": issue["number"], "title": issue["title"],
             "body": material_body}, config, repo=source_repo,
            directory=worktree, comments=comments,
        )
        return SteeringRequest(
            context=fresh_material.decorate(
                f"{fresh_material.text()}\n\n{instruction}\n{resume}",
            ),
            command=attachments.with_arguments(
                base_command, fresh_material.images.arguments(),
            ),
            comment_ids=tuple(str(item["id"]) for item in fresh),
            author=", ".join(authors),
            body_revision=body_changed,
        )
    command, log_command = build_pi_command(
        config, ROLE_IMPLEMENT, IMPLEMENT_EXCLUDED_SKILLS,
        worktree / ".pi-session", system_prompt, context,
        context_placeholder="<issue-context-redacted>",
        tools=True, extensions=True,
    )
    # Issue #2364: the images go before the context file, which stays last.
    base_command = command
    command = attachments.with_arguments(base_command, material.images.arguments())
    # The implementer is the ONE session that polls for steering corrections
    # (Issue #2391: every other launch setting is the launcher's).
    return launch_pi_session(
        command,
        config=config, cwd=worktree, ctx=ctx, agent_root=worktree,
        role=ROLE_IMPLEMENT, extensions=True, started=started,
        timeout=timeout, log_command=log_command, progress=progress,
        steering_check=check_steering if config.steering_enabled else None,
    )


@dataclass(frozen=True)
class ReviewSessionResult:
    """One review session's stdout plus the Issue body it rendered.

    Issue #1626: the caller records the hash of the body the session was
    actually given (not a later re-read), so a deferred merge on an
    unchanged body and head can resume without a second review session.
    """

    output: str
    issue_body_sha256: str


def issue_body_sha256(issue_body: str) -> str:
    """The SHA-256 of one review prompt's rendered Issue body (Issue #1626)."""
    return hashlib.sha256(issue_body.encode("utf-8")).hexdigest()


def rendered_issue_body_sha256(prompt_review: Path, issue_body: str) -> str:
    """The hash of the Issue body a review prompt will render (Issue #1626).

    The template is the authority: when it does not consume
    {{ISSUE_BODY}} the rendered body is empty, so the hash a session
    records and the hash a later merge-only tick compares share one rule
    (a custom prompt without the placeholder keeps the same behavior). A
    hand-built config carries the `Path(".")` placeholder instead of a
    template (Issue #2333); the stock prompt is assumed there, so the
    body is the reviewed input. Any other path that is not a template
    still fails fast on the read below.
    """
    if prompt_review == Path("."):
        return issue_body_sha256(issue_body)
    template = prompt_review.read_text(encoding="utf-8")
    if "{{ISSUE_BODY}}" not in template:
        return issue_body_sha256("")
    return issue_body_sha256(issue_body)


def run_review(ctx: RunContext, pr: dict, config: config_domain.RunnerConfig, round: int,
               timeout: int | None = None,
               progress: Callable[[dict], None] | None = None) -> ReviewSessionResult:
    """Run one independent review session for a frozen PR.

    The session is independent (new process, `prompts/prompt_review.md`, a new
    session JSONL) and reviews the exact frozen base/head. When it finds Blocker/Major issues it fixes them IN THIS SAME
    SESSION (modify code, run the full test suite with coverage, commit
    and push the task branch) and re-emits the final verdict — there is
    no cold-start fixer and no third review. The review streams live
    activity through the same pipeline as the implementer (role=review;
    One run_id end to end, the roles are steps of the same
    run).
    """
    worktree = ctx.worktree
    source_repo: str = ctx.source_repo
    issue: int = ctx.issue
    branch: str = ctx.branch
    # The review/fix session gets the SAME local-exclude
    # preflight as the implementer (one idempotent helper, Pi 前).
    apply_runner_runtime_excludes(worktree)
    # Same run-dir guarantee as the implementer — the
    # review session reads/writes the same `.orbi/` artifacts.
    (worktree / ".orbi").mkdir(exist_ok=True)
    started = time.monotonic()
    review_template = config.prompt_review.read_text(encoding="utf-8")
    # Acceptance criteria are mutable review input. Read the Issue body and
    # title for every round, rather than relying on the reviewer's initiative
    # or on a body captured by an earlier run. Custom templates that do not
    # consume them retain their historical GitHub-read behavior.
    issue_body = issue_title = ""
    if "{{ISSUE_BODY}}" in review_template or "{{ISSUE_TITLE}}" in review_template:
        issue_data = issue_view(
            issue,
            "body,title" if "{{ISSUE_TITLE}}" in review_template else "body",
            repo=source_repo,
        )
        issue_body = issue_data.get("body") or ""
        issue_title = issue_data.get("title") or ""
        if not isinstance(issue_body, str):
            raise ValueError("issue body must be a string")
    review_values = {
        "SOURCE_REPO": source_repo,
        "PR_NUMBER": str(pr["number"]),
        "PR_URL": pr["url"],
        "BASE_BRANCH": config.base_branch,
        "BASE_SHA": pr["base_oid"],
        "HEAD_SHA": pr["head_oid"],
        "HEAD_REF": pr["head_ref"],
        "ROUND": str(round),
        # The SAME shared base-sync lock as the
        # implementer — the review session's base-absorb fetch must
        # run under it (flock <lock> git fetch origin <base>).
        "BASE_SYNC_LOCK": str(base_sync_lock_path(config.repo_dir)),
    }
    # The one material, re-read each round; PR feedback is added on top.
    with_comments = "{{ISSUE_COMMENTS}}" in review_template
    material = issue_material.material(
        {"number": issue, "title": issue_title, "body": issue_body},
        config, repo=source_repo, directory=worktree, review=True,
        extra_comments=(
            issue_material.review_feedback(pr, repo=source_repo)
            if with_comments else ()
        ),
        with_comments=with_comments,
    )
    review_values["ISSUE_TITLE"] = material.title
    if with_comments:
        review_values["ISSUE_COMMENTS"] = material.comment_text
    # The body goes last so placeholder-shaped text stays verbatim.
    review_values["ISSUE_BODY"] = material.body
    # The review session is a language boundary too (Issue #1660).
    system_prompt = language.with_model_instruction(
        render_prompt(review_template, review_values),
        language.of(config),
    )
    context = (
        f"Independently review PR #{pr['number']} ({pr['url']}) of "
        f"{source_repo} against base {config.base_branch}@{pr['base_oid']} "
        f"and head {pr['head_oid']} (round {round}). Follow code-review R1-R9; "
        "fix Blocker/Major findings in this same session (push only the "
        "task branch) and end with a single REVIEW_VERDICT line carrying "
        "the head it covers."
    )
    context = material.decorate(context, comments=False)
    command, log_command = build_pi_command(
        config, ROLE_REVIEW, REVIEW_EXCLUDED_SKILLS,
        worktree / ".pi-session", system_prompt, context,
        context_placeholder="<review-context-redacted>",
        tools=True, extensions=True,
    )
    command = attachments.with_arguments(command, material.images.arguments())
    # The launcher gives the review session its role-specific provider
    # selection (falling back to the implementer selection when no override
    # exists) and the SAME startup line and watch options as the implementer.
    stream_output = launch_pi_session(
        command,
        config=config, cwd=worktree, ctx=ctx, agent_root=worktree,
        role=ROLE_REVIEW, extensions=True, started=started,
        timeout=timeout, log_command=log_command, progress=progress,
    )
    # Issue #1626: the caller records the EXACT body hash this session was
    # rendered against, so a later tick can merge-only without a session.
    # The hash is of the rendered body, not a later re-read: the Issue body
    # may be edited while the session runs.
    return ReviewSessionResult(
        output=stream_output,
        issue_body_sha256=issue_body_sha256(issue_body),
    )


TICKET_SYSTEM_PROMPT = (
    "You are a ticket-only content agent. Produce the requested "
    "final content as your complete stdout response. Do not "
    "create or modify files, branches, commits, pull requests, "
    "tests, or use git/gh tools."
)
TICKET_CONTENT_INSTRUCTION = (
    "Return only the final content to post on this Issue."
)


def run_ticket_agent(
    issue: dict, config: config_domain.RunnerConfig, source_repo: str, *,
    system_prompt: str | None = None,
    context: str | None = None,
    run_id: str | None = None,
    timeout: int | None = None,
    progress: Callable[[dict], None] | None = None,
    extension: str | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Run one tool-less Pi session and return its stdout.

    The ONE no-tools launcher: the ticket-only content agent (#209) and
    the thin-ticket clarify judgment (#1088) share this body and differ
    only in the prompt, context and run identity. Both read the Issue
    through `issue_material.material` (Issue #2390), the same entry point
    the implementer and reviewer use, so each receives the same title,
    body, trusted comments and images; an unreadable image raises
    `issue_images.Unreadable` before the session starts. `system_prompt` and
    `context` default to the ticket-only wording; `run_id` defaults to
    `config.run_id`; `timeout` bounds the session (the clarify gate
    passes a small fixed one — a timeout fails open through the
    caller's error path).

    `extension` (Issue #1955) turns the session into the isolated
    structured-answer mode: `--no-builtin-tools --no-extensions
    --extension <path>`, i.e. exactly that one extension's tools, no
    built-in tool and none of the configured extensions. `env` adds
    variables to the Pi child only (the extension reads its output path
    from one); they are never logged.

    Pi's session is transient OS state, not a task worktree or
    repository artifact: it runs in a temp dir and leaves nothing
    behind. When a provider file is configured, the per-run agent dir
    is materialized inside that temp dir so the session reaches the
    same provider/model a delivery would; without one, Pi keeps its own
    agent dir.
    """
    started = time.monotonic()
    if system_prompt is None:
        system_prompt = TICKET_SYSTEM_PROMPT
    # Pi's session is transient OS state, not a task worktree or repository
    # artifact. Its output and all terminal evidence are kept on the Issue.
    with tempfile.TemporaryDirectory(prefix="orbi-ticket-") as directory:
        ticket_dir = Path(directory)
        session_dir = ticket_dir / ".pi-session"
        # Issue #2390: the ticket-only content agent and the thin-ticket gate
        # receive the SAME material as every other Issue session, staged in
        # this transient session dir.
        material = issue_material.material(
            issue, config, repo=source_repo, directory=ticket_dir,
        )
        if context is None:
            context = f"{material.text()}\n\n{TICKET_CONTENT_INSTRUCTION}"
        context = material.decorate(context)
        command, log_command = build_pi_command(
            config, ROLE_TICKET, IMPLEMENT_EXCLUDED_SKILLS, session_dir,
            system_prompt, context,
            context_placeholder="<issue-context-redacted>",
            tools=False, extensions=extension is None,
            only_extension=extension,
            no_builtin_tools=extension is not None,
        )
        command = attachments.with_arguments(
            command, material.images.arguments(),
        )
        # The isolation mode loads exactly one extension: the configured
        # extension environment belongs to the sessions that load them.
        return launch_pi_session(
            command, config=config, cwd=ticket_dir,
            ctx=RunContext(
                run_id=run_id or config.run_id, issue=int(issue["number"]),
                branch="-", worktree=Path("-"), source_repo=source_repo,
            ),
            agent_root=ticket_dir, role=ROLE_TICKET,
            extensions=extension is None, started=started,
            timeout=timeout, log_command=log_command, progress=progress,
            env=env,
        )
