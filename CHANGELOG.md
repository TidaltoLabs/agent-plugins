# Changelog

所有重要变更都将记录在本文件中。格式遵循 Keep a Changelog。

## [0.5.0] - 2026-12-11

### Added & Changed
- `[excel]`：将双 Sheet 流式专业导出与丰富字段分布/周期覆盖画像下沉为通用底座：
  - 新增 `RichCoverageProfiler`：单趟流式 O(1) 内存采集日期周期范围（`period_coverage`）、低基数分类维度 Top-5 分布（`dimension_distributions`）、字段完整性（`column_completeness`）与自适应列宽，`build_summary()` 输出标准覆盖摘要字典；
  - 新增 `StreamingDualSheetWorkbookWriter`：基于 `XlsxWriter` (`constant_memory=True`, `strings_to_formulas=False`) 写入 `数据明细` 与 `数据说明与覆盖摘要` 四段式专业双 Sheet `.xlsx` 文件，内置脱敏列头标注、ID 防丢精与 `abort()` 异常清理；
  - 新增 `build_timestamped_export_filename()` 并在 `normalize_excel_cell()` 与 `StreamingDualSheetWorkbookWriter` 支持 `escape_formulas` 开关（兼顾 CSV 防注入转义与 `strings_to_formulas=False` 原文保真场景）。

## [0.4.0] - 2026-12-11

### Changed
- 核心依赖升级对齐 `tidaltolabs-agent-protocol>=0.4.0`、`tidaltolabs-agent-core>=0.5.0` 与 `tidaltolabs-agent-runtime>=0.4.0`；
- 全栈装配集成测试新增 `InMemoryAuditStore` 审计落库与 `TurnSnapshot` 持久化快照联合校验，验证与控制平面扩展能力端到端兼容。

## [0.3.0] - 2026-12-11

### Changed & Added
- 核心依赖升级对齐 `tidaltolabs-agent-protocol>=0.3.0`、`tidaltolabs-agent-core>=0.4.0` 与 `tidaltolabs-agent-runtime>=0.3.0`；
- `[pdf]`：`PdfRenderClient` 底层重构为直接委托 `tidaltolabs.morphdoc.MorphdocClient`（可选依赖 `tidaltolabs-morphdoc>=0.1.0`），保持全部公开契约与 `PDF_*` 错误码向后兼容；
- `[excel]`：新增 `ColumnCoverageProfile` 与单遍流式画像器 `StreamingCoverageProfiler`，`ExcelExportExecutor` 升级为基于 `XlsxWriter` (`constant_memory=True`) 的双 Sheet（明细 + 数据覆盖率与字段画像）流式导出；
- `[eval]`：新增面向远端 SSE 服务端的并发评测器 `RemoteSseEvalRunner` 与 `DecisionTelemetryProbe` / `TelemetrySummary` 遥测对比探针。

## [0.2.0] - 2026-12-11

### Changed & Added
- `[pdf]`：升级 `PdfRenderClient` 全面对齐 `morphdoc-server v0.5.0` HTTP 契约（`/health/ready`、`/api/v1/themes` 白名单过滤与 `pageDefaults.margins -> defaultMargins` 归一化、`/api/v1/render/preview-html`、`/api/v1/render/pdf` 强 `%PDF-` 魔数校验、响应头页数提取、400/413/429/504/503 精确异常映射与并发信号量控制），新增导出 `DEFAULT_MARGINS`、`ReportThemeSummary`、`RenderedPreviewHtml`、`RenderedPdf` 与 `normalize_pdf_filename`。
- `[excel]`：新增并导出零 `openpyxl` 依赖的通用安全原语 `display_width`、`normalize_excel_cell`（长整型/前导零防丢精、NaN 清洗与公式转义）及 `sanitize_export_filename`；同步依赖升级至 `tidaltolabs-agent-llm>=0.2.0` 与 `tidaltolabs-agent-core>=0.2.0`。

## [0.1.0] - 2026-12-10

### Added
- `[pdf]`：`PdfRenderClient`、`PdfExportExecutor` 与 `PdfCapability`，对接同源分页 PDF 服务渲染导出。
- `[report]`：`ReportCapability`、`DeepReportExecutor`、`ReportFastRouteHook`、`SingleReportPerTurnGateHook`，实现 4 阶段无业务硬编码报告流水线及 `markdown-echarts`/`markdown-mermaid` 校验保护。
- `[excel]`：`ExcelExportCapability`、`ExcelExportExecutor` 与 `sanitize_spreadsheet_cell`，支持流式分组导出及防公式注入清洗。
- `[scheduler]`：`SchedulerCapability` 与 `build_headless_schedule_trigger`，内置高风险创建/启停 HITL 审批联动与定时无头触发。
- `[eval]`：`GoldenEvalRunner`、`EvalCase`、`EvalSuiteReport`，支持黄金用例批量回放评测、缓存命中与 P95 延时统计及失败复盘报告。
