"""带 HITL 审批门控的定时任务工具积木与无头调度触发器工厂。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    ToolResult,
    ToolRiskLevel,
    TurnInput,
    local_tool,
)
from tidaltolabs.agent_protocol import (
    CanonicalMessage,
    ContentDeltaPayload,
    TextBlock,
)
from tidaltolabs.agent_runtime import (
    ConversationStore,
    JobTriggerFn,
    ScheduledJobRecord,
    ScheduleStore,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def build_headless_schedule_trigger(
    app: AgentRuntimeApp,
    *,
    conversations: ConversationStore | None = None,
) -> JobTriggerFn:
    """构造可供 ScheduleRunner 消费的无头 Agent 回合触发回调，可选将巡检摘要写入会话。"""

    async def _trigger(job: ScheduledJobRecord) -> None:
        conv_uid = f"sched_{job.job_uid}"
        if conversations is not None:
            existing = await conversations.get_conversation(conv_uid)
            if existing is None:
                await conversations.create_conversation(
                    conv_uid,
                    user_id=job.owner_id,
                    mode=job.mode,
                    title=f"[定时任务] {job.name}",
                    principal=job.principal,
                    group_name="scheduled",
                )
            await conversations.append_messages(
                conv_uid,
                [CanonicalMessage(id=f"msg_{uuid.uuid4().hex[:8]}", role="user", blocks=[TextBlock(text=job.prompt)])],
            )

        chunks: list[str] = []
        async for frame in app.run_turn(
            TurnInput(
                message=job.prompt,
                mode=job.mode,
                metadata={"headless": True, "scheduledJobUid": job.job_uid},
            ),
            user_id=job.owner_id,
            username="scheduler",
            principal=job.principal,
            conversation_uid=conv_uid,
        ):
            if isinstance(frame.payload, ContentDeltaPayload):
                chunks.append(frame.payload.delta)

        if conversations is not None:
            text = "".join(chunks).strip() or "（无正文输出）"
            await conversations.append_messages(
                conv_uid,
                [
                    CanonicalMessage(
                        id=f"msg_{uuid.uuid4().hex[:8]}",
                        role="assistant",
                        blocks=[TextBlock(text=text)],
                    )
                ],
            )

    return _trigger


class SchedulerCapability:
    """定时任务管理积木：READ 查询 + APPROVAL_REQUIRED（自动触发 HITL 审批）创建与启停。"""

    def __init__(
        self,
        schedule_store: ScheduleStore,
        *,
        default_interval_seconds: int = 3600,
        modes: tuple[str, ...] = (),
    ) -> None:
        self._store = schedule_store
        self._default_interval = max(1, default_interval_seconds)
        self._modes = frozenset(modes)

    @property
    def name(self) -> str:
        return "scheduler"

    @property
    def version(self) -> str:
        return "0.1.0"

    def install(self, app: AgentRuntimeApp) -> None:
        """向控制平面挂载定时任务只读查询与受 HITL 保护的写操作工具。"""

        @local_tool(
            name="schedule_list_jobs",
            description="查看当前已启用的定时巡检/自动化任务列表。",
            parameters_schema={"type": "object", "properties": {}},
            modes=self._modes,
            risk_level=ToolRiskLevel.READ,
            pack="automation",
            stage="查询定时任务",
            title="列出定时任务",
        )
        async def schedule_list_jobs(args: dict[str, Any], ctx: AgentContext) -> ToolResult:
            _ = (args, ctx)
            far_future = datetime(2099, 12, 31, tzinfo=timezone.utc)
            jobs = await self._store.list_due_jobs(now=far_future)
            items = [j.model_dump(by_alias=True, mode="json") for j in jobs]
            return ToolResult(
                ok=True,
                data=items,
                text=f"当前共有 {len(items)} 个已启用定时任务。",
            )

        @local_tool(
            name="schedule_create_job",
            description="创建一个周期性执行的后台 Agent 定时任务（高风险写操作，需经用户审批确认）。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "任务名称"},
                    "prompt": {"type": "string", "description": "每次定时到期触发时发送给 Agent 的指令"},
                    "interval_seconds": {"type": "integer", "description": "执行间隔秒数"},
                    "mode": {"type": "string", "description": "执行所属业务模式，默认继承当前会话模式"},
                },
                "required": ["name", "prompt"],
            },
            modes=self._modes,
            risk_level=ToolRiskLevel.APPROVAL_REQUIRED,
            pack="automation",
            stage="创建定时任务",
            title="创建定时任务",
        )
        async def schedule_create_job(args: dict[str, Any], ctx: AgentContext) -> ToolResult:
            interval = int(args.get("interval_seconds") or self._default_interval)
            interval = max(10, interval)
            job_uid = f"job_{uuid.uuid4().hex[:10]}"
            now = _utc_now()
            rec = ScheduledJobRecord(
                job_uid=job_uid,
                name=str(args.get("name") or "定时巡检"),
                interval_seconds=interval,
                next_run_at=now + timedelta(seconds=interval),
                enabled=True,
                mode=str(args.get("mode") or ctx.mode or "default"),
                prompt=str(args.get("prompt") or ""),
                owner_id=str(ctx.user_id),
                principal=str(ctx.principal) if ctx.principal is not None else None,
            )
            saved = await self._store.upsert_job(rec)
            return ToolResult(
                ok=True,
                data=saved.model_dump(by_alias=True, mode="json"),
                text=f"定时任务「{saved.name}」（{saved.job_uid}，间隔 {interval}s）已创建并启用。",
            )

        @local_tool(
            name="schedule_toggle_job",
            description="开启或暂停已有定时任务（高风险写操作，需经用户审批确认）。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "job_uid": {"type": "string", "description": "目标任务 UID"},
                    "enabled": {"type": "boolean", "description": "true 启用 / false 暂停"},
                },
                "required": ["job_uid", "enabled"],
            },
            modes=self._modes,
            risk_level=ToolRiskLevel.APPROVAL_REQUIRED,
            pack="automation",
            stage="调整定时任务",
            title="启停定时任务",
        )
        async def schedule_toggle_job(args: dict[str, Any], ctx: AgentContext) -> ToolResult:
            _ = ctx
            job_uid = str(args.get("job_uid") or "")
            existing = await self._store.get_job(job_uid)
            if existing is None:
                return ToolResult(ok=False, error_code="JOB_NOT_FOUND", error_message=f"定时任务不存在: {job_uid}")
            updated = await self._store.upsert_job(existing.model_copy(update={"enabled": bool(args.get("enabled"))}))
            state_label = "启用" if updated.enabled else "暂停"
            return ToolResult(
                ok=True,
                data=updated.model_dump(by_alias=True, mode="json"),
                text=f"定时任务「{updated.name}」（{updated.job_uid}）已{state_label}。",
            )

        app.register_tool(schedule_list_jobs)
        app.register_tool(schedule_create_job)
        app.register_tool(schedule_toggle_job)
