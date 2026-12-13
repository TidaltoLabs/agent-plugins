"""专项深度报告积木导出入口。"""

from tidaltolabs.agent_plugins.report.pipeline import (
    DeepReportExecutor,
    EvidenceCollectorFn,
    FallbackOutlineBuilderFn,
    PostProcessMarkdownFn,
    ReportCapability,
    ReportFastRouteHook,
    ReportPlanHitlSpec,
    SingleReportPerTurnGateHook,
    build_report_confirm_request,
    sanitize_report_markdown,
)

__all__ = [
    "DeepReportExecutor",
    "EvidenceCollectorFn",
    "FallbackOutlineBuilderFn",
    "PostProcessMarkdownFn",
    "ReportCapability",
    "ReportFastRouteHook",
    "ReportPlanHitlSpec",
    "SingleReportPerTurnGateHook",
    "build_report_confirm_request",
    "sanitize_report_markdown",
]
