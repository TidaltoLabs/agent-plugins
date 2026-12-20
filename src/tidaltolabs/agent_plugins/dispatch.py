"""通用单轮异步任务防重派发与空口承诺拦截 Hook（零 `agent-runtime` 依赖）。"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from tidaltolabs.agent_core import AgentContext, ModeSpec, ToolCallRequest, ToolResult, ToolSpec
from tidaltolabs.agent_core.hooks import (
    AfterToolOutcome,
    BeforeToolVerdict,
    ExitAccept,
    ExitForceContinue,
    ExitVerdict,
    FailurePolicy,
    ToolProceed,
    ToolShortCircuitErr,
)

from tidaltolabs.agent_plugins._i18n import (
    PluginLocale,
    extract_explicit_locale,
    get_plugin_message,
    resolve_plugin_locale,
)

_DISPATCHED_KINDS_EXTRA_KEY = "_async_dispatched_task_kinds"


@dataclass(frozen=True, kw_only=True)
class SingleAsyncDispatchConfig:
    """`SingleAsyncDispatchPerTurnHook` 配置对象。"""

    task_kind: str | None = None
    tool_names: Collection[str] = ()
    extra_key: str | None = None
    promise_phrases: tuple[str, ...] = ()
    require_dispatch_when_promised: bool = True
    prevent_duplicate_in_turn: bool = True
    error_code: str = "ASYNC_TASK_ALREADY_DISPATCHED"
    modes: Collection[str] | None = None
    order: int = 20
    failure_policy: FailurePolicy = "fail_open"
    locale: str | None = None
    duplicate_hint: str | None = None
    unfulfilled_promise_nudge: str | None = None


class SingleAsyncDispatchPerTurnHook:
    """单轮异步任务防重派发与空口承诺门禁 Hook（实现 `BeforeToolHook` + `AfterToolHook` + `PreExitGateHook`）。

    功能：
    - `before_tool`：若本轮已派发同类异步任务，直接短路返回
      `ToolShortCircuitErr("ASYNC_TASK_ALREADY_DISPATCHED", ...)`；
    - `after_tool`：工具成功执行后在 `ctx.extras`（协同 `ctx.emitted_resources` / `ctx.emitted_task_uids`）
      登记派发状态；
    - `check_exit`：若草稿包含承诺短语但本轮尚未实际派发任务，返回 `ExitForceContinue` 强制补调工具；
    - 支持 `bind_prompt_catalog(catalog)` 自动跟随控制平面语种切换默认提示语。
    """

    def __init__(
        self,
        *,
        config: SingleAsyncDispatchConfig | None = None,
        task_kind: str | None = None,
        tool_names: Collection[str] = (),
        extra_key: str | None = None,
        promise_phrases: tuple[str, ...] = (),
        require_dispatch_when_promised: bool = True,
        prevent_duplicate_in_turn: bool = True,
        error_code: str = "ASYNC_TASK_ALREADY_DISPATCHED",
        modes: Collection[str] | None = None,
        order: int = 20,
        failure_policy: FailurePolicy = "fail_open",
        locale: str | None = None,
        duplicate_hint: str | None = None,
        unfulfilled_promise_nudge: str | None = None,
    ) -> None:
        if config is not None:
            eff_kind = config.task_kind
            eff_tools = config.tool_names
            eff_extra_key = config.extra_key
            eff_phrases = config.promise_phrases
            eff_req_dispatch = config.require_dispatch_when_promised
            eff_prevent_dup = config.prevent_duplicate_in_turn
            eff_err_code = config.error_code
            eff_modes = config.modes
            eff_order = config.order
            eff_policy: FailurePolicy = config.failure_policy
            eff_locale_raw = config.locale
            eff_dup_hint = config.duplicate_hint
            eff_nudge = config.unfulfilled_promise_nudge
        else:
            eff_kind = task_kind
            eff_tools = tool_names
            eff_extra_key = extra_key
            eff_phrases = promise_phrases
            eff_req_dispatch = require_dispatch_when_promised
            eff_prevent_dup = prevent_duplicate_in_turn
            eff_err_code = error_code
            eff_modes = modes
            eff_order = order
            eff_policy = failure_policy
            eff_locale_raw = locale
            eff_dup_hint = duplicate_hint
            eff_nudge = unfulfilled_promise_nudge

        self.order = int(eff_order)
        self.failure_policy: FailurePolicy = eff_policy
        self._task_kind: str | None = str(eff_kind).strip() if eff_kind else None
        self._tool_names: frozenset[str] = frozenset(str(name) for name in eff_tools if str(name))
        self._extra_key: str = (
            str(eff_extra_key)
            if eff_extra_key
            else (f"async_dispatched_in_turn:{self._task_kind}" if self._task_kind else "async_dispatched_in_turn")
        )
        self._inflight_key: str = f"{self._extra_key}:inflight"
        self._inflight_step_key: str = f"{self._extra_key}:inflight_step"
        self._promise_phrases: tuple[str, ...] = tuple(str(p) for p in eff_phrases if str(p))
        self._require_dispatch = bool(eff_req_dispatch)
        self._prevent_duplicate = bool(eff_prevent_dup)
        self._error_code = str(eff_err_code or "ASYNC_TASK_ALREADY_DISPATCHED")
        self._modes: frozenset[str] | None = frozenset(str(m) for m in eff_modes) if eff_modes is not None else None
        explicit_loc = extract_explicit_locale(eff_locale_raw)
        self._explicit_catalog: PluginLocale | None = explicit_loc
        self._locale: PluginLocale = explicit_loc or "zh"
        self._explicit_duplicate_hint: str | None = eff_dup_hint
        self._explicit_unfulfilled_nudge: str | None = eff_nudge

    def bind_prompt_catalog(self, catalog: Any) -> None:
        """在未显式指定 `locale` 时自动绑定控制平面的 `PromptCatalog` 语种。"""
        if self._explicit_catalog is None:
            self._locale = resolve_plugin_locale(catalog, default=self._locale)

    def _mode_matches(self, mode: ModeSpec) -> bool:
        return self._modes is None or mode.name in self._modes

    def _has_emitted_task(self, ctx: AgentContext) -> bool:
        """兼容检查 `ctx.emitted_task_uids` 与 `ctx.emitted_resources.ids_for('async_task')`。"""
        emitted_uids = getattr(ctx, "emitted_task_uids", None)
        if emitted_uids:
            if self._task_kind is None:
                return True
            if isinstance(emitted_uids, Mapping):
                kind_bucket = emitted_uids.get(self._task_kind)
                if kind_bucket:
                    return True
        if self._task_kind is None:
            resources = getattr(ctx, "emitted_resources", None)
            if resources is not None and hasattr(resources, "ids_for"):
                if resources.ids_for("async_task"):
                    return True
        return False

    @staticmethod
    def _current_step(ctx: AgentContext) -> int:
        """提取当前步号（缺省或为 None 时视作 0）。"""
        raw_step = getattr(ctx, "step", 0)
        return int(raw_step) if raw_step is not None else 0

    def _cleanup_stale_inflight(self, ctx: AgentContext) -> None:
        """若记录的 in-flight 占位步号与当前步号不一致，自动清理上一步残留占位以防死锁。"""
        if self._inflight_key not in ctx.extras:
            ctx.extras.pop(self._inflight_step_key, None)
            return
        recorded_step = ctx.extras.get(self._inflight_step_key)
        if (
            recorded_step is None
            or isinstance(recorded_step, bool)
            or not isinstance(recorded_step, int)
            or recorded_step != self._current_step(ctx)
        ):
            ctx.extras.pop(self._inflight_key, None)
            ctx.extras.pop(self._inflight_step_key, None)

    def _inflight_call_ids(self, ctx: AgentContext) -> set[str]:
        """获取或初始化当前轮次本 Hook 的 in-flight 占位 `call_id` 集合。"""
        bucket = ctx.extras.get(self._inflight_key)
        if isinstance(bucket, set):
            return bucket
        updated: set[str] = set(bucket) if isinstance(bucket, (frozenset, list, tuple)) else set()
        ctx.extras[self._inflight_key] = updated
        return updated

    def has_inflight(self, ctx: AgentContext) -> bool:
        """判断当前轮次当前步是否存在已放行但尚未完成的同类异步派发调用（自动清理跨步残留）。"""
        self._cleanup_stale_inflight(ctx)
        bucket = ctx.extras.get(self._inflight_key)
        return isinstance(bucket, (set, frozenset, list, tuple)) and len(bucket) > 0

    def is_dispatched(self, ctx: AgentContext) -> bool:
        """判断当前轮次是否已派发本 Hook 监控的异步任务类型。"""
        if ctx.extras.get(self._extra_key):
            return True
        if self._task_kind is not None:
            kinds = ctx.extras.get(_DISPATCHED_KINDS_EXTRA_KEY)
            if isinstance(kinds, (set, frozenset, list, tuple)) and self._task_kind in kinds:
                return True
        return self._has_emitted_task(ctx)

    def mark_dispatched(self, ctx: AgentContext, *, task_uid: str | None = None) -> None:
        """在上下文中记录本轮已派发状态，并同步可选 `task_uid` 至资源追踪器。"""
        ctx.extras[self._extra_key] = True
        if self._task_kind is not None:
            kinds = ctx.extras.get(_DISPATCHED_KINDS_EXTRA_KEY)
            if isinstance(kinds, set):
                kinds.add(self._task_kind)
            else:
                updated: set[str] = set(kinds) if isinstance(kinds, (frozenset, list, tuple)) else set()
                updated.add(self._task_kind)
                ctx.extras[_DISPATCHED_KINDS_EXTRA_KEY] = updated
        if task_uid:
            resources = getattr(ctx, "emitted_resources", None)
            if resources is not None and hasattr(resources, "record"):
                resources.record("async_task", str(task_uid))

    def _duplicate_hint_text(self) -> str:
        if self._explicit_duplicate_hint is not None:
            return self._explicit_duplicate_hint
        return get_plugin_message("dispatch.duplicate_hint", self._locale)

    def _unfulfilled_promise_text(self) -> str:
        target_tools = " / ".join(sorted(self._tool_names)) or (self._task_kind or "async_tool")
        if self._explicit_unfulfilled_nudge is not None:
            return self._explicit_unfulfilled_nudge.format(tools=target_tools)
        return get_plugin_message(self._promise_message_key(), self._locale, tools=target_tools)

    def _promise_message_key(self) -> str:
        return "dispatch.unfulfilled_promise"

    async def before_tool(
        self,
        call: ToolCallRequest,
        spec: ToolSpec | None,
        mode: ModeSpec,
        ctx: AgentContext,
    ) -> BeforeToolVerdict:
        """同轮已派发或同批已有 in-flight 占位时立即短路拦截，杜绝并发双穿透 TOCTOU。"""
        _ = spec
        if self._prevent_duplicate and self._mode_matches(mode) and call.name in self._tool_names:
            if self.is_dispatched(ctx) or self.has_inflight(ctx):
                return ToolShortCircuitErr(
                    error_code=self._error_code,
                    hint=self._duplicate_hint_text(),
                )
            token = str(call.call_id or "__default__")
            self._inflight_call_ids(ctx).add(token)
            ctx.extras[self._inflight_step_key] = self._current_step(ctx)
        return ToolProceed()

    async def after_tool(
        self,
        call: ToolCallRequest,
        result: ToolResult,
        spec: ToolSpec | None,
        mode: ModeSpec,
        ctx: AgentContext,
    ) -> AfterToolOutcome:
        """清理 in-flight 占位；仅真实成功执行（非占位/非失败）时升级为正式已派发状态。"""
        _ = spec
        if self._mode_matches(mode) and call.name in self._tool_names:
            token = str(call.call_id or "__default__")
            bucket = ctx.extras.get(self._inflight_key)
            if isinstance(bucket, set):
                bucket.discard(token)
                if not bucket:
                    ctx.extras.pop(self._inflight_key, None)
                    ctx.extras.pop(self._inflight_step_key, None)
            is_placeholder = bool(getattr(result, "is_placeholder", False))
            if result.ok and not is_placeholder:
                raw_data = getattr(result, "data", None)
                task_uid = None
                if isinstance(raw_data, Mapping):
                    candidate = raw_data.get("taskUid") or raw_data.get("task_uid")
                    if isinstance(candidate, str) and candidate:
                        task_uid = candidate
                self.mark_dispatched(ctx, task_uid=task_uid)
        return AfterToolOutcome(observation_text=result.text)

    async def check_exit(self, draft_text: str, mode: ModeSpec, ctx: AgentContext) -> ExitVerdict:
        """拦截宣称已启动后台任务但实际未派发工具的空口承诺草稿。"""
        if not self._mode_matches(mode):
            return ExitAccept(final_text=draft_text)
        if (
            self._require_dispatch
            and self._promise_phrases
            and any(phrase in draft_text for phrase in self._promise_phrases)
            and not self.is_dispatched(ctx)
        ):
            return ExitForceContinue(nudge_message=self._unfulfilled_promise_text())
        return ExitAccept(final_text=draft_text)


__all__ = [
    "SingleAsyncDispatchConfig",
    "SingleAsyncDispatchPerTurnHook",
]
