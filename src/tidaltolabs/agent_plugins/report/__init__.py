"""专项深度报告积木导出入口。"""

from tidaltolabs.agent_plugins.report.config import (
    DraftPromptBuilderFn,
    EvidenceCollectorFn,
    FallbackOutlineBuilderFn,
    PlanPromptBuilderFn,
    PostProcessMarkdownFn,
    ReportChatOptionsBuilderFn,
    ReportExecutionConfig,
    ReportHitlConfig,
    ReportPipelineConfig,
    ReportPostProcessConfig,
)
from tidaltolabs.agent_plugins.report.executor import DeepReportExecutor
from tidaltolabs.agent_plugins.report.hitl import (
    ReportOutlineDraft,
    ReportOutlinePlannerFn,
    ReportPlanHitlSpec,
    build_report_confirm_request,
)
from tidaltolabs.agent_plugins.report.hooks import (
    ReportFastRouteHook,
    SingleReportPerTurnGateHook,
)
from tidaltolabs.agent_plugins.report.pipeline import (
    ReportCapability,
    sanitize_report_markdown,
)
from tidaltolabs.agent_plugins.report.postprocess import (
    MarkdownSegment,
    audit_and_filter_echarts_fences,
    fix_mermaid_fences,
    normalize_chart_artifact_payload,
    normalize_report_headings_outside_fences,
    post_process_report_markdown,
    process_report_markdown_single_pass,
    repair_markdown_tables_outside_fences,
    split_commonmark_blocks,
    strip_meta_boilerplate_outside_fences,
)

__all__ = [
    "DeepReportExecutor",
    "DraftPromptBuilderFn",
    "EvidenceCollectorFn",
    "FallbackOutlineBuilderFn",
    "MarkdownSegment",
    "PlanPromptBuilderFn",
    "PostProcessMarkdownFn",
    "ReportCapability",
    "ReportChatOptionsBuilderFn",
    "ReportExecutionConfig",
    "ReportFastRouteHook",
    "ReportHitlConfig",
    "ReportOutlineDraft",
    "ReportOutlinePlannerFn",
    "ReportPipelineConfig",
    "ReportPlanHitlSpec",
    "ReportPostProcessConfig",
    "SingleReportPerTurnGateHook",
    "audit_and_filter_echarts_fences",
    "build_report_confirm_request",
    "fix_mermaid_fences",
    "normalize_chart_artifact_payload",
    "normalize_report_headings_outside_fences",
    "post_process_report_markdown",
    "process_report_markdown_single_pass",
    "repair_markdown_tables_outside_fences",
    "sanitize_report_markdown",
    "split_commonmark_blocks",
    "strip_meta_boilerplate_outside_fences",
]
