# 多轮 HITL 确认骨架 (`hitl_confirm.py`)

> **模块路径说明**：自 `v1.0.0` 起，`HitlDraft`、`HitlDraftStore`、`InMemoryHitlDraftStore` 与 `RedisHitlDraftStore` 已下沉至 **`tidaltolabs.agent_runtime.hitl_store`**，原 `tidaltolabs.agent_plugins.hitl_confirm` 路径在 `1.x` 周期保留为零报错兼容转发垫片。

`hitl_confirm` 提供生产级**多轮人机协同确认闭环**，支撑 `ExcelExportCapability` 与 `ReportCapability` 的交互式预检、0-LLM 表单局部修订（`revise`）、敏感参数服务端隔离及多 Pod 并发幂等防重消费。

---

## 1. 工作流时序

```mermaid
sequenceDiagram
    participant LLM as "agent-core (LLM)"
    participant Hook as "MultiRoundHitlConfirmHook"
    participant Store as "HitlDraftStore (Redis / InMemory)"
    participant UI as "前端 hitl-form / 用户"
    participant Async as "AsyncExecutionHandler"

    LLM->>Hook: "before_tool() 发起导出/报告工具"
    Hook->>Hook: "draft_enricher -> draft_inspector -> ambiguity_detector"
    Hook->>Store: "save(HitlDraft{public_args, protected_payload})"
    Hook-->>UI: "ToolPauseHitl (request_id=draft_id; metadata含taskKind/toolName/round/maxRevisions/revisionsExhausted)"
    alt "用户选择 revise (action=revise)"
        UI->>Hook: "route() 提交修订后表单 / custom_input"
        Hook->>Hook: "on_revise() 可走 0-LLM 原地修订草案并回显"
        Hook->>Store: "save(round_num + 1)"
    else "用户确认 (action=confirm)"
        UI->>Hook: "route() 提交确认与表单覆盖"
        Hook->>Store: "consume(draft_id, user_id, conversation_uid, mode) Lua 一次性消费"
        Hook->>Hook: "on_before_confirm() 门禁 -> 合并 protected_payload"
        Hook-->>Async: "RouteDispatchAsync 派发真实后台执行"
    end
```

---

## 2. 核心数据模型与默认值

### 2.1 `HitlDraft` / `HitlResolutionVerification` / `DraftInspectionResult`

- **`HitlDraft`**：
  - 标识：`draft_id: str`、`task_kind: str`、`tool_name: str`、`user_id: str`、`conversation_uid: str`、`mode: str = 'default'`
  - 轮次控制：`round_num: int = 1`、`max_revisions: int = 3`
  - 隔离载荷：`title: str = ''`、`public_args: dict = {}`、`protected_payload: dict = {}`（敏感字段如 `DEFAULT_PROTECTED_ARG_KEYS = {'sql', 'export_ticket', 'ticket_id', 'space_code', 'datasource_id'}` 留在服务端草案里，绝不发给前端）
  - 时效：`created_at: float`、`expires_at: float = 0.0`、`metadata: dict = {}`
- **`DraftInspectionResult`**：`ok: bool = True`、`hint: str = ''`、`error_code: str = 'HITL_DRAFT_VALIDATION_FAILED'`、`granularity: str | None = None`、`warnings: tuple[str, ...] = ()`、`metadata_patch: dict = {}`
- **`HitlResolutionVerification`**：`matched: bool`、`valid: bool`、`action: Literal['confirm', 'revise', 'cancel'] | None = None`、`reason_code: str = 'OK'`、`draft: HitlDraft | None = None`

---

## 3. 草案存储（`HitlDraftStore`）

| 实现类 | 构造函数参数与默认值 | 说明 |
|---|---|---|
| `InMemoryHitlDraftStore` | `max_entries: int = 2000`, `clock: Callable[[], float] \| None = None` | 进程内 LRU+TTL 存储（适用于单机或单测） |
| `RedisHitlDraftStore` | `redis_client=None, *, redis_provider=None, key_prefix='hitl:draft:', use_hash_tag=True, fail_open=False, fallback_store=None, clock=None` | **生产推荐**，支持 `redis_provider` 懒连接解析、Redis Cluster `{tag}` 与 **5-ARGV Lua 脚本一次性原子校验属主并消费**；注：默认 `fail_open=False`，无 Redis 单测需显式传 `fail_open=True` 或用 `InMemoryHitlDraftStore` |

Protocol 统一方法：`save(draft, *, ttl_seconds=1800)`、`get(draft_id)`、`consume(draft_id, *, user_id, conversation_uid=None, mode=None)`、`delete(draft_id) -> bool`。

---

## 4. `MultiRoundHitlConfirmHook` 全参数参考

```python
MultiRoundHitlConfirmHook(
    *,
    tool_names: Collection[str],
    task_kind: str,
    draft_store: HitlDraftStore,
    request_builder: DraftRequestBuilderFn,
    confirm_policy: Literal["always", "when_ambiguous", "never"] = "always",
    ambiguity_detector: AmbiguityDetectorFn | None = None,
    protected_arg_keys: Collection[str] = DEFAULT_PROTECTED_ARG_KEYS,
    dispatch_payload_builder: DraftDispatchPayloadFn | None = None,
    immediate_reply_builder: DraftImmediateReplyFn | None = None,
    on_confirmed_dispatch: Callable[[HitlDraft, dict[str, Any], AgentContext], None] | None = None,
    draft_inspector: DraftInspectorFn | None = None,
    draft_enricher: DraftEnricherFn | None = None,
    on_revise: ReviseHandlerFn | None = None,
    on_before_confirm: BeforeConfirmGuardFn | None = None,
    max_revisions: int = 3,
    ttl_seconds: int = 1800,
    order: int = 15,
    modes: Collection[str] | None = None,
    failure_policy: Literal["fail_open", "fail_closed"] = "fail_closed",
    default_custom_input_label: str = "其他补充或修改意见",
    default_custom_input_placeholder: str = "若预设选项不符合需求，请直接输入调整要求",
    expose_tool_name_in_metadata: bool | Callable[[AgentContext], bool] = True,
)
```

### 4.1 关键扩展回调说明

- **`draft_enricher`**：构造确认卡片前运行，用于在生成前异步补全字段清单、`COUNT(*)` 预估行数或可选方案。
- **`draft_inspector`**：质量门禁（例如 `ExcelHitlGranularityInspector`）；校验不通过时直接返回 `ToolShortCircuitErr`，让模型自修正而**不打扰用户**。
- **`on_revise`**：当用户选择修订（`action="revise"`）且仅修改结构化表单参数时，业务可在此原地修改草案并立即重新返回 `RouteHitlPause`，**实现 0-LLM 修订**。
- **`on_before_confirm`**：用户点击确认后、`consume` 成功之后执行最终校验或额度扣减。
- **`verify_resolution(turn, mode, ctx)`**：供外层路由器提前核对当前回执是否合法、是否过期或越权。
- **`sanitize_hitl_request_payload` / `strip_protected_dict_keys`**：强制清洗并防止 `protected_arg_keys` 泄漏或被前端参数覆盖。
