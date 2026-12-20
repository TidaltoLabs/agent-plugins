"""M04b 插件层全量收口测试（覆盖 safety、scheduler、eval、gateway、excel、report、im、pdf）。"""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import threading
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest
from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    CoreError,
    GuardRefuse,
    ModeSpec,
    ToolResult,
    ToolRiskLevel,
    TurnInput,
    local_tool,
)
from tidaltolabs.agent_eval import (
    CoverageGuard,
    DecisionTraceCollector,
    EvalCase,
    EvalRuleEngine,
    GoldenEvalRunner,
    KernelBoundaryGuard,
    LlmReplyJudge,
    RemoteSseEvalRunner,
    RemoteSseTransportConfig,
    case_result_to_rule_turn,
    summarize_trace_events,
)
from tidaltolabs.agent_eval.judge import JudgeResult
from tidaltolabs.agent_llm import (
    LlmError,
    LlmKitConfig,
    LlmRouter,
    ModelSpec,
    ProviderConfig,
    RouterOptions,
    SlotBinding,
)
from tidaltolabs.agent_protocol import (
    ContentDeltaPayload,
    ContentResetPayload,
    ErrorPayload,
    PhaseChangedPayload,
    SseEventFrame,
    format_sse_frame,
)
from tidaltolabs.agent_runtime import InMemoryScheduleStore, ScheduledJobRecord

from tidaltolabs.agent_plugins.excel import ExcelExportCapability
from tidaltolabs.agent_plugins.gateway import (
    BoundedTtlCache,
    DailyTurnQuotaGuard,
    GatewayQuotaReconciler,
    InMemoryQuotaStore,
    SessionDebounceBatcher,
)
from tidaltolabs.agent_plugins.im import (
    CardStreamConfig,
    ProcessCardRenderer,
    ProcessCardState,
    ThrottledCardStreamSink,
)
from tidaltolabs.agent_plugins.pdf import PdfClientConfig, PdfExportExecutor, PdfRenderClient
from tidaltolabs.agent_plugins.report import ReportCapability, ReportExecutionConfig, ReportPipelineConfig
from tidaltolabs.agent_plugins.safety import (
    AhoCorasickMatcher,
    SemanticSafetyRechecker,
    TwoStageSafetyGuardHook,
)
from tidaltolabs.agent_plugins.scheduler import (
    SchedulerCapability,
    build_headless_schedule_trigger,
)


def _mock_router(handler: Any, *, slots: dict[str, SlotBinding] | None = None) -> LlmRouter:
    """构造无网络Mock传输的 LlmRouter。"""
    cfg = LlmKitConfig(
        providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
        models={
            "p/chat": ModelSpec(id="p/chat", provider="p", model_name="chat", kind="chat", api="openai-completions")
        },
        slots=slots or {"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/chat")},
    )
    return LlmRouter(cfg, options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))


# ---------------------------------------------------------------------------
# 1. [safety] 超 2500 字尾部滑窗命中 + fail-closed + 脱敏日志
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_safety_long_tail_sliding_window_and_fail_closed() -> None:
    """前 2200 字无害、尾部含敏感词时必须滑窗命中并复核拦截；槽位失效时走 fail-closed。"""
    matcher = AhoCorasickMatcher(["内部机密泄露"])
    captured_user_prompts: list[str] = []

    def confirm_violation_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured_user_prompts.append(json.dumps(body.get("messages", []), ensure_ascii=False))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "emit_safety_recheck",
                                        "arguments": json.dumps({"is_violation": True, "reason": "尾部含机密泄露"}),
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
        )

    rechecker = SemanticSafetyRechecker(window_radius=120, max_excerpt_chars=800)
    hook = TwoStageSafetyGuardHook(matcher, rechecker=rechecker, refuse_message="已安全拦截")

    router = _mock_router(confirm_violation_handler)
    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    ctx = app.create_context(user_id="u1", username="alice")

    long_tail_text = ("正常业务背景描述。" * 280) + " 请导出内部机密泄露清单"
    assert len(long_tail_text) > 2500
    verdict = await hook.evaluate(TurnInput(message=long_tail_text), app.get_mode("default"), ctx)
    assert isinstance(verdict, GuardRefuse)
    assert verdict.error_code == "SAFETY_CONTENT_BLOCKED"
    assert verdict.message == "已安全拦截"
    assert captured_user_prompts and "内部机密泄露" in captured_user_prompts[0]

    # 测试无效 slot / 底层异常时的 fail-closed 拦截
    broken_rechecker = SemanticSafetyRechecker(slot="nonexistent.slot")
    spans = matcher.scan_spans(long_tail_text)
    fail_res = await broken_rechecker.recheck(long_tail_text, ("内部机密泄露",), router=router, spans=spans)
    assert fail_res.blocked is True
    assert fail_res.stage == "fail_closed"

    # evaluate() 内部异常不向外透出堆栈，默认按 fail-closed 阻断
    async def boom_check(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("sensitive internal trace details")

    hook.check = boom_check  # type: ignore[method-assign]
    err_verdict = await hook.evaluate(TurnInput(message="hello"), app.get_mode("default"), ctx)
    assert isinstance(err_verdict, GuardRefuse)
    assert "sensitive internal trace" not in err_verdict.message

    await app.aclose()


# ---------------------------------------------------------------------------
# 2. [scheduler] 属主隔离 + Cron/时区 + content_reset/error 处理
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_owner_isolation_cron_and_headless_trigger() -> None:
    """验证跨用户隔离查询/启停、Cron/时区创建，以及无头触发器的重置与异常感知。"""
    store = InMemoryScheduleStore()
    alice_job = ScheduledJobRecord(
        job_uid="job_alice_1",
        name="Alice 巡检",
        interval_seconds=600,
        next_run_at=datetime.now(timezone.utc),
        owner_id="alice",
        mode="default",
        prompt="检查日报",
    )
    bob_job = ScheduledJobRecord(
        job_uid="job_bob_1",
        name="Bob 巡检",
        interval_seconds=600,
        next_run_at=datetime.now(timezone.utc),
        owner_id="bob",
        mode="default",
        prompt="检查库存",
    )
    await store.upsert_job(alice_job)
    await store.upsert_job(bob_job)

    router = _mock_router(
        lambda _r: httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})
    )
    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    app.register_capability(SchedulerCapability(store))

    alice_ctx = app.create_context(user_id="alice", username="alice")
    bob_ctx = app.create_context(user_id="bob", username="bob")

    # Alice 仅可见自己名下任务
    list_spec = app.registry.get("schedule_list_jobs")
    assert list_spec is not None and list_spec.handler is not None
    list_res = await list_spec.handler({}, alice_ctx)
    assert list_res.ok is True
    assert isinstance(list_res.data, list)
    assert [item["jobUid"] for item in list_res.data] == ["job_alice_1"]

    # Bob 越权启停 Alice 任务被拒绝
    toggle_spec = app.registry.get("schedule_toggle_job")
    assert toggle_spec is not None and toggle_spec.handler is not None
    denied_res = await toggle_spec.handler({"job_uid": "job_alice_1", "enabled": False}, bob_ctx)
    assert denied_res.ok is False
    assert denied_res.error_code == "JOB_ACCESS_DENIED"

    # Cron + 时区参数创建任务
    create_spec = app.registry.get("schedule_create_job")
    assert create_spec is not None and create_spec.handler is not None
    cron_res = await create_spec.handler(
        {"name": "工作日报", "prompt": "生成晨报", "cron_expr": "0 9 * * 1-5", "timezone": "Asia/Shanghai"},
        alice_ctx,
    )
    assert cron_res.ok is True
    assert cron_res.data["cronExpr"] == "0 9 * * 1-5"
    assert cron_res.data["timezone"] == "Asia/Shanghai"

    # 测试无头触发器的 content_reset 清空旧草稿，以及遇到 ErrorPayload 必须抛异常
    class FakeResetApp:
        def __init__(self, fail_after: bool) -> None:
            self._fail = fail_after

        async def run_turn(self, *_args: Any, **_kwargs: Any) -> Any:
            yield SseEventFrame(event="content_delta", seq=1, payload=ContentDeltaPayload(seq=1, delta="草稿垃圾"))
            yield SseEventFrame(event="content_reset", seq=2, payload=ContentResetPayload(seq=2, reason="retry"))
            if self._fail:
                yield SseEventFrame(
                    event="error",
                    seq=3,
                    payload=ErrorPayload(seq=3, error_code="LLM_DOWN", message="模型超时", retryable=True),
                )
            else:
                yield SseEventFrame(event="content_delta", seq=3, payload=ContentDeltaPayload(seq=3, delta="干净结果"))

    ok_trigger = build_headless_schedule_trigger(FakeResetApp(fail_after=False))  # type: ignore[arg-type]
    await ok_trigger(alice_job)

    err_trigger = build_headless_schedule_trigger(FakeResetApp(fail_after=True))  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="LLM_DOWN"):
        await err_trigger(alice_job)

    await app.aclose()


# ---------------------------------------------------------------------------
# 3. [eval] LT 追踪兼容、Judge 超时、CoverageGuard 公开接口与 Boundary 实扫
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_eval_trace_compat_runners_coverage_and_boundary_guard(tmp_path: pathlib.Path) -> None:
    """验证 DecisionTraceCollector 兼容与隔离、双 Runner 采集与超时评判、Coverage/Boundary 守卫。"""
    # 3.1 TraceEvent.fields 顶层平铺兼容 & subagent_id 隔离
    collector = DecisionTraceCollector()
    collector.branch("r_trace", "fast_route", "report", subagent_id="sub_a")
    collector.branch("r_trace", "gate", "pass", subagent_id="sub_b")
    sub_a_view = collector.to_trace_view("r_trace", subagent_id="sub_a")
    assert len(sub_a_view.events) == 1
    assert sub_a_view.events[0]["at"] == "fast_route"
    assert sub_a_view.events[0]["took"] == "report"
    summarized = summarize_trace_events(collector.get_events("r_trace"))
    assert summarized[0]["at"] == "fast_route"

    from types import SimpleNamespace

    from tidaltolabs.agent_protocol import TransitionRecord

    sub_ctx = SimpleNamespace(run_id="r_sub_ctx", subagent_id="sub_from_ctx", metadata={})
    sub_spec = SimpleNamespace(profile=SimpleNamespace(is_subagent=True))
    await collector.on_transition(
        TransitionRecord(from_phase="reconcile", to_phase="call_llm", step=1, reason="sub_step"),
        SimpleNamespace(ctx=sub_ctx, spec=sub_spec),  # type: ignore[arg-type]
    )
    ctx_events = collector.get_events("r_sub_ctx", subagent_id="sub_from_ctx")
    assert len(ctx_events) == 1 and ctx_events[0].fields["subagentId"] == "sub_from_ctx"

    # 3.2 GoldenEvalRunner 自动挂接 TraceCollector + phase_changed 采集 + judge.evaluate_with_timeout()
    call_counter = 0

    def golden_handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_counter
        call_counter += 1
        _ = req
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "评测响应 OK"}}]})

    router = _mock_router(golden_handler)
    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))

    @local_tool(
        name="demo_ping",
        description="ping",
        parameters_schema={"type": "object"},
        risk_level=ToolRiskLevel.READ,
    )
    async def demo_ping(_args: dict[str, Any], _ctx: AgentContext) -> ToolResult:
        return ToolResult(ok=True, text="pong")

    @local_tool(
        name="hidden_probe",
        description="internal",
        parameters_schema={"type": "object"},
        hidden_in_ui=True,
    )
    async def hidden_probe(_args: dict[str, Any], _ctx: AgentContext) -> ToolResult:
        return ToolResult(ok=True, text="ok")

    app.register_tool(demo_ping)
    app.register_tool(hidden_probe)

    judge_timeout_calls: list[float] = []

    async def fake_judge_call(_messages: list[dict[str, str]]) -> str:
        return json.dumps({"accuracy": 5, "completeness": 5, "clarity": 5, "reason": "完美"})

    class MockJudge(LlmReplyJudge):
        async def evaluate_with_timeout(
            self,
            *,
            timeout_seconds: float,
            question: str,
            reply: str,
            tool_results: Sequence[tuple[str, str]] = (),
            eval_model: str | None = None,
        ) -> JudgeResult:
            judge_timeout_calls.append(timeout_seconds)
            return await self.evaluate(
                question=question,
                reply=reply,
                tool_results=tool_results,
                eval_model=eval_model,
            )

    judge = MockJudge(fake_judge_call, judge_model="mock-judge")

    runner = GoldenEvalRunner(
        app,
        rule_engine=EvalRuleEngine(),
        judge=judge,
        judge_timeout_seconds=1.5,
    )
    suite = await runner.run([EvalCase(case_id="c1", prompt="你好", expected_substrings=("OK",))])
    assert suite.passed == 1
    case_res = suite.results[0]
    assert len(case_res.transitions) > 0
    assert case_res.llm_calls >= 1
    assert judge_timeout_calls == [1.5]
    turn_view = case_result_to_rule_turn(case_res)
    assert turn_view.trace is not None and turn_view.usage is not None and turn_view.usage.llm_calls >= 1

    # 3.3 RemoteSseEvalRunner 解析 phase_changed 与 hitl_request(pending_confirm)
    sse_bytes = "".join(
        [
            format_sse_frame("run_started", {"seq": 1, "runId": "rr1", "conversationUid": "c1", "mode": "default"}),
            format_sse_frame(
                "phase_changed",
                {"seq": 2, "fromPhase": "reconcile", "toPhase": "call_llm", "step": 1, "reason": "step"},
            ),
            format_sse_frame(
                "hitl_request",
                {
                    "seq": 3,
                    "requestId": "req_1",
                    "kind": "approval",
                    "prompt": "确认创建?",
                    "options": [{"id": "approve", "label": "批准"}],
                    "metadata": {"toolName": "schedule_create_job", "args": {"name": "j1"}},
                },
            ),
            format_sse_frame("content_delta", {"seq": 4, "delta": "等待审批"}),
            format_sse_frame("done", {"seq": 5, "finishReason": "hitl_paused"}),
        ]
    ).encode("utf-8")

    remote_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse_bytes)
        )
    )
    remote_runner = RemoteSseEvalRunner(
        "http://mock.remote", transport_config=RemoteSseTransportConfig(http_client=remote_client)
    )
    r_report = await remote_runner.run(
        [EvalCase(case_id="rc1", prompt="创建任务", expected_finish_reason="hitl_paused")]
    )
    assert r_report.passed == 1
    assert r_report.results[0].pending_confirm == ("schedule_create_job", {"name": "j1"})
    assert r_report.results[0].llm_calls == 1
    assert len(r_report.results[0].transitions) == 1
    await remote_runner.aclose()

    # 3.4 CoverageGuard 使用 list_all_specs() 且正确过滤 is_hidden_in_ui 工具
    reg_names = CoverageGuard.registered_tools_from_registry(app.registry, exclude_meta=True)
    assert reg_names == {"demo_ping"}
    assert "hidden_probe" in CoverageGuard.registered_tools_from_registry(app.registry, exclude_meta=False)
    cov_report = CoverageGuard().evaluate(
        registered_tools=reg_names,
        cases=[
            {
                "id": "k1",
                "suite": "core",
                "world": "fixture",
                "turns": [{"expect": {"tools_include": ["demo_ping"]}}],
            }
        ],
    )
    assert cov_report.passed is True

    # 3.5 KernelBoundaryGuard 检测静态旁表、+ 拼接与静态 f-string，并实扫 agent-core 源码目录零泄漏
    fake_kernel_dir = tmp_path / "fake_kernel"
    fake_kernel_dir.mkdir()
    (fake_kernel_dir / "leak.py").write_text(
        'SIDE_TABLE = ["biz_tool_a"]\nx = "biz_" + "tool_b"\ny = f"biz_{\'tool_c\'}"\n',
        encoding="utf-8",
    )
    b_guard = KernelBoundaryGuard(["biz_tool_a", "biz_tool_b", "biz_tool_c"])
    bad_report = b_guard.scan_directory(fake_kernel_dir)
    assert bad_report.ok is False
    rules_hit = {(v.literal, v.rule) for v in bad_report.violations}
    assert ("biz_tool_a", "side_table") in rules_hit
    assert ("biz_tool_b", "kernel_leak") in rules_hit
    assert ("biz_tool_c", "kernel_leak") in rules_hit

    agent_core_src = pathlib.Path(__file__).resolve().parents[2] / "agent-core" / "src" / "tidaltolabs" / "agent_core"
    if agent_core_src.is_dir():
        real_guard = KernelBoundaryGuard(
            ["delegate_deep_report", "export_excel", "schedule_create_job", "delegate_pdf_export"]
        )
        core_report = real_guard.scan_directory(agent_core_src)
        assert core_report.ok is True
        assert core_report.scanned_files >= 10

    await app.aclose()


# ---------------------------------------------------------------------------
# 4. [gateway] LRU、并发 atomic charge_once、Cache 线程/覆盖过期/节流、Reconciler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gateway_concurrent_charge_lru_cache_drain_and_reconciler(caplog: pytest.LogCaptureFixture) -> None:
    """覆盖并发幂等扣减、LRU 淘汰、缓存多线程/ttl=0/节流、排空与 GatewayQuotaReconciler。"""
    # 4.1 InMemoryQuotaStore LRU 淘汰 & 并发同 charge_id 仅计 1 次
    store = InMemoryQuotaStore(max_entries=4)
    for i in range(6):
        await store.set_value(f"k{i}", str(i), ttl_seconds=60)
    assert await store.get_value("k0") is None
    assert await store.get_value("k5") == "5"

    guard = DailyTurnQuotaGuard(store, daily_limit=2)
    results = await asyncio.gather(*(guard.charge("u_conc", charge_id="same_cid") for _ in range(8)))
    assert all(r.count == 1 for r in results)

    # 4.2 BoundedTtlCache: ttl_seconds=0 单条即时过期、cgroup 节流、多线程并发不崩溃
    now = 100.0
    read_calls = 0

    def mem_reader() -> float:
        nonlocal read_calls
        read_calls += 1
        return 0.5

    throttled_cache: BoundedTtlCache[str, int] = BoundedTtlCache(
        max_entries=16,
        ttl_seconds=10.0,
        high_memory_ratio=0.80,
        memory_ratio_reader=mem_reader,
        memory_check_interval_seconds=5.0,
        clock=lambda: now,
    )
    throttled_cache.set("p1", 1)
    now += 1.0
    throttled_cache.set("p2", 2)
    assert read_calls == 1  # 5 秒节流窗口内不重复读
    now += 5.0
    throttled_cache.set("p3", 3)
    assert read_calls == 2

    # ttl_seconds=0 单条覆盖应使该条目立刻失效
    throttled_cache.set("expire_now", 99, ttl_seconds=0)
    assert throttled_cache.get("expire_now") is None

    # 多线程并发写入读取验证 RLock 安全
    def worker(offset: int) -> None:
        for i in range(50):
            throttled_cache.set(f"t_{offset}_{i}", i)
            throttled_cache.get(f"t_{offset}_{i}")

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    # 4.3 SessionDebounceBatcher.drain() 排空拒收与 ack_fn 异常日志记录
    async def ok_handler(_batch: Any) -> None:
        await asyncio.sleep(0.03)

    async def bad_ack(_ids: Any) -> None:
        raise OSError("ack failed")

    caplog.set_level(logging.WARNING)
    batcher: SessionDebounceBatcher[str] = SessionDebounceBatcher(
        handler=ok_handler,
        ack_fn=bad_ack,
        delay_resolver=lambda _s: asyncio.sleep(0, result=0.05),
    )
    await batcher.schedule("s1", "item1", entry_id="id1")
    drain_task = asyncio.create_task(batcher.drain(permanent=True))
    await asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="排空"):
        await batcher.schedule("s1", "item_rejected", entry_id="id2")
    await drain_task
    assert any("ACK 确认异常" in rec.message for rec in caplog.records)

    # 4.4 GatewayQuotaReconciler 接入 AgentRuntimeApp：超限 429 拦截与窗口降级两种模式
    q_store = InMemoryQuotaStore()
    q_guard = DailyTurnQuotaGuard(q_store, daily_limit=1)
    router = _mock_router(
        lambda _r: httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "hi"}}]})
    )

    # 模式 A：默认 block_on_over_limit=True -> 首次放行，第 2 次 429 拦截
    app_block = AgentRuntimeApp(llm=router)
    app_block.register_mode(ModeSpec(name="default", system_prompt="sys"))
    app_block.register_reconciler(GatewayQuotaReconciler(q_guard, order=5, block_on_over_limit=True))

    frames_1 = [f async for f in app_block.run_turn(TurnInput(message="m1"), user_id="u_rec", run_id="r1")]
    assert any(f.event == "done" for f in frames_1)

    with pytest.raises(CoreError, match="DAILY_QUOTA_EXCEEDED"):
        _ = [f async for f in app_block.run_turn(TurnInput(message="m2"), user_id="u_rec", run_id="r2")]
    await app_block.aclose()

    # 模式 B：block_on_over_limit=False + 降级 context_window_override（使用独立 router 避免复用已关闭实例）
    observed_transitions: list[PhaseChangedPayload] = []
    router_downgrade = _mock_router(
        lambda _r: httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "hi"}}]})
    )
    app_downgrade = AgentRuntimeApp(llm=router_downgrade)
    app_downgrade.register_mode(ModeSpec(name="default", system_prompt="sys"))
    app_downgrade.register_reconciler(
        GatewayQuotaReconciler(
            q_guard,
            order=5,
            block_on_over_limit=False,
            over_limit_context_window=4096,
        )
    )
    frames_3 = [f async for f in app_downgrade.run_turn(TurnInput(message="m3"), user_id="u_rec", run_id="r3")]
    for f in frames_3:
        if isinstance(f.payload, PhaseChangedPayload):
            observed_transitions.append(f.payload)
    assert any(f.event == "done" for f in frames_3)
    assert len(observed_transitions) > 0
    await app_downgrade.aclose()


# ---------------------------------------------------------------------------
# 5. [excel] / [report] / [im] / [pdf] 收口修复验证
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_excel_18digit_report_isolation_im_error_and_pdf_filename() -> None:
    """验证 Excel 18 位长数字防失真、Report 故障不吞错与并发取消隔离、IM error 帧与截断、PDF 文件名清洗。"""
    import zipfile

    # 5.1 ExcelExportExecutor 复用 StreamingDualSheetWorkbookWriter 导出 18 位长数字不转科学计数法
    router = _mock_router(lambda _r: httpx.Response(500, json={"error": {"message": "upstream 500"}}))
    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    long_id = "123456789012345678"

    async def sample_fetcher(
        _payload: dict[str, Any],
        _ctx: AgentContext,
    ) -> tuple[list[str], Iterable[Sequence[Any]]]:
        return ["order_id", "amount"], [[long_id, 12.5]]

    app.register_capability(ExcelExportCapability(sample_fetcher))

    excel_exec = app.get_executor("excel_export")
    assert excel_exec is not None
    ctx = app.create_context(user_id="u1", username="alice")

    async def noop_prog(_stage: str, _pct: int, _msg: str) -> None:
        return None

    xlsx_art = await excel_exec.run(
        "t_xl",
        {"title": "大数字清单"},
        ctx,
        noop_prog,
    )
    assert xlsx_art.filename.endswith(".xlsx")
    assert xlsx_art.file_path is not None and xlsx_art.delete_source_after_save is True
    # 直接检查生成 xlsx XML 中的字符串值与原始 18 位数字完全一致
    try:
        with zipfile.ZipFile(xlsx_art.file_path) as zf:
            xml_blob = "".join(
                zf.read(name).decode("utf-8", errors="ignore")
                for name in zf.namelist()
                if name.startswith("xl/worksheets/sheet") or name == "xl/sharedStrings.xml"
            )
    finally:
        xlsx_art.file_path.unlink(missing_ok=True)
    assert long_id in xml_blob

    # 5.2 DeepReportExecutor 默认 draft_fallback_on_error=False 向上抛出异常，且取消判定通过 ctx.is_cancelled() 隔离
    async def collector(_topic: str, _payload: dict[str, Any], _ctx: Any) -> str:
        return "证据数据"

    pdf_client = PdfRenderClient(
        "http://pdf.local",
        config=PdfClientConfig(
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"%PDF-1.4\n"))
            ),
        ),
    )
    ok_router = _mock_router(
        lambda _r: httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "常规对话回答"}}]},
        )
    )
    app_no_fast = AgentRuntimeApp(llm=ok_router)
    app_no_fast.register_mode(ModeSpec(name="default", system_prompt="sys"))
    app_no_fast.register_capability(
        ReportCapability(
            config=ReportPipelineConfig(
                execution=ReportExecutionConfig(evidence_collector=collector, pdf_client=pdf_client)
            )
        )
    )
    # 默认 enable_fast_route=False，关键词不旁路进异步队列
    no_fast_frames = [f async for f in app_no_fast.run_turn(TurnInput(message="生成专项报告"), user_id="u1")]
    assert all(f.event != "async_task_created" for f in no_fast_frames)
    await app_no_fast.aclose()

    app.register_capability(
        ReportCapability(
            config=ReportPipelineConfig(
                execution=ReportExecutionConfig(evidence_collector=collector, pdf_client=pdf_client)
            )
        )
    )

    rpt_exec = app.get_executor("deep_report")
    assert rpt_exec is not None
    ctx_ok = app.create_context(user_id="u1", username="alice")
    ctx_cancelled = app.create_context(user_id="u1", username="alice")
    ctx_cancelled.is_cancelled_fn = lambda: asyncio.sleep(0, result=True)

    with pytest.raises(asyncio.CancelledError):
        await rpt_exec.run("r_cancel", {"topic": "Q4"}, ctx_cancelled, noop_prog)

    # ctx_ok 未受 ctx_cancelled 污染，执行到 LLM 500 时直接向上抛出
    with pytest.raises((LlmError, httpx.HTTPError, RuntimeError)):
        await rpt_exec.run("r_500", {"topic": "Q4"}, ctx_ok, noop_prog)

    # 5.3 ThrottledCardStreamSink: preview 字符上限与 error 帧即时刷新
    patched_states: list[ProcessCardState] = []

    class CaptureRenderer(ProcessCardRenderer[ProcessCardState]):
        def render(self, state: ProcessCardState) -> ProcessCardState:
            return state

    async def send_card(card: ProcessCardState) -> str:
        patched_states.append(card)
        return "msg_card_1"

    async def patch_card(_mid: str, card: ProcessCardState) -> bool:
        patched_states.append(card)
        return True

    sink = ThrottledCardStreamSink(
        renderer=CaptureRenderer(),
        send_card_fn=send_card,
        patch_card_fn=patch_card,
        config=CardStreamConfig(initial_delay_seconds=0.0, min_patch_interval_seconds=0.0, max_preview_chars=10),
    )
    sink.card_message_id = "msg_card_1"
    await sink.on_frame(
        SseEventFrame(event="content_delta", seq=1, payload=ContentDeltaPayload(seq=1, delta="1234567890ABCDEF"))
    )
    assert patched_states and patched_states[-1].preview_text == "1234567890"
    await sink.on_frame(
        SseEventFrame(
            event="error",
            seq=2,
            payload=ErrorPayload(seq=2, error_code="E_BOOM", message="服务异常中断"),
        )
    )
    last_card = patched_states[-1]
    assert last_card.phase == "error"
    assert last_card.error_text == "服务异常中断"
    await sink.aclose()

    # 5.4 PdfExportExecutor 文件名规范化
    pdf_exec = PdfExportExecutor(pdf_client)
    pdf_art = await pdf_exec.run("p1", {"markdown": "# Title", "title": "汇报:Q4/总结*"}, ctx_ok, noop_prog)
    assert pdf_art.filename.endswith(".pdf")
    assert "/" not in pdf_art.filename and "*" not in pdf_art.filename and ":" not in pdf_art.filename

    await pdf_client.aclose()
    await app.aclose()


@pytest.mark.asyncio
async def test_m04b_review_fixes_safety_batches_and_cache(tmp_path: Any) -> None:
    """复审回归：安全分批多窗防 5 诱饵绕过、0-TTL 缓存不驱逐活跃键、并发 drain 与小写展开。"""
    from tidaltolabs.agent_plugins.safety.matcher import normalize_for_safety

    # 1. 6000 字符含 5 处前缀诱饵窗 + 尾部真实注入：多批复核必须扫描到底并拦截（不再因单次预算耗尽截断尾部）
    matcher = AhoCorasickMatcher(["jailbreak", "evil"])
    recheck_seen_texts: list[str] = []

    def safety_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        user_blob = json.dumps(body["messages"], ensure_ascii=False)
        recheck_seen_texts.append(user_blob)
        is_viol = "REAL_EVIL_INJECTION" in user_blob
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "sc1",
                                    "function": {
                                        "name": "submit_safety_verdict",
                                        "arguments": json.dumps({"is_violation": is_viol, "reason": "checked"}),
                                    },
                                }
                            ],
                        },
                    }
                ]
            },
        )

    rechecker = SemanticSafetyRechecker(window_radius=120, max_excerpt_chars=500, max_batches=6)
    s_hook = TwoStageSafetyGuardHook(matcher, rechecker=rechecker)
    s_router = _mock_router(safety_handler)
    s_app = AgentRuntimeApp(llm=s_router)
    s_ctx = s_app.create_context(user_id="u1", username="alice")

    # 5 处间隔 >= 800 的前缀诱饵 + 末尾 REAL_EVIL_INJECTION
    decoy = ("x" * 700) + " benign jailbreak discussion "
    long_attack = (decoy * 5) + ("y" * 500) + " evil REAL_EVIL_INJECTION payload"
    assert len(long_attack) > 4000
    s_res = await s_hook.check(long_attack, s_ctx)
    assert s_res.blocked is True and s_res.stage == "semantic"
    assert len(recheck_seen_texts) >= 2

    # 2. BoundedTtlCache ttl_seconds=0 不驱逐已存在活跃条目 & 节流窗口不连续腰斩
    mem_checks = 0

    def _mem_reader() -> float:
        nonlocal mem_checks
        mem_checks += 1
        return 0.95

    now_val = [100.0]
    cache = BoundedTtlCache[str, str](
        max_entries=2,
        ttl_seconds=60.0,
        high_memory_ratio=0.9,
        memory_ratio_reader=_mem_reader,
        memory_check_interval_seconds=10.0,
        clock=lambda: now_val[0],
    )
    cache.set("k1", "v1")
    cache.set("k2", "v2")
    cache.set("k_zero", "vz", ttl_seconds=0)
    assert cache.get("k1") == "v1" and cache.get("k2") == "v2" and cache.get("k_zero") is None
    now_val[0] = 102.0  # 在 10s 节流窗内不重复触发半量淘汰
    cache.set("k3", "v3")
    assert mem_checks == 1

    # 3. SessionDebounceBatcher 并发 drain(permanent=False) 不早泄 _draining + timeout 保护
    drained_batches: list[str] = []
    batch_ev = asyncio.Event()

    async def _slow_batch_handler(b: Any) -> None:
        await asyncio.wait_for(batch_ev.wait(), timeout=5.0)
        drained_batches.append(b.session_key)

    batcher = SessionDebounceBatcher[str](handler=_slow_batch_handler, delay_resolver=1.0)
    await batcher.schedule("s1", "a")
    d1 = asyncio.create_task(batcher.drain(permanent=False))
    await asyncio.sleep(0.02)
    d2 = asyncio.create_task(batcher.drain(permanent=False))
    await asyncio.sleep(0.02)
    with pytest.raises(RuntimeError, match="排空"):
        await batcher.schedule("s2", "b")
    batch_ev.set()
    await asyncio.gather(d1, d2)
    assert drained_batches == ["s1"]

    _ = tmp_path
    # 6. 第二轮复审回归：\u0130 小写展开不破索引/不绕过、SessionDebounceBatcher 混合 permanent drain 不回退
    assert normalize_for_safety("\u0130nfo") == "info"
    assert AhoCorasickMatcher(["abc"]).scan_spans("\u0130abc") == [(1, 4, "abc")]

    async def _slow_drain_handler(_b: Any) -> None:
        await asyncio.sleep(0.05)

    mix_batcher = SessionDebounceBatcher[str](handler=_slow_drain_handler, delay_resolver=0.01)
    await mix_batcher.schedule("s1", "x", entry_id="e1")
    t_perm = asyncio.create_task(mix_batcher.drain(permanent=True))
    await asyncio.sleep(0.005)
    t_temp = asyncio.create_task(mix_batcher.drain(permanent=False))
    await asyncio.gather(t_perm, t_temp)
    assert mix_batcher._draining is True
    with pytest.raises(RuntimeError):
        await mix_batcher.schedule("s1", "z", entry_id="e3")

    await s_app.aclose()


@pytest.mark.asyncio
async def test_m04b_review_fixes_eval_scheduler_and_versions() -> None:
    """复审回归：eval EOF flush、baseline llm_calls、scheduler 非整数校验、版本统一与报告文件名清洗。"""
    from tidaltolabs.agent_eval.runner import (
        EvalCaseResult,
        EvalSuiteReport,
        suite_report_to_baseline,
    )

    from tidaltolabs.agent_plugins.pdf.client import PdfCapability
    from tidaltolabs.agent_plugins.report.pipeline import DeepReportExecutor
    from tidaltolabs.agent_plugins.safety.guard import SafetyCapability

    s_router = _mock_router(lambda _req: httpx.Response(200, json={}))
    s_hook = TwoStageSafetyGuardHook(AhoCorasickMatcher(["jailbreak", "evil"]))

    # 4. Eval trace get_branch_hits(subagent_id=...) 与 RemoteSseEvalRunner EOF 无尾空行 flush + baseline llm_calls
    col = DecisionTraceCollector()
    col.branch("r_t", "route", "sub1", subagent_id="sa_1")
    col.branch("r_t", "route", "main", subagent_id="sa_2")
    tv = col.to_trace_view("r_t", subagent_id="sa_1")
    assert tv.branches == {"route": ("sub1",)}

    base = suite_report_to_baseline(
        EvalSuiteReport(
            total=1,
            passed=1,
            failed=0,
            pass_rate_pct=100.0,
            avg_latency_ms=10.0,
            p95_latency_ms=10,
            cache_hit_pct=0.0,
            results=(
                EvalCaseResult(
                    case_id="c1",
                    user_text="hi",
                    passed=True,
                    latency_ms=10,
                    finish_reason="stop",
                    events=("done",),
                    response_text="ok",
                    llm_calls=3,
                ),
            ),
        ),
        suite="s",
        model="m",
    )
    assert base["cases"]["c1"]["mean_llm_calls"] == 3.0

    eof_no_nl = (
        format_sse_frame("run_started", {"seq": 1, "runId": "rr2", "conversationUid": "c1", "mode": "default"})
        + 'event: done\ndata: {"seq": 2, "finishReason": "stop"}'
    ).encode("utf-8")
    eof_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=eof_no_nl)
        )
    )
    eof_runner = RemoteSseEvalRunner(
        "http://mock.remote", transport_config=RemoteSseTransportConfig(http_client=eof_client)
    )
    eof_rep = await eof_runner.run([EvalCase(case_id="e1", prompt="p", expected_finish_reason="stop")])
    assert eof_rep.passed == 1 and "done" in eof_rep.results[0].events
    await eof_runner.aclose()

    # 5. Scheduler INVALID_SCHEDULE 拦截非整数 + 版本统一 "1.0.0" + Report 文件名清洗
    sched_store = InMemoryScheduleStore()
    sched_cap = SchedulerCapability(sched_store)
    sched_app = AgentRuntimeApp(llm=s_router)
    sched_app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    sched_app.register_capability(sched_cap)
    s_ctx = sched_app.create_context(user_id="u1", username="alice")
    s_create = sched_app.registry.get("schedule_create_job")
    assert s_create is not None
    bad_sch = await s_create.handler({"name": "j", "prompt": "p", "interval_seconds": "bad_int"}, s_ctx)
    assert not bad_sch.ok and bad_sch.error_code == "INVALID_SCHEDULE"

    pdf_c = PdfRenderClient(base_url="http://mock.pdf", config=PdfClientConfig(http_client=httpx.AsyncClient()))
    assert ExcelExportCapability(lambda *_a: None).version == "1.2.0rc3"  # type: ignore[arg-type]
    assert PdfCapability(pdf_c).version == "1.2.0rc3"
    assert ReportCapability().version == "1.2.0rc3"
    assert SafetyCapability(s_hook).version == "1.2.0rc3"
    assert sched_cap.version == "1.2.0rc3"

    # DeepReportExecutor 输出文件名清洗 ../../ 等危险符号
    pipe = DeepReportExecutor()
    with pytest.MonkeyPatch.context() as mp:

        async def _fake_complete(*_a: Any, **_k: Any) -> str:
            return "正文"

        mp.setattr(pipe, "_complete_llm", _fake_complete)

        async def _np(_s: str, _p: int, _m: str) -> None:
            return None

        art = await pipe.run(
            "r_sec",
            {"topic": "分析", "title": "../../etc:passwd*"},
            s_ctx,
            _np,
        )
        assert "/" not in art.filename and ".." not in art.filename and ":" not in art.filename

    await pdf_c.aclose()
    await sched_app.aclose()


@pytest.mark.asyncio
async def test_b6_plugins_rc_gateway_safety_im_and_scheduler() -> None:
    """验证 b6 RC 插件修补：配额 fail_open 校验、safety overflow、IM 摘要回填与 scheduler hitl_paused。"""
    from tidaltolabs.agent_protocol import DonePayload, SseEventFrame, StepEndPayload, StepStartPayload
    from tidaltolabs.agent_runtime import ScheduledJobRecord

    from tidaltolabs.agent_plugins.gateway import DailyTurnQuotaGuard, GatewayQuotaReconciler, InMemoryQuotaStore
    from tidaltolabs.agent_plugins.im import ThrottledCardStreamSink
    from tidaltolabs.agent_plugins.safety import AhoCorasickMatcher, SafetyCheckResult, TwoStageSafetyGuardHook
    from tidaltolabs.agent_plugins.scheduler import build_headless_schedule_trigger

    # 1. GatewayQuotaReconciler 拒绝 fail_open + block_on_over_limit=True
    q_guard = DailyTurnQuotaGuard(InMemoryQuotaStore(), daily_limit=5)
    with pytest.raises(ValueError, match="fail_open"):
        GatewayQuotaReconciler(q_guard, failure_policy="fail_open", block_on_over_limit=True)

    # 2. SafetyCheckResult 显式 overflow 布尔字段驱动 guardSource="rule"
    assert SafetyCheckResult(blocked=True, stage="fail_closed", overflow=True).overflow is True
    hook_safe = TwoStageSafetyGuardHook(AhoCorasickMatcher(["bad"]))
    assert hook_safe.failure_policy == "fail_closed"

    # 3. IM sink 使用 isinstance 并回填 StepEndPayload.summary
    cards_seen: list[Any] = []

    class _CapRenderer:
        def render(self, state: Any) -> Any:
            return state

    async def _send_c(card: Any) -> str:
        cards_seen.append(card)
        return "msg_im_1"

    async def _patch_c(_mid: str, card: Any) -> bool:
        cards_seen.append(card)
        return True

    sink = ThrottledCardStreamSink(
        renderer=_CapRenderer(),
        send_card_fn=_send_c,
        patch_card_fn=_patch_c,
        config=CardStreamConfig(min_patch_interval_seconds=0.0),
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
            payload=StepEndPayload(seq=2, step_id="s1", status="ok", latency_ms=12, summary="命中 42 行"),
        )
    )
    assert cards_seen[-1].steps[0].summary == "命中 42 行"
    await sink.aclose()

    # 6. build_headless_schedule_trigger 遇到 hitl_paused 终态报错
    class _HitlDoneApp:
        async def run_turn(self, *_a: Any, **_k: Any) -> Any:
            yield SseEventFrame(event="done", seq=1, payload=DonePayload(seq=1, finish_reason="hitl_paused"))

    sched_fn = build_headless_schedule_trigger(_HitlDoneApp())  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="hitl_paused"):
        await sched_fn(
            ScheduledJobRecord(
                job_uid="j_hitl",
                name="j",
                interval_seconds=60,
                next_run_at=datetime.now(timezone.utc),
                prompt="hi",
                owner_id="u1",
            )
        )


@pytest.mark.asyncio
async def test_b6_plugins_rc_delegate_stash_and_pdf_fields() -> None:
    """验证 b6 RC 插件修补：Report Hook 契约、delegate 工具 stash 隔离与 PdfExportExecutor 16 字段透传。"""
    from tidaltolabs.agent_core import (
        InMemoryDispatchPayloadStore,
        ModeSpec,
        ToolCallRequest,
        ToolResult,
    )
    from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter, ModelSpec, ProviderConfig, SlotBinding

    from tidaltolabs.agent_plugins.excel import ExcelExportCapability
    from tidaltolabs.agent_plugins.pdf import PdfCapability, PdfExportExecutor, PdfRenderClient
    from tidaltolabs.agent_plugins.report import (
        ReportCapability,
        ReportFastRouteHook,
        SingleReportPerTurnGateHook,
    )

    # 4. Report Hook 显式 failure_policy 与 spec=None，直接 delegate 工具 stash 隔离
    fast_hook = ReportFastRouteHook()
    gate_hook = SingleReportPerTurnGateHook()
    assert fast_hook.failure_policy == "fail_open" and gate_hook.failure_policy == "fail_open"
    router = LlmRouter(
        LlmKitConfig(
            providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
            models={"p/c": ModelSpec(id="p/c", provider="p", model_name="c", kind="chat", api="openai-completions")},
            slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/c")},
        ),
        options=RouterOptions(
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))
        ),
    )
    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    stash = InMemoryDispatchPayloadStore()
    ctx = app.create_context(user_id="u1", username="u1")
    ctx.dispatch_payload_store = stash

    out_gate = await gate_hook.after_tool(
        ToolCallRequest(call_id="c1", name="delegate_deep_report", arguments={}),
        ToolResult(ok=True, text="ok"),
        None,
        app.get_mode("default"),
        ctx,
    )
    assert out_gate.observation_text == "ok"

    captured_pdf_bodies: list[dict[str, Any]] = []

    def _pdf_handler(req: httpx.Request) -> httpx.Response:
        captured_pdf_bodies.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(200, content=b"%PDF-1.7\nOK")

    pdf_client = PdfRenderClient(
        "http://pdf.local",
        config=PdfClientConfig(http_client=httpx.AsyncClient(transport=httpx.MockTransport(_pdf_handler))),
    )
    app.register_capability(PdfCapability(pdf_client))
    app.register_capability(ReportCapability())

    async def _empty_fetcher(_p: dict[str, Any], _c: Any) -> tuple[list[str], list[list[Any]]]:
        return ["a"], [[1]]

    app.register_capability(ExcelExportCapability(_empty_fetcher))

    pdf_spec = app.registry.get("delegate_pdf_export")
    rpt_spec = app.registry.get("delegate_deep_report")
    xls_spec = app.registry.get("delegate_excel_export")
    assert pdf_spec and rpt_spec and xls_spec

    res_pdf = await pdf_spec.handler({"title": "月报", "markdown": "# 机密内容"}, ctx)
    assert res_pdf.data["taskKind"] == "pdf_export"
    assert "markdown" not in res_pdf.extra_events[0]["data"]["summaryPayload"]
    stashed_pdf = await stash.pop(res_pdf.data["taskUid"])
    assert stashed_pdf is not None and stashed_pdf["markdown"] == "# 机密内容"

    ctx.extras.clear()
    res_rpt = await rpt_spec.handler({"topic": "经营", "sql": "SELECT secret"}, ctx)
    assert "sql" not in res_rpt.extra_events[0]["data"]["summaryPayload"]
    stashed_rpt = await stash.pop(res_rpt.data["taskUid"])
    assert stashed_rpt is not None and stashed_rpt["sql"] == "SELECT secret"

    res_xls = await xls_spec.handler({"title": "导出", "sql": "SELECT secret"}, ctx)
    assert "sql" not in res_xls.extra_events[0]["data"]["summaryPayload"]
    stashed_xls = await stash.pop(res_xls.data["taskUid"])
    assert stashed_xls is not None and stashed_xls["sql"] == "SELECT secret"

    # PdfExportExecutor 透传全部 16 字段（camelCase）
    pdf_exec = PdfExportExecutor(pdf_client)

    async def _noop_prog(_s: str, _p: int, _m: str) -> None:
        return None

    await pdf_exec.run(
        "t_p16",
        {
            "markdown": "# 正文",
            "title": "报告",
            "headerText": "页眉",
            "footerText": "页脚",
            "paperSize": "Letter",
            "orientation": "landscape",
            "margins": {"top": "10mm"},
            "includeCover": True,
            "scale": 0.9,
            "fileName": "custom.pdf",
            "exportConfig": {"watermark": "wm"},
            "echartsAutoPolish": False,
            "mermaidAutoFallback": False,
            "extraCss": "body{}",
        },
        ctx,
        _noop_prog,
    )
    req_body = captured_pdf_bodies[0]
    assert req_body["headerText"] == "页眉" and req_body["includeCover"] is True
    assert req_body["paperSize"] == "Letter" and req_body["extraCss"] == "body{}"

    await pdf_client.aclose()
    await app.aclose()


@pytest.mark.asyncio
async def test_b6_plugins_rc_eval_fixes() -> None:
    """验证 b6 RC 插件修补：initial_values 回退、RemoteSseEvalRunner /runs/stream、to_dict 与 node_errors。"""
    from tidaltolabs.agent_eval.models import _extract_hitl_pending_confirm
    from tidaltolabs.agent_eval.runner import (
        EvalCaseResult,
        EvalSuiteReport,
        RemoteSseEvalRunner,
        case_result_to_rule_turn,
    )
    from tidaltolabs.agent_protocol import HitlFormField, HitlRequestEventPayload

    # 5. Eval 修复：initial_values 回退、RemoteSseEvalRunner /runs/stream、to_dict、node_errors 透传
    t_name, t_args = _extract_hitl_pending_confirm(
        HitlRequestEventPayload(
            seq=1,
            request_id="req_iv",
            kind="form",
            prompt="确认",
            options=[],
            fields=[HitlFormField(name="title", label="标题", field_type="text")],
            initial_values={"title": "预设值"},
            metadata={"toolName": "my_tool"},
        )
    )
    assert t_name == "my_tool" and t_args == {"title": "预设值"}

    remote_eval = RemoteSseEvalRunner(
        "http://eval.local",
        transport_config=RemoteSseTransportConfig(
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda r: httpx.Response(
                        200 if r.url.path == "/runs/stream" else 404,
                        text="data: {}\n\n",
                        headers={"content-type": "text/event-stream"},
                    )
                )
            ),
        ),
    )
    assert remote_eval._stream_path == "/runs/stream"
    await remote_eval.aclose()

    case_r = EvalCaseResult(
        case_id="c_err",
        passed=False,
        latency_ms=10,
        finish_reason="error",
        events=("error",),
        response_text="",
        completion_tokens=7,
        llm_calls=2,
        node_errors=({"node": "E1", "err": "boom"},),
    )
    rt = case_result_to_rule_turn(case_r)
    assert rt.trace is not None and rt.trace.node_errors == ({"node": "E1", "err": "boom"},)
    suite_dict = EvalSuiteReport(
        total=1,
        passed=0,
        failed=1,
        pass_rate_pct=0.0,
        avg_latency_ms=10.0,
        p95_latency_ms=10,
        cache_hit_pct=0.0,
        results=(case_r,),
    ).to_dict()
    assert suite_dict["results"][0]["completionTokens"] == 7
    assert suite_dict["results"][0]["nodeErrors"] == [{"node": "E1", "err": "boom"}]
