"""M32 P0/P1 安全与正确性集成测试（P0-12 双边策略反转、P0-14 递归脱敏、PDF/IM/Scheduler 修复）。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx
import pytest
from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    CoreError,
    HitlResolution,
    ModeSpec,
    ToolCallRequest,
    TurnInput,
)
from tidaltolabs.agent_core.hooks import GuardAllow, GuardRefuse, RouteHitlPause, ToolPauseHitl
from tidaltolabs.agent_core.state import MAIN_TURN_PROFILE, TurnSpec, TurnState
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter, ModelSpec, ProviderConfig, RouterOptions, SlotBinding
from tidaltolabs.agent_protocol import (
    DonePayload,
    HitlOption,
    HitlRequestPayload,
    SseEventFrame,
    StepEndPayload,
    StepStartPayload,
)
from tidaltolabs.agent_runtime import (
    InMemoryConversationStore,
    InMemoryScheduleStore,
    ScheduledJobRecord,
)
from tidaltolabs.agent_runtime.hitl_store import InMemoryHitlDraftStore

from tidaltolabs.agent_plugins.gateway import DailyTurnQuotaGuard, GatewayQuotaReconciler
from tidaltolabs.agent_plugins.hitl_confirm import (
    HitlCallbacks,
    HitlConfirmConfig,
    HitlPolicyConfig,
    HitlUiDefaults,
    MultiRoundHitlConfirmHook,
)
from tidaltolabs.agent_plugins.im import CardStreamConfig, ProcessCardState, ThrottledCardStreamSink
from tidaltolabs.agent_plugins.pdf import PdfCapability, PdfClientConfig, PdfRenderClient
from tidaltolabs.agent_plugins.report import ReportCapability
from tidaltolabs.agent_plugins.safety import (
    AhoCorasickMatcher,
    SemanticSafetyRechecker,
    TwoStageSafetyGuardHook,
)
from tidaltolabs.agent_plugins.scheduler import (
    SchedulerCapability,
    build_headless_schedule_trigger,
)


def _make_router(handler: Any) -> LlmRouter:
    cfg = LlmKitConfig(
        providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
        models={"p/c": ModelSpec(id="p/c", provider="p", model_name="c", kind="chat", api="openai-completions")},
        slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/c")},
    )
    return LlmRouter(cfg, options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))


async def test_p0_12_safety_fail_open_and_gateway_fail_closed() -> None:
    """验证 P0-12：Safety fail_open 真实放行并标记 fail_open；Gateway fail_closed 存储故障真实抛出阻断。"""
    # 1. Safety fail_open：语义复核异常/超时/溢出均返回 blocked=False, stage="fail_open", guardSource="fail_open"
    matcher = AhoCorasickMatcher(["敏感词"])
    boom_router = _make_router(lambda _r: httpx.Response(500, json={"error": "llm down"}))
    rechecker = SemanticSafetyRechecker(timeout_seconds=0.5, max_batches=1, max_excerpt_chars=500)
    hook_open = TwoStageSafetyGuardHook(matcher, failure_policy="fail_open", rechecker=rechecker)
    mode = ModeSpec(name="default", system_prompt="sys")
    ctx = AgentContext(
        user_id="u1",
        username="alice",
        mode="default",
        principal=None,
        conversation_uid="c1",
        run_id="r1",
        llm=boom_router,
    )

    v_open = await hook_open.evaluate(TurnInput(message="包含敏感词的业务提问"), mode, ctx)
    assert isinstance(v_open, GuardAllow)
    assert v_open.enriched_signals["guardSource"] == "fail_open"
    assert v_open.enriched_signals["safetyStage"] == "fail_open"

    # 批次溢出在 fail_open 下同样放行
    long_msg = ("正常背景 " * 200) + "敏感词" + (" 后续背景 " * 200) + "敏感词" + (" 结尾背景 " * 200)
    r_overflow = await hook_open.check(long_msg, ctx)
    assert r_overflow.blocked is False and r_overflow.stage == "fail_open" and r_overflow.overflow is True

    # 默认 fail_closed 下异常拦截
    hook_closed = TwoStageSafetyGuardHook(matcher, rechecker=rechecker)
    v_closed = await hook_closed.evaluate(TurnInput(message="包含敏感词的业务提问"), mode, ctx)
    assert isinstance(v_closed, GuardRefuse)
    assert v_closed.enriched_signals["safetyStage"] == "fail_closed"

    # 2. Gateway fail_closed：配额存储抛错时不再吞错返回 over=False，必须向上抛出阻断
    class _BrokenQuotaStore:
        async def set_if_absent(self, key: str, value: str, *, ttl_seconds: int) -> bool:
            raise ConnectionError("redis down")

        async def set_value(self, key: str, value: str, *, ttl_seconds: int) -> None:
            raise ConnectionError("redis down")

        async def get_value(self, key: str) -> str | None:
            raise ConnectionError("redis down")

        async def incr_with_ttl(self, key: str, *, ttl_seconds: int) -> int:
            raise ConnectionError("redis down")

        async def charge_once(self, counter_key: str, marker_key: str, *, ttl_seconds: int) -> tuple[int, bool]:
            raise ConnectionError("redis down")

    guard = DailyTurnQuotaGuard(_BrokenQuotaStore(), daily_limit=5, failure_policy="fail_open")
    reconciler = GatewayQuotaReconciler(guard, failure_policy="fail_closed", block_on_over_limit=True)
    state = TurnState(
        spec=TurnSpec(turn_input=TurnInput(message="hi"), mode=mode, profile=MAIN_TURN_PROFILE),
        mode=mode,
        ctx=ctx,
    )
    with pytest.raises(ConnectionError, match="redis down"):
        await reconciler.reconcile(state)

    # guard 自身处于 fail_open 时仍兼容放行
    res_open = await guard.charge("u1", charge_id="c1")
    assert res_open.over is False


async def test_p0_14_all_recursive_sanitization_paths() -> None:
    """验证 P0-14 全部 4 处递归脱敏：before_tool/route/on_before_confirm/report 无 store/pdf 去 markdown。"""
    store = InMemoryHitlDraftStore()

    def _on_before_confirm(_draft: Any, _payload: dict[str, Any], _ctx: AgentContext) -> RouteHitlPause:
        return RouteHitlPause(
            request=HitlRequestPayload(
                request_id="sub_1",
                kind="form",
                prompt="二次确认",
                initial_values={"nested": {"spaceCode": "secret_sc", "safe": 1}, "sql": "SELECT 1"},
                metadata={"toolName": "delegate_excel_export", "datasourceId": 99},
                options=[HitlOption(id="confirm", label="确认")],
            )
        )

    captured_revise_vals: list[dict[str, Any]] = []

    def _on_revise(_d: Any, vals: dict[str, Any], _c_txt: str, _ctx: AgentContext) -> Any:
        captured_revise_vals.append(vals)
        return None

    hook = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_excel_export",),
            task_kind="excel_export",
            draft_store=store,
            request_builder=lambda d, _ctx: HitlRequestPayload(
                request_id=d.draft_id,
                kind="form",
                prompt="确认",
                initial_values=dict(d.public_args),
                options=[HitlOption(id="confirm", label="确认"), HitlOption(id="revise", label="修订")],
            ),
            policy=HitlPolicyConfig(protected_arg_keys={"sql", "space_code", "datasource_id"}),
            callbacks=HitlCallbacks(on_before_confirm=_on_before_confirm, on_revise=_on_revise),
            ui=HitlUiDefaults(expose_tool_name_in_metadata=False),
        )
    )
    mode = ModeSpec(name="default", system_prompt="sys")
    ctx = AgentContext(
        user_id="u1",
        username="alice",
        mode="default",
        principal=None,
        conversation_uid="c1",
        run_id="r1",
        llm=_make_router(lambda _r: httpx.Response(200, json={})),
    )

    # 1. before_tool 递归剥离嵌套 public_args（含 snake/camel 双向）
    pause_v = await hook.before_tool(
        ToolCallRequest(
            call_id="c1",
            name="delegate_excel_export",
            arguments={
                "title": "导出",
                "sql": "SELECT secret FROM t",
                "filters": {"spaceCode": "S1", "nested": [{"datasource_id": 7, "ok": "yes"}]},
            },
        ),
        None,
        mode,
        ctx,
    )
    assert isinstance(pause_v, ToolPauseHitl)
    saved = await store.get(pause_v.request.request_id)
    assert saved is not None
    assert saved.public_args == {"title": "导出", "filters": {"nested": [{"ok": "yes"}]}}
    assert saved.protected_payload == {"sql": "SELECT secret FROM t"}

    # 2. route(revise) 递归剥离嵌套 user_values
    await hook.route(
        TurnInput(
            message="修订",
            hitl_resolution=HitlResolution(
                request_id=pause_v.request.request_id,
                action="revise",
                payload={"title": "新标题", "filters": {"space_code": "HACK", "keep": True}},
            ),
        ),
        mode,
        ctx,
    )
    assert captured_revise_vals == [{"title": "新标题", "filters": {"keep": True}}]

    # 3. on_before_confirm 返回 RouteHitlPause 时强制脱敏并隐藏 toolName
    pause_v2 = await hook.before_tool(
        ToolCallRequest(call_id="c2", name="delegate_excel_export", arguments={"title": "导出2"}),
        None,
        mode,
        ctx,
    )
    assert isinstance(pause_v2, ToolPauseHitl)
    guard_pause = await hook.route(
        TurnInput(
            message="确认",
            hitl_resolution=HitlResolution(request_id=pause_v2.request.request_id, action="confirm", approved=True),
        ),
        mode,
        ctx,
    )
    assert isinstance(guard_pause, RouteHitlPause)
    assert guard_pause.request.initial_values == {"nested": {"safe": 1}}
    assert "toolName" not in guard_pause.request.metadata
    assert "datasourceId" not in guard_pause.request.metadata

    # 4. delegate_deep_report 无 dispatch_payload_store 仍脱敏
    app = AgentRuntimeApp(llm=_make_router(lambda _r: httpx.Response(200, json={})))
    ReportCapability().install(app)
    rpt_spec = app.registry.get("delegate_deep_report")
    assert rpt_spec is not None
    ctx_no_store = AgentContext(
        user_id="u1",
        username="alice",
        mode="default",
        principal=None,
        conversation_uid="c2",
        run_id="r2",
        llm=_make_router(lambda _r: httpx.Response(200, json={})),
    )
    rpt_res = await rpt_spec.handler(
        {"title": "T", "topic": "X", "sql": "SECRET", "meta": {"spaceCode": "SC"}},
        ctx_no_store,
    )
    sum_p = rpt_res.extra_events[0]["data"]["summaryPayload"]
    assert "sql" not in sum_p and "spaceCode" not in sum_p["meta"]

    # 5. delegate_pdf_export 无论有无 store 均剔除原始 markdown 改记 markdownLength
    pdf_client = PdfRenderClient(
        "http://morphdoc.local",
        config=PdfClientConfig(
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(502, json={"code": "MORPHDOC_DOWN", "message": "down"})
                )
            ),
        ),
    )
    PdfCapability(pdf_client=pdf_client).install(app)
    pdf_spec = app.registry.get("delegate_pdf_export")
    assert pdf_spec is not None
    raw_md = "# 绝密正文内容\n包含内部指标"
    pdf_res = await pdf_spec.handler({"title": "密件", "markdown": raw_md}, ctx_no_store)
    assert "markdown" not in pdf_res.data
    assert pdf_res.data["markdownLength"] == len(raw_md)
    pdf_sum = pdf_res.extra_events[0]["data"]["summaryPayload"]
    assert "markdown" not in pdf_sum
    assert pdf_sum["markdownLength"] == len(raw_md)

    # P1: PdfRenderClient.list_themes() 将 MorphdocError 转为 CoreError
    from unittest.mock import AsyncMock, patch

    from tidaltolabs.morphdoc import MorphdocError

    with patch.object(
        pdf_client.morphdoc,
        "list_theme_summaries",
        new=AsyncMock(side_effect=MorphdocError("MORPHDOC_DOWN", "down", status_code=502)),
    ):
        with pytest.raises(CoreError) as exc_info:
            await pdf_client.list_themes()
        assert exc_info.value.error_code == "PDF_DOWN"
        assert exc_info.value.status_code == 502
    await pdf_client.aclose()
    await app.aclose()


async def test_im_worst_status_done_patch_and_scheduler_enhancements() -> None:
    """验证 IM _worst_status_by_goal 与 done 强制 PATCH，及 Scheduler per_run/配额/更新/删除。"""

    class _DummyRenderer:
        def render(self, state: ProcessCardState) -> dict[str, Any]:
            return {"phase": state.phase, "steps": [(s.title, s.status, s.count) for s in state.steps]}

    patched: list[dict[str, Any]] = []

    async def _send(_card: Any) -> str:
        return "card_1"

    async def _patch(_mid: str, card: dict[str, Any]) -> bool:
        patched.append(card)
        return True

    sink = ThrottledCardStreamSink(
        renderer=_DummyRenderer(),
        send_card_fn=_send,
        patch_card_fn=_patch,
        config=CardStreamConfig(initial_delay_seconds=0.0, min_patch_interval_seconds=0.0),
    )
    await sink.on_frame(
        SseEventFrame(
            event="step_start",
            seq=1,
            payload=StepStartPayload(seq=1, step_id="s1", tool_name="q", title="查数"),
        )
    )
    await sink.on_frame(
        SseEventFrame(
            event="step_end",
            seq=2,
            payload=StepEndPayload(seq=2, step_id="s1", status="error", latency_ms=10),
        )
    )
    # 二次同名步骤运行并成功，绝不可抹掉此前 error 告警状态
    await sink.on_frame(
        SseEventFrame(
            event="step_start",
            seq=3,
            payload=StepStartPayload(seq=3, step_id="s2", tool_name="q", title="查数"),
        )
    )
    await sink.on_frame(
        SseEventFrame(event="step_end", seq=4, payload=StepEndPayload(seq=4, step_id="s2", status="ok", latency_ms=10))
    )
    assert sink.steps[0].status == "error" and sink.steps[0].count == 2

    # done 帧已建卡必须主动 force patch 呈现 completed
    patch_cnt_before_done = len(patched)
    await sink.on_frame(SseEventFrame(event="done", seq=5, payload=DonePayload(seq=5, finish_reason="stop")))
    assert len(patched) == patch_cnt_before_done + 1
    assert patched[-1]["phase"] == "completed"

    # Scheduler：支持 deletable store、update、delete、max_jobs_per_user 与 per_run + 流中断失败占位
    class _DeletableStore(InMemoryScheduleStore):
        async def delete_job(self, job_uid: str, *, owner_id: str) -> bool:
            rec = await self.get_job(job_uid)
            if rec is None:
                return False
            if str(rec.owner_id) != str(owner_id):
                raise PermissionError("forbidden")
            self._jobs.pop(job_uid, None)
            return True

    d_store = _DeletableStore()
    app = AgentRuntimeApp(llm=_make_router(lambda _r: httpx.Response(500, json={"error": "boom"})))
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    SchedulerCapability(d_store, max_jobs_per_user=1).install(app)
    ctx = app.create_context(user_id="u1", username="alice")
    create_t = app.registry.get("schedule_create_job")
    update_t = app.registry.get("schedule_update_job")
    delete_t = app.registry.get("schedule_delete_job")
    assert create_t and update_t and delete_t

    r1 = await create_t.handler({"name": "任务1", "prompt": "p1", "interval_seconds": 60}, ctx)
    assert r1.ok is True
    job_uid = str(r1.data["jobUid"])
    r_quota = await create_t.handler({"name": "任务2", "prompt": "p2", "interval_seconds": 60}, ctx)
    assert r_quota.ok is False and r_quota.error_code == "SCHEDULE_QUOTA_EXCEEDED"

    r_upd = await update_t.handler({"job_uid": job_uid, "name": "任务1改", "interval_seconds": 120}, ctx)
    assert r_upd.ok is True and r_upd.data["name"] == "任务1改" and r_upd.data["intervalSeconds"] == 120

    # 验证 per_run 会话隔离策略与流中异常写入失败占位
    convs = InMemoryConversationStore()
    trigger = build_headless_schedule_trigger(app, conversations=convs)
    job = ScheduledJobRecord(
        job_uid=job_uid,
        name="失败测试",
        interval_seconds=60,
        next_run_at=datetime.now(timezone.utc),
        enabled=True,
        mode="default",
        prompt="触发",
        owner_id="u1",
    )
    with pytest.raises(Exception, match="UPSTREAM_HTTP_500"):
        await trigger(job)
    conv_ids = list(convs._conversations.keys())
    assert len(conv_ids) == 1 and conv_ids[0].startswith(f"sched_{job_uid}_")
    msgs = await convs.get_messages(conv_ids[0])
    assert any(
        "定时任务执行异常中断" in str(getattr(m.blocks[0], "text", ""))
        for m in msgs
        if m.role == "assistant" and m.blocks
    )

    r_del = await delete_t.handler({"job_uid": job_uid}, ctx)
    assert r_del.ok is True and r_del.data["deleted"] is True
    assert await d_store.get_job(job_uid) is None
    await app.aclose()
