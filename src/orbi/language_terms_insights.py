"""The delivery-insights report and proposal wording (Issue #2608).

One catalog entry per human sentence of the weekly report Epic and of a
filed proposal's first line, in the two message languages. The keys,
the markers (`insights-report-<week>`, `insights-proposal-<week>-<hash>`),
the counts row, GitHub's own `OPEN`/`CLOSED` states and every link are
machine text and stay verbatim; only the prose around them moves.

Split out of `language_terms.py` so the catalog owner stays under the
size ratchet's cap, the same way the criteria and epic maps are.
"""
from __future__ import annotations

INSIGHTS_MESSAGES: dict[str, tuple[str, str]] = {
    "insights.report_title": (
        "**Orbi insights report {week}**",
        "**Orbi 洞察报告 {week}**",
    ),
    "insights.report_intro": (
        "One proposal Issue per cause that reworked at least 2 different "
        "deliveries in the last 4 weeks. To hand a proposal over, add its "
        "dispatch label; when this repository uses an active Milestone, set "
        "it on the proposal too.",
        "最近 4 周内在至少 2 个不同交付上重复出现的原因，各提一个提案 Issue。"
        "要接手一个提案，请给它加上派发标签；如果本仓库使用活跃 Milestone，"
        "请同时把 Milestone 设到该提案上。",
    ),
    "insights.report_counts": (
        "Counts (last 4 weeks): {counts}",
        "统计（最近 4 周）：{counts}",
    ),
    "insights.report_proposals": ("## Proposals", "## 提案"),
    "insights.report_proposal": ("- #{number} {title}", "- #{number} {title}"),
    "insights.report_placeholder": ("- none", "- 无"),
    "insights.report_causes": ("## Causes", "## 原因"),
    "insights.report_cause": ("- {why}", "- {why}"),
    "insights.report_evidence": (
        "  - delivery {delivery} → change {change}: {reason}",
        "  - 交付 {delivery} → 变更 {change}：{reason}",
    ),
    "insights.report_not_filed": (
        "  - no proposal: {reason}",
        "  - 未提出提案：{reason}",
    ),
    "insights.report_covered": (
        "- {why} — covered by #{proposal}",
        "- {why} — 已由 #{proposal} 覆盖",
    ),
    "insights.report_single": (
        "## Single occurrences (no proposal)",
        "## 单次出现（不提议案）",
    ),
    "insights.report_single_item": (
        "- delivery {delivery} → change {change}: {reason}",
        "- 交付 {delivery} → 变更 {change}：{reason}",
    ),
    "insights.report_last_week": (
        "## Last week's proposals",
        "## 上周的提案",
    ),
    "insights.report_last_week_item": (
        "- #{number} {title}: {state}",
        "- #{number} {title}：{state}",
    ),
    "insights.proposal_handover": (
        "> From [Orbi delivery review #{report}]({url}). Add `{label}` "
        "(this repository's dispatch label) to hand it to Orbi; close it if "
        "you don't need it.",
        "> 来自 [Orbi 交付复盘 #{report}]({url})。加上 `{label}`"
        "（这个仓库的开工标签）就交给 Orbi；不需要就关掉这张票。",
    ),
    "insights.proposal_handover_milestone": (
        "> From [Orbi delivery review #{report}]({url}). Add `{label}` "
        "(this repository's dispatch label) and set milestone "
        "`{milestone}` to hand it to Orbi; close it if you don't need it.",
        "> 来自 [Orbi 交付复盘 #{report}]({url})。加上 `{label}`"
        "（这个仓库的开工标签）并把 Milestone 设成 `{milestone}`，"
        "就交给 Orbi；不需要就关掉这张票。",
    ),
}
