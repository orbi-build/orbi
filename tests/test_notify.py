"""Telegram "needs you" notifications (Issues #1673, #2287).

The user outcome: a person who hands Issues to Orbi receives ONE Telegram
message when Orbi NEWLY puts a task into a state that waits for them
(ai-blocked, ai-needs-detail, ai-awaiting-merge), naming the state,
owner/repo#N <title> and the Issue link. The two PROBLEM stops
(ai-blocked, ai-needs-detail) also say, from their stop comment, why Orbi
stopped, what to do next, whether Orbi resumes by itself and where that
comment is (Issue #2287). "orbi notify test" checks the setup. A label a
person adds by hand sends nothing.

Evidence is the WIRE: every test points the adapter at a REAL local
http.server (tests/fakes/telegram.py) and asserts the requests it
received — the same urllib transport the person's bot endpoint sees.
Unit tests alone would not prove the real user path.

Notifications are a pure bypass: no failure here changes a label, a
comment or a delivery's exit.
"""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import pytest

from orbi import (
    blocked_comment,
    clarify,
    config as config_domain,
    failure,
    github,
    health_state,
    journal,
    language,
    notify,
    notify_text,
    runner_health,
)
from orbi.delivery_labels import (
    AWAITING_MERGE_LABEL,
    BLOCKED_LABEL,
    EVENT_AWAITING_MERGE,
    EVENT_BLOCKED,
    EVENT_CLAIM,
    EVENT_HUMAN_REVIEW_WAITING,
    NEEDS_DETAIL_LABEL,
)
from seam import seam

from tests.fakes.clarify import stub_judgment
from tests.fakes.github import FakeGh, install_empty_issue_comments
from tests.fakes.telegram import (
    TelegramEndpoint,
    bind_notify,
    closed_origin,
    unanswered_origin,
)

# A token-shaped value (9 digits + 35 url-safe chars). It is NOT a real
# bot token: the tests always point the adapter at 127.0.0.1.
TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ"
CHAT_ID = "-1001234567890"
RUN_ID = "a1b2c3d4"


def config_for(*, chat_id: str | None = CHAT_ID) -> config_domain.RunnerConfig:
    return config_domain.RunnerConfig(telegram_chat_id=chat_id)


@dataclass
class HostLanguageConfig:
    """The host config `message_language` shape #1660 adds to RunnerConfig.

    `RunnerConfig` does not carry the field yet (Issue #1660 owns it), so
    the adapter reads it defensively with `getattr`; this stand-in lets
    the tests pin both languages before that field lands.
    """

    telegram_chat_id: str | None = CHAT_ID
    message_language: str = "en"
    repo_dir: Path = Path(".")
    source_repos: tuple[str, ...] = ()


def bind(monkeypatch, *, config=None, token=TOKEN) -> None:
    """Bind one tick's config and token, through notify.tick_start."""
    bind_notify(
        monkeypatch, config if config is not None else config_for(), token,
    )


# The full community-help sentence a GitHub body and the `orbi notify test`
# terminal output end with (Issue #1684), from the `orbi.language` catalog.
HELP_EN = (
    "Need help? Join the Orbi community: https://t.me/+kJRTTpFGBRU0M2Y9"
)
HELP_ZH = "需要帮助？加入 Orbi 用户群：https://t.me/+kJRTTpFGBRU0M2Y9"
# The compact one-line community entry a PHONE alert ends with (Issue
# #2289): the task lines stay first and the help line fits one line.
ALERT_HELP_EN = "Help: https://t.me/+kJRTTpFGBRU0M2Y9"
ALERT_HELP_ZH = "帮助：https://t.me/+kJRTTpFGBRU0M2Y9"


# The stop comment every blocked scene hands to the ONE exit (Issue
# #1730): its own readable text plus the failure record the exit writes.
REPO = "o/r"
ISSUE = 7


def stop_body(*, reason: str | None = "the delivery command failed",
              action: str | None = "check the credentials, then re-run",
              reason_code: str = "credential_missing",
              language_code: str = "en") -> str:
    """One scene body: a failure record and the reason/action lines.

    `reason_code` picks the record the exit keeps: `credential_missing` (a
    reason only a person repairs) or `base_ci_red` (one the engine resumes by
    itself). `reason`/`action` set to None drop that line, the shape whose
    comment records no such sentence (Issue #2287 acceptance 5).
    """
    action_code, retry_safe = failure.DISPOSITIONS[reason_code]
    lines = [
        failure.render(failure.Failure(
            reason_code=reason_code, action_code=action_code,
            retry_safe=retry_safe,
        )),
        "**Orbi: blocked — waiting on a human decision**",
    ]
    if reason is not None:
        lines.append(
            f"{language.text(language_code, 'failure.reason_label')} {reason}"
        )
    if action is not None:
        lines.append(
            f"{language.text(language_code, 'failure.action_label')} {action}"
        )
    return "\n".join(lines)


def handoff_en() -> str:
    """The blocked stop's explicit-handoff sentence (catalog unblock step)."""
    return (
        "Orbi does not resume by itself — an explicit handoff is needed: "
        + language.text("en", "blocked.unblock_step")
        + "."
    )


def handoff_zh() -> str:
    """The same sentence in the host's Chinese."""
    return (
        "Orbi 不会自行恢复 —— 需要您显式交接："
        + language.text("zh", "blocked.unblock_step")
        + "。"
    )


# --- adapter wire contract -------------------------------------------------


def test_send_posts_the_documented_request_and_reports_success(monkeypatch):
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        assert notify.send("hello") is True
        assert endpoint.requests[0]["path"] == f"/bot{TOKEN}/sendMessage"
        assert endpoint.requests[0]["content_type"] == "application/json"
        assert endpoint.messages() == [{"chat_id": CHAT_ID, "text": "hello"}]


@pytest.mark.parametrize("status,body,reason", [
    (401, b'{"ok": false, "description": "Unauthorized"}', "token_invalid"),
    (429, b'{"ok": false, "description": "Too Many Requests"}', "rate_limited"),
    (500, b'{"ok": false, "description": "Server Error"}', "platform_error"),
    (503, b'{"ok": false, "description": "Unavailable"}', "platform_error"),
    (400, b'{"ok": false, "description": "Bad Request"}', "rejected"),
    (403, b'{"ok": false, "description": "Forbidden"}', "rejected"),
    (200, b'{"ok": false, "error_code": 400}', "rejected"),
    (200, b"not json at all", "rejected"),
])
def test_send_classifies_each_status_from_the_body(
    monkeypatch, caplog, status, body, reason,
):
    with TelegramEndpoint(status=status, body=body) as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        caplog.set_level("INFO")
        assert notify.send("hello") is False
        assert endpoint.requests  # the request really reached the endpoint
        assert f"notify_failed reason={reason}" in caplog.text
        assert TOKEN not in caplog.text


@pytest.mark.parametrize("body,detail", [
    (b'{"ok": false, "description": "Bad Request: chat not found"}',
     'detail="Bad Request: chat not found"'),
    (b'{"ok": false, "description": "Forbidden: bot is not a member"}',
     'detail="Forbidden: bot is not a member"'),
    (b'{"ok": false, "error_code": 400}', None),
    (b"not json at all", None),
    (b"[]", None),
    (b'{"ok": false, "description": 17}', None),
])
def test_send_records_telegrams_description_as_detail(
    monkeypatch, caplog, body, detail,
):
    """Telegram's own sentence joins the failure line (Issue #1686).

    The local endpoint answers exactly like the real API: a rejected
    request carries a human-readable `description`. It is recorded as
    `detail=` so the common setup mistakes (wrong chat id, `/start` not
    sent, the bot not in the group) are readable without a log hunt. A
    body without a string description keeps the pre-#1686 line.
    """
    with TelegramEndpoint(status=400, body=body) as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        caplog.set_level("INFO")
        assert notify.send("hello") is False
        assert "notify_failed reason=rejected" in caplog.text
        if detail is None:
            assert "detail=" not in caplog.text
        else:
            assert detail in caplog.text
        assert TOKEN not in caplog.text


def test_send_reports_timeout_when_the_endpoint_does_not_answer_in_time(
    monkeypatch, caplog,
):
    with TelegramEndpoint(delay=0.5) as endpoint:
        endpoint.point(monkeypatch, timeout=0.15)
        bind(monkeypatch)
        caplog.set_level("INFO")
        assert notify.send("hello") is False
        assert "notify_failed reason=timeout" in caplog.text


def test_send_reports_network_error_when_the_endpoint_is_unreachable(
    monkeypatch, caplog,
):
    closed_origin(monkeypatch, timeout=1.0)
    bind(monkeypatch)
    caplog.set_level("INFO")
    assert notify.send("hello") is False
    assert "notify_failed reason=network_error" in caplog.text


def test_send_classifies_a_wrapped_timeout_as_a_timeout(
    monkeypatch, caplog,
):
    """urllib reports a do_open timeout as URLError(reason=TimeoutError).

    A listener whose accept queue is full makes the TCP connect itself
    time out — the real shape urllib wraps into that URLError — so the
    classification is pinned without replacing urllib (Issue #1698).
    """
    with unanswered_origin(monkeypatch):
        bind(monkeypatch)
        caplog.set_level("INFO")
        assert notify.send("hello") is False
        assert "notify_failed reason=timeout" in caplog.text


class BoomConfig:
    """A config whose chat-id read raises: the bypass swallows it."""

    @property
    def telegram_chat_id(self):
        raise RuntimeError("broken config")

    deploy_home = Path("/deploy")


class BoomText:
    """A value whose string rendering raises while a message is built."""

    def __str__(self):
        raise RuntimeError("broken value")


def test_public_functions_swallow_a_broken_config(monkeypatch, capsys):
    bind(monkeypatch)
    notify.tick_start(BoomConfig())
    assert notify.doctor_lines(BoomConfig()) == []
    assert notify.test_command(BoomConfig()) == 1
    out = capsys.readouterr().out
    assert "notify_failed reason=network_error" in out
    assert out.rstrip().endswith(HELP_EN)


def test_stop_alert_swallows_a_message_build_failure(monkeypatch):
    bind(monkeypatch)
    notify.stop_alert(
        ISSUE, repo=BoomText(), label=BLOCKED_LABEL, body=stop_body(),
        comment_url=None, comment_language="en", read_title=lambda: "t",
    )


def test_patch_applied_swallows_a_message_build_failure(monkeypatch):
    """The moved decision keeps the pure-bypass guard: a broken value
    while building the message never escapes (Issue #1684)."""
    bind(monkeypatch)
    notify.patch_applied(
        EVENT_AWAITING_MERGE, [AWAITING_MERGE_LABEL], {"ai-pr-opened"},
        repo=BoomText(), number=7, read_title=lambda: "t",
    )


def test_send_is_not_configured_reports_the_missing_setting(
    monkeypatch, caplog,
):
    bind(monkeypatch, config=config_for(chat_id=None), token=None)
    caplog.set_level("INFO")
    assert notify.send("hello") is False
    assert "notify_failed reason=not_configured" in caplog.text
    assert "telegram_chat_id" in caplog.text


# --- fixed message text ----------------------------------------------------


def test_the_stop_alert_is_the_fixed_text(monkeypatch):
    """Acceptance 1: the reason in one line, the next action, the
    resume-or-handoff sentence and the stop comment's permalink, beside the
    existing headline, status, issue line, Issue link and help line."""
    permalink = f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-1"
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        notify.stop_alert(
            ISSUE, repo=REPO, label=BLOCKED_LABEL, body=stop_body(),
            comment_url=permalink, comment_language="en",
            read_title=lambda: "Fix the thing",
        )
        assert endpoint.texts() == [
            "Orbi · Needs your attention: Orbi is stuck and needs you\n"
            f"{REPO}#{ISSUE} Fix the thing\n"
            f"https://github.com/{REPO}/issues/{ISSUE}\n"
            f"Stop comment: {permalink}\n"
            "Reason: the delivery command failed\n"
            "Next action: check the credentials, then re-run\n"
            f"{handoff_en()}\n"
            f"{ALERT_HELP_EN}"
        ]


def test_the_stop_alert_quotes_the_comment_under_a_zh_host(monkeypatch):
    """Acceptance 2: the alert's own labels and sentences render in the
    host's `zh`, and the quoted reason/action stay the stop comment's text
    (here the run wrote that comment in Chinese)."""
    permalink = f"https://github.com/{REPO}/issues/{ISSUE}#issuecomment-2"
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch, config=HostLanguageConfig(message_language="zh"))
        notify.stop_alert(
            ISSUE, repo=REPO, label=BLOCKED_LABEL,
            body=stop_body(
                reason="交付命令执行失败", action="请修复凭据后重新运行",
                language_code="zh",
            ),
            comment_url=permalink, comment_language="zh",
            read_title=lambda: "修复这个问题",
        )
        assert endpoint.texts() == [
            "Orbi · 需要您处理：Orbi 卡住了，需要您处理\n"
            f"{REPO}#{ISSUE} 修复这个问题\n"
            f"https://github.com/{REPO}/issues/{ISSUE}\n"
            f"停止评论：{permalink}\n"
            "原因：交付命令执行失败\n"
            "下一步：请修复凭据后重新运行\n"
            f"{handoff_zh()}\n"
            f"{ALERT_HELP_ZH}"
        ]


def test_the_stop_alert_says_when_orbi_resumes_by_itself(monkeypatch):
    """Acceptance 3: a reason whose stop the engine resumes on its own
    (`base_ci_red`, Issue #1825) says so; every other reason says an
    explicit handoff is needed (the test above). No permalink means no link
    line — never a guessed URL."""
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        notify.stop_alert(
            ISSUE, repo=REPO, label=BLOCKED_LABEL,
            body=stop_body(
                reason_code="base_ci_red",
                reason="main is already red on check 'unit'",
                action="fix main; the delivery resumes once it is green",
            ),
            comment_url=None, comment_language="en",
            read_title=lambda: "Fix the thing",
        )
        assert endpoint.texts() == [
            "Orbi · Needs your attention: Orbi is stuck and needs you\n"
            f"{REPO}#{ISSUE} Fix the thing\n"
            f"https://github.com/{REPO}/issues/{ISSUE}\n"
            "Reason: main is already red on check 'unit'\n"
            "Next action: fix main; the delivery resumes once it is green\n"
            "Orbi resumes by itself — no relabel is needed.\n"
            f"{ALERT_HELP_EN}"
        ]


EMPTY_LABELS = (
    f"{language.text('en', 'failure.reason_label')}\n"
    f"{language.text('en', 'failure.action_label')}"
)


@pytest.mark.parametrize("extra", [
    "",             # the scene rendered no reason/action line at all
    EMPTY_LABELS,   # the labels are there with nothing after them
])
def test_a_stop_without_a_recorded_reason_says_it_is_unknown(
    monkeypatch, extra,
):
    """Acceptance 5: a comment that records no reason says so in one line
    and still sends the rest of the message."""
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        notify.stop_alert(
            ISSUE, repo=REPO, label=BLOCKED_LABEL,
            body=stop_body(reason=None, action=None) + (
                f"\n{extra}" if extra else ""
            ),
            comment_url=None, comment_language="en",
            read_title=lambda: "Fix the thing",
        )
        assert endpoint.texts() == [
            "Orbi · Needs your attention: Orbi is stuck and needs you\n"
            f"{REPO}#{ISSUE} Fix the thing\n"
            f"https://github.com/{REPO}/issues/{ISSUE}\n"
            "Reason: the reason is unknown\n"
            f"{handoff_en()}\n"
            f"{ALERT_HELP_EN}"
        ]


SECOND_RECORD = failure.render(failure.Failure(
    reason_code="human_decision_required", action_code="decide",
    retry_safe=False,
))


@pytest.mark.parametrize("extra", ["", f"\n{SECOND_RECORD}"])
def test_a_missing_or_corrupt_record_keeps_the_handoff_sentence(
    monkeypatch, extra,
):
    """A record that says nothing — absent, or two blocks that cannot be
    read as one — decides nothing: the alert still goes out, and it says a
    handoff is needed rather than promising a resume."""
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        notify.stop_alert(
            ISSUE, repo=REPO, label=BLOCKED_LABEL,
            body=stop_body() + extra,
            comment_url=None, comment_language="en",
            read_title=lambda: "Fix the thing",
        )
        assert endpoint.texts() == [
            "Orbi · Needs your attention: Orbi is stuck and needs you\n"
            f"{REPO}#{ISSUE} Fix the thing\n"
            f"https://github.com/{REPO}/issues/{ISSUE}\n"
            "Reason: the delivery command failed\n"
            "Next action: check the credentials, then re-run\n"
            f"{handoff_en()}\n"
            f"{ALERT_HELP_EN}"
        ]


def test_message_language_defaults_to_english_without_the_key(monkeypatch):
    """A host config without #1660's key sends the English text."""
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch, config=config_for())
        notify.needs_detail_stop(
            REPO, ISSUE, "Fix the thing", comment_url=None,
            ready_label="ai-ready", language_code="en",
        )
        text = endpoint.texts()[0]
    assert text.startswith(
        "Orbi · Needs your attention: Orbi needs more detail\n"
        f"{REPO}#{ISSUE} Fix the thing\n"
        f"https://github.com/{REPO}/issues/{ISSUE}\n"
        "Reason: "
    )
    assert text.endswith(f"{ALERT_HELP_EN}")


@pytest.mark.parametrize("language_code,sentence", [
    ("en", "This bot only sends Orbi alerts; replies to it are not read."),
    ("zh", "这个机器人只发送 Orbi 提醒，它不会读取您的回复。"),
])
def test_the_test_notification_says_replies_are_not_read(
    language_code, sentence,
):
    """Acceptance #2288: a person who answers the bot is told the reply
    is not read, in the host language."""
    assert notify_text.test_message(language_code).endswith(sentence)


def test_notify_test_uses_the_host_message_language(monkeypatch, capsys):
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        assert notify.test_command(HostLanguageConfig(message_language="zh")) == 0
        assert capsys.readouterr().out.strip() == "ok"
        assert endpoint.texts() == [
            "Orbi 测试通知\n"
            "这条消息确认您的接收配置可用，之后的通知会是这个样子。\n"
            "这个机器人只发送 Orbi 提醒，它不会读取您的回复。"
        ]


def test_a_stop_alert_is_silent_for_an_ordinary_handoff_label(monkeypatch):
    """Only a stop that needs a person sends: `ai-awaiting-merge` is an
    ordinary handoff and its message comes from the label patch."""
    reads = []
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        notify.stop_alert(
            ISSUE, repo=REPO, label=AWAITING_MERGE_LABEL, body=stop_body(),
            comment_url=None, comment_language="en",
            read_title=lambda: reads.append(ISSUE) or "t",
        )
        assert endpoint.requests == []
        assert reads == []


def test_the_needs_detail_alert_is_silent_when_notifications_are_off(
    monkeypatch,
):
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch, config=config_for(chat_id=None), token=None)
        notify.needs_detail_stop(
            REPO, ISSUE, "t", comment_url=None,
            ready_label="ai-ready", language_code="en",
        )
        assert endpoint.requests == []


def test_a_stop_alert_is_silent_when_notifications_are_off(monkeypatch):
    """Notifications off: nothing is sent AND no title is read — the gate
    runs before the read, exactly as the label patch's did (Issue #1673)."""
    reads = []
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch, config=config_for(chat_id=None), token=None)
        notify.stop_alert(
            ISSUE, repo=REPO, label=BLOCKED_LABEL, body=stop_body(),
            comment_url=None, comment_language="en",
            read_title=lambda: reads.append(ISSUE) or "t",
        )
        assert endpoint.requests == []
        assert reads == []


# --- github.apply_label_patch hook -----------------------------------------


def test_the_label_patch_never_sends_the_blocked_alert(monkeypatch):
    """Issue #2287: the blocked alert moved to the stop exit.

    The patch lands BEFORE the stop comment exists, so at this moment
    neither the reason that comment records nor its permalink is knowable:
    the patch sends nothing and reads no title, and the exit's own alert is
    tested end to end below."""
    reads = []
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        monkeypatch.setattr(
            seam, "run_command", lambda command, **k: "",
        )
        monkeypatch.setattr(
            seam, "issue_view",
            lambda *a, **k: reads.append(a) or {
                "title": "Fix the thing",
                # The transition reads the Issue's real labels.
                "labels": [{"name": "ai-ready"}],
            },
        )
        github.apply_label_patch(
            7, repo="o/r", event=EVENT_BLOCKED,
        )
        assert endpoint.requests == []
        # Only the label presence read ran; no title read for a message.
        assert all("title" not in read for read in reads)


def test_a_blocked_stop_alert_quotes_and_links_the_comment_it_posted(
    monkeypatch,
):
    """Acceptance 1, end to end over the REAL gh adapter: the exit writes
    the label, posts the stop comment through gh, and the alert it sends
    names that comment's own reason and action and links it."""
    gh = FakeGh(REPO)
    gh.add_issue(ISSUE, title="Fix the thing", labels=("ai-ready",))
    monkeypatch.setattr(seam, "run_command", gh)
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        blocked_comment.post_blocked_comment(
            ISSUE, repo=REPO, body=stop_body(), language_code="en",
        )
        posted = gh.issues[ISSUE]["comments"][-1]
        assert endpoint.texts() == [
            "Orbi · Needs your attention: Orbi is stuck and needs you\n"
            f"{REPO}#{ISSUE} Fix the thing\n"
            f"https://github.com/{REPO}/issues/{ISSUE}\n"
            f"Stop comment: {posted['url']}\n"
            "Reason: the delivery command failed\n"
            "Next action: check the credentials, then re-run\n"
            f"{handoff_en()}\n"
            f"{ALERT_HELP_EN}"
        ]
    # The quoted lines are the posted comment's own text, not a re-render.
    assert "**Reason:** the delivery command failed" in posted["body"]
    assert "**Action:** check the credentials, then re-run" in posted["body"]


def test_apply_label_patch_notifies_awaiting_merge(monkeypatch):
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        monkeypatch.setattr(
            seam, "run_command", lambda command, **k: "",
        )
        monkeypatch.setattr(
            seam, "issue_view", lambda *a, **k: {
                "title": "Ready to merge",
                "labels": [{"name": "ai-ready"}, {"name": "ai-pr-opened"}],
            },
        )
        github.apply_label_patch(
            7, repo="o/r", event=EVENT_AWAITING_MERGE,
        )
        assert endpoint.texts() == [
            "Orbi · Needs your attention: "
            "Waiting for you to approve the merge\n"
            "o/r#7 Ready to merge\n"
            "https://github.com/o/r/issues/7"
        ]


def test_the_gate_label_patch_never_notifies(monkeypatch):
    """Issue #1691: the gate's label patch stays (it avoids re-writing
    labels every tick) but sends nothing. The message belongs to the
    checklist block, which runs once per delivery — a normal delivery
    already carries ai-ready, so a trigger here fires almost never."""
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        monkeypatch.setattr(
            seam, "run_command", lambda command, **k: "",
        )
        reads = []
        monkeypatch.setattr(
            seam, "issue_view",
            lambda number, field, *, repo, **k: reads.append(field) or {
                "title": "Review me",
                "labels": [{"name": "ai-pr-opened"}],
            },
        )
        github.apply_label_patch(
            7, repo="o/r", event=EVENT_HUMAN_REVIEW_WAITING,
        )
        github.apply_label_patch(
            7, repo="o/r", event=EVENT_HUMAN_REVIEW_WAITING,
        )
        assert endpoint.texts() == []
        # No message means no title read: the patch is pure label work.
        assert "title" not in reads


def test_human_review_waiting_sends_the_wait_message(monkeypatch):
    """Issue #1691: one message with the wait status, the Issue line, the
    link and the help line (the person must step in)."""
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        notify.human_review_waiting("o/r", 7, "Review me")
        assert endpoint.texts() == [
            "Orbi · Needs your attention: Waiting for your review\n"
            "o/r#7 Review me\n"
            "https://github.com/o/r/issues/7\n"
            f"{ALERT_HELP_EN}"
        ]


def test_human_review_waiting_message_follows_the_language(monkeypatch):
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch, config=HostLanguageConfig(message_language="zh"))
        notify.human_review_waiting("o/r", 7, "复核我")
        assert endpoint.texts() == [
            "Orbi · 需要您处理：等您人工验收\n"
            "o/r#7 复核我\n"
            "https://github.com/o/r/issues/7\n"
            f"{ALERT_HELP_ZH}"
        ]


def test_human_review_waiting_is_silent_when_notifications_are_off(
    monkeypatch,
):
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch, config=config_for(chat_id=None))
        notify.human_review_waiting("o/r", 7, "Review me")
        assert endpoint.requests == []


def test_human_review_waiting_swallows_a_message_build_failure(monkeypatch):
    bind(monkeypatch)
    notify.human_review_waiting(BoomText(), 7, "t")


def test_apply_label_patch_does_not_notify_a_non_attention_add(monkeypatch):
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)

        def fake_run(command, **kwargs):
            assert command[0:2] == ["gh", "api"]  # the whole-set write only
            return ""

        monkeypatch.setattr(seam, "run_command", fake_run)
        reads = []
        monkeypatch.setattr(
            seam, "issue_view",
            lambda *a, **k: reads.append(a) or {"labels": []},
        )
        github.apply_label_patch(7, repo="o/r", event=EVENT_CLAIM)
        assert endpoint.requests == []
        # Issue #2369: the claim reads the labels ONCE (the whole-set
        # replacement needs the current set) and never the title.
        assert reads == [(7, "labels")]


def test_apply_label_patch_sends_nothing_when_the_label_write_fails(
    monkeypatch,
):
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)

        def boom(*args, **kwargs):
            raise RuntimeError("gh write failed")

        monkeypatch.setattr(seam, "run_command", boom)
        monkeypatch.setattr(
            seam, "issue_view",
            lambda *a, **k: {"labels": [{"name": "ai-ready"}]},
        )
        with pytest.raises(RuntimeError, match="gh write failed"):
            github.apply_label_patch(
                7, repo="o/r", event=EVENT_AWAITING_MERGE,
            )
        assert endpoint.requests == []


def test_apply_label_patch_sends_without_a_title_when_the_read_fails(
    monkeypatch,
):
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        monkeypatch.setattr(
            seam, "run_command", lambda command, **k: "",
        )

        def view(number, field, **kwargs):
            if field == "labels":
                return {"labels": [{"name": "ai-ready"}]}
            raise RuntimeError("gh issue view failed")

        monkeypatch.setattr(seam, "issue_view", view)
        github.apply_label_patch(
            7, repo="o/r", event=EVENT_AWAITING_MERGE,
        )
        assert endpoint.texts() == [
            "Orbi · Needs your attention: "
            "Waiting for you to approve the merge\n"
            "o/r#7\n"
            "https://github.com/o/r/issues/7"
        ]


def test_apply_label_patch_makes_no_github_read_when_notifications_are_off(
    monkeypatch,
):
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch, config=config_for(chat_id=None), token=None)
        monkeypatch.setattr(
            seam, "run_command", lambda command, **k: "",
        )
        reads = []
        monkeypatch.setattr(
            seam, "issue_view",
            lambda number, field, *, repo, **k: reads.append(field) or {
                "title": "t",
                "labels": [{"name": "ai-ready"}],
            },
        )
        github.apply_label_patch(
            7, repo="o/r", event=EVENT_AWAITING_MERGE,
        )
        # Only the label read the write needs ran; no title read.
        assert reads == ["labels"]
        assert endpoint.requests == []


# --- clarify.enforce hook --------------------------------------------------


def _thin_verdict() -> clarify.ClarifyVerdict:
    return clarify.ClarifyVerdict(
        passed=False, missing=("observable_result",),
    )


def _record_writes(monkeypatch):
    comments: list = []
    edits: list = []

    def comment(number, *, repo, body):
        # The write prints the created comment's permalink, which the stop
        # alert links (Issue #2287).
        comments.append((number, repo, body))
        return f"https://github.com/{repo}/issues/{number}#issuecomment-1"

    monkeypatch.setattr(seam, "comment_issue", comment)
    monkeypatch.setattr(
        seam, "apply_label_patch",
        lambda number, *, repo, event, ready_label=None: edits.append(
            (number, repo, NEEDS_DETAIL_LABEL, ready_label)),
    )
    # The clarify stop reads the Issue timeline before it writes; no
    # comments here (Issue #2253).
    install_empty_issue_comments(monkeypatch)
    return comments, edits


def test_clarify_stop_sends_one_needs_detail_message(monkeypatch):
    """Acceptance 4: the thin-ticket stop sends its recorded reason and next
    action and links the stop comment it just posted."""
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        stub_judgment(monkeypatch, _thin_verdict())
        comments, edits = _record_writes(monkeypatch)
        assert clarify.enforce(
            {"number": 7, "title": "Thin ticket"}, config_for(),
            "o/r", RUN_ID,
        ) is False
        assert len(comments) == 1 and len(edits) == 1
        assert endpoint.texts() == [
            "Orbi · Needs your attention: Orbi needs more detail\n"
            "o/r#7 Thin ticket\n"
            "https://github.com/o/r/issues/7\n"
            "Stop comment: https://github.com/o/r/issues/7#issuecomment-1\n"
            "Reason: The pre-flight check says the Issue does not state "
            "pieces a delivery needs:\n"
            "Next action: Edit the Issue body into this shape, then add the "
            "`ai-ready` label again:\n"
            "Orbi does not resume by itself — after you edit the ticket, add "
            "`ai-ready` back to resume.\n"
            f"{ALERT_HELP_EN}"
        ]
    # The quoted lines are the comment's own text.
    body = comments[0][2]
    assert language.text("en", "clarify.intro") in body
    assert language.text(
        "en", "clarify.repair", ready_label="ai-ready") in body


def test_the_needs_detail_alert_follows_the_host_language(monkeypatch):
    """Acceptance 2: a `zh` host renders the alert's own labels and
    sentences in Chinese, while the quoted reason and action stay exactly
    as the (English) stop comment wrote them."""
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch, config=HostLanguageConfig(message_language="zh"))
        stub_judgment(monkeypatch, _thin_verdict())
        comments, _ = _record_writes(monkeypatch)
        assert clarify.enforce(
            {"number": 7, "title": "Thin ticket"}, config_for(),
            "o/r", RUN_ID,
        ) is False
        assert endpoint.texts() == [
            "Orbi · 需要您处理：需要您补充信息\n"
            "o/r#7 Thin ticket\n"
            "https://github.com/o/r/issues/7\n"
            "停止评论：https://github.com/o/r/issues/7#issuecomment-1\n"
            "原因：The pre-flight check says the Issue does not state pieces "
            "a delivery needs:\n"
            "下一步：Edit the Issue body into this shape, then add the "
            "`ai-ready` label again:\n"
            "Orbi 不会自行恢复 —— 补好工单后重新添加 `ai-ready` 即可继续。\n"
            f"{ALERT_HELP_ZH}"
        ]
    assert "The pre-flight check says" in comments[0][2]


def test_clarify_stop_still_stops_when_the_endpoint_is_down(
    monkeypatch, caplog,
):
    closed_origin(monkeypatch, timeout=1.0)
    bind(monkeypatch)
    monkeypatch.setattr(
        seam, "judge_issue_body", lambda *a, **k: _thin_verdict(),
    )
    comments, edits = _record_writes(monkeypatch)
    caplog.set_level("INFO")
    assert clarify.enforce(
        {"number": 7, "title": "Thin ticket"}, config_for(),
        "o/r", RUN_ID,
    ) is False
    assert len(comments) == 1 and len(edits) == 1
    assert "notify_failed reason=network_error" in caplog.text


def test_clarify_stop_sends_nothing_when_the_write_fails(monkeypatch):
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        bind(monkeypatch)
        monkeypatch.setattr(
            seam, "judge_issue_body", lambda *a, **k: _thin_verdict(),
        )
        _record_writes(monkeypatch)

        def boom(*args, **kwargs):
            raise RuntimeError("gh write failed")

        monkeypatch.setattr(seam, "apply_label_patch", boom)
        assert clarify.enforce(
            {"number": 7, "title": "Thin ticket"}, config_for(),
            "o/r", RUN_ID,
        ) is True
        assert endpoint.requests == []


# --- tick_start / half-configuration ---------------------------------------


def test_tick_start_reports_a_missing_token_and_sends_nothing(
    monkeypatch, caplog,
):
    monkeypatch.delenv(notify.TOKEN_ENV, raising=False)
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        caplog.set_level("INFO")
        notify.tick_start(config_for())
        assert "notify_failed reason=not_configured" in caplog.text
        assert notify.TOKEN_ENV in caplog.text
        assert endpoint.requests == []


def test_tick_start_reports_an_empty_token(monkeypatch, caplog):
    monkeypatch.setenv(notify.TOKEN_ENV, "")
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        caplog.set_level("INFO")
        notify.tick_start(config_for())
        assert "notify_failed reason=not_configured" in caplog.text
        assert endpoint.requests == []


def test_tick_start_without_a_chat_id_is_silent(monkeypatch, caplog):
    monkeypatch.delenv(notify.TOKEN_ENV, raising=False)
    caplog.set_level("INFO")
    notify.tick_start(config_for(chat_id=None))
    assert "notify_failed" not in caplog.text


def test_tick_start_binds_the_token_for_the_stop_alert(monkeypatch):
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        notify.tick_start(config_for())
        notify.needs_detail_stop(
            REPO, ISSUE, "t", comment_url=None,
            ready_label="ai-ready", language_code="en",
        )
        assert len(endpoint.texts()) == 1


def test_the_tick_binds_the_notifier_at_preflight(monkeypatch, tmp_path):
    """The real tick wires the notifier: runner.main -> _preflight.

    Without notify.tick_start(config) in the tick's preflight the stop
    alert never sees a chat id, so no message is ever sent: the user
    outcome ("Orbi blocks Issue N: the endpoint gets one message")
    depends on this one call site.
    """
    from orbi import claim, runner

    (tmp_path / "prompts").mkdir()
    for name in ("prompt.md", "prompt_review.md"):
        (tmp_path / "prompts" / name).write_text("prompt", encoding="utf-8")
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["o/r"]\n'
        f'telegram_chat_id = "{CHAT_ID}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    monkeypatch.setitem(
        claim.__dict__, "pick_next_delivery",
        lambda repos, slot_dir, max_concurrency,
               active_milestone=None, **_kw: None,
    )
    monkeypatch.setattr(seam, "run_command", lambda command, **kwargs: "[]")
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        assert runner.main(["--config", str(config_path)]) == 0
        # Bound by the tick's own preflight, never by this test: the
        # stop alert reads its chat id and language from that binding.
        notify.stop_alert(
            ISSUE, repo=REPO, label=BLOCKED_LABEL, body=stop_body(),
            comment_url=None, comment_language="en",
            read_title=lambda: "t",
        )
        assert endpoint.texts() == [
            "Orbi · Needs your attention: Orbi is stuck and needs you\n"
            f"{REPO}#{ISSUE} t\n"
            f"https://github.com/{REPO}/issues/{ISSUE}\n"
            "Reason: the delivery command failed\n"
            "Next action: check the credentials, then re-run\n"
            f"{handoff_en()}\n"
            f"{ALERT_HELP_EN}"
        ]


# --- doctor and "orbi notify test" -----------------------------------------


def test_doctor_lines_name_the_missing_variable_and_env_file(monkeypatch):
    monkeypatch.delenv(notify.TOKEN_ENV, raising=False)
    config = config_domain.RunnerConfig(
        telegram_chat_id=CHAT_ID, deploy_home=Path("/deploy"),
    )
    lines = notify.doctor_lines(config)
    assert len(lines) == 1
    assert notify.TOKEN_ENV in lines[0]
    assert "is not set" in lines[0]
    assert "/deploy/.orbi/env" in lines[0]
    assert TOKEN not in lines[0]


def test_doctor_lines_are_empty_when_configured_or_off(monkeypatch):
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    assert notify.doctor_lines(config_for()) == []
    monkeypatch.delenv(notify.TOKEN_ENV, raising=False)
    assert notify.doctor_lines(config_for(chat_id=None)) == []


def test_notify_test_command_prints_ok_and_exits_zero(monkeypatch, capsys):
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        assert notify.test_command(config_for()) == 0
        assert capsys.readouterr().out.strip() == "ok"
        assert endpoint.texts() == [
            "Orbi test notification\n"
            "Your notification target works. Future alerts look like this.\n"
            "This bot only sends Orbi alerts; replies to it are not read."
        ]


def test_notify_test_command_prints_the_bad_token_reason(
    monkeypatch, capsys,
):
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    with TelegramEndpoint(
        status=401, body=b'{"ok": false, "description": "Unauthorized"}',
    ) as endpoint:
        endpoint.point(monkeypatch)
        assert notify.test_command(config_for()) == 1
        assert capsys.readouterr().out.strip() == (
            "notify_failed reason=token_invalid detail=Unauthorized\n"
            f"{HELP_EN}"
        )


def test_notify_test_shows_the_rejected_reason_and_the_help_line_in_zh(
    monkeypatch, capsys, caplog,
):
    """Acceptance #1686: a wrong chat id is readable, not just `rejected`.

    The local endpoint answers the real API's 400 body, so this is the
    user's own path: `orbi notify test` prints the classified reason,
    Telegram's sentence and the community help line in the host
    `message_language`, and the journal line carries the same detail.
    """
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    body = b'{"ok": false, "description": "Bad Request: chat not found"}'
    with TelegramEndpoint(status=400, body=body) as endpoint:
        endpoint.point(monkeypatch)
        caplog.set_level("INFO")
        assert notify.test_command(config_domain.RunnerConfig(
            telegram_chat_id=CHAT_ID, message_language="zh",
        )) == 1
        out = capsys.readouterr().out
        assert "notify_failed reason=rejected" in out
        assert "Bad Request: chat not found" in out
        assert out.rstrip().endswith(HELP_ZH)
        assert 'detail="Bad Request: chat not found"' in caplog.text
        assert TOKEN not in caplog.text
        assert len(endpoint.texts()) == 1


def test_notify_test_command_without_a_chat_id_names_it(
    monkeypatch, capsys,
):
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        assert notify.test_command(config_for(chat_id=None)) == 1
        out = capsys.readouterr().out
        assert "telegram_chat_id" in out
        assert out.rstrip().endswith(HELP_EN)
        assert endpoint.requests == []


def test_orbi_notify_test_runs_through_the_cli(
    monkeypatch, tmp_path, capsys,
):
    """The real user entry point: `orbi notify test` sends and prints ok."""
    from orbi import cli

    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "prompt.md").write_text("p", encoding="utf-8")
    (tmp_path / "prompts" / "prompt_review.md").write_text(
        "r", encoding="utf-8")
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["o/r"]\n'
        f'repo_dir = "{repo}"\n'
        f'telegram_chat_id = "{CHAT_ID}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        assert cli.main(
            ["notify", "test", "--config", str(config_path)],
        ) == 0
        assert capsys.readouterr().out.strip() == "ok"
        assert len(endpoint.texts()) == 1


def test_orbi_notify_test_cli_shows_telegrams_reason_and_the_help_line(
    monkeypatch, tmp_path, capsys,
):
    """The real CLI path with a wrong chat id (Issue #1686).

    Same entry point a person runs by hand: the host config asks for
    Chinese, the endpoint rejects the chat, and the printed report names
    the reason, Telegram's sentence and the community help line.
    """
    from orbi import cli

    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "prompt.md").write_text("p", encoding="utf-8")
    (tmp_path / "prompts" / "prompt_review.md").write_text(
        "r", encoding="utf-8")
    config_path = tmp_path / "orbi.toml"
    config_path.write_text(
        'source_repos = ["o/r"]\n'
        f'repo_dir = "{repo}"\n'
        'telegram_chat_id = "-42"\n'
        'message_language = "zh"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    body = b'{"ok": false, "description": "Bad Request: chat not found"}'
    with TelegramEndpoint(status=400, body=body) as endpoint:
        endpoint.point(monkeypatch)
        assert cli.main(
            ["notify", "test", "--config", str(config_path)],
        ) == 1
        out = capsys.readouterr().out
        assert "reason=rejected" in out
        assert "Bad Request: chat not found" in out
        assert out.rstrip().endswith(HELP_ZH)
        assert endpoint.messages() == [
            {"chat_id": "-42", "text": notify_text.TEST_ZH},
        ]


# --- redaction -------------------------------------------------------------


def test_redaction_hides_the_telegram_token():
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    redacted = journal.redact_secrets(url)
    assert TOKEN not in redacted
    assert "bot<redacted>" in redacted
    assert TOKEN not in journal.redact_secrets(f"token={TOKEN}")


# --- merged-PR announcements (Issue #1674) ---------------------------------


def merged_config(tmp_path, *, chat_id=CHAT_ID, source_repo="owner/repo"):
    """A config the merged-PR scan reads: one repo, a tmp watermark dir."""
    return config_domain.RunnerConfig(
        telegram_chat_id=chat_id,
        repo_dir=tmp_path,
        source_repos=(source_repo,),
    )


def orbi_pr(number, title, *, merged_at="2026-10-16T19:00:00Z",
            head="orbi/owner-repo-issue-7", repo="owner/repo"):
    """One merged-PR node as the GraphQL read returns it."""
    return {
        "number": number,
        "title": title,
        "url": f"https://github.com/{repo}/pull/{number}",
        "headRefName": head,
        "mergedAt": merged_at,
    }


def merged_text(number=7, title="Fix the thing", *,
                repo="owner/repo", language="en"):
    """The fixed code-merged message for one PR."""
    headline = (
        "Orbi · 代码已合并：" if language == "zh" else "Orbi · Code merged: "
    )
    return (
        f"{headline}{repo}#{number} {title}\n"
        f"https://github.com/{repo}/pull/{number}"
    )


class FakeMergedRead:
    """A stubbed gh read returning the scripted merged-PR nodes."""

    def __init__(self, prs=()):
        self.prs = list(prs)
        self.calls = []
        self.failure = None

    def __call__(self, command, **kwargs):
        self.calls.append(list(command))
        if self.failure is not None:
            raise self.failure
        return json.dumps({
            "data": {"repository": {"pullRequests": {"nodes": self.prs}}},
        })


def test_a_newly_merged_orbi_pr_is_announced_exactly_once(
    monkeypatch, tmp_path,
):
    """Acceptance 1: an orbi/ PR merged after the watermark sends ONE
    message naming the title and link; the next tick sends nothing."""
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    fake = FakeMergedRead()
    monkeypatch.setattr(seam, "run_command", fake)
    config = merged_config(tmp_path)
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        notify.tick_start(config)
        assert endpoint.requests == []
        fake.prs = [orbi_pr(7, "Fix the thing")]
        notify.tick_start(config)
        assert endpoint.texts() == [merged_text(7, "Fix the thing")]
        notify.tick_start(config)
        assert len(endpoint.texts()) == 1


def test_a_non_orbi_pr_is_not_announced(monkeypatch, tmp_path):
    """Acceptance 2: a merged PR whose head branch is not orbi/ is not
    one of Orbi's deliveries."""
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    fake = FakeMergedRead([orbi_pr(1, "Old")])
    monkeypatch.setattr(seam, "run_command", fake)
    config = merged_config(tmp_path)
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        notify.tick_start(config)
        fake.prs = [orbi_pr(
            2, "Another delivery", head="feature/other",
            merged_at="2026-10-16T20:00:00Z",
        )]
        notify.tick_start(config)
        assert endpoint.requests == []


def test_an_orbi_prefixed_branch_orbi_did_not_create_is_silent(
    monkeypatch, tmp_path,
):
    """Issue #1776 acceptance 2: a self-hosted user may name a branch with
    an `orbi/` prefix (`orbi/manual`). Only the stable delivery branch
    `orbi/<owner>-<repo>-issue-<n>` is Orbi's own, so `orbi/manual` merged
    in the same window stays silent while the real delivery is announced."""
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    fake = FakeMergedRead([orbi_pr(1, "Old")])
    monkeypatch.setattr(seam, "run_command", fake)
    config = merged_config(tmp_path)
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        notify.tick_start(config)
        fake.prs = [
            orbi_pr(2, "Hand-made branch", head="orbi/manual",
                    merged_at="2026-10-16T20:00:00Z"),
            orbi_pr(3, "Our delivery", head="orbi/owner-repo-issue-3",
                    merged_at="2026-10-16T21:00:00Z"),
        ]
        notify.tick_start(config)
        assert endpoint.texts() == [merged_text(3, "Our delivery")]


def test_first_enable_skips_a_merge_that_happened_before(monkeypatch, tmp_path):
    """Acceptance 3: turning notifications on sends nothing for PRs merged
    earlier; a PR merged afterwards is announced once."""
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    old = orbi_pr(1, "Already merged", merged_at="2026-01-01T00:00:00Z")
    fresh = orbi_pr(2, "Merged after", merged_at="2026-02-01T00:00:00Z")
    fake = FakeMergedRead([old])
    monkeypatch.setattr(seam, "run_command", fake)
    config = merged_config(tmp_path)
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        notify.tick_start(config)
        assert endpoint.requests == []
        fake.prs = [fresh, old]
        notify.tick_start(config)
        assert endpoint.texts() == [merged_text(2, "Merged after")]


def test_off_deletes_the_watermark_and_reenabling_does_not_replay(
    monkeypatch, tmp_path,
):
    """Acceptance 4: notifications off sends nothing and drops the
    watermark; turning them back on does not replay what merged between."""
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    fake = FakeMergedRead([orbi_pr(1, "Old", merged_at="2026-01-01T00:00:00Z")])
    monkeypatch.setattr(seam, "run_command", fake)
    path = tmp_path / ".orbi" / "notify-merged-since"
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        notify.tick_start(merged_config(tmp_path))
        assert path.exists()
        fake.calls.clear()
        monkeypatch.delenv(notify.TOKEN_ENV, raising=False)
        notify.tick_start(merged_config(tmp_path, chat_id=None))
        assert not path.exists()
        assert fake.calls == []
        monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
        fake.prs = [orbi_pr(
            2, "Merged while off", merged_at="2026-03-01T00:00:00Z",
        )]
        notify.tick_start(merged_config(tmp_path))
        assert endpoint.requests == []


def test_a_missing_token_drops_the_watermark_and_a_later_fix_does_not_replay(
    monkeypatch, tmp_path,
):
    """Acceptance 4: when notifications stay on but the token is missing,
    the watermark is dropped too, so restoring the token does not replay
    the gap."""
    fake = FakeMergedRead([orbi_pr(1, "Old", merged_at="2026-01-01T00:00:00Z")])
    monkeypatch.setattr(seam, "run_command", fake)
    path = tmp_path / ".orbi" / "notify-merged-since"
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
        notify.tick_start(merged_config(tmp_path))
        assert path.exists()
        monkeypatch.delenv(notify.TOKEN_ENV, raising=False)
        fake.calls.clear()
        notify.tick_start(merged_config(tmp_path))
        assert not path.exists()
        assert fake.calls == []
        monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
        fake.prs = [orbi_pr(
            2, "Merged during the gap", merged_at="2026-04-01T00:00:00Z",
        )]
        notify.tick_start(merged_config(tmp_path))
        assert endpoint.requests == []


def test_a_read_failure_is_logged_and_retried_next_tick(
    monkeypatch, tmp_path, caplog,
):
    """Acceptance 5: a failed read sends nothing, leaves the watermark
    unchanged and records one notify_failed; the next tick announces."""
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    fake = FakeMergedRead()
    monkeypatch.setattr(seam, "run_command", fake)
    config = merged_config(tmp_path)
    path = tmp_path / ".orbi" / "notify-merged-since"
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        notify.tick_start(config)
        before = path.read_text(encoding="utf-8")
        fake.failure = RuntimeError("gh exploded")
        caplog.set_level("INFO")
        notify.tick_start(config)
        assert endpoint.requests == []
        assert path.read_text(encoding="utf-8") == before
        assert "notify_failed reason=merged_check_failed" in caplog.text
        fake.failure = None
        fake.prs = [orbi_pr(7, "Fix the thing")]
        notify.tick_start(config)
        assert endpoint.texts() == [merged_text(7, "Fix the thing")]


def test_a_check_that_cannot_run_is_logged_and_the_tick_completes(
    monkeypatch, tmp_path, caplog,
):
    """Issue #1696: when the merged-PR check cannot run at all -- here
    `<repo_dir>/.orbi` is not writable, so the watermark lock cannot be
    opened -- the tick still completes (pure bypass) and the journal says
    `notify_failed reason=merged_check_failed` instead of the check
    silently never running."""
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    fake = FakeMergedRead([orbi_pr(7, "Fix the thing")])
    monkeypatch.setattr(seam, "run_command", fake)
    run_dir = tmp_path / ".orbi"
    run_dir.mkdir()
    run_dir.chmod(0o500)
    try:
        caplog.set_level("INFO")
        notify.tick_start(merged_config(tmp_path))
    finally:
        run_dir.chmod(0o700)
    assert fake.calls == []
    assert caplog.text.count(
        "notify_failed reason=merged_check_failed",
    ) == 1


@pytest.mark.parametrize("garbage", [
    "not json",                  # unparseable
    "[]", '{"a": 1}',            # parseable, wrong JSON type
    '"0"', '"zzz"',              # parseable string, not a mergedAt
])
def test_a_garbage_watermark_starts_fresh_and_is_rewritten(
    monkeypatch, tmp_path, garbage,
):
    """Acceptance 6: a watermark file with garbage replays nothing and is
    rewritten from this tick's read.

    The parseable-but-not-a-timestamp strings are the trap: compared as
    plain strings, a LOW one ("0") matches every real mergedAt and
    replays the backlog, a HIGH one ("zzz") matches none and silences
    the scan forever."""
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    fake = FakeMergedRead([orbi_pr(1, "Already merged")])
    monkeypatch.setattr(seam, "run_command", fake)
    config = merged_config(tmp_path)
    path = tmp_path / ".orbi" / "notify-merged-since"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(garbage, encoding="utf-8")
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        notify.tick_start(config)
        assert endpoint.requests == []
    assert json.loads(path.read_text(encoding="utf-8")) == (
        "2026-10-16T19:00:00Z"
    )


def test_two_overlapping_ticks_send_only_one(monkeypatch, tmp_path):
    """Acceptance 7: two ticks racing the same merge send exactly one."""
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    fake = FakeMergedRead()
    monkeypatch.setattr(seam, "run_command", fake)
    config = merged_config(tmp_path)
    with TelegramEndpoint(delay=0.3) as endpoint:
        endpoint.point(monkeypatch)
        notify.tick_start(config)  # establish the watermark
        fake.prs = [orbi_pr(7, "Fix the thing")]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(notify.tick_start, config) for _ in range(2)
            ]
            for future in futures:
                future.result(timeout=30)
    assert endpoint.texts() == [merged_text(7, "Fix the thing")]


def test_a_busy_watermark_lock_skips_the_tick(monkeypatch, tmp_path):
    """The lock is the cross-tick guard: a held lock skips this tick
    instead of waiting or double-sending."""
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    fake = FakeMergedRead([orbi_pr(7, "Fix the thing")])
    monkeypatch.setattr(seam, "run_command", fake)
    config = merged_config(tmp_path)
    path = tmp_path / ".orbi" / "notify-merged-since"
    # Make the bounded non-blocking wait expire at once (Issue #95 guard):
    # the lock stays held for the whole test, so no 5 s real wait.
    monkeypatch.setitem(health_state.__dict__, "HEALTH_LOCK_TIMEOUT_S", -1.0)
    holder = health_state.acquire_health_lock(path, blocking=True)
    try:
        with TelegramEndpoint() as endpoint:
            endpoint.point(monkeypatch)
            notify.tick_start(config)
            assert endpoint.requests == []
            assert fake.calls == []
    finally:
        os.close(holder)


@pytest.mark.parametrize("language", ["en", "zh"])
def test_merged_message_uses_the_host_language(monkeypatch, tmp_path, language):
    """The message follows the host message_language (#1660)."""
    monkeypatch.setenv(notify.TOKEN_ENV, TOKEN)
    fake = FakeMergedRead()
    monkeypatch.setattr(seam, "run_command", fake)
    config = HostLanguageConfig(
        message_language=language,
        repo_dir=tmp_path,
        source_repos=("owner/repo",),
    )
    with TelegramEndpoint() as endpoint:
        endpoint.point(monkeypatch)
        notify.tick_start(config)
        fake.prs = [orbi_pr(7, "Fix the thing")]
        notify.tick_start(config)
        assert endpoint.texts() == [
            merged_text(7, "Fix the thing", language=language)
        ]
