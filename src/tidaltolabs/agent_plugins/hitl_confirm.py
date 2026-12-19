"""通用多轮 HITL 确认骨架（含强制自定义输入出口、属主/TTL 校验、修订先成后消事务与 CAS 消费）。"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable, Collection, Mapping
from typing import TYPE_CHECKING, Any, Literal

from tidaltolabs.agent_core import AgentContext, ModeSpec, ToolCallRequest, ToolSpec, TurnInput
from tidaltolabs.agent_core.hooks import (
    BeforeToolVerdict,
    RouteContinue,
    RouteDirectAnswer,
    RouteVerdict,
    ToolPauseHitl,
    ToolProceed,
    ToolShortCircuitErr,
)
from tidaltolabs.agent_protocol import HitlRequestPayload

from tidaltolabs.agent_plugins._hitl_flows import (
    _CONSUMED_MSG,
    _MAX_REVISIONS_MSG_TMPL,
    build_initial_draft,
    cleanup_orphan_draft,
    finalize_pause_request,
    handle_cancel_or_confirm_flow,
    handle_revise_flow,
    verify_resolution_flow,
)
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
        return await verify_resolution_flow(self, turn, mode, ctx)

    async def _cleanup_orphan_draft(self, draft_id: str) -> None:
        """受 `asyncio.shield` 保护地清理孤立新草案，防止并发竞争或任务取消导致状态泄漏。"""
        await cleanup_orphan_draft(self._draft_store, draft_id)

    async def _handle_revise(
        self,
        peek: HitlDraft,
        request_id: str,
        sanitized_values: dict[str, Any],
        custom_text: str,
        mode: ModeSpec,
        ctx: AgentContext,
    ) -> RouteVerdict:
        """先执行修订回调生成新草案并持久化，成功后再原子消费旧草案（异常/超时/取消绝不丢草案）。"""
        _ = peek
        return await handle_revise_flow(self, request_id, sanitized_values, custom_text, mode, ctx)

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
        if not self._owner_matches(peek, mode.name, ctx):
            return RouteDirectAnswer(content=_CONSUMED_MSG)

        # 上限检查与修订回调执行均在 consume() 之前，彻底杜绝异常/超时丢草案
        if eff_action != "cancel" and is_revise:
            if peek.round_num >= peek.max_revisions:
                return RouteDirectAnswer(
                    content=_MAX_REVISIONS_MSG_TMPL.format(max_revisions=peek.max_revisions)
                )
            user_values = _extract_user_values(res.payload)
            blocked_keys = _expand_protected_keys(self._protected_keys | _SYSTEM_RESERVED_PAYLOAD_KEYS)
            sanitized_values = self._sanitize_nested_values(user_values, blocked_keys)
            return await self._handle_revise(peek, res.request_id, sanitized_values, custom_text, mode, ctx)

        return await handle_cancel_or_confirm_flow(
            self,
            res.request_id,
            eff_action,
            res.payload,
            custom_text,
            mode,
            ctx,
            _SYSTEM_RESERVED_PAYLOAD_KEYS,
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

        draft, draft_meta = build_initial_draft(
            _HitlDraft,
            task_kind=self._task_kind,
            call=call,
            mode_name=mode.name,
            ctx=ctx,
            prev_draft=ctx.extras.get(self._prev_draft_extra_key()),
            protected_keys=self._protected_keys,
            max_revisions=self._max_revisions,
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

        enforced_req = finalize_pause_request(
            req_res,
            saved,
            ctx,
            should_expose_tool_name=self._should_expose_tool_name,
            enforce_pause_request=self._enforce_pause_request,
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
