"""深度专项报告快车道与单轮去重门禁 Hook（基于 `SingleAsyncDispatchPerTurnHook` 复用）。"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any

from tidaltolabs.agent_core import AgentContext, ModeSpec, TurnInput
from tidaltolabs.agent_core.hooks import (
    FailurePolicy,
    RouteContinue,
    RouteDispatchAsync,
    RouteVerdict,
)

from tidaltolabs.agent_plugins._i18n import (
    PluginLocale,
    extract_explicit_locale,
    get_plugin_message,
    resolve_plugin_locale,
)
from tidaltolabs.agent_plugins.dispatch import SingleAsyncDispatchPerTurnHook

REPORT_DISPATCHED_KEY = "report_dispatched_in_turn"


class ReportFastRouteHook:
    """可选的 System 0 轮前快车道路由 Hook：匹配专项报告直连词时跳过 ReAct 直接派发任务。

    支持 `locale` 显式语种覆盖与 `bind_prompt_catalog(catalog)` 自动跟随控制平面语种切换。
    """

    def __init__(
        self,
        *,
        order: int = 20,
        failure_policy: FailurePolicy = "fail_open",
        trigger_keywords: tuple[str, ...] = ("生成专项报告", "导出深度报告"),
        modes: Collection[str] | None = None,
        locale: str | None = None,
    ) -> None:
        self.order = order
        self.failure_policy: FailurePolicy = failure_policy
        self._keywords = trigger_keywords
        self._modes = frozenset(str(m) for m in modes) if modes is not None else None
        explicit_loc = extract_explicit_locale(locale)
        self._explicit_catalog: PluginLocale | None = explicit_loc
        self._locale: PluginLocale = explicit_loc or "zh"

    def bind_prompt_catalog(self, catalog: Any) -> None:
        """在未显式指定 `locale` 时自动绑定控制平面的 `PromptCatalog` / `AgentKitProfile` 语种。"""
        if self._explicit_catalog is None:
            self._locale = resolve_plugin_locale(catalog, default=self._locale)

    async def route(self, turn: TurnInput, mode: ModeSpec, ctx: AgentContext) -> RouteVerdict:
        if self._modes is not None and mode.name not in self._modes:
            return RouteContinue()
        if turn.hitl_resolution is not None:
            return RouteContinue()
        if any(kw in turn.message for kw in self._keywords):
            ctx.extras[REPORT_DISPATCHED_KEY] = True
            return RouteDispatchAsync(
                task_kind="deep_report",
                payload={
                    "taskUid": f"rpt_{uuid.uuid4().hex[:10]}",
                    "topic": turn.message,
                    "title": get_plugin_message("report.fast_route_title", self._locale, topic=turn.message[:20]),
                },
                immediate_reply=get_plugin_message("report.fast_route_reply", self._locale),
            )
        return RouteContinue()


class SingleReportPerTurnGateHook(SingleAsyncDispatchPerTurnHook):
    """单轮深度报告防重派发与空口承诺拦截 Hook（完整实现 `before_tool`/`after_tool`/`check_exit`）。"""

    def __init__(
        self,
        *,
        order: int = 20,
        failure_policy: FailurePolicy = "fail_open",
        require_dispatch_when_promised: bool = True,
        prevent_duplicate_in_turn: bool = True,
        tool_names: Collection[str] = ("delegate_deep_report",),
        promise_phrases: tuple[str, ...] = ("报告已加入后台生成",),
        modes: Collection[str] | None = None,
        locale: str | None = None,
    ) -> None:
        super().__init__(
            task_kind="deep_report",
            tool_names=tool_names,
            extra_key=REPORT_DISPATCHED_KEY,
            promise_phrases=promise_phrases,
            require_dispatch_when_promised=require_dispatch_when_promised,
            prevent_duplicate_in_turn=prevent_duplicate_in_turn,
            error_code="ASYNC_TASK_ALREADY_DISPATCHED",
            modes=modes,
            order=order,
            failure_policy=failure_policy,
            locale=locale,
        )

    def _promise_message_key(self) -> str:
        return "dispatch.report_unfulfilled_promise"


__all__ = [
    "REPORT_DISPATCHED_KEY",
    "ReportFastRouteHook",
    "SingleReportPerTurnGateHook",
]
