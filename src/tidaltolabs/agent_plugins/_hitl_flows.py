"""多轮 HITL 确认骨架的内部流程编排辅助函数（核验、孤立草案清理、修订事务与签批直通）。"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import uuid
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Literal

from tidaltolabs.agent_core import AgentContext, ModeSpec, ToolCallRequest, TurnInput
from tidaltolabs.agent_core.hooks import (
    RouteContinue,
    RouteDirectAnswer,
    RouteDispatchAsync,
    RouteHitlPause,
    RouteVerdict,
)
from tidaltolabs.agent_protocol import HitlRequestPayload

from tidaltolabs.agent_plugins._i18n import get_plugin_message, resolve_plugin_locale
from tidaltolabs.agent_plugins._sanitize import _expand_protected_keys, _strip_keys_recursive, strip_protected_dict_keys
from tidaltolabs.agent_plugins.hitl_config import (
    HitlResolutionVerification,
    _build_revise_directive,
    _extract_user_values,
    _resolve_action,
)

if TYPE_CHECKING:
    from tidaltolabs.agent_runtime.hitl_store import HitlDraft, HitlDraftStore

    from tidaltolabs.agent_plugins.hitl_confirm import MultiRoundHitlConfirmHook

logger = logging.getLogger(__name__)

_CONSUMED_MSG = "无权操作该确认草案，或草案已在其他请求中被消费，请重新发起。"
_MAX_REVISIONS_MSG_TMPL = (
    "已达到最大修订轮次上限（{max_revisions} 轮），无法继续修订。"
    "请基于当前确认卡直接点击「确认」执行（勿再填写修改意见），或点击「取消」重新发起。"
)


def _hook_locale(hook: Any) -> str:
    return resolve_plugin_locale(getattr(hook, "_locale", None), default="zh")


async def cleanup_orphan_draft(draft_store: HitlDraftStore, draft_id: str) -> None:
    """受 `asyncio.shield` 保护地清理孤立新草案，防止并发竞争或任务取消导致状态泄漏。"""

    async def _do_delete() -> None:
        try:
            await draft_store.delete(draft_id)
        except Exception:
            logger.warning("[agent_plugins.hitl] 清理孤立草案失败 draft_id=%s", draft_id, exc_info=True)

    task = asyncio.create_task(_do_delete())
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        # 捕获外部取消后尽量等待清理任务完成再透传取消信号，杜绝孤立草案残留
        if not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await task
        raise


async def verify_resolution_flow(
    hook: MultiRoundHitlConfirmHook,
    turn: TurnInput,
    mode: ModeSpec,
    ctx: AgentContext,
) -> HitlResolutionVerification:
    """只读预校验 HITL 回执（不消费草案），检查属主、会话、过期状态与修订配额。"""
    res = turn.hitl_resolution
    if res is None or not res.request_id or not hook._mode_matches(mode.name):
        return HitlResolutionVerification(matched=False, valid=False, reason_code="NO_RESOLUTION")
    try:
        peek = await hook._draft_store.get(res.request_id)
    except ValueError:
        return HitlResolutionVerification(matched=False, valid=False, reason_code="INVALID_REQUEST_ID")
    if peek is None:
        own = hook._is_own_draft_id(res.request_id)
        return HitlResolutionVerification(
            matched=own,
            valid=False,
            reason_code="EXPIRED_OR_MISSING" if own else "NOT_OUR_DRAFT",
        )
    if peek.task_kind != hook._task_kind:
        return HitlResolutionVerification(matched=False, valid=False, reason_code="NOT_OUR_DRAFT")
    if not hook._owner_matches(peek, mode.name, ctx):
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


async def _is_same_draft_still_valid(
    hook: MultiRoundHitlConfirmHook,
    request_id: str,
    current: HitlDraft,
    mode_name: str,
    ctx: AgentContext,
) -> bool:
    """原地修订返回同 `request_id` 确认卡后，复核草案未被并发消费或越界推进，防止复活已终结草案。"""
    after = await hook._draft_store.get(request_id)
    return (
        after is not None
        and after.task_kind == hook._task_kind
        and hook._owner_matches(after, mode_name, ctx)
        and after.draft_id == current.draft_id
        and after.round_num >= current.round_num
        and after.round_num <= current.round_num + 1
    )


async def _consume_or_cleanup_orphan(
    hook: MultiRoundHitlConfirmHook,
    request_id: str,
    orphan_id: str | None,
    mode_name: str,
    ctx: AgentContext,
) -> HitlDraft | None:
    """原子消费旧草案；若遭遇取消/异常或并发已消费，则受 shield 保护清理新建的孤立草案。"""
    try:
        consumed = await hook._draft_store.consume(
            request_id,
            user_id=ctx.user_id,
            conversation_uid=ctx.conversation_uid,
            mode=mode_name,
        )
    except BaseException:
        if orphan_id is not None:
            await hook._cleanup_orphan_draft(orphan_id)
        raise
    if consumed is None and orphan_id is not None:
        await hook._cleanup_orphan_draft(orphan_id)
    return consumed


async def _reconcile_pause_verdict(
    hook: MultiRoundHitlConfirmHook,
    pause_verdict: RouteHitlPause,
    request_id: str,
    current: HitlDraft,
    mode_name: str,
    ctx: AgentContext,
    *,
    clear_prev_extra: bool = False,
) -> RouteVerdict:
    """统一收敛回调返回 `RouteHitlPause` 时的同卡复核、异卡消费与孤立草案清理逻辑。"""
    target_id = pause_verdict.request.request_id
    if target_id == request_id:
        if not await _is_same_draft_still_valid(hook, request_id, current, mode_name, ctx):
            return RouteDirectAnswer(content=get_plugin_message("hitl.consumed_msg", _hook_locale(hook)))
    else:
        orphan_id = target_id if (target_id and target_id != request_id) else None
        consumed = await _consume_or_cleanup_orphan(hook, request_id, orphan_id, mode_name, ctx)
        if consumed is None:
            return RouteDirectAnswer(content=get_plugin_message("hitl.consumed_msg", _hook_locale(hook)))
    if clear_prev_extra:
        ctx.extras.pop(hook._prev_draft_extra_key(), None)
    exhausted = bool((pause_verdict.request.metadata or {}).get("revisionsExhausted"))
    return RouteHitlPause(
        request=hook._enforce_pause_request(
            pause_verdict.request,
            ctx,
            allow_custom_input=not exhausted,
        )
    )


async def handle_revise_flow(
    hook: MultiRoundHitlConfirmHook,
    request_id: str,
    sanitized_values: dict[str, Any],
    custom_text: str,
    mode: ModeSpec,
    ctx: AgentContext,
) -> RouteVerdict:
    """执行先成后消修订事务：先运行修订回调持久化新草案，成功后再原子消费旧草案。"""
    async with hook._draft_locks.acquire(request_id):
        current = await hook._draft_store.get(request_id)
        if (
            current is None
            or current.task_kind != hook._task_kind
            or not hook._owner_matches(current, mode.name, ctx)
        ):
            return RouteDirectAnswer(content=get_plugin_message("hitl.consumed_msg", _hook_locale(hook)))
        if current.round_num >= current.max_revisions:
            return RouteDirectAnswer(
                content=get_plugin_message(
                    "hitl.max_revisions_msg",
                    _hook_locale(hook),
                    max_revisions=current.max_revisions,
                )
            )
        next_round = current.round_num + 1
        if hook._on_revise is not None:
            revise_verdict = hook._on_revise(current, sanitized_values, custom_text, ctx)
            if inspect.isawaitable(revise_verdict):
                revise_verdict = await revise_verdict
            if revise_verdict is not None:
                if isinstance(revise_verdict, RouteHitlPause):
                    return await _reconcile_pause_verdict(
                        hook,
                        revise_verdict,
                        request_id,
                        current,
                        mode.name,
                        ctx,
                        clear_prev_extra=True,
                    )
                consumed = await _consume_or_cleanup_orphan(hook, request_id, None, mode.name, ctx)
                if consumed is None:
                    return RouteDirectAnswer(content=get_plugin_message("hitl.consumed_msg", _hook_locale(hook)))
                ctx.extras.pop(hook._prev_draft_extra_key(), None)
                revise_out: RouteVerdict = revise_verdict
                return revise_out

        # 回流主 LLM 循环时消费旧草案并挂载上下文供后续轮次产出下一版确认草案
        consumed_draft = await hook._draft_store.consume(
            request_id,
            user_id=ctx.user_id,
            conversation_uid=ctx.conversation_uid,
            mode=mode.name,
        )
        if consumed_draft is None:
            return RouteDirectAnswer(content=get_plugin_message("hitl.consumed_msg", _hook_locale(hook)))
        ctx.extras[hook._prev_draft_extra_key()] = consumed_draft
        return RouteContinue(
            user_directives=[
                _build_revise_directive(
                    consumed_draft,
                    sanitized_values,
                    custom_text,
                    next_round,
                    locale=_hook_locale(hook),
                )
            ]
        )


async def handle_cancel_or_confirm_flow(
    hook: MultiRoundHitlConfirmHook,
    request_id: str,
    eff_action: Literal["confirm", "revise", "cancel"],
    payload: Mapping[str, Any] | None,
    custom_text: str,
    mode: ModeSpec,
    ctx: AgentContext,
    reserved_keys: frozenset[str],
) -> RouteVerdict:
    """按草案锁串行处理 `cancel` 销毁与 `confirm` 零 LLM 推理直通发车。"""
    async with hook._draft_locks.acquire(request_id):
        loc = _hook_locale(hook)
        if eff_action == "cancel":
            draft = await hook._draft_store.consume(
                request_id,
                user_id=ctx.user_id,
                conversation_uid=ctx.conversation_uid,
                mode=mode.name,
            )
            if draft is None:
                return RouteDirectAnswer(content=get_plugin_message("hitl.consumed_msg", loc))
            label = draft.title or hook._task_kind
            suffix = get_plugin_message("hitl.cancel_remark", loc, remark=custom_text) if custom_text else ""
            return RouteDirectAnswer(
                content=get_plugin_message("hitl.cancel_msg", loc, label=label, suffix=suffix)
            )

        # confirm 分支先锁内重读并完成载荷构建与前置校验，通过后再 consume()，防止回调抛错或拒绝丢单
        current = await hook._draft_store.get(request_id)
        if (
            current is None
            or current.task_kind != hook._task_kind
            or not hook._owner_matches(current, mode.name, ctx)
        ):
            return RouteDirectAnswer(content=get_plugin_message("hitl.consumed_msg", loc))

        user_values = _extract_user_values(payload)
        blocked_keys = _expand_protected_keys(hook._protected_keys | reserved_keys)
        sanitized_values = hook._sanitize_nested_values(user_values, blocked_keys)

        # 确认签批直通发车：剔除受保护字段与系统保留键，服务端受保护载荷永不被前端覆盖
        if hook._dispatch_payload_builder is not None:
            built = hook._dispatch_payload_builder(current, sanitized_values, ctx)
            if inspect.isawaitable(built):
                built = await built
            dispatch_payload = dict(built)
            for pk, pv in current.protected_payload.items():
                dispatch_payload[pk] = pv
        else:
            dispatch_payload = {
                **current.public_args,
                **sanitized_values,
                **current.protected_payload,
            }
        dispatch_payload.setdefault("taskUid", f"{hook._task_kind[:3]}_{uuid.uuid4().hex[:10]}")
        dispatch_payload.setdefault("title", current.title or f"{hook._task_kind}任务")

        if hook._on_before_confirm is not None:
            guard_verdict = hook._on_before_confirm(current, dispatch_payload, ctx)
            if inspect.isawaitable(guard_verdict):
                guard_verdict = await guard_verdict
            if guard_verdict is not None:
                if isinstance(guard_verdict, RouteDispatchAsync):
                    consumed = await hook._draft_store.consume(
                        request_id,
                        user_id=ctx.user_id,
                        conversation_uid=ctx.conversation_uid,
                        mode=mode.name,
                    )
                    if consumed is None:
                        return RouteDirectAnswer(content=get_plugin_message("hitl.consumed_msg", loc))
                    base_summary = (
                        guard_verdict.summary_payload
                        if guard_verdict.summary_payload is not None
                        else guard_verdict.payload
                    )
                    safe_summary = strip_protected_dict_keys(base_summary, hook._protected_keys)
                    return RouteDispatchAsync(
                        task_kind=guard_verdict.task_kind,
                        payload=guard_verdict.payload,
                        immediate_reply=guard_verdict.immediate_reply,
                        summary_payload=safe_summary,
                    )
                if isinstance(guard_verdict, RouteHitlPause):
                    return await _reconcile_pause_verdict(
                        hook, guard_verdict, request_id, current, mode.name, ctx
                    )
                # 前置校验返回拒绝/引导结果时保留草案，供用户修正或重试不丢单
                guard_out: RouteVerdict = guard_verdict
                return guard_out

        draft = await hook._draft_store.consume(
            request_id,
            user_id=ctx.user_id,
            conversation_uid=ctx.conversation_uid,
            mode=mode.name,
        )
        if draft is None:
            return RouteDirectAnswer(content=get_plugin_message("hitl.consumed_msg", loc))

        if hook._on_confirmed_dispatch is not None:
            hook._on_confirmed_dispatch(draft, dispatch_payload, ctx)

        immediate_reply = (
            hook._immediate_reply_builder(draft, dispatch_payload)
            if hook._immediate_reply_builder is not None
            else get_plugin_message("hitl.immediate_reply", loc, title=dispatch_payload["title"])
        )
        public_summary = strip_protected_dict_keys(dispatch_payload, hook._protected_keys)
        return RouteDispatchAsync(
            task_kind=draft.task_kind,
            payload=dispatch_payload,
            summary_payload=public_summary,
            immediate_reply=immediate_reply,
        )


def build_initial_draft(
    draft_cls: type[HitlDraft],
    *,
    task_kind: str,
    call: ToolCallRequest,
    mode_name: str,
    ctx: AgentContext,
    prev_draft: Any,
    protected_keys: frozenset[str],
    max_revisions: int,
) -> tuple[HitlDraft, dict[str, Any]]:
    """根据工具调用与可选前序草案拆分公开/受保护参数并构建初始 `HitlDraft`。"""
    round_num = (prev_draft.round_num + 1) if isinstance(prev_draft, draft_cls) else 1
    raw_args = dict(call.arguments or {})
    public_args: dict[str, Any] = {}
    protected_payload: dict[str, Any] = (
        dict(prev_draft.protected_payload) if isinstance(prev_draft, draft_cls) else {}
    )
    for k, v in raw_args.items():
        if str(k).casefold() in protected_keys:
            protected_payload[k] = v
        else:
            public_args[k] = _strip_keys_recursive(v, protected_keys)

    draft_id = f"hitl_{task_kind}_{uuid.uuid4().hex[:12]}"
    title = str(public_args.get("title") or public_args.get("topic") or call.name)
    draft_meta: dict[str, Any] = {"callId": call.call_id}
    draft = draft_cls(
        draft_id=draft_id,
        task_kind=task_kind,
        tool_name=call.name,
        user_id=str(ctx.user_id),
        conversation_uid=str(ctx.conversation_uid or ""),
        mode=mode_name,
        round_num=round_num,
        max_revisions=max_revisions,
        title=title,
        public_args=public_args,
        protected_payload=protected_payload,
        metadata=draft_meta,
    )
    return draft, draft_meta


def finalize_pause_request(
    req_res: HitlRequestPayload,
    saved: HitlDraft,
    ctx: AgentContext,
    *,
    should_expose_tool_name: Callable[[AgentContext], bool],
    enforce_pause_request: Callable[..., HitlRequestPayload],
) -> HitlRequestPayload:
    """合并草案元信息、控制 `toolName` 显隐并在达到修订上限时移除 revise 选项与自定义输入。"""
    merged_meta = dict(req_res.metadata or {})
    merged_meta.setdefault("taskKind", saved.task_kind)
    if should_expose_tool_name(ctx):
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

    return enforce_pause_request(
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


__all__ = [
    "build_initial_draft",
    "cleanup_orphan_draft",
    "finalize_pause_request",
    "handle_cancel_or_confirm_flow",
    "handle_revise_flow",
    "verify_resolution_flow",
]
