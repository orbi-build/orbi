"""The delivery-insights report and proposal wording (Issue #2608).

One catalog entry per human sentence of the weekly report Epic and of a
filed proposal's first line, in the two message languages. The keys,
the markers (`insights-report-<week>`, `insights-proposal-<week>-<hash>`),
GitHub's own `OPEN`/`CLOSED` states and every link are machine text and
stay verbatim; only the prose around them moves.

The report reads like the approved design (Issue #2619): its title names
the ISO week's Monday and Sunday as dates, its first paragraph says what
was looked at and what to do with the proposal Issues, its categories are
words instead of the judge's raw keys, and nothing internal -- the week
key, a category key, an internal term for the dispatch label -- reaches
the reader.

Split out of `language_terms.py` so the catalog owner stays under the
size ratchet's cap, the same way the criteria and epic maps are.
"""
from __future__ import annotations

INSIGHTS_MESSAGES: dict[str, tuple[str, str]] = {
    "insights.report_title": (
        "Orbi delivery review: {start} – {end}",
        "Orbi 交付复盘：{start} 至 {end}",
    ),
    "insights.report_intro": (
        "In the last 4 weeks Orbi looked at {deliveries} deliveries, and "
        "{reworked} of them were changed again afterwards. Causes that "
        "recurred and already have a proposal: {causes}, each linked from "
        "its section below. To hand one over, add the `{label}` label to "
        "that proposal; close it if you do not need it. This Issue closes "
        "itself once every proposal under it is done or closed.",
        "最近 4 周里，Orbi 看了 {deliveries} 个交付，其中 {reworked} 个在之后"
        "又被改动。反复出现且已有提案的原因：{causes} 个，下方每条原因都链到"
        "它的提案。要接手一个提案，就给它加上 `{label}` 标签；不需要的可以直接"
        "关闭。本 Issue 下的提案都完成或关闭后，本 Issue 会自行关闭。",
    ),
    "insights.report_table_header": (
        "| Cause category | Count |", "| 原因类别 | 次数 |",
    ),
    "insights.report_table_row": (
        "| {category} | {count} |", "| {category} | {count} |",
    ),
    # The four cause words are the ones the Orbi Cloud insights card and the
    # weekly insights email use (orbi-cloud#4225, #4229), so the report a
    # reader reaches from the card names its causes with the same words.
    "insights.category_spec_gap": (
        "The requirement was not clear enough", "需求没写清",
    ),
    "insights.category_delivery_defect": (
        "Orbi did not do it right", "Orbi 没做对",
    ),
    "insights.category_requirement_change": (
        "Normal adjustment (the requirement changed, or the code was "
        "tidied up along the way)",
        "正常调整（需求变了或顺手重构）",
    ),
    "insights.category_unclear": (
        "The cause is unclear", "看不出原因",
    ),
    "insights.report_causes": (
        "## Recurring causes", "## 反复出现的原因",
    ),
    "insights.report_cause_heading": (
        "### {index}. {why} ({count}×) → #{proposal}",
        "### {index}. {why}（{count} 次）→ #{proposal}",
    ),
    "insights.report_cause_heading_unfiled": (
        "### {index}. {why} ({count}×)",
        "### {index}. {why}（{count} 次）",
    ),
    "insights.report_evidence": (
        "- delivery {delivery} → reworking change {change}: {reason}",
        "- 交付 {delivery} → 变更 {change}：{reason}",
    ),
    "insights.report_not_filed": (
        "- no proposal: {reason}",
        "- 未提出提案：{reason}",
    ),
    "insights.reason_weekly_limit": (
        "the weekly proposal limit is reached",
        "本周提案数已达上限",
    ),
    "insights.reason_check_not_passed": (
        "the drafted proposal did not pass its check",
        "拟好的提案未通过检查",
    ),
    "insights.reason_session": (
        "the drafting session produced no usable proposal",
        "起草会话没有产出可用的提案",
    ),
    "insights.report_single": (
        "## Single occurrences", "## 只出现一次的",
    ),
    "insights.report_single_summary": (
        "Expand to see them ({count})", "共 {count} 处，展开查看",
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
    "insights.report_placeholder": ("- none", "- 无"),
    # The AGENTS.md section an insights proposal writes its rule into
    # (Issue #2621): the repository's own heading, in its message language.
    "insights.section_writing_requirements": (
        "Writing requirements", "写需求",
    ),
    "insights.section_delivery_rules": (
        "Delivery rules", "交付规则",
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
