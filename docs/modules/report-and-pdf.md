# 深度专项报告、后处理与 PDF 渲染 (`report` & `pdf`)

本手册覆盖 `agent-plugins[report]` 四阶段研究报告流水线、CommonMark 结构后处理，以及 `agent-plugins[pdf]` 对接 `tidaltolabs-morphdoc`（`tidaltolabs-morphdoc>=0.8.1,<1.0`）的高保真 PDF 导出能力。

---

## 1. 深度专项报告流水线 (`report/pipeline.py`)

```mermaid
flowchart LR
    Req["ReportCapability 工具 / ReportFastRouteHook"] --> Hitl{"require_confirmation?"}
    Hitl -- "是" --> Draft["ReportPlanHitlSpec + MultiRoundHitlConfirmHook (支持 locked_theme / 大纲修订)"]
    Hitl -- "否 / 已确认" --> P1["1. Plan 阶段: 生成章节大纲"]
    P1 --> P2["2. Evidence 阶段: evidence_collector 并发采集数据/图表"]
    P2 --> P3["3. Draft 阶段: 生成 Markdown 正文 + ECharts / Mermaid 围栏"]
    P3 --> P4["4. PostProcess + Optional PDF: 后处理清洗 -> PdfRenderClient 渲染 PDF"]
```

### 1.1 `ReportPlanHitlSpec` 与大纲确认表单

- `prompt_prefix`, `submit_label = '确认大纲并生成报告'`, `custom_input_label`, `custom_input_placeholder`
- `default_theme: str = 'formal-report'`、`theme_options`（默认提供 `formal-report` / `business-brief` / `tech-spec`）
- `allow_theme_selection: bool = True`、`allow_output_format_selection: bool = True`
- **锁定开关（b7/b8 新增）**：
  - `locked_theme: str | None = None`：隐藏或锁定主题下拉选项并强制提交值；
  - `locked_output_format: Literal['markdown', 'pdf'] | None = None`：锁定输出格式（如只允许 `'pdf'`）；
  - `default_output_format: Literal['markdown', 'pdf'] = 'markdown'`
  - `extra_fields: tuple[HitlFormField, ...] = ()`
- 构造辅助：`build_report_confirm_request(draft: HitlDraft, *, spec: ReportPlanHitlSpec | None = None) -> HitlRequestPayload`。

### 1.2 `DeepReportExecutor` 与 `ReportCapability`

- **`DeepReportExecutor` 核心参数**：
  - `chat_slot: str = 'chat.main'`、`evidence_collector: EvidenceCollectorFn | None = None`、`pdf_client: PdfRenderClient | None = None`、`default_theme: str | None = None`
  - 自定义 Prompt 与模型参数：`plan_prompt_builder`、`draft_prompt_builder`、`chat_options_builder`
  - 故障回退：`plan_fallback_on_error: bool | None = None`、`draft_fallback_on_error: bool | None = None`、`fallback_outline_builder`、`stage_timeouts: Mapping[str, float] | None = None`
  - 后处理：`post_process_markdown: PostProcessMarkdownFn | None = None`、`invalid_fence_policy: Literal['comment', 'drop'] = 'comment'`
- **`ReportFastRouteHook`**：匹配关键词（如 `'生成专项报告'`, `'导出深度报告'`）快车道路由；**`SingleReportPerTurnGateHook`**：防止单轮内多次重复派发异步报告任务，或模型口头承诺“报告已加入后台生成”却未真调工具时的 `exit_gate` 强制纠正。
- **`ReportCapability`**：同时集成 `DeepReportExecutor`、`ReportFastRouteHook`、`SingleReportPerTurnGateHook`，并支持注入 `outline_planner`（前置生成大纲交用户审阅）、`draft_enricher`、`on_revise`。

---

## 2. CommonMark 后处理管线 (`report/postprocess.py`)

严格按 CommonMark 词法将正文拆分为 `prose` 与 `fence`（绝不误伤代码围栏内部内容），再执行清洗：

| 函数名 | 精确行为 |
|---|---|
| `split_commonmark_blocks(markdown_text)` | 识别反引号/波浪号围栏及缩进代码块，返回 `list[MarkdownSegment]` |
| `normalize_report_headings_outside_fences(markdown_text)` | 规范围栏外各级 Markdown 标题层级与空白格式 |
| `strip_meta_boilerplate_outside_fences(markdown_text, *, patterns=())` | 清理 LLM 常见客套话/自言自语元信息模板 |
| `repair_markdown_tables_outside_fences(markdown_text)` | 修复表格分隔行缺失或列不对齐问题 |
| `fix_mermaid_fences(markdown_text)` | 修正常见 Mermaid 围栏语法错误（例如中文标签缺失引号、箭头空格损坏） |
| `audit_and_filter_echarts_fences(markdown_text, *, drop_zero_series=True, policy='comment') -> tuple[str, int]` | 使用 `yaml.safe_load` 解析 ` ```echarts ` YAML 围栏，剔除全零无意义图表或非法配置并按 `policy` 注释/删除 |
| `post_process_report_markdown(markdown_text, *, extra_boilerplate_patterns=(), drop_zero_series_echarts=True, invalid_fence_policy='comment', custom_hooks=()) -> str` | 一站式串联上述全部后处理与 `sanitize_report_markdown` 安全校验 |

---

## 3. PDF 排版渲染客户端 (`pdf/client.py`)

`PdfRenderClient` 底层已统一基于 **`tidaltolabs-morphdoc>=0.8.1,<1.0`** 封装，清理了早期自研正则与版本反射：

- **`PdfRenderClient` 构造函数**：
  - `base_url: str`, `*, api_key: str | None = None`, `http_client: httpx.AsyncClient | None = None`, `timeout_seconds: float = 60.0`, `max_concurrency: int | None = None`
  - 主题与排版默认配置：`default_theme: str = 'formal-report'`, `locked_theme: str | None = None`（设置后忽略单次请求的主题覆写，统一锁定）, `default_margins: Mapping[str, str] | None = None`, `default_export_config: Mapping[str, Any] | None = None`
  - 容错与安全清洗：`default_echarts_auto_polish: bool | None = None`, `default_mermaid_auto_fallback: bool | None = None`, `strip_loopback_assets: bool = True`（调用 `tidaltolabs.morphdoc.strip_loopback_assets` 状态机剔除预览 HTML 中可能触发 SSRF/加载挂起的 `127.0.0.1` / `localhost` / `[::1]` 资源引用，且精准跳过 `<script>` / `<pre>` / `<code>` / `<textarea>` 与 HTML 注释）
- **核心方法**：
  - `build_render_payload(request: PdfRenderRequest, *, omit_empty_theme: bool = False, default_ext: str = 'pdf') -> dict[str, Any]`：公开标准请求体构造函数
  - `resolve_effective_theme(request_theme: str | None = None) -> str`
  - `async health_check() -> bool` / `async list_themes(*, allowed_theme_ids=None, fallback_themes=None, timeout_seconds=5.0) -> list[ReportThemeSummary]`
  - `async render_preview_html(request) -> RenderedPreviewHtml` / `async render_pdf_artifact(request) -> RenderedPdf` / `async render_pdf(request) -> bytes`
  - `normalize_pdf_filename(source_file_name, fallback_title=None) -> str`、`DEFAULT_MARGINS`
- **`PdfExportExecutor` & `PdfCapability`**：为会话挂载直接从 Markdown 转导出 `.pdf` 文件的后台工具与执行器。
