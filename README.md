# TidaltoLabs Agent Plugins (`tidaltolabs-agent-plugins`)

> 基于 `agent-core` 与 `agent-runtime`「扩展点 / 决策点 / 执行点」契约打造的五大官方可插拔能力积木，支持按 extras 按需安装。

---

## 安装

```bash
# 按能力模块按需安装
pip install "tidaltolabs-agent-plugins[report,pdf]"
pip install "tidaltolabs-agent-plugins[excel,scheduler,eval]"

# 一次性安装全部官方能力积木依赖
pip install "tidaltolabs-agent-plugins[all]"
```

## 五大官方能力积木清单

| Extra / 子模块 | 核心类与挂载机制 | 职责说明 |
| --- | --- | --- |
| `report` | `ReportCapability`、`DeepReportExecutor`、`ReportFastRouteHook`、`SingleReportPerTurnGateHook` | 4 阶段深度专项报告流水线、ECharts/Mermaid 围栏保护、快车道直派与单轮防重门禁 |
| `excel` | `ExcelExportCapability`、`ExcelExportExecutor`、`StreamingCoverageProfiler` | 基于 `XlsxWriter` (`constant_memory=True`) 的双 Sheet 流式导出（明细 + 覆盖率与字段画像）与公式注入防护 |
| `pdf` | `PdfCapability`、`PdfRenderClient`、`PdfExportExecutor` | 底层委托 `tidaltolabs-morphdoc`，对接 `TidaltoLabs/morphdoc-server` 执行同源分页 PDF 排版渲染 |
| `scheduler` | `SchedulerCapability`、`build_headless_schedule_trigger` | 定时任务管理与 `APPROVAL_REQUIRED` HITL 审批门禁，到期由 `ScheduleRunner` 无头触发执行 |
| `eval` | `GoldenEvalRunner`、`RemoteSseEvalRunner`、`DecisionTelemetryProbe` | 本地/远端黄金评测用例回放、17 类 SSE 断言、前缀缓存与 System 1 决策遥测画像对比 |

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
    ExcelExportCapability,
    PdfCapability,
    PdfRenderClient,
    ReportCapability,
    SchedulerCapability,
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

pdf_client = PdfRenderClient("http://report-pdf-service:3000")
app.register_capability(ReportCapability(pdf_client=pdf_client))
app.register_capability(PdfCapability(pdf_client=pdf_client))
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

## 校验

```bash
uv run --extra dev ruff check .
uv run --extra dev mypy src tests
uv run --extra dev pytest --cov=tidaltolabs.agent_plugins --cov-report=term-missing --cov-fail-under=85 -q
```
