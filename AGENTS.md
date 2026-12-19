# AGENTS.md — agent-plugins

本仓库属于 `TidaltoLabs/agent-kit` 生态的 **L2 官方可插拔能力积木多包仓库**（单仓产出 2 个 PyPI 包）：

1. **双包结构（PEP 420）**：
   - `tidaltolabs-agent-plugins`（根包）：提供 8 个按需业务 extras（`[report,excel,pdf,scheduler,eval,im,gateway,safety]` 及聚合 `[all]`），顶层零 `agent-runtime` / `agent-eval` 硬依赖；
   - `tidaltolabs-agent-eval`（`packages/agent-eval`）：独立评测与 AST 边界扫描包（零 `agent-runtime` 硬依赖），供 CI/开发阶段按需安装。
   - 所有包的 `src/tidaltolabs/` 下严禁放置 `__init__.py`，且各自包目录内保留 `py.typed`。
2. **控制平面正交挂载与横切边界**：
   - 业务插件统一通过 `Capability`、`Hook`、`TransitionListener` 与 `AsyncExecutionHandler` 挂载至 `AgentRuntimeApp`，禁止反向侵入 `agent-core` 内核逻辑；
   - `im` 流式过程卡状态机、`gateway` 网关限流/配额/防抖/指令路由与 `agent-eval` 保持零具体宿主业务耦合；
   - `tidaltolabs.agent_plugins.eval` 与 `tidaltolabs.agent_plugins.hitl_confirm`（`HitlDraftStore` / `RedisHitlDraftStore` 已下沉 `tidaltolabs.agent_runtime.hitl_store`）兼容转发垫片在 `1.x` 周期内保持零报错兼容。
3. **跨生态协作**：图表与结构图校验复用 PyPI `tidaltolabs-markdown-echarts>=0.8.1,<1.0` / `tidaltolabs-markdown-mermaid>=0.8.1,<1.0`，PDF 打印底层委托 `tidaltolabs-morphdoc>=0.8.1,<1.0` 并对接 `TidaltoLabs/morphdoc-server` 服务契约。
4. **版本号映射**：正式版 Git Tag `vX.Y.Z` 对应 `X.Y.Z`；预发布 Git Tag `vX.Y.Z-beta.N` / `vX.Y.Z-rc.N` 对应 PEP 440 `X.Y.ZbN` / `X.Y.ZrcN`。全仓 2 包严格锁步统一版本号。
5. **验证命令**：
   - `uv run --extra dev ruff check .`
   - `uv run --extra dev mypy src tests && (cd packages/agent-eval && uv run --extra dev mypy src tests)`
   - `uv run --extra dev pytest --cov=tidaltolabs.agent_plugins --cov-fail-under=85 -q`
   - `uv run --extra dev pytest packages/agent-eval/tests -q`
