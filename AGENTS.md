# AGENTS.md — agent-plugins

本仓库属于 `TidaltoLabs/agent-kit` 生态的 **L2 官方可插拔能力积木仓**（`tidaltolabs-agent-plugins`）：

1. **命名空间规范（PEP 420）**：`src/tidaltolabs/` 下严禁放置 `__init__.py`，仅在 `src/tidaltolabs/agent_plugins/` 下组织模块。
2. **控制平面正交挂载**：插件统一通过 `Capability` 与 `AsyncExecutionHandler` 注册到 `AgentRuntimeApp`，禁止反向侵入 `agent-core` 内核逻辑。
3. **跨生态协作**：图表与结构图校验复用 PyPI `tidaltolabs-markdown-echarts` / `tidaltolabs-markdown-mermaid`，PDF 打印对接 `TidaltoLabs/paging-pdf` 服务契约，不在本仓复制渲染引擎源码。
4. **验证命令**：
   - `uv run --extra dev ruff check .`
   - `uv run --extra dev mypy src tests`
   - `uv run --extra dev pytest --cov=tidaltolabs.agent_plugins --cov-fail-under=85 -q`
