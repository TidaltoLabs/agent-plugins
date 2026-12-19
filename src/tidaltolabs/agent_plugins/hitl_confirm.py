"""通用多轮 HITL 确认骨架（含强制自定义输入出口、属主/TTL 校验与一次性 CAS 消费）。"""

from __future__ import annotations

import inspect
import json
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from tidaltolabs.agent_core import AgentContext, ModeSpec, ToolCallRequest, ToolSpec, TurnInput
from tidaltolabs.agent_core.hooks import (
    BeforeToolVerdict,
    RouteContinue,
    RouteDirectAnswer,
    RouteDispatchAsync,
    RouteHitlPause,
    RouteVerdict,
    ToolPauseHitl,
    ToolProceed,
    ToolShortCircuitErr,
)
from tidaltolabs.agent_protocol import HitlRequestPayload

from tidaltolabs.agent_plugins._version import __version__

if TYPE_CHECKING:
    from tidaltolabs.agent_runtime.hitl_store import HitlDraft, HitlDraftStore

try:
    from tidaltolabs.agent_runtime.hitl_store import HitlDraft as _HitlDraft
except ImportError as exc:  # pragma: no cover - 仅当未安装 agent-runtime 时触发指引
    raise ImportError(
        f"tidaltolabs.agent_plugins.hitl_confirm 需要 tidaltolabs-agent-runtime>={__version__},<2.0；"
        "请安装 tidaltolabs-agent-runtime 或带 runtime 的 extra（如 [report]/[excel]/[scheduler]）。"
    ) from exc

logger = logging.getLogger(__name__)

_SYSTEM_RESERVED_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {"taskUid", "task_uid", "draftId", "draft_id", "taskKind", "task_kind"}
)
_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")

DEFAULT_PROTECTED_ARG_KEYS: frozenset[str] = frozenset(
    {"sql", "export_ticket", "ticket_id", "space_code", "datasource_id"}
)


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


DraftRequestBuilderFn = Callable[[_HitlDraft, AgentContext], HitlRequestPayload | Awaitable[HitlRequestPayload]]
DraftDispatchPayloadFn = Callable[
    [_HitlDraft, dict[str, Any], AgentContext],
    dict[str, Any] | Awaitable[dict[str, Any]],
]
DraftImmediateReplyFn = Callable[[_HitlDraft, dict[str, Any]], str]
AmbiguityDetectorFn = Callable[[ToolCallRequest, AgentContext], bool | Awaitable[bool]]
DraftInspectorFn = Callable[
    [_HitlDraft, ToolCallRequest, AgentContext],
    DraftInspectionResult | Awaitable[DraftInspectionResult],
]
DraftEnricherFn = Callable[
    [_HitlDraft, ToolCallRequest, AgentContext],
    _HitlDraft | Mapping[str, Any] | None | Awaitable[_HitlDraft | Mapping[str, Any] | None],
]
ReviseHandlerFn = Callable[
    [_HitlDraft, dict[str, Any], str, AgentContext],
    RouteVerdict | None | Awaitable[RouteVerdict | None],
]
BeforeConfirmGuardFn = Callable[
    [_HitlDraft, dict[str, Any], AgentContext],
    RouteVerdict | None | Awaitable[RouteVerdict | None],
]


def _snake_to_camel(key: str) -> str:
    parts = key.split("_")
    if len(parts) <= 1:
        return key
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:] if p)


def _camel_to_snake(key: str) -> str:
    return re.sub(r"([A-Z])", lambda m: f"_{m.group(1).lower()}", key).lstrip("_")


_MAX_SANITIZE_DEPTH = 64


def _expand_protected_keys(protected_keys: Collection[str]) -> frozenset[str]:
    """双向展开 snake_case / camelCase 保护键集合并统一 `casefold()` 归一化比较。"""
    expanded: set[str] = set()
    for raw in protected_keys:
        k = str(raw).strip()
        if not k:
            continue
        expanded.add(k.casefold())
        expanded.add(_snake_to_camel(k).casefold())
        expanded.add(_camel_to_snake(k).casefold())
    return frozenset(expanded)


def _strip_keys_recursive(
    obj: Any,
    blocked: frozenset[str],
    *,
    max_depth: int = _MAX_SANITIZE_DEPTH,
    _depth: int = 0,
    _seen: set[int] | None = None,
) -> Any:
    """递归剥离任意嵌套映射/序列中的受保护键（含大小写无关匹配、环检测与深度保护）。"""
    if _depth > max_depth:
        logger.warning("[agent_plugins.hitl] 递归脱敏超过最大深度 %d，已安全截断", max_depth)
        return "[REDACTED_DEPTH]"
    if isinstance(obj, Mapping):
        oid = id(obj)
        seen = _seen if _seen is not None else set()
        if oid in seen:
            logger.warning("[agent_plugins.hitl] 递归脱敏检测到映射循环引用，已安全截断")
            return "[REDACTED_CYCLE]"
        seen.add(oid)
        try:
            return {
                str(k): _strip_keys_recursive(v, blocked, max_depth=max_depth, _depth=_depth + 1, _seen=seen)
                for k, v in obj.items()
                if str(k).casefold() not in blocked
            }
        finally:
            seen.discard(oid)
    if isinstance(obj, (list, tuple)):
        oid = id(obj)
        seen = _seen if _seen is not None else set()
        if oid in seen:
            logger.warning("[agent_plugins.hitl] 递归脱敏检测到序列循环引用，已安全截断")
            return "[REDACTED_CYCLE]"
        seen.add(oid)
        try:
            return [
                _strip_keys_recursive(it, blocked, max_depth=max_depth, _depth=_depth + 1, _seen=seen)
                for it in obj
            ]
        finally:
            seen.discard(oid)
    return obj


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


def strip_protected_dict_keys(
    data: Mapping[str, Any],
    protected_keys: Collection[str] = DEFAULT_PROTECTED_ARG_KEYS,
) -> dict[str, Any]:
    """按双向展开的受保护键集合递归剥离摘要字典中的全部内部字段，绝不回传敏感载荷。"""
    blocked = _expand_protected_keys(protected_keys)
    if not blocked:
        return dict(data)
    res: Any = _strip_keys_recursive(data, blocked)
    return dict(res) if isinstance(res, Mapping) else {}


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
        self._max_revisions = max(0, int(max_revisions))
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

    def _enforce_pause_request(
        self,
        request: HitlRequestPayload,
        ctx: AgentContext,
        *,
        allow_custom_input: bool = True,
    ) -> HitlRequestPayload:
        """统一对暂停确认卡执行递归脱敏、toolName 显隐控制与 C17 自定义输入兜底。"""
        cleaned = sanitize_hitl_request_payload(request, self._protected_keys)
        pause_meta = dict(cleaned.metadata or {})
        if not self._should_expose_tool_name(ctx):
            pause_meta.pop("toolName", None)
        return cleaned.model_copy(
            update={
                "allow_custom_input": allow_custom_input,
                "metadata": pause_meta,
                "custom_input_label": cleaned.custom_input_label or self._default_custom_label,
                "custom_input_placeholder": (
                    cleaned.custom_input_placeholder or self._default_custom_placeholder
                ),
            }
        )

    def _sanitize_nested_values(
        self,
        values: Mapping[str, Any],
        blocked_keys: frozenset[str],
    ) -> dict[str, Any]:
        """递归剥离用户输入表单中的受保护键及系统保留键（含深层嵌套 dict/list）。"""
        cleaned = _strip_keys_recursive(dict(values), blocked_keys)
        return dict(cleaned) if isinstance(cleaned, Mapping) else {}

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
        eff_action, is_revise, _ = _resolve_action(res)
        final_action: Literal["confirm", "revise", "cancel"] = (
            "cancel" if eff_action == "cancel" else ("revise" if is_revise else "confirm")
        )
        if eff_action != "cancel" and is_revise and peek.round_num >= peek.max_revisions:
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
            if self._is_own_draft_id(res.request_id):
                return RouteDirectAnswer(
                    content="该确认草案已过期或已被处理，请重新发起请求以生成最新确认方案。"
                )
            return RouteContinue()
        if peek.task_kind != self._task_kind:
            return RouteContinue()

        eff_action, is_revise, custom_text = _resolve_action(res)

        # P0-14 修复：将 max_revisions 上限检查前移至 consume() 之前，
        # 属主匹配且已达上限时直接拒绝修订：不消费、不回写、不续命 TTL，彻底消除并发 confirm+revise 丢草案竞态。
        if eff_action != "cancel" and is_revise:
            owner_matches = (
                str(peek.user_id) == str(ctx.user_id)
                and peek.conversation_uid == str(ctx.conversation_uid or "")
                and peek.mode == str(mode.name)
            )
            if owner_matches and peek.round_num >= peek.max_revisions:
                return RouteDirectAnswer(
                    content=(
                        f"已达到最大修订轮次上限（{peek.max_revisions} 轮），无法继续修订。"
                        "请基于当前确认卡直接点击「确认」执行（勿再填写修改意见），或点击「取消」重新发起。"
                    )
                )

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

        user_values = _extract_user_values(res.payload)

        if eff_action == "cancel":
            label = draft.title or self._task_kind
            suffix = f"（备注：{custom_text}）" if custom_text else ""
            return RouteDirectAnswer(content=f"已取消「{label}」操作，未提交任何后台任务{suffix}。")

        blocked_keys = _expand_protected_keys(self._protected_keys | _SYSTEM_RESERVED_PAYLOAD_KEYS)
        sanitized_values = self._sanitize_nested_values(user_values, blocked_keys)

        if is_revise:
            next_round = draft.round_num + 1
            if self._on_revise is not None:
                revise_verdict = self._on_revise(draft, sanitized_values, custom_text, ctx)
                if inspect.isawaitable(revise_verdict):
                    revise_verdict = await revise_verdict
                if revise_verdict is not None:
                    ctx.extras.pop(self._prev_draft_extra_key(), None)
                    if isinstance(revise_verdict, RouteHitlPause):
                        return RouteHitlPause(request=self._enforce_pause_request(revise_verdict.request, ctx))
                    return revise_verdict
            ctx.extras[self._prev_draft_extra_key()] = draft
            directive_parts = [
                f"[多轮 HITL 修订反馈] 当前为「{draft.title or draft.task_kind}」"
                f"第 {draft.round_num} 轮确认后的修订请求。",
                f"原草案公开参数：{json.dumps(draft.public_args, ensure_ascii=False)}",
            ]
            if sanitized_values:
                directive_parts.append(f"用户表单修改项：{json.dumps(sanitized_values, ensure_ascii=False)}")
            if custom_text:
                directive_parts.append(f"用户自定义修改意见：{custom_text}")
            directive_parts.append(
                f"请结合上述意见调整参数/口径或大纲后，再次调用 {draft.tool_name} 产出第 {next_round} 轮确认草案。"
            )
            return RouteContinue(user_directives=["\n".join(directive_parts)])

        # 确认签批直通发车（0 次多余 LLM 推理）：剔除受保护字段与系统保留键，绝不被前端回写篡改
        if self._dispatch_payload_builder is not None:
            built = self._dispatch_payload_builder(draft, sanitized_values, ctx)
            if inspect.isawaitable(built):
                built = await built
            dispatch_payload = dict(built)
            for pk, pv in draft.protected_payload.items():
                dispatch_payload[pk] = pv
        else:
            dispatch_payload = {
                **draft.public_args,
                **sanitized_values,
                **draft.protected_payload,
            }
        dispatch_payload.setdefault("taskUid", f"{self._task_kind[:3]}_{uuid.uuid4().hex[:10]}")
        dispatch_payload.setdefault("title", draft.title or f"{self._task_kind}任务")

        # 确认派发前守卫扩展点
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
                    return RouteHitlPause(request=self._enforce_pause_request(guard_verdict.request, ctx))
                return guard_verdict

        if self._on_confirmed_dispatch is not None:
            self._on_confirmed_dispatch(draft, dispatch_payload, ctx)

        immediate_reply = (
            self._immediate_reply_builder(draft, dispatch_payload)
            if self._immediate_reply_builder is not None
            else f"已按您确认的方案提交「{dispatch_payload['title']}」后台任务，完成后将自动呈现在会话中。"
        )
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

        prev_draft = ctx.extras.get(self._prev_draft_extra_key())
        round_num = (prev_draft.round_num + 1) if isinstance(prev_draft, _HitlDraft) else 1

        raw_args = dict(call.arguments or {})
        public_args: dict[str, Any] = {}
        protected_payload: dict[str, Any] = (
            dict(prev_draft.protected_payload) if isinstance(prev_draft, _HitlDraft) else {}
        )
        for k, v in raw_args.items():
            if str(k).casefold() in self._protected_keys:
                protected_payload[k] = v
            else:
                # 递归剥离嵌套受保护键（含 snake/camel 双向展开）
                public_args[k] = _strip_keys_recursive(v, self._protected_keys)

        draft_id = f"hitl_{self._task_kind}_{uuid.uuid4().hex[:12]}"
        title = str(public_args.get("title") or public_args.get("topic") or call.name)
        draft_meta: dict[str, Any] = {"callId": call.call_id}
        draft = _HitlDraft(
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
            draft = _HitlDraft(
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
            if isinstance(enriched, _HitlDraft):
                draft = enriched
            elif isinstance(enriched, Mapping):
                upd_pub = dict(draft.public_args)
                if isinstance(enriched.get("public_args"), Mapping):
                    cleaned_patch = _strip_keys_recursive(dict(enriched["public_args"]), self._protected_keys)
                    if isinstance(cleaned_patch, Mapping):
                        upd_pub.update(dict(cleaned_patch))
                upd_prot = dict(draft.protected_payload)
                if isinstance(enriched.get("protected_payload"), Mapping):
                    upd_prot.update(dict(enriched["protected_payload"]))
                upd_meta = dict(draft.metadata)
                if isinstance(enriched.get("metadata"), Mapping):
                    cleaned_meta = _strip_keys_recursive(dict(enriched["metadata"]), self._protected_keys)
                    if isinstance(cleaned_meta, Mapping):
                        upd_meta.update(dict(cleaned_meta))
                upd_title = str(enriched.get("title") or draft.title)
                draft = _HitlDraft(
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

        enforced_req = self._enforce_pause_request(
            req_res.model_copy(
                update={
                    "request_id": saved.draft_id,
                    "options": eff_options,
                    "metadata": merged_meta,
                }
            ),
            ctx,
            allow_custom_input=not revisions_exhausted,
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
    "HitlResolutionVerification",
    "MultiRoundHitlConfirmHook",
    "ReviseHandlerFn",
    "sanitize_hitl_request_payload",
    "strip_protected_dict_keys",
]
