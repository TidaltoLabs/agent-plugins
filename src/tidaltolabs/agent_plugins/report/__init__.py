"""专项深度报告积木导出入口（依赖 `agent-runtime` 的组件采用 PEP 562 惰性加载）。"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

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
from tidaltolabs.agent_plugins.report.hooks import (
    ReportFastRouteHook,
    SingleReportPerTurnGateHook,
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

if TYPE_CHECKING:
    from tidaltolabs.agent_plugins.report.hitl import (
        ReportOutlineDraft as ReportOutlineDraft,
    )
    from tidaltolabs.agent_plugins.report.hitl import (
        ReportOutlinePlannerFn as ReportOutlinePlannerFn,
    )
    from tidaltolabs.agent_plugins.report.hitl import (
        ReportPlanHitlSpec as ReportPlanHitlSpec,
    )
    from tidaltolabs.agent_plugins.report.hitl import (
        build_report_confirm_request as build_report_confirm_request,
    )
    from tidaltolabs.agent_plugins.report.pipeline import (
        ReportCapability as ReportCapability,
    )
    from tidaltolabs.agent_plugins.report.pipeline import (
        sanitize_report_markdown as sanitize_report_markdown,
    )

_RUNTIME_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ReportCapability": ("tidaltolabs.agent_plugins.report.pipeline", "ReportCapability"),
    "sanitize_report_markdown": ("tidaltolabs.agent_plugins.report.pipeline", "sanitize_report_markdown"),
    "ReportOutlineDraft": ("tidaltolabs.agent_plugins.report.hitl", "ReportOutlineDraft"),
    "ReportOutlinePlannerFn": ("tidaltolabs.agent_plugins.report.hitl", "ReportOutlinePlannerFn"),
    "ReportPlanHitlSpec": ("tidaltolabs.agent_plugins.report.hitl", "ReportPlanHitlSpec"),
    "build_report_confirm_request": ("tidaltolabs.agent_plugins.report.hitl", "build_report_confirm_request"),
}


def __getattr__(name: str) -> Any:
    """按需惰性加载依赖 `agent-runtime` 或 HITL 草案模型的报告组件。"""
    target = _RUNTIME_LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_path, attr_name = target
    mod = importlib.import_module(mod_path)
    value = getattr(mod, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(__all__)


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
