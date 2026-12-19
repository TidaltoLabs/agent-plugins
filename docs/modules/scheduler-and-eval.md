# 定时调度与全链路自动化评测 (`scheduler` & `eval`)

> **包路径说明**：自 `v1.0.0` 起，评测套件已拆分为独立包 **`tidaltolabs-agent-eval`**（导入路径 `tidaltolabs.agent_eval`，零 `agent-runtime` 硬依赖），原 `tidaltolabs.agent_plugins.eval` 在 `1.x` 周期保留为兼容转发垫片。

本手册介绍无头定时执行插件以及覆盖单元规则、LLM 裁判、异步多轮产物校验、基线回归比对和 AST 架构边界扫描的 `eval` 全家桶。

---

## 1. 无头定时调度 (`scheduler`)

- **`SchedulerCapability(schedule_store, *, default_interval_seconds=3600, modes=())`**：向 Mode 挂载创建/列出/启停定时任务的工具，针对写操作强制触发 HITL 审批门禁（防止 AI 私自注册无限定时扣费任务）。
- **`build_headless_schedule_trigger(app: AgentRuntimeApp, *, conversations: ConversationStore | None = None) -> JobTriggerFn`**：对接 `agent_runtime.ScheduleRunner`，在后台到期时刻构造虚拟系统触发消息运行 `app.run_turn()`，并将执行结果可选追加入目标历史会话中。

---

## 2. 全链路自动化评测套件 (`eval`)

### 2.1 四大核心执行器与规则引擎

| 组件 | 构造函数 / 用法要点 | 适用场景 |
|---|---|---|
| `GoldenEvalRunner` | `(app: AgentRuntimeApp, *, concurrency=4, rule_engine=None, judge=None, trace_collector=None, judge_timeout_seconds=30.0)` | 进程内直连 `AgentRuntimeApp` 批量回放 `EvalCase` |
| `RemoteSseEvalRunner` | `(base_url, *, stream_path='/runs/stream', headers=None, concurrency=4, timeout_seconds=60.0, ...)` | 对真实部署或测试环境的 `agent-runtime` HTTP SSE 端点执行黑盒压测/回归 |
| `AsyncMultiTurnEvalRunner` | `(transport: InProcessRuntimeEvalTransport \| RemoteHttpSseEvalTransport, *, concurrency=2)` | 驱动多轮会话、模拟提交 `hitl_responses`、追踪异步后台任务完成并校验证物内容（`AsyncEvalCase`） |
| `EvalRuleEngine` | `(meta_tools=DEFAULT_META_TOOLS, ref_resolver=None, default_trace_expect=None)` | 区分致命硬断言（`hard_failures`）与柔措辞建议（`lexical_failures`，`LEXICAL_PREFIX = '措辞：'`） |

### 2.2 四类内置交付物校验器 (`eval/artifacts.py`)

- `XlsxArtifactValidator(*, expected_sheets=(), min_data_rows=0, check_formula_injection=True, required_substrings=(), forbidden_substrings=())`
- `MarkdownReportValidator(*, min_chars=1, min_headings=0, min_echarts=0, min_mermaid=0, forbid_intercept_comments=True, ...)`
- `PdfArtifactValidator(*, min_bytes=128, min_pages=1)`
- `PreviewHtmlValidator(*, forbid_loopback_assets=True, ...)`

### 2.3 LLM 回复评审与基线对比 (`eval/judge.py`, `eval/compare.py`)

- `LlmReplyJudge(make_agent_llm_judge_call(router, slot='chat.judge'), judge_model=...)`：默认从 `relevance`（切题）等维度（`DEFAULT_JUDGE_DIMENSIONS`，Prompt 版本 `JUDGE_PROMPT_VERSION = 'v2'`）打 1–5 分并携带 `judge_prompt_sha` 防提示漂移。
- `build_eval_baseline` / `suite_report_to_baseline` / `diff_eval_baselines(..., threshold=0.34)` / `render_baseline_diff_markdown`：生成 `BASELINE_SCHEMA_VERSION = 1` 的 JSON 基线，检测缓存命中可疑耗时（`DEFAULT_CACHE_SUSPECT_SECONDS = 1.0`）并输出 CI Diff 报告。

### 2.4 状态机追踪与工程红线扫描 (`eval/trace.py`, `eval/boundary.py`, `eval/coverage.py`)

- **`DecisionTraceCollector`**：实现 `agent_core.TransitionListener`，自动订阅全量 12 态跃迁与手动 `branch(run_id, at, took)` 决策分支（自动隔离主链路与 `subagent_id`）。
- **`KernelBoundaryGuard`**：使用 AST 扫描内核代码目录（`scan_directory(kernel_dir)`），强制拦截任何业务特定工具名或提示词硬编码泄漏进通用内核（零宽容架构纪律门禁）。
- **`CoverageGuard` & `DecisionTelemetryProbe`**：统计工具用例覆盖度（区分强断言与弱断言 `WEAK_TOOL_LIST_KEYS`），并汇总 `DecisionTelemetry` 下的 `system1_ready_pct`、`guard_source_counts` 与 `breaker_tripped_count`。
