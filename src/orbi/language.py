#!/usr/bin/env python3
"""The message language: one typed setting, one message catalog (Issue #1660).

Orbi's own GitHub comments are written in the run's bound message
language. The setting has exactly two values, `zh` (Simplified Chinese)
and `en` (English), and is named for Orbi's MESSAGES rather than for
comments because the same setting will also choose the language of
Orbi's notifications (the Telegram adapter already reads it). There is no
runtime `auto` and no guessing from an Issue, a contributor, a browser or
a changed OS locale.

Precedence is the existing configuration/policy binding, per key:

* an explicit `message_language` in the repository's `.github/orbi.toml`
  on the default branch wins;
* otherwise the instance host `orbi.toml`;
* otherwise `en`.

A repository key that is absent inherits -- nothing is copied from the host
or from the example. An unsupported explicit value reports its source, key,
value and the allowed values (Article 4.5 fail fast).

The module owns: the values and their validation, the locale seeding
`orbi setup` uses for a NEW host config, the one flat message catalog, and
the instruction appended at the model-session boundary so a custom prompt
template receives the same effective language instruction.

It is deliberately NOT a framework or a translation service: no locale
database, no plural/gender machinery, no runtime translation of arbitrary
prose. A message is one key with an English and a Chinese rendering; the
renderers keep their structure (markers, machine fields, enums) intact and
translate only the human prose.
"""
from __future__ import annotations

import os
import re
from typing import Mapping

from orbi.closed_issue_stop import CLOSED_ISSUE_MESSAGES
from orbi.language_failure import FAILURE_MESSAGES
from orbi.language_terms import EXTRA_MESSAGES
from orbi.language_terms_question import CI_QUESTION_MESSAGES

LANGUAGE_EN = "en"
LANGUAGE_ZH = "zh"
LANGUAGES = (LANGUAGE_EN, LANGUAGE_ZH)
DEFAULT_LANGUAGE = LANGUAGE_EN
MESSAGE_LANGUAGE_KEY = "message_language"

# The locale variables `orbi setup` reads, in POSIX precedence order. The
# language signal is these strings only: Python's numeric locale
# (`locale.getdefaultlocale`, `setlocale`) is never consulted -- it is not
# available in a clean sandbox and answers a different question.
LOCALE_VARIABLES = ("LC_ALL", "LC_MESSAGES", "LANG")


class LanguageError(ValueError):
    """An explicit message_language value is not `zh` or `en`."""


def allowed_values() -> str:
    """The allowed values as a quoted, comma-separated list."""
    return ", ".join(repr(value) for value in LANGUAGES)


def normalize_language(value: object, *, source: str) -> str:
    """Validate one explicit setting; report source, key, value, allowed.

    The returned value is always one of :data:`LANGUAGES`. Anything else --
    a wrong type, an unknown string, an empty string -- raises
    :class:`LanguageError` naming the file it came from, the key, the
    offending value and the allowed values, so the reader knows exactly
    what to fix and where.
    """
    if isinstance(value, str) and value in LANGUAGES:
        return value
    raise LanguageError(
        f"{source}: {MESSAGE_LANGUAGE_KEY} must be one of "
        f"{allowed_values()}; got {value!r}"
    )


def of(config: object) -> str:
    """The effective language bound to one config object.

    The single reading point for a runner config: the host validation
    already guarantees a supported value, and every config object
    carries the field (a hand-built test config binds it explicitly).
    """
    value = config.message_language  # type: ignore[attr-defined]
    return value if value in LANGUAGES else DEFAULT_LANGUAGE


def language_from_locale(environ: Mapping[str, str] | None = None) -> str:
    """The initial language for a NEW host config, from the user's locale.

    `LC_ALL`, `LC_MESSAGES`, `LANG` in that order: the first one set to a
    non-empty value decides. A `zh` territory tag (`zh`, `zh_CN`,
    `zh-CN.UTF-8`, `zh_TW@euro`) is Chinese; every other value -- and no
    value at all, the container/`C` case -- is English.
    """
    env = os.environ if environ is None else environ
    for name in LOCALE_VARIABLES:
        value = env.get(name)
        if not isinstance(value, str) or not value.strip():
            continue
        # Strip the codeset and modifier before comparing: `zh_CN.UTF-8`
        # and `zh_TW@euro` are Chinese, `C.UTF-8` is not.
        tag = value.strip().split(".", 1)[0].split("@", 1)[0].lower()
        if tag == "zh" or tag.startswith("zh_") or tag.startswith("zh-"):
            return LANGUAGE_ZH
        return LANGUAGE_EN
    return DEFAULT_LANGUAGE


# The message-language line of an example config, as bytes: an
# UNCOMMENTED `message_language = ...` in the example is a human's explicit
# choice, a commented one is the documented default.
_MESSAGE_LANGUAGE_SET_RE = re.compile(rb"^[ \t]*message_language[ \t]*=",
                                      re.MULTILINE)
_MESSAGE_LANGUAGE_COMMENTED_RE = re.compile(
    rb"^[ \t]*#[ \t]*message_language[ \t]*=[^\n]*", re.MULTILINE,
)
# The first top-level table header, [table] or [[repositories]]: a
# seeded key must land before it, never inside the table (Issue #1687).
_TABLE_HEADER_RE = re.compile(rb"^[ \t]*\[", re.MULTILINE)


def seed_config(payload: bytes,
                environ: Mapping[str, str] | None = None) -> bytes:
    """Seed a NEW host config's `message_language` from the locale.

    An uncommented value in the example (the deployment-local adjacent
    example or the packaged one) is an explicit human choice and is
    preserved untouched. Otherwise the created config carries the locale
    language as a TOP-level key: a commented default is activated in place
    only while it is top-level, else the key is inserted before the first
    table header. Only a config being CREATED is rewritten -- an existing
    orbi.toml, including one missing the key, is never touched.
    """
    if _MESSAGE_LANGUAGE_SET_RE.search(payload):
        return payload
    seeded = language_from_locale(environ)
    line = f'{MESSAGE_LANGUAGE_KEY} = "{seeded}"'.encode("utf-8")
    header = _TABLE_HEADER_RE.search(payload)
    commented = _MESSAGE_LANGUAGE_COMMENTED_RE.search(payload)
    # Top-level key: a commented default is activated only BEFORE the first
    # table header; inside a table it belongs to that table (Issue #2271).
    if commented is not None and (header is None or commented.start() < header.start()):
        return _MESSAGE_LANGUAGE_COMMENTED_RE.sub(line, payload, count=1)
    # No usable commented line: insert the key before the first table header.
    if header is not None:
        return payload[:header.start()] + line + b"\n" + payload[header.start():]
    separator = b"" if not payload or payload.endswith(b"\n") else b"\n"
    return payload + separator + line + b"\n"


# --- the message catalog ---------------------------------------------------
#
# One entry per message: the English rendering and the Chinese rendering,
# both `str.format` templates for the fields the caller passes. Keys are
# `area.name`. A renderer translates ONLY the human prose of a comment:
# markers, machine fields, JSON keys, enums, paths, commands, URLs, error
# codes, labels and raw logs are never catalog entries.
MESSAGES: dict[str, tuple[str, str]] = {
    # The human review checklist (the ai-human-review gate).
    "human_review.title": ("**Orbi human review checklist**", "**Orbi 人工复核清单**"),
    "human_review.method": (
        "How to review: read the PR's full diff ({pr_url}) and its per-job CI results ({checks_url}), run the repository's own test suite locally, then confirm the two columns below.",
        "复核方式：阅读 PR 的完整 diff（{pr_url}）与逐作业 CI 结果（{checks_url}），在本地跑仓库测试，再确认下面两栏。",
    ),
    "human_review.column1": (
        "Column 1 · what the AI verified (evidence, not a to-do):",
        "栏一 · AI 已验证（证据，不是待办）：",
    ),
    "human_review.column1_empty": ("(no readable automated-verification evidence)", "（无可读的自动化验证证据）"),
    "human_review.column2": (
        "Column 2 · what a person still confirms (the minimal machine-unverifiable set):",
        "栏二 · 需要人确认（机器验不了的最小集合）：",
    ),
    "human_review.confirm": (
        "Once it looks right, add the `{label}` label to this Issue and Orbi resumes the review and merge on the next tick; until then the delivery waits here (run_id={run_id}).",
        "确认无误后给本 Issue 打 `{label}` 标签，Orbi 会在下一个 tick 继续评审与合并；在此之前交付在此等待（run_id={run_id}）。",
    ),
    "human_review.column2_empty": (
        "Column 2 · what a person still confirms: **no human intervention needed** — this delivery carries no item the machine cannot verify, so the `{label}` label is not required (run_id={run_id}).",
        "栏二 · 需要人确认：**无需人工介入** —— 本次交付没有识别出机器验不了的条目，不要求 `{label}` 标签（run_id={run_id}）。",
    ),
    "human_review.item_test_result": ("Test result: PR CI reported no failing check (observed: {checks})", "测试结果：PR CI 未报告任何失败的检查（观察到：{checks}）"),
    "human_review.item_changed_files": ("Changed files: {count}", "改动文件数：{count}"),
    "human_review.item_intent": (
        "Intent judgment: automated tests can only show that the implementation matches the tests, never that the tests match the intent — whether this change matches the original expectation needs a person",
        "业务意图判断：自动化测试只能证明实现与测试一致，不能证明测试与意图一致——本次改动是否符合原始预期，需要人确认",
    ),
    "human_review.item_ui": ("UI look and wording: tests cannot assert rendered output or phrasing; a person confirms them in the real interface", "UI 视觉与文案：测试断言不到渲染效果与措辞，需要人在真实界面确认"),
    "human_review.item_deploy": ("External-environment verification: deployment / CI / monitoring changes must be verified in the real environment, which local tests cannot cover", "外部环境验证：部署 / CI / 监控类改动要在真实环境验证，本机测试覆盖不到"),
    "human_review.item_evidence": ("Missing test evidence: no readable test result was recorded, so the automated verification level of this delivery is unknown", "测试证据缺失：没有可读的测试结果记录，本次交付的自动化验证程度未知"),
    "human_review.item_diff": ("Unreadable changed-file list: what this delivery actually changed cannot be determined, so the verification scope is unknown", "改动文件清单不可读：无法确定本次交付实际改了什么，验证范围未知"),
    # The merge handoff (a ready PR blocked by repository policy).
    "handoff.headline": (
        "Orbi: PR #{pr_number} is delivered and waiting for a maintainer "
        "action.",
        "Orbi：PR #{pr_number} 已交付，等待维护者处理。",
    ),
    "handoff.policy_heading": (
        "blocked by this repository policy:",
        "以下仓库策略阻塞了合并：",
    ),
    "handoff.next_step": (
        "After the named policy action, Orbi will resume and merge the PR.",
        "完成上述策略要求的操作后，Orbi 会继续并合并该 PR。",
    ),

    # Review rounds and findings.
    "review.round_heading": (
        "Orbi review round {round} for PR #{pr_number}: "
        "{blockers} blocker(s), {majors} major(s).",
        "Orbi 评审第 {round} 轮，PR #{pr_number}："
        "{blockers} 个 blocker、{majors} 个 major。",
    ),
    "review.findings_heading": ("### Findings", "### 评审发现"),
    "review.findings_milestone": ("review findings: round {round}, {blockers} blocker(s), {majors} major(s) for PR #{pr_number}", "评审发现：第 {round} 轮，PR #{pr_number} 有 {blockers} 个 blocker、{majors} 个 major"),
    "review.findings_outcome": ("**Orbi review findings**\n\nround {round}: {blockers} blocker(s), {majors} major(s); the next review session retries the same PR automatically", "**Orbi 评审发现**\n\n第 {round} 轮：{blockers} 个 blocker、{majors} 个 major；下一个评审 session 会自动重试同一个 PR"),
    "review.delivered_outcome": ("**Orbi delivered**\n\nPR {pr_url} merged (merge_commit={merge_commit} review_rounds={round})", "**Orbi 已交付**\n\nPR {pr_url} 已合并（合并提交 {merge_commit}，共 {round} 个评审轮次）"),
    "review.base_advance_heading": ("Orbi base advance retry {round} for PR #{pr_number}:", "Orbi base 同步重试第 {round} 次，PR #{pr_number}："),
    "review.gate_ci_blocked": ("CI merge gate blocked: {message} (run_id={run_id})", "CI 合并门禁被阻塞：{message}（run_id={run_id}）"),
    "review.gate_blocked": ("Merge gate blocked: {message} (run_id={run_id})", "合并门禁被阻塞：{message}（run_id={run_id}）"),
    "review.gate_next_step": ("The next review session merges the latest origin/{base_branch} into the branch in-session, resolves conflicts, and reruns the full test suite", "下一个评审 session 会在会话内把最新的 origin/{base_branch} 合并进分支、解决冲突，并重跑完整测试套件"),
    "review.gate_exhausted": ("base-advance retry budget exhausted; a human must resolve the hot base before this PR can continue.", "base 同步重试预算已用尽；必须由人工处理这个频繁变动的 base，该 PR 才能继续。"),
    "review.merge_skipped_blocked": ("Orbi merge skipped for PR #{pr_number}: the source Issue is labelled `{label}`, so the reviewed head {head} was not merged (run_id={run_id}).\n\nThe PR is left open and the labels are unchanged; a human decides the next step.", "Orbi 跳过 PR #{pr_number} 的合并：源 Issue 带有 `{label}` 标签，因此已评审的 head {head} 未被合并（run_id={run_id}）。\n\n该 PR 保持打开、标签不变；下一步由人决定。"),
    "review.label_repair_failed": ("Orbi failed: PR {pr_url} is open but the delivery labels could not be repaired ({reason}); the Issue is ai-blocked", "Orbi 失败：PR {pr_url} 已打开，但交付标签无法修复（{reason}）；该 Issue 已标记为 ai-blocked"),
    "review.absorb_violation": (" Absorb contract violated (machine-checked): the round started with the head already behind origin/{base_branch} and ended with verdict=pass while the head still does not contain origin/{base_branch} — the session neither merged the base in-session nor reported the abandoned absorb as findings; the next review session must merge origin/{base_branch} into the branch or emit findings stating the attempted-and-abandoned absorb with the concrete reason, never an unrelated push", " 违反 absorb 约定（机器校验）：本轮开始时 head 已落后于 origin/{base_branch}，结束时 verdict=pass 但 head 仍不包含 origin/{base_branch} —— session 既没有在会话内合并 base，也没有把放弃的 absorb 作为 findings 上报；下一个评审 session 必须把 origin/{base_branch} 合并进分支，或给出声明“尝试并放弃 absorb”及具体原因的 findings，绝不能改成无关的推送"),
    "review.external_pr_round": ("Orbi external PR review round {round} for PR #{pr_number}: verdict={verdict}, blockers={blockers}, majors={majors}, minors={minors}; CI={state} ({checks}).", "Orbi 外部 PR 评审第 {round} 轮，PR #{pr_number}：verdict={verdict}, blockers={blockers}, majors={majors}, minors={minors}；CI={state}（{checks}）。"),
    "review.review_report_open": ("<details>\n<summary>Review report</summary>\n\n", "<details>\n<summary>评审报告</summary>\n\n"),
    "review.external_conclusion": ("The engine does not merge external PRs and does not set a Milestone: a maintainer decides whether to accept this contribution and which version it ships in. The Issue waits at ai-blocked until then (run_id={run_id})", "引擎不会合并外部 PR，也不会设置 Milestone：是否接受这份贡献、以及它随哪个版本发布，由维护者决定。在此之前该 Issue 保持 ai-blocked 等待（run_id={run_id}）"),
    "review.same_findings": (
        "Findings are the same as round {round}.",
        "发现与第 {round} 轮相同。",
    ),
    "review.finding_level": ("Level:", "级别："),
    "review.finding_location": ("Location:", "位置："),
    "review.finding_note": ("Note:", "说明："),
    "review.finding_fix": ("Fix:", "修复："),
    # The ONE unblock step of a blocked delivery (Issue #1724). The claim
    # scans skip `ai-blocked`, so it is removed BEFORE `ai-fix-needed` goes
    # on; relabelling alone hits the same block again. Every message that
    # tells a person how to resume a PR composes this entry through the
    # `{unblock_step}` field `text()` fills in, so the step cannot drift
    # message by message again.
    "blocked.unblock_step": (
        "remove `ai-blocked`, then add `ai-fix-needed`",
        "移除 `ai-blocked`，再添加 `ai-fix-needed`",
    ),
    # The blocked review-stage failure comment (Issue #1701): WHY it
    # blocked, then HOW a human resumes it. The generic action is chosen
    # by exception type, never by exception text.
    "review.blocked_rounds_reason": (
        "the independent review of PR {pr_url} used every one of its "
        "review rounds without producing a mergeable result",
        "PR {pr_url} 的独立评审已用完所有评审轮次，仍未得到可合并的结果",
    ),
    "review.blocked_rounds_action": (
        "Fix what the findings above point at (usually the Issue's "
        "acceptance criteria) — {unblock_step}: that gives PR {pr_url} a "
        "fresh review-round budget.",
        "请修复上面评审发现所指出的问题（通常是该 Issue 的验收标准）——"
        "{unblock_step}：这样 PR {pr_url} 会重新获得一整轮评审预算。",
    ),
    "review.blocked_human_reason": (
        "the independent review of PR {pr_url} requires a human decision",
        "PR {pr_url} 的独立评审需要人工决定",
    ),
    "review.blocked_human_action": (
        "{fix}. To resume PR {pr_url}: {unblock_step}.",
        "{fix}。要继续 PR {pr_url}：{unblock_step}。",
    ),
    "review.blocked_failed_reason": (
        "the independent review of PR {pr_url} failed: {detail}",
        "PR {pr_url} 的独立评审失败：{detail}",
    ),
    "review.blocked_generic_action": (
        "Fix what the reason names (changing labels alone does not change "
        "it). To resume PR {pr_url}: {unblock_step}. If this PR should not "
        "continue, close the PR and this Issue.",
        "请修复原因中指出的问题（只改标签不会改变它）。要继续 PR {pr_url}："
        "{unblock_step}。如果这个 PR 不应继续，请关闭该 PR 和这个 Issue。",
    ),

    # The live progress comment and the terminal outcome.
    "progress.header": ("**Orbi progress**", "**Orbi 进度**"),
    "progress.run_details": ("Run details", "运行详情"),
    "progress.milestone": ("Orbi:", "Orbi："),
    "progress.milestone_heading": ("{prefix} {headline}", "{prefix}{headline}"),
    "progress.field.role": ("role", "角色"),
    "progress.field.step": ("step", "阶段"),
    "progress.field.reported_at": ("reported at", "报告时间"),
    "progress.field.last_activity": ("last activity", "最近活动"),
    "progress.field.activity": ("activity", "活动"),
    "progress.field.tests": ("tests", "测试"),
    "progress.field.pr": ("PR", "PR"),
    "progress.field.recovery": ("recovery", "恢复状态"),
    "progress.field.review_round": ("review/fix round", "评审/修复轮次"),
    "progress.field.issue": ("issue", "Issue"),
    "progress.field.priority": ("priority", "优先级"),
    "progress.field.phase": ("phase", "阶段状态"),
    "progress.field.elapsed": ("elapsed", "已用时间"),
    "progress.field.branch": ("branch", "分支"),
    "progress.field.session": ("session", "会话"),
    "progress.field.fork_parent": ("fork parent", "上游父仓库提交"),
    "progress.outcome_headline": (
        "**Orbi {outcome} — {disposition}**",
        "**Orbi {outcome} —— {disposition}**",
    ),
    "progress.outcome_blocked": ("blocked", "已阻塞"),
    "progress.outcome_fix_needed": ("fix needed", "需要修复"),
    "progress.disposition_blocked": (
        "waiting on a human decision", "等待人工决定",
    ),
    "progress.disposition_retry": (
        "the engine will retry", "引擎会自动重试",
    ),
    "progress.default_reason_blocked": (
        "Orbi could not complete the delivery because a required "
        "operation failed.",
        "Orbi 无法完成交付，因为某个必需的操作失败了。",
    ),
    "progress.default_reason_retry": (
        "Orbi found a problem that must be fixed before it can continue.",
        "Orbi 发现了一个必须先修复的问题，然后才能继续。",
    ),
    "progress.what_to_do": (
        "What you need to do: {action}", "您需要做的操作：{action}",
    ),
    "progress.nothing": ("Nothing", "无需操作"),
    "progress.what_happened": ("What happened: {reason}", "发生了什么：{reason}"),
    "progress.what_happened_missing": (
        "What happened: No reason was provided.",
        "发生了什么：没有提供原因。",
    ),
    "progress.what_next": ("What Orbi will do next: {action}", "Orbi 接下来会做什么：{action}"),
    "progress.engine_wait_pr": (
        "Orbi will wait for the required action; the open PR is {pr_url}.",
        "Orbi 会等待所需的操作；当前打开的 PR 是 {pr_url}。",
    ),
    "progress.engine_wait_human": (
        "Orbi will wait for a human to resolve this Issue.",
        "Orbi 会等待人工处理这个 Issue。",
    ),
    "progress.raw_error": (
        "<details><summary>Raw error</summary>\n{diagnosis}\n</details>",
        "<details><summary>原始错误</summary>\n{diagnosis}\n</details>",
    ),
    # The readable summary section of a task notification (Issue #1826):
    # the required action and the operator's optional project-status link.
    "summary.action": ("**Action:** {action}", "**需要您做的操作：**{action}"),
    "summary.project_status": (
        "**Project status:** [Open project status]({url})",
        "**项目状态：**[查看项目状态]({url})",
    ),
    "claim.scene_missing": (
        "Orbi failed: {error}; no trusted 'Orbi opened PR' scene comment "
        "exists on this Issue, so the opened-PR delivery cannot be resumed "
        "— this is an external precondition the AI cannot safely judge or "
        "fix, so it cannot be recovered automatically (the Issue stays "
        "ai-blocked until a human decides) — restore the trusted 'Orbi "
        "opened PR' scene comment, then {unblock_step}",
        "Orbi 失败：{error}；这个 Issue 上没有可信的 'Orbi opened PR' "
        "场景评论，因此无法继续已开启 PR 的交付——这是 AI 无法安全判断"
        "或修复的外部前提条件，不能自动恢复（Issue 会保持 ai-blocked，"
        "直到人工决定）——请恢复可信的 'Orbi opened PR' 场景评论，然后"
        "{unblock_step}",
    ),
    "claim.orphan_pr": (
        "Orbi orphan PR: the source Issue #{issue_number} is closed while this PR is still open, so it will never be merged automatically. Human decision: merge this PR to keep the work, or close it.\nrun_id={run_id}",
        "Orbi 孤儿 PR：源 Issue #{issue_number} 已关闭，而该 PR 仍然打开，因此不会自动合并。需要人工决定：合并该 PR 以保留工作，或关闭该 PR。\nrun_id={run_id}",
    ),
    "runner.external_pr_closed": (
        "Orbi: the external PR {pr_url} was closed without a merge; the triage Issue #{number} returns to the ready queue and the next claim delivers the fix internally (run_id={run_id})",
        "Orbi：外部 PR {pr_url} 未合并就被关闭；triage Issue #{number} 返回到就绪队列，下一次认领会改为内部交付该修复（run_id={run_id}）",
    ),
    "runner.external_pr_merged": (
        "Orbi merged the external PR {pr_url}; closing this triage Issue as delivered by the external contribution (run_id={run_id})",
        "Orbi 已合并外部 PR {pr_url}；作为外部贡献交付，关闭这个 triage Issue（run_id={run_id}）",
    ),
    "health.repeat_failure": (
        "Orbi health check: issue #{issue} failed {count} consecutive runs with the same failure fingerprint `{fingerprint}` (run_id={run_id}).\nThis looks like a repeating dead end, not normal review/fix rounds — escalating for attention.",
        "Orbi 健康巡检：Issue #{issue} 连续 {count} 次运行以相同的失败指纹 `{fingerprint}` 失败（run_id={run_id}）。\n这看起来是重复的死胡同，而不是正常的评审/修复轮次——已升级以引起注意。",
    ),
    "progress.recoverable_model_wait": ("model_wait recovered", "model_wait 已恢复"),
    "progress.recoverable_pi_failure": ("Pi failure recovered", "Pi 失败已恢复"),
    "milestone.plan_ready": ("plan ready", "计划已就绪"),
    "progress.recoverable_scene": (
        "{run_marker}\n{recovered_marker}\n{failure_marker}\n"
        "Orbi {recoverable_name}: {reason_code}; retrying on the next "
        "tick\n{summary}\n"
        "The Issue stays ai-in-progress and the next tick resumes the "
        "same run ({run_info}).\n\n"
        "<details><summary>{diagnosis}</summary>\n\n"
        "- reason_code: {reason_code}\n"
        "- action: {action_code}\n"
        "- retry_safe: {retry_safe}\n\n"
        "{detail}\n\n"
        "</details>",
        "{run_marker}\n{recovered_marker}\n{failure_marker}\n"
        "Orbi {recoverable_name}：{reason_code}；下一个 tick 自动重试\n{summary}\n"
        "Issue 保持 ai-in-progress，下一个 tick 会继续同一个运行（{run_info}）。\n\n"
        "<details><summary>{diagnosis}</summary>\n\n"
        "- reason_code：{reason_code}\n"
        "- action：{action_code}\n"
        "- retry_safe：{retry_safe}\n\n"
        "{detail}\n\n"
        "</details>",
    ),
    # Milestone confirmation tickets, stale-notice receipts and the
    # /command receipts (Issue #1704). Machine fields -- the
    # \u0060orbi-milestone-advance\u0060 fingerprint, command names, labels,
    # version strings, receipt markers and the raw failure reason -- are
    # never catalog entries.
    "milestone.confirm_release_heading": (
        "## Milestone complete, awaiting manual release confirmation",
        "## Milestone 已完成，等待人工确认发布",
    ),
    "milestone.confirm_release_closed": (
        "All Issues in the current milestone \u0060{old}\u0060 are closed, but no "
        "release ticket has been created yet.",
        "当前 milestone \u0060{old}\u0060 的所有 Issue 都已关闭，但还没有创建 "
        "release ticket。",
    ),
    "milestone.confirm_release_manual": (
        "This Issue does not create the release ticket automatically; it "
        "is opened only after you confirm.",
        "这个 Issue 不会自动创建 release ticket；只有在您确认之后才会创建。",
    ),
    "milestone.confirm_release_command": (
        "Comment \u0060/orbi milestone {old}\u0060 on this Issue to create the "
        "release ticket (rendered from \u0060.github/release-ticket-template.md\u0060 "
        "and carrying the \u0060{release_label}\u0060 label; each of the three "
        "steps is idempotent).",
        "在本 Issue 上评论 \u0060/orbi milestone {old}\u0060 来创建 release ticket"
        "（由 \u0060.github/release-ticket-template.md\u0060 渲染，并带有 "
        "\u0060{release_label}\u0060 标签；三个步骤都是幂等的）。",
    ),
    "milestone.confirm_write_permission": (
        "The commenter needs write permission on the repository.",
        "评论者需要拥有本仓库的写权限。",
    ),
    "milestone.confirm_advance_heading": (
        "## Milestone auto-advance awaiting manual confirmation",
        "## Milestone 自动推进等待人工确认",
    ),
    "milestone.confirm_advance_intro": (
        "The current milestone \u0060{old}\u0060 is complete; waiting for "
        "confirmation to advance to one of the candidate versions:",
        "当前 milestone \u0060{old}\u0060 已完成；等待确认推进到以下候选版本之一：",
    ),
    "milestone.confirm_candidate": (
        "- \u0060{title}\u0060: {open_issues} open issues",
        "- \u0060{title}\u0060：{open_issues} 个未关闭 Issue",
    ),
    "milestone.confirm_advance_command": (
        "Comment \u0060/orbi milestone <version>\u0060 on this Issue (exact "
        "match against a candidate title):",
        "在本 Issue 上评论 \u0060/orbi milestone <version>\u0060（需与某个候选标题完全一致）：",
    ),
    "milestone.confirm_advance_steps": (
        "the command creates the milestone, opens a release ticket "
        "from \u0060.github/release-ticket-template.md\u0060, and lands "
        "\u0060active_milestone\u0060; each of the three steps is idempotent.",
        "该命令会创建 Milestone、从 \u0060.github/release-ticket-template.md\u0060 "
        "打开 release ticket，并写入 \u0060active_milestone\u0060；三个步骤都是幂等的。",
    ),
    "milestone.confirm_advance_permission": (
        "The commenter needs write permission on the repository. "
        "You can also restore auto-advance and close this Issue.",
        "评论者需要拥有本仓库的写权限。您也可以恢复自动推进并关闭这个 Issue。",
    ),
    "milestone.stale_active_milestone": (
        "Settled: the configured active_milestone is \u0060{active}\u0060.",
        "已收敛：当前配置 active_milestone = \u0060{active}\u0060。",
    ),
    "milestone.stale_release_exists": (
        "Settled: the release ticket for Milestone \u0060{active}\u0060 already "
        "exists, so the release confirmation is no longer needed.",
        "已收敛：Milestone \u0060{active}\u0060 的 release ticket 已存在，"
        "不再等待发布确认。",
    ),
    "milestone.stale_release_wait_over": (
        "Settled: Milestone \u0060{active}\u0060 is no longer waiting for "
        "release confirmation.",
        "已收敛：Milestone \u0060{active}\u0060 不再等待发布确认。",
    ),
    "command.argument_label.argument": ("argument", "参数"),
    "command.argument_label.version": ("version", "版本"),
    "command.not_applied": (
        "**\u0060{command}\u0060 command not applied**",
        "**\u0060{command}\u0060 命令未执行**",
    ),
    "command.failed": (
        "**\u0060{command}\u0060 command failed**",
        "**\u0060{command}\u0060 命令执行失败**",
    ),
    "command.reason": ("- reason: {reason}", "- 原因：{reason}"),
    "command.command_line": (
        "- command line: \u0060{command}\u0060", "- 命令行：\u0060{command}\u0060",
    ),
    "command.argument": (
        "- {label}: \u0060{argument}\u0060", "- {label}：\u0060{argument}\u0060",
    ),
    "command.failed_step": (
        "- failed step: \u0060{step}\u0060", "- 失败步骤：\u0060{step}\u0060",
    ),
    "command.comment": ("- command comment: {ref}", "- 命令评论：{ref}"),
    "command.reason_no_permission": (
        "the command author has no {permission} permission on this "
        "repository (repository permission={observed!r})",
        "命令作者在本仓库没有 {permission} 权限"
        "（仓库权限={observed!r}）",
    ),
    "command.reason_not_trusted": (
        "the answer's author is neither a repository writer nor this "
        "runner's own account, so `{command}` is not carried out",
        "回答的作者既不是本仓库的写入者，也不是本 Runner 自己的账号，因此不会执行 `{command}`",
    ),
    "command.reason_malformed": (
        "the command line is malformed: write exactly one "
        "{label} on its own line, \u0060{usage}\u0060",
        "命令行格式不正确：请单独一行只写一个{label}，例如 \u0060{usage}\u0060",
    ),
    "command.reason_not_candidate": (
        "\u0060{version}\u0060 is not an open milestone above the current "
        "one; candidates: {candidates}",
        "\u0060{version}\u0060 不是当前版本之上的开放 Milestone；"
        "候选版本：{candidates}",
    ),

    # The Epic reconciliation audit comment (Issue #1705): the sentence a
    # provably complete Epic receives before it is closed. The child
    # fragments ("PR #N merged", "Issue #N closed") are shared evidence and
    # stay verbatim in both languages; only the sentence around them moves.
    "epic.reconciliation_version": (" for {version}", "（{version}）"),
    "epic.reconciliation": (
        "Epic reconciliation{prefix}: complete; children: {children}; "
        "no open native blockers/dependencies.",
        "Epic 对账{prefix}：已完成；子项：{children}；没有未关闭的原生阻塞/依赖。",
    ),

    # Release-task status comments.
    "release.started": ("**Orbi release started**: {run_info}", "**Orbi release 已开始**：{run_info}"),
    "release.gates_passed": ("**Orbi release gates passed**: {evidence}", "**Orbi release 门禁已通过**：{evidence}"),
    "release.scope_verified": ("**Orbi release scope verified**: {evidence}", "**Orbi release 发布范围已验证**：{evidence}"),
    "release.tests_passed": ("**Orbi release tests passed**: {evidence}", "**Orbi release 测试已通过**：{evidence}"),
    "release.released": ("**Orbi released**: {release_url}", "**Orbi 已发布**：{release_url}"),
    "release.released_headline": ("Orbi released: {release_url}", "Orbi 已发布：{release_url}"),
    "release.published_url_unavailable": ("Release published; URL unavailable (tag: {tag})", "版本已发布；链接不可用（tag：{tag}）"),
    "release.failed_headline": ("Orbi release failed (ai-blocked)", "Orbi release 失败（ai-blocked）"),
    "release.section_scope": ("## Scope (verified item by item)", "## 发布范围（逐项验证）"),
    "release.section_gates": ("## Pre-release gates", "## 发布前门禁"),
    "release.section_tests": ("## Tests", "## 测试"),
    "release.section_milestone": ("## Milestone", "## Milestone"),
    "release.yielded": ("Orbi release yielded: a concurrent release instance already pushed the same version commit\ntag: {tag}\nbase_branch: {base_branch}\nremote_commit: {remote_commit}\nrun_id={run_id}", "Orbi release 已让出：另一个并发 release 实例已经推送了同一个版本提交\ntag: {tag}\nbase_branch: {base_branch}\nremote_commit: {remote_commit}\nrun_id={run_id}"),
    "release.waiting": ("Orbi release waiting for deliveries", "Orbi release 正在等待其他交付完成"),
    # The live phase at that wait (Issue #2270): one complete sentence -- the gate passes the numbers, never prose.
    "release.delivery_wait_phase": ("waiting deliveries: {issues}; waited {waited}s / {limit}s", "等待其他交付完成：{issues}；已等待 {waited}s / {limit}s"),

    # Runner-owned scene/status comments outside the progress comment.
    "runner.external_pr_routed": ("Orbi: the `ai-pr-opened` state of this triage Issue comes from external contribution PR #{pr_number} (state: {state}), not from a runner scene; routing it through the external takeover review on the next claim instead of blocking it.", "Orbi：这个 triage Issue 的 `ai-pr-opened` 状态来自外部贡献 PR #{pr_number}（state: {state}），而不是 runner 场景；下次认领时会走外部接管评审，而不是把它阻塞掉。"),
    "runner.ticket_only_delivered": (
        "Orbi ticket-only delivery (run_id={run_id}):",
        "Orbi 仅工单交付（run_id={run_id}）：",
    ),
    "runner.ticket_only_milestone": (
        "ticket-only delivered: {run_info}",
        "仅工单交付完成：{run_info}",
    ),
    "runner.ticket_only_outcome": (
        "**Orbi ticket-only delivered**",
        "**Orbi 仅工单交付完成**",
    ),
    "runner.ticket_only_failed": (
        "Orbi ticket-only failed: {detail} ({run_info})\n"
        "run_id={run_id}\n"
        "No Git branch, commit, or PR was created.",
        "Orbi 仅工单交付失败：{detail}（{run_info}）\n"
        "run_id={run_id}\n"
        "没有创建 Git 分支、提交或 PR。",
    ),
    "runner.ticket_only_blocked_milestone": (
        "ticket-only blocked: {detail} ({run_info})",
        "仅工单交付已阻塞：{detail}（{run_info}）",
    ),
    "runner.ops_milestone": (
        "ops delivered: {run_info}", "ops 交付完成：{run_info}",
    ),
    "runner.ops_outcome": (
        "**Orbi ops delivered**", "**Orbi ops 交付完成**",
    ),
    "runner.delivery_stopped_reason": (
        "The delivery stopped before it could be completed: {detail}",
        "交付在完成之前停止了：{detail}",
    ),
    "runner.pr_attribution": (
        "Built by [Orbi]({link}) from Issue #{issue}",
        "由 [Orbi]({link}) 构建，基于 Issue #{issue}",
    ),
    "runner.pr_closed_milestone": ("blocked: PR {pr_url} was closed without a merge; the delivery is terminally failed", "已阻塞：PR {pr_url} 未合并就被关闭；本次交付最终失败"),
    # The standalone terminal failure comment of a closed PR (the
    # milestone above and the progress scene carry the same fact).
    "runner.pr_closed_comment": ("Orbi failed: PR {pr_url} was closed without a merge; the delivery is terminally failed", "Orbi 失败：PR {pr_url} 未合并就被关闭；本次交付最终失败"),
    "runner.pr_closed_reason": ("PR {pr_url} was closed without a merge; the delivery is terminally failed", "PR {pr_url} 未合并就被关闭；本次交付最终失败"),
    "runner.pr_closed_next_step": ("investigate why the PR was closed and re-open the delivery or start a fresh run on the Issue", "请查明该 PR 被关闭的原因，然后重新开启交付或在 Issue 上开始一次新的运行"),

    # The run's started-Pi / opened-PR headlines (the run scenes).
    "delivery.started_headline": ("Orbi started Pi:", "Orbi 已启动 Pi："),
    "delivery.opened_pr_headline": ("Orbi opened PR:", "Orbi 已开启 PR："),
    "delivery.merged_headline": ("Orbi merged PR: {pr_url}", "Orbi 已合并 PR：{pr_url}"),
    "delivery.review_row": ("- review: {review}", "- 评审：{review}"),
    "delivery.review_rounds": (" ({rounds} review rounds)", "（{rounds} 个评审轮次）"),
    "delivery.merged_into": ("- merged into: {base_branch}", "- 合并目标：{base_branch}"),

    # The delivery sentences moved out of their call sites (Issue #1702):
    # the resume-verification blocked report, the progress outcome line
    # and the consecutive-failure escalation. Raw values stay raw --
    # exception detail, reason/action codes, run ids, PR URLs, branch
    # names -- and the preserved note names the worktree with the
    # existing `failure.scene.local_worktree` label, never a local path.
    "delivery.resume_missing_fixes_action": (
        "Update PR {pr_url} to include `Fixes #{number}` so GitHub closes "
        "the source Issue when it merges; for staged work, split the "
        "remaining phases into child Issues with one PR per Issue.",
        "请更新 PR {pr_url}，加入 `Fixes #{number}`，让 GitHub 在该 PR 合并时"
        "自动关闭源 Issue；对于分阶段的工作，请把剩余阶段拆成子 Issue，每个 "
        "Issue 对应一个 PR。",
    ),
    "delivery.resume_review_pr_action": (
        "Review the preserved PR and decide how to repair or replace its "
        "delivery state.",
        "请查看保留下来的 PR，并决定如何修复或替换它的交付状态。",
    ),
    "delivery.resume_verify_reason": (
        "The resume verification of PR {pr_url} failed: {detail}",
        "PR {pr_url} 的恢复校验失败：{detail}",
    ),
    "delivery.preserved_suffix": (
        "the PR, branch {branch} and {worktree} are preserved",
        "PR、分支 {branch} 和{worktree}均已保留",
    ),
    "delivery.outcome_issue_closed": (
        "**Orbi stopped: Issue closed during delivery**",
        "**Orbi 已停止：Issue 在交付过程中被关闭**",
    ),
    # The implement-phase finish: the PR was OPENED, not merged, so this
    # is its own key (`review.delivered_outcome` is the merge outcome).
    # It names the wait that follows (checks and the review session),
    # never a wait duration: the tick interval is each deployment's own
    # setting (Issue #1733).
    "delivery.outcome_pr_opened": (
        "**Orbi opened the PR: waiting for checks and review**",
        "**Orbi 已打开 PR：等待检查与评审**",
    ),
    "delivery.recoverable_outcome": (
        "**Orbi {recoverable_name}**\n\n"
        "- reason_code: `{reason_code}`\n"
        "- action: `{action_code}`\n"
        "next step: nothing — the Issue stays ai-in-progress and the next "
        "tick resumes the same run (same run id, branch, worktree)",
        "**Orbi {recoverable_name}**\n\n"
        "- reason_code：`{reason_code}`\n"
        "- action：`{action_code}`\n"
        "下一步：无需操作 —— Issue 保持 ai-in-progress，下一个 tick 会继续"
        "同一个运行（同一个 run id、分支、工作树）",
    ),
    "delivery.failure_streak_escalation": (
        "; the same failure has now occurred {count} consecutive times "
        "for run_id={run_id} (fingerprint {fingerprint}) with unchanged "
        "preconditions — a dead loop, not a transient error",
        "；同一个失败现已连续发生 {count} 次（run_id={run_id}，指纹 "
        "{fingerprint}），前提条件未变化 —— 这是死循环，不是暂时性错误",
    ),
    "delivery.steering_limit_notice": (
        "The steering limit was reached, so this correction was not "
        "applied.",
        "已达到修正次数上限，因此这条修正未被执行。",
    ),
    "review.summary_human_action": ("maintainer-actionable merge retry", "需要维护者处理的合并重试"),
    "review.summary_pass_recorded": ("pass recorded on {head}; merged after CI", "在 {head} 上记录通过；CI 之后合并"),
    "review.summary_pass_clean": ("pass, no findings", "通过，没有发现问题"),
    "review.summary_pass_fixed": ("pass, {findings} findings fixed in-session", "通过，会话内修复了 {findings} 项发现"),

    # Clarify gate (thin tickets).
    "clarify.heading": (
        "**Orbi: this ticket is not ready to deliver.**",
        "**Orbi：这张工单还不能交付。**",
    ),
    "clarify.intro": (
        "The pre-flight check says the Issue does not state pieces a "
        "delivery needs:",
        "预检发现这个 Issue 没有写清交付所需的要素：",
    ),
    "clarify.repair": (
        "Edit the Issue body into this shape, then add the "
        "`{ready_label}` label again:",
        "请按下面的形状补充 Issue 正文，然后重新加上 `{ready_label}` 标签：",
    ),
    "clarify.repair_outcome": (
        "Outcome: what a user does, and what they should see differently.",
        "结果：用户要做什么，以及应该看到什么变化。",
    ),
    "clarify.repair_acceptance": (
        "Acceptance: how a finished delivery is told apart from an "
        "unfinished one.",
        "验收：如何判断交付已完成、而不是半成品。",
    ),
    "clarify.followup": (
        "Orbi re-checks the ticket when it claims it and starts the "
        "delivery once the pieces are there. Until then the ticket "
        "carries `{needs_detail_label}` and waits for you.",
        "Orbi 在认领这张工单时会重新检查，要素补齐后立即开始交付。"
        "在那之前工单保持 `{needs_detail_label}`，等待您补充信息。",
    ),
    "clarify.missing.observable_result": (
        "No observable result: the ticket never says what a user sees or "
        "does differently once the change ships.",
        "缺少可观察结果：工单没有说明改动上线后用户会看到或做到什么不同的事。",
    ),
    "clarify.missing.acceptance_condition": (
        "No acceptance condition: there is no concrete way to tell a "
        "finished delivery from an unfinished one.",
        "缺少验收条件：没有具体办法判断交付是否已完成。",
    ),
    "clarify.missing.single_outcome": (
        "More than one outcome: the ticket asks for several unrelated "
        "things instead of one fix or one change.",
        "包含多个结果：工单要求的是若干互不相关的事情，而不是一个修复或一个改动。",
    ),
    # The stop question (Issue #2220): what the person reads beside the
    # hidden 'orbi:question:v1' block, and what the engine says when it
    # answers one itself.
    "question.visible_title": (
        "**Orbi needs one decision:** {question}",
        "**Orbi 需要一个决定：**{question}",
    ),
    "question.option_line": ("- **{label}** — {description}",
                             "- **{label}** —— {description}"),
    "question.details_summary": ("Evidence and acceptance criteria", "证据与验收标准"),
    "question.folded_criterion": ("- **{label}**: {criterion}", "- **{label}**：{criterion}"),
    "question.recommended": (" *(Recommended: {reason})*",
                             "（推荐：{reason}）"),
    "question.confirm_yes": ("- **Yes** — {criterion}", "- **是** —— {criterion}"),
    "question.confirm_no": ("- **No** — decline, and it stays with you",
                            "- **否** —— 拒绝，留给您处理"),
    "question.answer_hint": ("Not right? Reply with another option.",
                             "不合适？回复另一个选项即可。"),
    "question.auto_resume": (
        "Orbi chose **{label}** on its own: {reason}\n\n"
        "Its acceptance criterion is now part of this Issue, so the next "
        "session reads the amended ticket. Not right? Reply with another "
        "option.",
        "Orbi 自行选择了 **{label}**：{reason}\n\n"
        "该选项的验收标准已写入本 Issue，下一个 session 会读到修改后的工单。"
        "不合适？回复另一个选项即可。",
    ),
    "question.telegram": (
        "Orbi decided: {decision}\nWhy: {reason}\n{url}",
        "Orbi 已决定：{decision}\n原因：{reason}\n{url}",
    ),
    "question.external_summary": (
        "This contribution passed review, but the engine never merges work "
        "from outside contributors: a maintainer decides whether to accept "
        "it and which version it ships in.",
        "这份贡献已通过评审，但引擎不会合并外部贡献者的代码：是否接受它、"
        "以及它随哪个版本发布，由维护者决定。",
    ),
    "question.external_text": (
        "What should happen to this contribution?",
        "这份贡献应该怎么处理？",
    ),
    "question.external_link_label": (
        "Review and merge it on GitHub",
        "在 GitHub 上审阅并合并",
    ),
    "question.external_link_description": (
        "The review conclusion is on the PR: a maintainer reviews and merges "
        "it there, and GitHub closes this Issue when it lands.",
        "评审结论就在 PR 上：维护者在 GitHub 上审阅并合并，合并后 GitHub "
        "会自动关闭本 Issue。",
    ),
    "question.external_close_pr_label": (
        "Don't accept it, let Orbi build it",
        "不接受这份 PR，让 Orbi 自己实现",
    ),
    "question.external_close_pr_description": (
        "Close the external PR; the existing path re-queues this triage Issue "
        "and Orbi builds the change itself.",
        "关闭这个外部 PR；现有流程会把这张 triage 工单重新排队，由 Orbi 自行实现该改动。",
    ),
    "question.external_close_all_label": ("Drop this work", "放弃这项改动"),
    "question.external_close_all_description": (
        "Close this Issue and its Orbi PR, and delete the Orbi branch.",
        "关闭本 Issue 及其 Orbi PR，并删除 Orbi 分支。",
    ),
    # The answer to a stop question at every stage (Issue #2221): what the
    # engine carries out, what it refuses to carry out, and the one receipt.
    "answer.reason_no_stage": (
        "no stop question is open at this stage (`{stage}`); an answer is "
        "read while the ticket is ai-blocked, ai-pr-opened, ai-fix-needed "
        "or ai-in-progress",
        "当前阶段（`{stage}`）没有待回答的停止问题；只有在工单处于 "
        "ai-blocked、ai-pr-opened、ai-fix-needed 或 ai-in-progress 时才读取回答",
    ),
    "answer.reason_no_question": (
        "this ticket carries no stop question to answer",
        "这张工单没有可回答的停止问题",
    ),
    "answer.reason_unreadable_question": (
        "the ticket's stop question is unreadable: {detail}",
        "工单上的停止问题无法解析：{detail}",
    ),
    "answer.reason_unreadable": (
        "the answer record is unreadable: {detail}",
        "回答记录无法解析：{detail}",
    ),
    "answer.reason_two_records": (
        "an answer comment carries exactly ONE answer record; this one "
        "carried more, so nothing was carried out",
        "一条回答评论只携带一个回答记录；这条携带了多个，因此未执行任何操作",
    ),
    "answer.reason_stale": (
        "the answer is older than this ticket's newest stop question, so "
        "it is not carried out",
        "该回答早于本工单最新的停止问题，因此不会执行",
    ),
    "answer.reason_other_question": (
        "the answer is for question `{answered}`, but this ticket asks "
        "`{asked}`",
        "该回答对应问题 `{answered}`，而本工单当前的问题是 `{asked}`",
    ),
    "answer.reason_no_option": (
        "no option of question `{question}` has the value `{value}`, so "
        "nothing was carried out",
        "问题 `{question}` 没有任何选项的值是 `{value}`，因此未执行任何操作",
    ),
    "answer.reason_confirm_value": (
        "a confirm question is answered with `true` (yes) or `false` "
        "(no), not `{value}`",
        "确认型问题的回答是 `true`（是）或 `false`（否），不是 `{value}`",
    ),
    "answer.reason_no": (
        "the answer is no, so the engine carries out nothing; the decision "
        "stays with the person",
        "回答为否，引擎不执行任何操作；该决定仍留给人工处理",
    ),
    "answer.reason_no_text": (
        "declining needs the person's own words: put them in `reason` "
        "(or as a text `value`)",
        "拒绝需要写明您的具体意见：请写在 `reason` 中（或作为文本 `value`）",
    ),
    "answer.reason_link": (
        "the option `{label}` is a person's own action on GitHub ({url}); "
        "the engine carries out nothing",
        "选项 `{label}` 需要人工在 GitHub 上操作（{url}）；引擎不执行任何操作",
    ),
    "answer.reason_cancel_stage": (
        "`cancel` closes the Issue and its pull request, so it is carried "
        "out only while the ticket is ai-blocked (it is `{stage}` now)",
        "`cancel` 会关闭 Issue 及其 PR，因此只在工单处于 ai-blocked 时执行"
        "（当前是 `{stage}`）",
    ),
    "answer.reason_close_stage": (
        "a close is carried out only while the ticket is ai-blocked (it is "
        "`{stage}` now)",
        "关闭操作只在工单处于 ai-blocked 时执行（当前是 `{stage}`）",
    ),
    "answer.reason_no_pr": (
        "the question names no pull request and this Issue has no open "
        "delivery pull request",
        "该问题没有指明 PR，本 Issue 也没有打开的交付 PR",
    ),
    "answer.effect_amended": (
        "appended this acceptance criterion to the Issue body: `{text}`",
        "已把这条验收标准写入 Issue 正文：`{text}`",
    ),
    "answer.effect_requeued": (
        "the ticket is queued for delivery again (`{label}`)",
        "工单已重新排队等待交付（`{label}`）",
    ),
    "answer.effect_closed_pr": (
        "closed the pull request {url}; this Issue is queued for the "
        "internal delivery (`{label}`)",
        "已关闭 PR {url}；本 Issue 已重新排队，由 Orbi 自行实现（`{label}`）",
    ),
    "answer.effect_closed_all": (
        "closed this Issue and its pull request ({url})",
        "已关闭本 Issue 及其 PR（{url}）",
    ),
    "answer.superseded_merge": (
        "a trusted answer to question `{question}` (value `{value}`) was "
        "posted after the clean review and the engine has not carried it "
        "out yet; the pull request is not merged and the next review round "
        "reads the amended ticket",
        "问题 `{question}` 的受信回答（值 `{value}`）在干净评审之后发布，"
        "引擎尚未执行；该 PR 不会被合并，下一轮评审会读取修改后的工单",
    ),
    "answer.fix_round": (
        "This pull request (#{pr_number}) was not merged: {reason}",
        "该 PR（#{pr_number}）未被合并：{reason}",
    ),
    # The ONE community-help line a "something went wrong, a person must
    # act" message ends with (Issue #1684). It is a constant, never a
    # config key, and never a message that does not ask a person to step
    # in.
    "help.community": (
        "Need help? Join the Orbi community: "
        "https://t.me/+kJRTTpFGBRU0M2Y9",
        "需要帮助？加入 Orbi 用户群：https://t.me/+kJRTTpFGBRU0M2Y9",
    ),
    # The same community link as ONE line for a phone alert (Issue #2289).
    "help.community_short": ("Help: https://t.me/+kJRTTpFGBRU0M2Y9",
                             "帮助：https://t.me/+kJRTTpFGBRU0M2Y9"),
}

# The display vocabulary (Issue #1729), the base-branch-red messages
# (Issue #1825), the missing-permission scene (#1918), the closed-Issue
# stop notice (#2475) and the red-check question (#2613): one reading point.
MESSAGES.update(EXTRA_MESSAGES | CI_QUESTION_MESSAGES)
MESSAGES.update(FAILURE_MESSAGES)
MESSAGES.update(CLOSED_ISSUE_MESSAGES)


UNBLOCK_STEP_FIELD = "unblock_step"


def text(language: str, key: str, **fields: object) -> str:
    """Render one catalog message in one language.

    The language is the run's bound value; anything but `zh` renders the
    English entry, so a hand-built (test) config that never bound the
    field keeps the exact pre-#1660 output.

    A template naming `{unblock_step}` receives the ONE shared resume step
    (Issue #1724): the caller never restates it, so a blocked message
    cannot carry a copy that drifts out of date.
    """
    english, chinese = MESSAGES[key]
    template = chinese if language == LANGUAGE_ZH else english
    if UNBLOCK_STEP_FIELD in template:
        fields[UNBLOCK_STEP_FIELD] = text(
            language, "blocked.unblock_step",
        )
    return template.format(**fields) if fields else template


def term(language: str, key: str, default: str) -> str:
    """One catalogue term, or `default` when the key has no entry.

    Used for display vocabulary whose raw value must survive when the
    catalogue does not know it (an external tool name, a future phase):
    the caller keeps the raw value instead of inventing a translation.
    """
    if key not in MESSAGES:
        return default
    return text(language, key)


# --- the model-session boundary -------------------------------------------
#
# The instruction is appended to the rendered system prompt AT THE SESSION
# BOUNDARY (never inside a shipped template), so a custom prompt template
# receives exactly the same effective instruction. It applies only to the
# comment-facing natural-language fields the session produces (questions,
# summary, consequence, note, fix): code, paths, commands, URLs, error codes,
# JSON keys, enum values, labels and test names stay verbatim.
_INSTRUCTION_EN = (
    "## Message language\n\n"
    "Some natural-language fields this session produces (questions, "
    "summary, consequences, notes, fix explanations) are published directly "
    "into GitHub comments by Orbi. Write those fields in English -- nothing "
    "else changes. Keep code, paths, commands, URLs, error codes, raw logs, "
    "JSON keys, enum values such as verdict/severity/action/kind, labels "
    "and test names exactly as they are; never translate them."
)
_INSTRUCTION_ZH = (
    "## 消息语言\n\n"
    "本次会话产生的一部分自然语言字段（提问、总结、选项后果 consequence、说明、修复解释）会被 Orbi "
    "直接发布到 GitHub 评论。请用简体中文撰写这些字段，其余一切不变。代码、"
    "路径、命令、URL、错误码、原始日志、JSON 键、verdict/severity/action/kind "
    "等枚举值、标签和测试名称保持原样，不要翻译。"
)


def model_instruction(language: str) -> str:
    """The session-boundary language instruction for one language."""
    body = _INSTRUCTION_ZH if language == LANGUAGE_ZH else _INSTRUCTION_EN
    return "\n\n" + body


def with_model_instruction(system_prompt: str, language: str) -> str:
    """Append the boundary instruction to one rendered system prompt."""
    return system_prompt + model_instruction(language)
