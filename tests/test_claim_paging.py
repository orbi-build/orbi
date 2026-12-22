"""Per-tick candidate scans see every candidate past the first window.

Issue #2488: the ready pickup, the open-Epic sweep and the open-delivery-PR
sweep each read ONE window first (the historical `--limit 200` query) and a
further window only when the answer needs it, so a repository with more than
200 candidates still sees them all while a smaller one makes exactly the
reads it always made. Closes #2329 and #2330.

The pickup fakes below answer every `--search` from the SAME ordered
candidate list truncated to `--limit` — the convention of the claim scene
tests (`test_pick_issue_prefers_p0_over_bug_and_plain`), which is what makes
a read cut-off observable.
"""
import json
import subprocess

import pytest

import orbi.claim as claim
from seam import resume_deps, seam


def _candidate(number, *, blocked_by=None, labels=("ai-ready",)):
    """One ready Issue candidate; `blocked_by` names its open blockers."""
    return {
        "number": number, "title": f"issue {number}", "body": "",
        "labels": [{"name": name} for name in labels],
        "blockedBy": {
            "nodes": [{"number": blocker, "state": "OPEN"}
                      for blocker in (blocked_by or ())],
            "totalCount": len(blocked_by or ()),
        },
    }


def _search_fake(candidates, reads):
    """A `gh issue list` boundary fake that honours `--limit`."""
    def fake_run(command, **kwargs):
        reads.append({
            "search": command[command.index("--search") + 1],
            "limit": int(command[command.index("--limit") + 1]),
        })
        return json.dumps(candidates[:reads[-1]["limit"]])
    return fake_run


def test_pickup_finds_the_issue_behind_200_blocked_candidates(monkeypatch):
    """Acceptance 1 (Issue #2329): 201 same-tier candidates whose oldest 200
    are blocked by an open Issue — the 201st is picked, which the first
    window never showed."""
    blocked = [_candidate(number, blocked_by=[900]) for number in range(1, 201)]
    runnable = _candidate(201)
    reads = []
    monkeypatch.setattr(seam, "run_command", _search_fake(blocked + [runnable], reads))

    assert claim.pick_issue("o/r") == runnable
    # The first window is the historical read; the second one is asked for
    # only because the first held nothing claimable.
    assert [read["limit"] for read in reads] == [200, 400]
    assert all(read["search"] == reads[0]["search"] for read in reads)


def test_pickup_finds_a_p0_behind_200_blocked_plain_candidates(monkeypatch):
    """Acceptance 2 (Issue #2329): an available `p0` past 200 blocked plain
    candidates is picked — the cut-off must never hand the slot to plain
    work while a p0 waits behind it."""
    blocked = [_candidate(number, blocked_by=[900]) for number in range(1, 201)]
    p0 = _candidate(201, labels=("ai-ready", "p0"))
    reads = []
    monkeypatch.setattr(seam, "run_command", _search_fake(blocked + [p0], reads))

    assert claim.pick_issue("o/r") == p0
    # The one shared windowed read widened past the blocked first 200; the
    # p0 partition of the same read claimed it.
    assert [read["limit"] for read in reads] == [200, 400]
    assert all(read["search"] == reads[0]["search"] for read in reads)
    # `p0` is selected in memory from the queue read, never a query label
    # (Issue #2750).
    assert "p0" not in reads[0]["search"]


def test_a_failed_later_window_fails_the_claim_open(monkeypatch, caplog):
    """The failure path: a read that fails on a LATER window claims nothing
    this tick (the same fail-open as the first read: journaled once, never
    raised, no label touched) — the next tick retries the query."""
    blocked = [_candidate(number, blocked_by=[900]) for number in range(1, 201)]
    reads = []

    def fake_run(command, **kwargs):
        limit = int(command[command.index("--limit") + 1])
        reads.append(limit)
        if limit > claim.SCAN_WINDOW:
            raise subprocess.CalledProcessError(
                1, ["gh"], output="", stderr="error: HTTP 422: Validation Failed",
            )
        return json.dumps(blocked[:limit])

    monkeypatch.setattr(seam, "run_command", fake_run)
    with caplog.at_level("INFO"):
        assert claim.pick_issue("o/r") is None
    assert "blocked_by_check_failed" in caplog.text
    # The widening was attempted (and failed) instead of a silent stop.
    assert reads == [200, 400]


def _epic(number, *, complete=False):
    """One listed open Epic; `complete` marks the one with all children closed."""
    return {
        "number": number, "body": f"epic {number}",
        "labels": [{"name": "ai-epic"}],
        "blockedBy": {"nodes": [], "totalCount": 0},
        "complete": complete,
    }


def _epic_sweep_fake(epics, reads, comments, closed):
    """A `gh` boundary fake for the per-tick Epic sweep over `epics`."""
    complete = {epic["number"] for epic in epics if epic["complete"]}

    def fake_run(command, **kwargs):
        if command[1] == "issue" and command[2] == "list":
            limit = int(command[command.index("--limit") + 1])
            reads.append(limit)
            seen = " ".join(command)
            ordered = (list(reversed(epics))
                       if "sort:created-asc" in seen else list(epics))
            return json.dumps([
                {key: value for key, value in epic.items() if key != "complete"}
                for epic in ordered[:limit]
            ])
        if command[1] == "api":
            target = command[2]
            if target.endswith("/comments"):
                # The ONE paginated Issue-comment read (Issue #2406).
                return json.dumps([[]])
            if target.endswith("/sub_issues?per_page=100"):
                number = int(target.split("/")[4])
                if number in complete:
                    return json.dumps([[{"number": 9000,
                                        "repository": {"full_name": "o/r"},
                                        "state": "closed"}]])
                return json.dumps([[]])
            number = int(target.rsplit("/", 1)[1])
            return json.dumps({"state": "closed",
                               "labels": [{"name": "ai-merged"}]})
        if command[1] == "issue" and command[2] == "view":
            number = int(command[3])
            return json.dumps({"comments": comments.get(number, [])})
        if command[1] == "issue" and command[2] == "comment":
            body = command[command.index("--body") + 1]
            number = int(command[3])
            comments.setdefault(number, []).append({"body": body})
            return ""
        if command[1] == "issue" and command[2] == "close":
            closed.append(int(command[3]))
            return ""
        raise AssertionError(command)
    return fake_run


def test_epic_behind_200_newer_open_epics_is_closed(monkeypatch):
    """Acceptance 3 (Issue #2330): 201 open Epics where only the OLDEST has
    every child closed — the sweep gets past the first window and closes it.

    The order is GitHub's own for this query: it carries no sort qualifier, so
    `gh issue list --search` answers newest-created first (verified with a live
    call) and the oldest Epic is the 201st, behind the whole first window.
    """
    epics = [_epic(number) for number in range(201, 1, -1)]
    epics.append(_epic(1, complete=True))
    reads, comments, closed = [], {}, []
    sweep = _epic_sweep_fake(epics, reads, comments, closed)
    monkeypatch.setattr(seam, "run_command", sweep)

    evidence = claim.reconcile_open_epics("o/r", "abc12345", "en")

    assert closed == [1]
    # The 200 newer Epics of the first window fail closed and are kept open,
    # one evidence line each; the 201st — the oldest — is the one closed.
    assert len(evidence) == 201
    assert all("kept open" in line for line in evidence[:200])
    assert evidence[200] == "Epic #1 closed after verification (#9000 delivered)"
    # The first window was full, so the sweep read the next one too.
    assert reads == [200, 400]
    # The fake models only the sweep's own argv: anything else is loud.
    with pytest.raises(AssertionError):
        sweep(["gh", "repo", "view"])


def _open_pr(number, head_ref):
    return {"number": number, "headRefName": head_ref,
            "isCrossRepository": False}


def test_open_pr_sweep_finds_the_delivery_pr_past_the_200th(monkeypatch):
    """Acceptance 4: 201 open PRs whose delivery PR is the 201st — the sweep
    reports it as the orphan of its closed source Issue."""
    prs = [_open_pr(number, f"feature/human-{number}")
           for number in range(1, 201)] + [_open_pr(201, "orbi/o-r-issue-4")]
    reads, reported = [], []

    def fake_run(command, **kwargs):
        if command[1] == "pr" and command[2] == "list":
            limit = int(command[command.index("--limit") + 1])
            reads.append(limit)
            return json.dumps(prs[:limit])
        if command[1] == "issue" and command[2] == "view":
            return json.dumps({"state": "CLOSED"})
        if command[1] == "pr" and command[2] == "view":
            return json.dumps({"comments": []})
        if command[1] == "pr" and command[2] == "comment":
            reported.append(int(command[3]))
            return ""
        raise AssertionError(command)

    monkeypatch.setattr(seam, "run_command", fake_run)
    evidence = claim.reconcile_orphan_prs(
        "o/r", "abc12345", hooks=resume_deps(), language_code="en",
    )

    assert reported == [201]
    assert evidence == ["PR #201 reported: source Issue #4 is closed"]
    assert reads == [200, 400]
    # The fake models only the sweep's own argv: anything else is loud.
    with pytest.raises(AssertionError):
        fake_run(["gh", "repo", "view"])


def _labelled_search_fake(candidates, reads):
    """A `gh issue list` fake whose answer follows the query's own labels."""
    def fake_run(command, **kwargs):
        search = command[command.index("--search") + 1]
        limit = int(command[command.index("--limit") + 1])
        reads.append({"search": search, "limit": limit})
        pool = [
            candidate for candidate in candidates
            if not (
                ("label:p0" in search
                 and "p0" not in [label["name"]
                                  for label in candidate["labels"]])
                or ("label:bug" in search
                    and "bug" not in [label["name"]
                                      for label in candidate["labels"]])
            )
        ]
        return json.dumps(pool[:limit])
    return fake_run


def test_pickup_under_200_candidates_keeps_todays_reads(monkeypatch):
    """Issue #2743: a queue under one window is ONE `--limit 200` read,
    partitioned in memory (was three per-tier reads)."""
    reads = []
    candidates = [_candidate(7)]
    monkeypatch.setattr(
        seam, "run_command", _labelled_search_fake(candidates, reads),
    )

    assert claim.pick_issue("o/r") == _candidate(7)
    assert [read["limit"] for read in reads] == [200]
    assert "label:p0" not in reads[0]["search"]
    assert ",p0," not in reads[0]["search"]
    assert ",bug," not in reads[0]["search"]


def test_small_epic_and_pr_sweeps_read_one_window_each(monkeypatch):
    """Acceptance 5: the Epic and open-PR sweeps keep one list read when the
    whole answer is inside the first window."""
    epics = [_epic(number) for number in (2, 3)]
    epic_reads, comments, closed = [], {}, []
    pr_reads = []

    def fake_run(command, **kwargs):
        if command[1] == "pr" and command[2] == "list":
            pr_reads.append(int(command[command.index("--limit") + 1]))
            return json.dumps([_open_pr(9, "feature/human-branch")])
        return _epic_sweep_fake(epics, epic_reads, comments, closed)(
            command, **kwargs)

    monkeypatch.setattr(seam, "run_command", fake_run)

    assert claim.reconcile_open_epics("o/r", "abc12345", "en") == [
        "Epic #2 kept open: Epic child scope is missing or empty",
        "Epic #3 kept open: Epic child scope is missing or empty",
    ]
    assert claim.reconcile_orphan_prs(
        "o/r", "abc12345", hooks=resume_deps(), language_code="en",
    ) == []
    assert epic_reads == [200]
    assert pr_reads == [200]


def test_scan_windows_reads_one_window_when_the_first_is_short():
    """The fast path: the historical single read is the whole answer."""
    calls = []

    def fetch(limit):
        calls.append(limit)
        return [{"number": 1}, {"number": 2}]

    assert list(claim._scan_windows(fetch)) == [[{"number": 1}, {"number": 2}]]
    assert calls == [claim.SCAN_WINDOW]


def test_scan_windows_widens_a_full_window_and_yields_only_new_candidates():
    """A full window is a "there may be more": the next one is the same
    query with a doubled `--limit`, carrying only the new candidates."""
    pool = [{"number": number} for number in range(1, 501)]
    calls = []

    def fetch(limit):
        calls.append(limit)
        return pool[:limit]

    windows = list(claim._scan_windows(fetch))

    assert [len(window) for window in windows] == [200, 200, 100]
    assert [item for window in windows for item in window] == pool
    assert calls == [200, 400, 800]


def test_scan_windows_stops_at_githubs_search_ceiling():
    """GitHub serves at most 1,000 results for one search query, so the
    widening stops there instead of reading a window that cannot change."""
    pool = [{"number": number} for number in range(1, 1201)]
    calls = []

    def fetch(limit):
        calls.append(limit)
        return pool[:limit]

    windows = list(claim._scan_windows(fetch))

    assert calls == [200, 400, 800, 1000]
    assert sum(len(window) for window in windows) == 1000


def test_scan_windows_never_yields_a_candidate_twice():
    """A wider window re-reads the same query, so a reordered answer and an
    item that carries no number never produce a second copy."""
    first = [{"number": number} for number in range(1, 201)]
    wider = list(reversed(first)) + [{"number": 201}, "malformed"]
    answers = iter([first, wider])

    windows = list(claim._scan_windows(lambda limit: next(answers)))

    assert windows[0] == first
    assert windows[1] == [{"number": 201}, "malformed"]


def test_scan_windows_keeps_a_repeated_malformed_item_once():
    """An item without a number is its own identity, so the same malformed
    payload from a second window is not processed twice."""
    answers = iter([["malformed"] * 200, ["malformed"]])

    windows = list(claim._scan_windows(lambda limit: next(answers)))

    assert windows == [["malformed"] * 200, []]


def test_the_per_tick_scans_share_the_one_windowed_read():
    """One operation, one entry point (AGENTS.md): every open-Issue scan
    partitions the one windowed read in `orbi.open_issue_read`, and the PR
    sweep keeps the one windowed PR read (Issues #2488, #2743)."""
    from pathlib import Path

    claim_source = Path(claim.__file__).read_text(encoding="utf-8")
    read_source = Path(claim.open_issue_read.__file__).read_text(
        encoding="utf-8",
    )

    # No scan keeps its own `--limit` read: one open-Issue read module and
    # one open-PR read in claim.
    assert claim_source.count("limit=200") == 0
    assert claim_source.count("list_issues(") == 0
    assert claim_source.count("list_pull_requests(") == 1
    assert read_source.count("list_issues(") == 1
    assert claim.SCAN_WINDOW == 200
    assert claim.SCAN_CEILING == 1000
