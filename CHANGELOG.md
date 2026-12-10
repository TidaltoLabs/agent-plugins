# Changelog

所有重要变更都将记录在本文件中。格式遵循 Keep a Changelog。

## [0.1.0] - 2026-12-10

### Added
- `[pdf]`：`PdfRenderClient`、`PdfExportExecutor` 与 `PdfCapability`，对接同源分页 PDF 服务渲染导出。
- `[report]`：`ReportCapability`、`DeepReportExecutor`、`ReportFastRouteHook`、`SingleReportPerTurnGateHook`，实现 4 阶段无业务硬编码报告流水线及 `markdown-echarts`/`markdown-mermaid` 校验保护。
- `[excel]`：`ExcelExportCapability`、`ExcelExportExecutor` 与 `sanitize_spreadsheet_cell`，支持流式分组导出及防公式注入清洗。
- `[scheduler]`：`SchedulerCapability` 与 `build_headless_schedule_trigger`，内置高风险创建/启停 HITL 审批联动与定时无头触发。
- `[eval]`：`GoldenEvalRunner`、`EvalCase`、`EvalSuiteReport`，支持黄金用例批量回放评测、缓存命中与 P95 延时统计及失败复盘报告。
