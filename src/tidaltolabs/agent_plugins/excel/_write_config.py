"""Excel 流式写入与工作簿样式配置（零 `agent-runtime` 硬依赖）。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from tidaltolabs.agent_plugins.excel.cells import _DEFAULT_ID_HEADER_KEYWORDS

if TYPE_CHECKING:
    from tidaltolabs.agent_core import AgentContext

    from tidaltolabs.agent_plugins.excel.profiler import SummaryTableSection

RowTransformerFn = Callable[[Sequence[Any]], Sequence[Any]]
LimitMetaResolverFn = Mapping[str, Any] | Callable[[Mapping[str, Any], "AgentContext"], Mapping[str, Any]] | None
FilenameBuilderFn = Callable[[str, Mapping[str, Any], "AgentContext"], str]
ExtraSummarySectionsArg = (
    Sequence["SummaryTableSection"] | Callable[[Mapping[str, Any]], Sequence["SummaryTableSection"]]
)
CaliberNoteSuffixArg = str | Callable[[Mapping[str, Any]], str]


@dataclass(frozen=True, kw_only=True)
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


@dataclass(frozen=True, kw_only=True)
class WorkbookStyleConfig:
    """流式多 Sheet 工作簿标题、分片名称、摘要风格与列脱敏配置。"""

    masked_headers: Sequence[str] = ()
    title: str = "全量数据导出"
    space_name: str = ""
    data_sheet_name: str = "数据明细"
    summary_sheet_name: str = "数据说明与覆盖摘要"
    id_header_keywords: Sequence[str] = _DEFAULT_ID_HEADER_KEYWORDS
    scope_name_sanitizer: Callable[[str], str] | None = None
    summary_style: Literal["rich", "profile"] = "rich"
    row_transformer: RowTransformerFn | None = None
    extra_summary_sections: ExtraSummarySectionsArg = ()
    caliber_note_suffix: CaliberNoteSuffixArg = ""
    auto_render_sheet_partitions: bool = True


__all__ = [
    "CaliberNoteSuffixArg",
    "ExcelWriteConfig",
    "ExtraSummarySectionsArg",
    "FilenameBuilderFn",
    "LimitMetaResolverFn",
    "RowTransformerFn",
    "WorkbookStyleConfig",
]
