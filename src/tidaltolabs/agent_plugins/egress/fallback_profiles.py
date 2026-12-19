"""默认中文回退画像预设（承接自 `agent_core.output_guard`，供业务宿主按需复用）。"""

from __future__ import annotations

from tidaltolabs.agent_core.output_guard import ModeFallbackProfile

DEFAULT_BUSINESS_FALLBACK_PROFILE = ModeFallbackProfile(
    mode="business",
    completed_label="数据核验",
    partial_data_template=(
        "针对「{question}」，已为您查得 **{done_desc}** 的真实统计数据并生成结果视图（部分延伸维度暂未继续展开）。"
    ),
    checked_scope_template=(
        "针对「{question}」，已核对 **{scope_desc}** 的统计口径与可用周期，当前筛选条件下暂未取到匹配的完整明细。"
    ),
    empty_abort_template="针对「{question}」，本轮查询在汇总输出前提前中断，暂未取得完整的统计结果。",
    reason_section_title="口径与范围说明",
    next_step_suggestion=(
        "您可以基于当前结果继续追问（如要求对比、补充图表或导出明细），"
        "或明确具体的统计时段（如最新完整月份、近 7 天 / 近 30 天）与筛选对象后重新查询。"
    ),
    forbid_raw_identifiers=True,
)

DEFAULT_TECHNICAL_FALLBACK_PROFILE = ModeFallbackProfile(
    mode="technical",
    completed_label="只读巡检",
    partial_data_template=(
        "针对「{question}」，本轮已完成 **{done_desc}** 等取证步骤并整理了当前已获取的监控/审计结果视图，"
        "完整文字综合结论生成中途被中断。"
    ),
    checked_scope_template="针对「{question}」，已核查 **{scope_desc}** 等诊断作用域，暂未拉取到完整异常明细。",
    empty_abort_template=(
        "针对「{question}」，本轮未获取到可用的只读诊断数据（取证步骤在调用工具前提前中断或上游数据源暂未返回结果）。"
    ),
    reason_section_title="受阻环节说明",
    next_step_suggestion=(
        "您可以尝试缩小检索时间范围（例如改为「近 24 小时」或「近 7 天」）、"
        "指定具体的组件 / 任务 / 接口路径，或点击重新生成再次发起取证。"
    ),
    forbid_raw_identifiers=False,
)

DEFAULT_ZH_FALLBACK_PROFILES: dict[str, ModeFallbackProfile] = {
    "business": DEFAULT_BUSINESS_FALLBACK_PROFILE,
    "technical": DEFAULT_TECHNICAL_FALLBACK_PROFILE,
}


def build_bi_ops_fallback_profiles() -> dict[str, ModeFallbackProfile]:
    """构建适用于 BI 分析与运维巡检双模式的中文回退画像映射副本。"""
    return {
        "business": DEFAULT_BUSINESS_FALLBACK_PROFILE,
        "technical": DEFAULT_TECHNICAL_FALLBACK_PROFILE,
    }


__all__ = [
    "DEFAULT_BUSINESS_FALLBACK_PROFILE",
    "DEFAULT_TECHNICAL_FALLBACK_PROFILE",
    "DEFAULT_ZH_FALLBACK_PROFILES",
    "build_bi_ops_fallback_profiles",
]
