"""Excel 导出积木导出入口（依赖 `safe-sql` 与 `agent-runtime` 的子模块采用 PEP 562 惰性加载）。"""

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
from tidaltolabs.agent_plugins.excel.config import (
    ExcelExportConfig,
    ExcelFormattingConfig,
    ExcelHitlConfig,
)
from tidaltolabs.agent_plugins.excel.ports import (
    ExportArtifactMeta,
    InMemoryTabularExportWriter,
    TabularExportWriter,
)
from tidaltolabs.agent_plugins.excel.profiler import (
    ColumnCoverageProfile,
    RichCoverageProfiler,
    StreamingCoverageProfiler,
    SummaryTableSection,
)
from tidaltolabs.agent_plugins.excel.workbook import StreamingDualSheetWorkbookWriter

if TYPE_CHECKING:
    from tidaltolabs.agent_plugins.excel.chunker import (
        ChunkExecutionStats as ChunkExecutionStats,
    )
    from tidaltolabs.agent_plugins.excel.chunker import (
        ChunkQueryFn as ChunkQueryFn,
    )
    from tidaltolabs.agent_plugins.excel.chunker import (
        CredentialProvider as CredentialProvider,
    )
    from tidaltolabs.agent_plugins.excel.chunker import (
        TopLevelLimitScan as TopLevelLimitScan,
    )
    from tidaltolabs.agent_plugins.excel.chunker import (
        scan_top_level_order_and_limit as scan_top_level_order_and_limit,
    )
    from tidaltolabs.agent_plugins.excel.chunker import (
        stream_chunked_export_rows as stream_chunked_export_rows,
    )
    from tidaltolabs.agent_plugins.excel.chunker import (
        strip_trailing_sql_comments as strip_trailing_sql_comments,
    )
    from tidaltolabs.agent_plugins.excel.dialects import (
        AnsiDialectAdapter as AnsiDialectAdapter,
    )
    from tidaltolabs.agent_plugins.excel.dialects import (
        DorisDialectAdapter as DorisDialectAdapter,
    )
    from tidaltolabs.agent_plugins.excel.dialects import (
        DuckDbDialectAdapter as DuckDbDialectAdapter,
    )
    from tidaltolabs.agent_plugins.excel.dialects import (
        MysqlDialectAdapter as MysqlDialectAdapter,
    )
    from tidaltolabs.agent_plugins.excel.dialects import (
        PostgresDialectAdapter as PostgresDialectAdapter,
    )
    from tidaltolabs.agent_plugins.excel.dialects import (
        SqlDialectAdapter as SqlDialectAdapter,
    )
    from tidaltolabs.agent_plugins.excel.dialects import (
        SqliteDialectAdapter as SqliteDialectAdapter,
    )
    from tidaltolabs.agent_plugins.excel.dialects import (
        StarRocksDialectAdapter as StarRocksDialectAdapter,
    )
    from tidaltolabs.agent_plugins.excel.dialects import (
        resolve_dialect_adapter as resolve_dialect_adapter,
    )
    from tidaltolabs.agent_plugins.excel.exporter import (
        ExcelExportCapability as ExcelExportCapability,
    )
    from tidaltolabs.agent_plugins.excel.exporter import (
        ExcelExportExecutor as ExcelExportExecutor,
    )
    from tidaltolabs.agent_plugins.excel.exporter import (
        TabularBatchFetcher as TabularBatchFetcher,
    )
    from tidaltolabs.agent_plugins.excel.granularity import (
        DEFAULT_AGGREGATE_INTENT_KEYWORDS as DEFAULT_AGGREGATE_INTENT_KEYWORDS,
    )
    from tidaltolabs.agent_plugins.excel.granularity import (
        DEFAULT_AGGREGATE_TABLE_HINTS as DEFAULT_AGGREGATE_TABLE_HINTS,
    )
    from tidaltolabs.agent_plugins.excel.granularity import (
        DEFAULT_DETAIL_INTENT_KEYWORDS as DEFAULT_DETAIL_INTENT_KEYWORDS,
    )
    from tidaltolabs.agent_plugins.excel.granularity import (
        DEFAULT_DETAIL_TABLE_HINTS as DEFAULT_DETAIL_TABLE_HINTS,
    )
    from tidaltolabs.agent_plugins.excel.granularity import (
        DEFAULT_SQL_TOOL_NAMES as DEFAULT_SQL_TOOL_NAMES,
    )
    from tidaltolabs.agent_plugins.excel.granularity import (
        ExportGranularity as ExportGranularity,
    )
    from tidaltolabs.agent_plugins.excel.granularity import (
        classify_sql_granularity as classify_sql_granularity,
    )
    from tidaltolabs.agent_plugins.excel.granularity import (
        detect_aggregate_intent as detect_aggregate_intent,
    )
    from tidaltolabs.agent_plugins.excel.granularity import (
        detect_detail_intent as detect_detail_intent,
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
    from tidaltolabs.agent_plugins.excel.intent import (
        DEFAULT_TOP_N_INTENT_RE as DEFAULT_TOP_N_INTENT_RE,
    )
    from tidaltolabs.agent_plugins.excel.intent import (
        AllowedTableSpec as AllowedTableSpec,
    )
    from tidaltolabs.agent_plugins.excel.intent import (
        ExportIntentPolicy as ExportIntentPolicy,
    )
    from tidaltolabs.agent_plugins.excel.intent import (
        ExportLimitResult as ExportLimitResult,
    )
    from tidaltolabs.agent_plugins.excel.intent import (
        strip_or_preserve_export_limit as strip_or_preserve_export_limit,
    )
    from tidaltolabs.agent_plugins.excel.intent import (
        validate_export_sql_tables as validate_export_sql_tables,
    )
    from tidaltolabs.agent_plugins.excel.policies import (
        DefaultExportSqlCapturePolicy as DefaultExportSqlCapturePolicy,
    )
    from tidaltolabs.agent_plugins.excel.policies import (
        ExportCandidate as ExportCandidate,
    )
    from tidaltolabs.agent_plugins.excel.policies import (
        ExportCandidateCaptureHook as ExportCandidateCaptureHook,
    )
    from tidaltolabs.agent_plugins.excel.policies import (
        ExportFastlaneGuard as ExportFastlaneGuard,
    )
    from tidaltolabs.agent_plugins.excel.policies import (
        ExportSqlCapturePolicy as ExportSqlCapturePolicy,
    )
    from tidaltolabs.agent_plugins.excel.policies import (
        FastlaneReuseDecision as FastlaneReuseDecision,
    )
    from tidaltolabs.agent_plugins.excel.policies import (
        GranularityAwareFastlaneGuard as GranularityAwareFastlaneGuard,
    )
    from tidaltolabs.agent_plugins.excel.sql_parser import (
        PLAIN_SELECT_FORBIDDEN_KEYWORDS as PLAIN_SELECT_FORBIDDEN_KEYWORDS,
    )
    from tidaltolabs.agent_plugins.excel.sql_parser import (
        PlainSelectContext as PlainSelectContext,
    )
    from tidaltolabs.agent_plugins.excel.sql_parser import (
        PreparedExportSql as PreparedExportSql,
    )
    from tidaltolabs.agent_plugins.excel.sql_parser import (
        PreserveDynamicColumnFn as PreserveDynamicColumnFn,
    )
    from tidaltolabs.agent_plugins.excel.sql_parser import (
        analyze_plain_select as analyze_plain_select,
    )
    from tidaltolabs.agent_plugins.excel.sql_parser import (
        prepare_export_sql as prepare_export_sql,
    )
    from tidaltolabs.agent_plugins.excel.strategies import (
        ChainedChunkStrategy as ChainedChunkStrategy,
    )
    from tidaltolabs.agent_plugins.excel.strategies import (
        ChunkProbePlan as ChunkProbePlan,
    )
    from tidaltolabs.agent_plugins.excel.strategies import (
        DateRangeChunkStrategy as DateRangeChunkStrategy,
    )
    from tidaltolabs.agent_plugins.excel.strategies import (
        ExportChunkSpec as ExportChunkSpec,
    )
    from tidaltolabs.agent_plugins.excel.strategies import (
        ExportChunkStrategy as ExportChunkStrategy,
    )
    from tidaltolabs.agent_plugins.excel.strategies import (
        KeyPrefixBucketChunkStrategy as KeyPrefixBucketChunkStrategy,
    )
    from tidaltolabs.agent_plugins.excel.strategies import (
        KeyPrefixChunkConfig as KeyPrefixChunkConfig,
    )
    from tidaltolabs.agent_plugins.excel.strategies import (
        SimpleProbeFn as SimpleProbeFn,
    )

_RUNTIME_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # safe-sql 依赖组（按需懒加载，确保裸装导入 excel.config / excel.workbook 零依赖渗漏）
    "ChunkExecutionStats": ("tidaltolabs.agent_plugins.excel.chunker", "ChunkExecutionStats"),
    "ChunkQueryFn": ("tidaltolabs.agent_plugins.excel.chunker", "ChunkQueryFn"),
    "CredentialProvider": ("tidaltolabs.agent_plugins.excel.chunker", "CredentialProvider"),
    "TopLevelLimitScan": ("tidaltolabs.agent_plugins.excel.chunker", "TopLevelLimitScan"),
    "scan_top_level_order_and_limit": ("tidaltolabs.agent_plugins.excel.chunker", "scan_top_level_order_and_limit"),
    "stream_chunked_export_rows": ("tidaltolabs.agent_plugins.excel.chunker", "stream_chunked_export_rows"),
    "strip_trailing_sql_comments": ("tidaltolabs.agent_plugins.excel.chunker", "strip_trailing_sql_comments"),
    "AnsiDialectAdapter": ("tidaltolabs.agent_plugins.excel.dialects", "AnsiDialectAdapter"),
    "DorisDialectAdapter": ("tidaltolabs.agent_plugins.excel.dialects", "DorisDialectAdapter"),
    "DuckDbDialectAdapter": ("tidaltolabs.agent_plugins.excel.dialects", "DuckDbDialectAdapter"),
    "MysqlDialectAdapter": ("tidaltolabs.agent_plugins.excel.dialects", "MysqlDialectAdapter"),
    "PostgresDialectAdapter": ("tidaltolabs.agent_plugins.excel.dialects", "PostgresDialectAdapter"),
    "SqlDialectAdapter": ("tidaltolabs.agent_plugins.excel.dialects", "SqlDialectAdapter"),
    "SqliteDialectAdapter": ("tidaltolabs.agent_plugins.excel.dialects", "SqliteDialectAdapter"),
    "StarRocksDialectAdapter": ("tidaltolabs.agent_plugins.excel.dialects", "StarRocksDialectAdapter"),
    "resolve_dialect_adapter": ("tidaltolabs.agent_plugins.excel.dialects", "resolve_dialect_adapter"),
    "DEFAULT_AGGREGATE_INTENT_KEYWORDS": (
        "tidaltolabs.agent_plugins.excel.granularity",
        "DEFAULT_AGGREGATE_INTENT_KEYWORDS",
    ),
    "DEFAULT_AGGREGATE_TABLE_HINTS": ("tidaltolabs.agent_plugins.excel.granularity", "DEFAULT_AGGREGATE_TABLE_HINTS"),
    "DEFAULT_DETAIL_INTENT_KEYWORDS": ("tidaltolabs.agent_plugins.excel.granularity", "DEFAULT_DETAIL_INTENT_KEYWORDS"),
    "DEFAULT_DETAIL_TABLE_HINTS": ("tidaltolabs.agent_plugins.excel.granularity", "DEFAULT_DETAIL_TABLE_HINTS"),
    "DEFAULT_SQL_TOOL_NAMES": ("tidaltolabs.agent_plugins.excel.granularity", "DEFAULT_SQL_TOOL_NAMES"),
    "ExportGranularity": ("tidaltolabs.agent_plugins.excel.granularity", "ExportGranularity"),
    "classify_sql_granularity": ("tidaltolabs.agent_plugins.excel.granularity", "classify_sql_granularity"),
    "detect_aggregate_intent": ("tidaltolabs.agent_plugins.excel.granularity", "detect_aggregate_intent"),
    "detect_detail_intent": ("tidaltolabs.agent_plugins.excel.granularity", "detect_detail_intent"),
    "DEFAULT_TOP_N_INTENT_RE": ("tidaltolabs.agent_plugins.excel.intent", "DEFAULT_TOP_N_INTENT_RE"),
    "AllowedTableSpec": ("tidaltolabs.agent_plugins.excel.intent", "AllowedTableSpec"),
    "ExportIntentPolicy": ("tidaltolabs.agent_plugins.excel.intent", "ExportIntentPolicy"),
    "ExportLimitResult": ("tidaltolabs.agent_plugins.excel.intent", "ExportLimitResult"),
    "strip_or_preserve_export_limit": ("tidaltolabs.agent_plugins.excel.intent", "strip_or_preserve_export_limit"),
    "validate_export_sql_tables": ("tidaltolabs.agent_plugins.excel.intent", "validate_export_sql_tables"),
    "DefaultExportSqlCapturePolicy": ("tidaltolabs.agent_plugins.excel.policies", "DefaultExportSqlCapturePolicy"),
    "ExportCandidate": ("tidaltolabs.agent_plugins.excel.policies", "ExportCandidate"),
    "ExportCandidateCaptureHook": ("tidaltolabs.agent_plugins.excel.policies", "ExportCandidateCaptureHook"),
    "ExportFastlaneGuard": ("tidaltolabs.agent_plugins.excel.policies", "ExportFastlaneGuard"),
    "ExportSqlCapturePolicy": ("tidaltolabs.agent_plugins.excel.policies", "ExportSqlCapturePolicy"),
    "FastlaneReuseDecision": ("tidaltolabs.agent_plugins.excel.policies", "FastlaneReuseDecision"),
    "GranularityAwareFastlaneGuard": ("tidaltolabs.agent_plugins.excel.policies", "GranularityAwareFastlaneGuard"),
    "PLAIN_SELECT_FORBIDDEN_KEYWORDS": (
        "tidaltolabs.agent_plugins.excel.sql_parser",
        "PLAIN_SELECT_FORBIDDEN_KEYWORDS",
    ),
    "PlainSelectContext": ("tidaltolabs.agent_plugins.excel.sql_parser", "PlainSelectContext"),
    "PreparedExportSql": ("tidaltolabs.agent_plugins.excel.sql_parser", "PreparedExportSql"),
    "PreserveDynamicColumnFn": ("tidaltolabs.agent_plugins.excel.sql_parser", "PreserveDynamicColumnFn"),
    "analyze_plain_select": ("tidaltolabs.agent_plugins.excel.sql_parser", "analyze_plain_select"),
    "prepare_export_sql": ("tidaltolabs.agent_plugins.excel.sql_parser", "prepare_export_sql"),
    "ChainedChunkStrategy": ("tidaltolabs.agent_plugins.excel.strategies", "ChainedChunkStrategy"),
    "ChunkProbePlan": ("tidaltolabs.agent_plugins.excel.strategies", "ChunkProbePlan"),
    "DateRangeChunkStrategy": ("tidaltolabs.agent_plugins.excel.strategies", "DateRangeChunkStrategy"),
    "ExportChunkSpec": ("tidaltolabs.agent_plugins.excel.strategies", "ExportChunkSpec"),
    "ExportChunkStrategy": ("tidaltolabs.agent_plugins.excel.strategies", "ExportChunkStrategy"),
    "KeyPrefixBucketChunkStrategy": ("tidaltolabs.agent_plugins.excel.strategies", "KeyPrefixBucketChunkStrategy"),
    "KeyPrefixChunkConfig": ("tidaltolabs.agent_plugins.excel.strategies", "KeyPrefixChunkConfig"),
    "SimpleProbeFn": ("tidaltolabs.agent_plugins.excel.strategies", "SimpleProbeFn"),
    # agent-runtime 依赖组
    "ExcelExportCapability": ("tidaltolabs.agent_plugins.excel.exporter", "ExcelExportCapability"),
    "ExcelExportExecutor": ("tidaltolabs.agent_plugins.excel.exporter", "ExcelExportExecutor"),
    "TabularBatchFetcher": ("tidaltolabs.agent_plugins.excel.exporter", "TabularBatchFetcher"),
    "ExcelExportHitlSpec": ("tidaltolabs.agent_plugins.excel.hitl", "ExcelExportHitlSpec"),
    "ExcelHitlGranularityInspector": ("tidaltolabs.agent_plugins.excel.hitl", "ExcelHitlGranularityInspector"),
    "build_excel_confirm_request": ("tidaltolabs.agent_plugins.excel.hitl", "build_excel_confirm_request"),
    "build_export_count_sql": ("tidaltolabs.agent_plugins.excel.hitl", "build_export_count_sql"),
}


def __getattr__(name: str) -> Any:
    """按需惰性加载依赖 `safe-sql` 或 `agent-runtime` 的导出组件。"""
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
    "ExportArtifactMeta",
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
    "InMemoryTabularExportWriter",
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
    "TabularExportWriter",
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
