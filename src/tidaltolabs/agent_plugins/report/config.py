"""深度专项报告配置对象（取代散装多参数构造）。"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from tidaltolabs.agent_core import AgentContext
from tidaltolabs.agent_llm import ChatOptions

from tidaltolabs.agent_plugins._sanitize import DEFAULT_PROTECTED_ARG_KEYS

if TYPE_CHECKING:
    from tidaltolabs.agent_runtime.hitl_store import HitlDraftStore

    from tidaltolabs.agent_plugins.hitl_config import (
        AmbiguityDetectorFn,
        DraftDispatchPayloadFn,
        DraftEnricherFn,
        ReviseHandlerFn,
    )
    from tidaltolabs.agent_plugins.pdf.client import PdfRenderClient
    from tidaltolabs.agent_plugins.report.hitl import ReportOutlinePlannerFn, ReportPlanHitlSpec

EvidenceCollectorFn = Callable[[str, dict[str, Any], AgentContext], Awaitable[str]]
FallbackOutlineBuilderFn = Callable[[str, dict[str, Any], AgentContext], str]
PostProcessMarkdownFn = Callable[[str, dict[str, Any], AgentContext], str | Awaitable[str]]
PlanPromptBuilderFn = Callable[[str, dict[str, Any], AgentContext], tuple[str, str]]
DraftPromptBuilderFn = Callable[[str, str, str, dict[str, Any], AgentContext], tuple[str, str]]
ReportChatOptionsBuilderFn = Callable[[str, dict[str, Any], AgentContext], ChatOptions]


@dataclass(frozen=True)
class ReportExecutionConfig:
    """报告四阶段执行参数配置（模型槽位、证据采集、PDF 桥接与超时）。"""

    chat_slot: str = "chat.main"
    evidence_collector: EvidenceCollectorFn | None = None
    pdf_client: PdfRenderClient | None = None
    default_theme: str | None = None
    plan_prompt_builder: PlanPromptBuilderFn | None = None
    draft_prompt_builder: DraftPromptBuilderFn | None = None
    chat_options_builder: ReportChatOptionsBuilderFn | None = None
    plan_fallback_on_error: bool | None = None
    draft_fallback_on_error: bool | None = None
    fallback_outline_builder: FallbackOutlineBuilderFn | None = None
    stage_timeouts: Mapping[str, float] | None = None
    is_cancelled: Callable[[], Awaitable[bool]] | None = None
    locale: str | None = None


@dataclass(frozen=True)
class ReportPostProcessConfig:
    """报告成稿单趟后处理与围栏安全校验配置。"""

    post_process_markdown: PostProcessMarkdownFn | None = None
    invalid_fence_policy: Literal["comment", "drop", "keep"] = "comment"
    extra_boilerplate_patterns: Sequence[re.Pattern[str] | str] = ()
    drop_zero_series_echarts: bool = True


@dataclass(frozen=True)
class ReportHitlConfig:
    """报告多轮 HITL 大纲确认配置（允许 `max_revisions == 0` 表示禁止修订仅可确认/取消）。"""

    require_confirmation: bool = False
    draft_store: HitlDraftStore | None = None
    confirm_policy: Literal["always", "when_ambiguous", "never"] = "always"
    ambiguity_detector: AmbiguityDetectorFn | None = None
    protected_arg_keys: Collection[str] = DEFAULT_PROTECTED_ARG_KEYS
    dispatch_payload_builder: DraftDispatchPayloadFn | None = None
    max_revisions: int = 3
    confirm_spec: ReportPlanHitlSpec | None = None
    outline_planner: ReportOutlinePlannerFn | None = None
    on_revise: ReviseHandlerFn | None = None
    draft_enricher: DraftEnricherFn | None = None
    expose_tool_name_in_metadata: bool | Callable[[AgentContext], bool] = True

    def __post_init__(self) -> None:
        if int(self.max_revisions) < 0:
            raise ValueError("ReportHitlConfig.max_revisions 必须 >= 0")


@dataclass(frozen=True)
class ReportPipelineConfig:
    """`ReportCapability` 顶层聚合配置对象。"""

    execution: ReportExecutionConfig = field(default_factory=ReportExecutionConfig)
    post_process: ReportPostProcessConfig = field(default_factory=ReportPostProcessConfig)
    hitl: ReportHitlConfig = field(default_factory=ReportHitlConfig)
    enable_fast_route: bool = False
    modes: tuple[str, ...] = ()


__all__ = [
    "DraftPromptBuilderFn",
    "EvidenceCollectorFn",
    "FallbackOutlineBuilderFn",
    "PlanPromptBuilderFn",
    "PostProcessMarkdownFn",
    "ReportChatOptionsBuilderFn",
    "ReportExecutionConfig",
    "ReportHitlConfig",
    "ReportPipelineConfig",
    "ReportPostProcessConfig",
]
