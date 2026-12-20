"""多轮 HITL 确认骨架的配置对象、数据模型、回调类型与纯载荷清洗辅助。"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from tidaltolabs.agent_core import AgentContext, ToolCallRequest
from tidaltolabs.agent_core.hooks import RouteVerdict
from tidaltolabs.agent_protocol import HitlRequestPayload

from tidaltolabs.agent_plugins._sanitize import (
    DEFAULT_PROTECTED_ARG_KEYS,
    _expand_protected_keys,
    _strip_keys_recursive,
)

if TYPE_CHECKING:
    from tidaltolabs.agent_runtime.hitl_store import HitlDraft, HitlDraftStore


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


DraftRequestBuilderFn = Callable[[Any, AgentContext], HitlRequestPayload | Awaitable[HitlRequestPayload]]
DraftDispatchPayloadFn = Callable[
    [Any, dict[str, Any], AgentContext],
    dict[str, Any] | Awaitable[dict[str, Any]],
]
DraftImmediateReplyFn = Callable[[Any, dict[str, Any]], str]
AmbiguityDetectorFn = Callable[[ToolCallRequest, AgentContext], bool | Awaitable[bool]]
DraftInspectorFn = Callable[
    [Any, ToolCallRequest, AgentContext],
    DraftInspectionResult | Awaitable[DraftInspectionResult],
]
DraftEnricherFn = Callable[
    [Any, ToolCallRequest, AgentContext],
    Any | Mapping[str, Any] | None | Awaitable[Any | Mapping[str, Any] | None],
]
ReviseHandlerFn = Callable[
    [Any, dict[str, Any], str, AgentContext],
    RouteVerdict | None | Awaitable[RouteVerdict | None],
]
BeforeConfirmGuardFn = Callable[
    [Any, dict[str, Any], AgentContext],
    RouteVerdict | None | Awaitable[RouteVerdict | None],
]


@dataclass(frozen=True, kw_only=True)
class HitlPolicyConfig:
    """多轮 HITL 确认策略、保护键与运行时限额配置。"""

    confirm_policy: Literal["always", "when_ambiguous", "never"] = "always"
    protected_arg_keys: Collection[str] = DEFAULT_PROTECTED_ARG_KEYS
    max_revisions: int = 3
    ttl_seconds: int = 1800
    order: int = 15
    modes: Collection[str] | None = None
    failure_policy: Literal["fail_open", "fail_closed"] = "fail_closed"


@dataclass(frozen=True, kw_only=True)
class HitlCallbacks:
    """多轮 HITL 确认流程的可选业务扩展回调集合。"""

    ambiguity_detector: AmbiguityDetectorFn | None = None
    dispatch_payload_builder: DraftDispatchPayloadFn | None = None
    immediate_reply_builder: DraftImmediateReplyFn | None = None
    on_confirmed_dispatch: Callable[[Any, dict[str, Any], AgentContext], None] | None = None
    draft_inspector: DraftInspectorFn | None = None
    draft_enricher: DraftEnricherFn | None = None
    on_revise: ReviseHandlerFn | None = None
    on_before_confirm: BeforeConfirmGuardFn | None = None


@dataclass(frozen=True, kw_only=True)
class HitlUiDefaults:
    """多轮 HITL 确认卡片的默认交互文案与元信息显隐配置。"""

    default_custom_input_label: str = "其他补充或修改意见"
    default_custom_input_placeholder: str = "若预设选项不符合需求，请直接输入调整要求"
    expose_tool_name_in_metadata: bool | Callable[[AgentContext], bool] = True


@dataclass(frozen=True, kw_only=True)
class HitlConfirmConfig:
    """聚合 `MultiRoundHitlConfirmHook` 必需绑定与三分层策略/回调/UI 配置对象。"""

    tool_names: Collection[str]
    task_kind: str
    draft_store: HitlDraftStore
    request_builder: DraftRequestBuilderFn
    policy: HitlPolicyConfig = field(default_factory=HitlPolicyConfig)
    callbacks: HitlCallbacks = field(default_factory=HitlCallbacks)
    ui: HitlUiDefaults = field(default_factory=HitlUiDefaults)


def sanitize_hitl_request_payload(
    payload: HitlRequestPayload,
    protected_keys: Collection[str] = DEFAULT_PROTECTED_ARG_KEYS,
) -> HitlRequestPayload:
    """纯函数：自动双向展开 snake/camel 保护键并按大小写无关递归剥离 `initial_values`/`metadata`/`fields`。"""
    blocked = _expand_protected_keys(protected_keys)
    if not blocked:
        return payload
    cleaned_initial = _strip_keys_recursive(dict(payload.initial_values or {}), blocked)
    cleaned_meta = _strip_keys_recursive(dict(payload.metadata or {}), blocked)
    cleaned_fields = [f for f in payload.fields if f.name.casefold() not in blocked]
    return payload.model_copy(
        update={
            "initial_values": cleaned_initial,
            "metadata": cleaned_meta,
            "fields": cleaned_fields,
        }
    )


def _extract_user_values(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """从 HitlResolution.payload 中提取用户编辑后的表单值（兼容顶层字典与 `{values: {...}}` 两种形态）。"""
    if not payload:
        return {}
    nested = payload.get("values")
    if isinstance(nested, Mapping):
        return dict(nested)
    return {k: v for k, v in payload.items() if k not in {"selectedOptionIds", "selected_option_ids"}}


def _resolve_action(res: Any) -> tuple[Literal["confirm", "revise", "cancel"], bool, str]:
    """统一解析 HITL 回执动作、是否修订与自定义意见文本。"""
    # 显式 action/selected_option_id 优先于 HitlResolution 默认的 approved=False
    if res.action == "cancel" or res.selected_option_id == "cancel":
        eff_action: Literal["confirm", "revise", "cancel"] = "cancel"
    elif res.action == "revise" or res.selected_option_id == "revise":
        eff_action = "revise"
    elif res.approved is False:
        eff_action = "cancel"
    else:
        eff_action = res.action or "confirm"
    custom_text = (res.custom_input or "").strip()
    is_revise = eff_action == "revise" or (eff_action == "confirm" and bool(custom_text))
    return eff_action, is_revise, custom_text


class _KeyedAsyncLockPool:
    """按 `(event_loop_id, request_id)` 隔离的轻量进程内异步串行锁池（空闲自动回收防泄漏）。"""

    def __init__(self) -> None:
        self._locks: dict[tuple[int, str], tuple[asyncio.Lock, int]] = {}

    @contextlib.asynccontextmanager
    async def acquire(self, key_id: str) -> AsyncIterator[None]:
        key = (id(asyncio.get_running_loop()), key_id)
        entry = self._locks.get(key)
        if entry is None:
            lock = asyncio.Lock()
            self._locks[key] = (lock, 1)
        else:
            lock, cnt = entry
            self._locks[key] = (lock, cnt + 1)
        try:
            async with lock:
                yield
        finally:
            cur = self._locks.get(key)
            if cur is not None:
                cur_lock, cur_cnt = cur
                if cur_cnt <= 1:
                    self._locks.pop(key, None)
                else:
                    self._locks[key] = (cur_lock, cur_cnt - 1)


def _apply_enriched_draft_helper(
    draft_cls: type[Any],
    draft: Any,
    enriched: Any,
    protected_keys: frozenset[str],
) -> Any:
    """合并 `draft_enricher` 返回的草案对象或局部补丁，并强制递归脱敏公开字段。"""
    if isinstance(enriched, draft_cls):
        cleaned_pub = _strip_keys_recursive(dict(enriched.public_args), protected_keys)
        cleaned_meta = _strip_keys_recursive(dict(enriched.metadata), protected_keys)
        return draft_cls(
            draft_id=enriched.draft_id,
            task_kind=enriched.task_kind,
            tool_name=enriched.tool_name,
            user_id=enriched.user_id,
            conversation_uid=enriched.conversation_uid,
            mode=enriched.mode,
            round_num=enriched.round_num,
            max_revisions=enriched.max_revisions,
            title=enriched.title,
            public_args=dict(cleaned_pub) if isinstance(cleaned_pub, Mapping) else {},
            protected_payload=dict(enriched.protected_payload),
            created_at=enriched.created_at,
            expires_at=enriched.expires_at,
            metadata=dict(cleaned_meta) if isinstance(cleaned_meta, Mapping) else {},
        )
    if not isinstance(enriched, Mapping):
        return draft
    upd_pub = dict(draft.public_args)
    if isinstance(enriched.get("public_args"), Mapping):
        cleaned_patch = _strip_keys_recursive(dict(enriched["public_args"]), protected_keys)
        if isinstance(cleaned_patch, Mapping):
            upd_pub.update(dict(cleaned_patch))
    upd_prot = dict(draft.protected_payload)
    if isinstance(enriched.get("protected_payload"), Mapping):
        upd_prot.update(dict(enriched["protected_payload"]))
    upd_meta = dict(draft.metadata)
    if isinstance(enriched.get("metadata"), Mapping):
        cleaned_meta = _strip_keys_recursive(dict(enriched["metadata"]), protected_keys)
        if isinstance(cleaned_meta, Mapping):
            upd_meta.update(dict(cleaned_meta))
    return draft_cls(
        draft_id=draft.draft_id,
        task_kind=draft.task_kind,
        tool_name=draft.tool_name,
        user_id=draft.user_id,
        conversation_uid=draft.conversation_uid,
        mode=draft.mode,
        round_num=draft.round_num,
        max_revisions=draft.max_revisions,
        title=str(enriched.get("title") or draft.title),
        public_args=upd_pub,
        protected_payload=upd_prot,
        created_at=draft.created_at,
        expires_at=draft.expires_at,
        metadata=upd_meta,
    )


def _build_revise_directive(
    consumed_draft: Any,
    sanitized_values: Mapping[str, Any],
    custom_text: str,
    next_round: int,
) -> str:
    """构造回流主循环的多轮 HITL 修订反馈指令。"""
    parts = [
        f"[多轮 HITL 修订反馈] 当前为「{consumed_draft.title or consumed_draft.task_kind}」"
        f"第 {consumed_draft.round_num} 轮确认后的修订请求。",
        f"原草案公开参数：{json.dumps(consumed_draft.public_args, ensure_ascii=False)}",
    ]
    if sanitized_values:
        parts.append(f"用户表单修改项：{json.dumps(sanitized_values, ensure_ascii=False)}")
    if custom_text:
        parts.append(f"用户自定义修改意见：{custom_text}")
    parts.append(
        f"请结合上述意见调整参数/口径或大纲后，再次调用 {consumed_draft.tool_name} 产出第 {next_round} 轮确认草案。"
    )
    return "\n".join(parts)


__all__ = [
    "AmbiguityDetectorFn",
    "BeforeConfirmGuardFn",
    "DraftDispatchPayloadFn",
    "DraftEnricherFn",
    "DraftImmediateReplyFn",
    "DraftInspectionResult",
    "DraftInspectorFn",
    "DraftRequestBuilderFn",
    "HitlCallbacks",
    "HitlConfirmConfig",
    "HitlPolicyConfig",
    "HitlResolutionVerification",
    "HitlUiDefaults",
    "ReviseHandlerFn",
    "_KeyedAsyncLockPool",
    "_apply_enriched_draft_helper",
    "_build_revise_directive",
    "_extract_user_values",
    "_resolve_action",
    "sanitize_hitl_request_payload",
]
