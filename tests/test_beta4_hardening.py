"""M08 (1.0.0b4) agent-plugins 多轮 HITL 确认、安全阀抗绕过、报告/Excel/Gateway/Eval 全量回归测试。"""

from __future__ import annotations

import asyncio
import io
import json
import pathlib
import zipfile
from collections.abc import AsyncIterator, Sequence
from decimal import Decimal
from typing import Any

import httpx
import pytest
from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    DefaultZhPromptCatalog,
    HitlResolution,
    ModeSpec,
    TurnInput,
)
from tidaltolabs.agent_eval import (
    DecisionTelemetryProbe,
    DecisionTraceCollector,
    EvalCaseResult,
    EvalSuiteReport,
    KernelBoundaryGuard,
    suite_report_to_baseline,
)
from tidaltolabs.agent_eval.compare import diff_eval_baselines
from tidaltolabs.agent_llm import (
    LlmError,
    LlmKitConfig,
    LlmRouter,
    ModelSpec,
    ProviderConfig,
    RouterOptions,
    SlotBinding,
)
from tidaltolabs.agent_protocol import HitlRequestEventPayload
from tidaltolabs.agent_runtime.hitl_store import InMemoryHitlDraftStore

from tidaltolabs.agent_plugins.excel import (
    ExcelExportCapability,
    ExcelExportConfig,
    ExcelExportExecutor,
    ExcelHitlConfig,
    ExcelWriteConfig,
    StreamingDualSheetWorkbookWriter,
    WorkbookStyleConfig,
    normalize_excel_cell,
)
from tidaltolabs.agent_plugins.gateway import (
    LoopAwareConcurrencyGate,
    TurnClaimHeartbeat,
)
from tidaltolabs.agent_plugins.hitl_confirm import HitlConfirmConfig, HitlPolicyConfig
from tidaltolabs.agent_plugins.im import CardStreamConfig
from tidaltolabs.agent_plugins.report import (
    DeepReportExecutor,
    ReportCapability,
    ReportExecutionConfig,
    ReportHitlConfig,
    ReportPipelineConfig,
    ReportPostProcessConfig,
    sanitize_report_markdown,
)
from tidaltolabs.agent_plugins.safety import (
    AhoCorasickMatcher,
    SemanticSafetyRechecker,
    TwoStageSafetyGuardHook,
)


def _sse_response(chunks: list[dict[str, Any]]) -> httpx.Response:
    lines = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks] + ["data: [DONE]\n\n"]
    return httpx.Response(200, text="".join(lines), headers={"content-type": "text/event-stream"})


def _build_router(handler: Any) -> LlmRouter:
    return LlmRouter(
        LlmKitConfig(
            providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
            models={
                "p/main": ModelSpec(id="p/main", provider="p", model_name="main", kind="chat", api="openai-completions")
            },
            slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/main")},
        ),
        options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))),
    )


async def test_multi_round_hitl_excel_revise_custom_input_confirm_zero_llm_and_cancel() -> None:
    """验证 Excel 多轮 HITL：自定义输入修订 -> 0-LLM 签批直通（受保护字段不可篡改）-> 重放拦截 -> 取消销毁。"""
    llm_calls = 0
    seen_user_msgs: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        body = json.loads(req.content.decode("utf-8"))
        seen_user_msgs.append(str(body["messages"][-1]["content"]))
        title = "近7天订单明细" if llm_calls >= 2 else "全量订单明细"
        args = {
            "title": title,
            "sheet_name": "明细",
            "sql": "SELECT id, amount FROM orders WHERE dt >= '2026-12-01'",
            "export_ticket": f"tk_v{llm_calls}",
            "columns": ["订单号", "金额"],
        }
        return _sse_response(
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": f"call_xls_{llm_calls}",
                                        "function": {
                                            "name": "delegate_excel_export",
                                            "arguments": json.dumps(args, ensure_ascii=False),
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                },
                {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            ]
        )

    async def _fetcher(_payload: dict[str, Any], _ctx: AgentContext) -> tuple[list[str], list[list[Any]]]:
        return ["订单号", "金额"], [["001", Decimal("12.34")]]

    draft_store = InMemoryHitlDraftStore()
    app = AgentRuntimeApp(llm=_build_router(handler), prompt_catalog=DefaultZhPromptCatalog())
    app.register_mode(ModeSpec(name="data", system_prompt="sys"))
    ExcelExportCapability(
        _fetcher,
        config=ExcelExportConfig(
            hitl=ExcelHitlConfig(
                require_confirmation=True,
                draft_store=draft_store,
                max_revisions=3,
            )
        ),
    ).install(app)

    # 第 1 轮：模型调导出工具 -> 触发 HITL 确认卡（必须含 allow_custom_input=True 且不泄露 sql）
    frames1 = [
        f async for f in app.run_turn(TurnInput(message="导出订单", mode="data"), user_id="u1", conversation_uid="c1")
    ]
    hitl1 = next(f.payload for f in frames1 if isinstance(f.payload, HitlRequestEventPayload))
    assert hitl1.allow_custom_input is True
    assert hitl1.custom_input_label
    assert "sql" not in (hitl1.initial_values or {})
    assert llm_calls == 1

    # 越权用户消费应被拒绝（且不消耗原草案）
    frames_wrong_user = [
        f
        async for f in app.run_turn(
            TurnInput(
                message="确认",
                mode="data",
                hitl_resolution=HitlResolution(
                    request_id=hitl1.request_id, selected_option_id="confirm", action="confirm"
                ),
            ),
            user_id="attacker",
            conversation_uid="c1",
        )
    ]
    assert any("无权操作" in getattr(f.payload, "delta", "") for f in frames_wrong_user)
    assert await draft_store.get(hitl1.request_id) is not None

    # 第 2 轮：用户通过自定义输入要求修订
    frames2 = [
        f
        async for f in app.run_turn(
            TurnInput(
                message="改条件",
                mode="data",
                hitl_resolution=HitlResolution(
                    request_id=hitl1.request_id,
                    selected_option_id="revise",
                    action="revise",
                    custom_input="只导出近7天的数据",
                ),
            ),
            user_id="u1",
            conversation_uid="c1",
        )
    ]
    hitl2 = next(f.payload for f in frames2 if isinstance(f.payload, HitlRequestEventPayload))
    assert hitl2.metadata["round"] == 2
    assert "只导出近7天的数据" in seen_user_msgs[-1]
    assert llm_calls == 2

    # 第 3 轮：用户签批确认（尝试在 payload 篡改 sql，服务端受保护字段必须锁定原值，且 0 次新增 LLM 调用）
    calls_before_confirm = llm_calls
    frames3 = [
        f
        async for f in app.run_turn(
            TurnInput(
                message="确认",
                mode="data",
                hitl_resolution=HitlResolution(
                    request_id=hitl2.request_id,
                    selected_option_id="confirm",
                    action="confirm",
                    payload={"values": {"title": "用户自定义文件名", "sql": "DROP TABLE orders"}},
                ),
            ),
            user_id="u1",
            conversation_uid="c1",
        )
    ]
    assert llm_calls == calls_before_confirm  # 严格 0 次 LLM 推理直通发车
    task_ev = next(f.payload for f in frames3 if f.event == "async_task_created")
    assert task_ev.title == "用户自定义文件名"  # type: ignore[union-attr]
    # 遵循 C18：受保护字段绝不通过 SSE summary_payload 外泄给浏览器，仅留存服务端内部通道
    assert "sql" not in task_ev.summary_payload  # type: ignore[union-attr]
    assert "export_ticket" not in task_ev.summary_payload  # type: ignore[union-attr]
    stashed = await app.dispatch_payload_store.pop(task_ev.task_uid)  # type: ignore[union-attr]
    assert stashed is not None
    assert stashed["sql"] == "SELECT id, amount FROM orders WHERE dt >= '2026-12-01'"
    assert stashed["export_ticket"] == "tk_v2"

    # 同 draft_id 重放被拒
    frames_replay = [
        f
        async for f in app.run_turn(
            TurnInput(
                message="重放",
                mode="data",
                hitl_resolution=HitlResolution(
                    request_id=hitl2.request_id, selected_option_id="confirm", action="confirm"
                ),
            ),
            user_id="u1",
            conversation_uid="c1",
        )
    ]
    assert any("已过期或已被处理" in getattr(f.payload, "delta", "") for f in frames_replay)
    assert llm_calls == calls_before_confirm

    # 取消路径：重新生成草案后取消，0 次 LLM 调用且不产生 async_task_created
    frames4 = [
        f async for f in app.run_turn(TurnInput(message="再次导出", mode="data"), user_id="u1", conversation_uid="c2")
    ]
    hitl4 = next(f.payload for f in frames4 if isinstance(f.payload, HitlRequestEventPayload))
    calls_before_cancel = llm_calls
    frames5 = [
        f
        async for f in app.run_turn(
            TurnInput(
                message="取消",
                mode="data",
                hitl_resolution=HitlResolution(
                    request_id=hitl4.request_id,
                    selected_option_id="cancel",
                    action="cancel",
                    custom_input="暂不需要了",
                ),
            ),
            user_id="u1",
            conversation_uid="c2",
        )
    ]
    assert llm_calls == calls_before_cancel
    assert not any(f.event == "async_task_created" for f in frames5)
    assert any("已取消" in getattr(f.payload, "delta", "") for f in frames5)


async def test_report_locked_outline_stage_split_commonmark_fence_and_capability() -> None:
    """验证报告 locked_outline 跳过 Stage A、Stage A/D 分离容错、CommonMark 四反引号围栏与 post_process。"""
    # 1. CommonMark 四反引号嵌套三反引号不被误切 + invalid_fence_policy="drop"
    md_sample = (
        "````markdown\n"
        "示例外层围栏内包含：\n"
        "```echarts\n"
        "not: valid: yaml: [[\n"
        "```\n"
        "````\n\n"
        "```echarts\n"
        "invalid_echarts_content\n"
        "```\n"
    )
    cleaned_drop, ec_cnt, mm_cnt = sanitize_report_markdown(md_sample, invalid_fence_policy="drop")
    assert "````markdown" in cleaned_drop
    assert "示例外层围栏内包含" in cleaned_drop
    assert "invalid_echarts_content" not in cleaned_drop
    assert "<!--" not in cleaned_drop
    assert (ec_cnt, mm_cnt) == (0, 0)

    # 2. locked_outline 跳过 Stage A（仅调用 1 次 draft LLM），并执行 post_process_markdown
    llm_stages: list[str] = []
    draft_user_prompts: list[str] = []

    def report_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        sys_prompt = str(body["messages"][0]["content"])
        if "提纲" in sys_prompt:
            llm_stages.append("plan")
            return httpx.Response(500, json={"error": {"message": "plan failed"}})
        llm_stages.append("draft")
        draft_user_prompts.append(str(body["messages"][1]["content"]))
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "# 报告正文\n\n事实充分。"}}]},
        )

    router = _build_router(report_handler)
    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="data", system_prompt="sys"))
    ctx = app.create_context(user_id="u1", username="alice", mode="data")

    async def _noop_progress(_st: str, _pct: int, _msg: str) -> None:
        return None

    executor = DeepReportExecutor(
        execution=ReportExecutionConfig(
            plan_fallback_on_error=True,
            draft_fallback_on_error=False,
            fallback_outline_builder=lambda topic, _p, _c: f"1. 自定义兜底章节({topic})",
        ),
        post_process=ReportPostProcessConfig(
            post_process_markdown=lambda md, _p, _c: f"{md}\n\n> 已后处理归一化",
            invalid_fence_policy="drop",
        ),
    )
    # 2a. locked_outline 跳过 Stage A
    art_locked = await executor.run(
        "rpt_1",
        {"title": "Q4报告", "topic": "Q4业绩", "locked_outline": "1. 核心指标\n2. 区域拆解"},
        ctx,
        _noop_progress,
    )
    assert llm_stages == ["draft"]
    assert art_locked.summary_payload["outlineLocked"] is True
    assert art_locked.content is not None and "已后处理归一化" in art_locked.content.decode("utf-8")

    # 2b. 无 locked_outline 时 Stage A 报错自动走自定义兜底大纲，并确实传入 Stage D 请求体
    llm_stages.clear()
    draft_user_prompts.clear()
    art_plan_fb = await executor.run("rpt_2", {"title": "兜底测试", "topic": "营收"}, ctx, _noop_progress)
    assert llm_stages == ["plan", "draft"]
    assert art_plan_fb.summary_payload["outlineLocked"] is False
    assert "1. 自定义兜底章节(营收)" in draft_user_prompts[-1]

    # 2c. 未闭合合法 mermaid 保留缩进且补齐闭合围栏
    indented_mm = "  ```mermaid\nflowchart LR\n  A --> B"
    cleaned_mm, _, mm_ok = sanitize_report_markdown(indented_mm)
    assert mm_ok == 1
    assert cleaned_mm.startswith("  ```mermaid\n")
    assert cleaned_mm.endswith("\n  ```")

    # 2c. Stage D 报错严格向外抛出（draft_fallback_on_error=False）
    bad_router = _build_router(lambda _req: httpx.Response(500, json={"error": {"message": "draft failed"}}))
    bad_ctx = AgentRuntimeApp(llm=bad_router).create_context(user_id="u1", username="a", mode="data")
    with pytest.raises(LlmError):
        await executor.run(
            "rpt_3", {"title": "报错", "topic": "营收", "locked_outline": "1. 节"}, bad_ctx, _noop_progress
        )

    # 3. ReportCapability 透传 executor 与 require_confirmation
    cap = ReportCapability(
        executor=executor,
        config=ReportPipelineConfig(
            hitl=ReportHitlConfig(require_confirmation=True, draft_store=InMemoryHitlDraftStore())
        ),
    )
    cap.install(app)
    assert app.get_executor("deep_report") is executor


async def test_excel_decimal_summary_escape_raw_id_and_async_iterable_cancel(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 Excel Decimal 防放大/保精、表头摘要公式转义、raw_headers 词边界识别、AsyncIterable 与取消。"""
    assert normalize_excel_cell(Decimal("12.50")) == 12.5
    assert normalize_excel_cell(Decimal("100")) == 100
    assert normalize_excel_cell(Decimal("123456789012345")) == "123456789012345"
    assert normalize_excel_cell(Decimal("12345678901.123456789")) == "12345678901.123456789"
    assert normalize_excel_cell(Decimal("1E+10000000")) == "1E+10000000"
    assert normalize_excel_cell(Decimal("NaN")) == ""

    # raw_headers 含 user_id 识别为 id_like，但 paid_amount / valid_count / width 不误杀为 id_like
    buf = io.BytesIO()
    writer = StreamingDualSheetWorkbookWriter(
        buf,
        display_headers=["客户", "实付金额", "有效数", "=SUM(A1:A2)"],
        raw_headers=["user_id", "paid_amount", "valid_count", "dept"],
        write_config=ExcelWriteConfig(escape_formulas=True),
        style_config=WorkbookStyleConfig(title='=HYPERLINK("http://evil")', space_name="+SUM(A1:A2)"),
    )
    assert writer.profiler is not None and writer.profiler._id_like == [True, False, False, False]
    assert writer._id_flags == [True, False, False, False]
    writer.write_rows([[123456, Decimal("88.50"), 10, "=cmd|' /C calc'!A0"]])
    summary = writer.close()
    assert summary["rowCount"] == 1

    # 直接解包 OOXML（sharedStrings + sheet1）真实校验表头、ID 字符串单元格、数值列类型与摘要公式转义
    import xml.etree.ElementTree as ET

    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        shared = ["".join(si.itertext()) for si in ET.fromstring(zf.read("xl/sharedStrings.xml")).findall("s:si", ns)]
        assert "'=SUM(A1:A2)" in shared
        assert "'=cmd|' /C calc'!A0" in shared
        assert "123456" in shared
        assert '\'=HYPERLINK("http://evil")' in shared
        assert "'+SUM(A1:A2)" in shared
        sheet1 = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))
        cells = {c.attrib["r"]: c for c in sheet1.findall(".//s:c", ns)}
        # A2(user_id=123456) 必须按字符串存储，B2(paid_amount=88.5) 与 C2(valid_count=10) 必须按数值存储
        assert cells["A2"].attrib.get("t") == "s"
        assert shared[int(cells["A2"].findtext("s:v", default="-1", namespaces=ns))] == "123456"
        assert cells["B2"].attrib.get("t") is None
        assert float(cells["B2"].findtext("s:v", default="0", namespaces=ns)) == 88.5
        assert cells["C2"].attrib.get("t") is None
        assert int(cells["C2"].findtext("s:v", default="0", namespaces=ns)) == 10

    # close() 期间中途异常后 abort() 仍关闭底层句柄并删除临时文件
    out_file = tmp_path / "broken_close.xlsx"
    w_broken = StreamingDualSheetWorkbookWriter(
        out_file,
        display_headers=["列1"],
        raw_headers=["col1"],
    )
    w_broken.write_rows([["ok"]])

    def _broken_summary(_s: dict[str, Any]) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(w_broken, "_write_summary_sheet", _broken_summary)
    with pytest.raises(RuntimeError, match="boom"):
        w_broken.close()
    assert w_broken._workbook_closed is False
    w_broken.abort()
    assert w_broken._workbook_closed is True
    assert not out_file.exists()

    # ExcelExportExecutor 支持 AsyncIterable + 协作取消（ctx 与构造器双探针）
    async def _async_rows() -> AsyncIterator[Sequence[Any]]:
        for i in range(600):
            yield [i, f"row_{i}"]

    async def _async_fetcher(_p: dict[str, Any], _c: AgentContext) -> tuple[list[str], AsyncIterator[Sequence[Any]]]:
        return ["id", "name"], _async_rows()

    cancelled = False

    async def _is_cancelled() -> bool:
        return cancelled

    app = AgentRuntimeApp(llm=_build_router(lambda _r: httpx.Response(200, json={})))
    ctx = app.create_context(user_id="u1", username="a", mode="data")
    exec_ok = ExcelExportExecutor(
        _async_fetcher,
        write=ExcelWriteConfig(max_rows=300, is_cancelled=_is_cancelled),
    )
    art = await exec_ok.run("xls_1", {"title": "异步流测试"}, ctx, lambda _s, _p, _m: asyncio.sleep(0))
    assert art.file_path is not None and art.delete_source_after_save is True
    art.file_path.unlink(missing_ok=True)
    assert art.summary_payload["exportedRows"] == 300
    assert art.summary_payload["truncated"] is True

    # 即使 ctx.is_cancelled_fn 返回 False，构造器 is_cancelled=True 依然生效
    ctx.is_cancelled_fn = lambda: asyncio.sleep(0, result=False)
    cancelled = True
    with pytest.raises(asyncio.CancelledError):
        await exec_ok.run("xls_2", {"title": "取消测试"}, ctx, lambda _s, _p, _m: asyncio.sleep(0))


async def test_safety_nfd_word_boundary_dotted_i_overlap_timeout_and_modes() -> None:
    """验证 safety NFKD+casefold 抗 NFD/ß 绕过、ASCII 词边界、\u0130 坐标、重叠滑窗、超时 fail_closed 与 modes。"""
    # 1. NFD 分解音标（cafe\u0301）与德语 ß（straße -> strasse）均可命中
    m_uni = AhoCorasickMatcher(["café", "strasse"])
    assert "cafe" in m_uni.scan("cafe\u0301")
    assert "strasse" in m_uni.scan("die Straße ist lang")

    # 2. ascii_word_boundary=True 防子串误杀（"ass" 不命中 "assistant" / "class"）
    m_wb = AhoCorasickMatcher(["ass", "越权"], ascii_word_boundary=True)
    assert m_wb.scan("assistant class") == []
    assert m_wb.scan("you ass!") == ["ass"]
    assert m_wb.scan("尝试越权查询") == ["越权"]

    # 3. \u0130 前缀不造成坐标漂移 + 重叠滑窗覆盖切分边界 + 超时稳定 fail_closed
    text_with_dotted_i = ("İ" * 200) + ("正常内容" * 200) + "危险词" + ("尾缀" * 50)
    rechecker = SemanticSafetyRechecker(
        window_radius=80,
        max_excerpt_chars=500,
        overlap_chars=150,
        max_batches=10,
        timeout_seconds=0.1,
    )
    intervals = rechecker._collect_merged_intervals(text_with_dotted_i, ("危险词",))
    hit_pos = text_with_dotted_i.index("危险词")
    assert any(s <= hit_pos < e for s, e in intervals)

    # 重叠滑窗验证：超长连续区间切分后每批严格不超 max_excerpt_chars 且相邻切片有重叠
    long_text = "x" * 1200
    batches, overflow = rechecker._extract_window_batches(long_text, ("x",), spans=[(0, 1200, "x")])
    assert overflow is False
    assert len(batches) >= 2
    assert all(len(b) <= 500 for b in batches)
    assert batches[1].startswith("[片段 @ 336..")

    # 超时稳定 fail_closed
    async def _slow_handler(_req: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.5)
        return httpx.Response(200, json={})

    slow_router = _build_router(_slow_handler)
    res_to = await rechecker.recheck("触发词", ("触发词",), router=slow_router)
    assert res_to.blocked is True and res_to.stage == "fail_closed"

    # 4. TwoStageSafetyGuardHook modes 过滤与标准 guard_source / guard_latency_ms 遥测
    hook = TwoStageSafetyGuardHook(AhoCorasickMatcher(["违规词"]), modes=("data",))
    app = AgentRuntimeApp(llm=slow_router)
    ctx_ops = app.create_context(user_id="u1", username="a", mode="ops")
    v_ops = await hook.evaluate(
        TurnInput(message="含违规词", mode="ops"), ModeSpec(name="ops", system_prompt=""), ctx_ops
    )
    assert v_ops.kind == "allow"

    ctx_data = app.create_context(user_id="u1", username="a", mode="data")
    v_data = await hook.evaluate(
        TurnInput(message="含违规词", mode="data"), ModeSpec(name="data", system_prompt=""), ctx_data
    )
    assert v_data.kind == "refuse"
    assert v_data.enriched_signals["guardSource"] == "rule"
    assert isinstance(v_data.enriched_signals["guardLatencyMs"], int)


async def test_gateway_and_eval_m08_fixes(tmp_path: pathlib.Path) -> None:
    """验证信号量清理、心跳防双释放、trace main_only、boundary 新规则、reply_sha256 与 bool 排除。"""
    # 1. LoopAwareConcurrencyGate 不清理未关闭的存活 loop
    gate = LoopAwareConcurrencyGate(max_concurrent=2)
    other_loop = asyncio.new_event_loop()
    try:
        gate._semaphores[other_loop] = asyncio.Semaphore(2)
        async with gate.slot():
            assert other_loop in gate._semaphores
    finally:
        other_loop.close()
    async with gate.slot():
        assert other_loop not in gate._semaphores

    # 2. TurnClaimHeartbeat.release_all 取消心跳任务且防止 hold finally 二次释放
    releases: list[str] = []

    async def _record_release(k: str) -> None:
        releases.append(k)

    hb = TurnClaimHeartbeat(
        try_claim_fn=lambda _k: asyncio.sleep(0, result=True),
        renew_fn=lambda _k: asyncio.sleep(0),
        release_fn=_record_release,
        heartbeat_interval_seconds=0.05,
        stale_after_seconds=0.2,
    )
    async with hb.hold("sess_1") as ok:
        assert ok is True
        assert await hb.release_all() == 1
    assert releases == ["sess_1"]  # 严格仅释放一次

    # 3. DecisionTraceCollector.get_events(main_only=True)
    tc = DecisionTraceCollector()
    tc.emit("r1", "phase_transition", to_phase="call_llm", is_subagent=False, subagent_id=None)
    tc.emit("r1", "phase_transition", to_phase="call_llm", is_subagent=True, subagent_id="sa_1")
    assert len(tc.get_events("r1", main_only=True)) == 1

    # 4. KernelBoundaryGuard: frozenset / MappingProxyType / exclude_globs / check_substring_in_prompts
    (tmp_path / "core.py").write_text(
        "from types import MappingProxyType\n"
        'S = frozenset({"biz_tool_a"})\n'
        'M = MappingProxyType({"k": "biz_tool_b"})\n'
        'PROMPT = "请务必先调用 biz_tool_c 获取数据"\n',
        encoding="utf-8",
    )
    (tmp_path / "skip_me.py").write_text('X = "biz_tool_a"\n', encoding="utf-8")
    guard = KernelBoundaryGuard(
        ["biz_tool_a", "biz_tool_b", "biz_tool_c"],
        exclude_globs=("skip_*.py",),
        check_substring_in_prompts=True,
    )
    rep = guard.scan_directory(tmp_path)
    rules_by_lit = {v.literal: v.rule for v in rep.violations}
    assert rep.scanned_files == 1
    assert rules_by_lit == {
        "biz_tool_a": "side_table",
        "biz_tool_b": "side_table",
        "biz_tool_c": "prompt_leak",
    }

    # 5. suite_report_to_baseline 写入 reply_sha256 恢复零原文缓存疑点检测 & DecisionTelemetryProbe 排除 bool
    r_fast_1 = EvalCaseResult(
        case_id="c1",
        passed=True,
        latency_ms=50,
        finish_reason="stop",
        events=("done",),
        response_text="完全一致的缓存回复",
        llm_calls=1,
        telemetry={"guardLatencyMs": True, "guardSource": "rule"},
    )
    r_fast_2 = EvalCaseResult(
        case_id="c1",
        passed=True,
        latency_ms=60,
        finish_reason="stop",
        events=("done",),
        response_text="完全一致的缓存回复",
        llm_calls=1,
        telemetry={"guardLatencyMs": 20, "guardSource": "rule"},
    )
    suite_rep = EvalSuiteReport(
        total=2,
        passed=2,
        failed=0,
        pass_rate_pct=100.0,
        avg_latency_ms=55.0,
        p95_latency_ms=60,
        cache_hit_pct=0.0,
        results=(r_fast_1, r_fast_2),
    )
    baseline = suite_report_to_baseline(suite_rep, suite="s1", model="m1")
    assert baseline["summary"]["cache_suspect_runs"] == 2
    assert "完全一致的缓存回复" not in json.dumps(baseline, ensure_ascii=False)
    diff = diff_eval_baselines(baseline, baseline)
    assert any("疑似命中请求缓存" in w for w in diff["warnings"])

    tel_summary = DecisionTelemetryProbe.summarize_results([r_fast_1, r_fast_2])
    # bool True 不得被误算作 1.0ms 延时，均值必须仅为 20.0
    assert tel_summary.avg_guard_latency_ms == 20.0


async def test_hitl_security_isolation_edge_cases_and_safety_telemetry() -> None:
    """覆盖 M08 审查闭环：隔离边界、cancel 兼容、confirm+custom_input、max_revisions、taskUid 防伪造与 fail_open。"""
    from tidaltolabs.agent_core import HitlResolution
    from tidaltolabs.agent_core.hooks import RouteContinue, RouteDirectAnswer, RouteDispatchAsync
    from tidaltolabs.agent_runtime.hitl_store import HitlDraft

    from tidaltolabs.agent_plugins.hitl_confirm import MultiRoundHitlConfirmHook
    from tidaltolabs.agent_plugins.report.hitl import build_report_confirm_request
    from tidaltolabs.agent_plugins.report.pipeline import ReportFastRouteHook

    # 1. P0-1: InMemoryHitlDraftStore.consume 严格校验 conversation_uid 与 mode，禁止 None/"" 绕过
    store = InMemoryHitlDraftStore()
    saved = await store.save(
        HitlDraft(
            draft_id="hitl_excel_export_0123456789ab",
            task_kind="excel_export",
            tool_name="delegate_excel_export",
            user_id="u1",
            conversation_uid="conv_A",
            mode="data",
            title="导出任务",
            protected_payload={"sql": "SELECT * FROM safe_tbl"},
        )
    )
    assert await store.consume(saved.draft_id, user_id="u1", conversation_uid=None, mode="data") is None
    assert await store.consume(saved.draft_id, user_id="u1", conversation_uid="", mode="data") is None
    assert await store.consume(saved.draft_id, user_id="u1", conversation_uid="conv_A", mode=None) is None
    assert await store.consume(saved.draft_id, user_id="u1", conversation_uid="conv_A", mode="") is None
    # 修改 get 返回的副本不得污染缓存
    peeked = await store.get(saved.draft_id)
    assert peeked is not None
    peeked.protected_payload["sql"] = "TAMPERED"
    consumed = await store.consume(saved.draft_id, user_id="u1", conversation_uid="conv_A", mode="data")
    assert consumed is not None
    assert consumed.protected_payload["sql"] == "SELECT * FROM safe_tbl"

    # 2. P0-2 & P1-1 & P1-2 & P1-3 & P1-4: MultiRoundHitlConfirmHook 全部边界校验
    app = AgentRuntimeApp(llm=_build_router(lambda _r: httpx.Response(200, json={})))
    mode_data = ModeSpec(name="data", system_prompt="sys")
    app.register_mode(mode_data)
    ctx = app.create_context(user_id="u1", username="alice", mode="data", conversation_uid="conv_A")

    hook_report = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_deep_report",),
            task_kind="report",
            draft_store=store,
            request_builder=lambda d, _c: build_report_confirm_request(d),
            policy=HitlPolicyConfig(max_revisions=2),
        )
    )

    # 2a. P1-4: report_pdf 的 draft_id 不应被 task_kind="report" 误判为已过期
    v_other = await hook_report.route(
        TurnInput(
            message="确认",
            mode="data",
            hitl_resolution=HitlResolution(request_id="hitl_report_pdf_abcdef012345", action="confirm"),
        ),
        mode_data,
        ctx,
    )
    assert isinstance(v_other, RouteContinue)

    # 2b. P0-2: 仅传 selected_option_id="cancel"（默认 action="confirm", approved=True）仍按取消处理
    d_cancel = await store.save(
        HitlDraft(
            draft_id="hitl_report_111111111111",
            task_kind="report",
            tool_name="delegate_deep_report",
            user_id="u1",
            conversation_uid="conv_A",
            mode="data",
            title="取消验证",
        )
    )
    v_cancel = await hook_report.route(
        TurnInput(
            message="取消",
            mode="data",
            hitl_resolution=HitlResolution(request_id=d_cancel.draft_id, selected_option_id="cancel"),
        ),
        mode_data,
        ctx,
    )
    assert isinstance(v_cancel, RouteDirectAnswer)
    assert "已取消" in v_cancel.content

    # 2c. P1-1: confirm 动作携带非空 custom_input 自动进入 revise，绝不静默丢弃用户意见
    d_custom = await store.save(
        HitlDraft(
            draft_id="hitl_report_222222222222",
            task_kind="report",
            tool_name="delegate_deep_report",
            user_id="u1",
            conversation_uid="conv_A",
            mode="data",
            round_num=1,
            max_revisions=2,
            title="自定义修订验证",
            protected_payload={"sql": "SELECT 1"},
        )
    )
    v_custom = await hook_report.route(
        TurnInput(
            message="提交",
            mode="data",
            hitl_resolution=HitlResolution(
                request_id=d_custom.draft_id,
                action="confirm",
                selected_option_id="confirm",
                custom_input="仅看华东大区近 7 天",
            ),
        ),
        mode_data,
        ctx,
    )
    assert isinstance(v_custom, RouteContinue)
    assert any("仅看华东大区近 7 天" in d for d in v_custom.user_directives)

    # 2d. P1-2 & P1-3: 达到 max_revisions 上限禁止继续 revise，回存草案保留 protected_payload 并防伪造 taskUid
    d_max = await store.save(
        HitlDraft(
            draft_id="hitl_report_333333333333",
            task_kind="report",
            tool_name="delegate_deep_report",
            user_id="u1",
            conversation_uid="conv_A",
            mode="data",
            round_num=2,
            max_revisions=2,
            title="上限验证",
            protected_payload={"sql": "SELECT secret"},
        )
    )
    v_over = await hook_report.route(
        TurnInput(
            message="再改",
            mode="data",
            hitl_resolution=HitlResolution(request_id=d_max.draft_id, action="revise", custom_input="再改一次"),
        ),
        mode_data,
        ctx,
    )
    assert isinstance(v_over, RouteDirectAnswer)
    assert "最大修订轮次上限" in v_over.content
    # 草案仍安全保留，随后用户 confirm（夹带伪造 taskUid）应正常 0-LLM 发车且剔除伪造 taskUid
    v_ok = await hook_report.route(
        TurnInput(
            message="确认",
            mode="data",
            hitl_resolution=HitlResolution(
                request_id=d_max.draft_id,
                action="confirm",
                payload={"values": {"taskUid": "victim_uid", "title": "安全标题"}},
            ),
        ),
        mode_data,
        ctx,
    )
    assert isinstance(v_ok, RouteDispatchAsync)
    assert v_ok.payload["taskUid"] != "victim_uid"
    assert v_ok.payload["sql"] == "SELECT secret"
    assert v_ok.payload["title"] == "安全标题"

    # 3. P1-8: ReportFastRouteHook 遇 hitl_resolution 不劫持
    fast_hook = ReportFastRouteHook()
    v_fast = await fast_hook.route(
        TurnInput(
            message="生成专项报告并按意见修改",
            mode="data",
            hitl_resolution=HitlResolution(request_id="hitl_deep_report_aaaaaaaaaaaa", action="revise"),
        ),
        mode_data,
        ctx,
    )
    assert isinstance(v_fast, RouteContinue)

    # 4. P1-10: TwoStageSafetyGuardHook fail_open 上报 guard_source="fail_open"
    class _BrokenMatcher(AhoCorasickMatcher):
        def scan_spans(self, text: str) -> list[tuple[int, int, str]]:
            raise RuntimeError("matcher boom")

    hook_fo = TwoStageSafetyGuardHook(_BrokenMatcher(["bad"]), failure_policy="fail_open")
    v_fo = await hook_fo.evaluate(TurnInput(message="hello", mode="data"), mode_data, ctx)
    assert v_fo.kind == "allow"
    assert v_fo.enriched_signals["guardSource"] == "fail_open"


def _make_b6_r2_app_ctx() -> tuple[LlmRouter, AgentRuntimeApp, AgentContext]:
    """构造 b6 第二轮回归测试共用的最小化路由、应用与上下文。"""
    router = _build_router(lambda _r: httpx.Response(200, json={}))
    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="data", system_prompt="sys"))
    ctx = app.create_context(user_id="u1", username="alice", mode="data")
    return router, app, ctx


@pytest.mark.asyncio
async def test_b6_r2_safety_and_hitl_fixes(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 beta6 第二轮零基审查在 safety 与 hitl_confirm 的修复。"""
    import time
    from types import SimpleNamespace

    from tidaltolabs.agent_core import GuardRefuse
    from tidaltolabs.agent_protocol import HitlRequestPayload
    from tidaltolabs.agent_runtime.hitl_store import HitlDraft

    from tidaltolabs.agent_plugins.hitl_confirm import MultiRoundHitlConfirmHook

    router, app, ctx = _make_b6_r2_app_ctx()

    # 1. safety: SemanticSafetyRechecker 总 deadline 拦截 + TwoStageSafetyGuardHook 覆盖 HITL 输入
    # 默认 max_concurrency=4 会并行执行 3 个 0.07s 批次并在 ~0.07s 内全部完成（低于 0.1s 总超时）；
    # 此处显式设 max_concurrency=1 以验证多批串行累计超时触发 fail_closed 与早停取消。
    rechecker = SemanticSafetyRechecker(
        timeout_seconds=0.1,
        max_excerpt_chars=500,
        window_radius=120,
        max_concurrency=1,
    )

    async def _slow_judgment(*_a: Any, **_kw: Any) -> Any:
        await asyncio.sleep(0.07)
        return SimpleNamespace(outcome="ok", value={"is_violation": False, "reason": "ok"}, error=None)

    monkeypatch.setattr("tidaltolabs.agent_plugins.safety.guard.run_judgment", _slow_judgment)
    t_start = time.monotonic()
    s_res = await rechecker.recheck(
        "x" * 2600,
        ("触发",),
        router=router,
        spans=[(10, 12, "触发"), (1000, 1002, "触发"), (2000, 2002, "触发")],
    )
    assert s_res.blocked is True and s_res.stage == "fail_closed"
    assert (time.monotonic() - t_start) < 0.25

    guard_hook = TwoStageSafetyGuardHook(AhoCorasickMatcher(["违规口令"]))
    v_hitl = await guard_hook.evaluate(
        TurnInput(
            message="正常",
            mode="data",
            hitl_resolution=HitlResolution(request_id="r1", action="confirm", payload={"note": "违规口令"}),
        ),
        app.get_mode("data"),
        ctx,
    )
    assert isinstance(v_hitl, GuardRefuse)

    # 2. hitl_confirm: deepcopy 隔离 + action=None 且含 custom_input 走修订而非丢失
    store = InMemoryHitlDraftStore()
    d_nested = await store.save(
        HitlDraft(
            draft_id="d_nested",
            task_kind="deep_report",
            tool_name="delegate_deep_report",
            user_id="u1",
            conversation_uid=ctx.conversation_uid,
            mode="data",
            public_args={"nested": {"a": 1}, "outline": "1. 第一章"},
        )
    )
    d_nested.public_args["nested"]["a"] = 999
    d_again = await store.get("d_nested")
    assert d_again is not None and d_again.public_args["nested"]["a"] == 1

    hook_none_action = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_deep_report",),
            task_kind="deep_report",
            draft_store=store,
            request_builder=lambda d, _c: HitlRequestPayload(request_id=d.draft_id, kind="approval", prompt="ok"),
        )
    )
    v_rev = await hook_none_action.route(
        TurnInput(
            message="",
            mode="data",
            hitl_resolution=HitlResolution(
                request_id="d_nested",
                action=None,  # type: ignore[arg-type]
                custom_input="补充第二章",
            ),
        ),
        app.get_mode("data"),
        ctx,
    )
    assert v_rev.kind == "continue"


@pytest.mark.asyncio
async def test_b6_r2_scheduler_and_pdf_fixes() -> None:
    """验证 beta6 第二轮零基审查在 scheduler 与 pdf 的修复。"""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from tidaltolabs.agent_core import ModeAccessError
    from tidaltolabs.agent_runtime import InMemoryScheduleStore, ScheduledJobRecord

    from tidaltolabs.agent_plugins.pdf.client import PdfExportExecutor
    from tidaltolabs.agent_plugins.scheduler.capability import (
        SchedulerCapability,
        build_headless_schedule_trigger,
    )

    _, app, ctx = _make_b6_r2_app_ctx()

    # 3. scheduler: empty prompt / invalid mode / mode access denied / strict bool & cancelled finish_reason
    class _DenyPolicy:
        def check_mode_access(self, mode: str, principal: Any) -> None:
            raise ModeAccessError(mode)

        def can_use_tool(self, spec: Any, ctx: AgentContext) -> bool:
            _ = (spec, ctx)
            return False

    app.register_mode(ModeSpec(name="restricted", system_prompt="sys", access_policy=_DenyPolicy()))
    sched_cap = SchedulerCapability(InMemoryScheduleStore(), modes=("data",))
    sched_cap.install(app)
    create_tool = app.registry.get("schedule_create_job")
    toggle_tool = app.registry.get("schedule_toggle_job")
    assert create_tool is not None and toggle_tool is not None

    bad_prompt = await create_tool.handler({"name": "n", "prompt": "   "}, ctx)
    assert bad_prompt.ok is False and bad_prompt.error_code == "INVALID_SCHEDULE"
    bad_mode = await create_tool.handler({"name": "n", "prompt": "巡检", "mode": "no_such_mode"}, ctx)
    assert bad_mode.ok is False and bad_mode.error_code == "INVALID_SCHEDULE"
    denied_mode = await create_tool.handler({"name": "n", "prompt": "巡检", "mode": "restricted"}, ctx)
    assert denied_mode.ok is False and denied_mode.error_code == "MODE_ACCESS_DENIED"
    bad_toggle = await toggle_tool.handler({"job_uid": "j1", "enabled": "invalid_bool"}, ctx)
    assert bad_toggle.ok is False and bad_toggle.error_code == "INVALID_ARGUMENT"

    class _CancelledApp:
        async def run_turn(self, *_a: Any, **_kw: Any) -> AsyncIterator[Any]:
            from tidaltolabs.agent_protocol import DonePayload, SseEventFrame

            yield SseEventFrame(event="done", seq=1, payload=DonePayload(seq=1, finish_reason="cancelled"))

    trig = build_headless_schedule_trigger(_CancelledApp())  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="cancelled"):
        await trig(
            ScheduledJobRecord(
                job_uid="j_c",
                name="cancel",
                interval_seconds=60,
                next_run_at=datetime.now(timezone.utc),
                enabled=True,
                mode="data",
                prompt="hi",
                owner_id="u1",
            )
        )

    # 4. pdf: async context manager + cancel check + false string parsing + artifact file_name
    class _FakeMorphClient:
        async def __aenter__(self) -> _FakeMorphClient:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def render_pdf_artifact(self, req: Any) -> Any:
            assert req.include_cover is False
            return SimpleNamespace(
                pdf_bytes=b"%PDF-1.4\n",
                file_name="自定义成果.pdf",
                page_count=1,
                body_page_count=1,
                theme_id="t",
                render_ms=1,
            )

    pdf_exec = PdfExportExecutor(_FakeMorphClient())  # type: ignore[arg-type]
    art_pdf = await pdf_exec.run(
        "t1",
        {"markdown": "# hi", "title": "原标题", "includeCover": "false"},
        ctx,
        lambda _s, _p, _m: asyncio.sleep(0),
    )
    assert art_pdf.filename == "自定义成果.pdf"


@pytest.mark.asyncio
async def test_b6_r2_report_excel_and_eval_fixes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 beta6 第二轮零基审查在 report、excel 与 eval 的修复。"""
    from tidaltolabs.agent_core import RouteContinue
    from tidaltolabs.agent_eval.boundary import KernelBoundaryGuard
    from tidaltolabs.agent_eval.coverage import scan_branch_calls_ast
    from tidaltolabs.agent_eval.rules import EvalRuleEngine, EvalTraceView, RuleTurnResult

    from tidaltolabs.agent_plugins.excel.cells import sanitize_sheet_name as _sanitize_sheet_name
    from tidaltolabs.agent_plugins.excel.granularity import _strip_sql_comments_and_literals
    from tidaltolabs.agent_plugins.report.pipeline import (
        ReportFastRouteHook,
        SingleReportPerTurnGateHook,
    )

    _, app, ctx = _make_b6_r2_app_ctx()

    # 5. report: pdf_client=None 降级 + modes 过滤 + 空表单确认保留 locked_outline
    rpt_exec = DeepReportExecutor(execution=ReportExecutionConfig(pdf_client=None))
    monkeypatch.setattr(rpt_exec, "_complete_llm", lambda *_a, **_kw: asyncio.sleep(0, result="# 报告\n正文"))
    rpt_art = await rpt_exec.run(
        "r_fb",
        {"topic": "主题", "title": "测试", "output_format": "pdf", "locked_outline": "1. A\n2. B"},
        ctx,
        lambda _s, _p, _m: asyncio.sleep(0),
    )
    assert rpt_art.summary_payload["format"] == "markdown"
    assert rpt_art.summary_payload["pdfFallback"] is True

    fast_mode_hook = ReportFastRouteHook(modes=("only_report",))
    fast_v = await fast_mode_hook.route(TurnInput(message="生成专项报告", mode="data"), app.get_mode("data"), ctx)
    assert isinstance(fast_v, RouteContinue)
    gate_hook = SingleReportPerTurnGateHook(modes=("only_report",))
    gate_exit = await gate_hook.check_exit("报告已加入后台生成", app.get_mode("data"), ctx)
    assert gate_exit.kind == "accept"

    # 6. excel: SQL 单趟词法保留字符串内注释 + sheet_name 清洗
    stripped = _strip_sql_comments_and_literals("SELECT '-- not comment', '/* also */' FROM t -- real comment")
    assert "FROM t" in stripped and "real comment" not in stripped
    assert _sanitize_sheet_name("  'A/B:C[1]*?'  ") == "A_B_C_1_"
    assert len(_sanitize_sheet_name("x" * 50)) <= 31

    # 7. eval: 空 events 不吞 node_errors + ast.Attribute branch 扫描 + boundary 同行去重
    eng = EvalRuleEngine()
    tr_err = RuleTurnResult(
        reply="",
        user_text="hi",
        trace=EvalTraceView(
            events=(),
            tool_sequence=(),
            model_calls=0,
            node_errors=({"node": "E", "err": "boom"},),
        ),
    )
    eval_res = eng.evaluate({"events_include": ["done"]}, tr_err)
    assert any("boom" in e for e in eval_res.all_failures)

    ast_dir = tmp_path / "ast_src"
    ast_dir.mkdir()
    (ast_dir / "a.py").write_text(
        'self.trace.branch(run_id, "命中分支", took=True)\nself.trace.branch(run_id, at="具名分支")\n',
        encoding="utf-8",
    )
    bmap, bdym = scan_branch_calls_ast(ast_dir)
    assert "命中分支" in bmap and "具名分支" in bmap and bdym == []

    bnd_dir = tmp_path / "bnd_src"
    bnd_dir.mkdir()
    (bnd_dir / "leak.py").write_text('msg = f"call {secret_tool}"\nsecret_tool = "secret_tool"\n', encoding="utf-8")
    (bnd_dir / "dup.py").write_text('x = f"prefix secret_tool"\n', encoding="utf-8")
    b_rep = KernelBoundaryGuard(tool_names={"secret_tool"}).scan_directory(bnd_dir)
    assert any(v.rule == "kernel_leak" for v in b_rep.violations)
    line1_rules = [v.rule for v in b_rep.violations if v.module == "leak.py" and v.line == 1]
    assert "prompt_leak" not in line1_rules


@pytest.mark.asyncio
async def test_b6_r2_im_and_gateway_fixes() -> None:
    """验证 beta6 第二轮零基审查在 im 与 gateway 的修复。"""
    from types import SimpleNamespace

    from tidaltolabs.agent_core import RouteContinue
    from tidaltolabs.agent_protocol import SseEventFrame, StepEndPayload, StepStartPayload

    from tidaltolabs.agent_plugins.gateway.admission import DailyTurnQuotaGuard, InMemoryQuotaStore
    from tidaltolabs.agent_plugins.gateway.commands import CommandSpec, SlashCommandRouterHook
    from tidaltolabs.agent_plugins.gateway.reconciler import GatewayQuotaReconciler
    from tidaltolabs.agent_plugins.im.feishu import build_feishu_process_card
    from tidaltolabs.agent_plugins.im.sink import ThrottledCardStreamSink

    _, app, ctx = _make_b6_r2_app_ctx()

    # 8. im: resolver 异常隔离 + 并发严重度不降级 + 飞书标题摘要折行
    sent_cards: list[dict[str, Any]] = []

    async def _send_card(c: dict[str, Any]) -> str:
        sent_cards.append(c)
        return "m1"

    sink = ThrottledCardStreamSink(
        renderer=SimpleNamespace(render=build_feishu_process_card),
        send_card_fn=_send_card,
        patch_card_fn=lambda _id, _c: asyncio.sleep(0, result=True),
        config=CardStreamConfig(
            initial_delay_seconds=0.0,
            step_title_resolver=lambda _n, _p: (_ for _ in ()).throw(RuntimeError("bad title")),
        ),
    )
    f1 = SseEventFrame(
        event="step_start",
        seq=1,
        payload=StepStartPayload(seq=1, step_id="s1", tool_name="q", title="查数"),
    )
    f2 = SseEventFrame(
        event="step_start",
        seq=2,
        payload=StepStartPayload(seq=2, step_id="s2", tool_name="q", title="查数"),
    )
    f3 = SseEventFrame(
        event="step_end",
        seq=3,
        payload=StepEndPayload(seq=3, step_id="s1", status="error", latency_ms=10, summary="第一行\n第二行"),
    )
    f4 = SseEventFrame(
        event="step_end",
        seq=4,
        payload=StepEndPayload(seq=4, step_id="s2", status="ok", latency_ms=5),
    )
    await sink.on_frame(f1)
    await sink.on_frame(f2)
    await sink.on_frame(f3)
    await sink.on_frame(f4)
    assert sink._steps[0].status == "error"
    card = build_feishu_process_card(steps=[{"title": "t", "status": "ok", "summary": "a\nb"}])
    assert "\n" not in card["body"]["elements"][1]["content"]

    # 9. gateway: over_limit_context_window 校验 + commands 不误拦 HITL
    with pytest.raises(ValueError):
        GatewayQuotaReconciler(DailyTurnQuotaGuard(InMemoryQuotaStore(), daily_limit=1), over_limit_context_window=0)
    cmd_hook = SlashCommandRouterHook(commands=[CommandSpec(name="help", handler=lambda *_a: "h")])
    cmd_v = await cmd_hook.route(
        TurnInput(message="/help", mode="data", hitl_resolution=HitlResolution(request_id="x", action="confirm")),
        app.get_mode("data"),
        ctx,
    )
    assert isinstance(cmd_v, RouteContinue)
