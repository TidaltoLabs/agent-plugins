"""官方网关配额与上下文预算协调器扩展插件（实现 `agent_core.StateReconciler`）。"""

from __future__ import annotations

from typing import Literal

from tidaltolabs.agent_core import CoreError, ReconcileResult, TurnState

from tidaltolabs.agent_plugins.gateway.admission import DailyTurnQuotaGuard


class GatewayQuotaReconciler:
    """步前配额与窗口降级协调器：在每步模型调用前核验租户日配额并支持超限阻断或窗口降级。"""

    name: str = "gateway_quota_budget"

    def __init__(
        self,
        quota_guard: DailyTurnQuotaGuard,
        *,
        order: int = 5,
        failure_policy: Literal["fail_open", "fail_closed"] = "fail_closed",
        block_on_over_limit: bool = True,
        over_limit_context_window: int | None = None,
    ) -> None:
        if failure_policy == "fail_open" and block_on_over_limit:
            raise ValueError(
                "GatewayQuotaReconciler 不允许同时设置 failure_policy='fail_open' 与 block_on_over_limit=True"
            )
        if over_limit_context_window is not None and int(over_limit_context_window) <= 0:
            raise ValueError("over_limit_context_window 必须为正整数")
        self.order = int(order)
        self.failure_policy: Literal["fail_open", "fail_closed"] = failure_policy
        self._guard = quota_guard
        self._block_on_over_limit = block_on_over_limit
        self._over_limit_context_window = (
            int(over_limit_context_window) if over_limit_context_window is not None else None
        )

    async def reconcile(self, state: TurnState) -> ReconcileResult | None:
        """每轮首次（以 run_id 为幂等键）执行配额核验，超限时阻断或缩小上下文预算窗口。"""
        if state.spec.is_subagent:
            return None
        decision = await self._guard.charge(
            str(state.ctx.user_id),
            charge_id=state.ctx.run_id or None,
        )
        state.ctx.extras["quota_decision"] = decision
        if not decision.over:
            return None
        if self._block_on_over_limit:
            raise CoreError(
                "DAILY_QUOTA_EXCEEDED",
                f"当日对话配额已达上限（{decision.count}/{decision.limit}），请明日再试。",
                status_code=429,
            )
        if (
            self._over_limit_context_window is not None
            and state.context_window_override != self._over_limit_context_window
        ):
            state.context_window_override = self._over_limit_context_window
            return ReconcileResult(
                changed=True,
                reason=f"配额超限（{decision.count}/{decision.limit}），已触发上下文窗口优雅降级",
            )
        return None
