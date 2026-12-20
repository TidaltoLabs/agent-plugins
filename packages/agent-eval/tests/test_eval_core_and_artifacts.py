"""agent-eval 核心能力独立单元测试（零 agent-runtime / agent-plugins 依赖）。"""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    ArtifactResult,
    ModeSpec,
    RouteDispatchAsync,
    TurnInput,
)
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter, ModelSpec, ProviderConfig, RouterOptions, SlotBinding
from tidaltolabs.agent_protocol import (
    ArtifactRef,
    AsyncTaskRecord,
    TransitionRecord,
)

from tidaltolabs.agent_eval import (
    AsyncEvalCase,
    AsyncMultiTurnEvalRunner,
    DecisionTelemetryProbe,
    DecisionTraceCollector,
    EvalCase,
    EvalRuleEngine,
    GoldenEvalRunner,
    InProcessRuntimeEvalTransport,
    KernelBoundaryGuard,
    LlmReplyJudge,
    MarkdownReportValidator,
    PdfArtifactValidator,
    PreviewHtmlValidator,
    RemoteEvalConfig,
    RemoteHttpSseEvalTransport,
    RemoteSseEvalRunner,
    RemoteSseTransportConfig,
    XlsxArtifactValidator,
    case_result_to_rule_turn,
    load_async_eval_cases,
    suite_report_to_baseline,
    summarize_trace_events,
)


def _sse_body(chunks: list[dict[str, object]]) -> httpx.Response:
    lines = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    return httpx.Response(200, text="".join(lines), headers={"content-type": "text/event-stream"})


def _make_app(handler: Any) -> AgentRuntimeApp:
    router = LlmRouter(
        LlmKitConfig(
            providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
            models={"p/c": ModelSpec(id="p/c", provider="p", model_name="c", kind="chat", api="openai-completions")},
            slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/c")},
        ),
        options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))),
    )
    return AgentRuntimeApp(llm=router)


class _MockArtifactStore:
    """实现 EvalArtifactStorePort 的内存轻量替身。"""

    def __init__(self) -> None:
        self.by_key: dict[str, bytes] = {}

    def put(self, key: str, data: bytes) -> None:
        self.by_key[key] = data

    async def read_bytes(self, storage_key: str, *, expected_owner_id: str | None = None) -> tuple[Any, bytes]:
        _ = expected_owner_id
        return None, self.by_key[storage_key]

    async def delete(self, storage_key: str) -> bool:
        return self.by_key.pop(storage_key, None) is not None


@dataclass
class _MockJobManager:
    """实现 EvalJobManagerPort 的内存轻量替身（用于不引入 agent-runtime 的独立测试）。"""

    artifacts: _MockArtifactStore
    records: dict[str, AsyncTaskRecord] = field(default_factory=dict)

    async def submit(
        self,
        *,
        handler: Any,
        task_type: str,
        title: str,
        payload: dict[str, Any],
        ctx: Any,
        task_uid: str | None = None,
        emit_created_event: bool = True,
    ) -> AsyncTaskRecord:
        _ = emit_created_event
        uid = task_uid or "tsk_mock"
        raw = await handler.run(uid, payload, ctx, lambda _s, _p, _m: _noop_async())
        storage_key = f"mock/{uid}.xlsx"
        bio = io.BytesIO()
        with zipfile.ZipFile(bio, "w") as zf:
            zf.writestr("xl/workbook.xml", '<workbook><sheets><sheet name="数据明细" sheetId="1"/></sheets></workbook>')
            zf.writestr("xl/sharedStrings.xml", "<sst><si><t>标题</t></si><si><t>'ok</t></si></sst>")
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<worksheet><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row>'
                '<row r="2"><c r="A2" t="s"><v>1</v></c></row></sheetData></worksheet>',
            )
        self.artifacts.put(storage_key, bio.getvalue())
        rec = AsyncTaskRecord(
            task_uid=uid,
            conversation_uid=ctx.conversation_uid,
            owner_id=str(ctx.user_id),
            task_type=task_type,
            title=title,
            status="succeeded",
            artifact=ArtifactRef(
                artifact_uid=uid,
                filename=f"{uid}.xlsx",
                mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                storage_key=storage_key,
                size_bytes=len(bio.getvalue()),
            ),
            summary_payload=dict(raw or {}) if isinstance(raw, dict) else {},
        )
        self.records[uid] = rec
        return rec

    async def wait_for(self, task_uid: str) -> AsyncTaskRecord | None:
        return self.records.get(task_uid)


class _MockTaskLedger:
    """实现 EvalTaskLedgerPort 的内存轻量替身。"""

    def __init__(self, records: dict[str, AsyncTaskRecord]) -> None:
        self._records = records

    async def get_task(self, task_uid: str) -> AsyncTaskRecord | None:
        return self._records.get(task_uid) or AsyncTaskRecord(
            task_uid=task_uid,
            conversation_uid="c_ledger",
            owner_id="eval_async",
            task_type="excel_export",
            title="导出",
            status="succeeded",
        )


class _DummyExecutor:
    task_kind = "excel_export"

    async def run(
        self,
        task_uid: str,
        payload: dict[str, Any],
        ctx: AgentContext,
        progress: Callable[[str, int, str], Awaitable[None]],
    ) -> ArtifactResult:
        _ = (task_uid, payload, ctx)
        await progress("running", 50, "生成中")
        return ArtifactResult(
            filename=f"{task_uid}.xlsx",
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            content=b"ok",
            summary_payload={"rows": 1},
        )


async def _noop_async() -> None:
    return None


class _DispatchRouteHook:
    order: int = 10

    async def route(self, _turn: TurnInput, _mode: ModeSpec, _ctx: AgentContext) -> RouteDispatchAsync:
        return RouteDispatchAsync(
            task_kind="excel_export",
            payload={"a": 1},
            immediate_reply="正在后台导出。",
        )


def test_artifact_validators_and_edge_cases(tmp_path: Path) -> None:
    """覆盖 Xlsx / Markdown / PDF / PreviewHtml 体检器全校验路径与边界情况。"""

    def _make_mini_xlsx(cell_str: str, *, include_extra_sheet: bool = False) -> bytes:
        bio = io.BytesIO()
        with zipfile.ZipFile(bio, "w") as zf:
            sheets = '<sheet name="数据明细" sheetId="1"/>'
            if include_extra_sheet:
                sheets += '<sheet name="覆盖率" sheetId="2"/>'
            zf.writestr("xl/workbook.xml", f"<workbook><sheets>{sheets}</sheets></workbook>")
            zf.writestr("xl/sharedStrings.xml", f"<sst><si><t>标题</t></si><si><t>{cell_str}</t></si></sst>")
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<worksheet><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row>'
                '<row r="2"><c r="A2" t="s"><v>1</v></c></row></sheetData></worksheet>',
            )
        return bio.getvalue()

    bad_rep = XlsxArtifactValidator(expected_sheets=("数据明细", "缺失页"), min_data_rows=5).validate(
        _make_mini_xlsx("=CMD()")
    )
    codes = {i.code for i in bad_rep.issues}
    assert "XLSX_UNESCAPED_FORMULA" in codes and "XLSX_MISSING_SHEET" in codes and "XLSX_TOO_FEW_ROWS" in codes
    assert not XlsxArtifactValidator().validate(b"not-a-zip").valid

    ok_xlsx = _make_mini_xlsx("'=CMD()", include_extra_sheet=True)
    ok_path = tmp_path / "ok.xlsx"
    ok_path.write_bytes(ok_xlsx)
    ok_rep = XlsxArtifactValidator(expected_sheets=("数据明细", "覆盖率"), min_data_rows=1).validate(ok_path)
    assert ok_rep.valid and ok_rep.metrics["primarySheetDataRows"] == 1

    # Markdown validator
    md_bad = MarkdownReportValidator(
        min_headings=2,
        min_echarts=1,
        min_mermaid=1,
        required_substrings=("结论",),
        forbidden_substrings=("TODO",),
    ).validate("# 仅一节\n\nTODO\n\n```echarts\nversion: 1\n")
    md_codes = {i.code for i in md_bad.issues}
    assert {"MD_UNCLOSED_FENCE", "MD_FORBIDDEN_TEXT", "MD_MISSING_TEXT", "MD_TOO_FEW_HEADINGS"}.issubset(md_codes)
    md_ok = MarkdownReportValidator(min_headings=1, min_mermaid=1, required_substrings=("总结",)).validate(
        "# 总结\n\n正文内容完整。\n\n```mermaid\ngraph TD;\nA-->B;\n```\n"
    )
    assert md_ok.valid

    # PDF validator
    assert not PdfArtifactValidator(min_bytes=10, min_pages=1).validate(b"not-a-pdf").valid
    assert not PdfArtifactValidator(min_bytes=1000).validate(b"%PDF-1.4\n%%EOF").valid
    pdf_ok = PdfArtifactValidator(min_bytes=16, min_pages=2).validate(
        b"%PDF-1.4\n/Type /Pages\n/Type /Page\n/Type /Page\n%%EOF\n"
    )
    assert pdf_ok.valid and pdf_ok.metrics["estimatedPageCount"] == 2

    # Preview HTML
    assert not PreviewHtmlValidator().validate('<html><script src="http://127.0.0.1:8080/a.js"></script></html>').valid
    assert PreviewHtmlValidator(required_substrings=("报告",)).validate("<html><body>完整报告内容</body></html>").valid
    assert not PreviewHtmlValidator(required_substrings=("必含标题",)).validate("<html><body>内容</body></html>").valid


async def test_boundary_guard_and_trace_collector(tmp_path: Path) -> None:
    """覆盖 KernelBoundaryGuard AST 扫描与 DecisionTraceCollector 采集/折叠/过滤。"""
    src_dir = tmp_path / "kernel"
    src_dir.mkdir()
    (src_dir / "__init__.py").write_text('BIZ = "tool_secret"\n', encoding="utf-8")
    (src_dir / "clean.py").write_text(
        '"""doc ignore tool_secret"""\nSIDE_LIST = ["tool_secret"]\nSIDE_FS = frozenset({"tool_secret"})\n',
        encoding="utf-8",
    )
    (src_dir / "leak.py").write_text(
        'P = "tool_"\nNAME = "tool_" + "secret"\nFSTR = f"{\'tool_\'}{\'secret\'}"\n'
        'PROMPT = "请调用 tool_secret 完成任务"\ndef run() -> str:\n    return "tool_secret"\n',
        encoding="utf-8",
    )
    guard = KernelBoundaryGuard(
        tool_names=("tool_secret",),
        allowed_exceptions={("clean.py", "tool_secret"): "兼容"},
        check_substring_in_prompts=True,
    )
    rep = guard.scan_directory(src_dir)
    assert not rep.ok and any("leak.py" in v.module for v in rep.violations)
    assert guard.scan_directory(tmp_path / "no_dir").scanned_files == 0

    collector = DecisionTraceCollector(max_runs=2, max_events_per_run=5)
    ev1 = collector.emit("r1", "step", x=1)
    ev2 = collector.emit("r1", "step", x=1)
    assert ev1 is ev2 and ev2.count == 2
    collector.branch("r1", "工具范围扩展", "project")
    collector.emit("r1", "sub_ev", isSubagent=True, subagentId="sub_a")
    collector.emit("r2", "other")
    collector.emit("r3", "evict_r1")
    assert collector.get_events("r1") == []

    collector.branch("r4", "路由", "direct")
    collector.emit(
        "r4", "phase_transition", isSubagent=True, subagentId="s1", fromPhase="reconcile", toPhase="call_llm"
    )
    assert len(collector.get_events("r4", main_only=True)) == 1
    assert len(collector.get_events("r4", subagent_id="s1")) == 1
    view = collector.to_trace_view("r4")
    assert view.branches["路由"] == ("direct",)
    summary = summarize_trace_events(collector.get_events("r4"))
    assert len(summary) == 2

    sub_ctx = SimpleNamespace(run_id="r_sub_ctx", subagent_id="sub_from_ctx", metadata={})
    sub_spec = SimpleNamespace(profile=SimpleNamespace(is_subagent=True))
    await collector.on_transition(
        TransitionRecord(from_phase="reconcile", to_phase="call_llm", step=1, reason="sub_step"),
        SimpleNamespace(ctx=sub_ctx, spec=sub_spec),  # type: ignore[arg-type]
    )
    assert len(collector.get_events("r_sub_ctx", subagent_id="sub_from_ctx")) == 1
    collector.clear("r4")
    collector.clear()


async def test_golden_and_remote_runners_and_telemetry() -> None:
    """覆盖 GoldenEvalRunner、RemoteSseEvalRunner、DecisionTelemetryProbe 与 baseline 转化。"""

    def handler(req: httpx.Request) -> httpx.Response:
        _ = req
        return _sse_body(
            [
                {"choices": [{"delta": {"content": "核心指标增长 12%。"}}]},
                {
                    "choices": [{"delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cached_tokens": 50},
                },
            ]
        )

    app = _make_app(handler)
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    collector = DecisionTraceCollector()
    probe = DecisionTelemetryProbe()
    _ = (collector, probe)

    async def fake_judge(_msgs: list[dict[str, str]]) -> str:
        return json.dumps({"accuracy": 5, "completeness": 5, "clarity": 5, "reason": "ok"})

    judge = LlmReplyJudge(fake_judge, judge_model="mock-judge")
    runner = GoldenEvalRunner(app, rule_engine=EvalRuleEngine(), judge=judge, concurrency=2)
    suite = await runner.run(
        [
            EvalCase(
                case_id="c_pass",
                prompt="分析指标",
                expected_substrings=("核心指标",),
                forbidden_substrings=("报错",),
                expected_events=("done",),
            ),
            EvalCase(
                case_id="c_fail",
                prompt="分析指标",
                expected_substrings=("不存在字段",),
            ),
        ]
    )
    assert suite.total == 2 and suite.passed == 1 and suite.failed == 1
    rule_turn = case_result_to_rule_turn(suite.results[0])
    assert "核心指标" in rule_turn.reply
    baseline = suite_report_to_baseline(suite, suite="core_suite", model="mock-model")
    assert baseline["schema"] == 1
    assert "c_pass" in suite.to_markdown() and "c_fail" in suite.to_markdown()
    await app.aclose()

    async def sse_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/chat":
            body = (
                'event: phase_changed\ndata: {"seq": 1, "fromPhase": "ingress", "toPhase": "call_llm"}\n\n'
                'event: step_start\ndata: {"seq": 2, "stepId": "s1", "toolName": "query_x", '
                '"title": "查询X", "argsSummary": {"k": 1}}\n\n'
                'event: step_end\ndata: {"seq": 3, "stepId": "s1", "status": "ok", "latencyMs": 12, '
                '"summary": "done"}\n\n'
                'event: hitl_request\ndata: {"seq": 4, "requestId": "req_1", "kind": "approval", '
                '"prompt": "请确认", "toolName": "query_x"}\n\n'
                'event: content_delta\ndata: {"seq": 5, "delta": "远端结果"}\n\n'
                'event: done\ndata: {"seq": 6, "finishReason": "stop", '
                '"usage": {"promptTokens": 10, "completionTokens": 4, "cachedTokens": 5}}\n\n'
            )
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(sse_handler)) as cli:
        r_runner = RemoteSseEvalRunner(
            "http://remote.eval",
            transport_config=RemoteSseTransportConfig(stream_path="/chat", http_client=cli),
            config=RemoteEvalConfig(rule_engine=EvalRuleEngine(), judge=judge),
        )
        rep = await r_runner.run([EvalCase(case_id="rem1", prompt="hi", expected_substrings=("远端结果",))])
        assert rep.passed == 1 and rep.cache_hit_pct == 50.0
        assert rep.results[0].pending_confirm is not None
        rep_err = await r_runner.run([EvalCase(case_id="rem_err", prompt="hi")])
        assert rep_err.passed == 1


async def test_async_eval_runner_inprocess_and_remote_mocked(tmp_path: Path) -> None:
    """使用零 runtime 依赖 Mock 端口测试 AsyncMultiTurnEvalRunner（InProcess + Remote + YAML）。"""
    yml = tmp_path / "case.yaml"
    yml.write_text(
        "case_id: yaml_1\nturns:\n  - 导出报表\nexpect_task_kind: excel_export\n",
        encoding="utf-8",
    )
    loaded = load_async_eval_cases(tmp_path)
    assert len(loaded) == 1 and loaded[0].case_id == "yaml_1"

    app = _make_app(lambda _r: _sse_body([{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]))
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    app.register_executor(_DummyExecutor())
    app.register_hook(_DispatchRouteHook())

    artifacts = _MockArtifactStore()
    mgr = _MockJobManager(artifacts=artifacts)
    transport = InProcessRuntimeEvalTransport(
        app,
        job_manager=mgr,
        artifact_store=artifacts,
        leak_detector=lambda _c, r: r.storage_key is not None and r.storage_key in artifacts.by_key,
    )
    runner = AsyncMultiTurnEvalRunner(transport, concurrency=1)
    suite = await runner.run(
        [
            AsyncEvalCase(
                case_id="async_ok",
                turns=("导出",),
                expect_task_kind="excel_export",
                artifact_validator=XlsxArtifactValidator(expected_sheets=("数据明细",), min_data_rows=1),
                cleanup_after=True,
            )
        ]
    )
    assert suite.passed == 1 and suite.results[0].cleanup_verified is True
    assert suite.to_eval_suite_report().pass_rate_pct == 100.0

    ledger_transport = InProcessRuntimeEvalTransport(
        app,
        task_ledger=_MockTaskLedger(mgr.records),
        artifact_store=artifacts,
    )
    suite2 = await AsyncMultiTurnEvalRunner(ledger_transport).run(
        [AsyncEvalCase(case_id="ledger_only", turns=("导出",), expect_task_kind="excel_export")]
    )
    assert suite2.passed == 1
    await app.aclose()

    def r_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/runs/stream":
            payload = json.loads(req.content.decode("utf-8"))
            if not payload.get("hitlResolution") and payload.get("message") == "need_hitl":
                hitl_body = (
                    'event: hitl_request\ndata: {"seq": 1, "requestId": "rh_1", '
                    '"kind": "approval", "prompt": "确认导出", "toolName": "pdf_export"}\n\n'
                    'event: done\ndata: {"seq": 2, "finishReason": "hitl_paused"}\n\n'
                )
                return httpx.Response(200, text=hitl_body, headers={"content-type": "text/event-stream"})
            body = (
                'event: phase_changed\ndata: {"seq": 1, "fromPhase": "ingress", "toPhase": "call_llm"}\n\n'
                'event: step_start\ndata: {"seq": 2, "stepId": "st1", "toolName": "pdf_export", '
                '"title": "导出"}\n\n'
                'event: step_end\ndata: {"seq": 3, "stepId": "st1", "status": "ok", "latencyMs": 5, '
                '"summary": "ok"}\n\n'
                'event: content_delta\ndata: {"seq": 4, "delta": "完成"}\n\n'
                'event: async_task_created\ndata: {"seq": 5, "taskUid": "tsk_r", '
                '"taskType": "pdf", "title": "P", "status": "queued"}\n\n'
                'event: done\ndata: {"seq": 6, "finishReason": "stop", '
                '"usage": {"promptTokens": 10, "completionTokens": 2, "cachedTokens": 5}}\n\n'
            )
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
        if req.url.path == "/tasks/tsk_r":
            if req.headers.get("x-timeout") == "1":
                return httpx.Response(200, json={"status": "running"})
            return httpx.Response(
                200,
                json={"status": "succeeded", "artifact": {"storageKey": "a.pdf", "filename": "a.pdf"}},
            )
        if req.url.path == "/artifacts/a.pdf":
            return httpx.Response(200, content=b"%PDF-1.4\n/Type /Page\n%%EOF\n" + b"0" * 64)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(r_handler)) as cli:
        rt_ok = RemoteHttpSseEvalTransport(
            "http://r.local", config=RemoteSseTransportConfig(http_client=cli, poll_interval_seconds=0.01)
        )
        res_ok = await AsyncMultiTurnEvalRunner(rt_ok).run(
            [
                AsyncEvalCase(
                    case_id="r_ok",
                    turns=("need_hitl",),
                    hitl_responses=({"action": "confirm", "approved": True},),
                    expect_task_kind="pdf",
                    artifact_validator=PdfArtifactValidator(min_bytes=16, min_pages=1),
                )
            ]
        )
        assert res_ok.passed == 1 and res_ok.results[0].hitl_rounds == 1

        rt_to = RemoteHttpSseEvalTransport(
            "http://r.local",
            config=RemoteSseTransportConfig(
                headers={"x-timeout": "1"},
                http_client=cli,
                poll_interval_seconds=0.02,
                leak_detector=lambda _c, _r: "leak",
            ),
        )
        res_to = await AsyncMultiTurnEvalRunner(rt_to).run(
            [AsyncEvalCase(case_id="r_to", turns=("p",), timeout_seconds=0.05, cleanup_after=True)]
        )
        assert res_to.failed == 1


def test_xlsx_validator_rc2_formula_element_rels_and_numeric_values() -> None:
    """验证 XlsxArtifactValidator 危险 <f> 拦截、reject_formula_elements 开关、rels 映射与纯数字 <v> 匹配。"""
    import io
    import zipfile

    from tidaltolabs.agent_eval.artifacts import XlsxArtifactValidator

    def _build_xlsx(formula_text: str, rel_target: str = "worksheets/sheet2.xml") -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "xl/workbook.xml",
                '<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                '<sheets><sheet name="Summary" sheetId="1" r:id="rId2"/></sheets></workbook>',
            )
            zf.writestr(
                "xl/_rels/workbook.xml.rels",
                '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rId2" Target="{rel_target}"/></Relationships>',
            )
            zf.writestr(
                "xl/worksheets/sheet2.xml",
                '<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                "<sheetData>"
                '<row r="1"><c r="A1" t="inlineStr"><is><t>amount</t></is></c></row>'
                f'<row r="2"><c r="A2"><f>{formula_text}</f><v>98765</v></c></row>'
                "</sheetData></worksheet>",
            )
        return buf.getvalue()

    # 1. 合法计算公式 SUM(1,2)：默认放行且记录 formulaCellCount；显式全禁模式则拦截
    safe_raw = _build_xlsx("SUM(1,2)")
    safe_rep = XlsxArtifactValidator(
        expected_sheets=("Summary",),
        min_data_rows=1,
        check_formula_injection=True,
        required_substrings=("98765",),
    ).validate(safe_raw)
    assert safe_rep.valid is True
    assert safe_rep.metrics["primarySheetDataRows"] == 1
    assert safe_rep.metrics["formulaCellCount"] == 1
    assert not any(it.code == "XLSX_MISSING_TEXT" for it in safe_rep.issues)

    strict_rep = XlsxArtifactValidator(reject_formula_elements=True).validate(safe_raw)
    assert strict_rep.valid is False
    assert any(it.code == "XLSX_UNESCAPED_FORMULA" for it in strict_rep.issues)

    # 2. 危险外联/命令执行公式（含 ./ 相对路径规范化）：默认模式直接拦截
    for bad_formula in (
        'WEBSERVICE("http://evil")',
        "cmd|'/C calc'!A0",
        'DDE("cmd";"/C calc";"!A0")',
        'RTD("progid","","cmd")',
        'REGISTER("kernel32","WinExec","JJJ")',
        'SQL.REQUEST("conn")',
        'CMD "/C calc"!A0',
    ):
        bad_rep = XlsxArtifactValidator(check_formula_injection=True).validate(
            _build_xlsx(bad_formula, rel_target="./worksheets/sheet2.xml")
        )
        assert bad_rep.valid is False, f"应拦截危险公式: {bad_formula}"
        assert any(it.code == "XLSX_UNESCAPED_FORMULA" for it in bad_rep.issues)


@pytest.mark.asyncio
async def test_remote_sse_eval_runner_transport_injection_and_mutual_exclusion() -> None:
    """验证 RemoteSseEvalRunner 支持外部注入 transport（且不误关）以及互斥参数校验。"""
    from unittest.mock import AsyncMock

    transport = RemoteHttpSseEvalTransport("http://eval.local")
    transport_aclose = AsyncMock(wraps=transport.aclose)
    object.__setattr__(transport, "aclose", transport_aclose)

    runner = RemoteSseEvalRunner(transport=transport)
    await runner.aclose()
    assert transport_aclose.await_count == 0
    await transport.aclose()

    with pytest.raises(ValueError, match="必须且只能传入"):
        RemoteSseEvalRunner()
    with pytest.raises(ValueError, match="必须且只能传入"):
        RemoteSseEvalRunner("http://eval.local", transport=transport)
