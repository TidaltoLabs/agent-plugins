"""M18 Wave 3 全链路验证：Report 严格 CommonMark 后处理/大纲 0-LLM、PDF 主题优先级与多轮异步评测引擎。"""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    HitlResolution,
    ModeSpec,
    TurnInput,
)
from tidaltolabs.agent_eval import RemoteSseTransportConfig
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter, ModelSpec, ProviderConfig, RouterOptions, SlotBinding
from tidaltolabs.agent_protocol import AsyncTaskCreatedPayload, HitlRequestEventPayload
from tidaltolabs.agent_runtime import (
    AsyncJobManager,
    InMemoryArtifactStore,
    InMemoryConversationStore,
    InMemoryTaskLedgerStore,
)
from tidaltolabs.agent_runtime.hitl_store import InMemoryHitlDraftStore

from tidaltolabs.agent_plugins.excel import (
    ExcelExportCapability,
    ExcelExportConfig,
    ExcelHitlConfig,
    ExcelWriteConfig,
)
from tidaltolabs.agent_plugins.hitl_confirm import HitlCallbacks, HitlConfirmConfig, HitlPolicyConfig
from tidaltolabs.agent_plugins.pdf import PdfClientConfig, PdfRenderClient, PdfRenderRequest
from tidaltolabs.agent_plugins.report import (
    DeepReportExecutor,
    ReportCapability,
    ReportExecutionConfig,
    ReportHitlConfig,
    ReportOutlineDraft,
    ReportPipelineConfig,
    ReportPlanHitlSpec,
    post_process_report_markdown,
)


def _sse_tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> httpx.Response:
    chunks = [
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": call_id,
                                "type": "function",
                                "function": {
                                    "name": name,
                                    "arguments": json.dumps(arguments, ensure_ascii=False),
                                },
                            }
                        ]
                    }
                }
            ]
        },
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ]
    body = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def _mock_app(handler: Any = None) -> AgentRuntimeApp:
    fn = handler or (
        lambda _r: httpx.Response(
            200,
            text=(
                f"data: {json.dumps({'choices': [{'delta': {'content': 'ok'}}]})}\n\n"
                f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}]})}\n\n"
                "data: [DONE]\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )
    )
    cfg = LlmKitConfig(
        providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
        models={"p/c": ModelSpec(id="p/c", provider="p", model_name="c", kind="chat", api="openai-completions")},
        slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/c")},
    )
    return AgentRuntimeApp(
        llm=LlmRouter(cfg, options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(fn))))
    )


def test_report_postprocess_commonmark_fences_and_zero_dataset_filter() -> None:
    """验证 0..3 空格严格围栏状态机、缩进代码块免疫、表格修复与 dataset.source 全零图过滤。"""
    md = (
        "#标题缺空格\n"
        "## **粗体标题**\n\n"
        "    # 缩进代码块内标题不可修改\n"
        "    a | b | c\n\n"
        "````markdown\n"
        "#嵌套围栏内标题\n"
        "```echarts\n"
        "series:\n  - data: [0, 0]\n"
        "```\n"
        "````\n\n"
        "列A | 列B\n\n"
        "--- | ---\n"
        "1 | 2\n\n"
        "    keep | indented | code\n\n"
        "```echarts\n"
        "option:\n"
        "  dataset:\n"
        "    source:\n"
        "      - [类目, 金额]\n"
        "      - [华东, 0]\n"
        "      - [华南, 0]\n"
        "```\n\n"
        "```echarts\n"
        "option:\n"
        "  dataset:\n"
        "    source:\n"
        "      - [产品, 2024, 2025]\n"
        "      - [华东区, 0, 0]\n"
        "      - [华南区, 0, 0]\n"
        "```\n\n"
        "```echarts\n"
        "option:\n"
        "  dataset:\n"
        "    source:\n"
        "      cat: [A, B]\n"
        "      val: [0, 0]\n"
        "```\n\n"
        "```echarts\n"
        "option:\n"
        "  dataset:\n"
        "    source: [0, 0, 0]\n"
        "```\n\n"
        "```echarts\n"
        "option:\n"
        "  series:\n"
        "    - type: sankey\n"
        "      links:\n"
        "        - {source: A, target: B, value: 0}\n"
        "```\n\n"
        "```echarts\n"
        "option:\n"
        "  dataset:\n"
        "    source:\n"
        "      - {dept: 研发, cnt: 12}\n"
        "```\n\n"
        "```mermaid\n"
        "flowchart LR\n  A[Start] --> B[End]<script>alert(1)</script>\n"
        "```\n\n"
        "注：以上内容由 AI 自动生成，仅供参考。\n"
    )
    processed = post_process_report_markdown(md)
    assert "# 标题缺空格\n" in processed
    assert "## 粗体标题\n" in processed
    # 4 空格代码块与嵌套 4 反引号内部保持原封不动
    assert "    # 缩进代码块内标题不可修改\n    a | b | c" in processed
    assert "    keep | indented | code" in processed
    assert "#嵌套围栏内标题" in processed
    # 断行表格修复为连续 GFM 表格
    assert "| 列A | 列B |\n| --- | --- |\n| 1 | 2 |" in processed
    # 各类 dataset.source / sankey 全零图均被剔除，非零图表保留
    assert processed.count("已过滤全零/空数据 ECharts 图表") >= 5
    assert "cat: [A, B]" not in processed
    assert "华东区, 0, 0" not in processed
    assert "dept: 研发" in processed
    # mermaid 仅保留规范化源码且不可串行化元组
    assert "flowchart LR" in processed
    assert "('" not in processed
    assert "<script>" not in processed
    # 尾部模型废话已清除
    assert "仅供参考" not in processed


async def test_report_outline_zero_llm_revise_and_custom_replan() -> None:
    """验证 ReportCapability 表单裁剪/锁定、手工改大纲 0-LLM 原地修订与自定义意见重规划。"""
    llm_calls = [0]

    def llm_fn(_req: httpx.Request) -> httpx.Response:
        llm_calls[0] += 1
        return _sse_tool_call(
            "call_r1",
            "delegate_deep_report",
            {"title": "Q4诊断", "topic": "Q4营收", "outline": "1. 总览\n2. 趋势"},
        )

    app = _mock_app(llm_fn)
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    store = InMemoryHitlDraftStore()
    replan_calls: list[str] = []

    async def _outline_planner(
        topic: str,
        _args: dict[str, Any],
        custom: str,
        _ctx: AgentContext,
    ) -> ReportOutlineDraft:
        replan_calls.append(f"{topic}:{custom}")
        return ReportOutlineDraft(outline="1. 总览\n2. 风险与建议（按意见补充）", title="Q4深度诊断v2")

    spec = ReportPlanHitlSpec(
        allow_theme_selection=False,
        allow_output_format_selection=False,
        locked_theme="tech-spec",
        locked_output_format="pdf",
    )
    cap = ReportCapability(
        config=ReportPipelineConfig(
            hitl=ReportHitlConfig(
                require_confirmation=True,
                draft_store=store,
                confirm_spec=spec,
                outline_planner=_outline_planner,
            ),
        ),
        executor=DeepReportExecutor(),
    )
    app.register_capability(cap)

    # 1. 首轮调用工具挂起 HITL（theme/output_format 字段隐藏并锁定）
    frames1 = [
        f
        async for f in app.run_turn(
            TurnInput(message="生成Q4报告"),
            user_id="u1",
            username="alice",
            conversation_uid="conv_rpt",
        )
    ]
    req1 = next(f.payload for f in frames1 if isinstance(f.payload, HitlRequestEventPayload))
    assert [f.name for f in req1.fields] == ["title", "topic", "locked_outline"]
    assert req1.metadata.get("lockedTheme") == "tech-spec"
    assert llm_calls[0] == 1

    # 2. 手工改大纲（无 custom_input）-> 0 次 LLM 推理，直接重发第 2 轮卡片
    frames2 = [
        f
        async for f in app.run_turn(
            TurnInput(
                message="",
                hitl_resolution=HitlResolution(
                    request_id=req1.request_id,
                    action="revise",
                    payload={"values": {"locked_outline": "1. 总览\n2. 华东拆分"}},
                ),
            ),
            user_id="u1",
            username="alice",
            conversation_uid="conv_rpt",
        )
    ]
    assert llm_calls[0] == 1  # 零额外 LLM 调用
    req2 = next(f.payload for f in frames2 if isinstance(f.payload, HitlRequestEventPayload))
    assert req2.metadata.get("round") == 2
    assert "华东拆分" in str(req2.initial_values.get("locked_outline"))

    # 3. 携带 custom_input 修订 -> 触发 outline_planner 重规划，仍无主循环冗余推理
    frames3 = [
        f
        async for f in app.run_turn(
            TurnInput(
                message="",
                hitl_resolution=HitlResolution(
                    request_id=req2.request_id,
                    action="revise",
                    custom_input="补充风险排查章节",
                ),
            ),
            user_id="u1",
            username="alice",
            conversation_uid="conv_rpt",
        )
    ]
    assert llm_calls[0] == 1
    assert replan_calls == ["Q4营收:补充风险排查章节"]
    req3 = next(f.payload for f in frames3 if isinstance(f.payload, HitlRequestEventPayload))
    assert "风险与建议" in str(req3.initial_values.get("locked_outline"))

    # 4. 最终确认直通异步派发，锁定主题与格式生效
    frames4 = [
        f
        async for f in app.run_turn(
            TurnInput(
                message="",
                hitl_resolution=HitlResolution(request_id=req3.request_id, action="confirm", approved=True),
            ),
            user_id="u1",
            username="alice",
            conversation_uid="conv_rpt",
        )
    ]
    task_payload = next(f.payload for f in frames4 if isinstance(f.payload, AsyncTaskCreatedPayload))
    stashed = await app.dispatch_payload_store.pop(task_payload.task_uid)
    assert stashed is not None
    assert stashed["theme"] == "tech-spec" and stashed["output_format"] == "pdf"
    await app.aclose()


async def test_pdf_client_d15_theme_priority_deepcopy_and_loopback_strip() -> None:
    """验证 PdfRenderRequest.theme=None (D15)、locked_theme > request > default、deepcopy 隔离与 morphdoc 环回清洗。"""
    seen_payloads: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/render/preview-html":
            seen_payloads.append(json.loads(req.content.decode("utf-8")))
            raw_html = (
                "<!doctype html><html><head>"
                '<link rel="stylesheet" href="http://127.0.0.1:8080/renderer/assets/theme.css">'
                "<style>@font-face{src:url(http://localhost:3000/renderer/assets/f.woff2)} body{color:#111;}</style>"
                "</head><body><h1>报告</h1></body></html>"
            )
            return httpx.Response(
                200,
                json={"html": raw_html, "pageCount": 1, "bodyPageCount": 1, "themeId": "formal-report", "renderMs": 5},
            )
        return httpx.Response(200, content=b"%PDF-1.4\n1 0 obj<</Type /Page>>endobj\n%%EOF\n")

    http_c = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    mutable_cfg: dict[str, Any] = {"watermark": {"text": "内部", "opacity": 0.2}, "toc": True}

    # 1. 无 locked_theme 时：request.theme=None 回退 default_theme；有 request.theme 时覆盖 default_theme
    client = PdfRenderClient(
        "http://morphdoc.local",
        config=PdfClientConfig(
            http_client=http_c,
            default_theme="business-brief",
            default_margins={"top": "12mm", "right": "14mm"},
            default_export_config=mutable_cfg,
            default_echarts_auto_polish=True,
            strip_loopback_assets=True,
        ),
    )
    # 篡改传入字典不得污染客户端预设
    mutable_cfg["watermark"]["text"] = "已被外部篡改"

    req_default = PdfRenderRequest(markdown="# 标题", export_config={"watermark": {"opacity": 0.5}})
    assert req_default.theme is None  # D15
    preview = await client.render_preview_html(req_default)
    assert seen_payloads[-1]["theme"] == "business-brief"
    assert seen_payloads[-1]["margins"] == {"top": "12mm", "right": "14mm"}
    assert seen_payloads[-1]["exportConfig"] == {"watermark": {"text": "内部", "opacity": 0.5}, "toc": True}
    assert seen_payloads[-1]["echartsAutoPolish"] is True
    # 经过 morphdoc-py v0.1.1 strip_loopback_assets=True 后应零环回泄漏
    from tidaltolabs.agent_eval import PreviewHtmlValidator

    html_report = PreviewHtmlValidator().validate(preview.html)
    assert html_report.valid is True, html_report.issues

    # 请求显式覆盖 theme
    await client.render_preview_html(PdfRenderRequest(markdown="# B", theme="tech-spec"))
    assert seen_payloads[-1]["theme"] == "tech-spec"

    # 2. locked_theme 优先级最高，屏蔽 request.theme
    locked_client = PdfRenderClient(
        "http://morphdoc.local",
        config=PdfClientConfig(http_client=http_c, default_theme="business-brief", locked_theme="slate"),
    )
    await locked_client.render_preview_html(PdfRenderRequest(markdown="# C", theme="tech-spec"))
    assert seen_payloads[-1]["theme"] == "slate"
    await http_c.aclose()


def test_four_zero_dep_artifact_validators() -> None:
    """验证 Xlsx / Markdown / PDF / PreviewHtml 四类零额外依赖体检器的正反判定能力。"""
    from tidaltolabs.agent_eval import (
        MarkdownReportValidator,
        PdfArtifactValidator,
        PreviewHtmlValidator,
        XlsxArtifactValidator,
    )

    # 1. XlsxArtifactValidator 检出未转义公式注入与合法转义通过
    def _make_mini_xlsx(cell_str: str) -> bytes:
        bio = io.BytesIO()
        with zipfile.ZipFile(bio, "w") as zf:
            zf.writestr("xl/workbook.xml", '<workbook><sheets><sheet name="数据明细" sheetId="1"/></sheets></workbook>')
            zf.writestr("xl/sharedStrings.xml", f"<sst><si><t>标题</t></si><si><t>{cell_str}</t></si></sst>")
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<worksheet><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row>'
                '<row r="2"><c r="A2" t="s"><v>1</v></c></row></sheetData></worksheet>',
            )
        return bio.getvalue()

    bad_xlsx = _make_mini_xlsx("=CMD()")
    bad_rep = XlsxArtifactValidator(expected_sheets=("数据明细",), min_data_rows=1).validate(bad_xlsx)
    assert not bad_rep.valid and any(i.code == "XLSX_UNESCAPED_FORMULA" for i in bad_rep.issues)

    ok_xlsx = _make_mini_xlsx("'=CMD()")
    ok_rep = XlsxArtifactValidator(expected_sheets=("数据明细",), min_data_rows=1).validate(ok_xlsx)
    assert ok_rep.valid and ok_rep.metrics["primarySheetDataRows"] == 1

    # 2. MarkdownReportValidator 未闭合围栏检测
    md_bad = MarkdownReportValidator(min_headings=1).validate("# 标题\n\n```echarts\nversion: 1\n")
    assert not md_bad.valid and any(i.code == "MD_UNCLOSED_FENCE" for i in md_bad.issues)

    # 3. PdfArtifactValidator 魔数/页数/EOF 检测
    pdf_bad = PdfArtifactValidator(min_bytes=10, min_pages=1).validate(b"not-a-pdf")
    assert not pdf_bad.valid and any(i.code == "PDF_INVALID_MAGIC" for i in pdf_bad.issues)
    pdf_ok = PdfArtifactValidator(min_bytes=16, min_pages=2).validate(
        b"%PDF-1.4\n/Type /Pages\n/Type /Page\n/Type /Page\n%%EOF\n"
    )
    assert pdf_ok.valid and pdf_ok.metrics["estimatedPageCount"] == 2

    # 4. PreviewHtmlValidator 泛化检测任意端口/IPv6/0.0.0.0 环回
    leaked_html = '<html><head><link href="http://[::1]:5173/a.css"></head><body>ok</body></html>'
    h_bad = PreviewHtmlValidator().validate(leaked_html)
    assert not h_bad.valid and any(i.code == "HTML_LOOPBACK_ASSET_LEAK" for i in h_bad.issues)


async def test_async_eval_runner_inprocess_remote_sse_timeout_and_yaml_loader(tmp_path: Path) -> None:
    """验证进程内/远端SSE 双传输多轮+HITL异步评测、YAML 用例加载、超时与泄漏检测。"""
    from tidaltolabs.agent_eval import (
        AsyncEvalCase,
        AsyncMultiTurnEvalRunner,
        InProcessRuntimeEvalTransport,
        PdfArtifactValidator,
        RemoteHttpSseEvalTransport,
        XlsxArtifactValidator,
        load_async_eval_cases,
    )

    # 1. YAML 加载器测试
    yml = tmp_path / "case_excel.yaml"
    yml.write_text(
        "case_id: yaml_xl_1\n"
        "turns:\n  - 导出财务明细\n"
        "hitl_responses:\n  - action: confirm\n"
        "expect_task_kind: excel_export\n",
        encoding="utf-8",
    )
    loaded = load_async_eval_cases(tmp_path)
    assert len(loaded) == 1 and loaded[0].case_id == "yaml_xl_1"

    # 2. InProcessRuntimeEvalTransport 全链路：ReAct -> Excel HITL(revise -> confirm) -> 异步写盘 -> 体检 -> 防泄漏
    call_seq = [0]

    def llm_fn(_req: httpx.Request) -> httpx.Response:
        call_seq[0] += 1
        return _sse_tool_call(f"call_x{call_seq[0]}", "delegate_excel_export", {"title": "财务导出"})

    app = _mock_app(llm_fn)
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    ledger = InMemoryTaskLedgerStore()
    convs = InMemoryConversationStore()
    await convs.create_conversation("conv_xl_eval", user_id="u1", mode="default")
    artifacts = InMemoryArtifactStore()
    spool_dir = tmp_path / "eval_spool"

    cap = ExcelExportCapability(
        lambda _p, _c: asyncio.sleep(0, result=(["姓名", "金额"], [["张三", "=evil()"], ["李四", 200]])),
        config=ExcelExportConfig(
            write=ExcelWriteConfig(temp_dir=spool_dir),
            hitl=ExcelHitlConfig(require_confirmation=True),
        ),
    )
    app.register_capability(cap)
    mgr = AsyncJobManager(task_ledger=ledger, conversations=convs, artifacts=artifacts)

    transport = InProcessRuntimeEvalTransport(
        app,
        job_manager=mgr,
        artifact_store=artifacts,
        leak_detector=lambda _c, r: (
            len(list(spool_dir.glob("*"))) > 0 or (r.storage_key is not None and r.storage_key in artifacts._by_key)
        ),
    )
    runner = AsyncMultiTurnEvalRunner(transport, concurrency=1)
    case = AsyncEvalCase(
        case_id="xl_hitl_e2e",
        turns=("请导出财务明细",),
        user_id="u1",
        conversation_uid="conv_xl_eval",
        hitl_responses=(
            {"action": "revise", "customInput": "把金额改成实付金额"},
            {"action": "confirm", "approved": True},
        ),
        expect_task_kind="excel_export",
        artifact_validator=XlsxArtifactValidator(expected_sheets=("数据明细", "数据覆盖率与字段画像"), min_data_rows=2),
        cleanup_after=True,
    )
    suite = await runner.run([case])
    assert suite.passed == 1 and suite.results[0].hitl_rounds == 2
    assert suite.results[0].cleanup_verified is True
    # 支持无损转换 EvalSuiteReport
    std_rep = suite.to_eval_suite_report()
    assert std_rep.pass_rate_pct == 100.0 and std_rep.total == 1
    assert "xl_hitl_e2e" in std_rep.to_markdown()
    await app.aclose()

    # 3. RemoteHttpSseEvalTransport：成功下载校验 + 超时 ASYNC_TASK_TIMEOUT + 泄漏拦截 LEAK_DETECTED
    def sse_frame(ev: str, data: dict[str, Any], seq: int) -> str:
        return f"event: {ev}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    poll_cnt = [0]

    def remote_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/runs/stream":
            body = (
                sse_frame("content_delta", {"seq": 1, "delta": "报告生成中"}, 1)
                + sse_frame(
                    "async_task_created",
                    {"seq": 2, "taskUid": "tsk_r1", "taskType": "pdf_export", "title": "PDF", "status": "queued"},
                    2,
                )
                + sse_frame(
                    "done",
                    {
                        "seq": 3,
                        "finishReason": "stop",
                        "usage": {"promptTokens": 10, "completionTokens": 5, "cachedTokens": 5},
                    },
                    3,
                )
            )
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
        if req.url.path == "/tasks/tsk_r1":
            poll_cnt[0] += 1
            if poll_cnt[0] == 1:
                return httpx.Response(200, json={"status": "running"})
            if req.headers.get("x-force-timeout") == "1":
                return httpx.Response(200, json={"status": "running"})
            return httpx.Response(
                200,
                json={"status": "succeeded", "artifact": {"storageKey": "pdf/r1.pdf", "filename": "r1.pdf"}},
            )
        if req.url.path == "/artifacts/pdf/r1.pdf":
            return httpx.Response(200, content=b"%PDF-1.4\n/Type /Page\n%%EOF\n" + b"0" * 128)
        return httpx.Response(404)

    r_http = httpx.AsyncClient(transport=httpx.MockTransport(remote_handler))
    r_transport = RemoteHttpSseEvalTransport(
        "http://remote.local", config=RemoteSseTransportConfig(http_client=r_http, poll_interval_seconds=0.01)
    )
    r_runner = AsyncMultiTurnEvalRunner(r_transport)
    r_ok = await r_runner.run(
        [
            AsyncEvalCase(
                case_id="remote_pdf_ok",
                turns=("导出PDF",),
                expect_task_kind="pdf_export",
                artifact_validator=PdfArtifactValidator(min_bytes=32, min_pages=1),
            )
        ]
    )
    assert r_ok.passed == 1 and r_ok.cache_hit_pct == 50.0

    # 超时与泄漏故障注入
    r_timeout_t = RemoteHttpSseEvalTransport(
        "http://remote.local",
        config=RemoteSseTransportConfig(
            headers={"x-force-timeout": "1"},
            http_client=r_http,
            poll_interval_seconds=0.02,
            leak_detector=lambda _c, _r: "残留临时任务锁",
        ),
    )
    r_bad = await AsyncMultiTurnEvalRunner(r_timeout_t).run(
        [AsyncEvalCase(case_id="remote_to", turns=("go",), timeout_seconds=0.05, cleanup_after=True)]
    )
    assert r_bad.failed == 1
    reasons = "\n".join(r_bad.results[0].failure_reasons)
    assert "ASYNC_TASK_TIMEOUT" in reasons and "LEAK_DETECTED" in reasons
    await r_http.aclose()


async def test_m18_review_regressions_theme_priority_and_morphdoc(monkeypatch: Any) -> None:
    """补充验证 DeepReportExecutor 主题优先级(D15)与 C53 MorphdocClient 参数透传。"""
    import tidaltolabs.morphdoc as morphdoc_pkg

    seen_themes: list[str] = []

    def pdf_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/render/pdf":
            body = json.loads(req.content.decode("utf-8"))
            seen_themes.append(str(body.get("theme")))
            return httpx.Response(200, content=b"%PDF-1.4\n1 0 obj<</Type /Page>>endobj\n%%EOF\n")
        return httpx.Response(404)

    http_c = httpx.AsyncClient(transport=httpx.MockTransport(pdf_handler))
    cfg = LlmKitConfig(
        providers={"p": ProviderConfig(id="p", base_url="http://mock.llm")},
        models={"p/m": ModelSpec(id="p/m", provider="p", model_name="m", kind="chat", api="openai-completions")},
        slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/m")},
    )

    def stage_llm(req: httpx.Request) -> httpx.Response:
        content = (
            "## 执行摘要\n"
            "```echarts\noption:\n  series:\n    - data: [0, 0]\n```\n"
            "```mermaid\nflowchart LR\n  X --> Y\n```\n"
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    llm_http = httpx.AsyncClient(transport=httpx.MockTransport(stage_llm))
    router = LlmRouter(cfg, options=RouterOptions(http_client=llm_http))
    ctx = AgentContext(
        user_id="u1",
        username="alice",
        mode="default",
        principal=None,
        conversation_uid="c1",
        run_id="r1",
        llm=router,
    )

    async def _noop_progress(_stage: str, _pct: int, _msg: str) -> None:
        return None

    # 1. DeepReportExecutor.default_theme=None 时让位于 PdfRenderClient.default_theme (D15)
    pdf_brand = PdfRenderClient(
        "http://morphdoc.local", config=PdfClientConfig(http_client=http_c, default_theme="corp-brand")
    )
    exec_brand = DeepReportExecutor(execution=ReportExecutionConfig(pdf_client=pdf_brand))
    art_brand = await exec_brand.run(
        "tsk_brand",
        {"title": "品牌主题", "topic": "测试", "locked_outline": "1. 摘要", "output_format": "pdf"},
        ctx,
        progress=_noop_progress,
    )
    assert seen_themes[-1] == "corp-brand"
    assert art_brand.summary_payload["theme"] == "corp-brand"

    # 2. PdfRenderClient.locked_theme 压倒 request/default_theme
    pdf_locked = PdfRenderClient(
        "http://morphdoc.local",
        config=PdfClientConfig(http_client=http_c, default_theme="corp-brand", locked_theme="locked-policy"),
    )
    exec_locked = DeepReportExecutor(execution=ReportExecutionConfig(pdf_client=pdf_locked, default_theme="exec-theme"))
    art_locked = await exec_locked.run(
        "tsk_locked",
        {
            "title": "锁定主题",
            "topic": "测试",
            "locked_outline": "1. 摘要",
            "output_format": "pdf",
            "theme": "user-choice",
        },
        ctx,
        progress=_noop_progress,
    )
    assert seen_themes[-1] == "locked-policy"
    assert art_locked.summary_payload["theme"] == "locked-policy"

    # 4. Legacy MorphdocClient（无 strip_loopback_assets 参数）兼容降级
    # 4. C53 无反射直传 strip_loopback_assets=True/False 至 MorphdocClient
    captured_morphdoc_kwargs: list[dict[str, Any]] = []

    class CapturingMorphdoc:
        def __init__(self, base_url: str, **kwargs: Any) -> None:
            self.base_url = base_url
            captured_morphdoc_kwargs.append(dict(kwargs))

    monkeypatch.setattr(morphdoc_pkg, "MorphdocClient", CapturingMorphdoc)
    pdf_true = PdfRenderClient("http://morphdoc.local", config=PdfClientConfig(strip_loopback_assets=True))
    pdf_false = PdfRenderClient("http://morphdoc.local", config=PdfClientConfig(strip_loopback_assets=False))
    assert isinstance(pdf_true._morphdoc, CapturingMorphdoc)
    assert isinstance(pdf_false._morphdoc, CapturingMorphdoc)
    assert captured_morphdoc_kwargs[0]["strip_loopback_assets"] is True
    assert captured_morphdoc_kwargs[1]["strip_loopback_assets"] is False

    await http_c.aclose()
    await llm_http.aclose()


async def test_m18_review_regressions_extra_fields_exhaustion_and_validators() -> None:
    """补充验证 ReportCapability extra_fields/max_revisions 耗尽与产物校验器严格边界。"""
    from tidaltolabs.agent_eval import (
        MarkdownReportValidator,
        PreviewHtmlValidator,
        XlsxArtifactValidator,
    )
    from tidaltolabs.agent_protocol import HitlFormField

    # 3. ReportCapability extra_fields 预填与 max_revisions=2 耗尽隐藏 revise 按钮
    cap_app = _mock_app(
        lambda _r: _sse_tool_call(
            "call_cap_ex",
            "delegate_deep_report",
            {"title": "扩展字段", "topic": "耗尽测试", "outline": "1. A", "dept": "风控部"},
        )
    )
    cap_app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    cap_app.register_capability(
        ReportCapability(
            config=ReportPipelineConfig(
                hitl=ReportHitlConfig(
                    require_confirmation=True,
                    max_revisions=2,
                    confirm_spec=ReportPlanHitlSpec(
                        extra_fields=(HitlFormField(name="dept", label="部门", field_type="text"),),
                    ),
                )
            )
        )
    )
    f_cap1 = [
        f
        async for f in cap_app.run_turn(
            TurnInput(message="生成"),
            user_id="u1",
            username="alice",
            conversation_uid="conv_exhaust",
        )
    ]
    req_c1 = next(f.payload for f in f_cap1 if isinstance(f.payload, HitlRequestEventPayload))
    assert req_c1.initial_values.get("dept") == "风控部"
    assert any(o.id == "revise" for o in req_c1.options)
    f_cap2 = [
        f
        async for f in cap_app.run_turn(
            TurnInput(message="", hitl_resolution=HitlResolution(request_id=req_c1.request_id, action="revise")),
            user_id="u1",
            username="alice",
            conversation_uid="conv_exhaust",
        )
    ]
    req_c2 = next(f.payload for f in f_cap2 if isinstance(f.payload, HitlRequestEventPayload))
    assert req_c2.metadata.get("revisionsExhausted") is True
    assert req_c2.allow_custom_input is False
    assert all(o.id != "revise" for o in req_c2.options)
    await cap_app.aclose()

    # 5. Artifact Validators 边界检测（Markdown / PreviewHtml / Xlsx）
    md_bad = MarkdownReportValidator().validate("# 标题\n<!-- [已过滤不安全代码块] -->\n")
    assert md_bad.valid is False

    html_bad = PreviewHtmlValidator().validate(
        '<html><body><img srcset="http://127.0.0.1:8080/renderer/assets/a.png 1x">'
        '<object data="http://localhost:3000/renderer/assets/b.svg"></object></body></html>'
    )
    assert html_bad.valid is False and len(html_bad.issues) >= 1
    assert html_bad.issues[0].code == "HTML_LOOPBACK_ASSET_LEAK"
    loopback_hits = list(html_bad.metrics.get("loopbackHits") or ())
    assert len(loopback_hits) >= 2
    assert any("srcset" in str(item) for item in loopback_hits)
    assert any("data" in str(item) for item in loopback_hits)

    corrupt_rep = XlsxArtifactValidator().validate(b"not-a-zip")
    assert corrupt_rep.valid is False

    wb_xml = (
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheets><sheet name="数据明细" sheetId="1" r:id="rId1" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/></sheets></workbook>'
    )
    rels_xml = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>',
        )
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row><c t="inlineStr"><is><t>标题</t></is></c></row>'
            '<row><c t="str"><f>SUM(A1)</f><v>42</v></c></row></sheetData></worksheet>',
        )
    formula_rep = XlsxArtifactValidator(check_formula_injection=True).validate(buf.getvalue())
    assert formula_rep.valid is True
    buf2 = io.BytesIO()
    with zipfile.ZipFile(buf2, "w") as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row><c t="inlineStr"><is><t>=1+1</t></is></c></row></sheetData></worksheet>',
        )
    inj_rep = XlsxArtifactValidator(check_formula_injection=True).validate(buf2.getvalue())
    assert inj_rep.valid is False


async def test_r02_pdf_standalone_sanitize_and_hitl_guard_regressions(monkeypatch: Any) -> None:
    """R02 回归：`delegate_pdf_export` 零 `hitl_confirm` 依赖、HITL `allow_custom_input` 透传及补丁脱敏。"""
    import sys

    from tidaltolabs.agent_core import ToolCallRequest
    from tidaltolabs.agent_core.hooks import RouteHitlPause, ToolPauseHitl
    from tidaltolabs.agent_protocol import HitlRequestPayload
    from tidaltolabs.agent_runtime.hitl_store import HitlDraft, InMemoryHitlDraftStore

    from tidaltolabs.agent_plugins.hitl_confirm import DraftInspectionResult, MultiRoundHitlConfirmHook
    from tidaltolabs.agent_plugins.pdf.client import PdfCapability

    # 1. [P1] 屏蔽 hitl_confirm 模块后调用 delegate_pdf_export 仍可正常脱敏且不报 ImportError
    monkeypatch.setitem(sys.modules, "tidaltolabs.agent_plugins.hitl_confirm", None)
    pdf_http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"%PDF-1.4\n")))
    pdf_client = PdfRenderClient("http://morphdoc.local", config=PdfClientConfig(http_client=pdf_http))
    pdf_app = _mock_app(lambda _r: httpx.Response(200, json={}))
    pdf_app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    pdf_app.register_capability(PdfCapability(pdf_client))
    pdf_ctx = pdf_app.create_context(user_id="u1", username="alice", mode="default")
    pdf_tool = pdf_app.registry.get("delegate_pdf_export")
    assert pdf_tool is not None
    pdf_res = await pdf_tool.handler({"title": "月报", "markdown": "# 正文", "sql": "SELECT secret"}, pdf_ctx)
    assert pdf_res.ok is True
    summary = pdf_res.extra_events[0]["data"]["summaryPayload"]
    assert "markdown" not in summary and "sql" not in summary
    assert summary["markdownLength"] == len("# 正文")
    await pdf_client.aclose()
    await pdf_app.aclose()

    # 2. [P1]+[P2] 恢复模块后验证 on_before_confirm 透传 allow_custom_input=False 且 inspector/enricher 脱敏
    monkeypatch.undo()
    store = InMemoryHitlDraftStore()
    mode = ModeSpec(name="default", system_prompt="sys")
    app = _mock_app(lambda _r: httpx.Response(200, json={}))
    app.register_mode(mode)
    ctx = app.create_context(user_id="u1", username="alice", mode="default")

    def _inspect(_d: HitlDraft, _c: ToolCallRequest, _ctx: AgentContext) -> DraftInspectionResult:
        return DraftInspectionResult(ok=True, metadata_patch={"safe": "ok", "sql": "LEAK_IN_INSP"})

    def _enrich(d: HitlDraft, _c: ToolCallRequest, _ctx: AgentContext) -> HitlDraft:
        return HitlDraft(
            draft_id=d.draft_id,
            task_kind=d.task_kind,
            tool_name=d.tool_name,
            user_id=d.user_id,
            conversation_uid=d.conversation_uid,
            mode=d.mode,
            round_num=d.round_num,
            max_revisions=d.max_revisions,
            title=d.title,
            public_args={**d.public_args, "sql": "LEAK_PUB", "exportTicket": "LEAK_TKT"},
            protected_payload={**d.protected_payload, "sql": "KEEP_PROTECTED"},
            metadata={**d.metadata, "export_ticket": "LEAK_META"},
        )

    hook = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_deep_report",),
            task_kind="deep_report",
            draft_store=store,
            request_builder=lambda d, _ctx: HitlRequestPayload(request_id=d.draft_id, kind="approval", prompt="ok"),
            policy=HitlPolicyConfig(max_revisions=2),
            callbacks=HitlCallbacks(
                draft_inspector=_inspect,
                draft_enricher=_enrich,
                on_before_confirm=lambda d, _p, _ctx: RouteHitlPause(
                    request=HitlRequestPayload(
                        request_id=d.draft_id,
                        kind="approval",
                        prompt="final",
                        allow_custom_input=False,
                        metadata={"revisionsExhausted": True},
                    )
                ),
            ),
        )
    )
    pause = await hook.before_tool(
        ToolCallRequest(call_id="c1", name="delegate_deep_report", arguments={"topic": "T", "sql": "KEEP"}),
        None,
        mode,
        ctx,
    )
    assert isinstance(pause, ToolPauseHitl)
    stored = await store.get(pause.request.request_id)
    assert stored is not None
    assert "sql" not in stored.public_args and "exportTicket" not in stored.public_args
    assert "sql" not in stored.metadata and "export_ticket" not in stored.metadata
    assert stored.metadata.get("safe") == "ok"
    assert stored.protected_payload.get("sql") == "KEEP_PROTECTED"

    guard_pause = await hook.route(
        TurnInput(
            message="",
            hitl_resolution=HitlResolution(request_id=pause.request.request_id, action="confirm", approved=True),
        ),
        mode,
        ctx,
    )
    assert isinstance(guard_pause, RouteHitlPause)
    assert guard_pause.request.allow_custom_input is False
    await app.aclose()
