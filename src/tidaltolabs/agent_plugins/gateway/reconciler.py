"""官方网关配额与上下文预算协调器扩展插件（实现 `agent_core.StateReconciler`）。"""

from __future__ import annotations

import uuid
from typing import Literal

from tidaltolabs.agent_core import CoreError, TurnState
from tidaltolabs.agent_core.state import ReconcileResult

from tidaltolabs.agent_plugins.gateway.admission import DailyTurnQuotaGuard

_TURN_CHARGE_ID_EXTRA_KEY = "_gateway_quota_charge_id"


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
        """每轮首次执行配额核验（无 `run_id` 时生成单轮幂等键存 `ctx.extras`），超限时阻断或缩小窗口。"""
        if state.spec.profile.is_subagent:
            return None
        charge_id = state.ctx.run_id
        if not charge_id:
            existing_id = state.ctx.extras.get(_TURN_CHARGE_ID_EXTRA_KEY)
            if isinstance(existing_id, str) and existing_id:
                charge_id = existing_id
            else:
                charge_id = f"turn_{uuid.uuid4().hex}"
                state.ctx.extras[_TURN_CHARGE_ID_EXTRA_KEY] = charge_id
        decision = await self._guard.charge(
            str(state.ctx.user_id),
            charge_id=charge_id,
            failure_policy=self.failure_policy,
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
            and state.compaction.context_window_override != self._over_limit_context_window
        ):
            state.compaction.context_window_override = self._over_limit_context_window
            return ReconcileResult(
                changed=True,
                reason=f"配额超限（{decision.count}/{decision.limit}），已触发上下文窗口优雅降级",
            )
        return None
