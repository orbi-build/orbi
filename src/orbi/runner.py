#!/usr/bin/env python3
"""One-shot bootstrap runner for Orbi.

This is intentionally small. It claims one ready GitHub Issue, gives it to
Pi in an isolated worktree, and accepts success only when one open PR exists.
After the implementer opens the PR, the Runner closes the loop itself: it
freezes the exact PR base/head SHA, runs one independent review session that
reviews the diff AND fixes Blocker/Major findings in the same session
(modify code, run tests, push the task branch — no cold-start
fixer, no third review), re-freezes the head after a clean verdict,
re-checks the merge gate against the latest remote base, and merges via
`gh pr merge --match-head-commit`. Pi never pushes the protected branch;
the Runner is the only merge actor. Any command failure is logged and
raised. There is no fallback, queue, daemon, or multi-agent framework.

Throughout the whole lifecycle the Runner publishes live progress
automatically: one per-run GitHub progress comment carrying a
hidden run marker is PATCHed in place on every activity change and at most
every 30 seconds while any Pi session (implementer or reviewer) runs, and
short milestone comments (plan ready, review findings,
merged, blocked) notify GitHub Mobile; started and PR-opened scene comments
also notify while remaining available for resume parsing. No human
command, poll or status check is part of the normal workflow.
"""
from __future__ import annotations

import argparse
import fcntl
import functools
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
import tomllib
import xml.etree.ElementTree as ET
import uuid
from enum import Enum
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

# NOTE: the editable finder maps
# the WHOLE package directory `src/orbi/`, so a newly added package
# module is importable WITHOUT any reinstall — the #158 incident class
# is fixed at the root. `refresh_cli_install` lives in `orbi.cli_source`; `runner` imports it like any caller and the
# preflight stubs keep patching the module global below.
from orbi import config_hint, language, timestamps, version_string
from orbi import milestone as milestone_bookkeeping
from orbi import (
    claim, contribution_policy, notify, tick_reads, user_summary,
    waiting_checks,
)
from orbi import config as config_domain
from orbi import resume_decision
from orbi.blocked_comment import post_blocked_comment
from orbi.branch_reclaim import delete_merged_delivery_branch, reclaim_merged_delivery_branches
from orbi.git_identity import set_bot_git_identity
from orbi.git_transport import TransportError, check_transport, repo_dir_failure
from orbi.pilot_slots import (
    acquire_claim_lock, acquire_slot, mark_slot_delivery, slot_dir_for,
    slot_held_deliveries, slot_occupancy,
)
from orbi.pi_activity import (
    activity_snapshot,
    format_duration,
    format_end_scene,
    format_run_scene,
    sanitize,
)
from orbi.delivery_labels import EVENT_CLAIM, EVENT_CLOSED_WITHOUT_PR, EVENT_FIX_NEEDED, EVENT_HUMAN_REVIEW_WAITING, EVENT_REQUEUE, EVENT_RELEASE_WAITING, EVENT_MERGED, EVENT_PR_OPENED, is_resumable, label_name_set, label_patch, needs_human_intervention
from orbi import delivery_labels
from orbi import human_review
from orbi import labels as label_data
from orbi.delivery_scene import (
    EXTERNAL_PR_MARKER,
    EXTERNAL_PR_RE,
    DeliveryFacts,
    DeliveryScene,
    RunContext,
    body_markers,
    classify,
)
# The ONE effective-config fusion (Issue #2522): re-exported here because
# this module is the dispatch's entry point, and the idle/release paths and
# their tests read it as `runner.resolve_source_base_branch`.
from orbi.effective_config import (
    repository_base_branch,
    resolve_repo_context,
    resolve_source_base_branch,
)
from orbi.repo_config import (
    REPO_CONFIG_PATH,
    RepoConfigError,
    RepoPolicy,
    load_repo_policy,
    read_repo_config,
    read_repo_config_at,
    repo_config_audit,
)
from orbi.progress import (
    LiveProgressThrottle,
    ProgressPublisher,
    field_block,
    format_elapsed,
    progress_body,
    progress_body_with_outcome,
    progress_state,
    run_marker,
    safe_publish,
    validate_run_id,
)
from orbi.run_fields import RunFields
from orbi.closed_issue_stop import stop_comment_key
from orbi.delivery_comment import (
    opened_pr_comment_body,
    pr_attribution_footer,
    started_pi_comment_body,
)
from orbi import runner_health
# Startup source freshness is its own domain (Issue #1650): the gate,
# its probes and its typed failure live in `runner_source`, and the tick
# calls it through the module object — never through a re-exported name.
from orbi import runner_source
# PR verification is its own domain (Issue #1864): the PR contract and
# its typed failures live in `pr_verification`, the resume path and the
# external-takeover terminal scenes in `resume_verification`. `runner`
# calls both through the module objects, never through a re-exported
# name, so a stale `runner.<name>` patch fails loudly instead of
# silently testing nothing. Only the exception the tick boundary
# catches is imported back.
from orbi import pr_verification, resume_verification
from orbi.pr_verification import ReportedMissingFixesError
from orbi.scheduler import (
    UnitDriftError,
    check_unit_drift,
    sync_drifted_units,
)
from orbi.scheduler_units import MAX_RUNNER_INSTANCES


from orbi import pi_process, pi_recovery
from orbi.pi_process import (
    PI_IDLE_RECOVERY_CYCLES,
    PI_IDLE_WARN_SECONDS,
    PI_MODEL_WAIT_DEAD_SECONDS,
    PI_MODEL_WAIT_PROBE_SECONDS,
    ROLE_IMPLEMENT,
    ModelWaitDeadError,
    RecoverablePiFailure,
    RecoverablePiProcessError,
    RecoverablePiTimeoutError,
)

# The agent's command-line grammar is one pure module (Issue #1231):
# `pi_command` owns the argv pair for every session role.
from orbi.pi_command import (
    ROLE_REVIEW,
    ROLE_TICKET,
)

# Launching a Pi session is its own module (Issue #1262): the
# launchers, their prompt/context helpers, the per-run agent dir and
# the Runner-owned runtime excludes live in `pi_session`. `runner`
# calls them through the module and never imports a launcher name into
# its own namespace (Article 3.3: `pi_session` imports no runner).
from orbi import pi_session
from orbi import delivery_push
from orbi import fork_handover
from orbi import review_merge
# The ops-only branch of the implementation dispatch is its own module
# (Issue #2006): the ops playbook and the evidence-only ops closeout live
# in `ops_delivery`, which imports no runner (Article 3.3).
from orbi import ops_delivery
# The implementation dispatch itself is its own module (Issue #2168, the
# Article 3.2 split): one entry point per scene plus one shared closeout,
# with the runner-owned seams arriving as `ImplementationHooks`.
from orbi import implementation_delivery
# The outcome contract is produced by the dispatch itself; it is
# re-exported here so `runner.IssueResult` keeps working for callers.
from orbi.implementation_delivery import IssueResult
from orbi import run_state
# The in-flight restart scan and this deployment's own worktree + run
# state proof live together (Issue #2256): the scan resumes only the run
# it can find the scene of, and `worktree_resume_scene` is that lookup.
from orbi import restart_scan

# The shared primitives live in the leaf modules now — the
# journal kernel (logger, run binding, subprocess seam), the GitHub
# data-access layer, the git operations layer, and the CLI-install domain.
# `runner` consumes them like any other caller; only `cli` and
# `pilot_setup` import `runner` itself.
from orbi import github, gitops, journal, progress, release, scene
# The failure record lives in its own lean module (Issue #1229); these
# helpers are re-exported so `runner.<name>` keeps working for callers.
from orbi.failure import failure_detail
# The delivery failure report is its own module (Issue #1260): the runner
# reaches it as `failure_report.<name>` and imports back only the exception
# types it raises or catches, plus the classifier the delivery flow uses.
from orbi import failure_report
from orbi.failure_report import (
    GateCIFailure,
    HumanDecisionRequired,
    ReviewRoundsExhausted,
    UnrecoverableDeliveryError,
    _classify_failure,
)
from orbi.merge_handoff import (
    MergeHandoffRequired,
    handle_merge_handoff,
    is_maintainer_actionable,
)
from orbi.cli_source import CliInstallError, refresh_cli_install
from orbi.comment_trust import trusted_comments
from orbi.epic_reconciliation import verify_epic_complete
from orbi.comment_write import comment_issue
from orbi.github import (
    RESUME_PR_STATE_TIMEOUT_SECONDS,
    run_gh_read_command,
    run_gh_write_command,
    apply_label_patch,
    close_issue,
    close_milestone,
    commit_check_runs,
    epic_issue_with_blockers,
    has_in_progress_label,
    issue_comments,
    issue_priority,
    issue_view,
    list_issues,
    list_milestones,
    milestone_issues,
    milestone_open_issue_count,
    milestone_open_issues,
    open_blocker_numbers,
    open_pr_for_branch,
    parse_issue_array,
    parse_issue_list,
    parse_paginated_issue_array,
)
from orbi.github_feedback import check_summaries, pr_delivery_status
from orbi import gh_rate_limit, gh_response
from orbi import check_permission
from orbi.checks import classify_checks
from orbi.gitops import (
    acquire_base_sync_lock,
    create_release_worktree,
    create_worktree,
    fetch_base_ref,
    freeze_base,
    latest_run_id,
    stable_branch_exists,
    task_branch,
    worktree_path,
)
from orbi.worktree_retention import cleanup_task_worktree
from orbi.journal import (
    LOGGER,
    RunIdFilter,
    clear_active_run,
    configure_logging,
    current_run_id,
    event,
    issue_context,
    log_format,
    new_run_id,
    run_command,
    run_git_network_command,
    set_active_pi,
    set_active_run,
    set_run_id,
    single_line,
    validate_run_id,
)
from orbi.release import (
    RELEASE_CI_WAIT_SECONDS,
    RELEASE_DELIVERIES_WAIT_SECONDS,
    ROLE_RELEASE,
    ReleaseDeliveriesWaiting,
    release_target_milestone,
)


# Stop-handler grace: when the Runner is stopped with SIGTERM
# while a Pi delivery is in flight, the handler must not wait forever for
# the Pi child to exit. systemd gives `TimeoutStopSec` (default 90s) before
# it SIGKILLs the whole cgroup, so an unbounded `child.wait()` on a child
# stuck in a model/network call leaves `Result=timeout` after the grace.
# The handler TERMs the child, waits at most this long, then KILLs it so
# it always reaps the child and exits with 128+SIGTERM before systemd's
# own deadline — a clean signal stop, never `failed`/`timeout`.
# The rule and the constant live in `pi_recovery` (Issue #1995): the
# session's own exit path reaps a terminated child with the same grace,
# and `pi_process` must not import this module (Article 3.3).
STOP_CHILD_GRACE_SECONDS = pi_recovery.STOP_CHILD_GRACE_SECONDS


# {{ISSUE_COMMENTS}} injects the Issue's trusted-comment
# timeline into the implementer/review prompt. This cap bounds how many
# trusted comments a long-discussed Issue may contribute to the task
# context; the NEWEST are kept (the latest decision lives there) and a
# dropped-older-comments count is stated inside the injected block —
# the truncation is never silent.
#
# The cap exists to bound the prompt, not to curate it: dropping a
# decision the maintainer wrote is the expensive failure, a longer
# prompt is the cheap one. Measured on this repo, the busiest Issues
# reach 18 comments — the old default of 20 truncated them at the
# margin, and the review path now shares this one bound between the
# Issue timeline and the delivery PR's trusted feedback, so the
# combined stream passes 20 routinely.

# Task-worktree reclamation: the tick-start pass removes at
# most this many worktrees per tick (oldest-closed first), so a large
# backlog drains over ticks and one tick never spends unbounded time on
# `rm -rf`.
WORKTREE_RECLAIM_MAX_PER_TICK = 25
# The retention window's default lives with the setting
# (`worktree_retention.WORKTREE_RETAIN_HOURS`, Issue #2447): seven days
# after its Issue closes. Labels never decide reclamation — a closed
# Issue is never resumed, so a stale one would only keep the scene on
# disk forever (宁可不删，不可误删 applies to the read, not to labels).
# The task worktree name `worktree_path` derives: orbi-{slug}-issue-{N}-{run_id}.
_WORKTREE_NAME_PATTERN = re.compile(
    r"^orbi-(?P<slug>.+)-issue-(?P<number>\d+)-(?P<run_id>[0-9a-f]{8})$",
)


# The health check's journal lines carry the same `[run_id]` prefix as
# every other Runner line (the RunIdFilter is attached per logger; the
# health module must not import this one — circular).


def _stop_delivery(signum: int) -> None:
    """Log the stop scene, shut down the live Pi child, exit.

    Runs from the SIGTERM handler. With no run in flight the stop is
    idle: one `run_stopped result=idle` line, no invented Issue fields.
    With a run in flight the `run_stopping` line carries the full scene
    (issue, title, signal, phase, branch, worktree, session —
    phase/session from the existing activity snapshot, `-` when absent)
    BEFORE the stop, the live Pi child is TERMed and waited for, then
    the `run_stopped issue=N result=interrupted` line. The process then
    exits with 128+signum (143 for SIGTERM) — the same value systemd
    records for a signal-caused stop.
    """
    run = journal.active_run()
    if run is None:
        event("run_stopped", result="idle")
    else:
        phase = "-"
        session = "-"
        try:
            snapshot = activity_snapshot(Path(run["worktree"]) / ".pi-session")
            if snapshot is not None:
                phase = snapshot["phase"] or "-"
                session = snapshot["session_id"] or "-"
        except Exception:
            LOGGER.exception("stop scene activity snapshot failed")
        event(
            "run_stopping", issue=run["issue"], title=run["title"],
            signal=signal.Signals(signum).name, phase=phase,
            branch=run["branch"], worktree=run["worktree"],
            session=session,
        )
        child = run["pi"]
        _shutdown_child(child)
        event(
            "run_stopped", issue=run["issue"], result="interrupted",
        )
    _die_from_signal(signum)


def _shutdown_child(child: subprocess.Popen | None,
                   grace: float = STOP_CHILD_GRACE_SECONDS) -> None:
    """Terminate and reap a live child without blocking past `grace`.

    A plain ``child.wait()`` with no timeout lets a Pi child stuck in a
    model/network call block the stop handler; systemd then SIGKILLs the
    whole unit after ``TimeoutStopSec`` and records
    ``Result=timeout``/failed. This TERMs the child, waits at most
    ``grace`` seconds, then KILLs and reaps it, so the Runner always
    exits with the ORIGINAL signal (128+signum) before systemd's own
    deadline. A child that exits on TERM (cooperative) is unaffected; a
    child that already exited is a no-op.

    The rule itself lives in `pi_recovery.shutdown_child` (Issue #1995):
    the session's exit path reaps with the same rule and the same grace,
    and this stop path keeps its name for its callers and tests."""
    pi_recovery.shutdown_child(child, grace)


def _die_from_signal(signum: int) -> None:
    """Exit the process from the ORIGINAL signal.

    `os._exit` never returns in production; the two lines after it
    exist so a handler crash can never swallow the stop: restore the
    default disposition and re-raise the ORIGINAL signal at ourselves,
    so the process dies from the signal itself (systemd sees a
    signal-caused stop, exit 128+signum).
    """
    os._exit(128 + signum)
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)


def _handle_stop(signum: int, frame: object) -> None:
    """SIGTERM handler: log the active Issue context, then exit."""
    _stop_delivery(signum)


def apply_repo_policy(config: config_domain.RunnerConfig, source_repo: str,
                      policy: RepoPolicy) -> config_domain.RunnerConfig:
    """Resolve one repo's policy over the host fallback.

    The same ONE fusion as `resolve_source_base_branch`, for a caller that
    already holds a validated policy (never a second implementation of it —
    Issue #2522).
    """
    return resolve_source_base_branch(config, source_repo, policy)


def previous_repo_config_sha(number: int, source_repo: str) -> str | None:
    """The sha recorded by the previous run of this Issue.

    Scans the trusted Orbi comments for the `repo_config` field of the
    newest run. Best-effort audit: a read failure is logged and returns
    `None` (the change annotation is then omitted, never a delivery
    failure).
    """
    try:
        comments = issue_comments(number, repo=source_repo)
    except Exception:
        event(
            "repo_config_previous_lookup_failed", level=logging.WARNING,
            issue=number,
        )
        return None
    for comment in reversed(trusted_comments(comments, repo=source_repo)):
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        match = re.search(r"(?m)^-\s*repo_config:\s*([0-9a-f]{7,64})\s*$", body)
        if match:
            return match.group(1)
    return None


def validate_execution_source_repos(source_repos: Sequence[str]) -> None:
    """Reject task-pool fan-out until execution has per-repo checkouts."""
    if len(source_repos) > 1:
        raise ValueError(
            "multiple source_repos are not supported with one checkout; "
            "configure exactly one source repository until multi-repo "
            "workspaces are available"
        )


def validate_config(config: config_domain.RunnerConfig) -> None:
    if not config.repo_dir.is_dir():
        raise FileNotFoundError(repo_dir_failure(
            config.repo_dir, config.source_repos[0],
            mode=config.git_transport))
    # The deployment home (CLI install source, unit templates, prompt
    # defaults) must exist too — a missing home fails the start fast, like
    # a missing delivery checkout.
    if not config.deploy_home.is_dir():
        raise FileNotFoundError(config.deploy_home)
    # The platform label names come from the engine's labels.toml only
    # (Issue #2347). Reading it here binds the role -> name table this tick
    # reads; a missing or invalid file fails the start with the reason
    # instead of a silently missing delivery state later.
    label_data.install(label_data.load_default())
    for path in [
        config.prompt, config.prompt_review,
        *config.skills, *config.context_files,
    ]:
        if not path.is_file():
            raise FileNotFoundError(path)
    # Multi-repo registry: every registered path must exist
    # and be a Git checkout — a `.git` directory (a plain checkout) or a
    # `.git` file (a linked worktree). Absent key -> no registry, so a
    # single-repo config keeps its exact flow.
    for repo in config.repositories:
        path = repo["path"]
        if not path.is_dir():
            raise FileNotFoundError(path)
        if not (path / ".git").exists():
            raise ValueError(
                f"repositories entry {repo['name']!r}: {path} "
                "is not a git checkout"
            )


def claim_route(labels: set[str], *, branch_exists: bool,
                open_pr: bool, ready_label: str | None = None) -> str:
    """Choose the fresh-claim action from the physical GitHub scene.

    This is deliberately pure: labels are the event and branch/PR existence
    is the observed physical state.  The existing review loop handles the
    returned ``review`` route. `ready_label` is the repository's dispatch
    label.
    """
    ready_label = delivery_labels.queue_label(ready_label)
    if open_pr and ready_label in labels:
        return "review"
    if open_pr and (delivery_labels.PR_OPENED_LABEL in labels or delivery_labels.FIX_NEEDED_LABEL in labels):
        return "review"
    # An existing branch without an open PR is resumed by implementation;
    # a missing branch is the same implementation path.
    return "implement"


def external_takeover_pr(repo_dir: Path, body: str | None,
                         source_repo: str, base_branch: str) -> dict | None:
    """Resolve the external PR an Issue body routes to, or None.

    The marker is written by the triage workflow; a claim of
    that Issue must review the external PR before any internal redo. A
    PR that is no longer open — merged by a human, closed by the
    contributor (withdrawn) or closed as rejected — is NOT a takeover:
    the claim proceeds as a fresh internal delivery. A PR against
    another base is skipped the same way (the delivery loop only merges
    the configured protected base). A real `gh` failure propagates —
    a takeover that cannot be resolved fails the claim fail-fast, the
    same contract as `open_pr_for_branch`.
    """
    if not isinstance(body, str):
        return None
    numbers = EXTERNAL_PR_RE.findall(body)
    if not numbers:
        return None
    number = numbers[0]
    raw = run_gh_read_command([
        "gh", "pr", "view", number, "--repo", source_repo,
        "--json", "state,url,baseRefName,headRefName,headRefOid",
    ], cwd=repo_dir, timeout=RESUME_PR_STATE_TIMEOUT_SECONDS)
    pr = json.loads(raw)
    if not isinstance(pr, dict):
        raise RuntimeError(
            f"external PR view for #{number} did not return an object"
        )
    state = pr.get("state")
    base_ref = pr.get("baseRefName")
    if state != "OPEN":
        event(
            "external_takeover_skipped", pr=number,
            reason=f"pr_state={state}",
        )
        return None
    if base_ref != base_branch:
        event(
            "external_takeover_skipped", pr=number,
            reason="base_mismatch", pr_base=base_ref,
            configured_base=base_branch,
        )
        return None
    event(
        "external_takeover", pr=number, head=pr.get("headRefName"),
    )
    pr["number"] = int(number)
    return pr


def _route_external_pr_ticket(issue: dict, repo: str, *,
                              language_code: str, ready_label: str | None = None,
                              ) -> bool:
    """Route a marker-bearing opened-PR ticket through external
    integration instead of `ai-blocked`. Returns True when handled.

    The triage workflow (#621) labels the linked Issue
    `ai-pr-opened` — the resumable scan then picks it, finds no trusted
    runner scene comment, and the old code burned the ticket to
    `ai-blocked` while the takeover entry (#608) stayed unreachable for
    exactly these tickets. The body marker decides the route:

    - PR OPEN -> requeue to the ready queue (`EVENT_REQUEUE`); the next
      fresh claim's takeover probe finds the marker plus the open PR and
      reviews the contribution first — the #608 main path;
    - PR MERGED -> the contribution already delivered the fix: close the
      triage Issue with the same bookkeeping as the takeover merge path;
    - PR CLOSED without merge -> requeue for the documented internal
      redo fallback (#608).

    Only a probe failure falls through to the caller's block path (the
    pre-#726 behavior) — never a guess.
    """
    ready_label = delivery_labels.queue_label(ready_label)
    number = int(issue["number"])
    state = resume_decision.external_pr_route_state(
        issue, repo, read_command=run_gh_read_command,
    )
    if state is None:
        return False
    match = EXTERNAL_PR_RE.search(issue.get("body"))
    pr_number = int(match.group(1))
    if state == "MERGED":
        resume_verification._close_external_triage_issue(
            number, repo, f"https://github.com/{repo}/pull/{pr_number}",
            f"<!-- orbi:external-pr:{pr_number} -->", "external-merge",
            language_code=language_code,
        )
        event(
            "external_pr_already_merged", issue=number,
            pr=f"#{pr_number}",
        )
        return True
    if state in ("OPEN", "CLOSED"):
        apply_label_patch(
            number, repo=repo, event=EVENT_REQUEUE,
            ready_label=ready_label,
        )
        comment_issue(
            number, repo=repo,
            body=(
                f"<!-- orbi:external-pr:{pr_number} -->\n"
                + language.text(
                    language_code, "runner.external_pr_routed",
                    pr_number=pr_number, state=state,
                )
            ),
        )
        event(
            "external_pr_routed_takeover", issue=number,
            pr=f"#{pr_number}", state=state,
        )
        return True
    return False


def _missing_pr_scene_probe(issue: dict, repo: str, repo_dir: Path):
    """The read-only probe both recovery helpers decide from."""
    return resume_decision.probe_missing_pr_scene(
        int(issue["number"]), repo, repo_dir,
        worktree_resume_scene=worktree_resume_scene,
        read_run_state=run_state.read_run_state,
        open_pr_for_branch=open_pr_for_branch,
    )


def _recover_missing_pr_scene(
    issue: dict, repo: str, repo_dir: Path, *,
    language_code: str, status_url: str | None = None,
) -> run_state.ResumeScene | None:
    """Retry a lost opened-PR scene from the durable local run state.

    The re-posted scene comment is a runner-owned opened-PR comment, so
    its headline follows the bound message language (#1660); the machine
    scene block the resume parses is language-independent.
    """
    number = int(issue["number"])
    probe = _missing_pr_scene_probe(issue, repo, repo_dir)
    if probe.kind != "would_recover":
        if probe.error is not None:
            LOGGER.warning(
                "issue=%s missing PR scene retry failed", number,
                exc_info=(type(probe.error), probe.error,
                          probe.error.__traceback__),
            )
        return None
    try:
        run_id = probe.run_id
        pr = probe.pr
        body = opened_pr_comment_body(
            run_id, RunFields(
                run_id=run_id, priority="normal",
                base_branch=pr["baseRefName"],
                base_sha=pr["baseRefOid"],
            ), pr["url"],
            language_code=language_code, status_url=status_url,
            issue=number, issue_title=issue.get("title"),
        )
        comment_issue(number, repo=repo, body=body)
        found = run_state.parse_pr_comment(body)
        if found is not None:
            # A re-posted comment was never read back from GitHub, so it
            # carries no `createdAt` scene stamp.
            return run_state.ResumeScene(parsed=found, scene_at=None)
        return None
    except Exception:
        LOGGER.warning(
            "issue=%s missing PR scene retry failed", number, exc_info=True,
        )
        return None


def _has_recoverable_pr_scene(
    issue: dict, repo: str, repo_dir: Path,
) -> bool:
    """Return whether a local run state and open PR anchor a retry.

    A confirmed absence of the PR is not a recoverable notification
    failure: otherwise a deleted/closed PR would leave the Issue in
    ``ai-pr-opened`` forever.  Probe failures remain recoverable because
    they may be transient GitHub/API failures.
    """
    probe = _missing_pr_scene_probe(issue, repo, repo_dir)
    return probe.kind in ("would_recover", "recoverable_pending")


def _parse_version_title(title: object) -> tuple[int, int, int] | None:
    """Parse a strict ``v<major>.<minor>.<patch>`` milestone title.

    ``orbi.version_string`` parses the string; this caller accepts only the
    lowercase ``v`` form with three zero-free numeric parts and no
    pre-release or build, so a Milestone named ``v1.2.3-rc1`` still names
    no release.
    """
    parsed = version_string.parse(title)
    if parsed is None or parsed.prefix != "v" or parsed.pre_release is not None:
        return None
    if parsed.build is not None or len(parsed.numbers) != 3:
        return None
    return None if parsed.has_leading_zero else parsed.parts



def worktree_resume_scene(repo_dir: Path, source_repo: str,
                 number: int) -> tuple[str, Path] | None:
    """Return the resume scene `(run_id, worktree)` for one Issue, or None.

    Delegates to `restart_scan.worktree_resume_scene`: the in-flight restart
    scan uses the very same matching to prove an `ai-in-progress` Issue
    was started by THIS deployment (Issue #2256), so there is one
    implementation of "this deployment's worktree and run state file".
    """
    return restart_scan.worktree_resume_scene(repo_dir, source_repo, number)


def resume_run_id(repo_dir: Path, source_repo: str,
                  number: int) -> str | None:
    """Return the run id to resume for one Issue, or None.

    Delegates to `worktree_resume_scene` (the worktree is matched by its run
    state file, not the directory name).
    """
    scene = worktree_resume_scene(repo_dir, source_repo, number)
    return scene[0] if scene is not None else None


def _tree_size(path: Path) -> int:
    """The byte size of one worktree tree (informational `freed=` field).

    Unreadable entries are skipped, never raised: the size is journal
    metadata, not a gate.
    """
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


def reclaim_released_worktrees(config: config_domain.RunnerConfig, *,
                               now: datetime | None = None) -> None:
    """Remove the task worktrees of closed Issues past the retention
    window.

    Called at every tick start beside `check_unit_drift` — idempotent,
    bounded (at most `WORKTREE_RECLAIM_MAX_PER_TICK` removals,
    oldest-closed first) and never fatal: a GitHub read failure removes
    nothing, a single removal failure is a `worktree_reclaim_failed`
    warning and the pass continues. Safety, in order:

    - only REGISTERED worktrees under `repo_dir/.worktrees` are
      considered, and only names matching the `worktree_path` pattern
      for the CONFIGURED source repos (a foreign worktree or an
      old-slug scene left by a repo rename is never touched);
    - the worktree of this process's bound run is never a candidate —
      matched by run id and by the stop-scene path (an
      external takeover checks out a head branch whose directory name
      is not run-id-derived);
    - the Issue must be closed (ONE batched `gh issue list` per involved
      repo) and past `worktree_retain_hours` since its `closedAt`. Labels
      never decide: a closed Issue is never resumed, so a stale in-flight
      label left by a human closing the Issue would keep the scene on
      disk forever (Issue #2447 — one rule, seven days after close).

    A closed Issue is never resumed (`pick_resumable_delivery` scans
    open Issues only) and nothing reads the task worktree after the
    merge, so a reclaimed scene is unreachable garbage — never recovery
    state. The structured `worktree_reclaimed count=N freed=<bytes>`
    line lands in the journal only when something was removed.
    """
    repo_dir = Path(config.repo_dir)
    worktrees_root = repo_dir / ".worktrees"
    if not worktrees_root.is_dir():
        return
    repo_of_slug = {
        repo.replace("/", "-"): repo for repo in config.source_repos
    }
    candidates: list[tuple[str, int, Path]] = []  # (slug, issue, path)
    active = journal.active_run() or {}
    # The one worktree listing (Issue #2397): the parser `gitops` creation,
    # reclamation and removal all read, never a second parse of the same
    # `git worktree list --porcelain` output.
    for entry in gitops.list_worktrees(repo_dir):
        path = entry.path
        match = _WORKTREE_NAME_PATTERN.match(path.name)
        if (
            worktrees_root not in path.parents
            or match is None
            or match["slug"] not in repo_of_slug
            or match["run_id"] == current_run_id()
            or str(path) == active.get("worktree")
        ):
            continue
        candidates.append((match["slug"], int(match["number"]), path))
    if not candidates:
        return
    # ONE batched closed-Issue read per involved source repo, keyed by
    # (repo, number): two source repos can carry the same Issue number,
    # and one repo's closed Issue never answers for the other's. Any
    # read or parse failure removes NOTHING (the safe direction: 宁可
    # 不删).
    closed: dict[tuple[str, int], dict] = {}
    try:
        for repo in sorted({
            repo_of_slug[slug] for slug, _number, _path in candidates
        }):
            for issue in list_issues(
                repo, state="closed",
                json_fields="number,closedAt,labels", limit=1000,
            ):
                closed[(repo, int(issue["number"]))] = issue
    except gh_rate_limit.GitHubRateLimited:
        raise
    except Exception as exc:
        event(
            "worktree_reclaim_failed", level=logging.WARNING,
            reason=f"{exc} (removing nothing)",
        )
        return
    now = now or datetime.now(timezone.utc)
    retain = timedelta(hours=config.worktree_retain_hours)
    reclaimable: list[tuple[datetime, Path]] = []
    for slug, number, path in candidates:
        issue = closed.get((repo_of_slug[slug], number))
        if issue is None:
            continue
        closed_at = timestamps.parse(
            issue.get("closedAt"), require_offset=True,
        )
        if closed_at is None:
            continue
        if now - closed_at < retain:
            continue
        reclaimable.append((closed_at, path))
    reclaimable.sort(key=lambda item: item[0])
    removed = 0
    freed = 0
    for _closed_at, path in reclaimable[:WORKTREE_RECLAIM_MAX_PER_TICK]:
        try:
            size = _tree_size(path)
            # One registration, never a global `git worktree prune`: a
            # prune would rewrite the registry another run's fresh
            # worktree is being written into (Issue #2397).
            gitops.remove_worktree(repo_dir, path)
        except Exception as exc:
            event(
                "worktree_reclaim_failed", level=logging.WARNING,
                path=path, reason=exc,
            )
            continue
        removed += 1
        freed += size
    if removed:
        event("worktree_reclaimed", count=removed, freed=freed)


def _another_live_runner(slot_dir: Path, max_concurrency: int) -> bool:
    """True when a slot is held by another pid — a live co-runner.

    The #39 liveness rule `pick_in_progress_issue` applies to the orphan
    scan: a slot held by another process proves a live
    runner is working, so state it owns is in flight, not orphaned.
    The same rule extends to the release dispatch — an in-progress
    release found while another runner is live is being released right
    now; only a runner that is alone may resume it — and to the
    claim-window yield guard.
    """
    mine = os.getpid()
    for _, holder in slot_occupancy(slot_dir, max_concurrency):
        if holder is not None and holder != mine:
            return True
    return False


def is_content_only(issue: dict) -> bool:
    """Return True only for the explicit content-only task marker.

    The content path dispatches ONLY on the explicit
    `ai-content-only` marker, never on derived state.
    """
    return delivery_labels.CONTENT_ONLY_LABEL in label_name_set(issue)


def is_ops(issue: dict) -> bool:
    """Return True only for the explicit ops task marker.

    An ops ticket runs the SAME full-execution session as a dev ticket
    (worktree, shell, network — no command whitelist exists); the ops
    playbook replaces the dev one and the deliverable is the evidence
    posted on the Issue, unless the session commits code (then the
    delivery takes the normal PR ceremony).
    """
    return delivery_labels.OPS_LABEL in label_name_set(issue)


def process_ticket_only(issue: dict, config: config_domain.RunnerConfig, source_repo: str) -> str:
    """Deliver explicit ticket-only Agent output to the source Issue (#209)."""
    number = int(issue["number"])
    title = issue["title"]
    run_id = new_run_id()
    set_run_id(run_id)
    priority = issue_priority(issue)
    run_info = RunFields(run_id=run_id, priority=priority, task_type="ticket-only")
    publisher = ProgressPublisher(
        number, source_repo, run_id, run_command=run_command,
        language_code=language.of(config), status_url=config.status_url,
    )
    publish = functools.partial(
        safe_publish, run_id=run_id, issue=number,
        source_repo=source_repo, role=ROLE_TICKET,
    )
    started = time.monotonic()
    apply_label_patch(
        number, repo=source_repo, event=EVENT_CLAIM,
        ready_label=delivery_labels.queue_label(config.dispatch_label),
    )
    ticket_ctx = RunContext(
        run_id=run_id, issue=number, branch="-", worktree=Path("-"),
        source_repo=source_repo,
    )
    set_active_run(ticket_ctx, title)
    try:
        publish(
            action=lambda: publisher.ensure(progress_body_with_outcome(progress_state(
                ticket_ctx, title=title, role=ROLE_TICKET, started=started,
                pr_url=None, review_round=0, priority=priority,
                language_code=language.of(config),
                status_url=config.status_url,
            ))),
        )
        output = pi_session.run_ticket_agent(
            issue, replace(config, run_id=run_id), source_repo,
            progress=LiveProgressThrottle(
                ticket_ctx, publisher, title=title, role=ROLE_TICKET,
                started=started, pr_url=None, review_round=0,
                priority=priority,
            ),
        )
        if not output:
            raise RuntimeError("ticket-only Agent returned no content")
        comment_issue(
            number, repo=source_repo,
            body=(user_summary.notice(
                run_marker(run_id), "runner.ticket_only_delivered",
                language_code=language.of(config),
                status_url=config.status_url, issue=number,
                title=issue.get("title"), run_id=run_id,
            ) + f"\n\n{output}"),
        )
        close_issue(int(number), repo=source_repo)
        # It never enters the PR/review states: every delivery stage is
        # cleared through the one transition table (no `ai-merged`
        # terminal — the Issue is closed).
        apply_label_patch(
            number, repo=source_repo, event=EVENT_CLOSED_WITHOUT_PR,
        )
        publish(
            action=lambda: publisher.milestone(language.text(
                language.of(config), "runner.ticket_only_milestone",
                run_info=run_info.text(),
            )),
        )
        publish(
            action=lambda: publisher.finish(progress_body_with_outcome(progress_state(
                ticket_ctx, title=title, role=ROLE_TICKET, started=started,
                pr_url=None, review_round=0, priority=priority,
                language_code=language.of(config),
                status_url=config.status_url,
            ), outcome=language.text(
                language.of(config), "runner.ticket_only_outcome",
            ))),
        )
        event(
            "run_end", run=run_id, issue=issue_context(source_repo, number),
            role=ROLE_TICKET, result="ticket_only",
            elapsed=format_duration(time.monotonic() - started),
        )
        return "ticket-only"
    except Exception as exc:
        LOGGER.exception("issue=%s ticket-only failed", number)
        implementation_delivery.report_ticket_only_failure(
            issue, config, source_repo, run_id, run_info, publisher,
            publish, exc,
        )
        raise


def _agent_delivery_boundary(worktree: Path) -> tuple[str, str]:
    """Return the agent's commit boundary as (HEAD, dirty status).

    The Runner-owned runtime paths are pinned in the worktree's LOCAL
    exclude BEFORE the check, so a task that renamed the
    tracked .gitignore (the #246 scene) cannot make the Runner's own
    state look like agent leftovers. Only Runner-owned runtime paths
    that remain (the exclude write raced or the path appeared after it)
    are repaired by re-writing the exclude — deterministic, no git add,
    no deletion, no arbitrary whitelisting. Shared by the dev closeout
    (`deliver_pr`) and the ops closeout.
    """
    pi_session.apply_runner_runtime_excludes(worktree)
    dirty = run_command(["git", "status", "--porcelain"], cwd=worktree)
    if dirty and pi_session._is_runner_runtime_only(dirty):
        pi_session.apply_runner_runtime_excludes(worktree)
        event(
            "runner_runtime_exclude_repaired",
            status=" ".join(dirty.splitlines()),
        )
        dirty = run_command(["git", "status", "--porcelain"], cwd=worktree)
    head = run_command(["git", "rev-parse", "HEAD"], cwd=worktree)
    return head, dirty


def _push_delivery(
        worktree: Path, *, branch: str, base_branch: str, repo_dir: Path,
        issue: int, source_repo: str, issue_closed_stop: bool,
        git_transport: str = "ssh",
) -> tuple[str, dict | None]:
    """Absorb the bases and pushed commits, then push the delivery branch.

    The ONE push sequence of the closeout: the pushed commits are absorbed
    first (Issue #2273), a live delivery also absorbs the base branch and,
    for a fork, the parent's current default branch (Issue #2536), then the
    plain push lands and the remote head is verified. Returns the landed
    head and the fork handover record (None for a non-fork delivery).
    """
    delivery_push.absorb_pushed_commits(
        worktree, branch, repo_dir=repo_dir,
    )
    fork_record = None
    if not issue_closed_stop:
        # A stopped session's worktree carries uncommitted edits and a
        # base merge needs a clean tree; this branch opens no PR.
        delivery_push.absorb_advanced_base(
            worktree, base_branch, branch, repo_dir=repo_dir,
        )
        # A fork delivery is handed upstream later: absorb the PARENT's
        # current default branch before the push. A non-fork/unreadable
        # parent is a no-op.
        fork_record = fork_handover.bring_up_to_date(
            worktree, repo=source_repo, repo_dir=repo_dir, issue=issue,
            transport=git_transport,
        )
    # Plain push of the task branch (never a force push), then verify the
    # remote head: the PR must be created from exactly this head, re-read
    # after the absorb (a base merge advanced it). The remote is the
    # authority (ls-remote, refspec independent: a `--single-branch`
    # clone has no local remote-tracking ref, Issue #898).
    # The leaf absorbs a moved branch and pushes once more (Issue #2530);
    # the returned head is what actually landed.
    local_head = delivery_push.push_delivery_branch(
        worktree, branch, repo_dir=repo_dir,
    )
    remote_head = gitops.remote_branch_head(branch, cwd=worktree)
    if remote_head != local_head:
        event(
            "remote_head_mismatch", level=logging.ERROR,
            expected=local_head, actual=remote_head, branch=branch,
        )
        raise RuntimeError(
            f"remote head {remote_head} does not match the local head "
            f"{local_head} after push origin {branch}"
        )
    # This delivery's first engine-pushed head (Issue #833): the merge
    # record's external_commits subtracts exactly the heads the Runner
    # pushed, and this is the first of them.
    run_state.record_pushed_head(worktree, local_head)
    return local_head, fork_record


def deliver_pr(ctx: RunContext, base_branch: str, base_sha: str, *,
               issue_title: str, repo_dir: Path, language_code: str,
               attribution_footer: bool = True,
               attribution_link: str = "https://github.com/orbi-build/orbi",
               issue_closed_stop: bool = False,
               git_transport: str = "ssh",
               ) -> str | None:
    """The Runner completes the deterministic delivery closeout.

    The Agent stops at the committed delivery (code, tests,
    commit on the task branch). Everything after is deterministic and
    owned by the Runner — the Agent no longer fetches the base, merges
    it, pushes or creates the PR:

    1. commit boundary: the worktree is clean and HEAD advanced past
       the frozen base — the Runner never commits uncommitted changes
       or expands the Agent's commit boundary (fail fast);
    2. base freshness: fetch under the base-sync lock; when
       the base advanced, a plain `git merge origin/<base>` absorbs it;
       a conflict is aborted (the worktree returns to the Agent's exact
       commit boundary) and the PR opens on the Agent's head — the
       existing review loop absorbs the base in-session, the state
       machine is unchanged;
    3. push: the commits the delivery branch already carries are
       absorbed first (`orbi.delivery_push`, Issue #2273 — a
       restarted session's pushed commits must not be a rejected push),
       the fork's parent default branch is absorbed for a fork
       (`orbi.fork_handover`, Issue #2536), then a plain push of the task
       branch (never a force push), verified against the remote head;
    4. PR: exactly one open PR of the branch — created by the Runner
       with the run marker and `Fixes #<issue>` in the body when absent,
       verified by `verify_pr` with `require_latest_base=False` (this
       function just fetched and merged the base itself).

    A human may close the Issue while the delivery is in flight: the
    session's steering poll then stops the session itself (Issue #2468) and
    reaches this closeout with `issue_closed_stop=True` — an INTERRUPTED
    delivery, not a finished one, so the commit-boundary guards below do not
    apply, only the committed HEAD is pushed and no base merge runs. The
    Issue state is read directly after the push and before the PR creation;
    a CLOSED Issue returns None — the pushed branch keeps the work, the
    Issue gets one explanatory comment, and no PR is opened. A stop that
    committed nothing pushed no branch, so its comment says nothing was kept
    and names none (Issue #2475). An Issue that reads OPEN again (reopened)
    is never turned into a PR either: the interrupted session's commit is
    not a finished delivery, so the run fails as recoverable and the next
    tick resumes it.
    """
    worktree = ctx.worktree
    branch: str = ctx.branch
    run_id: str = ctx.run_id
    issue: int = ctx.issue
    source_repo: str = ctx.source_repo
    current_branch = run_command(
        ["git", "branch", "--show-current"], cwd=worktree,
    )
    if current_branch != branch:
        raise RuntimeError(
            f"Pi changed branch: expected={branch} actual={current_branch}"
        )
    # Commit boundary: the Agent's delivery is the committed worktree state.
    local_head, dirty = _agent_delivery_boundary(worktree)
    if issue_closed_stop:
        # A session the closed-Issue poll stopped (Issue #2468) is not a
        # delivery to verify: whatever it committed is pushed, nothing is.
        committed = local_head != base_sha
    else:
        if dirty:
            event(
                "delivery_uncommitted_changes", level=logging.ERROR,
                branch=branch, status=" ".join(dirty.splitlines()),
            )
            raise RecoverablePiFailure(
                f"the agent left uncommitted changes in the worktree "
                f"({dirty.strip()}); the runner never commits uncommitted "
                "changes or expands the agent's commit boundary"
            )
        # Commit boundary: an empty commit advances HEAD past the frozen
        # base without changing a file, and a HEAD still on the base is
        # no delivery either — both stop here (Issue #1581).
        run_state.delivery_commit_guard(
            worktree, local_head=local_head, base_sha=base_sha, branch=branch,
        )
        committed = True
    fork_record = None
    if committed:
        local_head, fork_record = _push_delivery(
            worktree, branch=branch, base_branch=base_branch,
            repo_dir=repo_dir, issue=issue, source_repo=source_repo,
            issue_closed_stop=issue_closed_stop,
            git_transport=git_transport,
        )
    # The closed-Issue guard runs AFTER the push (the work stays on the
    # branch for the human) and BEFORE the PR creation. `gh issue view` is a
    # direct, strongly consistent read, as `has_in_progress_label` relies on.
    details = issue_view(issue, "state", repo=source_repo,
                         cwd=worktree, timeout=30)
    state = details.get("state") if isinstance(details, dict) else None
    if state not in ("OPEN", "CLOSED"):
        raise ValueError("issue view state must be OPEN or CLOSED")
    if state == "CLOSED":
        body = f"{run_marker(run_id)}\n" + language.text(
            language_code, stop_comment_key(committed),
            branch=branch, run_id=run_id,
        )
        comment_issue(issue, repo=source_repo, body=body)
        event(
            "delivery_issue_closed", branch=branch, issue=issue,
            repo=source_repo,
        )
        return None
    if issue_closed_stop:
        # Stopped by the closed poll, but the Issue reads OPEN again
        # (reopened): what the interrupted session committed is no delivery
        # to open a PR from — the next tick resumes the same run.
        raise RecoverablePiFailure(
            "the Pi session was stopped because the Issue was closed, but "
            f"the Issue reads {state} again; the next tick resumes the "
            "same run"
        )
    # Exactly one open PR of the branch: create it when absent (the PR
    # body contract is the Runner's obligation now) and
    # verify it with the full PR contract (exactly one open PR, base,
    # head, run marker, `Fixes #<issue>`, URL). The verify step skips
    # its own base re-fetch: this function just fetched and merged it.
    if open_pr_for_branch(worktree, branch) is None:
        body = (
            f"{run_marker(run_id)}\n\n"
            f"Fixes #{issue}\n\n"
            f"{issue_title} (run_id={run_id})\n"
        ) + contribution_policy.pr_body(worktree)
        if attribution_footer:
            body += "\n" + pr_attribution_footer(
                issue, attribution_link, language_code=language_code,
            ) + "\n"
        # A transient GitHub hiccup must not throw away a finished
        # delivery: the create goes through the bounded write retry, and
        # a response lost after GitHub actually created the PR is caught
        # by the idempotency hook instead of producing a duplicate.
        run_gh_write_command(
            [
                "gh", "pr", "create", "--base", base_branch,
                "--head", branch, "--title", issue_title, "--body", body,
            ],
            cwd=worktree,
            command_runner=run_command,
            already_applied=(
                lambda: open_pr_for_branch(worktree, branch) is not None
            ),
        )
        event(
            "pr_created", branch=branch, base_branch=base_branch,
            issue=issue,
        )
    if fork_record is not None:
        # The SAME CI the delivery already merges on runs on the updated
        # head; its result is recorded for the progress comment (#2536).
        fork_handover.verify_updated_head(
            worktree, repo=source_repo, head=local_head, issue=issue,
            record=fork_record,
        )
    return pr_verification.verify_pr(
        ctx, base_branch, repo_dir=repo_dir, require_latest_base=False,
    )


def delivery_head_advanced(worktree: Path, base_sha: str) -> bool:
    """True when the task branch has commits beyond the frozen base."""
    head = run_command(["git", "rev-parse", "HEAD"], cwd=worktree)
    return head != base_sha


def _dispatch_release(issue: dict, config: config_domain.RunnerConfig,
                      source_repo: str) -> IssueResult:
    """Deliver a RELEASE-scene ticket through the deterministic release
    state machine: a first-class task type that NEVER enters
    the normal `run_pi` development path (scope verification, gates,
    tests, tag, GitHub Release)."""
    number = int(issue["number"])
    # `orbi.release_run` is imported lazily here: the release state
    # machine is only reachable on a release tick, and the module-level
    # imports above stay limited to the release constants.
    #
    # The ready scan's stale snapshot can hand an
    # already-claimed release ticket to a second live runner. The
    # dev path got the direct-read yield in #658; the release path
    # needs the same semantics — an in-progress release owned by a
    # LIVE co-runner is yielded this tick (never run the state
    # machine concurrently); an orphaned one (this runner is alone)
    # still resumes inside process_release (#98 restart resume).
    # The millisecond truly-simultaneous window remains, exactly as
    # documented for #658 — the label write is not a CAS.
    if has_in_progress_label(number, source_repo):
        slot_dir = config.slot_dir
        max_concurrency = config.max_concurrency
        if (slot_dir is not None and max_concurrency is not None
                and _another_live_runner(slot_dir, max_concurrency)):
            event(
                "claim_yield",
                issue=number,
                reason="release_in_progress_live_runner",
            )
            return IssueResult("claim-yielded", None)
    from orbi import release_run

    return IssueResult(
        "release", release_run.process_release(issue, config, source_repo),
    )


def _dispatch_content_only(issue: dict, config: config_domain.RunnerConfig,
                           source_repo: str) -> IssueResult:
    """Deliver a CONTENT_ONLY-scene ticket through the ticket-only
    content agent: no execution, the deliverable posted to the Issue."""
    process_ticket_only(issue, config, source_repo)
    return IssueResult("ticket-only", None)


def _gather_claim_facts(issue: dict, config: config_domain.RunnerConfig,
                        source_repo: str,
                        repo_policy: RepoPolicy | None) -> DeliveryFacts:
    """Gather the claim facts of one attempt (the dispatch's first step).

    The probe sequence is `process_issue`'s prologue, order unchanged:
    the attempt binds its run id before any other step is logged,
    the repository policy applies, the live
    `ai-in-progress` state is read directly, then the
    fresh-claim probes (the stable branch's open PR, the branch
    existence, the external takeover of a marker ticket) or the
    in-flight probes (the external takeover, the resume worktree) run.

    A resume worktree that cannot be verified is RECORDED as
    `resume_error`, not raised here: the handler reports it after its
    claim-yield guard, so a live co-runner's claim is never blocked
    from under it — the order the classification refactor inherited.
    """
    number = int(issue["number"])
    # The run id is generated once per attempt and bound BEFORE any
    # other step is logged, so every journal line of the attempt
    # carries it — including the claim-time lines of the restart resume
    # scan below. It is bound before
    # the repository-policy read so a forbidden/malformed
    # repository file blocks the claim with a run-marked comment.
    run_id = new_run_id()
    set_run_id(run_id)
    # Repository-level config-as-code: the caller resolved
    # `.github/orbi.toml` (or the entry's `config_path`) from the source
    # repo's default branch tip ONCE for the whole delivery (a missing
    # file is the None no-op) and it is applied here per key over the host
    # config (D3, idempotent — the tick already applied it). A file that
    # exists but violates the schema never reaches this point: the caller
    # blocked the claim fast with the offending keys.
    repo_config_fields: dict = {}
    if repo_policy is not None:
        config = apply_repo_policy(config, source_repo, repo_policy)
        # D4 change visibility: the previous run's sha is read from the
        # trusted Orbi comments (best-effort audit), and the previous
        # policy is re-read from its blob for the effective diff summary.
        previous_sha = previous_repo_config_sha(number, source_repo)
        previous_policy = (
            read_repo_config_at(
                source_repo, previous_sha,
                path=config_domain.repository_config_path(config, source_repo),
                run_command=run_command,
            ) if previous_sha else None
        )
        repo_config_fields = repo_config_audit(
            repo_policy.sha, repo_policy,
            previous_sha=previous_sha,
            previous_policy=previous_policy,
        )
    base_branch = config.base_branch
    # The queue label is the one overridable role; every other role
    # comes from the engine's labels.toml (Issue #2347).
    dispatch_label = (delivery_labels.queue_label(config.dispatch_label))
    claim_labels = label_name_set(issue)
    stable_branch = task_branch(source_repo, number)
    in_progress = has_in_progress_label(number, source_repo)
    takeover_pr: dict | None = None
    external_takeover = False
    stable_branch_present = False
    resume_scene: tuple[str, Path] | None = None
    resume_error: Exception | None = None
    if (not in_progress
            and (dispatch_label in claim_labels
                 or delivery_labels.FIX_NEEDED_LABEL in claim_labels)):
        # A scene-less fix-needed delivery selected by the resumable scan
        # reaches this same stable-branch takeover as a queued fresh claim.
        # The open PR skips implementation and a new trusted scene is written
        # before review; an absent PR keeps classification unclaimable.
        takeover_pr = open_pr_for_branch(config.repo_dir, stable_branch)
        stable_branch_present = stable_branch_exists(
            config.repo_dir, stable_branch,
        )
        if takeover_pr is None:
            # A triage Issue whose body routes to an EXTERNAL
            # contributor PR takes that PR over for review FIRST — the
            # same takeover primitive as a stable-branch PR (run_pi is
            # skipped, the PR goes straight to the delivery wait loop).
            takeover_pr = external_takeover_pr(
                config.repo_dir, issue.get("body"), source_repo,
                base_branch,
            )
            external_takeover = takeover_pr is not None
        route = claim_route(
            claim_labels,
            branch_exists=stable_branch_present,
            open_pr=takeover_pr is not None,
            ready_label=dispatch_label,
        )
        event(
            "fresh_claim_route", issue=number, branch=stable_branch,
            route=route, open_pr=takeover_pr is not None,
        )
        if route == "review":
            event("delivery_takeover", issue=number, branch=stable_branch,
                  pr=takeover_pr.get("url"))
    if in_progress:
        # An in-flight external takeover (the run died between
        # the worktree creation and the opened-PR transition) must NOT
        # resume into `run_pi` on the contributor's branch — the external
        # PR, when still open, is the takeover delivery.
        takeover_pr = external_takeover_pr(
            config.repo_dir, issue.get("body"), source_repo, base_branch,
        )
        external_takeover = takeover_pr is not None
        try:
            resume_scene = worktree_resume_scene(
                config.repo_dir, source_repo, number,
            )
        except Exception as exc:
            # The worktree of this issue exists but its run
            # state is missing or corrupt: the same run cannot be
            # verified. Recorded here; the handler fails fast through
            # the terminal failure path (`ai-blocked` + the reason
            # comment) after its yield guard — never a silent fresh
            # redo on top of unknown work.
            LOGGER.exception(
                "issue=%s resume_continue_failed", number,
            )
            resume_error = exc
    return DeliveryFacts(
        # The classification merges the direct read into the query-time
        # labels: a claim that landed in the scan window classifies as
        # RESTART_IN_FLIGHT and the handler's yield guard decides.
        labels=claim_labels
        | ({delivery_labels.IN_PROGRESS_LABEL} if in_progress else frozenset()),
        pr_state="OPEN" if takeover_pr is not None else None,
        body_markers=body_markers(issue.get("body")),
        ready_label=dispatch_label,
        config=config,
        repo_policy=repo_policy,
        run_id=run_id,
        base_branch=base_branch,
        dispatch_label=dispatch_label,
        claim_labels=claim_labels,
        in_progress=in_progress,
        stable_branch=stable_branch,
        stable_branch_present=stable_branch_present,
        takeover_pr=takeover_pr,
        external_takeover=external_takeover,
        resume_scene=resume_scene,
        resume_error=resume_error,
        repo_config_fields=repo_config_fields,
    )


def _dispatch_implementation(issue: dict, source_repo: str,
                             facts: DeliveryFacts,
                             *, ops: bool) -> IssueResult:
    """Run one implementation scene to its delivery outcome.

    The handler of FRESH_CLAIM (the normal dev delivery),
    RESTART_IN_FLIGHT (the restart resume), EXTERNAL_TAKEOVER
    (the contributor-PR takeover) and OPS (the full-execution ops
    session: the same claim, worktree and run
    machinery — no command whitelist exists anywhere — with the ops
    playbook instead of the dev one and an evidence-on-the-Issue
    closeout when the session delivers no commit). `facts` carries the
    gathered probe results; the classified scene chose this handler.

    The four scene handlers and their one shared closeout live in
    `implementation_delivery` (the Article 3.2 split, Issue #2168); this
    entry keeps its signature, rechecks the scene-less takeover and
    dispatches by scene.
    """
    number = int(issue["number"])
    # The scene-less #1216 takeover was selected only because the scan saw
    # an open stable-branch PR. Recheck it in the dispatch gather: the
    # decision reads the scene and the re-probed PR (never the dispatch
    # label's absence, which the claim produces — Issue #2309), so a PR
    # that closed in the window yields instead of re-implementing the
    # branch. A later human re-open/requeue supplies a new claimable fact.
    if (delivery_labels.FIX_NEEDED_LABEL in facts.claim_labels
            and not facts.in_progress
            and facts.takeover_pr is None):
        event(
            "claim_yield", issue=number,
            reason="scene_less_fix_pr_not_open",
        )
        return IssueResult("claim-yielded", None)
    return implementation_delivery.dispatch_implementation(
        issue, source_repo, facts, ops=ops, run_id=facts.run_id,
        hooks=implementation_delivery.ImplementationHooks(
            deliver_pr=deliver_pr,
            agent_delivery_boundary=_agent_delivery_boundary,
            cleanup_worktree=cleanup_task_worktree,
            progress_publisher=ProgressPublisher,
            format_end_scene=format_end_scene,
            runner_health=runner_health,
            another_live_runner=_another_live_runner,
        ),
    )


# The scene dispatch tables. Phase one routes the
# task-type scenes off the ticket-face facts alone — before any attempt
# state is bound: a release or content ticket never binds a run id and
# never applies the repository policy, exactly as before. Phase two
# routes the implementation family off the gathered facts.
_TASK_TYPE_DISPATCH: dict[DeliveryScene, Callable[..., IssueResult]] = {
    DeliveryScene.RELEASE: _dispatch_release,
    DeliveryScene.CONTENT_ONLY: _dispatch_content_only,
}
_DELIVERY_DISPATCH: dict[DeliveryScene, Callable[..., IssueResult]] = {
    DeliveryScene.FRESH_CLAIM: _dispatch_implementation,
    DeliveryScene.RESTART_IN_FLIGHT: _dispatch_implementation,
    DeliveryScene.EXTERNAL_TAKEOVER: _dispatch_implementation,
    DeliveryScene.OPS: _dispatch_implementation,
}


def process_issue(issue: dict, config: config_domain.RunnerConfig, source_repo: str,
                  repo_policy: RepoPolicy | None = None) -> IssueResult:
    """Deliver one claimed Issue by its explicit delivery scene.

    Three steps, at two fact depths: the ticket-face facts
    classify first — the task-type scenes dispatch immediately — then
    the probes gather the claim facts, the classification runs again on
    the full fact set, and the scene's handler is looked up and run.
    The classification is the same pure `classify` the scans run, so
    the pickup and the dispatch cannot disagree about the scene (the
    #726 class of two-layer inconsistency).

    A classified scene outside the dispatch tables means the ticket's
    state is one only a scan can own (the opened-PR resumes, or a
    terminal state the pickup guards exclude): the implementation
    handler is the fallthrough, exactly the flow the pre-classification
    code ran for every non-task-type ticket — the claim decision itself
    stays with the scans.
    """
    number = int(issue["number"])
    # The progress comment's issue line shows the number
    # AND the title in every scene. The scanned issue dict always
    # carries the GitHub title (every scan fetches `title`); a missing
    # or non-string title fails fast here (KeyError / ValueError in
    # `progress.issue_field`) — it is never fabricated.
    title = issue["title"]
    ticket_scene = classify(
        labels=label_name_set(issue), scene=None, pr_state=None,
        body_markers=body_markers(issue.get("body")),
    )
    task_handler = _TASK_TYPE_DISPATCH.get(ticket_scene)
    if task_handler is not None:
        return task_handler(issue, config, source_repo)
    try:
        facts = _gather_claim_facts(issue, config, source_repo, repo_policy)
    except gh_rate_limit.GitHubRateLimited:
        # The primary rate limit keeps its own tick ending (Issue #2482).
        raise
    except gh_response.GitHubRequestFailed as exc:
        # A failed claim-time read is the same fail-open the claim scans
        # already apply: the Issue is never claimed, the next tick retries
        # it, and the tick ends with ONE structured line instead of a
        # traceback (Issue #2558).
        event(
            "claim_read_failed", level=logging.ERROR, issue=number,
            reason=failure_detail(exc),
        )
        return IssueResult("claim-read-failed", None)
    delivery = facts.classify_scene()
    handler = _DELIVERY_DISPATCH.get(delivery)
    if handler is None:
        handler = _dispatch_implementation
    return handler(issue, source_repo, facts,
                   ops=delivery is DeliveryScene.OPS)


def _finish_progress(
    number: int, run_id: str | None, source_repo: str,
    worktree: Path | None, branch: str | None, pr_url: str,
    detail: str, next_step: str, title: str, outcome: str,
    role: str = ROLE_REVIEW, review_round: int = 0,
    priority: str = "normal", *,
    language_code: str, status_url: str | None = None,
) -> None:
    """Finish the tracked progress comment with the terminal scene.

    One function for both terminal scenes: `outcome` is
    the scene headline — `blocked` (the terminal failure,
    the same body the `process_issue` failure path writes) or
    `fix_needed` (the recoverable failure that keeps the
    Issue in the automatic fix loop, the next timer resuming the same
    run, branch, worktree and PR). `title` is the issue's GitHub title:
    the scene shows `#<number> <title>` like every other
    progress scene; it is required, never fabricated.

    `ensure` finds the run's existing progress comment by its hidden
    marker (PATCHing it in place) or creates it when the run never
    reached one; either way the scene is the final state. `role`,
    `review_round` and `priority` are the actual role, completed
    review rounds and pickup priority of the run: the caller derives
    them from the Issue's trusted review-round comments and labels,
    so the terminal comment never shows a stale hardcoded role/round
    (review round 2, PR #42). The only post-PR role is
    `review` (the review session fixes findings in the same session),
    so the default is `ROLE_REVIEW`.
    """
    if run_id is None:
        return
    publisher = ProgressPublisher(
        number, source_repo, run_id, run_command=run_command,
        language_code=language_code, status_url=status_url,
    )
    publisher.ensure(progress.finish_progress_body(
        number=number, title=title, run_id=run_id, role=role,
        branch=branch, worktree=worktree, pr_url=pr_url,
        review_round=review_round, priority=priority, detail=detail,
        next_step=next_step, outcome=outcome, source_repo=source_repo,
        language_code=language_code, status_url=status_url,
    ))


# Unreferenced (dead) phrase, deliberately outside the Issue #1260 move.
_FIX_NEEDED_PHRASE = (
    "; the Issue stays ai-fix-needed and the next tick resumes the "
    "same run, branch, worktree and PR"
)


def delivery_step(pr_url: str, issue: dict, config: config_domain.RunnerConfig,
                  source_repo: str, *, external_takeover: bool = False) -> None:
    """Run ONE step of an opened-PR delivery: the resume path IS the path.

    The old `wait_for_delivery` held the slot in a sleep loop until the
    PR merged or failed, and the resume logic ran only when that process
    died — the most important path was the least-travelled one (Issue
    #788). The waiting primitive (#381/#763) is now the ONLY mechanism:
    this function performs at most ONE state transition per tick and
    returns; `main` releases the slot in its `finally`, and the next
    tick's `pick_resumable_delivery` classifies the same delivery
    RESUME_REVIEW and runs the next step. A crash loses at most the
    current Pi session, and the slot is held only while a Pi actually
    runs. No sleep exists on this path:

    - PR `MERGED` -> terminal: the delivery is done. An EXTERNAL
      takeover additionally closes the triage Issue with
      the merge evidence — the contributor's PR body carries no
      `Fixes #N` for this Issue, so GitHub never closes it natively
      (合并外部 PR 即关票); the close is bookkeeping of an already
      merged fact and its failure is logged, never a rewrite;
    - PR `CLOSED` without merge -> terminal failure: the Issue is
      marked `ai-blocked` (removing `ai-pr-opened`/`ai-fix-needed`)
      with a failure comment carrying the run marker. An EXTERNAL
      takeover is the exception: the contributor withdrew
      the PR or a maintainer rejected it — that is the 放弃/不可修
      fallback, so the Issue is requeued to `ai-ready` and the next
      claim redoes the fix internally;
    - CI pending on the open PR -> one `delivery_ci_pending` journal
      line, then return: "pending" is a state, not a sleep. The next
      tick re-reads it with one PR call (under the gh read retry and
      rate-limit guards); no label changes, no round consumed;
    - otherwise -> ONE review round (`_run_review_round`): the label
      read/repair, the resumable gate, the human acceptance gate
      (the waiting primitive returns the ticket to
      `ai-ready` while column 2 is non-empty), the independent review
      of the frozen PR — the only blocking phase, a Pi subprocess —
      and the merge gate, whose own intermediate states (pending CI,
      UNKNOWN mergeability) defer the merge to a later tick the same
      way. Findings or a failed gate leave `ai-fix-needed`; the next
      tick resumes the same run, branch, worktree and PR.
    """
    number = int(issue["number"])
    # The progress comment's issue line shows the number
    # AND the title in every scene; the scanned issue dict always
    # carries the GitHub title (every scan fetches `title`) — a
    # missing or non-string title fails fast, never fabricated.
    title = issue["title"]
    run_id = current_run_id()
    marker = run_marker(run_id) if run_id else ""
    # Pickup priority: derived from the scanned issue's
    # labels (the resumable/in-flight scans fetch `labels`), so the
    # progress comment of a resumed P0 delivery keeps showing `p0`
    # through review/merge.
    priority = issue_priority(issue)
    event(
        "delivery_awaiting", issue=number, pr=pr_url, priority=priority,
    )
    publish = functools.partial(
        safe_publish, run_id=run_id, issue=number,
        source_repo=source_repo, role=ROLE_REVIEW,
    )

    state, rollup = check_permission.read_rollup(
        pr_url, source_repo, issue, config, run_id)
    if state is None:
        return
    if state == "OPEN":
        event(
            "delivery_ci", issue=number, pr=pr_url,
            checks=",".join(check_summaries(rollup)) or "none",
        )
    if state == "MERGED":
        event(
            "delivery_merged", issue=number, pr=pr_url,
        )
        if external_takeover:
            # Merging the external PR closes the triage
            # Issue (the PR body has no `Fixes #N` for it).
            resume_verification._close_external_triage_issue(
                number, source_repo, pr_url, marker, run_id,
                language_code=language.of(config),
            )
        return
    if state == "CLOSED":
        if external_takeover:
            # The external PR was closed without a merge
            # (contributor withdrew, or a maintainer rejected it) —
            # the 放弃/不可修 fallback. The Issue returns to the
            # ready queue and the next claim redoes the fix
            # internally; the closed PR keeps the supersession story
            # in its thread.
            event(
                "external_takeover_closed", issue=number, pr=pr_url,
            )
            resume_verification._requeue_closed_external_takeover(
                number, source_repo, pr_url, marker, run_id,
                language_code=language.of(config),
                status_url=config.status_url,
                ready_label=delivery_labels.queue_label(config.dispatch_label))
            return
        event(
            "delivery_closed_unmerged", issue=number, pr=pr_url,
        )
        # The blocked patch leaves the terminal state `ai-blocked`
        # alone.
        body = user_summary.notice(
            marker, "runner.pr_closed_comment", pr_url=pr_url,
            language_code=language.of(config), status_url=config.status_url,
            issue=number, title=issue.get("title"),
        )
        post_blocked_comment(
            number, repo=source_repo, body=body,
            language_code=language.of(config),
            ready_label=delivery_labels.queue_label(config.dispatch_label),
        )
        if run_id:
            # The blocked-scene progress publishing is
            # bypass — a 404 here must not escape the step (the
            # terminal bookkeeping above already completed and the
            # slot must be released).
            publish(
                action=lambda: ProgressPublisher(
                    number, source_repo, run_id,
                    run_command=run_command,
                    language_code=language.of(config),
                    status_url=config.status_url,
                ).milestone(
                    language.text(
                        language.of(config),
                        "runner.pr_closed_milestone", pr_url=pr_url,
                    )
                ),
            )
            # The blocked scene carries the actual role and the CURRENT
            # PR's review round (review round 2, PR #42): both opened-PR
            # states are review states (the review session fixes findings
            # in the same session), so the role is always `review`, and
            # the round is the one the review is on — the value the review
            # loop uses, recovery reset included, never a recount of an
            # earlier PR's rounds (Issues #1772, #1779; GitHub is the store).
            blocked_round = failure_report.current_review_round(
                issue_comments(number, repo=source_repo),
                number=number, repo=source_repo)
            # The tracked progress comment becomes the blocked scene:
            # the same terminal body the other failure
            # paths write, with the next-step reason.
            publish(
                action=lambda: _finish_progress(
                    number, run_id, source_repo, None, None,
                    pr_url,
                    language.text(
                        language.of(config),
                        "runner.pr_closed_reason", pr_url=pr_url,
                    ),
                    language.text(
                        language.of(config),
                        "runner.pr_closed_next_step",
                    ),
                    title=title,
                    outcome="blocked",
                    role=ROLE_REVIEW, review_round=blocked_round,
                    priority=priority,
                    language_code=language.of(config),
                    status_url=config.status_url,
                ),
            )
        return
    # The pre-review CI gate. Pending checks defer the whole delivery — the
    # review never starts against a head whose CI has not concluded, so no Pi
    # session is spent on a state a later read replaces, and the Issue says
    # which commit Orbi waits for (Issue #2304). A failed check still runs the
    # review: the review session is the fixer, and the merge gate re-reads
    # the CI of the verdict's head one-shot.
    pending, _failed, _passed = classify_checks(rollup)
    if pending:
        waiting_checks.defer_pending(
            pr_url, pending, issue, source_repo, run_id,
            language.of(config), config.status_url)
        return
    # One OPEN round — the label read/repair, the
    # resumable gate, one independent review of the frozen PR and
    # the whole failure classification — lives in
    # `_run_review_round`. True (merged this round), False (findings or
    # a deferred merge, the next tick resumes) and None (a terminal
    # state was already handled: ai-blocked, or the recoverable
    # ai-fix-needed scene the next tick resumes) all end the step here;
    # the next tick's resume scan runs the next step. An EXTERNAL
    # takeover never produces True (Issue #842, decision D2): its clean
    # verdict ends at the triage stop inside
    # `review_and_merge_if_clean` — `ai-blocked`, the maintainer
    # decides the merge.
    review_merge._run_review_round(
        pr_url, issue, config, source_repo, checks=rollup,
    )


def _preflight(config: config_domain.RunnerConfig) -> None:
    """Run the Runner tick's pre-slot startup checks (fail fast).

    Every pre-claim check lives here as one reusable unit, so the tick
    entry (`main`) stays a thin `argparse -> preflight -> slot ->
    dispatch -> finally` spine and the same checks can be exercised
    independently (doctor and other callers) without re-inlining them.
    Order is significant: the editable CLI refresh and the
    source-freshness gate precede the unit-drift and transport checks,
    and all of them precede any slot or claim.
    """
    tick_reads.begin()
    # Resolve every effective per-repository title before taking a slot. A
    # repository policy may override the host value, so validating only the
    # host value (or only the first source repository) can still leave a fresh
    # claim silently scoped to a title that does not exist.
    for repo in config.source_repos:
        milestone, label, _ = resolve_repo_context(config, repo, config.active_milestone)
        milestone_bookkeeping.validate_active_milestone(repo, milestone, label)
    # Editable CLI install refresh: BEFORE any slot or
    # claim the tool env's editable metadata must match the checkout's
    # packaging inputs — a merged packaging change (entry point,
    # version or dependency in `pyproject.toml`) would otherwise make
    # the NEXT CLI process die before the Runner can start (the #158
    # incident shape; since the src layout, a new package
    # module needs no reinstall). Unchanged: no uv call (no
    # per-tick reinstall); changed or first install: ONE lock-
    # protected editable force reinstall (the SAME base-sync flock the
    # service template's ExecStartPre uses — two instances starting in
    # the same tick serialize, the second reuses the first's result).
    # A failing install fails the start with the structured
    # `cli_install_failed` line (reason + fix command): no slot, no
    # claim, no label change. Runs ONLY in the Runner tick entry (the
    # bare CLI) — the subcommands never install. The implementation
    # lives in THIS module (see the NOTE at the top): a separate new
    # module would not be importable in the stale-finder tool env, and
    # the refresh that repairs the finder could never run.
    # The CLI self-update acts on the deployment home, never
    # on the delivery checkout (repo_dir may be a foreign repo X without
    # any orbi packaging input).
    refresh_cli_install(config.deploy_home, run_command=run_command)
    # Startup source freshness: BEFORE any slot or claim, prove that the
    # code THIS process executes is the fetched origin/main head (the
    # import source's checkout HEAD for an editable install, the installed
    # version vs the latest release tag for a non-editable one — all local
    # git reads). The 09-07 incident: an editable install into an old issue
    # worktree made the preflight sync a checkout the process never
    # executed, so the stale engine failed deliveries invisibly. A stale or
    # unverifiable source logs the structured `runner_source_stale` line
    # (facts + fix) and fails the start: no slot, no claim, no label
    # change. `allow_stale_runner: true` downgrades it to a warning
    # (explicit offline escape hatch, never silent).
    runner_source.check_runner_source_freshness(config, run_command=run_command)
    # Deployment consistency: BEFORE any slot or
    # claim the installed scheduler units must match the repo templates
    # (the templates the ExecStartPre-synced checkout just loaded).
    # Drift is self-healed with the SAME idempotent install (copy the
    # templates, reload the scheduler, enable the schedules — never
    # start/stop/restart the service: a currently RUNNING task is never
    # interrupted) and re-verified with the SAME comparison. Drift
    # that survives the sync — or a failing install step — logs a
    # structured `unit_drift` line per unit and fails fast: this
    # start takes no slot, claims no Issue and changes no label.
    try:
        check_unit_drift(
            config.deploy_home, unit_name=config.unit_name,
            max_concurrency=config.max_concurrency,
            insights=config.insights_timer, run_command=run_command,
        )
    except UnitDriftError:
        sync_drifted_units(
            config.deploy_home, unit_name=config.unit_name,
            max_concurrency=config.max_concurrency,
            insights=config.insights_timer, run_command=run_command,
        )
    # Task-worktree reclamation: closed-Issue worktrees past
    # the retention window are bounded garbage — reclaim them at the tick
    # start beside the drift check, NOT through a manual command nobody
    # remembers to run. Idempotent, bounded and never fatal: a reclaim
    # failure is a `worktree_reclaim_failed` line, never a failed start.
    try:
        reclaim_released_worktrees(config)
    except gh_rate_limit.GitHubRateLimited:
        raise
    except Exception:
        LOGGER.exception("worktree_reclaim_failed")
    # Remote delivery-branch reclamation: a merged PR's `orbi/*` branch
    # is unreachable evidence and otherwise stays on the remote forever.
    # Bounded, idempotent, never fatal: one delete failure is a warning.
    try:
        reclaim_merged_delivery_branches(config, list_prs=github.list_pull_requests)
    except gh_rate_limit.GitHubRateLimited:
        raise
    except Exception:
        LOGGER.exception("branch_reclaim_failed")
    # Notify bypass (Issue #1673): bind this tick's config and token once.
    notify.tick_start(config)
    # Git transport preflight: BEFORE any slot or
    # claim the deployment checkout's git transport must be the
    # CONFIGURED one (orbi.toml `git_transport`, default "ssh") and
    # reachable (the task worktrees share the checkout's single
    # `origin` remote, so the worktree's fetch/push — including
    # `.github/workflows/*.yml` — uses it). A broken transport fails
    # the start with the structured reason: no slot, no claim, no
    # label change, no fallback. The `gh` token (GitHub API) is
    # untouched.
    try:
        transport = check_transport(
            config.repo_dir, config.source_repos,
            run_command=run_command, migrate=False,
            mode=config.git_transport,
        )
    except TransportError as exc:
        event(
            "transport_check_failed", level=logging.ERROR,
            repo_dir=config.repo_dir, source_repos=config.source_repos,
            reason=exc,
        )
        raise
    event(
        "transport", result="clean",
        remote=transport.get("remote", "-"),
        protocol=transport.get("protocol", "-"),
        url=transport.get("url", "-"),
        ssh_reachable=transport.get("ssh_reachable", "-"),
        transport_reachable=transport.get("transport_reachable", "-"),
    )
    # The self-health check runs once per tick after the claim decision
    # (in `main`'s completion path): a stale pickup is judged after the
    # same tick's claim, so the first ticket after a quiet queue is not
    # reported stale (Issue #2726). It stays a pure bypass.


def log_ready_outside_milestone(
    repos: Sequence[str], active_milestone: str | None,
    config: config_domain.RunnerConfig | None = None,
) -> bool:
    """Report ready Issues excluded by the configured milestone scope.

    This is idle-path diagnostics only. A failed query must preserve the
    existing ``no_ready_issue`` outcome so observability cannot change the
    delivery decision.
    """
    if active_milestone is None:
        return False
    outside_by_repo: list[tuple[str, str, int]] = []
    for repo in repos:
        milestone, dispatch_label, _policy = resolve_repo_context(
            config, repo, active_milestone,
        )
        try:
            issues = list_issues(
                repo, state="open", label=dispatch_label,
                json_fields="number,milestone", limit=1000, timeout=30,
            )
            outside = [
                issue for issue in issues
                if not isinstance(issue.get("milestone"), dict)
                or issue["milestone"].get("title") != milestone
            ]
        except Exception as exc:
            event(
                "ready_outside_milestone_check_failed", level=logging.ERROR,
                repo=repo, active_milestone=milestone, error=exc,
            )
            return False
        if outside:
            outside_by_repo.append((repo, milestone, len(outside)))
    for repo, milestone, count in outside_by_repo:
        event(
            "ready_outside_milestone", repo=repo,
            active_milestone=milestone, count=count,
        )
    return bool(outside_by_repo)


def _load_valid_config(path: Path) -> config_domain.RunnerConfig | None:
    """Load and validate the tick's config; None after the structured
    failure line (a missing configured path included, Issue #2179)."""
    try:
        config = config_domain.load_config(path)
        validate_config(config)
        validate_execution_source_repos(config.source_repos)
    except config_domain.ConfigFileMissingError as exc:
        LOGGER.error(config_hint.missing_config_message(
            exc.path, config_hint.installed_unit_configs(),
        ))
        return None
    except FileNotFoundError as exc:
        event(
            "config_invalid", level=logging.ERROR,
            reason=f"required path missing: {exc}",
            config=path.resolve(),
            fix="correct that path in this config, or select the intended "
                "deployment config with `--config <path>` or "
                "`ORBI_CONFIG=<path>`",
        )
        return None
    except ValueError as exc:
        event("config_invalid", level=logging.ERROR, reason=exc)
        return None
    return config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", type=Path,
        default=Path(os.environ.get("ORBI_CONFIG", "orbi.toml")),
    )
    args = parser.parse_args(argv)
    configure_logging()
    set_bot_git_identity(os.environ)
    # Stop scene: install the SIGTERM handler BEFORE any
    # other step so every phase of the tick (pre-claim, claim,
    # implement, delivery wait) stops with the active Issue context
    # logged and the live Pi child shut down — never an orphan Pi and
    # never only systemd's generic "Stopped" line. Python only allows
    # signal handlers in the main thread (the CLI entry point always
    # is; in-thread `main()` test calls skip the install).
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _handle_stop)

    config = _load_valid_config(args.config)
    if config is None:
        return 1
    # Self-health check: once per tick, after the tick's claim decision
    # (Issue #2726) — crash loop (#262), repeated same-fingerprint
    # failures (#246) and stale pickup while an eligible ticket stays
    # unclaimed (#2663). Pure bypass: a check failure logs
    # `health_check_failed` and never fails the delivery.
    def run_health_check_once() -> None:
        try:
            runner_health.run_health_check(config, run_command=run_command)
        except Exception:
            LOGGER.exception("health_check_failed")

    try:
        _preflight(config)
    except gh_rate_limit.GitHubRateLimited:
        return 0
    # Concurrency cap: take one slot BEFORE claiming anything. The slot is
    # held for the whole delivery lifecycle (implement -> review -> fix ->
    # merge) and released only after the delivery is merged or terminally
    # failed — or when this process exits (flock on an open descriptor).
    slot = acquire_slot(config.slot_dir, config.max_concurrency, os.getpid())
    if slot is None:
        event(
            "capacity_full", max_concurrency=config.max_concurrency,
            slot_dir=config.slot_dir,
        )
        # No slot means no claim and no delivery: a runner that kept going
        # would work WITHOUT a slot (exceeding `max_concurrency`) and then
        # crash in the `finally` below on `None.release()`.
        run_health_check_once()
        return 0
    picked_up = False
    try:
        claim_lock = acquire_claim_lock(config.slot_dir)
        try:
            selected = claim.pick_next_delivery(
                config.source_repos, config.slot_dir,
                config.max_concurrency,
                config.active_milestone,
                config=config,
                hooks=claim.ResumeHooks(
                    resume_scene=run_state.resume_scene,
                    route_external_pr_ticket=_route_external_pr_ticket,
                    block_scene_failure=failure_report.block_scene_failure,
                    recover_missing_pr_scene=_recover_missing_pr_scene,
                    has_recoverable_pr_scene=_has_recoverable_pr_scene,
                    comment_pr=failure_report.comment_pr,
                ),
            )
            if selected is None:
                # Nothing was selected: the claim window is over, so release
                # it BEFORE the milestone bookkeeping below. That
                # bookkeeping takes the shared base-sync lock and makes
                # GitHub calls, and the hold stays what it is for — the
                # pick -> identity-write window — never a piece of work a
                # co-runner's claim would have to wait for.
                claim_lock.release()
                ready_outside_milestone = log_ready_outside_milestone(
                    config.source_repos, config.active_milestone, config=config,
                )
                if not ready_outside_milestone:
                    LOGGER.info(
                        "source_repos=%s outcome=no_ready_issue",
                        config.source_repos,
                    )
                # Milestone bookkeeping as a pure bypass (Issues #856/#186):
                # ONE entry point arms an existing release ticket, classifies
                # the active Milestone's waiting state and advances/opens the
                # decision notice. A thrown `gh` call or a renamed Milestone
                # must not turn an idle tick into a non-zero exit.
                idle_repo = config.source_repos[0]
                effective_milestone, dispatch_label, repo_policy = resolve_repo_context(
                    config, idle_repo, config.active_milestone,
                )
                if effective_milestone is not None:
                    # The base branch AND `auto_next_milestone` are the repo's
                    # FUSED values (entry fallback, then the policy override):
                    # the command writes the base branch into the release
                    # ticket, and the release state machine freezes the
                    # DECLARED branch — the raw host value would release the
                    # wrong branch for any repository whose entry or policy
                    # overrides it. `auto_next_milestone` follows the same
                    # per-key precedence (Issue #1342): a repository policy
                    # value wins over the host fallback, so a managed tenant
                    # can stop the engine overwriting `active_milestone`.
                    fused_idle = resolve_source_base_branch(
                        config, idle_repo, repo_policy,
                    )
                    try:
                        idle_outcome = (
                            milestone_bookkeeping.reconcile_milestone_on_idle(
                                idle_repo,
                                effective_milestone,
                                config.config_path,
                                config.repo_dir,
                                auto_next_milestone=(
                                    fused_idle.auto_next_milestone
                                ),
                                release_confirmation=(
                                    repo_policy.release_confirmation
                                    if repo_policy is not None
                                    and repo_policy.release_confirmation is not None
                                    else False
                                ),
                                parse_version_title=_parse_version_title,
                                policy=repo_policy,
                                policy_path=config_domain.repository_config_path(
                                    config, idle_repo,
                                ),
                                base_branch=fused_idle.base_branch,
                                dispatch_label=dispatch_label,
                                version_file=config.version_file, language_code=language.of(fused_idle),
                            )
                        )
                    except Exception:
                        LOGGER.exception(
                            "active_milestone_advance_failed repo=%s milestone=%s",
                            idle_repo,
                            effective_milestone,
                        )
                    else:
                        if milestone_bookkeeping.is_closed_unscoped_outcome(
                            idle_outcome,
                        ):
                            # Issue #1391: the active Milestone is closed and
                            # no newer open one exists, so this tick has no
                            # scope. Re-run the FRESH ready scan WITHOUT the
                            # Milestone filter — the repository policy's value
                            # included, since it wins over the host one —
                            # keeping the repo's own `dispatch_label` resolved
                            # above. The resume scans already ran in the first
                            # claim; the folded `selected` falls through to
                            # the ordinary delivery path below, and the
                            # configured value is never written or cleared.
                            # The lock is released by the same `finally` as the
                            # first scan, so the scan -> identity-write window
                            # stays serialized against a co-runner.
                            claim_lock = acquire_claim_lock(config.slot_dir)
                            issue = claim.pick_issue(
                                idle_repo, None,
                                dispatch_label=dispatch_label,
                                held=slot_held_deliveries(
                                    config.slot_dir, config.max_concurrency,
                                ),
                            )
                            if issue is not None:
                                selected = (idle_repo, issue, None)
                if selected is None:
                    return 0
            source_repo, issue, scene = selected
            # Name THIS delivery in the held slot file — the
            # earliest point after selection, before any verification work.
            # The other runners' resume scans then skip exactly this
            # (repo, issue) while it is in flight (implement, review, or the
            # implement→opened-PR boundary) instead of abandoning their whole
            # scan; a write failure propagates (fail fast, the delivery has
            # not started).
            mark_slot_delivery(slot, source_repo, int(issue["number"]))
        finally:
            # Blocking acquisition above: the lock was taken, never None
            # (the non-blocking probe is the only None path). Release is
            # idempotent, so the idle path above may release first.
            claim_lock.release()
        # The base branch is read at CLAIM time, never from the tick's
        # start snapshot: picking can take minutes on a busy queue and an
        # operator changes `base_branch` in the deployment's orbi.toml
        # without restarting the runner (Issue #2462). Only the base-branch
        # inputs are re-read, so every process-scoped field (paths, slot
        # dir, concurrency, Milestone) stays this tick's. An Issue claimed
        # after the change is delivered on the new base; a delivery whose
        # PR is already open follows it — the PR is moved to the new base
        # and the new base brought into its branch (#2465).
        fresh = _load_valid_config(config.config_path)
        if fresh is None:
            return 1
        config = replace(config, base_branch=fresh.base_branch,
                         repositories=fresh.repositories)
        # Resolve the repository-level policy ONCE for the whole
        # delivery. The effective base branch/milestone must drive the
        # resume verification, the claim and the review/merge loop, and a
        # malformed repository file blocks the claim fast with the offending
        # keys (one repository's bad file never affects another pool).
        try:
            repo_policy = load_repo_policy(config, source_repo)
        except RepoConfigError as exc:
            run_id = (
                scene.parsed.run_id if scene is not None
                else (current_run_id() or new_run_id())
            )
            event(
                "repo_config_invalid", level=logging.ERROR,
                source_repo=source_repo, reason=exc,
            )
            failure_report.block_repo_config_failure(
                int(issue["number"]), source_repo, exc, run_id,
                language_code=language.of(config),
                status_url=config.status_url,
                ready_label=delivery_labels.queue_label(config.dispatch_label),
            )
            return 0
        # Fuse the entry fallback UNCONDITIONALLY: with no policy file
        # the dev path used to read the host base_branch while the
        # release path re-derived the entry value — two paths, two base
        # branches for the same repo.
        config = resolve_source_base_branch(
            config, source_repo, repo_policy,
        )
        if scene is not None:
            # An open PR is a recoverable review state: resume the
            # same run on the same branch, worktree and PR.
            # Bind the scene's run id first so every journal line and
            # GitHub comment of the resumed delivery carries it
            # Both opened-PR states go straight to the
            # delivery step: `ai-pr-opened` awaits review, and
            # `ai-fix-needed` awaits the next review session —
            # The review session itself fixes findings in the
            # same session, so there is no cold-start fixer to run
            # here (a stranded `ai-pr-opened` delivery or a dead
            # runner is reviewed the same way).
            set_run_id(scene.parsed.run_id)
            # The resumed delivery is in flight: bind the stop scene
            # with the same derived branch/worktree the
            # delivery wait uses (never read from a comment).
            set_active_run(RunContext(
                run_id=scene.parsed.run_id, issue=int(issue["number"]),
                branch=task_branch(
                    source_repo, int(issue["number"]), scene.parsed.run_id,
                ),
                worktree=worktree_path(
                    config.repo_dir, source_repo,
                    int(issue["number"]), scene.parsed.run_id,
                ),
                source_repo=source_repo,
            ), issue["title"])
            # Verify the open PR BEFORE any git/Pi mutation
            # (head repo, base, run marker, exact URL of the recovered
            # scene — the pre-#82 resume_delivery check, restored):
            # the step receives the VERIFIED URL, never the comment
            # string, so a comment can never steer the runner into the
            # wrong PR. A mismatch is terminal: the Issue
            # is marked ai-blocked and the tick stops.
            try:
                pr_url = resume_verification.verify_resumed_pr(
                    scene, issue, config, source_repo,
                )
            except UnrecoverableDeliveryError as exc:
                # Resume verification has already performed the audited
                # label/comment transition. This is an expected external
                # scene condition, not a failed Runner tick.
                event(
                    "resume_pr_handled", level=logging.ERROR,
                    issue=issue["number"], scene_pr=scene.parsed.pr_url,
                    reason=exc,
                )
                return 0
            except ReportedMissingFixesError as exc:
                # verify_resumed_pr has already classified and reported the
                # ticket failure. A malformed PR is data belonging to this
                # delivery, not a Runner failure: release the slot and let
                # the next tick handle another Issue. Catch only the typed,
                # successfully reported outcome; unrelated Runner bugs and
                # reporting failures must still propagate.
                event(
                    "resume_pr_verification_failed", level=logging.ERROR,
                    issue=issue["number"], scene_pr=scene.parsed.pr_url,
                    reason=exc,
                )
                return 0
        else:
            result = process_issue(
                issue, config, source_repo, repo_policy,
            )
            # A fresh claim that produced a real delivery outcome was a
            # successful pickup; reset the stale-pickup clock even if the
            # dispatch's own record was bypassed (Issue #2726).
            if result.kind not in (
                "failed", "claim-yielded", "claim-read-failed",
                "rate-limited",
            ):
                picked_up = True
            # `process_issue` owns task dispatch and reports its outcome;
            # do not repeat task-type predicates here.
            if result.kind not in ("pr", "external-pr"):
                return 0
            # The delivery's PR is open and its scene comment
            # is written — the tick ends here and releases the slot. The
            # review is the next tick's RESUME_REVIEW step (the waiting
            # primitive generalized): the resume path is the ONLY review
            # path, a crash loses at most the current Pi session, and the
            # slot is never held waiting for CI or mergeability.
            return 0
        # An external takeover closes the triage Issue
        # itself after the merge — the contributor's PR carries no
        # `Fixes #N` for it. The resumed delivery derives the scene from
        # its trusted comment, which carries the external marker for an
        # external takeover.
        external_takeover = bool(scene.parsed.external)
        delivery_step(
            pr_url, issue, config, source_repo,
            external_takeover=external_takeover,
        )
    except gh_rate_limit.GitHubRateLimited:
        return 0
    finally:
        if picked_up:
            try:
                runner_health.record_pickup(config.repo_dir)
            except Exception:
                LOGGER.exception("health_pickup_record_failed")
        run_health_check_once()
        slot.release()
        # The delivery is over (merged, terminally failed, or the tick
        # found no work): a stop from here on is idle again.
        clear_active_run()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
