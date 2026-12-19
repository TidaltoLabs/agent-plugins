"""通用多轮 HITL 确认骨架（含强制自定义输入出口、属主/TTL 校验、修订先成后消事务与 CAS 消费）。"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import uuid
from collections.abc import Callable, Collection, Mapping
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

from tidaltolabs.agent_plugins._sanitize import (
    DEFAULT_PROTECTED_ARG_KEYS,
    _expand_protected_keys,
    _strip_keys_recursive,
    strip_protected_dict_keys,
)
from tidaltolabs.agent_plugins._version import __version__
from tidaltolabs.agent_plugins.hitl_config import (
    AmbiguityDetectorFn,
    BeforeConfirmGuardFn,
    DraftDispatchPayloadFn,
    DraftEnricherFn,
    DraftImmediateReplyFn,
    DraftInspectionResult,
    DraftInspectorFn,
    DraftRequestBuilderFn,
    HitlConfirmConfig,
    HitlResolutionVerification,
    ReviseHandlerFn,
    _apply_enriched_draft_helper,
    _build_revise_directive,
    _extract_user_values,
    _KeyedAsyncLockPool,
    _resolve_action,
    sanitize_hitl_request_payload,
)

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
_UNSET: Any = object()


class MultiRoundHitlConfirmHook:
    """通用多轮 HITL 确认与签批直通 Hook（同时实现 `TurnRouterHook` 与 `BeforeToolHook`）。

    约束遵循：
    - C17：强制保证所有发出的 `HitlRequestPayload` 开启 `allow_custom_input=True`，避免预设选项不足导致流程卡死；
    - C18：`confirm` 在 `route` 阶段 0 次 LLM 推理直通发车；`revise` 严格先执行修订回调生成新草案并落库，
      成功后再原子 `consume()` 旧草案（若异常/超时/取消则完整保留旧草案不丢单）；
      `cancel` 销毁草案无副作用；服务端受保护字段 (`protected_payload`) 永不被前端回写覆盖。
    """

    def __init__(
        self,
        *,
        config: HitlConfirmConfig | None = None,
        tool_names: Collection[str] | None = None,
        task_kind: str | None = None,
        draft_store: HitlDraftStore | None = None,
        request_builder: DraftRequestBuilderFn | None = None,
        confirm_policy: Literal["always", "when_ambiguous", "never"] = _UNSET,
        ambiguity_detector: AmbiguityDetectorFn | None = _UNSET,
        protected_arg_keys: Collection[str] = _UNSET,
        dispatch_payload_builder: DraftDispatchPayloadFn | None = _UNSET,
        immediate_reply_builder: DraftImmediateReplyFn | None = _UNSET,
        on_confirmed_dispatch: Callable[[HitlDraft, dict[str, Any], AgentContext], None] | None = _UNSET,
        draft_inspector: DraftInspectorFn | None = _UNSET,
        draft_enricher: DraftEnricherFn | None = _UNSET,
        on_revise: ReviseHandlerFn | None = _UNSET,
        on_before_confirm: BeforeConfirmGuardFn | None = _UNSET,
        max_revisions: int = _UNSET,
        ttl_seconds: int = _UNSET,
        order: int = _UNSET,
        modes: Collection[str] | None = _UNSET,
        failure_policy: Literal["fail_open", "fail_closed"] = _UNSET,
        default_custom_input_label: str = _UNSET,
        default_custom_input_placeholder: str = _UNSET,
        expose_tool_name_in_metadata: bool | Callable[[AgentContext], bool] = _UNSET,
    ) -> None:
        if config is None:
            if tool_names is None or task_kind is None or draft_store is None or request_builder is None:
                raise TypeError("未传入 config 时必须显式提供 tool_names、task_kind、draft_store 与 request_builder")
            eff_cfg = HitlConfirmConfig(
                tool_names=tool_names,
                task_kind=task_kind,
                draft_store=draft_store,
                request_builder=request_builder,
            )
        else:
            eff_cfg = config

        def _pick(val: Any, default: Any) -> Any:
            return default if val is _UNSET else val

        self.config = eff_cfg
        self.order = int(_pick(order, eff_cfg.order))
        self.failure_policy: Literal["fail_open", "fail_closed"] = _pick(failure_policy, eff_cfg.failure_policy)
        raw_tools = tool_names if tool_names is not None else eff_cfg.tool_names
        self._tool_names = frozenset(str(n) for n in raw_tools if str(n))
        self._task_kind = str(task_kind if task_kind is not None else eff_cfg.task_kind)
        self._draft_store = draft_store if draft_store is not None else eff_cfg.draft_store
        self._request_builder = request_builder if request_builder is not None else eff_cfg.request_builder
        self._confirm_policy = _pick(confirm_policy, eff_cfg.confirm_policy)
        self._ambiguity_detector = _pick(ambiguity_detector, eff_cfg.ambiguity_detector)
        self._protected_keys = _expand_protected_keys(_pick(protected_arg_keys, eff_cfg.protected_arg_keys))
        self._dispatch_payload_builder = _pick(dispatch_payload_builder, eff_cfg.dispatch_payload_builder)
        self._immediate_reply_builder = _pick(immediate_reply_builder, eff_cfg.immediate_reply_builder)
        self._on_confirmed_dispatch = _pick(on_confirmed_dispatch, eff_cfg.on_confirmed_dispatch)
        self._draft_inspector = _pick(draft_inspector, eff_cfg.draft_inspector)
        self._draft_enricher = _pick(draft_enricher, eff_cfg.draft_enricher)
        self._on_revise = _pick(on_revise, eff_cfg.on_revise)
        self._on_before_confirm = _pick(on_before_confirm, eff_cfg.on_before_confirm)
        self._max_revisions = max(0, int(_pick(max_revisions, eff_cfg.max_revisions)))
        self._ttl_seconds = max(60, int(_pick(ttl_seconds, eff_cfg.ttl_seconds)))
        eff_modes = _pick(modes, eff_cfg.modes)
        self._modes = frozenset(str(m) for m in eff_modes) if eff_modes is not None else None
        self._default_custom_label = _pick(default_custom_input_label, eff_cfg.default_custom_input_label)
        self._default_custom_placeholder = _pick(
            default_custom_input_placeholder, eff_cfg.default_custom_input_placeholder
        )
        self._expose_tool_name_in_metadata = _pick(
            expose_tool_name_in_metadata, eff_cfg.expose_tool_name_in_metadata
        )
        self._draft_locks = _KeyedAsyncLockPool()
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

    def _owner_matches(self, draft: HitlDraft, mode_name: str, ctx: AgentContext) -> bool:
        return (
            str(draft.user_id) == str(ctx.user_id)
            and draft.conversation_uid == str(ctx.conversation_uid or "")
            and draft.mode == str(mode_name)
        )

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
        if not self._owner_matches(peek, mode.name, ctx):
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

    async def _cleanup_orphan_draft(self, draft_id: str) -> None:
        """受 `asyncio.shield` 保护地清理孤立新草案，防止并发竞争或任务取消导致状态泄漏。"""

        async def _do_delete() -> None:
            try:
                await self._draft_store.delete(draft_id)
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

    async def _handle_revise(
        self,
        peek: HitlDraft,
        request_id: str,
        sanitized_values: dict[str, Any],
        custom_text: str,
        mode: ModeSpec,
        ctx: AgentContext,
    ) -> RouteVerdict:
        """先执行修订回调生成新草案并持久化，成功后再原子消费旧草案（异常/超时/取消绝不丢草案）。

        并发保护说明：进程内按 `request_id` 串行化 revise/confirm/cancel 重入，并在回调返回后复核草案状态防复活；
        跨 Pod 分布式部署时，`on_revise` 回调自身仍须保持幂等。
        """
        _ = peek
        consumed_msg = "无权操作该确认草案，或草案已在其他请求中被消费，请重新发起。"
        async with self._draft_locks.acquire(request_id):
            current = await self._draft_store.get(request_id)
            if (
                current is None
                or current.task_kind != self._task_kind
                or not self._owner_matches(current, mode.name, ctx)
            ):
                return RouteDirectAnswer(content=consumed_msg)
            if current.round_num >= current.max_revisions:
                return RouteDirectAnswer(
                    content=(
                        f"已达到最大修订轮次上限（{current.max_revisions} 轮），无法继续修订。"
                        "请基于当前确认卡直接点击「确认」执行（勿再填写修改意见），或点击「取消」重新发起。"
                    )
                )
            next_round = current.round_num + 1
            if self._on_revise is not None:
                revise_verdict = self._on_revise(current, sanitized_values, custom_text, ctx)
                if inspect.isawaitable(revise_verdict):
                    revise_verdict = await revise_verdict
                if revise_verdict is not None:
                    is_same_draft_update = (
                        isinstance(revise_verdict, RouteHitlPause)
                        and revise_verdict.request.request_id == request_id
                    )
                    if is_same_draft_update:
                        # 同 request_id 原地修订仍须复核草案未被并发 confirm/cancel 消费或推进越界，防复活已终结草案
                        after = await self._draft_store.get(request_id)
                        if (
                            after is None
                            or after.task_kind != self._task_kind
                            or not self._owner_matches(after, mode.name, ctx)
                            or after.draft_id != current.draft_id
                            or after.round_num < current.round_num
                            or after.round_num > current.round_num + 1
                        ):
                            return RouteDirectAnswer(content=consumed_msg)
                    else:
                        orphan_id = (
                            revise_verdict.request.request_id
                            if (
                                isinstance(revise_verdict, RouteHitlPause)
                                and revise_verdict.request.request_id
                                and revise_verdict.request.request_id != request_id
                            )
                            else None
                        )
                        try:
                            consumed = await self._draft_store.consume(
                                request_id,
                                user_id=ctx.user_id,
                                conversation_uid=ctx.conversation_uid,
                                mode=mode.name,
                            )
                        except BaseException:
                            # consume 遭遇 CancelledError 或其他异常时，受 shield 保护清理孤立新草案
                            if orphan_id is not None:
                                await self._cleanup_orphan_draft(orphan_id)
                            raise
                        if consumed is None:
                            # 并发确认/取消已抢先消费旧草案：清理孤立新草案防止状态泄漏
                            if orphan_id is not None:
                                await self._cleanup_orphan_draft(orphan_id)
                            return RouteDirectAnswer(content=consumed_msg)
                    ctx.extras.pop(self._prev_draft_extra_key(), None)
                    if isinstance(revise_verdict, RouteHitlPause):
                        rev_exhausted = bool((revise_verdict.request.metadata or {}).get("revisionsExhausted"))
                        return RouteHitlPause(
                            request=self._enforce_pause_request(
                                revise_verdict.request,
                                ctx,
                                allow_custom_input=not rev_exhausted,
                            )
                        )
                    revise_out: RouteVerdict = revise_verdict
                    return revise_out

            # 回流主 LLM 循环时消费旧草案并挂载上下文供后续轮次产出下一版确认草案
            consumed_draft = await self._draft_store.consume(
                request_id,
                user_id=ctx.user_id,
                conversation_uid=ctx.conversation_uid,
                mode=mode.name,
            )
            if consumed_draft is None:
                return RouteDirectAnswer(content=consumed_msg)
            ctx.extras[self._prev_draft_extra_key()] = consumed_draft
            return RouteContinue(
                user_directives=[_build_revise_directive(consumed_draft, sanitized_values, custom_text, next_round)]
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
        owner_matches = self._owner_matches(peek, mode.name, ctx)
        if not owner_matches:
            return RouteDirectAnswer(
                content="无权操作该确认草案，或草案已在其他请求中被消费，请重新发起。"
            )

        # P0-14 & 修订事务修复：上限检查与修订回调执行均在 consume() 之前，彻底杜绝异常/超时丢草案
        if eff_action != "cancel" and is_revise:
            if peek.round_num >= peek.max_revisions:
                return RouteDirectAnswer(
                    content=(
                        f"已达到最大修订轮次上限（{peek.max_revisions} 轮），无法继续修订。"
                        "请基于当前确认卡直接点击「确认」执行（勿再填写修改意见），或点击「取消」重新发起。"
                    )
                )
            user_values = _extract_user_values(res.payload)
            blocked_keys = _expand_protected_keys(self._protected_keys | _SYSTEM_RESERVED_PAYLOAD_KEYS)
            sanitized_values = self._sanitize_nested_values(user_values, blocked_keys)
            return await self._handle_revise(peek, res.request_id, sanitized_values, custom_text, mode, ctx)

        consumed_msg = "无权操作该确认草案，或草案已在其他请求中被消费，请重新发起。"
        async with self._draft_locks.acquire(res.request_id):
            if eff_action == "cancel":
                draft = await self._draft_store.consume(
                    res.request_id,
                    user_id=ctx.user_id,
                    conversation_uid=ctx.conversation_uid,
                    mode=mode.name,
                )
                if draft is None:
                    return RouteDirectAnswer(content=consumed_msg)
                label = draft.title or self._task_kind
                suffix = f"（备注：{custom_text}）" if custom_text else ""
                return RouteDirectAnswer(content=f"已取消「{label}」操作，未提交任何后台任务{suffix}。")

            # confirm 分支先锁内重读并完成载荷构建与前置校验，通过后再 consume()，防止回调抛错或拒绝丢单
            current = await self._draft_store.get(res.request_id)
            if (
                current is None
                or current.task_kind != self._task_kind
                or not self._owner_matches(current, mode.name, ctx)
            ):
                return RouteDirectAnswer(content=consumed_msg)

            user_values = _extract_user_values(res.payload)
            blocked_keys = _expand_protected_keys(self._protected_keys | _SYSTEM_RESERVED_PAYLOAD_KEYS)
            sanitized_values = self._sanitize_nested_values(user_values, blocked_keys)

            # 确认签批直通发车（0 次多余 LLM 推理）：剔除受保护字段与系统保留键，绝不被前端回写篡改
            if self._dispatch_payload_builder is not None:
                built = self._dispatch_payload_builder(current, sanitized_values, ctx)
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
            dispatch_payload.setdefault("taskUid", f"{self._task_kind[:3]}_{uuid.uuid4().hex[:10]}")
            dispatch_payload.setdefault("title", current.title or f"{self._task_kind}任务")

            if self._on_before_confirm is not None:
                guard_verdict = self._on_before_confirm(current, dispatch_payload, ctx)
                if inspect.isawaitable(guard_verdict):
                    guard_verdict = await guard_verdict
                if guard_verdict is not None:
                    if isinstance(guard_verdict, RouteDispatchAsync):
                        consumed = await self._draft_store.consume(
                            res.request_id,
                            user_id=ctx.user_id,
                            conversation_uid=ctx.conversation_uid,
                            mode=mode.name,
                        )
                        if consumed is None:
                            return RouteDirectAnswer(content=consumed_msg)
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
                        if guard_verdict.request.request_id == res.request_id:
                            after = await self._draft_store.get(res.request_id)
                            if (
                                after is None
                                or after.task_kind != self._task_kind
                                or not self._owner_matches(after, mode.name, ctx)
                                or after.draft_id != current.draft_id
                                or after.round_num < current.round_num
                                or after.round_num > current.round_num + 1
                            ):
                                return RouteDirectAnswer(content=consumed_msg)
                        else:
                            orphan_id = guard_verdict.request.request_id or None
                            try:
                                consumed = await self._draft_store.consume(
                                    res.request_id,
                                    user_id=ctx.user_id,
                                    conversation_uid=ctx.conversation_uid,
                                    mode=mode.name,
                                )
                            except BaseException:
                                if orphan_id is not None:
                                    await self._cleanup_orphan_draft(orphan_id)
                                raise
                            if consumed is None:
                                if orphan_id is not None:
                                    await self._cleanup_orphan_draft(orphan_id)
                                return RouteDirectAnswer(content=consumed_msg)
                        guard_exhausted = bool((guard_verdict.request.metadata or {}).get("revisionsExhausted"))
                        return RouteHitlPause(
                            request=self._enforce_pause_request(
                                guard_verdict.request,
                                ctx,
                                allow_custom_input=not guard_exhausted,
                            )
                        )
                    # 前置校验返回拒绝/引导结果时保留草案，供用户修正或重试不丢单
                    guard_out: RouteVerdict = guard_verdict
                    return guard_out

            draft = await self._draft_store.consume(
                res.request_id,
                user_id=ctx.user_id,
                conversation_uid=ctx.conversation_uid,
                mode=mode.name,
            )
            if draft is None:
                return RouteDirectAnswer(content=consumed_msg)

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

    def _apply_enriched_draft(self, draft: HitlDraft, enriched: Any) -> HitlDraft:
        """合并 `draft_enricher` 返回的草案对象或局部补丁，并强制递归脱敏公开字段。"""
        res: HitlDraft = _apply_enriched_draft_helper(_HitlDraft, draft, enriched, self._protected_keys)
        return res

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
                cleaned_patch = _strip_keys_recursive(dict(insp.metadata_patch), self._protected_keys)
                if isinstance(cleaned_patch, Mapping):
                    draft_meta.update(dict(cleaned_patch))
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
            draft = self._apply_enriched_draft(draft, enriched)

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
    "HitlConfirmConfig",
    "HitlResolutionVerification",
    "MultiRoundHitlConfirmHook",
    "ReviseHandlerFn",
    "sanitize_hitl_request_payload",
    "strip_protected_dict_keys",
]
