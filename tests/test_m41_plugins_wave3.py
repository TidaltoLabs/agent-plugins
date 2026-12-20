"""M41 Wave 3 回归测试：零 runtime 渗漏、双语自动绑定、SafeSqlProfile 透传、dispatch 与 im.delivery。"""

from __future__ import annotations

import subprocess
import sys
import types
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from tidaltolabs.agent_core import (
    MAIN_TURN_PROFILE,
    AgentContext,
    ModeSpec,
    ToolCallRequest,
    ToolResult,
    TurnInput,
    TurnSpec,
    TurnState,
)
from tidaltolabs.agent_core.hooks import (
    ExitAccept,
    ExitForceContinue,
    GuardRefuse,
    ToolProceed,
    ToolShortCircuitErr,
)
from tidaltolabs.agent_llm import (
    LlmKitConfig,
    LlmRouter,
    ModelSpec,
    ProviderConfig,
    RouterOptions,
    SlotBinding,
)
from tidaltolabs.agent_protocol import (
    AsyncTaskCreatedPayload,
    AsyncTaskUpdatedPayload,
    DonePayload,
    SseEventFrame,
)
from tidaltolabs.agent_runtime.hitl_store import HitlDraft, InMemoryHitlDraftStore
from tidaltolabs.safe_sql import AllowedTableSpec, QueryStaticResult

from tidaltolabs.agent_plugins._i18n import resolve_plugin_locale
from tidaltolabs.agent_plugins.dispatch import SingleAsyncDispatchConfig, SingleAsyncDispatchPerTurnHook
from tidaltolabs.agent_plugins.excel.chunker import stream_chunked_export_rows
from tidaltolabs.agent_plugins.excel.config import ExcelExportConfig
from tidaltolabs.agent_plugins.excel.dialects import PostgresDialectAdapter, resolve_dialect_adapter
from tidaltolabs.agent_plugins.excel.exporter import ExcelExportExecutor
from tidaltolabs.agent_plugins.excel.hitl import (
    ExcelExportHitlSpec,
    ExcelHitlGranularityInspector,
    build_excel_confirm_request,
)
from tidaltolabs.agent_plugins.excel.intent import (
    ExportIntentPolicy,
    strip_or_preserve_export_limit,
    validate_export_sql_tables,
)
from tidaltolabs.agent_plugins.excel.sql_parser import analyze_plain_select, prepare_export_sql
from tidaltolabs.agent_plugins.excel.strategies import (
    DateRangeChunkStrategy,
    KeyPrefixBucketChunkStrategy,
    KeyPrefixChunkConfig,
)
from tidaltolabs.agent_plugins.gateway.admission import DailyTurnQuotaGuard, InMemoryQuotaStore
from tidaltolabs.agent_plugins.gateway.reconciler import GatewayQuotaReconciler
from tidaltolabs.agent_plugins.hitl_config import HitlCallbacks, HitlConfirmConfig, HitlUiDefaults
from tidaltolabs.agent_plugins.hitl_confirm import MultiRoundHitlConfirmHook
from tidaltolabs.agent_plugins.im import (
    AsyncTaskDeliveryCardBridge,
    CardStreamConfig,
    FeishuProcessCardRenderer,
    FeishuTaskDeliveryCardRenderer,
    ThrottledCardStreamSink,
    build_feishu_approval_card,
    build_feishu_process_card,
    build_feishu_resolved_approval_card,
    build_feishu_superseded_approval_card,
    build_feishu_text_reply_card,
    deliver_final_card_reply,
)
from tidaltolabs.agent_plugins.report.config import ReportExecutionConfig
from tidaltolabs.agent_plugins.report.executor import DeepReportExecutor
from tidaltolabs.agent_plugins.report.hitl import ReportPlanHitlSpec, build_report_confirm_request
from tidaltolabs.agent_plugins.report.hooks import SingleReportPerTurnGateHook
from tidaltolabs.agent_plugins.safety.guard import TwoStageSafetyGuardHook
from tidaltolabs.agent_plugins.safety.matcher import AhoCorasickMatcher


class _FakeSqlProfile:
    """轻量 SafeSqlProfile 鸭子替身（兼容 agent-kit 1.1.0 / 1.2.0rc1 测试环境）。"""

    def __init__(self, dialect: str) -> None:
        self.dialect = dialect


class _FakePromptCatalog:
    """轻量 PromptCatalog 鸭子替身。"""

    def __init__(self, locale: str) -> None:
        self.locale = locale


class _FakeLocaleProfile:
    """轻量 LocaleProfile 鸭子替身。"""

    def __init__(self, locale: str) -> None:
        self.prompt_catalog = _FakePromptCatalog(locale)


class _FakeAgentKitProfile:
    """轻量 AgentKitProfile 鸭子替身。"""

    def __init__(self, locale: str) -> None:
        self.locale_profile = _FakeLocaleProfile(locale)


def _make_ctx(*, depth: int = 0, latest_user_text: str = "") -> AgentContext:
    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl_stub",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    cfg = LlmKitConfig(
        providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
        models={"p/c": ModelSpec(id="p/c", provider="p", model_name="c", kind="chat", api="openai-completions")},
        slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/c")},
    )
    router = LlmRouter(
        cfg, options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
    )
    return AgentContext(
        user_id="u1",
        username="tester",
        mode="default",
        principal=None,
        conversation_uid="conv_1",
        run_id="run_1",
        llm=router,
        depth=depth,
        latest_user_text=latest_user_text,
    )


def test_p1_zero_agent_runtime_leak_in_non_runtime_subpackages() -> None:
    """在全新解释器子进程中验证 11 个非 runtime 子包与 hitl_confirm 顶层导入零加载 agent_runtime。"""
    code = (
        "import sys;"
        "import tidaltolabs.agent_plugins;"
        "import tidaltolabs.agent_plugins.im;"
        "import tidaltolabs.agent_plugins.safety;"
        "import tidaltolabs.agent_plugins.gateway;"
        "import tidaltolabs.agent_plugins.egress;"
        "import tidaltolabs.agent_plugins.dispatch;"
        "import tidaltolabs.agent_plugins.excel.config;"
        "import tidaltolabs.agent_plugins.excel.workbook;"
        "import tidaltolabs.agent_plugins.report;"
        "import tidaltolabs.agent_plugins.report.postprocess;"
        "import tidaltolabs.agent_plugins.report.config;"
        "import tidaltolabs.agent_plugins.report.executor;"
        "import tidaltolabs.agent_plugins.report.hooks;"
        "import tidaltolabs.agent_plugins.hitl_confirm;"
        "assert 'tidaltolabs.agent_runtime' not in sys.modules, list(k for k in sys.modules if 'agent_runtime' in k)"
    )
    proc = subprocess.run([sys.executable, "-c", code], check=False, capture_output=True, text=True)
    assert proc.returncode == 0, f"检测到 agent_runtime 顶层渗漏: {proc.stderr}"


def test_i18n_duck_resolution_and_bilingual_components() -> None:
    """验证 resolve_plugin_locale 鸭子识别及各组件中英默认文案与 bind_prompt_catalog 绑定。"""
    assert resolve_plugin_locale(None) == "zh"
    assert resolve_plugin_locale("en-US") == "en"
    assert resolve_plugin_locale("zh-CN") == "zh"
    assert resolve_plugin_locale(_FakePromptCatalog("en")) == "en"
    assert resolve_plugin_locale(_FakeLocaleProfile("en")) == "en"
    assert resolve_plugin_locale(_FakeAgentKitProfile("en")) == "en"

    # Feishu 卡片中英默认文案
    zh_card = build_feishu_process_card([])
    en_card = build_feishu_process_card([], locale="en")
    assert zh_card["header"]["title"]["content"] == "正在处理"
    assert en_card["header"]["title"]["content"] == "Processing"
    assert build_feishu_text_reply_card("hi", locale="en")["header"]["title"]["content"] == "Assistant"
    assert (
        build_feishu_approval_card("ok?", approve_value={}, reject_value={}, locale="en")["header"]["title"]["content"]
        == "Action required"
    )
    assert (
        build_feishu_resolved_approval_card("ok", decision="approve", locale="en")["header"]["title"]["content"]
        == "Confirmed"
    )
    assert (
        build_feishu_resolved_approval_card("ok", decision="reject", locale="en")["header"]["title"]["content"]
        == "Cancelled"
    )
    assert build_feishu_superseded_approval_card("ok", locale="en")["header"]["title"]["content"] == "Superseded"

    # Safety 守卫双语与 bind_prompt_catalog
    matcher = AhoCorasickMatcher(["secret_word"])
    s_hook = TwoStageSafetyGuardHook(matcher)
    assert "安全规范" in s_hook._refuse_message
    s_hook.bind_prompt_catalog(_FakePromptCatalog("en"))
    assert "safety policies" in s_hook._refuse_message

    s_explicit = TwoStageSafetyGuardHook(matcher, refuse_message="自定义拦截")
    s_explicit.bind_prompt_catalog(_FakePromptCatalog("en"))
    assert s_explicit._refuse_message == "自定义拦截"

    # HitlUiDefaults 与 MultiRoundHitlConfirmHook
    ui_zh = HitlUiDefaults()
    assert ui_zh.default_custom_input_label == "其他补充或修改意见"
    ui_en = HitlUiDefaults(locale="en")
    assert ui_en.default_custom_input_label == "Additional notes or revisions"
    ui_zh.bind_prompt_catalog(_FakePromptCatalog("en"))
    assert ui_zh.default_custom_input_label == "Additional notes or revisions"

    # Excel / Report HITL 规格双语
    draft = HitlDraft(
        draft_id="hitl_excel_export_0123456789ab",
        task_kind="excel_export",
        tool_name="delegate_excel_export",
        user_id="u1",
        conversation_uid="c1",
        mode="default",
        round_num=1,
        max_revisions=2,
        title="Sales",
        public_args={"topic": "Q4", "title": "Q4 Sales"},
        protected_payload={},
        metadata={"granularity": "detail", "realTotalEstimated": 500},
    )
    en_excel = build_excel_confirm_request(draft, spec=ExcelExportHitlSpec(locale="en"))
    assert "Excel export settings" in en_excel.prompt
    assert en_excel.submit_label == "Confirm & Export"
    assert "Row-level detail" in en_excel.prompt

    spec_auto = ExcelExportHitlSpec()
    spec_auto.bind_prompt_catalog(_FakePromptCatalog("en"))
    assert spec_auto.submit_label == "Confirm & Export"

    en_report = build_report_confirm_request(draft, spec=ReportPlanHitlSpec(locale="en"))
    assert "deep report outline" in en_report.prompt
    assert en_report.submit_label == "Confirm & Generate Report"

    insp = ExcelHitlGranularityInspector()
    insp.bind_prompt_catalog(_FakePromptCatalog("en"))
    probe_draft = HitlDraft(
        draft_id="hitl_excel_export_abcdef012345",
        task_kind="excel_export",
        tool_name="delegate_excel_export",
        user_id="u1",
        conversation_uid="c1",
        mode="default",
        round_num=1,
        max_revisions=2,
        title="Probe",
        public_args={"sql": "SELECT * FROM orders LIMIT 5"},
        protected_payload={},
    )
    insp_res = insp(probe_draft, ToolCallRequest(call_id="c1", name="delegate_excel_export", arguments={}), _make_ctx())
    assert not insp_res.ok and "probe" in insp_res.hint.lower()


@pytest.mark.asyncio
async def test_bilingual_async_sink_safety_gateway_report_executor_and_hitl_hook() -> None:
    """验证异步运行时组件的英文切换（CardStreamConfig、Safety、Gateway、ReportExecutor、MultiRoundHitl）。"""
    # ThrottledCardStreamSink
    patched_cards: list[dict[str, Any]] = []

    async def _send(card: Any) -> str:
        patched_cards.append(card)
        return "mid_1"

    async def _patch(_mid: str, card: Any) -> bool:
        patched_cards.append(card)
        return True

    sink = ThrottledCardStreamSink(
        FeishuProcessCardRenderer(locale="en"),
        _send,
        _patch,
        config=CardStreamConfig(existing_card_message_id="mid_1", locale="en"),
    )
    await sink.on_frame(SseEventFrame(seq=1, event="done", payload=DonePayload(seq=1, finish_reason="circuit_breaker")))
    assert sink.error_text == "Processing stopped by circuit breaker. Please try again later."
    assert patched_cards[-1]["header"]["title"]["content"] == "Error"

    # 显式 circuit_breaker_error_text 优先于 locale 默认文案
    sink_override = ThrottledCardStreamSink(
        FeishuProcessCardRenderer(),
        _send,
        _patch,
        config=CardStreamConfig(locale="en", circuit_breaker_error_text="Custom CB"),
    )
    sink_override.bind_prompt_catalog(_FakePromptCatalog("zh"))
    await sink_override.on_frame(
        SseEventFrame(seq=1, event="done", payload=DonePayload(seq=1, finish_reason="circuit_breaker"))
    )
    assert sink_override.error_text == "Custom CB"

    # deliver_final_card_reply 英文分页标题
    delivered = await deliver_final_card_reply("hello world " * 4, send_card_fn=_send, max_chars=24, locale="en")
    assert len(delivered) >= 2
    assert "(1/" in patched_cards[-len(delivered)]["header"]["title"]["content"]

    # Safety 钩子英文拒绝消息
    s_hook = TwoStageSafetyGuardHook(AhoCorasickMatcher(["bad_tok"]), locale="en")
    verdict = await s_hook.evaluate(
        types.SimpleNamespace(message="bad_tok", hitl_resolution=None),  # type: ignore[arg-type]
        ModeSpec(name="default", description="", system_prompt="sys"),
        _make_ctx(),
    )
    assert isinstance(verdict, GuardRefuse)
    assert "safety policies" in verdict.message

    # GatewayQuotaReconciler：验证 bind_prompt_catalog 与 state.prompt_catalog 自动切换英文报错
    guard = DailyTurnQuotaGuard(InMemoryQuotaStore(), daily_limit=1)
    await guard.charge("u1", charge_id="seed_1")
    mode = ModeSpec(name="default", description="", system_prompt="sys")
    ctx = _make_ctx()
    reconciler = GatewayQuotaReconciler(guard, block_on_over_limit=True)
    reconciler.bind_prompt_catalog(_FakePromptCatalog("en"))
    t_state = TurnState(
        spec=TurnSpec(turn_input=TurnInput(message="hi"), mode=mode, profile=MAIN_TURN_PROFILE),
        mode=mode,
        ctx=ctx,
    )
    with pytest.raises(Exception, match="Daily conversation quota reached"):
        await reconciler.reconcile(t_state)

    # 若 TurnState 携带 prompt_catalog（agent-core>=1.2.0rc1），未显式绑定时也自动切换
    if hasattr(t_state, "prompt_catalog"):
        t_state.prompt_catalog = _FakePromptCatalog("en")
        auto_rec = GatewayQuotaReconciler(guard, block_on_over_limit=True)
        with pytest.raises(Exception, match="Daily conversation quota reached"):
            await auto_rec.reconcile(t_state)

    # DeepReportExecutor 英文 progress 与 fallbackReason
    progress_msgs: list[str] = []

    async def _progress(_stage: str, _pct: int, msg: str) -> None:
        progress_msgs.append(msg)

    exec_en = DeepReportExecutor(execution=ReportExecutionConfig(locale="en"))
    art = await exec_en.run(
        "t1",
        {"topic": "AI", "output_format": "pdf"},
        _make_ctx(),
        _progress,
    )
    assert any("Planning outline" in m for m in progress_msgs)
    assert "PDF rendering client not configured" in str(art.summary_payload["fallbackReason"])

    # MultiRoundHitlConfirmHook 子代理英文拦截提示
    hook = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_deep_report",),
            task_kind="deep_report",
            draft_store=InMemoryHitlDraftStore(),
            request_builder=lambda d, _c: build_report_confirm_request(d, locale="en"),
            callbacks=HitlCallbacks(),
            ui=HitlUiDefaults(),
        )
    )
    hook.bind_prompt_catalog(_FakePromptCatalog("en"))
    bv = await hook.before_tool(
        ToolCallRequest(call_id="c1", name="delegate_deep_report", arguments={"topic": "x"}),
        None,
        ModeSpec(name="default", description="", system_prompt="sys"),
        _make_ctx(depth=1),
    )
    assert isinstance(bv, ToolShortCircuitErr)
    assert "Subagents cannot invoke" in bv.hint


@pytest.mark.asyncio
async def test_safe_sql_profile_passthrough_across_excel_entrypoints() -> None:
    """验证 SafeSqlProfile 在 excel 全部 6+ 处方言入口统一生效且显式 dialect 优先。"""
    pg_profile = _FakeSqlProfile("postgres")
    mysql_profile = _FakeSqlProfile("mysql")

    assert isinstance(resolve_dialect_adapter(pg_profile), PostgresDialectAdapter)
    assert resolve_dialect_adapter(mysql_profile).escape_backslash is True

    # ExcelExportConfig 与 ExcelExportExecutor
    cfg = ExcelExportConfig(sql_profile=pg_profile)
    assert cfg.resolved_dialect_adapter().name == "postgres"
    cfg_override = ExcelExportConfig(sql_profile=pg_profile, dialect="mysql")
    assert cfg_override.resolved_dialect_adapter().name == "mysql"

    async def _dummy_fetcher(_p: dict[str, Any], _c: AgentContext) -> tuple[list[str], list[list[Any]]]:
        return ["a"], [[1]]

    exec_obj = ExcelExportExecutor(_dummy_fetcher, sql_profile=pg_profile)
    assert exec_obj.sql_profile is pg_profile
    assert exec_obj.dialect_adapter.name == "postgres"

    # ExportIntentPolicy 与 strip_or_preserve_export_limit / validate_export_sql_tables
    import tidaltolabs.agent_plugins.excel.intent as intent_mod

    pol = ExportIntentPolicy(sql_profile=mysql_profile)
    lim_res = strip_or_preserve_export_limit("SELECT * FROM t LIMIT 10", policy=pol)
    assert lim_res.limit_mode == "full_export_capped"
    seen_dialects: list[str | None] = []

    def _fake_static(*_args: Any, **kwargs: Any) -> QueryStaticResult[Any]:
        seen_dialects.append(kwargs.get("dialect"))
        return QueryStaticResult(
            problems=[],
            issues=[],
            example_sql="SELECT id FROM orders",
            explain_sql="EXPLAIN SELECT id FROM orders",
            referenced_tables=[AllowedTableSpec(schema=None, table="orders", columns=frozenset({"id"}))],
        )

    with patch.object(intent_mod, "check_query_static", side_effect=_fake_static):
        static_res = validate_export_sql_tables(
            "SELECT id FROM orders",
            [AllowedTableSpec(schema=None, table="orders", columns=frozenset({"id"}))],
            sql_profile=pg_profile,
        )
    assert static_res.problems == [] and seen_dialects == ["postgres"]

    # sql_parser: analyze_plain_select / prepare_export_sql
    p_ctx = analyze_plain_select("SELECT * FROM t WHERE a = 'x\\'y'", sql_profile=mysql_profile)
    assert p_ctx.escape_backslash is True
    prepared = prepare_export_sql("SELECT * FROM orders", max_rows=100, intent_policy=pol)
    assert prepared.sql.endswith("LIMIT 100")

    # strategies: DateRangeChunkStrategy / KeyPrefixChunkConfig
    d_strat = DateRangeChunkStrategy("dt", sql_profile=pg_profile)
    assert d_strat._dialect.name == "postgres"
    k_strat = KeyPrefixBucketChunkStrategy("biz_key", config=KeyPrefixChunkConfig(sql_profile=mysql_profile))
    assert k_strat._dialect.name == "mysql"

    # chunker: stream_chunked_export_rows
    async def _query(_sql: str, _cred: Any) -> tuple[list[str], list[list[Any]]]:
        return ["id"], [[1]]

    cols, rows_it = await stream_chunked_export_rows(
        prepared,
        strategy=None,
        execute_chunk_query=_query,
        sql_profile=pg_profile,
    )
    out_rows = [r async for r in rows_it]
    assert cols == ["id"] and out_rows == [[1]]


@pytest.mark.asyncio
async def test_single_async_dispatch_and_report_gate_before_tool() -> None:
    """验证 P2-7 SingleAsyncDispatchPerTurnHook 与 P1-5 SingleReportPerTurnGateHook 的防重派发与承诺拦截。"""
    mode = ModeSpec(name="default", description="", system_prompt="sys")
    ctx = _make_ctx()
    hook = SingleAsyncDispatchPerTurnHook(
        config=SingleAsyncDispatchConfig(
            task_kind="excel_export",
            tool_names=("delegate_excel_export",),
            promise_phrases=("已加入后台导出",),
            locale="en",
        )
    )
    call = ToolCallRequest(call_id="c1", name="delegate_excel_export", arguments={})

    # 派发前空口承诺被 check_exit 拦截
    exit_v = await hook.check_exit("已加入后台导出队列", mode, ctx)
    assert isinstance(exit_v, ExitForceContinue)
    assert "delegate_excel_export" in exit_v.nudge_message

    # 首次调用放行
    assert isinstance(await hook.before_tool(call, None, mode, ctx), ToolProceed)
    await hook.after_tool(
        call,
        ToolResult(ok=True, text="ok", data={"taskUid": "xls_1"}),
        None,
        mode,
        ctx,
    )
    # 派发后第二次调用被 before_tool 短路拦截
    dup_v = await hook.before_tool(call, None, mode, ctx)
    assert isinstance(dup_v, ToolShortCircuitErr)
    assert dup_v.error_code == "ASYNC_TASK_ALREADY_DISPATCHED"
    assert "already been dispatched" in dup_v.hint
    assert isinstance(await hook.check_exit("已加入后台导出队列", mode, ctx), ExitAccept)

    # Report 兼容子类同步具备 before_tool 防重派发能力
    r_ctx = _make_ctx()
    r_hook = SingleReportPerTurnGateHook(modes=("default",))
    r_call = ToolCallRequest(call_id="r1", name="delegate_deep_report", arguments={})
    assert isinstance(await r_hook.before_tool(r_call, None, mode, r_ctx), ToolProceed)
    await r_hook.after_tool(r_call, ToolResult(ok=True, text="ok", data={"taskUid": "rpt_1"}), None, mode, r_ctx)
    r_dup = await r_hook.before_tool(r_call, None, mode, r_ctx)
    assert isinstance(r_dup, ToolShortCircuitErr)
    assert r_dup.error_code == "ASYNC_TASK_ALREADY_DISPATCHED"


@pytest.mark.asyncio
async def test_im_delivery_card_renderer_and_bridge() -> None:
    """验证 FeishuTaskDeliveryCardRenderer 与 AsyncTaskDeliveryCardBridge（零 agent-runtime 耦合）。"""
    sent: list[dict[str, Any]] = []
    patched: list[tuple[str, dict[str, Any]]] = []
    fail_patch = {"flag": False}

    async def _send(card: Any) -> str:
        sent.append(card)
        return f"card_{len(sent)}"

    async def _patch(mid: str, card: Any) -> bool:
        if fail_patch["flag"]:
            raise RuntimeError("patch failed")
        patched.append((mid, card))
        return True

    bridge = AsyncTaskDeliveryCardBridge(FeishuTaskDeliveryCardRenderer(), _send, _patch)
    created_frame = SseEventFrame(
        seq=1,
        event="async_task_created",
        payload=AsyncTaskCreatedPayload(
            seq=1,
            task_uid="task_1",
            task_type="deep_report",
            title="<at id=all>周报</at>",
            status="queued",
        ),
    )
    mid = await bridge.on_frame(created_frame)
    assert mid == "card_1"
    # 验证 <at> 标签已被净化
    assert "<at" not in str(sent[0])

    # 原地 PATCH 进度更新（保留标题）
    updated_frame = SseEventFrame(
        seq=2,
        event="async_task_updated",
        payload=AsyncTaskUpdatedPayload(
            seq=2,
            task_uid="task_1",
            status="running",
            stage="draft",
            progress_pct=75,
        ),
    )
    mid2 = await bridge.on_frame(updated_frame)
    assert mid2 == "card_1"
    assert len(patched) == 1
    assert "75%" in str(patched[0][1])

    # PATCH 抛错时 Fail-Open 降级新发终态卡片
    fail_patch["flag"] = True
    mid3 = await bridge.on_task_updated(
        {
            "taskUid": "task_1",
            "status": "succeeded",
            "artifact": {"filename": "report.pdf", "downloadUrl": "https://example.com/r.pdf"},
        }
    )
    assert mid3 == "card_2"
    assert sent[1]["header"]["template"] == "green"
    assert any(el.get("tag") == "button" for el in sent[1]["body"]["elements"])

    # 英文绑定与失败态渲染
    en_bridge = AsyncTaskDeliveryCardBridge(FeishuTaskDeliveryCardRenderer(), _send, _patch)
    en_bridge.bind_prompt_catalog(_FakePromptCatalog("en"))
    await en_bridge.on_task_updated({"taskUid": "task_2", "status": "failed", "errorMessage": "boom"})
    assert sent[-1]["header"]["title"]["content"] == "Background task failed"
    assert sent[-1]["header"]["template"] == "red"


@pytest.mark.asyncio
async def test_redteam_p1_concurrent_dispatch_and_placeholder_cleanup() -> None:
    """【P1-1】同批并发派发仅放行 1 个，失败/占位结果清理 in-flight 占位后允许重试。"""
    import asyncio

    mode = ModeSpec(name="default", description="", system_prompt="sys")
    ctx = _make_ctx()
    hook = SingleReportPerTurnGateHook(modes=("default",))
    c1 = ToolCallRequest(call_id="call_1", name="delegate_deep_report", arguments={})
    c2 = ToolCallRequest(call_id="call_2", name="delegate_deep_report", arguments={})

    v1, v2 = await asyncio.gather(
        hook.before_tool(c1, None, mode, ctx),
        hook.before_tool(c2, None, mode, ctx),
    )
    proceed_cnt = sum(isinstance(v, ToolProceed) for v in (v1, v2))
    blocked = [v for v in (v1, v2) if isinstance(v, ToolShortCircuitErr)]
    assert proceed_cnt == 1 and len(blocked) == 1
    assert blocked[0].error_code == "ASYNC_TASK_ALREADY_DISPATCHED"

    # 占位结果（非真实执行，兼容 agent-core 1.1.0 / 1.2.0rc1）清理 in-flight 占位且不置 dispatched
    await hook.after_tool(
        c1,
        types.SimpleNamespace(ok=True, text="paused", is_placeholder=True),  # type: ignore[arg-type]
        None,
        mode,
        ctx,
    )
    assert not hook.has_inflight(ctx) and not hook.is_dispatched(ctx)

    # 失败结果同样清理 in-flight 占位且允许重试
    assert isinstance(await hook.before_tool(c2, None, mode, ctx), ToolProceed)
    await hook.after_tool(c2, ToolResult(ok=False, text="err"), None, mode, ctx)
    assert not hook.has_inflight(ctx) and not hook.is_dispatched(ctx)

    # 重试成功后升级为正式 dispatched
    c3 = ToolCallRequest(call_id="call_3", name="delegate_deep_report", arguments={})
    assert isinstance(await hook.before_tool(c3, None, mode, ctx), ToolProceed)
    await hook.after_tool(c3, ToolResult(ok=True, text="ok", data={"taskUid": "rpt_ok"}), None, mode, ctx)
    assert hook.is_dispatched(ctx) and not hook.has_inflight(ctx)
    c4 = ToolCallRequest(call_id="call_4", name="delegate_deep_report", arguments={})
    assert isinstance(await hook.before_tool(c4, None, mode, ctx), ToolShortCircuitErr)


@pytest.mark.asyncio
async def test_redteam_p1_delivery_fail_open_url_guard_and_idempotency() -> None:
    """【P1-2 & P2-3】非映射/NaN Fail-Open、拦截危险 URL scheme、重复 on_task_created 幂等 PATCH。"""
    sent: list[dict[str, Any]] = []
    patched: list[tuple[str, dict[str, Any]]] = []

    async def _send(card: Any) -> str:
        sent.append(card)
        return f"m_{len(sent)}"

    async def _patch(mid: str, card: Any) -> bool:
        patched.append((mid, card))
        return True

    bridge = AsyncTaskDeliveryCardBridge(FeishuTaskDeliveryCardRenderer(), _send, _patch)

    # 非映射/坏对象严格 Fail-Open
    assert await bridge.on_task_created(object()) is None  # type: ignore[arg-type]
    assert await bridge.on_task_updated("bad_payload") is None  # type: ignore[arg-type]
    assert sent == []

    # NaN / Inf progressPct 安全忽略不崩溃
    mid = await bridge.on_task_created({"taskUid": "t_nan", "title": "任务", "status": "running"})
    assert mid == "m_1"
    await bridge.on_task_updated({"taskUid": "t_nan", "status": "running", "progressPct": float("nan")})
    await bridge.on_task_updated({"taskUid": "t_nan", "status": "running", "progressPct": float("inf")})
    assert all("进度" not in str(c) for _, c in patched)

    # 重复 on_task_created(same task_uid) 幂等走 PATCH，不再发第二张新卡
    mid_dup = await bridge.on_task_created({"taskUid": "t_nan", "title": "任务更新", "status": "queued"})
    assert mid_dup == "m_1" and len(sent) == 1

    # 阻断 javascript: / data: 危险 URL scheme
    for bad_url in ("javascript:alert(1)", "data:text/html,<script>x</script>", "file:///etc/passwd"):
        await bridge.on_task_updated(
            {"taskUid": "t_nan", "status": "succeeded", "artifact": {"filename": "a.pdf", "downloadUrl": bad_url}}
        )
        assert not any(el.get("tag") == "button" for el in patched[-1][1]["body"]["elements"])

    # 放行合法 https URL
    await bridge.on_task_updated(
        {
            "taskUid": "t_nan",
            "status": "succeeded",
            "artifact": {"filename": "a.pdf", "downloadUrl": "https://example.com/a.pdf"},
        }
    )
    assert any(el.get("tag") == "button" for el in patched[-1][1]["body"]["elements"])


def test_redteam_p1_shared_renderer_isolation_ui_prebind_and_dialect_type_error() -> None:
    """【P1-3 / P1-4 / P1-5 / P1-6】共享 renderer 防污染、HitlUiDefaults 预绑定一致性、app 语种与方言 TypeError。"""
    from tidaltolabs.agent_core import AgentRuntimeApp
    from tidaltolabs.agent_core.prompts import DEFAULT_PROMPT_CATALOG, DefaultEnPromptCatalog

    from tidaltolabs.agent_plugins._i18n import resolve_app_locale

    # P1-3: ThrottledCardStreamSink 与 AsyncTaskDeliveryCardBridge 共享默认 renderer 不互染
    async def _noop_send(_c: Any) -> str:
        return "m1"

    async def _noop_patch(_m: str, _c: Any) -> bool:
        return True

    shared_proc = FeishuProcessCardRenderer()
    sink_zh = ThrottledCardStreamSink(shared_proc, _noop_send, _noop_patch)
    sink_en = ThrottledCardStreamSink(shared_proc, _noop_send, _noop_patch)
    sink_en.bind_prompt_catalog(_FakePromptCatalog("en"))
    assert shared_proc._locale == "zh"
    assert sink_zh._renderer._locale == "zh"  # type: ignore[attr-defined]
    assert sink_en._renderer._locale == "en"  # type: ignore[attr-defined]

    shared_deliv = FeishuTaskDeliveryCardRenderer()
    br_zh = AsyncTaskDeliveryCardBridge(shared_deliv, _noop_send, _noop_patch)
    br_en = AsyncTaskDeliveryCardBridge(shared_deliv, _noop_send, _noop_patch)
    br_en.bind_prompt_catalog(_FakePromptCatalog("en"))
    assert shared_deliv._locale == "zh"
    assert br_zh._renderer._locale == "zh"  # type: ignore[attr-defined]
    assert br_en._renderer._locale == "en"  # type: ignore[attr-defined]

    # P1-4: HitlUiDefaults 预绑定英文后再传入 MultiRoundHitlConfirmHook 无分裂态
    prebound_ui = HitlUiDefaults()
    prebound_ui.bind_prompt_catalog(_FakePromptCatalog("en"))
    hook = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_deep_report",),
            task_kind="deep_report",
            draft_store=InMemoryHitlDraftStore(),
            request_builder=lambda d, _c: build_report_confirm_request(d),
            callbacks=HitlCallbacks(),
            ui=prebound_ui,
        )
    )
    assert hook._locale == "en"
    assert hook._default_custom_label == "Additional notes or revisions"

    # P1-5: resolve_app_locale 区分默认单例与显式传入英文目录
    default_app = AgentRuntimeApp()
    assert default_app.prompt_catalog is DEFAULT_PROMPT_CATALOG
    assert resolve_app_locale(default_app) is None
    explicit_en_app = AgentRuntimeApp(prompt_catalog=DefaultEnPromptCatalog())
    assert resolve_app_locale(explicit_en_app) == "en"

    # P1-6: resolve_dialect_adapter 对未知对象与非字符串 .dialect 抛 TypeError
    with pytest.raises(TypeError, match="不支持的 SQL 方言参数类型"):
        resolve_dialect_adapter(object())
    with pytest.raises(TypeError, match="不支持的 SQL 方言参数类型"):
        resolve_dialect_adapter(types.SimpleNamespace(dialect=123))


@pytest.mark.asyncio
async def test_rc3_dispatch_stale_inflight_step_release() -> None:
    """【P1-12】同一步并发仍拦截；跳过 after_tool 进入下一步后自动清理过期占位防死锁。"""
    import asyncio

    mode = ModeSpec(name="default", description="", system_prompt="sys")
    ctx = _make_ctx()
    # 兼容 agent-core rc.2（未声明 step 字段）与后续版本，动态写入步号验证跨步清理
    ctx_dyn: Any = ctx
    ctx_dyn.step = 1
    hook = SingleAsyncDispatchPerTurnHook(
        config=SingleAsyncDispatchConfig(
            task_kind="deep_report",
            tool_names=("delegate_deep_report",),
            modes=("default",),
        )
    )
    c1 = ToolCallRequest(call_id="step1_c1", name="delegate_deep_report", arguments={})
    c2 = ToolCallRequest(call_id="step1_c2", name="delegate_deep_report", arguments={})

    # 同一步内并发调用仅放行 1 个
    v1, v2 = await asyncio.gather(
        hook.before_tool(c1, None, mode, ctx),
        hook.before_tool(c2, None, mode, ctx),
    )
    assert sum(isinstance(v, ToolProceed) for v in (v1, v2)) == 1
    assert sum(isinstance(v, ToolShortCircuitErr) for v in (v1, v2)) == 1
    assert hook.has_inflight(ctx)
    assert ctx.extras[hook._inflight_step_key] == 1

    # 模拟后续 Hook 短路或同批 ToolPauseHitl 跳过 after_tool，直接进入 step=2
    ctx_dyn.step = 2
    assert not hook.has_inflight(ctx)
    assert hook._inflight_key not in ctx.extras
    assert hook._inflight_step_key not in ctx.extras

    c3 = ToolCallRequest(call_id="step2_c3", name="delegate_deep_report", arguments={})
    assert isinstance(await hook.before_tool(c3, None, mode, ctx), ToolProceed)
    await hook.after_tool(c3, ToolResult(ok=True, text="ok", data={"taskUid": "rpt_s2"}), None, mode, ctx)
    assert hook.is_dispatched(ctx)
    assert hook._inflight_key not in ctx.extras
    assert hook._inflight_step_key not in ctx.extras


@pytest.mark.asyncio
async def test_rc3_delivery_concurrent_lock_and_terminal_monotonic_guard() -> None:
    """【P1-13】并发 create/update 仅发 1 张卡且锁池自动回收；终态单调保护防回滚覆盖。"""
    import asyncio

    sent: list[dict[str, Any]] = []
    patched: list[tuple[str, dict[str, Any]]] = []

    async def _send(card: Any) -> str:
        await asyncio.sleep(0.01)
        sent.append(card)
        return f"card_{len(sent)}"

    async def _patch(mid: str, card: Any) -> bool:
        await asyncio.sleep(0.005)
        patched.append((mid, card))
        return True

    bridge = AsyncTaskDeliveryCardBridge(FeishuTaskDeliveryCardRenderer(), _send, _patch)
    r1, r2 = await asyncio.gather(
        bridge.on_task_created({"taskUid": "t_conc", "title": "并发任务", "status": "queued"}),
        bridge.on_task_updated({"taskUid": "t_conc", "status": "running", "progressPct": 40}),
    )
    assert r1 == "card_1" and r2 == "card_1"
    assert len(sent) == 1
    assert len(patched) == 1
    # 锁释放后引用计数归零自动回收，避免内存膨胀
    assert len(bridge._lock_pool._locks) == 0

    # 覆盖全部终态：succeeded / failed / cancelled / expired
    for terminal_status in ("succeeded", "failed", "cancelled", "expired"):
        uid = f"t_{terminal_status}"
        sent_before = len(sent)
        patched_before = len(patched)
        mid = await bridge.on_task_created({"taskUid": uid, "title": uid, "status": "queued"})
        assert mid is not None
        assert await bridge.on_task_updated({"taskUid": uid, "status": terminal_status}) == mid
        sent_after_term = len(sent)
        patched_after_term = len(patched)

        # 迟到的非终态 queued / running 与重放 on_task_created 均不得回滚覆盖终态卡片
        assert await bridge.on_task_updated({"taskUid": uid, "status": "queued"}) == mid
        assert await bridge.on_task_updated({"taskUid": uid, "status": "running", "progressPct": 10}) == mid
        assert await bridge.on_task_created({"taskUid": uid, "title": "stale", "status": "queued"}) == mid
        assert len(sent) == sent_after_term
        assert len(patched) == patched_after_term
        assert sent_after_term == sent_before + 1
        assert patched_after_term == patched_before + 1

    # 同终态补充产物 URL 仍允许更新
    assert (
        await bridge.on_task_updated(
            {
                "taskUid": "t_succeeded",
                "status": "succeeded",
                "artifact": {"filename": "out.pdf", "downloadUrl": "https://example.com/out.pdf"},
            }
        )
        == bridge.get_card_message_id("t_succeeded")
    )
    assert any(el.get("tag") == "button" for el in patched[-1][1]["body"]["elements"])

    # 跨终态互覆拦截：succeeded 后迟到 failed / cancelled / expired 均被忽略
    succ_mid = bridge.get_card_message_id("t_succeeded")
    sent_snap, patched_snap = len(sent), len(patched)
    for late_status in ("failed", "cancelled", "expired"):
        assert await bridge.on_task_updated({"taskUid": "t_succeeded", "status": late_status}) == succ_mid
    assert len(sent) == sent_snap and len(patched) == patched_snap

    # 跨终态互覆拦截：failed 后迟到 succeeded / cancelled / expired 均被忽略
    fail_mid = bridge.get_card_message_id("t_failed")
    for late_status in ("succeeded", "cancelled", "expired"):
        assert await bridge.on_task_updated({"taskUid": "t_failed", "status": late_status}) == fail_mid
    assert len(sent) == sent_snap and len(patched) == patched_snap

    # expired 后迟到 failed 同样被忽略
    exp_mid = bridge.get_card_message_id("t_expired")
    assert await bridge.on_task_updated({"taskUid": "t_expired", "status": "failed"}) == exp_mid
    assert len(sent) == sent_snap and len(patched) == patched_snap

    # 首次 on_task_created 带终态且 _send_card_fn 返回 None 失败时，不锁死后续重试发卡
    fail_first = {"flag": True}

    async def _send_flaky(card: Any) -> str | None:
        if fail_first["flag"]:
            fail_first["flag"] = False
            return None
        sent.append(card)
        return f"card_{len(sent)}"

    retry_bridge = AsyncTaskDeliveryCardBridge(FeishuTaskDeliveryCardRenderer(), _send_flaky, _patch)
    first_try = await retry_bridge.on_task_created({"taskUid": "t_retry", "title": "终态重试", "status": "succeeded"})
    assert first_try is None
    assert retry_bridge.get_card_message_id("t_retry") is None
    retry_mid = await retry_bridge.on_task_created({"taskUid": "t_retry", "title": "终态重试", "status": "succeeded"})
    assert retry_mid is not None and retry_bridge.get_card_message_id("t_retry") == retry_mid
    assert len(bridge._lock_pool._locks) == 0


def test_rc3_granularity_sql_profile_support() -> None:
    """【P2】classify_sql_granularity 与内部辅助支持 sql_profile，且显式 dialect 优先。"""
    from tidaltolabs.agent_plugins.excel.granularity import (
        _extract_main_query,
        _strip_sql_comments_and_literals,
        classify_sql_granularity,
    )

    assert classify_sql_granularity("SELECT id FROM t # GROUP BY x", sql_profile=_FakeSqlProfile("mysql")) == "detail"
    assert (
        classify_sql_granularity("SELECT $$GROUP BY x$$ AS s FROM t", sql_profile=_FakeSqlProfile("postgres"))
        == "detail"
    )
    assert (
        classify_sql_granularity("SELECT $$GROUP BY x$$ AS s FROM t", sql_profile=PostgresDialectAdapter()) == "detail"
    )
    # 显式 dialect 优先级高于 sql_profile
    assert (
        classify_sql_granularity(
            "SELECT id FROM t # GROUP BY x",
            dialect="mysql",
            sql_profile=_FakeSqlProfile("postgres"),
        )
        == "detail"
    )
    assert "GROUP BY" not in _strip_sql_comments_and_literals(
        "SELECT $$GROUP BY x$$ FROM t", sql_profile=_FakeSqlProfile("pg")
    )
    assert _extract_main_query(
        "WITH c AS (SELECT 1) SELECT id FROM c",
        sql_profile=_FakeSqlProfile("pg"),
    ).upper().startswith("SELECT ID")


@pytest.mark.asyncio
async def test_rc3_report_fast_route_i18n_binding() -> None:
    """【P2】ReportFastRouteHook 默认中文兼容，挂载英文 AgentKitProfile 自动切英文。"""
    from tidaltolabs.agent_core.hooks import RouteDispatchAsync

    from tidaltolabs.agent_plugins.report.hooks import ReportFastRouteHook

    mode = ModeSpec(name="default", description="", system_prompt="sys")
    ctx = _make_ctx()
    turn = TurnInput(message="生成专项报告：Q4 经营复盘", mode="default")

    zh_hook = ReportFastRouteHook()
    zh_verdict = await zh_hook.route(turn, mode, ctx)
    assert isinstance(zh_verdict, RouteDispatchAsync)
    assert zh_verdict.payload["title"] == "生成专项报告：Q4 经营复盘专项报告"
    assert zh_verdict.immediate_reply == "已为您发起异步深度专项报告生成任务，完成后卡片将自动呈现在对话中。"

    en_hook = ReportFastRouteHook()
    en_hook.bind_prompt_catalog(_FakeAgentKitProfile("en"))
    en_verdict = await en_hook.route(turn, mode, _make_ctx())
    assert isinstance(en_verdict, RouteDispatchAsync)
    assert en_verdict.payload["title"] == "生成专项报告：Q4 经营复盘 Report"
    assert "asynchronous deep report task" in (en_verdict.immediate_reply or "")

    # 显式 locale="zh" 不被英文目录覆写
    pinned_zh = ReportFastRouteHook(locale="zh")
    pinned_zh.bind_prompt_catalog(_FakeAgentKitProfile("en"))
    pinned_verdict = await pinned_zh.route(turn, mode, _make_ctx())
    assert isinstance(pinned_verdict, RouteDispatchAsync)
    assert pinned_verdict.payload["title"].endswith("专项报告")
