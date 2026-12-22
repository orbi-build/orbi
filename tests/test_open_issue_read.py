"""One open-Issue read per tick, partitioned in memory (Issue #2743).

The idle tick used to make thirteen partitioned `gh issue list` reads over
the same open-Issue set. The acceptance is ALIGNED, not a spot check: every
former partition is compared with the legacy query result on the same
fixture, and fresh pickup over fixture repositories is compared with the
legacy five-scan pickup for both the claim decision and the full skip-reason
event sequence.
"""
from __future__ import annotations

import json
import re
import subprocess

import pytest

import orbi.claim as claim
import orbi.claim_decision as claim_decision
import orbi.github as github
import orbi.open_issue_read as open_issue_read
from orbi import delivery_labels, tick_reads
from orbi.delivery_labels import (
    AWAITING_MERGE_LABEL,
    BLOCKED_LABEL,
    EPIC_LABEL,
    FIX_NEEDED_LABEL,
    IN_PROGRESS_LABEL,
    MERGED_LABEL,
    NEEDS_DETAIL_LABEL,
    P0_LABEL,
    PR_OPENED_LABEL,
    READY_LABEL,
    RELEASE_LABEL,
)
from tests.fakes.github import FakeGh, command_is, install_run_command

REPO = "owner/repo"


def _old_exclusions() -> str:
    return " ".join(
        f"-label:{label}"
        for label in claim_decision.delivery_state_exclusions()
    )


def _legacy_ready_searches(
    active_milestone=None, dispatch_label=None,
) -> tuple[str, str, str]:
    queue = delivery_labels.queue_label(dispatch_label)
    scope = f' milestone:"{active_milestone}"' if active_milestone else ""
    return (
        f"label:{queue} label:{P0_LABEL}{scope} {_old_exclusions()} "
        "sort:created-asc",
        f"label:{queue} label:{delivery_labels.BUG_LABEL}{scope} "
        f"{_old_exclusions()} sort:created-asc",
        f"label:{queue}{scope} {_old_exclusions()} sort:created-asc",
    )


def _legacy_release_search(active_milestone=None, dispatch_label=None) -> str:
    queue = delivery_labels.queue_label(dispatch_label)
    scope = f' milestone:"{active_milestone}"' if active_milestone else ""
    return (
        f"label:{queue} label:{RELEASE_LABEL}{scope} "
        f"{_old_exclusions()} sort:created-asc"
    )


def _legacy_external_search(dispatch_label=None) -> str:
    queue = delivery_labels.queue_label(dispatch_label)
    return (
        f'label:{queue} "orbi:external-pr" in:body '
        f"{_old_exclusions()} sort:created-asc"
    )


def _legacy_windows(repo, *, search, json_fields):
    return open_issue_read._scan_windows(lambda limit: github.list_issues(
        repo, state="open", search=search, json_fields=json_fields,
        limit=limit,
    ))


def _partition_fixture() -> FakeGh:
    gh = FakeGh(REPO)
    gh.add_issue(1, title="epic", labels=(READY_LABEL, EPIC_LABEL))
    gh.add_issue(2, title="blocked", labels=(BLOCKED_LABEL,))
    gh.add_issue(3, title="needs detail", labels=(NEEDS_DETAIL_LABEL,))
    gh.add_issue(4, title="pr opened", labels=(PR_OPENED_LABEL,))
    gh.add_issue(5, title="fix needed", labels=(FIX_NEEDED_LABEL,))
    gh.add_issue(6, title="awaiting", labels=(AWAITING_MERGE_LABEL,))
    gh.add_issue(7, title="in progress", labels=(IN_PROGRESS_LABEL,))
    gh.add_issue(8, title="release", labels=(READY_LABEL, RELEASE_LABEL))
    gh.add_issue(9, title="p0", labels=(READY_LABEL, P0_LABEL))
    gh.add_issue(10, title="bug", labels=(READY_LABEL, "bug"))
    gh.add_issue(11, title="plain", labels=(READY_LABEL,))
    gh.add_issue(
        12, title="external", labels=(READY_LABEL,),
        body="<!-- orbi:external-pr:55 -->",
    )
    gh.add_issue(13, title="merged", labels=(READY_LABEL, MERGED_LABEL))
    gh.add_issue(
        14, title="blocked opened", labels=(PR_OPENED_LABEL, BLOCKED_LABEL),
    )
    gh.add_issue(
        15, title="merged awaiting",
        labels=(AWAITING_MERGE_LABEL, MERGED_LABEL),
    )
    return gh


def _numbers(issues: list[dict]) -> list[int]:
    return [issue["number"] for issue in issues]


def test_every_partition_matches_the_legacy_query_candidate_order(
    monkeypatch,
):
    """Aligned acceptance: all thirteen former queries and their in-memory
    partitions return the same candidates in the same order."""
    gh = _partition_fixture()
    install_run_command(monkeypatch, gh)
    tick_reads.begin()
    try:
        reader = open_issue_read.open_issues(REPO)

        p0, bug, plain = _legacy_ready_searches()
        for search, tier in (
            (p0, P0_LABEL), (bug, delivery_labels.BUG_LABEL), (plain, None),
        ):
            legacy = [
                issue for window in _legacy_windows(
                    REPO, search=search,
                    json_fields="number,title,body,labels,blockedBy,author",
                ) for issue in window
            ]
            assert _numbers(reader.ready_candidates(tier_label=tier)) == (
                _numbers(legacy)
            )

        release_legacy = [
            issue for window in _legacy_windows(
                REPO, search=_legacy_release_search(),
                json_fields="number,title,body,labels,blockedBy,milestone",
            ) for issue in window
        ]
        assert _numbers(reader.release_candidates()) == _numbers(
            release_legacy,
        )

        external_legacy = [
            issue for window in _legacy_windows(
                REPO, search=_legacy_external_search(),
                json_fields="number,title,body,labels,blockedBy",
            ) for issue in window
        ]
        assert _numbers(reader.external_candidates()) == _numbers(
            external_legacy,
        )

        epic_legacy = [
            issue for window in _legacy_windows(
                REPO, search=f"label:{EPIC_LABEL}",
                json_fields="number,body,labels",
            ) for issue in window
        ]
        assert _numbers(reader.epics()) == _numbers(epic_legacy)

        for label in (
            BLOCKED_LABEL, NEEDS_DETAIL_LABEL, PR_OPENED_LABEL,
            FIX_NEEDED_LABEL,
        ):
            legacy = github.list_issues(
                REPO, state="open", label=label,
                json_fields="number,title", limit=200,
            )
            assert _numbers(reader.labelled(label, limit=200)) == (
                _numbers(legacy)
            )

        opened_legacy = github.list_issues(
            REPO, state="open",
            search=(
                f"label:{FIX_NEEDED_LABEL},{PR_OPENED_LABEL} "
                f"-label:{BLOCKED_LABEL} -label:{MERGED_LABEL} "
                "sort:created-asc"
            ),
            json_fields="number,title,state,url,labels,body", limit=100,
        )
        assert _numbers(reader.opened_pr_candidates()) == _numbers(
            opened_legacy,
        )
        # The per-scan limit stops the oldest-first partition at its cap.
        assert _numbers(reader.opened_pr_candidates(limit=1)) == _numbers(
            opened_legacy,
        )[:1]

        awaiting_legacy = github.list_issues(
            REPO, state="open",
            search=(
                f"label:{AWAITING_MERGE_LABEL} "
                f"-label:{BLOCKED_LABEL} -label:{MERGED_LABEL} "
                "sort:created-asc"
            ),
            json_fields="number,title,state,url,labels,body", limit=100,
        )
        assert _numbers(reader.awaiting_merge_candidates()) == _numbers(
            awaiting_legacy,
        )

        in_progress_legacy = github.list_issues(
            REPO, state="open",
            search=(
                f"label:{IN_PROGRESS_LABEL} "
                f"-label:{PR_OPENED_LABEL} -label:{FIX_NEEDED_LABEL} "
                f"-label:{MERGED_LABEL} -label:{BLOCKED_LABEL} "
                f"-label:{EPIC_LABEL}"
            ),
            json_fields="number,title,body,labels,milestone", limit=100,
        )
        assert _numbers(reader.in_progress_candidates()) == _numbers(
            in_progress_legacy,
        )
    finally:
        tick_reads.end()


def _legacy_pick_issue(repo, active_milestone=None, dispatch_label=None):
    """The thirteen-list pickup path, kept here as the alignment oracle."""
    for search in _legacy_ready_searches(active_milestone, dispatch_label):
        windows = _legacy_windows(
            repo, search=search,
            json_fields="number,title,body,labels,blockedBy,author",
        )
        picked = claim_decision.pick_from_scan(
            next(windows), repo, active_milestone=active_milestone,
            ready_label=dispatch_label, raise_on_read_failure=False,
            windows=windows, read_failed=claim._read_failed,
        )
        if picked is not None:
            return picked
    windows = _legacy_windows(
        repo, search=_legacy_release_search(
            active_milestone, dispatch_label,
        ),
        json_fields="number,title,body,labels,blockedBy,milestone",
    )
    picked = claim_decision.pick_from_scan(
        next(windows), repo, allow_release=True,
        active_milestone=active_milestone, ready_label=dispatch_label,
        raise_on_read_failure=False, windows=windows,
        read_failed=claim._read_failed,
    )
    if picked is not None:
        return picked
    windows = _legacy_windows(
        repo, search=_legacy_external_search(dispatch_label),
        json_fields="number,title,body,labels,blockedBy",
    )
    return claim_decision.pick_from_scan(
        next(windows), repo, external_only=True,
        ready_label=dispatch_label, raise_on_read_failure=False,
        windows=windows, read_failed=claim._read_failed,
    )


PICKUP_FIXTURES = [
    pytest.param(
        lambda gh: None, None, id="empty-queue",
    ),
    pytest.param(
        lambda gh: gh.add_issue(
            1, title="blocked", labels=(READY_LABEL,),
        ) or gh.add_blocker(1, 9, state="OPEN"),
        None, id="blocked-candidate",
    ),
    pytest.param(
        lambda gh: (
            gh.add_issue(1, title="blocked", labels=(READY_LABEL,)),
            gh.add_blocker(1, 9, state="OPEN"),
            gh.add_issue(2, title="next", labels=(READY_LABEL,)),
        ),
        None, id="blocked-then-ready",
    ),
    pytest.param(
        lambda gh: gh.add_issue(
            1, title="in flight",
            labels=(READY_LABEL, IN_PROGRESS_LABEL),
        ),
        None, id="in-progress-candidate",
    ),
    pytest.param(
        lambda gh: (
            gh.add_issue(
                1, title="in flight",
                labels=(READY_LABEL, IN_PROGRESS_LABEL),
            ),
            gh.add_issue(2, title="ready", labels=(READY_LABEL,)),
        ),
        None, id="in-progress-then-ready",
    ),
    pytest.param(
        lambda gh: gh.add_issue(
            1, title="release", labels=(READY_LABEL, RELEASE_LABEL),
        ),
        None, id="release-candidate",
    ),
    pytest.param(
        lambda gh: (
            gh.add_issue(
                1, title="release", labels=(READY_LABEL, RELEASE_LABEL),
            ),
            gh.add_issue(2, title="feature", labels=(READY_LABEL,)),
        ),
        None, id="release-then-ordinary",
    ),
    pytest.param(
        lambda gh: gh.add_issue(
            1, title="external", labels=(READY_LABEL,),
            body="<!-- orbi:external-pr:77 -->",
        ),
        "v1.0", id="external-pr-candidate",
    ),
    pytest.param(
        lambda gh: gh.add_issue(
            1, title="epic", labels=(READY_LABEL, EPIC_LABEL),
        ),
        None, id="epic-candidate",
    ),
    pytest.param(
        lambda gh: (
            gh.add_issue(1, title="feature",
                         labels=(READY_LABEL,)),
            gh.add_issue(2, title="bug",
                         labels=(READY_LABEL, "bug")),
            gh.add_issue(3, title="p0",
                         labels=(READY_LABEL, P0_LABEL)),
        ),
        None, id="p0-bug-plain-order",
    ),
    pytest.param(
        lambda gh: (
            gh.add_issue(1, title="blocked p0",
                         labels=(READY_LABEL, P0_LABEL)),
            gh.add_blocker(1, 9, state="OPEN"),
            gh.add_issue(2, title="bug", labels=(READY_LABEL, "bug")),
        ),
        None, id="blocked-p0-then-bug",
    ),
]


_RUN_PREFIX = re.compile(r"^\[[0-9a-f]{8}\] ")


def _claim_events(caplog) -> list[str]:
    """The journal lines of the claim decision, in order."""
    return [
        _RUN_PREFIX.sub("", record.getMessage())
        for record in caplog.records
    ]


@pytest.mark.parametrize(("arrange", "active_milestone"), PICKUP_FIXTURES)
def test_pickup_decision_and_skip_reasons_match_the_legacy_partition(
    monkeypatch, caplog, arrange, active_milestone,
):
    """Aligned acceptance: fresh pickup over each fixture repository makes
    the identical claim decision and journals the identical skip reasons."""
    gh = FakeGh(REPO)
    arrange(gh)
    install_run_command(monkeypatch, gh)

    with caplog.at_level("INFO"):
        caplog.clear()
        legacy_picked = _legacy_pick_issue(
            REPO, active_milestone=active_milestone,
        )
        legacy_events = _claim_events(caplog)
        caplog.clear()
        tick_reads.begin()
        try:
            picked = claim.pick_issue(
                REPO, active_milestone=active_milestone,
            )
        finally:
            tick_reads.end()
        new_events = _claim_events(caplog)

    assert (picked["number"] if picked else None) == (
        legacy_picked["number"] if legacy_picked else None
    )
    assert new_events == legacy_events


def test_a_failed_later_window_never_feeds_a_partial_partition(
    monkeypatch, caplog,
):
    """Failure path: a read that fails on a later window poisons the whole
    read, so no partition returns the first window as if it were complete
    and pickup fails open with no claim."""
    full_window = [
        {"number": number, "title": f"task {number}", "body": "",
         "labels": [{"name": READY_LABEL}],
         "blockedBy": {"nodes": [], "totalCount": 0}}
        for number in range(1, 201)
    ]
    reads = []

    def fake_run(command, **kwargs):
        limit = int(command[command.index("--limit") + 1])
        reads.append(limit)
        if limit > open_issue_read.SCAN_WINDOW:
            raise subprocess.CalledProcessError(
                1, ["gh"], output="",
                stderr="error: HTTP 422: Validation Failed",
            )
        return json.dumps(full_window)

    install_run_command(monkeypatch, fake_run)
    reader = open_issue_read.OpenIssueRead(REPO)
    with pytest.raises(subprocess.CalledProcessError):
        reader.ready_candidates()
    with pytest.raises(subprocess.CalledProcessError):
        reader.epics()
    assert reads == [200, 400]

    with caplog.at_level("INFO"):
        assert claim.pick_issue(REPO) is None
    assert "blocked_by_check_failed" in caplog.text


def _issue_list_reads(gh) -> list[list[str]]:
    return [
        command for command in gh.commands
        if command_is(command, "gh", "issue", "list")
    ]


@pytest.mark.parametrize(
    "older_label",
    [delivery_labels.BUG_LABEL, P0_LABEL],
    ids=["bug", "p0"],
)
def test_a_queued_ticket_is_claimed_behind_a_thousand_unqueued_issues(
    monkeypatch, older_label,
):
    """Issue #2750: 1,000 older open Issues carrying only `bug` (or only
    `p0`) are not in any partition, must not fill the read, and the newer
    queued ticket is claimed from ONE open-Issue list read."""
    gh = FakeGh(REPO)
    for number in range(1, 1001):
        gh.add_issue(number, title=f"unqueued {number}", labels=(older_label,))
    gh.add_issue(1001, title="queued", labels=(READY_LABEL,))
    install_run_command(monkeypatch, gh)

    picked = claim.pick_issue(REPO)

    assert picked["number"] == 1001
    assert len(_issue_list_reads(gh)) == 1


def test_pickup_order_holds_behind_a_thousand_unqueued_issues(monkeypatch):
    """Issue #2750: behind 1,000 unqueued Issues, the queued `p0` ticket
    is claimed first; without it, the queued `bug` ticket beats plain."""
    gh = FakeGh(REPO)
    for number in range(1, 1001):
        gh.add_issue(
            number, title=f"unqueued {number}",
            labels=(delivery_labels.BUG_LABEL,),
        )
    gh.add_issue(1001, title="plain", labels=(READY_LABEL,))
    gh.add_issue(
        1002, title="bug", labels=(READY_LABEL, delivery_labels.BUG_LABEL),
    )
    gh.add_issue(1003, title="p0", labels=(READY_LABEL, P0_LABEL))
    install_run_command(monkeypatch, gh)

    assert claim.pick_issue(REPO)["number"] == 1003
    assert len(_issue_list_reads(gh)) == 1

    without_p0 = FakeGh(REPO)
    for number in range(1, 1001):
        without_p0.add_issue(
            number, title=f"unqueued {number}",
            labels=(delivery_labels.BUG_LABEL,),
        )
    without_p0.add_issue(1001, title="plain", labels=(READY_LABEL,))
    without_p0.add_issue(
        1002, title="bug", labels=(READY_LABEL, delivery_labels.BUG_LABEL),
    )
    install_run_command(monkeypatch, without_p0)

    assert claim.pick_issue(REPO)["number"] == 1002
    assert len(_issue_list_reads(without_p0)) == 1


@pytest.mark.parametrize(
    "only_label",
    [delivery_labels.BUG_LABEL, P0_LABEL],
    ids=["bug", "p0"],
)
def test_an_unqueued_issue_is_never_claimed(monkeypatch, only_label):
    """Issue #2750: an Issue carrying only `bug` or only `p0` is still
    never claimed."""
    gh = FakeGh(REPO)
    gh.add_issue(1, title="unqueued", labels=(only_label,))
    install_run_command(monkeypatch, gh)

    assert claim.pick_issue(REPO) is None


def test_an_overridden_queue_label_still_claims_behind_unqueued_issues(
    monkeypatch,
):
    """Issue #2750: a repository that overrides the queue label reads only
    its own queue label plus lifecycle labels, claims its server-side
    queued ticket behind 1,000 unqueued Issues, and ignores the default
    queue label."""
    gh = FakeGh(REPO)
    for number in range(1, 1001):
        gh.add_issue(
            number, title=f"unqueued {number}",
            labels=(delivery_labels.BUG_LABEL,),
        )
    gh.add_issue(1001, title="default queue", labels=(READY_LABEL,))
    gh.add_issue(1002, title="repo queue", labels=("ship",))
    install_run_command(monkeypatch, gh)

    picked = claim.pick_issue(REPO, dispatch_label="ship")

    assert picked["number"] == 1002
    assert len(_issue_list_reads(gh)) == 1
