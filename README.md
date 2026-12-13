# TidaltoLabs Agent Plugins (`tidaltolabs-agent-plugins`)

> 基于 `agent-core`、`agent-runtime` 与 `agent-llm` 契约打造的 **八大官方可插拔能力积木**，支持按 extras 按需安装，零侵入挂载至水平触发控制平面。

---

## 安装

当前稳定线为 `0.7.0`，`v1.0.0-beta.1` 已作为 PEP 440 预发布版（`1.0.0b1`）上线 PyPI（依赖 `agent-protocol>=1.0.0b1`、`agent-llm>=1.0.0b1`、`agent-core>=1.0.0b1`、`agent-runtime>=1.0.0b1`）：

```bash
# 按能力模块按需安装（1.0.0b1 预发布版）
pip install "tidaltolabs-agent-plugins[report,pdf]==1.0.0b1"
pip install "tidaltolabs-agent-plugins[excel,scheduler,eval]==1.0.0b1"
pip install "tidaltolabs-agent-plugins[im,gateway,safety]==1.0.0b1"

# 一次性安装全部 8 大官方能力积木依赖
pip install "tidaltolabs-agent-plugins[all]==1.0.0b1"
```

## 八大官方能力积木清单

| Extra / 子模块 | 核心类与挂载机制 | 职责说明 |
| --- | --- | --- |
| `report` | `ReportCapability`、`DeepReportExecutor`、`ReportFastRouteHook`、`SingleReportPerTurnGateHook`、`sanitize_report_markdown` | 4 阶段深度专项报告流水线、ECharts/Mermaid 围栏保护、快车道直派与单轮防重门禁 |
| `excel` | `ExcelExportCapability`、`ExcelExportExecutor`、`StreamingDualSheetWorkbookWriter`、`RichCoverageProfiler`、`StreamingCoverageProfiler`、`TabularBatchFetcher`、`normalize_excel_cell`、`sanitize_spreadsheet_cell`、`sanitize_export_filename`、`build_timestamped_export_filename` | 基于 `XlsxWriter` (`constant_memory=True`) 的双 Sheet 流式导出（明细 + 覆盖率与字段画像）与公式注入防护 |
| `pdf` | `PdfCapability`、`PdfRenderClient`、`PdfExportExecutor`、`normalize_pdf_filename` | 底层委托 `tidaltolabs-morphdoc`，对接 `TidaltoLabs/morphdoc-server` 执行同源分页 PDF 排版渲染 |
| `scheduler` | `SchedulerCapability`、`build_headless_schedule_trigger` | 定时任务管理与 `APPROVAL_REQUIRED` HITL 审批门禁，到期由 `ScheduleRunner` 无头触发执行 |
| `eval` | `GoldenEvalRunner`、`RemoteSseEvalRunner`、`EvalRuleEngine`、`LlmReplyJudge`、`make_agent_llm_judge_call`、`DecisionTraceCollector`、`KernelBoundaryGuard`、`CoverageGuard`、`DecisionTelemetryProbe`、`build_eval_baseline`/`diff_eval_baselines` | 本地/远端黄金回放、18 类 SSE v1 规则断言、LLM 评审与基线 Diff、作为 `TransitionListener` 采集状态跃迁的分支追踪收集器，以及 AST 内核零业务名扫描守卫 |
| `im` | `ThrottledCardStreamSink`、`FeishuProcessCardRenderer`、`ProcessCardRenderer`、`build_feishu_*_card`、`deliver_final_card_reply`、`split_markdown_for_cards`、`escape_feishu_markdown`/`neutralize_card_contents`/`neutralize_mention_tags` | 通用延迟建卡 + 节流 PATCH + `×N` 目的折叠 + HITL 强制刷新流式过程卡状态机（内置飞书 Schema 2.0 渲染器） |
| `gateway` | `SlashCommandRouterHook`（`CommandSpec`/`CommandHandler`）、`DailyTurnQuotaGuard`（`RedisQuotaStoreAdapter`/`InMemoryQuotaStore`）、`LoopAwareConcurrencyGate`、`SessionDebounceBatcher`、`InFlightRegistry`、`MonotonicWatermarkStore`、`TurnClaimHeartbeat`、`BoundedTtlCache`（`read_cgroup_memory_ratio`） | 声明式斜杠指令路由 Hook、Redis 幂等日配额与进程并发闸、去抖批处理/在途心跳收尾，以及 Linux cgroup 内存水位感知 TTL/LRU 缓存 |
| `safety` | `SafetyCapability`、`TwoStageSafetyGuardHook`、`AhoCorasickMatcher`、`normalize_for_safety`、`SemanticSafetyRechecker`、`SafetyCheckResult` | 两阶段入站内容安全闸：Unicode NFKC/零宽混淆归一化 + 纯标准库 Aho-Corasick 扫描 + 基于 `agent_llm.run_judgment` 的 `fail_closed` 语义复核 |

## 一站式搭积木装配示例

```python
from tidaltolabs.agent_core import (
    AgentRuntimeApp,
    ModeSpec,
    RiskApprovalBeforeToolHook,
    StandardRiskPolicy,
)
from tidaltolabs.agent_llm import LlmRouter
from tidaltolabs.agent_runtime import (
    AgentSessionService,
    InMemoryArtifactStore,
    InMemoryConversationStore,
    InMemoryRunBroker,
    InMemoryScheduleStore,
    InMemoryTaskLedgerStore,
)
from tidaltolabs.agent_plugins import (
    AhoCorasickMatcher,
    CommandSpec,
    DecisionTraceCollector,
    ExcelExportCapability,
    PdfCapability,
    PdfRenderClient,
    ReportCapability,
    SafetyCapability,
    SchedulerCapability,
    SlashCommandRouterHook,
    TwoStageSafetyGuardHook,
)

app = AgentRuntimeApp(llm=LlmRouter.from_file("llm.yaml"))
app.register_mode(
    ModeSpec(
        name="assistant",
        system_prompt="你是企业智能分析助手。",
        risk_policy=StandardRiskPolicy(),
    )
)
app.register_hook(RiskApprovalBeforeToolHook())
app.register_hook(
    SlashCommandRouterHook([CommandSpec(name="ping", handler=lambda a, _t, _m, _c: f"pong:{a or 'ok'}")])
)

# 挂载两阶段入站安全闸与水平触发状态机跃迁追踪器
app.register_capability(SafetyCapability(TwoStageSafetyGuardHook(AhoCorasickMatcher(["违规词"]))))
trace_collector = DecisionTraceCollector()
app.add_transition_listener(trace_collector)

pdf_client = PdfRenderClient("http://morphdoc-server:3000")
app.register_capability(ReportCapability(pdf_client=pdf_client))
app.register_capability(PdfCapability(pdf_client=pdf_client))
# my_tabular_fetcher 需实现 TabularBatchFetcher 协议
app.register_capability(ExcelExportCapability(fetcher=my_tabular_fetcher))
app.register_capability(SchedulerCapability(schedule_store=InMemoryScheduleStore()))

service = AgentSessionService(
    app=app,
    broker=InMemoryRunBroker(),
    conversations=InMemoryConversationStore(),
    task_ledger=InMemoryTaskLedgerStore(),
    artifacts=InMemoryArtifactStore(),
)
```

## 跨包接缝契约

| 对接包 | 接缝边界与不变量 |
| --- | --- |
| `agent-core` | `Capability` 通过 `app.register_capability(...)` 注册工具与 Hook；`SlashCommandRouterHook` 实现 `TurnRouterHook`；`TwoStageSafetyGuardHook` 实现 `PreTurnGuardHook`；`DecisionTraceCollector` 实现 `TransitionListener`（经 `app.add_transition_listener(...)` 自动采样 `phase_transition`）；`KernelBoundaryGuard` 守护宿主内核源码不泄漏业务工具名 |
| `agent-llm` | `[safety]` 的 `SemanticSafetyRechecker` 复用 `run_judgment(..., failure_policy="fail_closed")`；`[report]`、`[eval]` 复用 `LlmRouter` |
| `agent-runtime` | `[scheduler]` 对接 `ScheduleStore`/`ScheduleRunner`；`[report]`/`[pdf]`/`[excel]` 的异步产物遵循 `AsyncExecutionHandler` 归档进 `ArtifactStore` |
| `markdown-kit` | `[report]` 依赖 `tidaltolabs-markdown-echarts` 与 `tidaltolabs-markdown-mermaid`；`[pdf]` 底层委托 `tidaltolabs-morphdoc`（对接 `TidaltoLabs/morphdoc-server`） |

## 校验

```bash
uv run --extra dev ruff check .
uv run --extra dev mypy src tests
uv run --extra dev pytest --cov=tidaltolabs.agent_plugins --cov-report=term-missing --cov-fail-under=85 -q
```