"""带 HITL 审批门控的定时任务工具积木与无头调度触发器工厂。"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Protocol, runtime_checkable

from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    CoreError,
    ToolResult,
    ToolRiskLevel,
    TurnInput,
    local_tool,
)
from tidaltolabs.agent_core.state import MAIN_TURN_PROFILE, TurnSpec
from tidaltolabs.agent_protocol import (
    CanonicalMessage,
    ContentDeltaPayload,
    DonePayload,
    ErrorPayload,
    TextBlock,
)
from tidaltolabs.agent_runtime import (
    ConversationStore,
    JobTriggerFn,
    ScheduledJobRecord,
    ScheduleStore,
    compute_next_cron_run,
)

from tidaltolabs.agent_plugins._version import __version__


@runtime_checkable
class DeletableScheduleStore(Protocol):
    """可选删除扩展协议：底层 `ScheduleStore` 实现该方法即可启用 `schedule_delete_job`。"""

    async def delete_job(self, job_uid: str, *, owner_id: str) -> bool:
        """删除当前用户拥有的指定定时任务；不存在返回 `False`，越权应抛 `PermissionError`。"""
        ...


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_bool_flag(raw: Any) -> bool | None:
    """严格解析布尔开关，避免 `bool(\"false\") is True` 类误判。"""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in {"true", "1", "yes", "on"}:
            return True
        if norm in {"false", "0", "no", "off"}:
            return False
    return None


def build_headless_schedule_trigger(
    app: AgentRuntimeApp,
    *,
    conversations: ConversationStore | None = None,
    conversation_strategy: Literal["per_run", "shared"] = "per_run",
) -> JobTriggerFn:
    """构造可供 ScheduleRunner 消费的无头 Agent 回合触发回调，支持 `per_run`/`shared` 会话策略。"""

    async def _trigger(job: ScheduledJobRecord) -> None:
        conv_uid = (
            f"sched_{job.job_uid}_{uuid.uuid4().hex[:8]}"
            if conversation_strategy == "per_run"
            else f"sched_{job.job_uid}"
        )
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
            elif str(existing.user_id) != str(job.owner_id):
                raise PermissionError(f"定时任务会话 {conv_uid} 归属冲突，禁止跨租户写入。")
            await conversations.append_messages(
                conv_uid,
                [CanonicalMessage(id=f"msg_{uuid.uuid4().hex[:8]}", role="user", blocks=[TextBlock(text=job.prompt)])],
            )

        chunks: list[str] = []
        error_msg: str | None = None
        turn_in = TurnInput(
            message=job.prompt,
            mode=job.mode,
            metadata={"headless": True, "scheduledJobUid": job.job_uid},
        )
        kernel = getattr(app, "kernel", None)
        get_mode_fn = getattr(app, "get_mode", None)
        create_ctx_fn = getattr(app, "create_context", None)
        if kernel is not None and callable(get_mode_fn) and callable(create_ctx_fn):
            mode_spec = get_mode_fn(job.mode)
            ctx = create_ctx_fn(
                user_id=job.owner_id,
                username="scheduler",
                mode=mode_spec.name,
                principal=job.principal,
                conversation_uid=conv_uid,
                turn=turn_in,
            )
            frame_stream = kernel.stream_spec(
                TurnSpec(
                    turn_input=turn_in,
                    mode=mode_spec,
                    profile=replace(MAIN_TURN_PROFILE, allow_hitl=False),
                ),
                ctx,
            )
        else:
            frame_stream = app.run_turn(
                turn_in,
                user_id=job.owner_id,
                username="scheduler",
                principal=job.principal,
                conversation_uid=conv_uid,
            )

        try:
            async with contextlib.aclosing(frame_stream) as stream:
                async for frame in stream:
                    if isinstance(frame.payload, ContentDeltaPayload):
                        chunks.append(frame.payload.delta)
                    elif frame.event == "content_reset":
                        chunks.clear()
                    elif isinstance(frame.payload, DonePayload):
                        if frame.payload.finish_reason in {
                            "hitl_paused",
                            "disambiguation_required",
                            "refused",
                            "cancelled",
                            "circuit_breaker",
                            "error",
                        }:
                            detail = frame.payload.reason_detail or "无头定时任务未能正常完结"
                            error_msg = f"[{frame.payload.finish_reason}] {detail}"
                    elif isinstance(frame.payload, ErrorPayload):
                        error_msg = f"[{frame.payload.error_code}] {frame.payload.message}"
        except asyncio.CancelledError:
            if conversations is not None:
                await asyncio.shield(
                    conversations.append_messages(
                        conv_uid,
                        [
                            CanonicalMessage(
                                id=f"msg_{uuid.uuid4().hex[:8]}",
                                role="assistant",
                                blocks=[TextBlock(text="定时任务执行已取消。")],
                            )
                        ],
                    )
                )
            raise
        except BaseException as exc:
            if conversations is not None:
                await conversations.append_messages(
                    conv_uid,
                    [
                        CanonicalMessage(
                            id=f"msg_{uuid.uuid4().hex[:8]}",
                            role="assistant",
                            blocks=[TextBlock(text=f"定时任务执行异常中断：{type(exc).__name__}: {exc}")],
                        )
                    ],
                )
            raise

        if error_msg is not None:
            if conversations is not None:
                await conversations.append_messages(
                    conv_uid,
                    [
                        CanonicalMessage(
                            id=f"msg_{uuid.uuid4().hex[:8]}",
                            role="assistant",
                            blocks=[TextBlock(text=f"定时任务执行失败：{error_msg}")],
                        )
                    ],
                )
            raise RuntimeError(f"定时任务执行失败: {error_msg}")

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


def _build_schedule_record(
    *,
    job_uid: str,
    name: str,
    prompt: str,
    mode_name: str,
    owner_id: str,
    principal: str | None,
    raw_cron: str | None,
    raw_interval: Any,
    default_interval: int,
    tz_name: str,
    enabled: bool = True,
) -> tuple[ScheduledJobRecord, str]:
    """统一构建与校验定时任务记录及调度说明文案。"""
    now = _utc_now()
    if raw_cron is not None:
        next_run = compute_next_cron_run(raw_cron, now, tz_name=tz_name)
        rec = ScheduledJobRecord(
            job_uid=job_uid,
            name=name,
            interval_seconds=None,
            cron_expr=raw_cron,
            timezone=tz_name,
            next_run_at=next_run,
            enabled=enabled,
            mode=mode_name,
            prompt=prompt,
            owner_id=owner_id,
            principal=principal,
        )
        return rec, f"Cron `{raw_cron}` ({tz_name})"

    parsed_int = (
        int(raw_interval)
        if raw_interval is not None and not isinstance(raw_interval, bool)
        else default_interval
    )
    if isinstance(raw_interval, bool) or parsed_int < 1:
        raise ValueError("interval_seconds 必须为 >= 1 的整数")
    interval = max(10, parsed_int)
    rec = ScheduledJobRecord(
        job_uid=job_uid,
        name=name,
        interval_seconds=interval,
        timezone=tz_name,
        next_run_at=now + timedelta(seconds=interval),
        enabled=enabled,
        mode=mode_name,
        prompt=prompt,
        owner_id=owner_id,
        principal=principal,
    )
    return rec, f"间隔 {interval}s"


class SchedulerCapability:
    """定时任务管理积木：READ 查询 + APPROVAL_REQUIRED（自动触发 HITL 审批）创建、更新、启停与删除。"""

    def __init__(
        self,
        schedule_store: ScheduleStore,
        *,
        default_interval_seconds: int = 3600,
        max_jobs_per_user: int = 50,
        modes: tuple[str, ...] = (),
    ) -> None:
        self._store = schedule_store
        self._default_interval = max(1, default_interval_seconds)
        self._max_jobs_per_user = max(1, int(max_jobs_per_user))
        self._modes = frozenset(modes)

    @property
    def name(self) -> str:
        return "scheduler"

    @property
    def version(self) -> str:
        return __version__

    def install(self, app: AgentRuntimeApp) -> None:
        """向控制平面挂载定时任务只读查询与受 HITL 保护的写操作工具。"""

        @local_tool(
            name="schedule_list_jobs",
            description="查看当前用户的定时巡检/自动化任务列表（严格按当前用户隔离）。",
            parameters_schema={"type": "object", "properties": {}},
            modes=self._modes,
            risk_level=ToolRiskLevel.READ,
            pack="automation",
            stage="查询定时任务",
            title="列出定时任务",
        )
        async def schedule_list_jobs(args: dict[str, Any], ctx: AgentContext) -> ToolResult:
            _ = args
            owner = str(ctx.user_id)
            jobs = await self._store.list_jobs(owner_id=owner)
            items = [j.model_dump(by_alias=True, mode="json") for j in jobs]
            return ToolResult(
                ok=True,
                data=items,
                text=f"当前共有 {len(items)} 个属于您的定时任务。",
            )

        @local_tool(
            name="schedule_create_job",
            description="创建一个周期性执行的后台 Agent 定时任务（支持固定间隔或 5 段 Cron + 时区；需经用户审批）。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "任务名称"},
                    "prompt": {"type": "string", "description": "每次定时到期触发时发送给 Agent 的指令"},
                    "interval_seconds": {"type": "integer", "description": "固定执行间隔秒数"},
                    "cron_expr": {
                        "type": "string",
                        "description": "标准 5 段 Cron 表达式（与 interval_seconds 二选一）",
                    },
                    "timezone": {"type": "string", "description": "Cron 所在时区名（默认 UTC）"},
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
            owner = str(ctx.user_id)
            existing_jobs = await self._store.list_jobs(owner_id=owner)
            if len(existing_jobs) >= self._max_jobs_per_user:
                return ToolResult(
                    ok=False,
                    error_code="SCHEDULE_QUOTA_EXCEEDED",
                    error_message=f"每个用户最多允许创建 {self._max_jobs_per_user} 个定时任务，请先清理无用任务。",
                )
            prompt = str(args.get("prompt") or "").strip()
            if not prompt:
                return ToolResult(
                    ok=False,
                    error_code="INVALID_SCHEDULE",
                    error_message="定时任务指令 prompt 不能为空。",
                )
            target_mode = str(args.get("mode") or ctx.mode or "default").strip() or "default"
            try:
                mode_spec = app.get_mode(target_mode)
            except (CoreError, KeyError):
                return ToolResult(
                    ok=False,
                    error_code="INVALID_SCHEDULE",
                    error_message=f"未注册的执行模式: {target_mode!r}",
                )
            try:
                mode_spec.access_policy.check_mode_access(mode_spec.name, ctx.principal)
            except Exception as exc:
                return ToolResult(
                    ok=False,
                    error_code="MODE_ACCESS_DENIED",
                    error_message=f"无权使用模式 {mode_spec.name!r} 创建定时任务: {exc}",
                )

            raw_cron = str(args.get("cron_expr") or "").strip() or None
            tz_name = str(args.get("timezone") or "UTC").strip() or "UTC"
            job_uid = f"job_{uuid.uuid4().hex[:10]}"
            try:
                rec, sched_desc = _build_schedule_record(
                    job_uid=job_uid,
                    name=str(args.get("name") or "定时巡检"),
                    prompt=prompt,
                    mode_name=mode_spec.name,
                    owner_id=owner,
                    principal=str(ctx.principal) if ctx.principal is not None else None,
                    raw_cron=raw_cron,
                    raw_interval=args.get("interval_seconds"),
                    default_interval=self._default_interval,
                    tz_name=tz_name,
                )
            except Exception as exc:
                return ToolResult(
                    ok=False,
                    error_code="INVALID_SCHEDULE",
                    error_message=f"非法定时配置: {exc}",
                )

            saved = await self._store.upsert_job(rec)
            return ToolResult(
                ok=True,
                data=saved.model_dump(by_alias=True, mode="json"),
                text=f"定时任务「{saved.name}」（{saved.job_uid}，{sched_desc}）已创建并启用。",
            )

        @local_tool(
            name="schedule_update_job",
            description="更新当前用户已有定时任务的名称、指令或调度周期（需经用户审批确认）。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "job_uid": {"type": "string", "description": "目标任务 UID"},
                    "name": {"type": "string", "description": "新的任务名称"},
                    "prompt": {"type": "string", "description": "新的触发指令"},
                    "interval_seconds": {"type": "integer", "description": "新的固定间隔秒数"},
                    "cron_expr": {"type": "string", "description": "新的标准 5 段 Cron 表达式"},
                    "timezone": {"type": "string", "description": "新的时区名"},
                },
                "required": ["job_uid"],
            },
            modes=self._modes,
            risk_level=ToolRiskLevel.APPROVAL_REQUIRED,
            pack="automation",
            stage="更新定时任务",
            title="更新定时任务",
        )
        async def schedule_update_job(args: dict[str, Any], ctx: AgentContext) -> ToolResult:
            job_uid = str(args.get("job_uid") or "").strip()
            owner = str(ctx.user_id)
            jobs = await self._store.list_jobs(owner_id=owner)
            existing = next((j for j in jobs if j.job_uid == job_uid), None)
            if existing is None:
                return ToolResult(
                    ok=False,
                    error_code="JOB_NOT_FOUND",
                    error_message=f"未找到属于当前用户的定时任务: {job_uid}",
                )
            new_name = str(args.get("name") or existing.name).strip() or existing.name
            if "prompt" in args:
                raw_prompt = args.get("prompt")
                new_prompt = "" if raw_prompt is None else str(raw_prompt).strip()
            else:
                new_prompt = existing.prompt.strip()
            if not new_prompt:
                return ToolResult(
                    ok=False,
                    error_code="INVALID_SCHEDULE",
                    error_message="定时任务指令 prompt 不能为空。",
                )
            new_tz = str(args.get("timezone") or existing.timezone or "UTC").strip() or "UTC"
            if "cron_expr" in args and args["cron_expr"] is not None:
                new_cron = str(args["cron_expr"]).strip() or None
                new_interval: Any = None
            elif "interval_seconds" in args and args["interval_seconds"] is not None:
                new_cron = None
                new_interval = args["interval_seconds"]
            else:
                new_cron = existing.cron_expr
                new_interval = existing.interval_seconds
            try:
                rec, sched_desc = _build_schedule_record(
                    job_uid=existing.job_uid,
                    name=new_name,
                    prompt=new_prompt,
                    mode_name=existing.mode,
                    owner_id=owner,
                    principal=existing.principal,
                    raw_cron=new_cron,
                    raw_interval=new_interval,
                    default_interval=self._default_interval,
                    tz_name=new_tz,
                    enabled=existing.enabled,
                )
            except Exception as exc:
                return ToolResult(
                    ok=False,
                    error_code="INVALID_SCHEDULE",
                    error_message=f"非法定时配置: {exc}",
                )
            saved = await self._store.upsert_job(rec)
            return ToolResult(
                ok=True,
                data=saved.model_dump(by_alias=True, mode="json"),
                text=f"定时任务「{saved.name}」（{saved.job_uid}，{sched_desc}）已更新。",
            )

        @local_tool(
            name="schedule_toggle_job",
            description="开启或暂停当前用户的定时任务（高风险写操作，需经用户审批确认）。",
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
            job_uid = str(args.get("job_uid") or "")
            enabled = _parse_bool_flag(args.get("enabled"))
            if enabled is None:
                return ToolResult(
                    ok=False,
                    error_code="INVALID_ARGUMENT",
                    error_message="enabled 必须为有效的布尔值（true/false）。",
                )
            owner = str(ctx.user_id)
            try:
                updated = await self._store.toggle_job(job_uid, enabled=enabled, owner_id=owner)
            except PermissionError:
                return ToolResult(
                    ok=False,
                    error_code="JOB_ACCESS_DENIED",
                    error_message="无权操作其他用户的定时任务。",
                )
            if updated is None:
                return ToolResult(
                    ok=False, error_code="JOB_NOT_FOUND", error_message=f"定时任务不存在: {job_uid}"
                )

            state_label = "启用" if updated.enabled else "暂停"
            return ToolResult(
                ok=True,
                data=updated.model_dump(by_alias=True, mode="json"),
                text=f"定时任务「{updated.name}」（{updated.job_uid}）已{state_label}。",
            )

        @local_tool(
            name="schedule_delete_job",
            description="删除当前用户的定时任务（高风险写操作，需经用户审批确认；要求存储实现 delete_job）。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "job_uid": {"type": "string", "description": "目标任务 UID"},
                },
                "required": ["job_uid"],
            },
            modes=self._modes,
            risk_level=ToolRiskLevel.APPROVAL_REQUIRED,
            pack="automation",
            stage="删除定时任务",
            title="删除定时任务",
        )
        async def schedule_delete_job(args: dict[str, Any], ctx: AgentContext) -> ToolResult:
            job_uid = str(args.get("job_uid") or "").strip()
            owner = str(ctx.user_id)
            if not isinstance(self._store, DeletableScheduleStore):
                return ToolResult(
                    ok=False,
                    error_code="DELETE_NOT_SUPPORTED",
                    error_message="当前定时任务存储不支持物理删除操作，请改为暂停任务。",
                )
            try:
                deleted = await self._store.delete_job(job_uid, owner_id=owner)
            except PermissionError:
                return ToolResult(
                    ok=False,
                    error_code="JOB_ACCESS_DENIED",
                    error_message="无权删除其他用户的定时任务。",
                )
            if not deleted:
                return ToolResult(
                    ok=False,
                    error_code="JOB_NOT_FOUND",
                    error_message=f"定时任务不存在: {job_uid}",
                )
            return ToolResult(
                ok=True,
                data={"jobUid": job_uid, "deleted": True},
                text=f"定时任务「{job_uid}」已删除。",
            )

        app.register_tool(schedule_list_jobs)
        app.register_tool(schedule_create_job)
        app.register_tool(schedule_update_job)
        app.register_tool(schedule_toggle_job)
        app.register_tool(schedule_delete_job)
