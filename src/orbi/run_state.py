"""Run state and shared helpers for the delivery and review/merge domains.

The run-state file (`.orbi/run-state.json`), the resume scene, the base
freshness classification and the one-open-PR query are used by both the
delivery machine (`runner.py`) and the review/merge domain
(`review_merge.py`). They live here so neither imports the other
(Article 3.3): `runner` and `review_merge` call them through this module.

Extracted unchanged from the review/merge module into this shared module
(Issue #1263); no behaviour change.

The #1626 review record that used to live here moved to
`orbi.review_wait` with the clock and the bounded claim hold Issue #2305
added to it: the module that grows owns the state it grows with (Article
3.5). This module keeps the state FILE the record lives in, and preserves
the record's fields on a refresh.
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
from enum import Enum
from pathlib import Path

from orbi import github, scene, terminal_stops, timestamps
from orbi.delivery_scene import RunContext
from orbi.comment_trust import trusted_comments
from orbi.github import (
    RESUME_PR_STATE_TIMEOUT_SECONDS,
    pr_number,
    pr_view,
)
from orbi.gitops import is_ancestor
from orbi.journal import event, run_command


class BaseFreshness(Enum):
    """Classification shared by delivery and merge freshness checks."""

    FRESH = "fresh"
    ABSORBABLE = "absorbable"
    CONFLICTED = "conflicted"


def assess_base_freshness(worktree: Path, base_branch: str, *,
                          head: str = "HEAD",
                          reviewed_head: str | None = None,
                          mergeable: str | None = None) -> BaseFreshness:
    """Classify a delivery head against the fetched base and PR head.

    A moved reviewed head is always conflicted.  Otherwise ancestry is the
    authoritative base decision; a behind head is absorbable unless the
    already-read GitHub mergeability says that absorbing it is conflicted.
    The helper deliberately does not perform a merge or change merge policy.
    """
    if reviewed_head is not None and head != reviewed_head:
        return BaseFreshness.CONFLICTED
    if is_ancestor(f"origin/{base_branch}", head, cwd=worktree):
        return BaseFreshness.FRESH
    if mergeable is not None and mergeable != "MERGEABLE":
        return BaseFreshness.CONFLICTED
    return BaseFreshness.ABSORBABLE


def landed_merge_commit(head: str, base_ref: str, *,
                        cwd: Path) -> str | None:
    """The commit that landed *head* on *base_ref*, or None (Issue #1798).

    GitHub can create the merge commit while the merge call itself fails
    (`502 Bad Gateway`), so the PR state alone cannot show that merge: the
    head being reachable from the base branch is it. `--topo-order
    --reverse` lists parents before children on that ancestry path, so the
    first commit is the one that landed the head.
    """
    if not is_ancestor(head, base_ref, cwd=cwd):
        return None
    commits = run_command([
        "git", "rev-list", "--ancestry-path", "--topo-order", "--reverse",
        f"{head}..{base_ref}",
    ], cwd=cwd).split()
    return commits[0] if commits else None


def close_issue_after_landed_merge(number: int, *, repo: str,
                                   merge_commit: str) -> None:
    """Close the source Issue of a merge GitHub never marked merged (#1801).

    GitHub closes an Issue through the PR's closing keyword only when the
    PR ITSELF is merged. A merge that landed while the merge call errored
    (#1798) leaves the PR `OPEN` with `mergedAt: null`, so nothing closes
    the Issue and it holds its milestone's release. The merge is already a
    fact: a failed close is journaled (`issue_close_failed`) and never
    rewrites it.
    """
    try:
        github.close_issue(number, repo=repo)
    except Exception as exc:
        event("issue_close_failed", level=logging.ERROR, issue=number,
              merge_commit=merge_commit,
              error=str(getattr(exc, "stderr", None) or exc).strip())
        return
    event("issue_closed_after_landed_merge", issue=number,
          merge_commit=merge_commit)


def delivery_commit_guard(worktree: Path, *, local_head: str,
                          base_sha: str, branch: str) -> None:
    """Fail the delivery when the task branch carries no real change.

    The agent's delivery is the committed worktree state: HEAD must have
    advanced past the frozen base AND change at least one file. An empty
    commit (``git commit --allow-empty``) advances HEAD while its tree
    equals the base tree, and without this guard it would be pushed and
    merged as a zero-file PR (Issue #1581). Each stop raises its own
    record-carrying type (`orbi.terminal_stops`), so the run ends
    ``ai-blocked`` with ``no_commit_delivered`` / ``no_file_change`` before
    anything is fetched, pushed or PR'd.
    """
    if local_head == base_sha:
        event(
            "delivery_no_commit", level=logging.ERROR,
            branch=branch, head=local_head,
        )
        raise terminal_stops.NoCommitDelivered(
            f"the agent delivered no commit on the task branch (HEAD "
            f"{local_head} is still the frozen base {base_sha})"
        )
    head_tree = run_command(
        ["git", "rev-parse", "HEAD^{tree}"], cwd=worktree,
    )
    base_tree = run_command(
        ["git", "rev-parse", f"{base_sha}^{{tree}}"], cwd=worktree,
    )
    if head_tree == base_tree:
        subject = run_command(
            ["git", "log", "-1", "--format=%s"], cwd=worktree,
        )
        event(
            "delivery_no_file_change", level=logging.ERROR,
            branch=branch, head=local_head, base=base_sha,
        )
        raise terminal_stops.NoFileChange(
            f"the agent delivered no file change on the task branch "
            f"(HEAD {local_head} tree {head_tree} equals the frozen base "
            f"{base_sha} tree {base_tree}; last commit subject: "
            f"{subject!r})"
        )


@dataclasses.dataclass(frozen=True)
class ResumeScene:
    """The scene recovered from a trusted comment, plus when it was written.

    `parsed` is exactly what `scene.parse` returned: one frozen `Scene`
    value travels through the resume, the review round and the failure
    report, so no reader has to re-supply a default a projection dropped
    (Issue #2053). `scene_at` is the scene comment's `createdAt`, which
    the #483 human-recovery budget reset compares against the recovery
    transition time — a fact of the COMMENT, never part of the scene
    block it carries.
    """

    parsed: scene.Scene
    scene_at: str | None = None


def parse_pr_comment(body: str) -> scene.Scene | None:
    """Parse one `Orbi opened PR:` comment into its scene.

    The v1 scene block (orbi.scene) is the machine protocol; the
    human-readable text beside it is display only. The pre-v0.5.2 text
    grammar is gone (Issue #2068), so a body without the block returns
    None however its readable text reads. Fails fast when the block is
    malformed: resuming must recover the exact run (run id, base, PR
    URL), never a guess. Branch and worktree are not parsed: the runner
    derives them from its own config, the Issue number and the run id,
    so a comment can never name an arbitrary local path.
    """
    return scene.parse(body)


def resume_scene(comments: list[dict], *, repo: str) -> ResumeScene:
    """Return the scene of the latest trusted opened-PR comment of one Issue.

    Only trusted comments are considered: a comment is trusted when its
    author can WRITE to `repo` (the repository permission GitHub reports)
    or is the account the `gh` credentials resolve to
    (`comment_is_trusted`, comment_trust.py) — never the comment's
    `authorAssociation` (Issue #1806). A public comment can never
    become the recovery scene. The two
    failure shapes stay distinct for the caller:
    `scene.SceneError` when a trusted scene comment is corrupted,
    `scene.SceneMissingError` when no trusted comment carries a scene
    at all. Neither may be guessed at. The recovered value adds the
    comment's `createdAt` (`scene_at`, the #483 budget reset's input)
    beside the parsed scene.
    """
    for comment in reversed(trusted_comments(comments, repo=repo)):
        found = parse_pr_comment(comment.get("body"))
        if found is None:
            continue
        return ResumeScene(parsed=found, scene_at=comment.get("createdAt"))
    raise scene.SceneMissingError(
        "no 'Orbi opened PR' comment from a trusted author; the "
        "Issue cannot be resumed"
    )

def run_state_path(worktree: Path) -> Path:
    """The run state file of one task worktree.

    It lives in the gitignored `.orbi/` directory, so it never
    dirties the commit boundary and never reaches the
    delivery commit.
    """
    return worktree / ".orbi" / "run-state.json"


def write_run_state(ctx: RunContext) -> None:
    """Write (or refresh) the run state file of one task worktree.

    The file is the explicit "same run" marker: the
    worktree directory name alone is not stable across a repo rename
    (the slug changes), but the state file carries the issue number
    and the repo — the identity the next tick matches on. A resumed
    run refreshes the SAME file (same run id): the file is per-run,
    never per-session.

    An existing `pushed_head`/`pushed_base` (Issue #833: the merge
    record's `external_commits` inputs — the last engine-pushed head
    and the foreign head the engine's push line started from) survive
    the refresh: the resume continues the same delivery line, so its
    push history is not the refresh's business to drop.
    """
    state: dict = {
        "run_id": ctx.run_id,
        "issue": ctx.issue,
        "repo": ctx.source_repo,
        "branch": ctx.branch,
        "worktree": str(ctx.worktree),
        "created_at": timestamps.now(),
    }
    path = run_state_path(ctx.worktree)
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing = None
    if isinstance(existing, dict):
        state.update({
            key: existing[key]
            for key in (
                "pushed_head", "pushed_base",
                "reviewed_head", "reviewed_issue_body_sha256",
            )
            if isinstance(existing.get(key), str) and existing[key]
        })
        # The fork handover's parent commit and CI result (Issue #2536)
        # are the delivery's upstream-PR evidence: a resume keeps them.
        fork_record = existing.get("fork_handover")
        if isinstance(fork_record, dict):
            state["fork_handover"] = fork_record
        # The review record's clock (Issue #2305) is a number, not a
        # string: it travels with the record it times, so a resumed run
        # keeps the remaining wait budget instead of an untimed pass.
        reviewed_at = existing.get("reviewed_at")
        if (isinstance(reviewed_at, (int, float))
                and not isinstance(reviewed_at, bool)):
            state["reviewed_at"] = reviewed_at
    write_run_state_file(ctx.worktree, state)


def write_run_state_file(worktree: Path, state: dict) -> None:
    path = run_state_path(worktree)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic (Issue #1851): truncating the target left a half-written
    # file on a kill, and `read_run_state` fails fast on it — a killed
    # tick became an `ai-blocked` Issue on resume. Same pid-scoped tmp +
    # rename rule as `runner_health.save_health_state`; bytes unchanged.
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def record_pushed_head(worktree: Path, head: str) -> None:
    """Record `head` as the last engine-pushed head of this delivery.

    The four write points are the Runner's own branch-push evidence:
    the delivery push in `deliver_pr` (the PR-open head), the review
    session's fix push (the re-frozen advanced head), the
    round-start adoption of a head a previous session pushed but whose
    round ended before the re-freeze record (a findings verdict or a
    malformed verdict head), and the review tick's own base absorb
    (`base_absorb.absorb_red_behind_head`, Issue #2423). An external
    push never passes through any of them, which is exactly the
    distinction the merge record's `external_commits` needs.
    Recording is bypass-safe (Issue #73):
    the fields only feed the merge record, so a missing or corrupt
    state file — a recreated worktree, for instance — logs
    `pushed_head_unrecorded` and continues; the merge record degrades
    to `unknown` and the delivery is never re-failed by its own
    observability input.
    """
    state = _recordable_state(worktree)
    if state is None:
        return
    state["pushed_head"] = head
    write_run_state_file(worktree, state)


def record_pushed_base(worktree: Path, base: str) -> None:
    """Record `base` as the head the engine's push line started from.

    The one write point is the external-takeover claim (Issue #608):
    the taken-over branch carries the contributor's commits, so the
    merge record's `external_commits` must subtract only what the
    engine pushes on top of this foreign head, never the head itself.
    Set once per run: a re-claim of the same run re-derives a moved
    HEAD (an interrupted delivery), which is not the line's origin.
    Bypass-safe like `record_pushed_head`.
    """
    state = _recordable_state(worktree)
    if state is None:
        return
    if isinstance(state.get("pushed_base"), str) and state["pushed_base"]:
        return
    state["pushed_base"] = base
    write_run_state_file(worktree, state)


def _recordable_state(worktree: Path) -> dict | None:
    """The run state to record into, or None when recording must skip.

    A missing file is a normal state here (the #90/#50 worktree
    recreation loses `.orbi/`), a corrupt one fails the resume readers
    before any record point can run — neither may fail a push or a
    merge for the sake of the merge record's own input.
    """
    try:
        state = read_run_state(worktree)
    except ValueError as exc:
        state = None
        error = str(exc)
    else:
        error = "the run state file is missing"
    if state is None:
        event(
            "pushed_head_unrecorded", level=logging.WARNING,
            state_path=str(run_state_path(worktree)), error=error,
        )
    return state


def _read_pushed(worktree: Path, key: str) -> str | None:
    """One recorded push-history field, or None when unusable.

    The merge record reads these AFTER the merge landed: a missing or
    corrupt record must degrade the metric to `unknown`, never fail a
    landed delivery and never fabricate a count.
    """
    try:
        state = read_run_state(worktree)
    except ValueError:
        return None
    if not state:
        return None
    value = state.get(key)
    return value if isinstance(value, str) and value else None


def read_pushed_head(worktree: Path) -> str | None:
    """The recorded last engine-pushed head, or None when unusable."""
    return _read_pushed(worktree, "pushed_head")


def read_pushed_base(worktree: Path) -> str | None:
    """The recorded engine push-line base, or None when absent.

    None means the engine's first push created the branch, so the merge
    record's engine interval starts at the merge's base parent.
    """
    return _read_pushed(worktree, "pushed_base")


TERMINAL_RETAINED_FIELD = "terminal_retained"


def mark_terminal_retained(worktree: Path) -> None:
    """Mark a worktree's run state as a terminally retained attempt.

    Written by terminal retention (Issue #2175, #2694): the kept failed
    scene is inspection evidence, never a run this deployment may resume.
    A scene without a state file is left untouched — there is nothing to
    annotate, and retention itself must still keep the evidence.
    """
    state = read_run_state(worktree)
    if state is None:
        return
    state[TERMINAL_RETAINED_FIELD] = True
    write_run_state_file(worktree, state)


def is_terminal_retained(state: dict) -> bool:
    """Whether this run state belongs to a terminally retained attempt."""
    return state.get(TERMINAL_RETAINED_FIELD) is True


def read_run_state(worktree: Path) -> dict | None:
    """Read the run state file; None when absent, fail fast when corrupt.

    A corrupt state file is a delivery failure, never a guess: the
    resume must continue the SAME run, and a wrong continuation is
    worse than a blocked Issue.
    """
    path = run_state_path(worktree)
    if not path.is_file():
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"run state file {path} is unreadable: {exc}"
        ) from exc
    if not isinstance(state, dict):
        raise ValueError(
            f"run state file {path} must be a JSON object"
        )
    required: dict[str, type] = {
        "run_id": str, "issue": int, "repo": str,
        "branch": str, "worktree": str,
    }
    for key, expected in required.items():
        value = state.get(key)
        if expected is int:
            valid = isinstance(value, int) and not isinstance(value, bool)
        else:
            valid = isinstance(value, expected) and bool(value)
        if not valid:
            raise ValueError(
                f"run state file {path} is malformed: missing or "
                f"invalid field {key!r}"
            )
    return state


def _query_open_prs(worktree: Path, branch: str) -> list:
    """Return the task branch's open PRs as the raw `gh pr list` list.

    The ONE PR-query contract shared by verify_pr and freeze_pr:
    a single field set, a single ambiguity-guard limit and
    a single parse. The limit is wide enough that the failure evidence
    lists every ambiguous open PR (the resume audit record);
    the "exactly one" decision needs no tighter bound. A non-array
    payload is a broken `gh` response, never "zero PRs" — fail fast
    instead of guessing.
    """
    return github.filter_same_repository_prs(github.list_pull_requests(
        None, state="open", head=branch, limit=100, cwd=worktree,
        json_fields=(
            "number,url,baseRefName,baseRefOid,"
            "headRefName,headRefOid,headRepository,headRepositoryOwner,"
            "isCrossRepository,body"
        ),
    ), branch)


def _single_open_pr(
    worktree: Path,
    branch: str,
    base_branch: str,
    *,
    scene: str,
    external_pr_url: str | None = None,
    source_repo: str | None = None,
) -> dict:
    """Return the one open delivery PR of the task branch, base validated.

    The "exactly one open PR + configured base" decision shared by
    verify_pr and freeze_pr; callers add their own extra
    validations on the returned raw PR dict. `scene` names the calling
    path: the same externally-closed-PR failure used to raise the
    identical sentence from both paths and the log could not tell them
    apart.
    """
    if external_pr_url is not None:
        if source_repo is None:
            raise ValueError("external PR lookup requires source_repo")
        external = pr_view(
            pr_number(external_pr_url),
            (
                "number,url,state,baseRefName,baseRefOid,headRefName,"
                "headRefOid,headRepository,headRepositoryOwner,body"
            ),
            repo=source_repo, cwd=worktree,
            timeout=RESUME_PR_STATE_TIMEOUT_SECONDS,
        )
        prs = [external] if external.get("state") == "OPEN" else []
    else:
        prs = _query_open_prs(worktree, branch)
    if len(prs) == 0:
        raise RuntimeError(
            f"{scene}: no open PR for the task branch "
            "(expected exactly one open PR)"
        )
    if len(prs) != 1:
        raise RuntimeError(
            f"{scene}: multiple open PRs for the task branch "
            "(expected exactly one open PR)"
        )
    pr = prs[0]
    base_ref = pr.get("baseRefName")
    if base_ref != base_branch:
        event(
            "pr_base_mismatch", level=logging.ERROR, scene=scene,
            expected=base_branch, actual=base_ref, branch=branch,
        )
        raise RuntimeError(
            f"{scene}: PR base is {base_ref}, expected {base_branch}; "
            "recreate the PR against the configured base branch"
        )
    return pr
