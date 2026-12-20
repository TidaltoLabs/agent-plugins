"""Excel 导出积木导出入口（含 7 方言适配、Top-N 意图策略、分块探测与 Config 对象）。"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from tidaltolabs.agent_plugins.excel._write_config import (
    ExcelWriteConfig,
    WorkbookStyleConfig,
)
from tidaltolabs.agent_plugins.excel.cells import (
    build_timestamped_export_filename,
    display_width,
    normalize_excel_cell,
    sanitize_export_filename,
    sanitize_sheet_name,
    sanitize_spreadsheet_cell,
)
from tidaltolabs.agent_plugins.excel.chunker import (
    ChunkExecutionStats,
    ChunkQueryFn,
    CredentialProvider,
    TopLevelLimitScan,
    scan_top_level_order_and_limit,
    stream_chunked_export_rows,
    strip_trailing_sql_comments,
)
from tidaltolabs.agent_plugins.excel.config import (
    ExcelExportConfig,
    ExcelFormattingConfig,
    ExcelHitlConfig,
)
from tidaltolabs.agent_plugins.excel.dialects import (
    AnsiDialectAdapter,
    DorisDialectAdapter,
    DuckDbDialectAdapter,
    MysqlDialectAdapter,
    PostgresDialectAdapter,
    SqlDialectAdapter,
    SqliteDialectAdapter,
    StarRocksDialectAdapter,
    resolve_dialect_adapter,
)
from tidaltolabs.agent_plugins.excel.granularity import (
    DEFAULT_AGGREGATE_INTENT_KEYWORDS,
    DEFAULT_AGGREGATE_TABLE_HINTS,
    DEFAULT_DETAIL_INTENT_KEYWORDS,
    DEFAULT_DETAIL_TABLE_HINTS,
    DEFAULT_SQL_TOOL_NAMES,
    ExportGranularity,
    classify_sql_granularity,
    detect_aggregate_intent,
    detect_detail_intent,
)
from tidaltolabs.agent_plugins.excel.intent import (
    DEFAULT_TOP_N_INTENT_RE,
    AllowedTableSpec,
    ExportIntentPolicy,
    ExportLimitResult,
    strip_or_preserve_export_limit,
    validate_export_sql_tables,
)
from tidaltolabs.agent_plugins.excel.policies import (
    DefaultExportSqlCapturePolicy,
    ExportCandidate,
    ExportCandidateCaptureHook,
    ExportFastlaneGuard,
    ExportSqlCapturePolicy,
    FastlaneReuseDecision,
    GranularityAwareFastlaneGuard,
)
from tidaltolabs.agent_plugins.excel.profiler import (
    ColumnCoverageProfile,
    RichCoverageProfiler,
    StreamingCoverageProfiler,
    SummaryTableSection,
)
from tidaltolabs.agent_plugins.excel.sql_parser import (
    PLAIN_SELECT_FORBIDDEN_KEYWORDS,
    PlainSelectContext,
    PreparedExportSql,
    PreserveDynamicColumnFn,
    analyze_plain_select,
    prepare_export_sql,
)
from tidaltolabs.agent_plugins.excel.strategies import (
    ChainedChunkStrategy,
    ChunkProbePlan,
    DateRangeChunkStrategy,
    ExportChunkSpec,
    ExportChunkStrategy,
    KeyPrefixBucketChunkStrategy,
    KeyPrefixChunkConfig,
    SimpleProbeFn,
)
from tidaltolabs.agent_plugins.excel.workbook import StreamingDualSheetWorkbookWriter

if TYPE_CHECKING:
    from tidaltolabs.agent_plugins.excel.exporter import (
        ExcelExportCapability as ExcelExportCapability,
    )
    from tidaltolabs.agent_plugins.excel.exporter import (
        ExcelExportExecutor as ExcelExportExecutor,
    )
    from tidaltolabs.agent_plugins.excel.exporter import (
        TabularBatchFetcher as TabularBatchFetcher,
    )
    from tidaltolabs.agent_plugins.excel.hitl import (
        ExcelExportHitlSpec as ExcelExportHitlSpec,
    )
    from tidaltolabs.agent_plugins.excel.hitl import (
        ExcelHitlGranularityInspector as ExcelHitlGranularityInspector,
    )
    from tidaltolabs.agent_plugins.excel.hitl import (
        build_excel_confirm_request as build_excel_confirm_request,
    )
    from tidaltolabs.agent_plugins.excel.hitl import (
        build_export_count_sql as build_export_count_sql,
    )

_RUNTIME_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ExcelExportCapability": ("tidaltolabs.agent_plugins.excel.exporter", "ExcelExportCapability"),
    "ExcelExportExecutor": ("tidaltolabs.agent_plugins.excel.exporter", "ExcelExportExecutor"),
    "TabularBatchFetcher": ("tidaltolabs.agent_plugins.excel.exporter", "TabularBatchFetcher"),
    "ExcelExportHitlSpec": ("tidaltolabs.agent_plugins.excel.hitl", "ExcelExportHitlSpec"),
    "ExcelHitlGranularityInspector": ("tidaltolabs.agent_plugins.excel.hitl", "ExcelHitlGranularityInspector"),
    "build_excel_confirm_request": ("tidaltolabs.agent_plugins.excel.hitl", "build_excel_confirm_request"),
    "build_export_count_sql": ("tidaltolabs.agent_plugins.excel.hitl", "build_export_count_sql"),
}


def __getattr__(name: str) -> Any:
    """按需惰性加载依赖 `agent-runtime` 的导出执行器与 HITL 确认组件。"""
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
    "AllowedTableSpec",
    "AnsiDialectAdapter",
    "ChainedChunkStrategy",
    "ChunkExecutionStats",
    "ChunkProbePlan",
    "ChunkQueryFn",
    "ColumnCoverageProfile",
    "CredentialProvider",
    "DEFAULT_AGGREGATE_INTENT_KEYWORDS",
    "DEFAULT_AGGREGATE_TABLE_HINTS",
    "DEFAULT_DETAIL_INTENT_KEYWORDS",
    "DEFAULT_DETAIL_TABLE_HINTS",
    "DEFAULT_SQL_TOOL_NAMES",
    "DEFAULT_TOP_N_INTENT_RE",
    "DateRangeChunkStrategy",
    "DefaultExportSqlCapturePolicy",
    "DorisDialectAdapter",
    "DuckDbDialectAdapter",
    "ExcelExportCapability",
    "ExcelExportConfig",
    "ExcelExportExecutor",
    "ExcelExportHitlSpec",
    "ExcelFormattingConfig",
    "ExcelHitlConfig",
    "ExcelHitlGranularityInspector",
    "ExcelWriteConfig",
    "ExportCandidate",
    "ExportCandidateCaptureHook",
    "ExportChunkSpec",
    "ExportChunkStrategy",
    "ExportFastlaneGuard",
    "ExportGranularity",
    "ExportIntentPolicy",
    "ExportLimitResult",
    "ExportSqlCapturePolicy",
    "FastlaneReuseDecision",
    "GranularityAwareFastlaneGuard",
    "KeyPrefixBucketChunkStrategy",
    "KeyPrefixChunkConfig",
    "MysqlDialectAdapter",
    "PLAIN_SELECT_FORBIDDEN_KEYWORDS",
    "PlainSelectContext",
    "PostgresDialectAdapter",
    "PreparedExportSql",
    "PreserveDynamicColumnFn",
    "RichCoverageProfiler",
    "SimpleProbeFn",
    "SqlDialectAdapter",
    "SqliteDialectAdapter",
    "StarRocksDialectAdapter",
    "StreamingCoverageProfiler",
    "StreamingDualSheetWorkbookWriter",
    "SummaryTableSection",
    "TabularBatchFetcher",
    "TopLevelLimitScan",
    "WorkbookStyleConfig",
    "analyze_plain_select",
    "build_excel_confirm_request",
    "build_export_count_sql",
    "build_timestamped_export_filename",
    "classify_sql_granularity",
    "detect_aggregate_intent",
    "detect_detail_intent",
    "display_width",
    "normalize_excel_cell",
    "prepare_export_sql",
    "resolve_dialect_adapter",
    "sanitize_export_filename",
    "sanitize_sheet_name",
    "sanitize_spreadsheet_cell",
    "scan_top_level_order_and_limit",
    "stream_chunked_export_rows",
    "strip_or_preserve_export_limit",
    "strip_trailing_sql_comments",
    "validate_export_sql_tables",
]
