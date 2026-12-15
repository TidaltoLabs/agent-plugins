# TidaltoLabs Agent Plugins (`tidaltolabs-agent-plugins`)

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

`TidaltoLabs/agent-kit` 的 **L2 官方可插拔能力积木仓**（PEP 420 原生命名空间包 `tidaltolabs.agent_plugins`，当前基准版本 `1.0.0b8`），围绕 `agent-core` / `agent-runtime` / `agent-llm` 提供 **8 个业务 extras** 与**通用多轮 HITL 确认骨架（`hitl_confirm`）**，支持按需局部安装、零侵入挂载。

## 能力积木全景图

```mermaid
flowchart TB
    Core["agent-core (AgentRuntimeApp / Hook / AsyncExecutionHandler)"]
    RT["agent-runtime (AsyncJobManager / Redis / ScheduleStore)"]
    MD["tidaltolabs-morphdoc>=0.1.1 (PDF / HTML 分页预览)"]

    Core --> Hitl["hitl_confirm (通用多轮 confirm/revise/cancel + RedisHitlDraftStore)"]
    Core --> Excel["[excel] 流式双 Sheet + 大表自动分片 chunker + 粒度候选防抢跑"]
    Core --> Report["[report] 4 阶段专项报告 + CommonMark 围栏后处理 + 单轮防重"]
    Core --> Pdf["[pdf] PdfRenderClient (locked_theme + loopback 清洗)"]
    Pdf --> MD
    Core --> Safety["[safety] 两阶段 NFKD + AhoCorasick + LLM 语义复核"]
    Core --> Gw["[gateway] 斜杠命令 / 日配额 Reconciler / 并发闸 / 去抖心跳 / cgroup 缓存"]
    Core --> Im["[im] 流式延迟建卡 + 节流 PATCH + 飞书 Card 2.0 渲染与安全中和"]
    Core --> Sch["[scheduler] ScheduledJob 审批门禁 + 无头定时触发"]
    Core --> Eval["[eval] 多轮/远程 SSE 黄金评测 + 产物校验 + AST 内核边界扫描 + Trace"]
    Sch --> RT
```

## 安装

当前总仓统一预发布基准为 **`1.0.0b8`**（要求 Python `>=3.11`）：

```bash
# 按业务模块按需安装（1.0.0b8）
uv add --prerelease=allow "tidaltolabs-agent-plugins[report,pdf]==1.0.0b8"
uv add --prerelease=allow "tidaltolabs-agent-plugins[excel,scheduler,eval]==1.0.0b8"
uv add --prerelease=allow "tidaltolabs-agent-plugins[im,gateway,safety]==1.0.0b8"

# 一次性安装全部 8 大 extras 依赖
uv add --prerelease=allow "tidaltolabs-agent-plugins[all]==1.0.0b8"
```

## 八大 extras 与核心骨架概览

| Extra / 子模块 | 核心类与主要函数 | 职责说明 | 分册文档 |
|---|---|---|---|
| **通用 `hitl_confirm`** | `MultiRoundHitlConfirmHook`、`RedisHitlDraftStore`（5-ARGV Lua 原子消费）、`InMemoryHitlDraftStore`、`HitlDraft` | 拦截高风险/耗时导出前确认、`confirm`/`revise`（0-LLM）/ `cancel` 多轮循环与敏感载荷隔离 | [hitl-confirm.md](docs/modules/hitl-confirm.md) |
| **`excel`** | `ExcelExportCapability`、`ExcelExportExecutor`、`StreamingDualSheetWorkbookWriter`、`RichCoverageProfiler`、`DateRangeChunkStrategy`、`KeyPrefixBucketChunkStrategy`、`analyze_plain_select` | `XlsxWriter` (`constant_memory=True`) 多 Sheet 自动拆分、百万行安全分块导出、粒度门禁与公式防注入 | [excel.md](docs/modules/excel.md) |
| **`report` & `pdf`** | `ReportCapability`、`DeepReportExecutor`、`ReportPlanHitlSpec`、`post_process_report_markdown`、`PdfRenderClient`、`PdfCapability`、`PdfExportExecutor` | 4 阶段深度报告（Plan -> Evidence -> Draft -> PostProcess）、CommonMark 分块护栏与 `morphdoc` PDF 渲染 | [report-and-pdf.md](docs/modules/report-and-pdf.md) |
| **`safety` / `gateway` / `im`** | `TwoStageSafetyGuardHook`、`DailyTurnQuotaGuard`、`GatewayQuotaReconciler`、`SlashCommandRouterHook`、`SessionDebounceBatcher`、`ThrottledCardStreamSink`、`FeishuProcessCardRenderer` | 入站安全两级闸（NFKD 归一化）、Redis 配额调谐、去抖心跳与 cgroup 水位缓存、飞书流式过程卡片 | [safety-gateway-im.md](docs/modules/safety-gateway-im.md) |
| **`scheduler` & `eval`** | `SchedulerCapability`、`GoldenEvalRunner`、`RemoteSseEvalRunner`、`AsyncMultiTurnEvalRunner`、`EvalRuleEngine`、`LlmReplyJudge`、`DecisionTraceCollector`、`KernelBoundaryGuard`、`CoverageGuard` | 定时任务管理与无头执行；同步/异步黄金评测、LLM 裁判、基线 Diff、产物校验及内核纯洁度 AST 扫描 | [scheduler-and-eval.md](docs/modules/scheduler-and-eval.md) |

## 一站式最小装配示例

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
app.register_mode(ModeSpec(name="assistant", system_prompt="你是企业智能分析助手。", risk_policy=StandardRiskPolicy()))
app.register_hook(RiskApprovalBeforeToolHook())
app.register_hook(SlashCommandRouterHook([CommandSpec(name="ping", handler=lambda a, _t, _m, _c: f"pong:{a or 'ok'}")]))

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

## 文档导航

- [多轮 HITL 确认骨架 (`hitl_confirm`)](docs/modules/hitl-confirm.md)
- [Excel 流式导出、分块查询与粒度护栏 (`excel`)](docs/modules/excel.md)
- [深度专项报告、后处理与 PDF 渲染 (`report` & `pdf`)](docs/modules/report-and-pdf.md)
- [安全审查、网关治理与 IM 流式卡片 (`safety` / `gateway` / `im`)](docs/modules/safety-gateway-im.md)
- [定时调度与全链路评测套件 (`scheduler` & `eval`)](docs/modules/scheduler-and-eval.md)
- [跨仓对接与集成契约](docs/integration.md)

## 本地验证

```bash
uv run --extra dev --extra all ruff check .
uv run --extra dev --extra all mypy src tests
uv run --extra dev --extra all pytest --cov=tidaltolabs.agent_plugins --cov-fail-under=85 -q
```

## 开源协议

[Apache-2.0](LICENSE)
