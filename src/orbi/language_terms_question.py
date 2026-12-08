"""Stop-question messages for a failed CI check (Issue #2613).

The merge gate reads check status only, so a stop blocked by a red check
offers person actions on GitHub instead of an acceptance criterion. This
module keeps those messages out of the `language.py` and `language_terms.py`
size-ratchet ceilings; `language.MESSAGES` merges it at the one reading point.
"""
CI_QUESTION_MESSAGES: dict[str, tuple[str, str]] = {
    "question.ci_setting_label": (
        "Change the repository setting",
        "更改仓库设置",
    ),
    "question.ci_setting_description": (
        "Change the setting this check needs (for example enable Dependency "
        "graph) in the repository, then re-queue this Issue so Orbi re-runs "
        "the check.",
        "在仓库中更改该检查需要的设置（例如启用 Dependency graph），然后重新排队"
        "本 Issue，让 Orbi 重新运行该检查。",
    ),
    "question.ci_workflow_label": (
        "Remove or disable the failing workflow",
        "移除或禁用失败的 workflow",
    ),
    "question.ci_workflow_description": (
        "Remove or disable the workflow that runs this check in the "
        "repository, then re-queue this Issue so Orbi re-runs the check.",
        "在仓库中移除或禁用运行该检查的 workflow，然后重新排队本 Issue，"
        "让 Orbi 重新运行该检查。",
    ),
}
