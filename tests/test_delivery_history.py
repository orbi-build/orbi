"""Unit coverage for the shared delivery-attempt history scan (Issue #2690)."""
from __future__ import annotations

import pytest

from orbi import delivery_history, scene
from orbi.failure import Failure, render as render_failure
from tests.fakes.github import FakeGh, install_run_command

REPO = "acme/shop"
MARKER = "<!-- orbi:run=aaaa1111 -->"
STARTED = (
    f"{MARKER}\n<!-- orbi:comment=started -->\n"
    "Orbi started Pi: run_id=aaaa1111 priority=normal"
)
PR_URL = f"https://github.com/{REPO}/pull/51"


def _comment(login: str, body: str,
             at: str | None = "2026-12-01T08:00:00Z") -> dict:
    comment = {"author": {"login": login}, "body": body}
    if at is not None:
        comment["createdAt"] = at
    return comment


def _started(run_id: str = "aaaa1111") -> str:
    return (
        f"<!-- orbi:run={run_id} -->\n"
        "<!-- orbi:comment=started -->\n"
        f"Orbi started Pi: run_id={run_id} priority=normal"
    )


def _failure(run_id: str | None, *, reason: str = "provider_quota") -> str:
    block = render_failure(Failure(
        reason_code=reason, action_code="wait_quota", retry_safe=True,
        outcome="blocked",
    ))
    prefix = (
        f"<!-- orbi:run={run_id} -->\n"
        "<!-- orbi:comment=failure -->\n"
        if run_id is not None else ""
    )
    return prefix + block + "\n\nOrbi: blocked — stopped"


def _merged(run_id: str = "aaaa1111", pr_url: str = PR_URL,
            rounds: int = 2) -> str:
    return (
        f"<!-- orbi:run={run_id} -->\n"
        "<!-- orbi:comment=merged -->\n"
        f"Orbi merged PR: {pr_url}\n"
        "- review: pass\n"
        "- merged into: main\n\n"
        "<details><summary>Run details</summary>\n\n"
        "- merge_commit=deadbeef\n"
        f"- review_rounds={rounds}\n"
        "- commits=1\n"
        "- external_commits=0\n"
        f"- run_id={run_id}\n"
        f"- pr_url={pr_url}\n\n"
        "</details>"
    )


def _scene_body(run_id: str, pr_url: str, *, kind: str | None = "review-round",
                round_no: int = 1) -> str:
    kind_line = f"<!-- orbi:comment={kind} -->\n" if kind else ""
    return (
        f"<!-- orbi:run={run_id} -->\n{kind_line}"
        f"Orbi review round {round_no} for PR #51:\n\n"
        + scene.render(scene.Scene(
            run_id=run_id, base_branch="main", base_sha="abc123",
            pr_url=pr_url, review_round=round_no,
        ))
    )


@pytest.fixture
def trusted(monkeypatch):
    fake = FakeGh(REPO)
    for login in ("orbi-bot", "cloud", "selfhosted"):
        fake.add_collaborator(login, "admin")
    install_run_command(monkeypatch, fake)
    return fake


@pytest.mark.parametrize("body,expected", [
    (None, None),
    ("", None),
    ("   ", None),
    (STARTED, "started"),
    ("<!-- orbi:run=aaaa1111 -->\n<!-- orbi:comment=other -->\nx", None),
    ("<!-- orbi:comment=failure -->\nOrbi: blocked — x", "failure"),
    ("<!-- orbi:comment=other -->\nOrbi: blocked — x", None),
    (
        f"{MARKER}\n"
        '<!-- orbi:progress:v1 {"step":"review"} -->\n\n'
        "**Orbi progress**",
        None,
    ),
    (f"{MARKER}\n\n**Orbi progress**\n\n- role: review", None),
    ("Orbi: blocked — markerless", "failure"),
    ("just prose", None),
    (f"{MARKER}\nOrbi started Pi: run_id=aaaa1111", "started"),
    (f"{MARKER}\nOrbi review round 1 for PR #51: x", "review-round"),
    (
        f"{MARKER}\n<!-- orbi:failure:v1 {{}} -->\nOrbi: blocked — x",
        "failure",
    ),
    (f"{MARKER}\nOrbi merged PR: {PR_URL}", "merged"),
    (f"{MARKER}\nOrbi re-queued this Issue automatically: x", "requeued"),
    (f"{MARKER}\nunrelated line", None),
    ("```\n" + STARTED + "\n```", None),
])
def test_run_comment_kind_reads_canonical_and_historical_shapes(body, expected):
    assert delivery_history.run_comment_kind(body) == expected


def test_merged_facts_reads_canonical_and_legacy_receipts():
    assert delivery_history._merged_facts(_merged()) == (PR_URL, 2)
    legacy = (
        f"{MARKER}\n"
        f"Orbi merged PR: {PR_URL} (merge_commit=x review_rounds=3)"
    )
    assert delivery_history._merged_facts(legacy) == (PR_URL, 3)
    assert delivery_history._merged_facts(
        f"{MARKER}\nOrbi merged PR: {PR_URL}"
    ) == (PR_URL, None)
    assert delivery_history._merged_facts(
        f"{MARKER}\nreview_rounds=4"
    ) == (None, 4)


def test_merged_facts_rejects_missing_or_duplicate_receipt_rows():
    canonical = _merged()
    no_details = (
        f"{MARKER}\n<!-- orbi:comment=merged -->\nOrbi merged PR: {PR_URL}"
    )
    assert delivery_history._merged_facts(no_details) == (None, None)
    two_details = canonical + "\n<details><summary>x</summary></details>"
    assert delivery_history._merged_facts(two_details) == (None, None)
    duplicate = canonical.replace(
        "- review_rounds=2\n", "- review_rounds=2\n- review_rounds=2\n",
    )
    assert delivery_history._merged_facts(duplicate) == (None, None)
    no_rounds = canonical.replace("- review_rounds=2\n", "")
    assert delivery_history._merged_facts(no_rounds) == (PR_URL, None)


def test_scan_shapes_and_trust_modes_without_a_started_run():
    rest = {"user": {"login": "orbi-bot"}, "body": STARTED}
    anonymous = {"body": STARTED}
    no_login = {"author": {"login": None}, "body": STARTED}
    runs = delivery_history.scan_started_runs(
        [rest, anonymous, no_login], repo=REPO, require_trust=False,
    )
    assert [run.account for run in runs] == ["orbi-bot"]
    assert delivery_history.scan_started_runs([], repo=REPO) == []


def test_ending_before_started_is_ignored(trusted):
    comments = [
        _comment("orbi-bot", _failure("aaaa1111")),
        _comment("orbi-bot", _started("bbbb2222")),
    ]
    attempts = delivery_history.delivery_attempts(comments, repo=REPO)
    assert len(attempts) == 1
    assert attempts[0]["run_id"] == "bbbb2222"
    assert attempts[0]["ended"] is None
    assert attempts[0]["started_at"] is None or isinstance(
        attempts[0]["started_at"], str,
    )


def test_delivery_attempts_yielded_failure_without_block_and_requeued(trusted):
    comments = [
        _comment("cloud", _started("aaaa1111")),
        _comment("selfhosted", _started("bbbb2222")),
        _comment("selfhosted", "<!-- orbi:comment=failure -->\nno block"),
        _comment("cloud", _failure("aaaa1111")),
        _comment("cloud", _started("cccc3333")),
        _comment(
            "cloud",
            f"<!-- orbi:run=cccc3333 -->\n"
            "<!-- orbi:comment=requeued -->\n"
            "Orbi re-queued this Issue automatically",
        ),
    ]
    attempts = delivery_history.delivery_attempts(comments, repo=REPO)
    assert [(
        attempt["by"], attempt["run_id"], attempt["ended"],
        attempt["reason_code"], attempt["pr_url"],
    ) for attempt in attempts] == [
        ("cloud", "aaaa1111", "failed", "provider_quota", None),
        ("selfhosted", "bbbb2222", "yielded", None, None),
        ("cloud", "cccc3333", "requeued", None, None),
    ]


def test_delivery_attempts_reads_the_latest_scene_pr(trusted):
    first = f"https://github.com/{REPO}/pull/50"
    comments = [
        _comment("orbi-bot", _started("aaaa1111")),
        _comment("orbi-bot", _scene_body("aaaa1111", first)),
        _comment("orbi-bot", _scene_body("aaaa1111", PR_URL, round_no=2)),
        _comment("orbi-bot", _failure("aaaa1111")),
    ]
    attempts = delivery_history.delivery_attempts(comments, repo=REPO)
    assert attempts[0]["pr_url"] == PR_URL
    assert attempts[0]["ended"] == "failed"


def test_delivery_attempts_merged_receipt_and_missing_start_time(trusted):
    merged = _merged("aaaa1111", PR_URL, rounds=2)
    comment = _comment("orbi-bot", _started("aaaa1111"), at=None)
    attempts = delivery_history.delivery_attempts(
        [comment, _comment("orbi-bot", merged)], repo=REPO,
    )
    assert attempts == [{
        "by": "orbi-bot", "run_id": "aaaa1111",
        "started_at": None, "ended": "merged",
        "reason_code": None, "pr_url": PR_URL, "review_rounds": 2,
    }]
