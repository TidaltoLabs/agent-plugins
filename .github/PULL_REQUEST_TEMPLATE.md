## 变更摘要

- 请简述本次 PR 解决的问题、涉及的子包（`tidaltolabs-agent-plugins` / `tidaltolabs-agent-eval`）及主要行为变化。

## 架构与契约检查清单

- [ ] **O6 零硬耦合与依赖边界**：`tidaltolabs-agent-eval` 保持零 `agent-runtime` 硬依赖；`tidaltolabs-agent-plugins` 未向顶层 `dependencies` 引入 `agent-runtime` / `agent-eval` / `safe-sql` 等可选重依赖。
- [ ] **非 runtime 子包零渗漏**：独立导入 `im`、`safety`、`gateway`、`egress`、`dispatch`、`excel.config`、`excel.workbook`、`report.postprocess`、`report.config`、`report.executor`、`report.hooks` 后，`sys.modules` 中不含 `tidaltolabs.agent_runtime`。
- [ ] **PEP 420 命名空间规范**：两包 `src/tidaltolabs/` 下均未放置 `__init__.py`，包内保留 `py.typed`。
- [ ] **Profile 与双语装配**：涉及用户可见默认文案的 Hook/执行器/渲染器已支持 `locale` 与 `bind_prompt_catalog(catalog)`（浅拷贝不污染共享实例，默认中文 `1.x` 向后兼容）；涉及 SQL 方言入口已兼容透传 `SafeSqlProfile`。
- [ ] **契约与夹具同步**：若涉及 SSE 事件帧、`evidenceTables`/`metadata`、HITL 或异步任务载荷，已通过 `agent-protocol` 共享黄金夹具回放校验并保持 `1.x` 向后兼容。
- [ ] **文档与变更记录**：涉及公开 API 或行为变化时，已同步更新 docstring（简体中文）与 `CHANGELOG.md`。

## 验证证据

- [ ] `uv run --extra dev ruff check .`
- [ ] `uv run mypy src` 与 `uv run --directory packages/agent-eval mypy src`
- [ ] `uv run pytest -m "not infra" --cov=tidaltolabs.agent_plugins --cov-fail-under=85`
- [ ] `uv run --directory packages/agent-eval pytest --cov=tidaltolabs.agent_eval --cov-fail-under=85`
- [ ] 隔离裸装冒烟校验零 `tidaltolabs.agent_runtime` 渗漏
