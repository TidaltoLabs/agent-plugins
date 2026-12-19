"""深度专项报告快车道与单轮去重门禁 Hook。"""

from __future__ import annotations

import uuid
from collections.abc import Collection

from tidaltolabs.agent_core import AgentContext, ModeSpec, ToolCallRequest, ToolResult, ToolSpec, TurnInput
from tidaltolabs.agent_core.hooks import (
    AfterToolOutcome,
    ExitAccept,
    ExitForceContinue,
    ExitVerdict,
    FailurePolicy,
    RouteContinue,
    RouteDispatchAsync,
    RouteVerdict,
)

REPORT_DISPATCHED_KEY = "report_dispatched_in_turn"


class ReportFastRouteHook:
    """可选的 System 0 轮前快车道路由 Hook：匹配专项报告直连词时跳过 ReAct 直接派发任务。"""

    def __init__(
        self,
        *,
        order: int = 20,
        failure_policy: FailurePolicy = "fail_open",
        trigger_keywords: tuple[str, ...] = ("生成专项报告", "导出深度报告"),
        modes: Collection[str] | None = None,
    ) -> None:
        self.order = order
        self.failure_policy: FailurePolicy = failure_policy
        self._keywords = trigger_keywords
        self._modes = frozenset(str(m) for m in modes) if modes is not None else None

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
                    "title": f"{turn.message[:20]}专项报告",
                },
                immediate_reply="已为您发起异步深度专项报告生成任务，完成后卡片将自动呈现在对话中。",
            )
        return RouteContinue()


class SingleReportPerTurnGateHook:
    """记录报告派发状态并在 PreExit 拦截无实物承诺的空口回执，避免单轮重复或空跑。"""

    def __init__(
        self,
        *,
        order: int = 20,
        failure_policy: FailurePolicy = "fail_open",
        require_dispatch_when_promised: bool = True,
        tool_names: Collection[str] = ("delegate_deep_report",),
        promise_phrases: tuple[str, ...] = ("报告已加入后台生成",),
        modes: Collection[str] | None = None,
    ) -> None:
        self.order = order
        self.failure_policy: FailurePolicy = failure_policy
        self._require_dispatch = require_dispatch_when_promised
        self._tool_names = frozenset(tool_names)
        self._promise_phrases = tuple(promise_phrases)
        self._modes = frozenset(str(m) for m in modes) if modes is not None else None

    async def after_tool(
        self,
        call: ToolCallRequest,
        result: ToolResult,
        spec: ToolSpec | None,
        mode: ModeSpec,
        ctx: AgentContext,
    ) -> AfterToolOutcome:
        _ = spec
        if self._modes is not None and mode.name not in self._modes:
            return AfterToolOutcome(observation_text=result.text)
        if call.name in self._tool_names and result.ok:
            ctx.extras[REPORT_DISPATCHED_KEY] = True
        return AfterToolOutcome(observation_text=result.text)

    async def check_exit(self, draft_text: str, mode: ModeSpec, ctx: AgentContext) -> ExitVerdict:
        if self._modes is not None and mode.name not in self._modes:
            return ExitAccept(final_text=draft_text)
        if (
            self._require_dispatch
            and any(phrase in draft_text for phrase in self._promise_phrases)
            and not ctx.extras.get(REPORT_DISPATCHED_KEY)
        ):
            target_tools = " / ".join(sorted(self._tool_names))
            return ExitForceContinue(
                nudge_message=f"检测到回复宣称已启动报告任务，但尚未调用 {target_tools}；请实际调用工具后再结束。"
            )
        return ExitAccept(final_text=draft_text)


__all__ = [
    "REPORT_DISPATCHED_KEY",
    "ReportFastRouteHook",
    "SingleReportPerTurnGateHook",
]
