"""TidaltoLabs Agent Plugins（五大官方可插拔能力积木统一导出入口）。"""

from tidaltolabs.agent_plugins.eval import (
    DecisionTelemetryProbe,
    EvalCase,
    EvalCaseResult,
    EvalSuiteReport,
    GoldenEvalRunner,
    RemoteSseEvalRunner,
    TelemetrySummary,
)
from tidaltolabs.agent_plugins.excel import (
    ColumnCoverageProfile,
    ExcelExportCapability,
    ExcelExportExecutor,
    StreamingCoverageProfiler,
    TabularBatchFetcher,
    display_width,
    normalize_excel_cell,
    sanitize_export_filename,
    sanitize_spreadsheet_cell,
)
from tidaltolabs.agent_plugins.pdf import (
    DEFAULT_MARGINS,
    PdfCapability,
    PdfExportExecutor,
    PdfRenderClient,
    PdfRenderRequest,
    RenderedPdf,
    RenderedPreviewHtml,
    ReportThemeSummary,
    normalize_pdf_filename,
)
from tidaltolabs.agent_plugins.report import (
    DeepReportExecutor,
    EvidenceCollectorFn,
    ReportCapability,
    ReportFastRouteHook,
    SingleReportPerTurnGateHook,
    sanitize_report_markdown,
)
from tidaltolabs.agent_plugins.scheduler import (
    SchedulerCapability,
    build_headless_schedule_trigger,
)

__version__ = "0.4.0"

__all__ = [
    "__version__",
    "ColumnCoverageProfile",
    "DEFAULT_MARGINS",
    "DecisionTelemetryProbe",
    "DeepReportExecutor",
    "EvalCase",
    "EvalCaseResult",
    "EvalSuiteReport",
    "EvidenceCollectorFn",
    "ExcelExportCapability",
    "ExcelExportExecutor",
    "GoldenEvalRunner",
    "PdfCapability",
    "PdfExportExecutor",
    "PdfRenderClient",
    "PdfRenderRequest",
    "RemoteSseEvalRunner",
    "RenderedPdf",
    "RenderedPreviewHtml",
    "ReportCapability",
    "ReportFastRouteHook",
    "ReportThemeSummary",
    "SchedulerCapability",
    "SingleReportPerTurnGateHook",
    "StreamingCoverageProfiler",
    "TabularBatchFetcher",
    "TelemetrySummary",
    "build_headless_schedule_trigger",
    "display_width",
    "normalize_excel_cell",
    "normalize_pdf_filename",
    "sanitize_export_filename",
    "sanitize_report_markdown",
    "sanitize_spreadsheet_cell",
]
