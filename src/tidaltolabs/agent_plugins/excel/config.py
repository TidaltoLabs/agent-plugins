"""Excel 导出配置对象（取代散装多参数构造）。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from tidaltolabs.agent_core import AgentContext

from tidaltolabs.agent_plugins.hitl_confirm import (
    DEFAULT_PROTECTED_ARG_KEYS,
    AmbiguityDetectorFn,
    BeforeConfirmGuardFn,
    DraftDispatchPayloadFn,
    DraftEnricherFn,
    DraftInspectorFn,
    ReviseHandlerFn,
)

if TYPE_CHECKING:
    from tidaltolabs.agent_runtime.hitl_store import HitlDraftStore

    from tidaltolabs.agent_plugins.excel.hitl import ExcelExportHitlSpec
    from tidaltolabs.agent_plugins.excel.profiler import SummaryTableSection

HeaderResolverFn = Callable[
    [Sequence[str], Mapping[str, Any], AgentContext],
    tuple[Sequence[str], Sequence[str]],
]
RowTransformerFn = Callable[[Sequence[Any]], Sequence[Any]]
SpaceNameResolverFn = str | Callable[[Mapping[str, Any], AgentContext], str]
LimitMetaResolverFn = Mapping[str, Any] | Callable[[Mapping[str, Any], AgentContext], Mapping[str, Any]] | None
FilenameBuilderFn = Callable[[str, Mapping[str, Any], AgentContext], str]
ExtraSummarySectionsArg = (
    Sequence["SummaryTableSection"] | Callable[[Mapping[str, Any]], Sequence["SummaryTableSection"]]
)
CaliberNoteSuffixArg = str | Callable[[Mapping[str, Any]], str]


@dataclass(frozen=True)
class ExcelWriteConfig:
    """Excel 流式写入与落盘控制配置。"""

    max_rows: int = 50_000
    sheet_max_rows: int = 1_000_000
    spool_to_disk: bool = True
    temp_dir: str | Path | None = None
    escape_formulas: bool = True
    progress_interval_rows: int = 5000
    is_cancelled: Callable[[], Awaitable[bool]] | None = None
    filename_builder: FilenameBuilderFn | None = None
    limit_meta: LimitMetaResolverFn = None


@dataclass(frozen=True)
class ExcelFormattingConfig:
    """Excel 工作簿摘要风格、表头解析、脱敏与扩展区段配置。"""

    summary_style: Literal["rich", "profile"] = "profile"
    header_resolver: HeaderResolverFn | None = None
    masked_headers: Sequence[str] = ()
    row_transformer: RowTransformerFn | None = None
    space_name: SpaceNameResolverFn = ""
    scope_name_sanitizer: Callable[[str], str] | None = None
    auto_render_sheet_partitions: bool = True
    extra_summary_sections: ExtraSummarySectionsArg = ()
    caliber_note_suffix: CaliberNoteSuffixArg = ""


@dataclass(frozen=True)
class ExcelHitlConfig:
    """Excel 多轮 HITL 确认配置（允许 `max_revisions == 0` 表示禁止修订仅可确认/取消）。"""

    require_confirmation: bool = False
    draft_store: HitlDraftStore | None = None
    confirm_policy: Literal["always", "when_ambiguous", "never"] = "always"
    ambiguity_detector: AmbiguityDetectorFn | None = None
    protected_arg_keys: Collection[str] = DEFAULT_PROTECTED_ARG_KEYS
    dispatch_payload_builder: DraftDispatchPayloadFn | None = None
    draft_inspector: DraftInspectorFn | None = None
    draft_enricher: DraftEnricherFn | None = None
    on_revise: ReviseHandlerFn | None = None
    on_before_confirm: BeforeConfirmGuardFn | None = None
    max_revisions: int = 3
    confirm_spec: ExcelExportHitlSpec | None = None
    expose_tool_name_in_metadata: bool | Callable[[AgentContext], bool] = True

    def __post_init__(self) -> None:
        if int(self.max_revisions) < 0:
            raise ValueError("ExcelHitlConfig.max_revisions 必须 >= 0")


@dataclass(frozen=True)
class ExcelExportConfig:
    """`ExcelExportCapability` 顶层聚合配置对象。"""

    write: ExcelWriteConfig = field(default_factory=ExcelWriteConfig)
    formatting: ExcelFormattingConfig = field(default_factory=ExcelFormattingConfig)
    hitl: ExcelHitlConfig = field(default_factory=ExcelHitlConfig)
    modes: tuple[str, ...] = ()


__all__ = [
    "ExcelExportConfig",
    "ExcelFormattingConfig",
    "ExcelHitlConfig",
    "ExcelWriteConfig",
    "ExtraSummarySectionsArg",
    "FilenameBuilderFn",
    "HeaderResolverFn",
    "LimitMetaResolverFn",
    "RowTransformerFn",
    "SpaceNameResolverFn",
]
