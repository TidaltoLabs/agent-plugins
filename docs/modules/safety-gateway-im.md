# 安全审查、网关治理与 IM 流式卡片 (`safety` / `gateway` / `im`)

本手册涵括入站内容安全闸、微服务/Bot 入口级限流与斜杠命令、以及企业 IM 群聊（飞书 Card 2.0）的流式过程卡接入方式。

---

## 1. 两阶段入站内容安全闸 (`safety`)

针对恶意 Prompt 注入与违禁词汇的“O(N) 词库初筛 + LLM 语境语义复核”两级防御：

| 组件 | 关键签名 / 参数默认值 | 说明 |
|---|---|---|
| `normalize_for_safety(text: str) -> str` | — | NFKD 分解归一化、清除零宽隐形字符与 ASCII 大小写折叠（`casefold`）混淆防护 |
| `AhoCorasickMatcher(words, *, ascii_word_boundary=False)` | `.scan(text)` / `.scan_spans(text)` | 纯 Python 标准库构建的多模式 AC 自动机，`ascii_word_boundary` 可防英文子串误杀 |
| `SemanticSafetyRechecker` | `slot='chat.main', max_attempts=1, max_tokens=256, window_radius=400, max_excerpt_chars=4000, max_batches=4, overlap_chars=200, timeout_seconds=8.0` | 命中敏感词后，截取命中点上下文窗口送 LLM 判定是否属于正常业务/技术讨论误报 |
| `TwoStageSafetyGuardHook` | `matcher, *, order=5, failure_policy='fail_closed', rechecker=None, refuse_message=..., error_code='SAFETY_CONTENT_BLOCKED', modes=None` | 实现 `PreTurnGuardHook`；未配 `rechecker` 时词库命中即拦截；复核超时或异常严格按 `fail_closed` 拒绝 |
| `SafetyCapability` | `SafetyCapability(hook)` | 通过 `app.register_capability(...)` 一键接入 |

---

## 2. 网关治理、斜杠命令与内存水位缓存 (`gateway`)

### 2.1 斜杠命令路由（`gateway/commands.py`）

- `CommandSpec(name, handler, aliases=(), description='')`
- `SlashCommandRouterHook(commands=(), *, order=5, failure_policy='fail_open', case_sensitive=False)`：识别 `/ping`、`/help` 等命令零 LLM 调用直接返回 `RouteDirectAnswer`。

### 2.2 幂等配额与调谐器（`gateway/admission.py`, `gateway/reconciler.py`）

- `AsyncQuotaStore`（`InMemoryQuotaStore(max_entries=10000)` 与 `RedisQuotaStoreAdapter(redis_client)`）：支持原子 `charge_once(counter_key, marker_key, *, ttl_seconds)` 避免重复计费。
- `DailyTurnQuotaGuard(store, *, daily_limit, timezone_name='Asia/Shanghai', key_prefix='agent')` -> `QuotaDecision(over, count, limit, first_over)`。
- `GatewayQuotaReconciler(quota_guard, *, order=5, failure_policy='fail_closed', block_on_over_limit=True, over_limit_context_window=None)`：挂载为 `StateReconciler`，在 `reconcile` 阶段拦截超配额请求或自动降级缩减上下文窗口。
- `LoopAwareConcurrencyGate(max_concurrent=...)`：通过 `async with gate.slot():` 控制并发回合上限。

### 2.3 去抖批处理、在途登记与 cgroup 内存缓存（`gateway/reliability.py`, `gateway/cache.py`）

- `InFlightRegistry(stale_after_seconds=600.0)` / `MonotonicWatermarkStore(max_entries=2000)`：消息防重放与单调水线保护。
- `SessionDebounceBatcher(*, handler, ack_fn=None, delay_resolver=0.0, in_flight=None, sleep_fn=None)`：针对 IM 用户短时间连续发送多条消息执行会话级防抖合并（所有构造参数均为仅关键字 keyword-only），优雅停机调用 `await drain(timeout_seconds=25.0, cancel_grace_seconds=5.0)`。
- `TurnClaimHeartbeat(*, try_claim_fn, renew_fn, release_fn, heartbeat_interval_seconds=20.0, stale_after_seconds=90.0, sleep_fn=None)`：分布式抢占与自动续租分布式回合执行权（所有构造参数均为 keyword-only）。
- `BoundedTtlCache(max_entries=1024, ttl_seconds=300.0, high_memory_ratio=0.85, memory_ratio_reader=read_cgroup_memory_ratio)`：容器内存逼近 `85%` cgroup 限额时自动加速淘汰防止 OOM。

---

## 3. IM 过程卡流式接入 (`im`)

面向飞书/钉钉等不支持原生长连接 SSE 的 IM 渠道，提供“延迟建卡 + 节流 PATCH 更新”状态机：

1. **`ThrottledCardStreamSink`**：
   - `initial_delay_seconds: float = 2.5`（极快问答直接在延迟期内完成，避免闪出一张临时“正在思考”卡片再瞬间替换）；
   - `min_patch_interval_seconds: float = 0.6`（遵守 IM 开放平台 QPS 限流）；
   - `max_visible_steps: int = 6`（合并同类连续调用为 `×N` 紧凑展示）；
   - 收到 `hitl_request` 或调用 `aclose()` 时立即无视节流强制刷新卡片。
   - 方法：`await sink.on_frame(frame)`、`await sink.aclose(error_text=None)`。
2. **飞书 Schema 2.0 渲染与安全清洗（`im/feishu.py`）**：
   - 渲染器：`FeishuProcessCardRenderer(preview_max_chars=1500)` 与工具函数 `build_feishu_process_card`、`build_feishu_text_reply_card`、`build_feishu_approval_card`、`build_feishu_resolved_approval_card`、`build_feishu_superseded_approval_card`、`deliver_final_card_reply`；
   - 超长内容切分：`split_markdown_for_cards(text, max_chars=8000)`；
   - 安全中和：`neutralize_mention_tags`（防止模型输出 `<at user_id="all">` 引发全员 @ 轰炸）、`neutralize_card_contents`、`escape_feishu_markdown`。
