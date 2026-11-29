"""The `ai-awaiting-merge` clearance scenes (Issue #2333).

A policy wait hands a delivered PR to the maintainer, and the clearance tick
that follows is the one place a merge may run without a review session. This
binding owns everything around that decision — the PR freeze, the review
session, the merge gate and the label/comment writes — so the test module
stays about the behaviour and the patch ratchet's internal-patch count stays
flat (`tests/fakes/` is the adapter contract, not coupling).

`session` builds the review result a real session would return; `gate`
answers — or raises `MergeHandoffRequired` from — the merge gate, and
`fake_gh` serves the label read. The returned `Clearance` records what the
round did.
"""
from __future__ import annotations

import orbi.merge_exec as merge_exec
import orbi.pi_session as pi_session
import orbi.review_merge as review_merge
import orbi.run_state as run_state
from orbi.delivery_scene import RunContext
from seam import seam

PR = {
    "number": 4, "url": "u", "base_ref": "main", "base_oid": "b1",
    "head_ref": "h", "head_oid": "h1",
}
RUN_ID = "a1b2c3d4"


class Clearance:
    """What one bound tick did: sessions run, gate heads, receipt, labels."""

    def __init__(self):
        self.sessions: list = []
        self.gates: list = []
        self.receipt: dict = {}
        self.labels: list = []


def bind_clearance(monkeypatch, worktree, *, session, fake_gh, gate=None,
                   head="h1"):
    """Bind one `ai-awaiting-merge` tick against `worktree`.

    The run state a real delivery carries is written first — the review
    record lives in it. Without `gate` the merge lands.
    """
    run_state.write_run_state(RunContext(
        run_id=RUN_ID, issue=4, branch="branch", worktree=worktree,
        source_repo="owner/repo",
    ))
    state = Clearance()
    pr = {**PR, "head_oid": head}
    monkeypatch.setattr(seam, "issue_comments", lambda *a, **k: [])
    monkeypatch.setattr(review_merge, "freeze_pr", lambda *a, **k: pr)
    monkeypatch.setattr(
        pi_session, "run_review",
        lambda *a, **k: state.sessions.append(1) or session(),
    )
    monkeypatch.setattr(
        merge_exec, "merge_gate",
        lambda _worktree, frozen, *a, **k: state.gates.append(
            frozen["head_oid"],
        ) or ({**frozen, "merged": True} if gate is None else gate(frozen)),
    )
    monkeypatch.setattr(
        merge_exec, "confirm_merged",
        lambda *a, **k: {"state": "MERGED", "merge_commit": "m1"},
    )
    monkeypatch.setattr(merge_exec, "sync_base_checkout", lambda *a, **k: None)
    monkeypatch.setattr(seam, "edit_issue", lambda *a, **k: None)
    monkeypatch.setattr(
        seam, "comment_issue",
        lambda number, *, repo, body: state.receipt.update(body=body),
    )
    monkeypatch.setattr(
        seam, "set_issue_labels",
        lambda number, *, repo, labels: state.labels.append(list(labels)),
    )
    fake_gh(monkeypatch)
    return state
