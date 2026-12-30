# Changelog

所有重要变更都将记录在本文件中。格式遵循 Keep a Changelog。

## [1.5.1] - 2026-12-30

### 新增与端口解耦
- **`pdf` / `safety` / `excel` / `agent-eval` 四组窄端口协议与内存参考桩**：
  - `pdf`：新增 `PdfRendererPort`、零 `morphdoc`/`httpx` 依赖的 `SimplePdfRenderRequest` 与 `InMemoryPdfRenderer`；`PdfExportExecutor` / `PdfCapability` / `DeepReportExecutor` / `ReportExecutionConfig` 放宽接受端口协议并在缺失 `morphdoc` 时自动回退；`ReportPipeline` / `DeepReportExecutor` 兼容无 `resolve_effective_theme` 的极简实现。
  - `safety`：新增 `LexicalSafetyMatcher`、`SemanticSafetyRecheckerPort`、`InMemoryLexicalMatcher` 与 `StubSemanticSafetyRechecker`；`SafetyCheckResult` 收敛至 `ports.py` 并由 `guard.py` 显式再导出；`SemanticSafetyRechecker.recheck` 支持 `router=None` 兜底与 `context` 参数；`TwoStageSafetyGuardHook` 保留默认复核器 `ctx=None` 词法直拦兼容，外部自定义复核器支持无 `ctx` 复核并按策略兜底且不吞 `CancelledError`。
  - `excel`：新增 `ExportArtifactMeta`、`TabularExportWriter` 与 `InMemoryTabularExportWriter`（零 `agent-runtime` 导入）；`StreamingDualSheetWorkbookWriter` 支持 `BinaryIO`、`write_row` 与 `finalize`（兼容 `close`）；`ExcelExportExecutor` 支持可选 `writer_factory` 并兼容 `finalize`/`close`。
  - `agent-eval`：新增 `SingleTurnEvalOutcome`、`SingleTurnEvalTransport`、`ReplyJudgeProtocol`、`RemoteSseSingleTurnTransport`、`InMemorySingleTurnEvalTransport` 与 `StubReplyJudge`；`RemoteSseEvalRunner` 面向单轮传输窄端口并兼容旧传输；`GoldenEvalRunner` / `RemoteEvalConfig` / `_finalize_case_result` 放宽接受 `ReplyJudgeProtocol`。

### 修复与边界加固（R15）
- **`excel`（P1-4）**：`ExcelExportExecutor.run` 中对 `writer.abort()` 进行 `callable` 校验与异常隔离（记录 warning），防止缺失或抛错掩盖原始异常及跳过 `tmp_path` 清理。
- **`excel`（P1-5）**：`StreamingDualSheetWorkbookWriter.finalize` 探测流字节数时同时捕获 `AttributeError`，兼容无 `tell()`/`seek()` 的只写流。
- **`pdf`（P1-6）**：`fallback_normalize_pdf_filename` 过滤 Unicode `Cc`/`Cf` 控制与 Bidi 字符，源名清洗为空时先回退 `fallback_title`，仍为空再落 `document.pdf`。
- **`agent-eval`（P2-1）**：`RemoteHttpSseEvalTransport` 新增 `base_url` / `stream_path` / `start_run_path` / `stream_run_path` / `run_id_extractor` / `session` 公开只读属性，`RemoteSseSingleTurnTransport` 优先走公开属性消除私有属性穿透，并兼容旧版鸭子类型桩。

### 版本与依赖同步
- 双包（`tidaltolabs-agent-plugins` 与 `tidaltolabs-agent-eval`）及 `__version__` 锁步升版至 `1.5.1`，全部跨仓 `tidaltolabs-agent-*` / `tidaltolabs-safe-sql` 依赖下界统一对齐至 `>=1.5.1,<2.0`（保留 `tidaltolabs-markdown-*` 与 `tidaltolabs-morphdoc` 约束不变），并刷新 `uv.lock`。

## [1.5.0] - 2026-12-30

### 新增与依赖对齐
- **`tidaltolabs-agent-eval`（G3）**：
  - 在 `three_set_gate.py` 新增 `@runtime_checkable` 协议 `HasThreeSetSummaries`（以只读 `@property` 约束 `diag` / `regression` / `holdout`，兼容 frozen/可变 dataclass 与属性对象），并从 `tidaltolabs.agent_eval` 顶层导出。
  - 在 `ThreeSetGate` 新增 `evaluate_three_sets(baseline, candidate)` 便捷方法，运行时校验 `HasThreeSetSummaries` 协议（不满足时抛出 `TypeError`）并直接委托 `evaluate()`。
  - 补充回归单测覆盖 frozen/可变 dataclass、`SimpleNamespace`、`pass_rate=None` 未评分对象（`reject_ungraded`）及非法输入。
- **版本与依赖同步**：双包（`tidaltolabs-agent-plugins` 与 `tidaltolabs-agent-eval`）及 `__version__` 锁步升版至 `1.5.0`，全部跨仓 `tidaltolabs-agent-*` / `tidaltolabs-safe-sql` 依赖下界统一对齐至 `>=1.5.0,<2.0`（保留 `tidaltolabs-markdown-*` 与 `tidaltolabs-morphdoc` 约束不变）。

## [1.4.1] - 2026-12-30

### 修复与边界加固
- **`tidaltolabs-agent-eval`（F2 & R13 P2-1）**：
  - `EvalSetSummary.pass_rate` 调整为 `float | None`，`GateStatus` 新增 `reject_ungraded`；任一评估集存在未评分项或 `pass_rate` 为 `None` 时严格 Fail-Closed 阻断（仅 ungraded 返回 `reject_ungraded`，并存其他失败返回 `reject_multiple`），对应 `delta` 保持 `None`（`to_markdown()` 渲染为 `N/A`，`to_dict()` 保留 `None`）。
  - 修复 R13 P2-1：`EvalSetSummary.from_suite_report` 与 `from_baseline` 在 `total == 0` / `cases == 0` 时统一返回 `pass_rate=None`、`passed_count=None`（严守 `None != 0`）；`_validate_pass_rate` 补齐 `passed_count` 合法性校验（拒绝 `bool`、负数与越界值），并禁止 `sample_size == 0` 时传入非空 `pass_rate`。
  - 清理 `runmark.py` 重复的 `RUNMARK_SCHEMA_VERSION = 1` 定义。
- **版本与依赖同步**：双包（`tidaltolabs-agent-plugins` 与 `tidaltolabs-agent-eval`）锁步升版至 `1.4.1`，全部跨仓 `tidaltolabs-agent-*` / `tidaltolabs-safe-sql` 依赖下界统一对齐至 `>=1.4.1,<2.0`。

## [1.4.0] - 2026-12-30

### 新增与修复
- **`tidaltolabs-agent-eval`**：
  - 抽象 `RunMarkStore` 窄端口 Protocol 并提供 `FileRunMarkStore` / `InMemoryRunMarkStore` 实现，支持零磁盘纯内存续跑，同时保持旧有辅助接口兼容。
  - 拆分内部模块 `_runmark_io.py`，实现逐段祖先目录防软链校验（仅豁免 POSIX 根级 `/tmp`、`/var`、`/etc`）与 POSIX `dir_fd`/`O_NOFOLLOW`/`O_NONBLOCK` 原子写、文件与目录 `fsync` 及失败清理；目录目标读取返回 `None` 并保留软链 `ELOOP` 与权限拒绝语义。
- **版本与依赖同步**：双包（`tidaltolabs-agent-plugins` 与 `tidaltolabs-agent-eval`）锁步升版至 `1.4.0`，全部跨仓 `tidaltolabs-agent-*` / `tidaltolabs-safe-sql` 依赖边界统一对齐至 `>=1.4.0,<2.0`。

## [1.3.2] - 2026-12-30

### 变更
- 全 9 仓锁步升版至 `1.3.2`（`tidaltolabs-agent-plugins` 与 `tidaltolabs-agent-eval` 同步对齐，无功能代码改动）。
- 内部依赖边界统一对齐至 `>=1.3.2,<2.0`。

## [1.3.1] - 2026-12-30

### 新增与依赖对齐
- **`tidaltolabs-agent-eval`**：
  - 在 `leakage.py` 新增 `sanitize_verdict_markers()` 并在顶层公开导出，复用 `_compile_marker_matcher` 对齐 `LeakageTripwire` 词元边界语义，支持重叠区间合并、大小写不敏感替换、`replacement` 冲突校验与幂等保证。
  - 增强 `EvalSetSummary`，新增可选 `failure_breakdown`（非空键、非负整数并拒绝 `bool`、键名清洗折叠累加与 `MappingProxyType` 冻结）、`sample_notes`（上限 50 条、受控 4 键、先清洗再截断确保 `reason<=500`）与 `to_dict()`（未提供可选诊断字段时保持与 `v1.3.0` 一致的最简结构）。
  - 扩展 `from_suite_report` 支持可选自动聚合失败分类与样本摘要明细（无失败时保持 `None`/`()`）。
- **版本与依赖同步**：双包（`tidaltolabs-agent-plugins` 与 `tidaltolabs-agent-eval`）锁步升版至 `1.3.1`，全部跨仓 `tidaltolabs-agent-*` / `tidaltolabs-safe-sql` 依赖下界统一对齐 `>=1.3.1,<2.0`。

## [1.3.0] - 2026-12-29

### 正式版切正说明（GA）
- 锁步切正发布正式版 `1.3.0`（全 2 包：`tidaltolabs-agent-plugins` 与 `tidaltolabs-agent-eval`），与 `agent-kit` 全 9 仓对齐 `v1.3.0` GA，全部跨仓 `tidaltolabs-agent-*` / `tidaltolabs-safe-sql` 依赖下界统一收敛为纯稳定版 `>=1.3.0,<2.0`。
- 汇总 `v1.3.0-rc.1 ~ rc.2` 核心演进：
  - **`tidaltolabs-agent-eval`**：新增五件套与三集防过拟合门禁（`runmark.py`、`blind_comparator.py`、`leakage.py` `LeakageTripwire`、`trajectory_render.py` `obs_trunc>=10_000`、`three_set_gate.py` `ThreeSetGate` 与 `demo.py`），统一 `judge.py` / `compare.py` / `metrics.py` 的 `None != 0` 语义并完成 R08 红队加固。
  - **`tidaltolabs-agent-plugins`**：新增零 `agent_runtime` 硬依赖的 `tools_manifest.py` 导出工具（强制 `sort_keys=True`）。

## [1.3.0-rc.2] - 2026-12-29

### 版本同步
- 全 9 仓锁步对齐 `v1.3.0-rc.2`（Python `1.3.0rc2`），双包（`tidaltolabs-agent-plugins` 与 `tidaltolabs-agent-eval`）及跨仓依赖下界对齐 `>=1.3.0rc2,<2.0`。
- 本仓无功能代码变更。

## [1.3.0-rc.1] - 2026-12-29

### 新增与安全加固
- **`tidaltolabs-agent-eval`（五件套与三集合门禁）**：新增 `runmark.py`、`blind_comparator.py`、`leakage.py`（`LeakageTripwire`）、`trajectory_render.py`（`obs_trunc>=10_000`）、`three_set_gate.py`（`ThreeSetGate`）与 `demo.py`；对齐 `judge.py` / `compare.py` / `metrics.py` 的 `None != 0` 语义。
- **`tidaltolabs-agent-plugins`**：新增零 `agent_runtime` 硬依赖的 `tools_manifest.py` 导出工具。
- **R08 红队加固**：`LeakageTripwire` 禁止 `ignore_fields` 跳过容器子树并补 camelCase/kebab-case 分词与非 UTF-8 告警；`ThreeSetGate` 拒非有限容差/空基线/回归集缩水；`compare.py` 杜绝 `None/NaN/bool` 评审分母泄漏；`judge.py` 拒 Unicode 伪数字；`trajectory_render.py` 拒 `str/bytes` 且只读 `obs_trunc`；`tools_manifest.py` 强制 `sort_keys=True`。
- 双包与全部内部 `tidaltolabs-agent-*` / `tidaltolabs-safe-sql` 依赖锁步升版至 `1.3.0rc1`（`>=1.3.0rc1,<2.0`）。

## [1.2.0] - 2026-12-21

### 正式版切正说明（GA）
- 经两大生产业务宿主（`huanxi-menagement` 与 `big-data-project`）基于 `v1.2.0-rc.3` 联合复验并签字 **`Go for v1.2.0 GA`**，且通过 `agent-kit` `R07` 终局深度自审与三轮双路红队复审（**`PASS · 0 P0 / 0 P1`**），与 `v1.2.0-rc.3` **零业务逻辑差异**锁步切正发布正式版 `1.2.0`（全 2 包）。
- 汇总 `v1.2.0-rc.1 ~ rc.3` 核心演进：非 runtime 19+ 模块严格零 `agent_runtime` 与零 `safe_sql` 渗漏、`SingleAsyncDispatchPerTurnHook` 跨步释放（对接 `AgentContext.step`）、`AsyncTaskDeliveryCardBridge` 并发锁/全终态互斥单调保护/延迟记忆、`excel/granularity.py` `sql_profile`、`ReportFastRouteHook` 双语 `_i18n`、`agent-eval` `revise` 修复与 `GoldenEvalRunner` `RichTelemetryBuffer`、共享黄金夹具与 `evidence.py`、正式版 Release Notes 去除 `--prerelease=allow` 与精确边界校验。

## [1.2.0-rc.3] - 2026-12-21

### 修复与加固
- **`tidaltolabs-agent-plugins`【P1-12】`SingleAsyncDispatchPerTurnHook` 跨步防死锁（`dispatch.py`）**：在 `ctx.extras` 中同步记录 `inflight_step`；`before_tool` / `has_inflight` 检测到步号变化时自动清理上一步残留的过期 in-flight 占位，既保同一步内并发防重，又杜绝后续 Hook 短路或同批 `ToolPauseHitl` 跳过 `after_tool` 导致的跨步重试死锁。
- **`tidaltolabs-agent-plugins`【P1-13】`AsyncTaskDeliveryCardBridge` 并发锁与终态单调保护（`im/delivery.py`）**：复用引用计数自动回收的 `_KeyedAsyncLockPool` 按 `task_uid` 序列化 `on_task_created` / `on_task_updated`，并加入终态单调守卫（已达 `succeeded` / `failed` / `cancelled` / `expired` 后，迟到的非终态 `queued`/`running` 或重放 `on_task_created` 不再回滚覆盖卡片）。
- **`tidaltolabs-agent-plugins`【P2】`excel/granularity.py` 支持 `sql_profile`**：`_strip_sql_comments_and_literals`、`_extract_main_query`、`classify_sql_granularity` 增加可选 `sql_profile: Any = None` 参数并经 `resolve_dialect_adapter` 解析（显式 `dialect` 优先，保持零 `agent_runtime` 硬依赖）。
- **`tidaltolabs-agent-plugins`【P2】`ReportFastRouteHook` 接入双语 `_i18n`（`report/hooks.py` / `_i18n.py`）**：补齐 `report.fast_route_title` / `report.fast_route_reply` 中英词条并支持 `locale` 与 `bind_prompt_catalog`，默认维持简体中文兼容，挂载英文 `AgentKitProfile` / `PromptCatalog` 后自动切英文。
- **`tidaltolabs-agent-eval`【P2】`GoldenEvalRunner._run_one` 接入 `RichTelemetryBuffer`（`runner.py`）**：与 `RemoteSseEvalRunner._run_one` 对齐，实时观察富载荷事件帧并在 `done.telemetry` 缺失字段时以深拷贝 `setdefault` 回填。
- **发布校验【P1-9 / P2-1】（`.github/scripts/release_check.py`）**：收紧 CHANGELOG 节标题正则边界防 `1.2.0` 误匹配 `## [1.2.0-rc.2]`；补校验 `agent_plugins/_version.py` 与 `agent_eval/__init__.py` `__version__` 锁步一致；仅预发布 tag 附加 `--prerelease=allow`。
- **版本同步**：双包（`tidaltolabs-agent-plugins` 与 `tidaltolabs-agent-eval`）锁步升版至 `1.2.0rc3`（内部 `eval`/`all`/`dev` 对 `tidaltolabs-agent-eval` 互引升至 `>=1.2.0rc3,<2.0`，外部上游暂维持 `>=1.2.0rc2,<2.0`）。

## [1.2.0-rc.2] - 2026-12-21

### 版本同步
- 依 `TidaltoLabs/agent-kit` 全生态严格锁步发版纪律，双包（`tidaltolabs-agent-plugins` 与 `tidaltolabs-agent-eval`）锁步升版至 `1.2.0rc2`（`v1.2.0-rc.2`）。
- 单仓内部 `eval`、`all`、`dev` extras 对 `tidaltolabs-agent-eval` 依赖下界同步升至 `>=1.2.0rc2,<2.0`（外部上游暂保持 `>=1.2.0rc1,<2.0` 与 `markdown-kit>=0.8.1,<1.0`）。

## [1.2.0-rc.1] - 2026-12-20

### 修复
- **`tidaltolabs-agent-eval`【P0-1】修复 `action="revise"` 审批对称校验崩溃**：`async_models.py` 中 `_build_hitl_resolution_from_script` 缺省 `approved` 判定由 `action != "cancel"` 修正为 `action == "confirm"`，彻底避免 `action="revise"` 未显式传 `approved=False` 时触发 `HitlResolution` 校验冲突。
- **`tidaltolabs-agent-eval`【P1-3】对齐进程内与远端富遥测**：`InProcessRuntimeEvalTransport` 补挂 `RichTelemetryBuffer` 并在每轮与全例结束时调用 `rich_buf.apply_defaults(acc.telemetry)`，与 `RemoteHttpSseEvalTransport` 100% 对齐 `evidenceTables`/`charts`/`customArtifacts`/`evidenceMeta`/`thinkingText`。
- **`tidaltolabs-agent-plugins`【P1-1】彻底封堵非 runtime 子包 `agent-runtime` 顶层渗漏**：
  - `report/__init__.py` 改为 `TYPE_CHECKING` + `_RUNTIME_LAZY_EXPORTS` + PEP 562 `__getattr__` 懒加载；
  - `report/config.py` 改从 `agent_plugins._sanitize` 导入 `DEFAULT_PROTECTED_ARG_KEYS`，将 `hitl_config` 回调类型移入 `TYPE_CHECKING`；
  - `hitl_confirm.py` 将 `HitlDraft` 运行期依赖改为按需懒导入，`report/hitl.py` 与 `excel/hitl.py` 将 `HitlDraft` 移入 `TYPE_CHECKING`；
  - `excel/__init__.py` 将依赖 `safe-sql` 的子模块（`chunker`/`dialects`/`granularity`/`intent`/`policies`/`sql_parser`/`strategies`）同步改为 PEP 562 懒加载，确保裸装环境下导入 `excel.config`/`excel.workbook` 零 `safe-sql`、零 `agent-runtime` 依赖渗漏。
- **`tidaltolabs-agent-plugins`【P1-5】补齐单轮报告防重派发**：`SingleReportPerTurnGateHook` 演进为基于 `SingleAsyncDispatchPerTurnHook`，完整实现 `before_tool` 短路拦截 `ASYNC_TASK_ALREADY_DISPATCHED`（保留原有公开类名与签名 100% 向后兼容）。
- **红队审查加固（6 项 P1 + 5 项 P2）**：
  - `dispatch.py` 新增同批并发 in-flight 占位防 TOCTOU 双穿透，失败或占位结果（`is_placeholder`）自动清理占位允许重试；
  - `im/delivery.py` 将载荷解析/视图构建全段包入 Fail-Open 异常保护、`progressPct` 校验 `math.isfinite`、`artifact_url` 严格限制 `http`/`https` scheme 防 URL 注入、重复 `on_task_created(same task_uid)` 幂等 PATCH；
  - `im/sink.py` 与 `im/delivery.py` 向 `self._renderer` 传播 `bind_prompt_catalog` 前先浅拷贝，防共享 renderer 跨实例污染；
  - `hitl_confirm.py` 在 `ui.locale is None` 时继承 `ui._locale`，消除预绑定语种分裂态；
  - `report/pipeline.py` 与 `excel/exporter.py` 经 `_i18n.resolve_app_locale(app)` 优先读公开属性并迁移 `immediate_reply_builder` 文案至双语字典；
  - `excel/dialects.py` 的 `resolve_dialect_adapter` 对未知对象抛 `TypeError`；
  - `agent-eval` 严格区分 `bool`/`int` 等值比较、校验 `evidence_tables_min`/`evidence_table_meta` 非法入参、`RichTelemetryBuffer.apply_defaults` 改为深拷贝隔离、`protocol_fixtures` 补充捕获 `AttributeError` 升级诊断；`.github/workflows/release.yml` 隔离冒烟补齐 `report`/`report.hitl`/`excel`/`hitl_confirm`/`im.delivery`。

### 新增
- **`tidaltolabs-agent-eval` 共享 `agent-protocol` Golden Fixtures（`protocol_fixtures.py`）**：提供延迟导入兼容 `1.1.0` 诊断的 `load_golden_fixtures`、`load_sse_golden_cases`、`iter_golden_sse_frames` 与 `replay_frames_through_accumulator`，直接回放全部 19 类 SSE 黄金帧验证归约状态机与富遥测缓冲。
- **`tidaltolabs-agent-eval` 统一证据表元数据 Helper 与规则（`evidence.py`、`rules.py`）**：导出 `extract_evidence_tables`、`get_evidence_table_meta`（优先读 `metadata` 并自动互查 `camelCase <-> snake_case`，支持回退旧顶层键开关）与 `find_evidence_table`；`RuleTurnResult` 增加可选 `telemetry` 并由 `case_result_to_rule_turn` 自动填充；`EvalRuleEngine` 新增内置规则 `evidence_tables_min` 与 `evidence_table_meta`。
- **`tidaltolabs-agent-plugins` 双语 `_i18n.py` 与 `SupportsPromptCatalogBinding` 接入**：新增 `resolve_plugin_locale` 鸭子识别 `str` / `PromptCatalog` / `LocaleProfile` / `AgentKitProfile`；`im/sink.py`（`CardStreamConfig.locale`、`circuit_breaker_error_text=None`）、`im/feishu.py`、`safety/guard.py`、`hitl_config.py`、`hitl_confirm.py`、`excel/hitl.py`、`report/hitl.py`、`report/executor.py`、`gateway/reconciler.py` 支持可选 `locale` 与 `bind_prompt_catalog(catalog)`（默认维持中文 `1.x` 向后兼容，挂载英文 `AgentRuntimeApp` 时自动切换英文文案）。
- **`tidaltolabs-agent-plugins` 全链 `SafeSqlProfile` 透传**：`excel/dialects.py` 的 `resolve_dialect_adapter` 鸭子识别 `SafeSqlProfile`；`excel/config.py`、`excel/exporter.py`、`excel/intent.py`、`excel/chunker.py`、`excel/strategies.py`、`excel/sql_parser.py` 全面支持透传 `sql_profile`（显式 `dialect` 优先）。
- **`tidaltolabs-agent-plugins`【P2-7】两个零 `agent-runtime` 正交编排组件**：新增 `dispatch.py`（`SingleAsyncDispatchConfig`、`SingleAsyncDispatchPerTurnHook`）与 `im/delivery.py`（`TaskDeliveryCardView`、`TaskDeliveryCardRenderer`、`FeishuTaskDeliveryCardRenderer`、`AsyncTaskDeliveryCardBridge`，并在 `im/__init__.py` 导出）。

### 工程与 CI
- 双包锁步升版至 `1.2.0rc1`（内部 `tidaltolabs-agent-eval` 依赖边界更新为 `>=1.2.0rc1,<2.0`，外部上游暂维持 `>=1.1.0,<2.0` 待发版波统一对齐）。
- `.github/scripts/release_check.py` 附加国内 PyPI 镜像滞后 `--extra-index-url https://pypi.org/simple` 折叠安装提示块；`.github/workflows/release.yml` 冒烟步骤追加 `--default-index https://pypi.org/simple` 并扩展全 11 个非 runtime 模块零渗漏断言；新增 `.github/PULL_REQUEST_TEMPLATE.md`。

## [1.1.0] - 2026-12-20

### 正式版发布（GA）
- 经两大真实业务宿主（`huanxi-menagement` 与 `big-data-project`）基于 `v1.1.0-rc.3` 联合验收并签字确认 **`Go for v1.1.0 GA`**，主包 `tidaltolabs-agent-plugins` 与独立包 `tidaltolabs-agent-eval` 正式由 `1.1.0rc3` 切正发布稳定版 `1.1.0`（PyPI `1.1.0`），全量内部上游依赖边界收敛为 `>=1.1.0,<2.0`。
- 完整能力与破坏性变更汇总见下方 `1.1.0-rc.1`、`1.1.0-rc.2` 与 `1.1.0-rc.3` 条目；本切正提交零业务逻辑改动。

## [1.1.0-rc.3] - 2026-12-20

### 变更
- **全仓锁步升版**：主包 `tidaltolabs-agent-plugins` 与独立包 `tidaltolabs-agent-eval` 统一升版至 `1.1.0rc3`（对应 Tag `v1.1.0-rc.3`），全量内部上游依赖边界对齐至 `>=1.1.0rc3,<2.0`，与 `agent-kit` L0/L1 包保持严格锁步。

## [1.1.0-rc.2] - 2026-12-20

### 破坏性变更（零扁平兼容参数，统一 Config/Spec 对象装配）
- **11 个公开类构造器全量收敛为 `@dataclass(frozen=True, kw_only=True)` Config/Spec 对象**（全仓含 `packages/agent-eval` 手工 `__init__ >= 10` 参公开类清零）：
  1. `hitl_confirm.py` / `hitl_config.py`：`HitlConfirmConfig` 三分层为 `HitlPolicyConfig`、`HitlCallbacks`、`HitlUiDefaults`；`MultiRoundHitlConfirmHook(config: HitlConfirmConfig | None = None)`（未传抛出 `ValueError`），`hitl_confirm.py` 收敛至 `382 LOC`。
  2. `excel/_write_config.py`（零 `agent-runtime` 硬依赖）：承载 `ExcelWriteConfig` 与 `WorkbookStyleConfig`，由 `excel/config.py`、`excel/workbook.py`、`excel/__init__.py` 再导出；`StreamingDualSheetWorkbookWriter(output_path, *, display_headers, raw_headers, write_config=None, style_config=None)`。
  3. `pdf/client.py`：新增 `PdfClientConfig`；`PdfRenderClient(base_url=None, *, morphdoc_client=None, config=None)` 支持直接注入 `MorphdocClient`（全空或同传抛出 `ValueError`）。
  4. `excel/strategies.py` / `excel/chunker.py`：新增 `KeyPrefixChunkConfig`；`KeyPrefixBucketChunkStrategy(column, *, config=None)`。
  5. `im/sink.py`：新增 `CardStreamConfig`（含 `circuit_breaker_error_text` 默认熔断文案）；`ThrottledCardStreamSink(renderer, send_card_fn, patch_card_fn, *, config=None)`。
  6. `excel/policies.py`：`DefaultExportSqlCapturePolicy` 改为 `@dataclass(frozen=True, kw_only=True)`。
  7. `excel/hitl.py`：`ExcelHitlGranularityInspector` 改为 `@dataclass(frozen=True, kw_only=True)`。
  8. `safety/guard.py`：`SemanticSafetyRechecker` 改为 `@dataclass(frozen=True, kw_only=True)`。
  9. `egress/guards.py`：新增 `ReplyLanguageConfig`；`ReplyLanguageExitGateHook(config=None, *, user_text_resolver=None, on_enforced=None)`。
  10. `packages/agent-eval`：`RemoteSseTransportConfig` + `RemoteHttpSseEvalTransport(base_url, *, config=None)`。
  11. `packages/agent-eval`：`RemoteEvalConfig` + `RemoteSseEvalRunner(base_url=None, *, transport=None, transport_config=None, config=None)`（外部注入 `transport` 时 `aclose()` 不误关，全空或同传抛出 `ValueError`）。
- **架构隔离加固**：`excel/__init__.py` 对依赖 `agent-runtime` 的 `excel.exporter` / `excel.hitl` 改为 PEP 562 惰性导出，`excel/config.py` 移除对 `hitl_confirm` 的顶层运行期导入，确保独立导入 `excel.workbook`、`excel._write_config`、`im`、`agent_eval` 零加载 `tidaltolabs.agent_runtime`。
- **上游依赖对齐**：主包 `tidaltolabs-agent-plugins` 与独立包 `tidaltolabs-agent-eval` 统一升版至 `1.1.0rc2`（上游依赖边界 `>=1.1.0rc2,<2.0`），测试套件同步适配 `LlmRouter(..., options=RouterOptions(...))` 与 `TurnLifecycleCoordinator(..., ports=TurnPorts(...))`。

### 修复
- **`im/sink.py` 熔断终态渲染**：`ThrottledCardStreamSink.on_frame()` 处理 `done` 帧时识别 `finish_reason == "circuit_breaker"`，若尚未记录 `_error_text` 则切入失败/熔断态（优先使用 `reason_detail`，缺省回退 `config.circuit_breaker_error_text`）并强制 PATCH；并补齐对应单元测试。

## [1.1.0-rc.1] - 2026-12-19

### 破坏性变更
- **删除兼容垫片与空 extras**：物理删除 `tidaltolabs.agent_plugins.eval` 垫片目录；移除 `hitl_confirm.py` 中对 `HitlDraft` / `HitlDraftStore` / `InMemoryHitlDraftStore` / `RedisHitlDraftStore` 的转发与重导出（统一从 `tidaltolabs.agent_runtime.hitl_store` 导入）；删除 `pyproject.toml` 中的 `im = []`、`gateway = []`、`safety = []` 三个空 extras。
- **收窄顶层 `__init__.py` 公开面**：顶层 `tidaltolabs.agent_plugins` 从 228 符号收敛至 **19 个核心符号**（版本与发现 6 个 + 通用控制面 6 个 + 垂直交付与 Config 7 个），其余符号统一从规范子包导入。
- **Config 对象取代散装构造参数**：`ExcelExportCapability` / `ExcelExportExecutor` 改为接收 `ExcelExportConfig`（`ExcelWriteConfig`、`ExcelFormattingConfig`、`ExcelHitlConfig`）；`ReportCapability` / `DeepReportExecutor` 改为接收 `ReportPipelineConfig`（`ReportExecutionConfig`、`ReportPostProcessConfig`、`ReportHitlConfig`）。
- **调度无头触发默认会话策略变更**：`build_headless_schedule_trigger` 默认 `conversation_strategy="per_run"`（按次隔离会话），需要复用单会话时显式传 `conversation_strategy="shared"`。

### 新增
- **插件注册表与 `entry_points` 发现机制**：新增 `registry.py`（`PLUGIN_ENTRY_POINT_GROUP`、`PluginDescriptor`、`PluginLayer`、`discover_plugins`、`get_plugin` 及 9 个 `*_PLUGIN` 描述器），并在 `pyproject.toml` 声明 `[project.entry-points."tidaltolabs.agent_plugins"]`，全程惰性加载不预拉可选依赖。
- **承接出口守卫与中文回退画像（`egress/`）**：从 L1 迁入 `DEFAULT_LANGUAGE_FALLBACK_REPLY`、`UNFINISHED_OPENING`、`language_ratio`、`is_english_dominant`、`looks_unfinished`、`ReplyLanguageExitGateHook`、`UnfinishedTenseExitGateHook`、`DEFAULT_BUSINESS_FALLBACK_PROFILE`、`DEFAULT_TECHNICAL_FALLBACK_PROFILE`、`DEFAULT_ZH_FALLBACK_PROFILES`、`build_bi_ops_fallback_profiles()` 及 `EgressCapability`。
- **承接 Excel Top-N 意图策略与 7 SQL 方言抽象（`excel/intent.py`、`excel/dialects.py`）**：迁入 `ExportIntentPolicy`、`ExportLimitResult`、`strip_or_preserve_export_limit` 并对接 `safe_sql.AllowedTableSpec`；新增 `SqlDialectAdapter` 协议与 7 种内置方言实现（`Ansi`、`Postgres`、`Mysql`、`StarRocks`、`Doris`、`Sqlite`、`DuckDb`）。
- **无环模块拆包（全 `src/` 单文件 `< 800 LOC`）**：拆解 `excel/exporter.py`、`excel/chunker.py`、`excel/policies.py`、`report/pipeline.py`，保持各子包导出 100% 完整。
- **调度管理扩展**：`SchedulerCapability` 新增 `max_jobs_per_user=50` 配额、`schedule_update_job` 与 `schedule_delete_job`（可选 `DeletableScheduleStore` 协议）。

### 修复
- **P0-12 双边故障策略反转**：`SemanticSafetyRechecker` 与 `TwoStageSafetyGuardHook` 支持透传 `failure_policy` 并新增 `stage="fail_open"` / `guardSource="fail_open"`；`DailyTurnQuotaGuard` 支持 `failure_policy` 透传，`fail_closed` 时存储异常向上抛出供 `GatewayQuotaReconciler` 真实阻断。
- **P0-13 Excel 分块与流式安全修复**：含顶层 `ORDER BY` 查询禁止分块并显式降级 `ORDER_BY_REQUIRES_GLOBAL_SORT`；满额后续分块改用 `LIMIT 1` 存在性探针，单流非 Top-N 改用 `limit_cap + 1` 行探针（零全表 `COUNT(*)`）；非 `PlainSelect` 无外层 `LIMIT` 自动补方言硬上限包裹；首块无列头改惰性窥探 1 行链式吐回；`sanitize_spreadsheet_cell` 补齐 `\n` 与前导空白/`\u00a0` 公式注入防护；同步 `Iterable` 改 `asyncio.to_thread` 分批拉取。
- **P0-14 HITL 竞态与全路径递归脱敏**：`max_revisions` 检查前移至 `consume()` 之前消除并发 `confirm`+`revise` 丢草案竞态，三处统一支持 `max(0, int(max_revisions))`；修复 `on_before_confirm`、`before_tool` 嵌套 `public_args`、`route` 嵌套 `user_values`、`delegate_deep_report` 无 store 分支及 `delegate_pdf_export` 剥离原始 `markdown` 改记 `markdownLength`。修复 `_resolve_action` 中显式 `action="revise"` 被默认 `approved=False` 误判为取消的问题。
- **P1 全面加固**：`safety` 补齐 `\u3164`/`\uffa0`、AC 自动机 `_local_output`+`_dict_link` O(N) 建图、多批并发受控 `Semaphore` + 共享 `deadline` + 早停取消、正序文本提取；`gateway` 双 LRU 池分离 counters/markers 并按事件循环隔离锁、`InFlightRegistry` 有界淘汰、空 `run_id` 单轮幂等键、`BoundedTtlCache.set` 惰性过期清理；`report` 合并单趟 `process_report_markdown_single_pass()`（`split_commonmark_blocks` 仅调 1 次）、`is_all_zero_option` 直接返回不双跑、`fix_mermaid_fences` 三策略与表格最多跨 1 空行不吞正文；`pdf.list_themes()` 异常统一转 `CoreError`；`im` `_worst_status_by_goal` 防覆盖告警及 `done` 帧强制 PATCH；`scheduler` 使用 `MAIN_TURN_PROFILE`、`aclosing` 与流中断失败占位。
- **M36b 词法复用、瘦身重构与跨生态对齐**：
  - 复用 `tidaltolabs.safe_sql.iter_sql_tokens` / `SqlToken` 消灭 `excel/sql_parser.py`、`excel/dialects.py`（`_has_embedded_semicolon`）、`excel/granularity.py` 3 处重复手写 SQL 词法扫描（支持 ANSI/MySQL/StarRocks/Doris/PG/DuckDB/SQLite/TSQL 注释、转义、美元引号与方括号标识符）；
  - `excel/dialects.py` 将 7 个零方法空壳 Dialect 子类重构为 `_DialectSpec` 数据驱动配置表（保持原有类名导出与 `isinstance` 兼容），并在 `wrap_hard_limit` / `build_exists_probe_sql` 自动消解派生表重复列名报错（如 `SELECT a.id, b.id` / `WITH ... SELECT x, x`）；
  - `excel/strategies.py` `KeyPrefixBucketChunkStrategy` 新增 `predicate_mode="auto"|"range"|"substr"`：`auto`（默认）与 `substr` 统一输出 collation 安全的 `SUBSTR(...) IN (...)` 防止 PG/MySQL 默认排序规则重行/漏行；显式 `predicate_mode="range"` 合并相邻定长 ASCII 前缀为半开区间（PG/DuckDB/ANSI 附带 `COLLATE "C"`，SQLite 附带 `COLLATE BINARY`）；
  - `excel/profiler.py` 增补宽表 OOM 防护（`max_profile_columns=256`、`max_dim_sample_rows=50_000`），摘要新增 `profiledColumnCount` / `profileTruncated`；
  - `hitl_confirm.py` 抽出 `hitl_config.py`（`HitlConfirmConfig` 收敛 22 参构造，保持关键字参数 100% 向后兼容；内置按 `(loop_id, request_id)` 隔离的轻量进程内串行锁池），并修复 `revise` 事务漏洞为「先执行修订回调生成新草案并落库，成功后再原子 `consume()` 旧草案」，异常/超时/取消绝不丢旧草案，并发竞争自动清理孤立新草案，同 `request_id` 原地修订复核状态防复活已终结草案；
  - `report/postprocess.py` 拆出 `report/fences.py`，修复 `_process_echarts_segment` 直接消费 `parse_echarts_fence` 修复返回值（不再丢弃重跑裸 `yaml.safe_load`），补齐 `stat` 块 `items` 全零识别，新增 `normalize_chart_artifact_payload`（兼容 Mermaid `option.code -> diagramCode` 并保留 `echartsTheme` / `height` / `aspectRatio`）；`pdf/client.py` `PdfRenderClient.build_render_payload` 补齐 `MorphdocError -> CoreError` 异常转译；
  - `packages/agent-eval` 拆分 `artifact_charts.py`（`ChartPlaceholderValidator` 兼容 Mermaid `option.code`）与 `_eval_accumulator.py`（复用进程内/远端 SSE 帧归约状态机），全仓所有超 650 LOC 文件均收敛至 `< 650 LOC`。
- **M37 盲审 P1 加固与重复词法 helper 收敛**：
  - `hitl_confirm.py`：将 `_revise_locks` 统一升级为 `_draft_locks`，同时覆盖 `revise` / `confirm` / `cancel` 三条分支消除原地更新幽灵复活 TOCTOU；`confirm` 分支改为锁内重读并先执行 `dispatch_payload_builder` / `on_before_confirm` 校验通过后再调用 `consume()`（抛错或拒绝保留旧草案不丢单）；`revise` 与 `confirm` 创建新草案后遇 `CancelledError` / `BaseException` 或竞争失败时，经 `asyncio.shield` 保护清理孤立新草案。
  - `excel/strategies.py`：`KeyPrefixBucketChunkStrategy` 对无安全二进制 `COLLATE` 修饰的方言（MySQL / StarRocks / Doris 等），即使显式传入 `predicate_mode="range"` 也强制回退 collation 安全的 `SUBSTR(...) IN (...)`。
  - `excel/date_bounds.py`、`excel/dialects.py`、`excel/granularity.py`、`excel/sql_parser.py`：复用 `safe_sql` 新增的 `SqlToken.closed` 与 `dialect_lex_flags()`（先将 `pg`/`sr` 简称归一化为 `postgres`/`starrocks`），删除重复的 `_is_quoted_closed`、`_is_sql_token_closed`、`_PG_ESCAPE_DIALECTS`、`_BACKSLASH_DIALECTS`；`granularity._extract_main_query` 复用 `dialects._skip_leading_ctes`（并补齐未闭合括号保护），移除 `sql_parser.py` 中两处冗余的 `strip_trailing_sql_comments(_strip_trailing_semicolons(...))`。

## [1.0.0] - 2026-12-19

- **正式版 GA 发布**：主包与 `agent-eval` 基于 `v1.0.0-rc.3` 正式升版至 `1.0.0`（PyPI `1.0.0`），内部依赖统一为 `>=1.0.0,<2.0`，保持 `markdown-kit>=0.8.1,<1.0` 与 `httpx>=0.27,<1.0`。
- `RemoteSseEvalRunner` 与 `RemoteHttpSseEvalTransport` 共享 `_validate_path_template`，对称校验 `start_run_path` / `stream_run_path` 构造期路径模板。
- 修复 `agent-eval` 测试中 PEP 701 嵌套引号 f-string 以兼容 Python 3.10/3.11。

## [1.0.0-rc.3] - 2026-12-19

- `BoundedTtlCache`：新增 `sliding_ttl: bool = False`（构造、`configure()` 与只读属性，命中自动续期）；`evict_under_pressure` 明晰 `ratio` 文档并新增 `include_expired: bool = True` 与 `threshold_ratio: float | None = None`。
- `RemoteHttpSseEvalTransport`（`agent-eval`）：构造期预校验 4 个路径模板占位符白名单，未知占位符立即抛 `ValueError`。
- 收紧 `httpx>=0.27,<1.0`，对齐 `markdown-kit>=0.8.1,<1.0`；全 8 仓锁步对齐 `v1.0.0-rc.3`（PyPI `1.0.0rc3`）。

## [1.0.0-rc.2] - 2026-12-19

- `im.feishu`：`neutralize_card_contents` 兼容 `Mapping`/`tuple`；`deliver_final_card_reply` 新增 `neutralize_mentions` 与 `card_transform`。
- `gateway.cache.BoundedTtlCache`：补齐只读属性、`configure`（`_UNSET` 哨兵 + 缩容即时驱逐）、`evict_expired`、`evict_under_pressure`（先清过期 + `protect_recent` 保护热会话）、`stats`、`snapshot`、`__contains__`。
- `report` / `pdf` 依赖下界对齐 `markdown-kit>=0.8.0,<1.0`；`_is_zero_series_echarts_spec` 优先委托 `is_all_zero_option(..., treat_empty_as_zero=True)` 并保留混合年份表头本地兜底。
- `agent-eval`：`RemoteHttpSseEvalTransport` 与 `RemoteSseEvalRunner` 补齐 `timeout_seconds`、`response_unwrapper`、两段式/`verify`/`headers_provider` + 401 重试、`interrupted`/`expired` 终态、EOF/CRLF 冲刷、富 SSE 载荷采集与下载模板校验；`XlsxArtifactValidator` 拦截高危 `<f>` 公式并新增 `reject_formula_elements=False`、`formulaCellCount`、`rels` `posixpath.normpath` 防穿越与纯数字 `<v>` 收录。

## [1.0.0-rc.1] - 2026-12-18

### RC1 API 冻结与契约收口
- **PEP 562 延迟导入友好错误提示（`agent_plugins`）**：顶层 `__getattr__` 捕获缺失可选 extra 依赖导致的 `ModuleNotFoundError`，统一转换为包含精确 extra 名称与 `pip install "tidaltolabs-agent-plugins[...]"` 指引的 `ImportError`（覆盖 `[report]` / `[excel]` / `[pdf]` / `[scheduler]` / `[eval]`）；
- **1.x 兼容垫片生命周期明文定稿**：在 `tidaltolabs.agent_plugins.eval` 与 `tidaltolabs.agent_plugins.hitl_confirm` 模块 docstring 明确 `1.x` 周期向后兼容保留策略（零报错兼容，推荐主路径迁移至 `tidaltolabs.agent_eval` 与 `tidaltolabs.agent_runtime.hitl_store`）；
- **依赖边界与全仓锁步对齐**：将 `tidaltolabs-agent-plugins` 与 `tidaltolabs-agent-eval` 版本同步升至 `1.0.0rc1`，将内部 `agent-kit` 依赖统一收紧为 `>=1.0.0rc1,<2.0`，保持协同 `markdown-kit` 依赖为 `>=0.7.3,<1.0`。

## [1.0.0-beta.12] - 2026-12-18

### 新增与依赖升级
- **Gateway 可观测性与测试支持（`gateway`）**：`InFlightRegistry.mark(*entry_ids, at=...)` 支持确定性注入陈旧时间戳；`MonotonicWatermarkStore` 维持单类型参数泛型（兼容 Python 3.10+）并补齐 `keys()` / `items()` / `__contains__()`；
- **PDF 客户端与安全复核接口完善（`pdf` / `safety`）**：`PdfRenderClient` 无反射直接透传 `http_limits` 与 `verify` 至 `MorphdocClient`；`SemanticSafetyRechecker.recheck()` 放宽兼容 `SupportsJudgmentRouter | LlmRouter`；
- **`RemoteHttpSseEvalTransport` 企业集群增强（`agent-eval`）**：新增自签 TLS `verify` 透传、同步/异步 `headers_provider`（覆盖全链路请求并在首遇 `401` 时自动刷新重试单次）与两段式解耦流端点支持（`start_run_path` + `stream_run_path` + `run_id_extractor`）；
- **Python 3.10/3.11 AST 修复与锁步升级**：修复 `test_m04b_plugins_closure.py` f-string 引号嵌套兼容性；将内部依赖下界升至 `>=1.0.0b12`、跨 Kit 协同依赖 `tidaltolabs-morphdoc` / `markdown-echarts` / `markdown-mermaid` 上调至 `>=0.7.3,<1.0`，两包同步升版至 `1.0.0b12`。

## [1.0.0-beta.11] - 2026-12-17

### 变更
- **全生态 `v1.0.0-beta.11` 锁步对齐与 `markdown-kit@0.7.2` 依赖升级**：
  - 将 `tidaltolabs-agent-plugins` 与 `tidaltolabs-agent-eval` 版本同步升至 `1.0.0b11`；
  - 对齐内部与跨生态依赖下界（`tidaltolabs-agent-{protocol,llm,core,runtime,eval}>=1.0.0b11`、`tidaltolabs-safe-sql>=1.0.0b11`、`tidaltolabs-markdown-{echarts,mermaid}>=0.7.2,<1.0`、`tidaltolabs-morphdoc>=0.7.2,<1.0`）；
  - `eval` 兼容转发垫片、`hitl_confirm` 错误指引与组装测试同步对齐 `1.0.0b11`。

## [1.0.0-beta.10] - 2026-12-17

> PyPI PEP 440 版本号：`1.0.0b10`（全仓锁步统一版本）。

### 新增与内收（`agent-plugins` + `agent-eval`）
- **IM 过程卡公开契约（`im`）**：`ThrottledCardStreamSink` 新增 `include_content_preview`、公开只读方法 `snapshot()` 与只读属性 `steps`/`paused_for_hitl`/`failed`/`closed`/`error_text`；`FeishuProcessCardRenderer` / `build_feishu_process_card` 新增 `show_step_summary` 与 `show_preview_text` 开关。
- **语义安全复核窗口工具导出（`safety`）**：公开独立纯函数及方法 `extract_window_batches()`。
- **网关观测与重放幂等控制（`gateway`）**：`InFlightRegistry` 与 `MonotonicWatermarkStore` 新增 `configure()`/`clear()`/`snapshot()` 并放宽 `Hashable` 键；`DailyTurnQuotaGuard` 新增 `preserve_first_over_on_replay` 开关。
- **PDF 薄桥接瘦身与 Excel SQL 下沉（`pdf` / `excel`）**：`pdf` 改为按需懒加载委托 `tidaltolabs-morphdoc>=0.7.1,<1.0` 并消除重复 DTO；`prepare_export_sql` 统一接入 `safe-sql` `limit_strip` 处理 CTE/GROUP BY 采样 `LIMIT` 剥离与 Top-N 保留。
- **评测指标汇总与占位校验（`agent-eval`）**：新增 `ChartPlaceholderValidator`、`EvalMetricsSummary`、`summarize_eval_metrics()` 与 `render_eval_metrics_markdown()`，并对齐全生态跨包依赖下界（`tidaltolabs-agent-*>=1.0.0b10`、`tidaltolabs-safe-sql>=1.0.0b10`、`tidaltolabs-markdown-*>=0.7.1,<1.0`）。

## [1.0.0-beta.9] - 2026-12-17

> PyPI PEP 440 版本号：`1.0.0b9`（全仓锁步统一版本）。

### 架构拆分与依赖解耦
- **单仓双包拆分**：将原评测模块拆分为独立发行包 `tidaltolabs-agent-eval`（零 `agent-runtime` 硬依赖，`tidaltolabs.agent_eval` 命名空间）；原 `tidaltolabs.agent_plugins.eval` 保留薄懒转发垫片，并将 `[eval]` extra 委托至 `tidaltolabs-agent-eval>=1.0.0b9`。
- **移除顶层 `agent-runtime` 硬依赖**：将 `tidaltolabs-agent-runtime` 移至 `[scheduler]` / `[report]` / `[excel]` / `[all]` / `[dev]` 可选 extras，根包 `__init__.py` 改用 PEP 562 `__getattr__` 懒加载，保障只安装核心安全/IM/网关模块时零额外重依赖。
- **HITL 草案存储收敛**：`hitl_confirm` 中的 `HitlDraft`、`HitlDraftStore`、`InMemoryHitlDraftStore`、`RedisHitlDraftStore` 统一委托至 `tidaltolabs.agent_runtime.hitl_store` 并保留向后兼容重导出。

## [1.0.0-beta.8] - 2026-12-15

> PyPI PEP 440 版本号：`1.0.0b8`（全 8 仓锁步统一版本）。

### Added & Fixed
- **Excel 原位自适应分块引擎与执行统计（`excel/chunker.py`）**：
  - 彻底移除破坏中文 `AS` 别名与多表 `JOIN` 的派生表包装 `_t_probe`，改用顶层 `PlainSelect` 结构解析（禁止 `FROM (...)` 子查询 `SUBQUERY_IN_FROM`）+ 原表空间 `GROUP BY` 真实行数分布贪心合并；
  - `DateRangeChunkStrategy(date_column: str | None = None)` 支持自动发现 `WHERE` 闭合纯 `YYYY-MM-DD` 日期范围、原位重写与折叠多余边界为 `1=1`，严拒带时间分量与越界日期；
  - `KeyPrefixBucketChunkStrategy` 使用独立 `_is_empty` 标志列彻底消除 `"__NULL__"` 哨兵与真实数据碰撞，支持 `merge_empty_with_null`、`escape_backslash`、`cast_type=None` 与 `IN (...)` 谓词；新增 `ChainedChunkStrategy` 与 `ChunkExecutionStats`；
  - 修复 `stream_chunked_export_rows` 截断信号丢失、首块 0 行且无表头时丢表头，以及首块执行前漏检取消 3 处缺陷。
- **Excel 多 Sheet 自动摘要与全开放执行器（`excel/exporter.py`）**：
  - `StreamingDualSheetWorkbookWriter` 新增 `auto_render_sheet_partitions=True`（多表时自动写入口径说明与「多工作表分片明细」表）、支持 `extra_summary_sections`/`caliber_note_suffix` 接收 `Callable[[Mapping[str, Any]], ...]` 延迟构建，并修复 `_write_profile_sheet` 漏写 `caliberNote` 缺陷；
  - `ExcelExportExecutor` 与 `ExcelExportCapability` 全面开放 `summary_style`、`header_resolver`、`masked_headers`、`row_transformer`、`space_name`、`scope_name_sanitizer`、`limit_meta`、`escape_formulas`、`filename_builder`、增量进度汇报、完整 `summary_payload` 透传与上游 `ChunkExecutionStats` 截断感知。
- **导出候选防污染加固（`excel/policies.py`）**：
  - 在 `ExportCandidate.metadata["packedSingleColumn"]` 标记单列打包拒收状态（并扩展至最多抽检前 3 条非空行），闭合 `b7` `allow_initial_probe_fallback=True` 下 `len=1, row>=2` 的穿透漏洞。
- **PDF 公共契约去反射（`pdf/client.py`）**：
  - 移除 `inspect.signature(_MorphdocClient.__init__)` 反射直传 `strip_loopback_assets`，新增公开 `PdfRenderClient.build_render_payload()` 替代私有 `_to_render_request` 调用。

## [1.0.0-beta.7] - 2026-12-14

> PyPI PEP 440 版本号：`1.0.0b7`。

### Changed (Breaking - `D16` / `D17` / `D18` 默认行为强化)
- **Excel 导出执行器默认零内存落盘（`D17`）**：`ExcelExportExecutor` 与 `ExcelExportCapability` 新增 `spool_to_disk: bool = True` 与 `temp_dir`，默认写临时文件返回 `ArtifactResult(file_path=..., delete_source_after_save=True)`，消除百万行导出大字节缓冲区内存峰值；直接读取 `res.content` 的调用方可从 `res.file_path.read_bytes()` 读取或显式传入 `spool_to_disk=False`。
- **Redis HITL 草案存储默认 Fail-Closed（`D16`）**：新增 `RedisHitlDraftStore` 默认 `fail_open: bool = False`，防止多副本环境下 Redis 故障静默退回单机内存。
- **SQL 捕获防污染开关分级默认（`D18`）**：`DefaultExportSqlCapturePolicy` 新增 5 项精细防污染参数（纯防污染开关默认 `True`，`promote_multicolumn_sample_to_detail=False` 与 `allow_initial_probe_fallback=False` 保持 `b6` 兼容）。

### Added
- **分布式 HITL 控制平面（`hitl_confirm.py`）**：
  - `RedisHitlDraftStore`（Cluster hash-tag、5-`ARGV` Lua 原子消费、`draft_id` 安全校验与非 Lua `DEL` 返回值并发防护）；
  - `MultiRoundHitlConfirmHook` 扩展 `draft_enricher`、0-LLM `on_revise`、`expose_tool_name_in_metadata` 与只读 `verify_resolution() -> HitlResolutionVerification`，并导出公开 `sanitize_hitl_request_payload()`。
- **Excel 全链路增强（`excel/exporter.py` & `excel/chunker.py` & `excel/policies.py`）**：
  - 公开 `sanitize_sheet_name()` 与 `SummaryTableSection`，`StreamingDualSheetWorkbookWriter` 新增 `sheet_max_rows` 原生多 Sheet 懒切换、`row_transformer` 前置热路径及 `camelCase` 分片元信息；
  - 新增零外部依赖 `excel/chunker.py`（`prepare_export_sql`、`PlainSelectContext`、`DateRangeChunkStrategy`、`KeyPrefixBucketChunkStrategy` 与防重行 `stream_chunked_export_rows`）；
  - `GranularityAwareFastlaneGuard` 新增 `preaggregated_classifier` 与跨空间越权拦截，`ExcelExportHitlSpec` 补齐 `build_export_count_sql` 与真实量级估算元数据。
- **深度报告后处理、大纲 0-LLM 修订与 PDF 主题优先级（`report/` & `pdf/client.py`）**：
  - 新增 `report/postprocess.py`（严格 `0..3` 空格 CommonMark 围栏状态机、6 个纯函数与 `dataset.source` 全零图识别），固化 Stage-4 执行序；
  - `ReportCapability` 与 `ReportPlanHitlSpec` 接入 `ReportOutlineDraft`、`ReportOutlinePlannerFn`、0-LLM 手工改大纲重发与主题/格式锁定；
  - `PdfRenderRequest.theme` 按 `D15` 改型为 `str | None = None`（优先级 `locked_theme > request.theme > default_theme > "formal-report"`），`PdfRenderClient` 新增深合并预设配置与 `strip_loopback_assets=True` 优雅透传。
- **多轮异步与交付产物体检评测套件（`eval/artifacts.py` & `eval/async_runner.py`）**：
  - 新增零额外依赖 `XlsxArtifactValidator`、`MarkdownReportValidator`、`PdfArtifactValidator`、`PreviewHtmlValidator`；
  - 新增 `AsyncMultiTurnEvalRunner`、`InProcessRuntimeEvalTransport`、`RemoteHttpSseEvalTransport` 与 `load_async_eval_cases()`，支持多轮对话、多轮 HITL 脚本、异步等待超时、产物体检及防泄漏清理验证。

## [1.0.0-beta.6] - 2026-12-14

> PyPI PEP 440 版本号：`1.0.0b6`。

### Removed (Breaking - RC API 预冻结与旧兼容清理)
- **移除 `AgentContext.extras` 魔法键与多层猜测**：
  - `excel/exporter.py` 与 `report/pipeline.py` 全面切换至强类型 `ctx.turn_id`、`ctx.latest_user_text` 与 `await ctx.is_cancelled()`，删除 `_turn_id`/`_is_cancelled`/`_latest_user_text`/`_last_user_message`/`user_message` 猜测及 `getattr(ctx, "extras", None)`；
  - `eval/trace.py` 切换至 `state.ctx.subagent_id`；`eval/rules.py` 改为顶层 `from tidaltolabs.agent_core import UNFINISHED_OPENING, language_ratio`。
- **清除遗留过渡参数、死方法与鸭子回退**：
  - 删除 `DeepReportExecutor` 与 `ReportCapability` 的旧 `allow_fallback_on_error` 参数（打破向后兼容，改由 `plan_fallback_on_error` / `draft_fallback_on_error` 显式控制）；
  - 删除 `SemanticSafetyRechecker._extract_hit_windows` 死方法、`SchedulerCapability` 旧 `ScheduleStore` 鸭子回退、以及 `eval/runner.py` 的 `evaluate_with_timeout` 反射探测 / `HitlRequestPayload` 分支 / 旧 `name`/`type` 键；
  - `TwoStageSafetyGuardHook` 与 `DecisionTelemetryProbe` 遥测统一仅使用 `camelCase`（`guardSource` / `guardLatencyMs` / `system1Ready` / `llmCalls` / `promptTokens` / `completionTokens` / `cachedTokens`）。

### Changed & Added
- `StreamingDualSheetWorkbookWriter` 在 `summary_style="profile"` 时不再实例化 `RichCoverageProfiler`，消除大表导出双份全量统计开销；
- 新增 `_version.py` 统一五大 Capability 与包级 `__version__ = "1.0.0b6"`，并在 `report` 与顶层入口补齐导出 `PlanPromptBuilderFn`、`DraftPromptBuilderFn`、`ReportChatOptionsBuilderFn`。

## [1.0.0-beta.5] - 2026-12-14

### 新增与加固
- **Excel 导出 ET 通用扩展点（`excel/policies.py`）**：
  - 新增括号深度与 CTE 作用域感知的 `classify_sql_granularity`（精准区分 `probe`/`aggregate`/`detail`，支持嵌套窗口聚合、子查询、`HAVING`、StarRocks 扩展聚合函数与反斜杠转义）、`detect_detail_intent`、`detect_aggregate_intent`；
  - 新增 `ExportCandidate`、`ExportSqlCapturePolicy` 协议与 `DefaultExportSqlCapturePolicy`（禁止探查、0 行空查询与微小汇总覆盖已有明细候选，同时支持同粒度精修更新）；
  - 新增 `ExportCandidateCaptureHook`（同时实现主循环 `AfterToolHook` 与子代理 `SubagentArtifactCollector`，按 `ctx.extras`/`subagent_id` 并发隔离、带 `call_id` 幂等去重与子代理双挂防护）；
  - 新增 `ExportFastlaneGuard` 协议与 `GranularityAwareFastlaneGuard`（阻断明细导出意图短路复用聚合/探查/空前序票据）。
- **多轮 HITL LT 自纠偏与确认守卫扩展点（`hitl_confirm.py` / `excel/exporter.py`）**：
  - `MultiRoundHitlConfirmHook` 新增 `draft_inspector: DraftInspectorFn`（不通过返回 `ToolShortCircuitErr` 驱动 LT 内核自纠偏且保留修订态不落库）、`on_before_confirm: BeforeConfirmGuardFn`（强制兜底 C17 自定义输入与 C18 敏感字段脱敏）及子代理禁落库守卫（`HITL_FORBIDDEN_IN_SUBAGENT`）；
  - 新增 `ExcelHitlGranularityInspector`（采信内核真源 `latest_user_text`、实测行数校准防虚报、轮次分桶自纠偏额度与混合意图尊重用户聚合诉求）与 `ExcelExportHitlSpec.show_granularity_notice` 确认卡粒度/告警展示。
- 依赖对齐 `tidaltolabs-agent-core>=1.0.0b5`，全能力插件版本统一升至 `1.0.0b5`。

## [1.0.0-beta.4] - 2026-12-13

### 新增与工程基线
- **通用多轮 HITL 确认与签批直通底座（C17/C18）**：新增 `HitlDraft`、`HitlDraftStore`、`InMemoryHitlDraftStore`（严格属主/会话/模式隔离与一次性 CAS 消费）与 `MultiRoundHitlConfirmHook`（强制 `allow_custom_input=True`、`confirm` 0-LLM 直通发车且服务端敏感载荷绝不回传浏览器、`revise` 多轮修订上限保护、`cancel` 销毁无副作用），并接入 `ExcelExportCapability` 与 `ReportCapability`；
- **深度报告与 Excel 导出深度加固（C19/C26）**：`DeepReportExecutor` 新增 `locked_outline` 跳过 Stage A、Stage A/D 分离容错、CommonMark 围栏状态机、`stage_timeouts` 与 `post_process_markdown`；`ExcelExportExecutor` 升级为异步线程池写盘、支持 `AsyncIterable`、双探针协作取消、`Decimal` 防放大/保精、精确词边界 ID 识别及全工作簿公式注入转义；
- **安全阀、常驻网关与评测增强**：`AhoCorasickMatcher` 升级 `NFKD + casefold` 与可选 ASCII 词边界，`SemanticSafetyRechecker` 支持重叠滑窗与超时 `fail_closed`，`TwoStageSafetyGuardHook` 支持 `modes` 过滤与标准 `GuardSource` 遥测；修复 `DailyTurnQuotaGuard`、`LoopAwareConcurrencyGate`、`TurnClaimHeartbeat` 并发与释放边界，增强 `eval` 子包 `main_only`、`reply_sha256` 零原文缓存疑点检测与 `KernelBoundaryGuard`。

## [1.0.0-beta.3] - 2026-12-13

### 新增与工程基线
- 核心底座依赖全部升级对齐 `tidaltolabs-agent-protocol>=1.0.0b3`、`tidaltolabs-agent-llm>=1.0.0b3`、`tidaltolabs-agent-core>=1.0.0b3` 与 `tidaltolabs-agent-runtime>=1.0.0b3`，随全生态统一发布 `v1.0.0-beta.3`（PEP 440 `1.0.0b3`），能力插件与守卫逻辑与 `v1.0.0-beta.2` 保持一致；
- CI `release.yml` 将 PyPI OIDC `attestations` 从 `false` 恢复为 `true`（消除 `Loss of provenance`），并为 wheel 隔离烟雾测试增加 `--refresh`。

## [1.0.0-beta.2] - 2026-12-13

### 新增与加固
- 核心底座依赖全部升级对齐 `tidaltolabs-agent-protocol>=1.0.0b2`、`tidaltolabs-agent-llm>=1.0.0b2`、`tidaltolabs-agent-core>=1.0.0b2` 与 `tidaltolabs-agent-runtime>=1.0.0b2`；
- **新增官方 `StateReconciler` 扩展插件（`gateway.GatewayQuotaReconciler`）**：在步前协调阶段以 `run_id` 幂等扣减用户自然日配额，支持超限 `429` 阻断（`DAILY_QUOTA_EXCEEDED`）或上下文预算优雅降级；
- **`[safety]` 长文本绕过与 `fail_closed` 加固**：`AhoCorasickMatcher.scan_spans()` 返回精确命中区间，`SemanticSafetyRechecker` 采用围绕命中区间的多不重叠滑窗抽取（覆盖长前缀后的末尾注入）取代 `text[:2000]` 截断，`recheck()` 外层异常 100% 收口为 `fail_closed` 并对 `evaluate()` 报错脱敏；
- **`[scheduler]` 租户隔离与调度鲁棒性**：`schedule_list_jobs` / `schedule_toggle_job` 严格按 `ctx.user_id` 隔离并校验属主（禁止越权返 `JOB_ACCESS_DENIED`），支持 `cron_expr` 与 `timezone`；`build_headless_schedule_trigger` 补齐 `content_reset` 清草稿与 `ErrorPayload` 抛错使调度器记录 `failed`；
- **`[eval]` 真 LT 契约闭环**：`DecisionTraceCollector` / `summarize_trace_events()` 平铺 `fields` 并记录 `subagent_id`、`GoldenEvalRunner` / `RemoteSseEvalRunner` 自动采集 `phase_changed`、`HitlRequestEventPayload`、`llm_calls` 并改调 `judge.evaluate_with_timeout()`；`CoverageGuard` 切换公开 `registry.list_all_specs()`；`KernelBoundaryGuard` 强化静态 `+` 拼接与 `f-string` 及顶层 `side_table` 扫描；
- **`[gateway]` 并发与内存治理**：`DailyTurnQuotaGuard.charge()` 优先调用单步原子 `charge_once`（`InMemoryQuotaStore` 锁保护 + LRU 淘汰，`RedisQuotaStoreAdapter` 单条 Lua 脚本）；`BoundedTtlCache` 增加 `RLock`、修复 `set(..., ttl_seconds=0)` 单条立即过期、cgroup 读取默认 5s 节流；`SessionDebounceBatcher.drain()` 支持排空拒收新请求（含 `permanent` 模式）并记录 `_ack_fn` 异常日志；
- **`[excel]` / `[report]` / `[im]` / `[pdf]` 收口**：`ExcelExportExecutor` 复用到 `StreamingDualSheetWorkbookWriter`（修复超 11 位长数字精度失真，移除可选依赖里多余 `openpyxl`）；`DeepReportExecutor` 移除吞异常假报告并隔离每上下文 `_is_cancelled`、`ReportCapability` 默认关闭关键词快车道 `enable_fast_route=False`；`ThrottledCardStreamSink` 处理 `error` 帧与 `max_preview_chars` 上限；`pdf/client.py` 清理死代码并复用 `normalize_pdf_filename`。

## [1.0.0-beta.1] - 2026-12-13

### 新增
- **安全扩展 (`[safety]`)**：新增 `TwoStageSafetyGuardHook`、`SafetyCapability`、`AhoCorasickMatcher`、`normalize_for_safety` 与 `SemanticSafetyRechecker`，提供 Unicode 规范化/零宽剥离、确定性词库命中拦截及语义 fail-closed 复核闭环。
- **网关扩展 (`[gateway]`)**：新增 `SlashCommandRouterHook`（`CommandSpec`/`CommandHandler`）无耦合斜杠命令路由，以及支持 cgroup 内存高水位感知驱逐与 TTL/LRU 淘汰的 `BoundedTtlCache`（`read_cgroup_memory_ratio`）。
- **评测扩展 (`[eval]`)**：新增 `DecisionTraceCollector`（基于 `ContextVar`、轮内折叠与状态迁移监听器打点）与 `KernelBoundaryGuard`（AST 级内核边界业务标识符扫描守卫）。

### 变更
- 核心底座依赖全面对齐至 `tidaltolabs-agent-protocol>=1.0.0b1`、`tidaltolabs-agent-llm>=1.0.0b1`、`tidaltolabs-agent-core>=1.0.0b1` 与 `tidaltolabs-agent-runtime>=1.0.0b1`。

## [0.7.0] - 2026-12-13

### Changed & Added
- 核心依赖升级对齐 `tidaltolabs-agent-protocol>=0.5.1`、`tidaltolabs-agent-core>=0.8.0` 与 `tidaltolabs-agent-runtime>=0.5.0`；
- 打通 `[eval]` 套件引擎与规则/评审/基线模块：
  - `EvalCaseResult` 自动采集 `tool_calls`、`tool_results`、`completion_tokens`、`user_text` 与 `case_metadata`（100% 向后兼容）；
  - 新增 `case_result_to_rule_turn()` 与 `suite_report_to_baseline()`，支持从 `EvalSuiteReport` 一键产出零原文脱敏基线并直通 `diff_eval_baselines`；
  - `GoldenEvalRunner` 与 `RemoteSseEvalRunner` 支持可选挂载 `rule_engine: EvalRuleEngine` 与 `judge: LlmReplyJudge` 联动判定与旁路评分；
- 增强 `[report]` 扩展能力：
  - `DeepReportExecutor` 新增可选 `plan_prompt_builder`、`draft_prompt_builder`、`chat_options_builder` 与协作取消回调 `is_cancelled`；
  - `SingleReportPerTurnGateHook` 将工具名集合 `tool_names` 与承诺短语 `promise_phrases` 参数化，方便不同宿主定制报告工具契约。

## [0.6.0] - 2026-12-13

### Changed & Added
- 核心依赖升级对齐 `tidaltolabs-agent-protocol>=0.5.0`、`tidaltolabs-agent-llm>=0.3.0` 与 `tidaltolabs-agent-core>=0.7.0`；
- 新增 `[im]`（`tidaltolabs.agent_plugins.im`）：
  - `ThrottledCardStreamSink`、`ProcessCardRenderer`、`ProcessCardState` 与 `ProcessStepView`：消费 SSE v1 帧流，提供零闪卡延迟懒建卡、基于 `StepStartPayload.hidden`/`is_meta` 自动隐藏元步骤、目的级 `×N` 折叠、节流 PATCH、HITL/重置/异常强刷及 100% Fail-Open 熔断；
  - `FeishuProcessCardRenderer`、`build_feishu_process_card`、`build_feishu_text_reply_card`、`build_feishu_approval_card` / `build_feishu_resolved_approval_card` / `build_feishu_superseded_approval_card`、`neutralize_mention_tags`、`neutralize_card_contents`、`split_markdown_for_cards` 与 `deliver_final_card_reply`：完整支持飞书 Schema 2.0 回调、`@所有人` 标签净化、表格重表头与代码围栏无损分页及放大攻击防护；
- 新增 `[gateway]`（`tidaltolabs.agent_plugins.gateway`）：
  - `DailyTurnQuotaGuard`、`QuotaDecision`、`AsyncQuotaStore`、`InMemoryQuotaStore`、`RedisQuotaStoreAdapter` 与 `LoopAwareConcurrencyGate`：提供自然日幂等对话配额闸（`first_over` 单次提示与 Fail-Open）及跨事件循环安全全局并发闸；
  - `InFlightRegistry`、`MonotonicWatermarkStore`、`SessionDebounceBatcher`、`DebounceBatch` 与 `TurnClaimHeartbeat`：提供进程内在途登记簿、有界 LRU 单调收尾水位线、自适应去抖批处理与三步优雅 `drain` 及分布式占用心跳续期；
- 增强 `[eval]`（`tidaltolabs.agent_plugins.eval`）：
  - 新增 `EvalRuleEngine`、`RuleTurnResult`、`RuleEvaluation`、`EvalTraceView`、`EvalUsageSummary` 与 `apply_repeat_cache_buster`：支持确定性行为硬门禁与词法软失败拆分、`any_of` 多路径及防网关缓存零宽 nonce；
  - 新增 `LlmReplyJudge`、`JudgeResult`、`parse_judge_scores` 与 `make_agent_llm_judge_call`：支持版本化提示词指纹、`JSONDecoder.raw_decode` 容错提取、旁路超时保护及与 `LlmRouter` 联动的关思考评分；
  - 新增 `build_eval_baseline`、`diff_eval_baselines` 与 `render_baseline_diff_markdown`：提供零原文脱敏基线构建、疑似缓存检出、安全下降告警与按用例配对均值 z 检验对比；
  - 新增 `CoverageGuard`、`CoverageExemption`、`CoverageReport`、`extract_case_references`、`load_cases_from_yaml_dir` 与 `scan_branch_calls_ast`：提供强/弱正向工具引用与分支覆盖门禁及三纪律棘轮豁免校验（`[eval]` 可选依赖新增 `pyyaml>=6.0`）。

## [0.5.0] - 2026-12-11

### Added & Changed
- `[excel]`：将双 Sheet 流式专业导出与丰富字段分布/周期覆盖画像下沉为通用底座：
  - 新增 `RichCoverageProfiler`：单趟流式 O(1) 内存采集日期周期范围（`period_coverage`）、低基数分类维度 Top-5 分布（`dimension_distributions`）、字段完整性（`column_completeness`）与自适应列宽，`build_summary()` 输出标准覆盖摘要字典；
  - 新增 `StreamingDualSheetWorkbookWriter`：基于 `XlsxWriter` (`constant_memory=True`, `strings_to_formulas=False`) 写入 `数据明细` 与 `数据说明与覆盖摘要` 四段式专业双 Sheet `.xlsx` 文件，内置脱敏列头标注、ID 防丢精与 `abort()` 异常清理；
  - 新增 `build_timestamped_export_filename()` 并在 `normalize_excel_cell()` 与 `StreamingDualSheetWorkbookWriter` 支持 `escape_formulas` 开关（兼顾 CSV 防注入转义与 `strings_to_formulas=False` 原文保真场景）。

## [0.4.0] - 2026-12-11

### Changed
- 核心依赖升级对齐 `tidaltolabs-agent-protocol>=0.4.0`、`tidaltolabs-agent-core>=0.5.0` 与 `tidaltolabs-agent-runtime>=0.4.0`；
- 全栈装配集成测试新增 `InMemoryAuditStore` 审计落库与 `TurnSnapshot` 持久化快照联合校验，验证与控制平面扩展能力端到端兼容。

## [0.3.0] - 2026-12-11

### Changed & Added
- 核心依赖升级对齐 `tidaltolabs-agent-protocol>=0.3.0`、`tidaltolabs-agent-core>=0.4.0` 与 `tidaltolabs-agent-runtime>=0.3.0`；
- `[pdf]`：`PdfRenderClient` 底层重构为直接委托 `tidaltolabs.morphdoc.MorphdocClient`（可选依赖 `tidaltolabs-morphdoc>=0.1.0`），保持全部公开契约与 `PDF_*` 错误码向后兼容；
- `[excel]`：新增 `ColumnCoverageProfile` 与单遍流式画像器 `StreamingCoverageProfiler`，`ExcelExportExecutor` 升级为基于 `XlsxWriter` (`constant_memory=True`) 的双 Sheet（明细 + 数据覆盖率与字段画像）流式导出；
- `[eval]`：新增面向远端 SSE 服务端的并发评测器 `RemoteSseEvalRunner` 与 `DecisionTelemetryProbe` / `TelemetrySummary` 遥测对比探针。

## [0.2.0] - 2026-12-11

### Changed & Added
- `[pdf]`：升级 `PdfRenderClient` 全面对齐 `morphdoc-server v0.5.0` HTTP 契约（`/health/ready`、`/api/v1/themes` 白名单过滤与 `pageDefaults.margins -> defaultMargins` 归一化、`/api/v1/render/preview-html`、`/api/v1/render/pdf` 强 `%PDF-` 魔数校验、响应头页数提取、400/413/429/504/503 精确异常映射与并发信号量控制），新增导出 `DEFAULT_MARGINS`、`ReportThemeSummary`、`RenderedPreviewHtml`、`RenderedPdf` 与 `normalize_pdf_filename`。
- `[excel]`：新增并导出零 `openpyxl` 依赖的通用安全原语 `display_width`、`normalize_excel_cell`（长整型/前导零防丢精、NaN 清洗与公式转义）及 `sanitize_export_filename`；同步依赖升级至 `tidaltolabs-agent-llm>=0.2.0` 与 `tidaltolabs-agent-core>=0.2.0`。

## [0.1.0] - 2026-12-10

### Added
- `[pdf]`：`PdfRenderClient`、`PdfExportExecutor` 与 `PdfCapability`，对接同源分页 PDF 服务渲染导出。
- `[report]`：`ReportCapability`、`DeepReportExecutor`、`ReportFastRouteHook`、`SingleReportPerTurnGateHook`，实现 4 阶段无业务硬编码报告流水线及 `markdown-echarts`/`markdown-mermaid` 校验保护。
- `[excel]`：`ExcelExportCapability`、`ExcelExportExecutor` 与 `sanitize_spreadsheet_cell`，支持流式分组导出及防公式注入清洗。
- `[scheduler]`：`SchedulerCapability` 与 `build_headless_schedule_trigger`，内置高风险创建/启停 HITL 审批联动与定时无头触发。
- `[eval]`：`GoldenEvalRunner`、`EvalCase`、`EvalSuiteReport`，支持黄金用例批量回放评测、缓存命中与 P95 延时统计及失败复盘报告。
