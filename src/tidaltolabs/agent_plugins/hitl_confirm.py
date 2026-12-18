"""通用多轮 HITL 确认骨架（含强制自定义输入出口、属主/TTL 校验与一次性 CAS 消费）。"""

from __future__ import annotations

import inspect
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from tidaltolabs.agent_core import (
    AgentContext,
    BeforeToolVerdict,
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

from tidaltolabs.agent_plugins._version import __version__

logger = logging.getLogger(__name__)

_SYSTEM_RESERVED_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {"taskUid", "task_uid", "draftId", "draft_id", "taskKind", "task_kind"}
)
_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")

DEFAULT_PROTECTED_ARG_KEYS: frozenset[str] = frozenset(
    {"sql", "export_ticket", "ticket_id", "space_code", "datasource_id"}
)


# 兼容性冻结策略：HITL 草案存储原语（HitlDraft / HitlDraftStore / InMemoryHitlDraftStore / RedisHitlDraftStore）
# 已下沉至 `tidaltolabs.agent_runtime.hitl_store`，此处的重导出将在 `1.x` 主版本周期内保持零报错静默兼容，
# 推荐新代码直接从 `tidaltolabs.agent_runtime.hitl_store` 导入，本转发最早于 `2.0.0` 移除。
try:
    from tidaltolabs.agent_runtime.hitl_store import (
        HitlDraft,
        HitlDraftStore,
        InMemoryHitlDraftStore,
        RedisHitlDraftStore,
    )
except ImportError as exc:  # pragma: no cover - 仅当未安装 agent-runtime 时触发指引
    raise ImportError(
        f"tidaltolabs.agent_plugins.hitl_confirm 需要 tidaltolabs-agent-runtime>={__version__},<2.0；"
        "请安装 tidaltolabs-agent-runtime 或带 runtime 的 extra（如 [report]/[excel]/[scheduler]）。"
    ) from exc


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
