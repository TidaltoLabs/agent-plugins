"""通用多轮 HITL 确认骨架（含强制自定义输入出口、属主/TTL 校验与一次性 CAS 消费）。"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import logging
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from tidaltolabs.agent_core import (
    AgentContext,
    BeforeToolVerdict,
    CoreError,
    ModeSpec,
    RouteContinue,
    RouteDirectAnswer,
    RouteDispatchAsync,
    RouteHitlPause,
    RouteVerdict,
    ToolCallRequest,
    ToolPauseHitl,
    ToolProceed,
    ToolShortCircuitErr,
    ToolSpec,
    TurnInput,
)
from tidaltolabs.agent_protocol import HitlRequestPayload

logger = logging.getLogger(__name__)

_SYSTEM_RESERVED_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {"taskUid", "task_uid", "draftId", "draft_id", "taskKind", "task_kind"}
)
_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")

DEFAULT_PROTECTED_ARG_KEYS: frozenset[str] = frozenset(
    {"sql", "export_ticket", "ticket_id", "space_code", "datasource_id"}
)


@dataclass(frozen=True)
class HitlDraft:
    """挂起等待用户多轮确认/修订的重量级任务草案（严格隔离公开表单字段与受保护内部参数）。"""

    draft_id: str
    task_kind: str
    tool_name: str
    user_id: str
    conversation_uid: str
    mode: str = "default"
    round_num: int = 1
    max_revisions: int = 3
    title: str = ""
    public_args: dict[str, Any] = field(default_factory=dict)
    protected_payload: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


class HitlDraftStore(Protocol):
    """多轮 HITL 草案持久化端口协议（下游宿主可替换为 Redis / DB 实现以支持多副本部署）。"""

    async def save(self, draft: HitlDraft, *, ttl_seconds: int = 1800) -> HitlDraft:
        """保存草案并设置过期时间。"""
        ...

    async def get(self, draft_id: str) -> HitlDraft | None:
        """只读探查未过期草案（用于区分草案归属 task_kind，不消费）。"""
        ...

    async def consume(
        self,
        draft_id: str,
        *,
        user_id: str | int,
        conversation_uid: str | None = None,
        mode: str | None = None,
    ) -> HitlDraft | None:
        """原子一次性 CAS 消费草案：严格校验 TTL、属主、会话与模式，不匹配或已消费返回 None。"""
        ...

    async def delete(self, draft_id: str) -> bool:
        """主动删除指定草案。"""
        ...


class InMemoryHitlDraftStore:
    """零外部依赖的进程内多轮 HITL 草案存储（单调时钟 TTL + LRU 淘汰 + 原子 CAS 消费）。"""

    def __init__(
        self,
        *,
        max_entries: int = 2000,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._clock = clock or time.monotonic
        self._lock = asyncio.Lock()
        self._entries: OrderedDict[str, tuple[HitlDraft, float]] = OrderedDict()

    def _prune_expired(self, now: float) -> None:
        expired = [k for k, (_, exp) in self._entries.items() if now >= exp]
        for k in expired:
            self._entries.pop(k, None)

    async def save(self, draft: HitlDraft, *, ttl_seconds: int = 1800) -> HitlDraft:
        eff_ttl = max(1, int(ttl_seconds))
        now_mono = self._clock()
        now_wall = time.time()
        stored = HitlDraft(
            draft_id=draft.draft_id,
            task_kind=draft.task_kind,
            tool_name=draft.tool_name,
            user_id=str(draft.user_id),
            conversation_uid=str(draft.conversation_uid or ""),
            mode=str(draft.mode or "default"),
            round_num=max(1, int(draft.round_num)),
            max_revisions=max(1, int(draft.max_revisions)),
            title=str(draft.title or ""),
            public_args=copy.deepcopy(draft.public_args),
            protected_payload=copy.deepcopy(draft.protected_payload),
            created_at=draft.created_at or now_wall,
            expires_at=now_wall + eff_ttl,
            metadata=copy.deepcopy(draft.metadata),
        )
        async with self._lock:
            self._prune_expired(now_mono)
            self._entries[stored.draft_id] = (stored, now_mono + eff_ttl)
            self._entries.move_to_end(stored.draft_id)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
        return self._clone_draft(stored)

    @staticmethod
    def _clone_draft(draft: HitlDraft) -> HitlDraft:
        """返回草案深拷贝隔离副本，避免调用方修改嵌套字典/列表污染进程内缓存。"""
        return HitlDraft(
            draft_id=draft.draft_id,
            task_kind=draft.task_kind,
            tool_name=draft.tool_name,
            user_id=draft.user_id,
            conversation_uid=draft.conversation_uid,
            mode=draft.mode,
            round_num=draft.round_num,
            max_revisions=draft.max_revisions,
            title=draft.title,
            public_args=copy.deepcopy(draft.public_args),
            protected_payload=copy.deepcopy(draft.protected_payload),
            created_at=draft.created_at,
            expires_at=draft.expires_at,
            metadata=copy.deepcopy(draft.metadata),
        )

    async def get(self, draft_id: str) -> HitlDraft | None:
        now_mono = self._clock()
        async with self._lock:
            entry = self._entries.get(draft_id)
            if entry is None:
                return None
            draft, exp = entry
            if now_mono >= exp:
                self._entries.pop(draft_id, None)
                return None
            self._entries.move_to_end(draft_id)
            return self._clone_draft(draft)

    async def consume(
        self,
        draft_id: str,
        *,
        user_id: str | int,
        conversation_uid: str | None = None,
        mode: str | None = None,
    ) -> HitlDraft | None:
        """原子一次性 CAS 消费草案：严格校验 TTL、属主、会话与模式，任何空值或跨边界访问一律拒绝。"""
        now_mono = self._clock()
        async with self._lock:
            entry = self._entries.get(draft_id)
            if entry is None:
                return None
            draft, exp = entry
            if now_mono >= exp:
                self._entries.pop(draft_id, None)
                return None
            if str(draft.user_id) != str(user_id):
                return None
            # 严格会话隔离：草案绑定会话必须与消费方完全一致，禁止传 None/"" 绕过
            if draft.conversation_uid != str(conversation_uid or ""):
                return None
            # 严格模式隔离：非 default 模式草案禁止传 None/"" 绕过，显式传 mode 时必须精确匹配
            if mode is not None:
                if draft.mode != str(mode):
                    return None
            elif draft.mode and draft.mode != "default":
                return None
            self._entries.pop(draft_id, None)
            return self._clone_draft(draft)

    async def delete(self, draft_id: str) -> bool:
        async with self._lock:
            return self._entries.pop(draft_id, None) is not None


_REDIS_CONSUME_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then
  return {'ERR', 'NOT_FOUND'}
end
local ok, doc = pcall(cjson.decode, raw)
if not ok or type(doc) ~= 'table' then
  redis.call('DEL', KEYS[1])
  return {'ERR', 'CORRUPT'}
end
local exp_at = tonumber(doc['expires_at'] or 0)
local now_wall = tonumber(ARGV[5]) or 0
if exp_at and exp_at > 0 and now_wall >= exp_at then
  redis.call('DEL', KEYS[1])
  return {'ERR', 'EXPIRED'}
end
if tostring(doc['user_id'] or '') ~= ARGV[1] then
  return {'ERR', 'MISMATCH'}
end
if tostring(doc['conversation_uid'] or '') ~= ARGV[2] then
  return {'ERR', 'MISMATCH'}
end
local dmode = tostring(doc['mode'] or 'default')
if ARGV[3] == '1' then
  if dmode ~= ARGV[4] then
    return {'ERR', 'MISMATCH'}
  end
else
  if dmode ~= '' and dmode ~= 'default' then
    return {'ERR', 'MISMATCH'}
  end
end
redis.call('DEL', KEYS[1])
return {'OK', raw}
"""


def _validate_draft_id(draft_id: str) -> str:
    """校验 draft_id 安全性，严禁 `{`/`}`/空白/控制字符，防止 Redis Cluster hash-tag 逃逸或 key 错配。"""
    if not isinstance(draft_id, str) or not draft_id:
        raise ValueError("非法的 HITL draft_id：不能为空")
    for ch in draft_id:
        code = ord(ch)
        if ch in "{}" or code <= 0x20 or code == 0x7F:
            raise ValueError(f"非法的 HITL draft_id（禁止包含空白、控制字符或大括号）: {draft_id!r}")
    return draft_id


def _decode_redis_text(val: Any) -> str:
    if isinstance(val, (bytes, bytearray)):
        return bytes(val).decode("utf-8")
    return str(val)


def _serialize_draft(draft: HitlDraft) -> str:
    return json.dumps(
        {
            "draft_id": draft.draft_id,
            "task_kind": draft.task_kind,
            "tool_name": draft.tool_name,
            "user_id": str(draft.user_id),
            "conversation_uid": str(draft.conversation_uid or ""),
            "mode": str(draft.mode or "default"),
            "round_num": max(1, int(draft.round_num)),
            "max_revisions": max(1, int(draft.max_revisions)),
            "title": str(draft.title or ""),
            "public_args": draft.public_args,
            "protected_payload": draft.protected_payload,
            "created_at": float(draft.created_at),
            "expires_at": float(draft.expires_at),
            "metadata": draft.metadata,
        },
        ensure_ascii=False,
    )


def _deserialize_draft(raw: Any) -> HitlDraft:
    doc = json.loads(_decode_redis_text(raw))
    if not isinstance(doc, Mapping):
        raise ValueError("Redis HITL 草案载荷非 JSON 对象")
    return HitlDraft(
        draft_id=str(doc["draft_id"]),
        task_kind=str(doc["task_kind"]),
        tool_name=str(doc["tool_name"]),
        user_id=str(doc["user_id"]),
        conversation_uid=str(doc.get("conversation_uid") or ""),
        mode=str(doc.get("mode") or "default"),
        round_num=max(1, int(doc.get("round_num") or 1)),
        max_revisions=max(1, int(doc.get("max_revisions") or 3)),
        title=str(doc.get("title") or ""),
        public_args=dict(doc.get("public_args") or {}),
        protected_payload=dict(doc.get("protected_payload") or {}),
        created_at=float(doc.get("created_at") or 0.0),
        expires_at=float(doc.get("expires_at") or 0.0),
        metadata=dict(doc.get("metadata") or {}),
    )


class RedisHitlDraftStore:
    """基于 Redis Cluster hash-tag 与 5-ARGV Lua 原子脚本的多副本 HITL 草案存储（满足 C43 / D16）。"""

    def __init__(
        self,
        redis_client: Any = None,
        *,
        redis_provider: Callable[[], Any] | None = None,
        key_prefix: str = "hitl:draft:",
        use_hash_tag: bool = True,
        fail_open: bool = False,
        fallback_store: HitlDraftStore | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._redis_client = redis_client
        self._redis_provider = redis_provider
        self._key_prefix = str(key_prefix or "hitl:draft:")
        self._use_hash_tag = bool(use_hash_tag)
        self._fail_open = bool(fail_open)
        self._fallback_store: HitlDraftStore | None = (
            fallback_store if fallback_store is not None else (InMemoryHitlDraftStore() if self._fail_open else None)
        )
        self._clock = clock or time.time

    def _build_key(self, draft_id: str) -> str:
        safe_id = _validate_draft_id(draft_id)
        return f"{self._key_prefix}{{{safe_id}}}" if self._use_hash_tag else f"{self._key_prefix}{safe_id}"

    async def _resolve_client(self) -> Any:
        if self._redis_client is not None:
            return self._redis_client
        if self._redis_provider is not None:
            client = self._redis_provider()
            if inspect.isawaitable(client):
                client = await client
            return client
        return None

    def _handle_unavailable(self, op_name: str, exc: Exception | None = None) -> HitlDraftStore:
        if self._fail_open and self._fallback_store is not None:
            logger.warning("[agent_plugins.hitl] Redis 存储不可用（%s），fail_open=True 降级至本地兜底存储", op_name)
            return self._fallback_store
        raise CoreError(
            "HITL_DRAFT_STORE_UNAVAILABLE",
            f"分布式 HITL 草案存储不可用（{op_name}），已按 Fail-Closed 策略拒绝操作。",
            status_code=503,
        ) from exc

    async def save(self, draft: HitlDraft, *, ttl_seconds: int = 1800) -> HitlDraft:
        key = self._build_key(draft.draft_id)
        eff_ttl = max(1, int(ttl_seconds))
        now_wall = float(self._clock())
        stored = HitlDraft(
            draft_id=draft.draft_id,
            task_kind=draft.task_kind,
            tool_name=draft.tool_name,
            user_id=str(draft.user_id),
            conversation_uid=str(draft.conversation_uid or ""),
            mode=str(draft.mode or "default"),
            round_num=max(1, int(draft.round_num)),
            max_revisions=max(1, int(draft.max_revisions)),
            title=str(draft.title or ""),
            public_args=copy.deepcopy(draft.public_args),
            protected_payload=copy.deepcopy(draft.protected_payload),
            created_at=draft.created_at or now_wall,
            expires_at=now_wall + eff_ttl,
            metadata=copy.deepcopy(draft.metadata),
        )
        rds = await self._resolve_client()
        if rds is None:
            return await self._handle_unavailable("save").save(stored, ttl_seconds=eff_ttl)
        try:
            await rds.set(key, _serialize_draft(stored), ex=eff_ttl)
            return InMemoryHitlDraftStore._clone_draft(stored)
        except ValueError:
            raise
        except Exception as exc:
            return await self._handle_unavailable("save", exc).save(stored, ttl_seconds=eff_ttl)

    async def get(self, draft_id: str) -> HitlDraft | None:
        key = self._build_key(draft_id)
        rds = await self._resolve_client()
        if rds is None:
            return await self._handle_unavailable("get").get(draft_id)
        try:
            raw = await rds.get(key)
            if raw is None:
                return None
            try:
                draft = _deserialize_draft(raw)
            except (ValueError, KeyError, TypeError):
                await rds.delete(key)
                return None
            if draft.expires_at > 0 and float(self._clock()) >= draft.expires_at:
                await rds.delete(key)
                return None
            return InMemoryHitlDraftStore._clone_draft(draft)
        except Exception as exc:
            return await self._handle_unavailable("get", exc).get(draft_id)

    async def _consume_without_lua(
        self,
        rds: Any,
        key: str,
        *,
        user_id: str | int,
        conversation_uid: str | None,
        mode: str | None,
    ) -> HitlDraft | None:
        raw = await rds.get(key)
        if raw is None:
            return None
        try:
            draft = _deserialize_draft(raw)
        except (ValueError, KeyError, TypeError):
            await rds.delete(key)
            return None
        if draft.expires_at > 0 and float(self._clock()) >= draft.expires_at:
            await rds.delete(key)
            return None
        if str(draft.user_id) != str(user_id):
            return None
        if draft.conversation_uid != str(conversation_uid or ""):
            return None
        if mode is not None:
            if draft.mode != str(mode):
                return None
        elif draft.mode and draft.mode != "default":
            return None
        # 非 Lua 客户端降级路径依赖 DEL 返回值区分谁赢得一次性消费权，防止并发双消费
        deleted = await rds.delete(key)
        if int(deleted or 0) == 0:
            return None
        return InMemoryHitlDraftStore._clone_draft(draft)

    async def consume(
        self,
        draft_id: str,
        *,
        user_id: str | int,
        conversation_uid: str | None = None,
        mode: str | None = None,
    ) -> HitlDraft | None:
        """基于 5-ARGV Lua 原子脚本一次性 CAS 消费草案：错属主不删键、过期立即删键。"""
        key = self._build_key(draft_id)
        rds = await self._resolve_client()
        if rds is None:
            return await self._handle_unavailable("consume").consume(
                draft_id,
                user_id=user_id,
                conversation_uid=conversation_uid,
                mode=mode,
            )
        exp_uid = str(user_id)
        exp_conv = str(conversation_uid or "")
        mode_specified = "1" if mode is not None else "0"
        exp_mode = str(mode) if mode is not None else "default"
        now_wall = str(float(self._clock()))

        eval_fn = getattr(rds, "eval", None)
        if callable(eval_fn):
            try:
                res = eval_fn(_REDIS_CONSUME_LUA, 1, key, exp_uid, exp_conv, mode_specified, exp_mode, now_wall)
                if inspect.isawaitable(res):
                    res = await res
            except NotImplementedError:
                pass
            except Exception as exc:
                return await self._handle_unavailable("consume", exc).consume(
                    draft_id,
                    user_id=user_id,
                    conversation_uid=conversation_uid,
                    mode=mode,
                )
            else:
                if not isinstance(res, (list, tuple)) or len(res) < 2:
                    return None
                status = _decode_redis_text(res[0])
                if status != "OK":
                    return None
                try:
                    return InMemoryHitlDraftStore._clone_draft(_deserialize_draft(res[1]))
                except (ValueError, KeyError, TypeError):
                    await rds.delete(key)
                    return None
        try:
            return await self._consume_without_lua(
                rds,
                key,
                user_id=user_id,
                conversation_uid=conversation_uid,
                mode=mode,
            )
        except Exception as exc:
            return await self._handle_unavailable("consume", exc).consume(
                draft_id,
                user_id=user_id,
                conversation_uid=conversation_uid,
                mode=mode,
            )

    async def delete(self, draft_id: str) -> bool:
        key = self._build_key(draft_id)
        rds = await self._resolve_client()
        if rds is None:
            return await self._handle_unavailable("delete").delete(draft_id)
        try:
            deleted = await rds.delete(key)
            return bool(int(deleted or 0) > 0)
        except Exception as exc:
            return await self._handle_unavailable("delete", exc).delete(draft_id)


@dataclass(frozen=True)
class HitlResolutionVerification:
    """只读 HITL 回执预校验结果（不消费、不修改底层草案）。"""

    matched: bool
    valid: bool
    action: Literal["confirm", "revise", "cancel"] | None = None
    reason_code: str = "OK"
    draft: HitlDraft | None = None


@dataclass(frozen=True)
class DraftInspectionResult:
    """HITL 草案落库前预检结果（LT 扩展点：不通过时驱动内核以 ToolShortCircuitErr 自纠偏）。"""

    ok: bool = True
    hint: str = ""
    error_code: str = "HITL_DRAFT_VALIDATION_FAILED"
    granularity: str | None = None
    warnings: tuple[str, ...] = ()
    metadata_patch: dict[str, Any] = field(default_factory=dict)


DraftRequestBuilderFn = Callable[[HitlDraft, AgentContext], HitlRequestPayload | Awaitable[HitlRequestPayload]]
DraftDispatchPayloadFn = Callable[
    [HitlDraft, dict[str, Any], AgentContext],
    dict[str, Any] | Awaitable[dict[str, Any]],
]
DraftImmediateReplyFn = Callable[[HitlDraft, dict[str, Any]], str]
AmbiguityDetectorFn = Callable[[ToolCallRequest, AgentContext], bool | Awaitable[bool]]
DraftInspectorFn = Callable[
    [HitlDraft, ToolCallRequest, AgentContext],
    DraftInspectionResult | Awaitable[DraftInspectionResult],
]
DraftEnricherFn = Callable[
    [HitlDraft, ToolCallRequest, AgentContext],
    HitlDraft | Mapping[str, Any] | None | Awaitable[HitlDraft | Mapping[str, Any] | None],
]
ReviseHandlerFn = Callable[
    [HitlDraft, dict[str, Any], str, AgentContext],
    RouteVerdict | None | Awaitable[RouteVerdict | None],
]
BeforeConfirmGuardFn = Callable[
    [HitlDraft, dict[str, Any], AgentContext],
    RouteVerdict | None | Awaitable[RouteVerdict | None],
]


def _snake_to_camel(key: str) -> str:
    parts = key.split("_")
    if len(parts) <= 1:
        return key
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:] if p)


def _camel_to_snake(key: str) -> str:
    return re.sub(r"([A-Z])", lambda m: f"_{m.group(1).lower()}", key).lstrip("_")


def _expand_protected_keys(protected_keys: Collection[str]) -> frozenset[str]:
    expanded: set[str] = set()
    for raw in protected_keys:
        k = str(raw).strip()
        if not k:
            continue
        expanded.add(k)
        expanded.add(_snake_to_camel(k))
        expanded.add(_camel_to_snake(k))
    return frozenset(expanded)


def _strip_keys_recursive(obj: Any, blocked: frozenset[str]) -> Any:
    if isinstance(obj, Mapping):
        return {
            str(k): _strip_keys_recursive(v, blocked)
            for k, v in obj.items()
            if str(k) not in blocked
        }
    if isinstance(obj, list):
        return [_strip_keys_recursive(it, blocked) for it in obj]
    if isinstance(obj, tuple):
        return [_strip_keys_recursive(it, blocked) for it in obj]
    return obj


def sanitize_hitl_request_payload(
    payload: HitlRequestPayload,
    protected_keys: Collection[str] = DEFAULT_PROTECTED_ARG_KEYS,
) -> HitlRequestPayload:
    """纯函数：自动双向展开 snake/camel 保护键，递归剥离 `initial_values`、`metadata` 与 `fields` 中的敏感键。"""
    blocked = _expand_protected_keys(protected_keys)
    if not blocked:
        return payload
    cleaned_initial = _strip_keys_recursive(dict(payload.initial_values or {}), blocked)
    cleaned_meta = _strip_keys_recursive(dict(payload.metadata or {}), blocked)
    cleaned_fields = [f for f in payload.fields if f.name not in blocked]
    return payload.model_copy(
        update={
            "initial_values": cleaned_initial,
            "metadata": cleaned_meta,
            "fields": cleaned_fields,
        }
    )


def strip_protected_dict_keys(
    data: Mapping[str, Any],
    protected_keys: Collection[str] = DEFAULT_PROTECTED_ARG_KEYS,
) -> dict[str, Any]:
    """按双向展开的受保护键集合递归剥离摘要字典中的全部内部字段，绝不回传敏感载荷。"""
    blocked = _expand_protected_keys(protected_keys)
    if not blocked:
        return dict(data)
    res: Any = _strip_keys_recursive(dict(data), blocked)
    return dict(res) if isinstance(res, Mapping) else {}


def _extract_user_values(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """从 HitlResolution.payload 中提取用户编辑后的表单值（兼容顶层字典与 `{values: {...}}` 两种形态）。"""
    if not payload:
        return {}
    nested = payload.get("values")
    if isinstance(nested, Mapping):
        return dict(nested)
    return {k: v for k, v in payload.items() if k not in {"selectedOptionIds", "selected_option_ids"}}


class MultiRoundHitlConfirmHook:
    """通用多轮 HITL 确认与签批直通 Hook（同时实现 `TurnRouterHook` 与 `BeforeToolHook`）。

    约束遵循：
    - C17：强制保证所有发出的 `HitlRequestPayload` 开启 `allow_custom_input=True`，避免预设选项不足导致流程卡死；
    - C18：`confirm` 在 `route` 阶段 0 次 LLM 推理直通发车；`revise` 携带表单修改与 `custom_input` 回流主循环；
      `cancel` 销毁草案无副作用；服务端受保护字段 (`protected_payload`) 永不被前端回写覆盖。
    """

    def __init__(
        self,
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
    ) -> None:
        self.order = int(order)
        self.failure_policy: Literal["fail_open", "fail_closed"] = failure_policy
        self._tool_names = frozenset(str(n) for n in tool_names if str(n))
        self._task_kind = str(task_kind)
        self._draft_store = draft_store
        self._request_builder = request_builder
        self._confirm_policy = confirm_policy
        self._ambiguity_detector = ambiguity_detector
        self._protected_keys = _expand_protected_keys(protected_arg_keys)
        self._dispatch_payload_builder = dispatch_payload_builder
        self._immediate_reply_builder = immediate_reply_builder
        self._on_confirmed_dispatch = on_confirmed_dispatch
        self._draft_inspector = draft_inspector
        self._draft_enricher = draft_enricher
        self._on_revise = on_revise
        self._on_before_confirm = on_before_confirm
        self._max_revisions = max(1, int(max_revisions))
        self._ttl_seconds = max(60, int(ttl_seconds))
        self._modes = frozenset(str(m) for m in modes) if modes is not None else None
        self._default_custom_label = default_custom_input_label
        self._default_custom_placeholder = default_custom_input_placeholder
        self._expose_tool_name_in_metadata = expose_tool_name_in_metadata
        if self._confirm_policy == "when_ambiguous" and self._ambiguity_detector is None:
            logger.warning(
                "[agent_plugins.hitl] task_kind=%s 配置了 confirm_policy='when_ambiguous' "
                "但未提供 ambiguity_detector，将跳过确认拦截",
                self._task_kind,
            )

    def _mode_matches(self, mode_name: str) -> bool:
        return self._modes is None or mode_name in self._modes

    def _prev_draft_extra_key(self) -> str:
        return f"_hitl_prev_draft_{self._task_kind}"

    def _is_own_draft_id(self, request_id: str) -> bool:
        """精确匹配 `hitl_{task_kind}_{12hex}` 格式，避免不同 task_kind 前缀互相碰撞误拦截。"""
        prefix = f"hitl_{self._task_kind}_"
        if not request_id.startswith(prefix):
            return False
        suffix = request_id[len(prefix) :]
        return len(suffix) == 12 and all(ch in _HEX_CHARS for ch in suffix)

    def _should_expose_tool_name(self, ctx: AgentContext) -> bool:
        if callable(self._expose_tool_name_in_metadata):
            return bool(self._expose_tool_name_in_metadata(ctx))
        return bool(self._expose_tool_name_in_metadata)

    async def verify_resolution(
        self,
        turn: TurnInput,
        mode: ModeSpec,
        ctx: AgentContext,
    ) -> HitlResolutionVerification:
        """只读预校验 HITL 回执（不消费草案），用于提前检查属主/会话/过期与修订配额。"""
        res = turn.hitl_resolution
        if res is None or not res.request_id or not self._mode_matches(mode.name):
            return HitlResolutionVerification(matched=False, valid=False, reason_code="NO_RESOLUTION")
        try:
            peek = await self._draft_store.get(res.request_id)
        except ValueError:
            return HitlResolutionVerification(matched=False, valid=False, reason_code="INVALID_REQUEST_ID")
        if peek is None:
            own = self._is_own_draft_id(res.request_id)
            return HitlResolutionVerification(
                matched=own,
                valid=False,
                reason_code="EXPIRED_OR_MISSING" if own else "NOT_OUR_DRAFT",
            )
        if peek.task_kind != self._task_kind:
            return HitlResolutionVerification(matched=False, valid=False, reason_code="NOT_OUR_DRAFT")
        if (
            str(peek.user_id) != str(ctx.user_id)
            or peek.conversation_uid != str(ctx.conversation_uid or "")
            or peek.mode != str(mode.name)
        ):
            return HitlResolutionVerification(
                matched=True,
                valid=False,
                reason_code="OWNERSHIP_MISMATCH",
                draft=peek,
            )
        eff_action: Literal["confirm", "revise", "cancel"] = (
            "cancel"
            if (res.action == "cancel" or res.approved is False or res.selected_option_id == "cancel")
            else ("revise" if res.action == "revise" else "confirm")
        )
        custom_text = (res.custom_input or "").strip()
        is_revise = (
            eff_action == "revise"
            or res.selected_option_id == "revise"
            or (eff_action == "confirm" and bool(custom_text))
        )
        final_action: Literal["confirm", "revise", "cancel"] = (
            "cancel" if eff_action == "cancel" else ("revise" if is_revise else "confirm")
        )
        if is_revise and peek.round_num >= peek.max_revisions:
            return HitlResolutionVerification(
                matched=True,
                valid=False,
                action="revise",
                reason_code="REVISION_LIMIT_REACHED",
                draft=peek,
            )
        return HitlResolutionVerification(
            matched=True,
            valid=True,
            action=final_action,
            reason_code="OK",
            draft=peek,
        )

    async def route(self, turn: TurnInput, mode: ModeSpec, ctx: AgentContext) -> RouteVerdict:
        """在 `route` 阶段拦截针对本 `task_kind` 草案的确认、修订与取消回执。"""
        res = turn.hitl_resolution
        if res is None or not res.request_id or not self._mode_matches(mode.name):
            return RouteContinue()

        # 先只读探测草案归属的 task_kind，避免多插件共存时误消费其他插件的草案
        try:
            peek = await self._draft_store.get(res.request_id)
        except ValueError:
            return RouteContinue()
        if peek is None:
            # 仅精确匹配本插件 draft_id 规范时才回报过期提示，避免前缀碰撞误拦截其他插件草案
            if self._is_own_draft_id(res.request_id):
                return RouteDirectAnswer(
                    content="该确认草案已过期或已被处理，请重新发起请求以生成最新确认方案。"
                )
            return RouteContinue()
        if peek.task_kind != self._task_kind:
            return RouteContinue()

        draft = await self._draft_store.consume(
            res.request_id,
            user_id=ctx.user_id,
            conversation_uid=ctx.conversation_uid,
            mode=mode.name,
        )
        if draft is None:
            return RouteDirectAnswer(
                content="无权操作该确认草案，或草案已在其他请求中被消费，请重新发起。"
            )

        # 解析最终动作：显式 cancel、approved is False 或选中 cancel 选项均视作取消；缺省 action 按 confirm 处理
        eff_action = (
            "cancel"
            if (res.action == "cancel" or res.approved is False or res.selected_option_id == "cancel")
            else (res.action or "confirm")
        )
        custom_text = (res.custom_input or "").strip()
        user_values = _extract_user_values(res.payload)

        if eff_action == "cancel":
            label = draft.title or self._task_kind
            suffix = f"（备注：{custom_text}）" if custom_text else ""
            return RouteDirectAnswer(content=f"已取消「{label}」操作，未提交任何后台任务{suffix}。")

        # 显式选择 revise，或在 confirm 动作下同时填写了非空自定义修订意见，均进入多轮修订，绝不静默丢弃用户意见
        is_revise = (
            eff_action == "revise"
            or res.selected_option_id == "revise"
            or (eff_action == "confirm" and bool(custom_text))
        )
        if is_revise:
            if draft.round_num >= draft.max_revisions:
                # 已达最大修订上限：安全回存原草案（保留完整 protected_payload），禁止绕过最终确认擅自发车
                remaining_ttl = max(60, int(draft.expires_at - time.time())) if draft.expires_at else self._ttl_seconds
                await self._draft_store.save(draft, ttl_seconds=remaining_ttl)
                return RouteDirectAnswer(
                    content=(
                        f"已达到最大修订轮次上限（{draft.max_revisions} 轮），无法继续修订。"
                        "请基于当前确认卡直接点击「确认」执行（勿再填写修改意见），或点击「取消」重新发起。"
                    )
                )
            next_round = draft.round_num + 1
            blocked_keys = self._protected_keys | _SYSTEM_RESERVED_PAYLOAD_KEYS
            sanitized_revise_values = {k: v for k, v in user_values.items() if k not in blocked_keys}
            if self._on_revise is not None:
                revise_verdict = self._on_revise(draft, sanitized_revise_values, custom_text, ctx)
                if inspect.isawaitable(revise_verdict):
                    revise_verdict = await revise_verdict
                if revise_verdict is not None:
                    # on_revise 直接接管裁决（如 0-LLM 原地重发卡片或直接回复），清除前序跨轮指针防串态
                    ctx.extras.pop(self._prev_draft_extra_key(), None)
                    if isinstance(revise_verdict, RouteHitlPause):
                        cleaned_pause = sanitize_hitl_request_payload(revise_verdict.request, self._protected_keys)
                        pause_meta = dict(cleaned_pause.metadata or {})
                        if not self._should_expose_tool_name(ctx):
                            pause_meta.pop("toolName", None)
                        enforced_pause_req = cleaned_pause.model_copy(
                            update={
                                "allow_custom_input": True,
                                "metadata": pause_meta,
                                "custom_input_label": (
                                    cleaned_pause.custom_input_label or self._default_custom_label
                                ),
                                "custom_input_placeholder": (
                                    cleaned_pause.custom_input_placeholder or self._default_custom_placeholder
                                ),
                            }
                        )
                        return RouteHitlPause(request=enforced_pause_req)
                    return revise_verdict
            ctx.extras[self._prev_draft_extra_key()] = draft
            directive_parts = [
                f"[多轮 HITL 修订反馈] 当前为「{draft.title or draft.task_kind}」"
                f"第 {draft.round_num} 轮确认后的修订请求。",
                f"原草案公开参数：{json.dumps(draft.public_args, ensure_ascii=False)}",
            ]
            if sanitized_revise_values:
                directive_parts.append(f"用户表单修改项：{json.dumps(sanitized_revise_values, ensure_ascii=False)}")
            if custom_text:
                directive_parts.append(f"用户自定义修改意见：{custom_text}")
            directive_parts.append(
                f"请结合上述意见调整参数/口径或大纲后，再次调用 {draft.tool_name} 产出第 {next_round} 轮确认草案。"
            )
            return RouteContinue(user_directives=["\n".join(directive_parts)])

        # 确认签批直通发车（0 次多余 LLM 推理）：剔除受保护字段与系统保留键，绝不被前端回写篡改
        blocked_keys = self._protected_keys | _SYSTEM_RESERVED_PAYLOAD_KEYS
        sanitized_user_values = {k: v for k, v in user_values.items() if k not in blocked_keys}
        if self._dispatch_payload_builder is not None:
            built = self._dispatch_payload_builder(draft, sanitized_user_values, ctx)
            if inspect.isawaitable(built):
                built = await built
            dispatch_payload = dict(built)
            # 二次兜底锁定受保护字段不被回写破坏
            for pk, pv in draft.protected_payload.items():
                dispatch_payload[pk] = pv
        else:
            dispatch_payload = {
                **draft.public_args,
                **sanitized_user_values,
                **draft.protected_payload,
            }
        dispatch_payload.setdefault("taskUid", f"{self._task_kind[:3]}_{uuid.uuid4().hex[:10]}")
        dispatch_payload.setdefault("title", draft.title or f"{self._task_kind}任务")

        # 确认派发前守卫扩展点（草案已 CAS 消费；如返回非空 RouteVerdict 则强制兜底 C17/C18 后直接接管裁决）
        if self._on_before_confirm is not None:
            guard_verdict = self._on_before_confirm(draft, dispatch_payload, ctx)
            if inspect.isawaitable(guard_verdict):
                guard_verdict = await guard_verdict
            if guard_verdict is not None:
                if isinstance(guard_verdict, RouteDispatchAsync):
                    base_summary = (
                        guard_verdict.summary_payload
                        if guard_verdict.summary_payload is not None
                        else guard_verdict.payload
                    )
                    safe_summary = strip_protected_dict_keys(base_summary, self._protected_keys)
                    return RouteDispatchAsync(
                        task_kind=guard_verdict.task_kind,
                        payload=guard_verdict.payload,
                        immediate_reply=guard_verdict.immediate_reply,
                        summary_payload=safe_summary,
                    )
                if isinstance(guard_verdict, RouteHitlPause):
                    enforced_pause_req = guard_verdict.request.model_copy(
                        update={
                            "allow_custom_input": True,
                            "custom_input_label": (
                                guard_verdict.request.custom_input_label or self._default_custom_label
                            ),
                            "custom_input_placeholder": (
                                guard_verdict.request.custom_input_placeholder
                                or self._default_custom_placeholder
                            ),
                        }
                    )
                    return RouteHitlPause(request=enforced_pause_req)
                return guard_verdict

        if self._on_confirmed_dispatch is not None:
            self._on_confirmed_dispatch(draft, dispatch_payload, ctx)

        immediate_reply = (
            self._immediate_reply_builder(draft, dispatch_payload)
            if self._immediate_reply_builder is not None
            else f"已按您确认的方案提交「{dispatch_payload['title']}」后台任务，完成后将自动呈现在会话中。"
        )
        # 遵循 C18：公开摘要必须递归剥离全部受保护内部字段，严禁经 SSE/账本回传浏览器
        public_summary = strip_protected_dict_keys(dispatch_payload, self._protected_keys)
        return RouteDispatchAsync(
            task_kind=draft.task_kind,
            payload=dispatch_payload,
            summary_payload=public_summary,
            immediate_reply=immediate_reply,
        )

    async def before_tool(
        self,
        call: ToolCallRequest,
        spec: ToolSpec | None,
        mode: ModeSpec,
        ctx: AgentContext,
    ) -> BeforeToolVerdict:
        """在目标重量级委派工具执行前拦截并生成多轮 HITL 确认草案。"""
        _ = spec
        if (
            self._confirm_policy == "never"
            or call.name not in self._tool_names
            or not self._mode_matches(mode.name)
        ):
            return ToolProceed()

        # 子代理上下文（depth > 0）严禁落库 HITL 草案，防止保留工具前缀时误调产生孤儿草案
        if ctx.depth > 0:
            return ToolShortCircuitErr(
                error_code="HITL_FORBIDDEN_IN_SUBAGENT",
                hint=f"子代理内禁止调用需人工确认的委派工具「{call.name}」，请仅完成只读取证并返回主助手。",
            )

        if self._confirm_policy == "when_ambiguous":
            if self._ambiguity_detector is None:
                return ToolProceed()
            ambiguous = self._ambiguity_detector(call, ctx)
            if inspect.isawaitable(ambiguous):
                ambiguous = await ambiguous
            if not ambiguous:
                return ToolProceed()

        # 仅只读获取前序修订草案，待预检/落库/构卡全部成功后再移除，防止异常导致修订态丢失
        prev_draft = ctx.extras.get(self._prev_draft_extra_key())
        round_num = (prev_draft.round_num + 1) if isinstance(prev_draft, HitlDraft) else 1

        raw_args = dict(call.arguments or {})
        public_args: dict[str, Any] = {}
        protected_payload: dict[str, Any] = (
            dict(prev_draft.protected_payload) if isinstance(prev_draft, HitlDraft) else {}
        )
        for k, v in raw_args.items():
            if k in self._protected_keys:
                protected_payload[k] = v
            else:
                public_args[k] = v

        draft_id = f"hitl_{self._task_kind}_{uuid.uuid4().hex[:12]}"
        title = str(public_args.get("title") or public_args.get("topic") or call.name)
        draft_meta: dict[str, Any] = {"callId": call.call_id}
        draft = HitlDraft(
            draft_id=draft_id,
            task_kind=self._task_kind,
            tool_name=call.name,
            user_id=str(ctx.user_id),
            conversation_uid=str(ctx.conversation_uid or ""),
            mode=mode.name,
            round_num=round_num,
            max_revisions=self._max_revisions,
            title=title,
            public_args=public_args,
            protected_payload=protected_payload,
            metadata=draft_meta,
        )

        # LT 草案前置预检：不通过时直接返回 ToolShortCircuitErr 驱动模型自纠偏，不落库不弹卡且保留 prev_draft
        if self._draft_inspector is not None:
            insp = self._draft_inspector(draft, call, ctx)
            if inspect.isawaitable(insp):
                insp = await insp
            if not insp.ok:
                return ToolShortCircuitErr(
                    error_code=str(insp.error_code or "HITL_DRAFT_VALIDATION_FAILED"),
                    hint=str(insp.hint or "当前提交草案未通过前置校验，请按提示调整后再重新调用。"),
                )
            if insp.granularity:
                draft_meta["granularity"] = str(insp.granularity)
            if insp.warnings:
                draft_meta["inspectionWarnings"] = [str(w) for w in insp.warnings if str(w).strip()]
            if insp.metadata_patch:
                draft_meta.update(dict(insp.metadata_patch))
            draft = HitlDraft(
                draft_id=draft.draft_id,
                task_kind=draft.task_kind,
                tool_name=draft.tool_name,
                user_id=draft.user_id,
                conversation_uid=draft.conversation_uid,
                mode=draft.mode,
                round_num=draft.round_num,
                max_revisions=draft.max_revisions,
                title=draft.title,
                public_args=draft.public_args,
                protected_payload=draft.protected_payload,
                metadata=draft_meta,
            )

        if self._draft_enricher is not None:
            enriched = self._draft_enricher(draft, call, ctx)
            if inspect.isawaitable(enriched):
                enriched = await enriched
            if isinstance(enriched, HitlDraft):
                draft = enriched
            elif isinstance(enriched, Mapping):
                upd_pub = dict(draft.public_args)
                if isinstance(enriched.get("public_args"), Mapping):
                    upd_pub.update(dict(enriched["public_args"]))
                upd_prot = dict(draft.protected_payload)
                if isinstance(enriched.get("protected_payload"), Mapping):
                    upd_prot.update(dict(enriched["protected_payload"]))
                upd_meta = dict(draft.metadata)
                if isinstance(enriched.get("metadata"), Mapping):
                    upd_meta.update(dict(enriched["metadata"]))
                upd_title = str(enriched.get("title") or draft.title)
                draft = HitlDraft(
                    draft_id=draft.draft_id,
                    task_kind=draft.task_kind,
                    tool_name=draft.tool_name,
                    user_id=draft.user_id,
                    conversation_uid=draft.conversation_uid,
                    mode=draft.mode,
                    round_num=draft.round_num,
                    max_revisions=draft.max_revisions,
                    title=upd_title,
                    public_args=upd_pub,
                    protected_payload=upd_prot,
                    created_at=draft.created_at,
                    expires_at=draft.expires_at,
                    metadata=upd_meta,
                )

        saved = await self._draft_store.save(draft, ttl_seconds=self._ttl_seconds)

        try:
            req_res = self._request_builder(saved, ctx)
            if inspect.isawaitable(req_res):
                req_res = await req_res
        except Exception:
            await self._draft_store.delete(saved.draft_id)
            raise

        # 强制守卫 C17：必须开启自定义输入出口并绑定服务端 draft_id
        merged_meta = dict(req_res.metadata or {})
        merged_meta.setdefault("taskKind", saved.task_kind)
        if self._should_expose_tool_name(ctx):
            merged_meta.setdefault("toolName", saved.tool_name)
        else:
            merged_meta.pop("toolName", None)
        merged_meta["round"] = saved.round_num
        merged_meta["maxRevisions"] = saved.max_revisions
        revisions_exhausted = saved.round_num >= saved.max_revisions
        merged_meta["revisionsExhausted"] = revisions_exhausted
        if "granularity" in saved.metadata:
            merged_meta.setdefault("granularity", saved.metadata["granularity"])
        if "inspectionWarnings" in saved.metadata:
            merged_meta.setdefault("inspectionWarnings", list(saved.metadata["inspectionWarnings"]))

        eff_options = list(req_res.options)
        if revisions_exhausted:
            eff_options = [opt for opt in eff_options if opt.id != "revise"]

        enforced_req = sanitize_hitl_request_payload(
            req_res.model_copy(
                update={
                    "request_id": saved.draft_id,
                    "options": eff_options,
                    "allow_custom_input": True,
                    "custom_input_label": req_res.custom_input_label or self._default_custom_label,
                    "custom_input_placeholder": req_res.custom_input_placeholder or self._default_custom_placeholder,
                    "metadata": merged_meta,
                }
            ),
            self._protected_keys,
        )
        ctx.extras.pop(self._prev_draft_extra_key(), None)
        return ToolPauseHitl(request=enforced_req)


__all__ = [
    "AmbiguityDetectorFn",
    "BeforeConfirmGuardFn",
    "DEFAULT_PROTECTED_ARG_KEYS",
    "DraftDispatchPayloadFn",
    "DraftEnricherFn",
    "DraftImmediateReplyFn",
    "DraftInspectionResult",
    "DraftInspectorFn",
    "DraftRequestBuilderFn",
    "HitlDraft",
    "HitlDraftStore",
    "HitlResolutionVerification",
    "InMemoryHitlDraftStore",
    "MultiRoundHitlConfirmHook",
    "RedisHitlDraftStore",
    "ReviseHandlerFn",
    "sanitize_hitl_request_payload",
]
