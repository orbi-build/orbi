"""Fan-out patch target for the subprocess seam (Issue #785).

Since Issue #785 the seam primitives (`run_command`,
`run_git_network_command`, `run_gh_read_command`) live in `orbi.journal`
/ `orbi.github` / `orbi.gitops`, and every module binds them into its own
namespace. A fake must therefore replace the name in EVERY module that
binds it, so it intercepts the seam no matter which module executes the
function under test. ``monkeypatch.setattr(seam, "run_command", fake)``
does exactly that: reading resolves the current binding (monkeypatch's
old-value capture) and writing fans the value out to all bindings, so
monkeypatch's teardown fans the original back.
"""
import orbi.base_absorb as base_absorb
import orbi.base_branch_change as base_branch_change
import orbi.base_ci_fix as base_ci_fix
import orbi.base_ci_red as base_ci_red
import orbi.blocked_comment as blocked_comment
import orbi.stop_comment as stop_comment
import orbi.body_steering as body_steering
import orbi.cli as cli
import orbi.cli_commands as cli_commands
import orbi.cli_doctor as cli_doctor
import orbi.cli_source as cli_source
import orbi.branch_reclaim as branch_reclaim
import orbi.check_permission as check_permission
import orbi.acceptance_section as acceptance_section
import orbi.amend_command as amend_command
import orbi.answer as answer
import orbi.comment_trust as comment_trust
import orbi.delivery_push as delivery_push
import orbi.fork_handover as fork_handover
import orbi.draft as draft
import orbi.effective_config as effective_config
import orbi.draft_author as draft_author
import orbi.draft_marker as draft_marker
import orbi.suggest as suggest
import orbi.split_apply as split_apply
import orbi.split_command as split_command
import orbi.clarify as clarify
import orbi.clarify_stop as clarify_stop
import orbi.claim as claim
import orbi.claim_race as claim_race
import orbi.failure_report as failure_report
import orbi.epic_reconciliation as epic_reconciliation
import orbi.comment_write as comment_write
import orbi.github as github
import orbi.github_feedback as github_feedback
import orbi.gitops as gitops
import orbi.journal as journal
import orbi.implementation_delivery as implementation_delivery
import orbi.insights as insights
import orbi.insights_diff as insights_diff
import orbi.insights_judge as insights_judge
import orbi.insights_grouping as insights_grouping
import orbi.merge_blocked as merge_blocked
import orbi.merge_exec as merge_exec
import orbi.milestone as milestone
import orbi.milestone_command as milestone_command
import orbi.ops_delivery as ops_delivery
import orbi.ticket_command as ticket_command
import orbi.progress as progress
import orbi.repo_config as repo_config
import orbi.release as release
import orbi.release_closeout as release_closeout
import orbi.release_git as release_git
import orbi.release_run as release_run
import orbi.release_notes as release_notes
import orbi.review_ci_status as review_ci_status
import orbi.review_merge as review_merge
import orbi.waiting_checks as waiting_checks
import orbi.worktree_retention as worktree_retention
import orbi.review_rounds as review_rounds
import orbi.pi_session as pi_session
import orbi.issue_images as issue_images
import orbi.issue_material as issue_material
import orbi.question as question
import orbi.steering as steering
import orbi.stopped_scans as stopped_scans
import orbi.storage_capacity as storage_capacity
import orbi.storage_recovery as storage_recovery
import orbi.requeue as requeue
import orbi.run_state as run_state
import orbi.pr_head_refresh as pr_head_refresh
import orbi.pr_head_sync as pr_head_sync
import orbi.pr_verification as pr_verification
import orbi.restart_scan as restart_scan
import orbi.resume_scan as resume_scan
import orbi.review_wait as review_wait
import orbi.resume_verification as resume_verification
import orbi.runner as runner

_MODULES = (
    journal, comment_write, github, github_feedback, epic_reconciliation,
    gitops, milestone,
    milestone_command,
    ops_delivery, ticket_command,
    progress, cli_source, release, release_closeout, release_git,
    release_notes, release_run, pi_session, body_steering,
    issue_images, issue_material,
    runner, implementation_delivery, insights, insights_diff,
    insights_judge, insights_grouping, review_merge, review_ci_status,
    merge_exec, waiting_checks,
    review_rounds, run_state, claim,
    resume_scan, restart_scan, review_wait,
    pr_head_sync, pr_head_refresh, pr_verification, resume_verification,
    delivery_push, fork_handover,
    repo_config, clarify, claim_race, comment_trust, requeue, question,
    split_apply,
    draft, draft_marker, draft_author, branch_reclaim, failure_report,
    effective_config, suggest, cli,
    blocked_comment, stop_comment,
    base_absorb, base_branch_change, base_ci_red, base_ci_fix,
    cli_commands, cli_doctor,
    check_permission,
    split_command, amend_command, acceptance_section, clarify_stop,
    answer, merge_blocked, steering, stopped_scans, worktree_retention,
    storage_capacity, storage_recovery,
)


class Seam:
    """Set/read/undo a seam name across every module that binds it.

    The proxy is stateless on purpose (Issue #1953). pytest 9.2.0's
    `MonkeyPatch.setattr` reads a patch's old value from the target's
    instance `__dict__` when the name is not a data descriptor, and
    `undo()` then deletes an attribute it found no entry for. A proxy
    whose instance dict is empty therefore undid a patch with `delattr`,
    and a remembered original restored while an outer patch was still
    active. `__slots__ = ()` leaves the instance with no `__dict__` at
    all, so pytest keeps the old value it resolved through `__getattr__`
    and undoes the patch with `setattr` — the path pytest 9.0.3 always
    took — and `__setattr__` below is the whole undo: it fans the value
    that was current back out to every module bound to it.
    """

    __slots__ = ()

    def __getattr__(self, name: str):
        for module in _MODULES:
            if name in vars(module):
                return vars(module)[name]
        raise AttributeError(name)

    def __setattr__(self, name: str, value) -> None:
        # Rebind only the modules whose CURRENT binding is the same
        # object as the first resolved one. A module's own same-named
        # object — `cli.LOGGER` is `orbi.cli`'s own logger, not
        # `journal.LOGGER` — must be left alone: rewriting it to the
        # journal object in teardown breaks the CLI's own log records
        # (Issue #1576, the #785 fan-out's one blind spot).
        # `getattr(self, name, None)` keeps an unknown name a no-op (the
        # membership check below then matches no module).
        original = getattr(self, name, None)
        for module in _MODULES:
            if name in vars(module) and vars(module)[name] is original:
                setattr(module, name, value)


seam = Seam()


def _module_hook(module, name: str):
    """Resolve one delivered hook from its owning module at call time."""
    def call(*args, **kwargs):
        return getattr(module, name)(*args, **kwargs)
    return call


def _runner_hook(name: str):
    """Resolve one runner-owned resume hook at call time."""
    return _module_hook(runner, name)


def resume_deps() -> claim.ResumeHooks:
    """The resume hooks `runner.main` injects into the claim scans.

    `orbi.claim` never imports `orbi.runner` (Article 3.3): the
    delivery-side scene helpers arrive as `ResumeHooks`. A test that calls
    a claim scan directly wires the same callables here; the lookup
    happens per call, so a `monkeypatch.setitem(runner.__dict__, ...)`
    still intercepts the real delivery path. `comment_pr` and
    `block_scene_failure` come from `orbi.failure_report` (Issue #1260):
    `reconcile_orphan_prs` reports through the same failure-report writer
    the delivery failure path uses.
    """
    return claim.ResumeHooks(
        resume_scene=_module_hook(run_state, "resume_scene"),
        route_external_pr_ticket=_runner_hook("_route_external_pr_ticket"),
        block_scene_failure=_module_hook(failure_report, "block_scene_failure"),
        recover_missing_pr_scene=_runner_hook("_recover_missing_pr_scene"),
        has_recoverable_pr_scene=_runner_hook("_has_recoverable_pr_scene"),
        comment_pr=_module_hook(failure_report, "comment_pr"),
    )
