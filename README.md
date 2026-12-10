# TidaltoLabs Agent Plugins (`tidaltolabs-agent-plugins`)

> 基于 `agent-core` 与 `agent-runtime` 扩展点/决策点/执行点装配的五大官方可插拔能力积木（按 extras 按需安装）。

## 积木模块清单

| Extra / 子模块 | 核心类与能力 |
| --- | --- |
| `report` | `ReportCapability`（4 阶段报告流水线、图表围栏与 Mermaid 引号保护、单轮单任务防重守卫） |
| `excel` | `ExcelExportCapability`（`openpyxl` `write_only` 流式导出、行数阈值守护、电子表格公式注入转义） |
| `pdf` | `PdfCapability` / `PdfRenderClient`（对接 `paging-pdf` 同源分页渲染 `POST /render`） |
| `scheduler` | `SchedulerCapability` / `build_headless_schedule_trigger`（`APPROVAL_REQUIRED` 触发 HITL 审批建任务 + 无头调度） |
| `eval` | `GoldenEvalRunner`（黄金评测回放、工具与终态断言、缓存命中与失败证据报告） |

## 校验

```bash
uv run --extra dev ruff check .
uv run --extra dev mypy src tests
uv run --extra dev pytest --cov=tidaltolabs.agent_plugins --cov-report=term-missing --cov-fail-under=85 -q
```
