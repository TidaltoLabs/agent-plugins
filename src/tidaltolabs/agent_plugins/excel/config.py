"""Excel 导出配置对象（取代散装多参数构造）。"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path  # noqa: F401
from typing import TYPE_CHECKING, Any, Literal

from tidaltolabs.agent_core import AgentContext

from tidaltolabs.agent_plugins._sanitize import DEFAULT_PROTECTED_ARG_KEYS
from tidaltolabs.agent_plugins.excel._write_config import (
    CaliberNoteSuffixArg,
    ExcelWriteConfig,
    ExtraSummarySectionsArg,
    FilenameBuilderFn,
    LimitMetaResolverFn,
    RowTransformerFn,
    WorkbookStyleConfig,
)

if TYPE_CHECKING:
    from tidaltolabs.agent_runtime.hitl_store import HitlDraftStore

    from tidaltolabs.agent_plugins.excel.dialects import SqlDialectAdapter
    from tidaltolabs.agent_plugins.excel.hitl import ExcelExportHitlSpec
    from tidaltolabs.agent_plugins.excel.profiler import SummaryTableSection  # noqa: F401
    from tidaltolabs.agent_plugins.hitl_config import (
        AmbiguityDetectorFn,
        BeforeConfirmGuardFn,
        DraftDispatchPayloadFn,
        DraftEnricherFn,
        DraftInspectorFn,
        ReviseHandlerFn,
    )

HeaderResolverFn = Callable[
    [Sequence[str], Mapping[str, Any], AgentContext],
    tuple[Sequence[str], Sequence[str]],
]
SpaceNameResolverFn = str | Callable[[Mapping[str, Any], AgentContext], str]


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
    """`ExcelExportCapability` 顶层聚合配置对象（支持透传 `sql_profile` / `dialect`）。"""

    write: ExcelWriteConfig = field(default_factory=ExcelWriteConfig)
    formatting: ExcelFormattingConfig = field(default_factory=ExcelFormattingConfig)
    hitl: ExcelHitlConfig = field(default_factory=ExcelHitlConfig)
    modes: tuple[str, ...] = ()
    sql_profile: Any = None
    dialect: str | SqlDialectAdapter | None = None

    def resolved_dialect_adapter(self) -> SqlDialectAdapter:
        """按 `dialect > sql_profile > ansi` 优先级解析当前导出配置绑定的 SQL 方言适配器。"""
        from tidaltolabs.agent_plugins.excel.dialects import resolve_dialect_adapter

        return resolve_dialect_adapter(self.dialect if self.dialect is not None else self.sql_profile)


__all__ = [
    "CaliberNoteSuffixArg",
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
    "WorkbookStyleConfig",
]
