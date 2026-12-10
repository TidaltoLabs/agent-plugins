"""TidaltoLabs Agent Plugins（五大官方可插拔能力积木统一导出入口）。"""

from tidaltolabs.agent_plugins.eval import (
    EvalCase,
    EvalCaseResult,
    EvalSuiteReport,
    GoldenEvalRunner,
)
from tidaltolabs.agent_plugins.excel import (
    ExcelExportCapability,
    ExcelExportExecutor,
    TabularBatchFetcher,
    sanitize_spreadsheet_cell,
)
from tidaltolabs.agent_plugins.pdf import (
    PdfCapability,
    PdfExportExecutor,
    PdfRenderClient,
    PdfRenderRequest,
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

__version__ = "0.1.0"

__all__ = [
    "__version__",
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
    "ReportCapability",
    "ReportFastRouteHook",
    "SchedulerCapability",
    "SingleReportPerTurnGateHook",
    "TabularBatchFetcher",
    "build_headless_schedule_trigger",
    "sanitize_report_markdown",
    "sanitize_spreadsheet_cell",
]
