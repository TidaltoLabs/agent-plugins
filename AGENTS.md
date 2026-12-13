# AGENTS.md — agent-plugins

本仓库属于 `TidaltoLabs/agent-kit` 生态的 **L2 官方可插拔能力积木仓**（`tidaltolabs-agent-plugins`）：

1. **命名空间规范（PEP 420）**：`src/tidaltolabs/` 下严禁放置 `__init__.py`，仅在 `src/tidaltolabs/agent_plugins/` 下组织模块。
2. **控制平面正交挂载与横切边界**：
   - 业务插件统一通过 `Capability`、`Hook`（`PreTurnGuardHook` / `TurnRouterHook` / `BeforeToolHook` / `AfterToolHook` / `PreExitGateHook`）、`TransitionListener` 与 `AsyncExecutionHandler` 挂载至 `AgentRuntimeApp`，禁止反向侵入 `agent-core` 内核逻辑；
   - `im` 流式过程卡状态机、`gateway` 网关限流/配额/防抖/指令路由与 `eval` 黄金评测/追踪/`KernelBoundaryGuard` 保持零具体宿主业务耦合。
3. **跨生态协作**：图表与结构图校验复用 PyPI `tidaltolabs-markdown-echarts` / `tidaltolabs-markdown-mermaid`，PDF 打印底层委托 `tidaltolabs-morphdoc` 并对接 `TidaltoLabs/morphdoc-server` 服务契约，不在本仓复制渲染引擎源码。
4. **预发布版本号映射**：Git Tag `vX.Y.Z-beta.N` 对应 `pyproject.toml` 与 `__init__.__version__` 中的 PEP 440 格式 `X.Y.ZbN`（如 `1.0.0b1`）。
5. **验证命令**：
   - `uv run --extra dev ruff check .`
   - `uv run --extra dev mypy src tests`
   - `uv run --extra dev pytest --cov=tidaltolabs.agent_plugins --cov-fail-under=85 -q`