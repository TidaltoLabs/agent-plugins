# TidaltoLabs Agent Plugins (`tidaltolabs-agent-plugins`)

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

`TidaltoLabs/agent-kit` 的 **L2 官方可插拔能力积木多包仓库**（PEP 420 原生命名空间包 `tidaltolabs.agent_plugins` + 独立评测包 `tidaltolabs.agent_eval`，当前基线 **`1.0.0`**），提供 **5 个有依赖 extras**（`report`、`excel`、`pdf`、`scheduler`、`eval`）、**零空 extras**、**9 个标准 `entry_points` 插件描述器**及**19 个顶层核心导出符号**，顶层零 `agent-runtime` / `agent-eval` 硬依赖。

## 能力积木全景图

```mermaid
flowchart TB
    Core["agent-core (AgentRuntimeApp / Hook / AsyncExecutionHandler)"]
    RT["agent-runtime (AsyncJobManager / Redis / ScheduleStore / hitl_store)"]
    MD["tidaltolabs-morphdoc>=0.8.1,<1.0 (PDF / HTML 分页预览)"]

    Core --> Hitl["hitl_confirm (通用多轮 confirm/revise/cancel，草案存储位于 agent_runtime.hitl_store)"]
    Core --> Excel["[excel] 流式双 Sheet + 7 方言分块 chunker + Top-N 意图策略"]
    Core --> Report["[report] 4 阶段专项报告 + 单趟 CommonMark 后处理 + 单轮防重"]
    Core --> Pdf["[pdf] PdfRenderClient (locked_theme + loopback 清洗)"]
    Pdf --> MD
    Core --> Safety["safety (核心内置：两阶段 NFKD + O(N) AhoCorasick + 并发语义复核)"]
    Core --> Gw["gateway (核心内置：斜杠命令 / 日配额 Reconciler / 并发闸 / 双池 LRU / BoundedTtlCache)"]
    Core --> Im["im (核心内置：流式延迟建卡 + 节流 PATCH + 飞书 Card 2.0 渲染与安全中和)"]
    Core --> Egress["egress (核心内置：中文语种强约束 / 未完成将来时守卫 / 默认中文回退画像)"]
    Core --> Sch["[scheduler] ScheduledJob 审批门禁 + 无头定时触发 + 配额/更新/删除"]
    Core --> Eval["[eval] 独立包 tidaltolabs-agent-eval (多轮/远程 SSE 评测 + 产物校验 + AST 扫描)"]
    Sch --> RT
```

## 安装

当前正式版基线为 **`1.0.0`**（要求 Python `>=3.10`）：

```bash
# 核心内置模块（im / gateway / safety / egress）零额外 extra
uv add "tidaltolabs-agent-plugins>=1.0.0,<2.0"

# 按需安装含外部依赖的 extras
uv add "tidaltolabs-agent-plugins[report,pdf]>=1.0.0,<2.0"
uv add "tidaltolabs-agent-plugins[excel,scheduler]>=1.0.0,<2.0"

# 开发 / CI 阶段独立安装评测包（也可使用 [eval] extra）
uv add --dev "tidaltolabs-agent-eval>=1.0.0,<2.0"

# 一次性安装全部 extras 依赖
uv add "tidaltolabs-agent-plugins[all]>=1.0.0,<2.0"
```

## 八大 extras 与核心骨架概览

| Extra / 子模块 | 核心类与主要函数 | 职责说明 | 分册文档 |
|---|---|---|---|
| **通用 `hitl_confirm`** | `MultiRoundHitlConfirmHook`、`HitlDraft`、`InMemoryHitlDraftStore`、`RedisHitlDraftStore`（规范路径已下沉 `tidaltolabs.agent_runtime.hitl_store`，原路径 `1.x` 兼容保留） | 拦截高风险/耗时导出前确认、`confirm`/`revise`（0-LLM）/ `cancel` 多轮循环与敏感载荷隔离 | [hitl-confirm.md](docs/modules/hitl-confirm.md) |
| **`excel`** | `ExcelExportCapability`、`ExcelExportExecutor`、`StreamingDualSheetWorkbookWriter`、`RichCoverageProfiler`、`DateRangeChunkStrategy`、`KeyPrefixBucketChunkStrategy`、`analyze_plain_select` | `XlsxWriter` (`constant_memory=True`) 多 Sheet 自动拆分、百万行安全分块导出、粒度门禁与公式防注入 | [excel.md](docs/modules/excel.md) |
| **`report` & `pdf`** | `ReportCapability`、`DeepReportExecutor`、`ReportPlanHitlSpec`、`post_process_report_markdown`、`PdfRenderClient`、`PdfCapability`、`PdfExportExecutor` | 4 阶段深度报告（Plan -> Evidence -> Draft -> PostProcess）、CommonMark 分块护栏与 `morphdoc` PDF 渲染 | [report-and-pdf.md](docs/modules/report-and-pdf.md) |
| **`safety` / `gateway` / `im`** | `TwoStageSafetyGuardHook`、`SemanticSafetyRechecker`、`DailyTurnQuotaGuard`、`BoundedTtlCache`（含 `sliding_ttl` 与 `evict_under_pressure`）、`SlashCommandRouterHook`、`ThrottledCardStreamSink`、`deliver_final_card_reply` | 入站安全两级闸、滑窗语义复核、配额调谐、热配置缓存、飞书流式过程卡与出站中和交付 | [safety-gateway-im.md](docs/modules/safety-gateway-im.md) |
| **`scheduler` & `[eval]`** | `SchedulerCapability`、`GoldenEvalRunner`、`RemoteSseEvalRunner`、`RemoteHttpSseEvalTransport`、`AsyncMultiTurnEvalRunner`、`KernelBoundaryGuard`、`CoverageGuard` | 定时任务管理与无头执行；评测能力已拆分为独立包 `tidaltolabs-agent-eval`（原 `agent_plugins.eval` 在 `1.x` 兼容保留） | [scheduler-and-eval.md](docs/modules/scheduler-and-eval.md) |

## 一站式最小装配示例

```python
from tidaltolabs.agent_core import AgentRuntimeApp, ModeSpec
from tidaltolabs.agent_core.hooks import RiskApprovalBeforeToolHook
from tidaltolabs.agent_core.policy import StandardRiskPolicy
from tidaltolabs.agent_llm import LlmRouter
from tidaltolabs.agent_runtime import (
    AsyncJobManager,
    InMemoryArtifactStore,
    InMemoryConversationStore,
    InMemoryRunBroker,
    InMemoryScheduleStore,
    InMemoryTaskLedgerStore,
    TurnLifecycleCoordinator,
)
from tidaltolabs.agent_plugins import (
    EgressCapability,
    ExcelExportCapability,
    ExcelExportConfig,
    PdfCapability,
    PdfRenderClient,
    ReportCapability,
    ReportPipelineConfig,
    SafetyCapability,
    SchedulerCapability,
    SlashCommandRouterHook,
    discover_plugins,
)
from tidaltolabs.agent_plugins.gateway import CommandSpec
from tidaltolabs.agent_plugins.report import ReportExecutionConfig
from tidaltolabs.agent_plugins.safety import AhoCorasickMatcher, TwoStageSafetyGuardHook

# 通过 entry_points 惰性发现全部 9 个官方插件描述器
plugins = discover_plugins()

app = AgentRuntimeApp(llm=LlmRouter.from_file("llm.yaml"))
app.register_mode(ModeSpec(name="assistant", system_prompt="你是企业智能分析助手。", risk_policy=StandardRiskPolicy()))
app.register_hook(RiskApprovalBeforeToolHook())
app.register_hook(SlashCommandRouterHook([CommandSpec(name="ping", handler=lambda a, _t, _m, _c: f"pong:{a or 'ok'}")]))

app.register_capability(SafetyCapability(TwoStageSafetyGuardHook(AhoCorasickMatcher(["违规词"]))))
app.register_capability(EgressCapability())

pdf_client = PdfRenderClient("http://morphdoc-server:3000")
app.register_capability(ReportCapability(config=ReportPipelineConfig(execution=ReportExecutionConfig(pdf_client=pdf_client))))
app.register_capability(PdfCapability(pdf_client=pdf_client))
# my_tabular_fetcher 需实现 TabularBatchFetcher 协议
app.register_capability(ExcelExportCapability(fetcher=my_tabular_fetcher, config=ExcelExportConfig()))
app.register_capability(SchedulerCapability(schedule_store=InMemoryScheduleStore()))

broker = InMemoryRunBroker()
convs = InMemoryConversationStore()
jobs = AsyncJobManager(
    task_ledger=InMemoryTaskLedgerStore(),
    artifacts=InMemoryArtifactStore(),
    conversations=convs,
    broker=broker,
)
coordinator = TurnLifecycleCoordinator(app=app, broker=broker, history=convs, jobs=jobs)
```

## 文档导航

- [多轮 HITL 确认骨架 (`hitl_confirm`)](docs/modules/hitl-confirm.md)
- [Excel 流式导出、分块查询与粒度护栏 (`excel`)](docs/modules/excel.md)
- [深度专项报告、后处理与 PDF 渲染 (`report` & `pdf`)](docs/modules/report-and-pdf.md)
- [安全审查、网关治理与 IM 流式卡片 (`safety` / `gateway` / `im`)](docs/modules/safety-gateway-im.md)
- [定时调度与全链路评测套件 (`scheduler` & `agent-eval`)](docs/modules/scheduler-and-eval.md)
- [独立评测包 README](packages/agent-eval/README.md)
- [跨仓对接与集成契约](docs/integration.md)

## 本地验证

```bash
uv run --extra dev --extra all ruff check .
uv run --extra dev --extra all mypy src tests
(cd packages/agent-eval && uv run --extra dev mypy src tests)
uv run --extra dev --extra all pytest --cov=tidaltolabs.agent_plugins --cov-fail-under=85 -q
uv run --extra dev pytest packages/agent-eval/tests -q
```

## 开源协议

[Apache-2.0](LICENSE)
