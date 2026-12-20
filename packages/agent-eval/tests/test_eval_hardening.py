"""agent-eval C75 安全与正确性加固专项测试。"""

from __future__ import annotations

import ast
import io
import struct
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from tidaltolabs.agent_protocol import TERMINAL_TURN_PHASES, TransitionRecord

from tidaltolabs.agent_eval import (
    AsyncEvalCase,
    AsyncEvalResult,
    AsyncMultiTurnEvalRunner,
    DecisionTraceCollector,
    EvalCase,
    EvalCaseResult,
    RemoteHttpSseEvalTransport,
    RemoteSseEvalRunner,
    RemoteSseTransportConfig,
    XlsxArtifactValidator,
    percentile_value,
    scan_branch_calls_ast,
)
from tidaltolabs.agent_eval._http_sse import format_url_path
from tidaltolabs.agent_eval.artifacts import _is_formula_injection_text, _read_zip_member_bounded, _ZipBombError
from tidaltolabs.agent_eval.runner import _build_suite_report

_PKG_ROOT = Path(__file__).resolve().parents[1]
_SRC_ROOT = _PKG_ROOT / "src" / "tidaltolabs" / "agent_eval"


def _make_xlsx_with_cell(cell_text: str) -> bytes:
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w") as zf:
        zf.writestr("xl/workbook.xml", '<workbook><sheets><sheet name="S1" sheetId="1"/></sheets></workbook>')
        zf.writestr("xl/sharedStrings.xml", f"<sst><si><t>{cell_text}</t></si></sst>")
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData></worksheet>',
        )
    return bio.getvalue()


def _build_forged_size_zip_bytes(member_name: str, payload: bytes, forged_file_size: int) -> bytes:
    """构造 ZIP 本地头与中央目录均伪造 `file_size` 的真实高压缩比 deflate 归档。"""
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", '<workbook><sheets><sheet name="S1" sheetId="1"/></sheets></workbook>')
        zf.writestr(member_name, payload)
    raw = bytearray(bio.getvalue())

    real_size_le = struct.pack("<I", len(payload))
    forged_size_le = struct.pack("<I", forged_file_size)

    # 精确篡改目标成员的本地头（offset 22..26）与中央目录（offset 24..28）uncompressed size 字段
    name_bytes = member_name.encode("utf-8")
    lfn_pos = raw.find(b"PK\x03\x04")
    while lfn_pos != -1:
        fn_len = struct.unpack_from("<H", raw, lfn_pos + 26)[0]
        fn = bytes(raw[lfn_pos + 30 : lfn_pos + 30 + fn_len])
        if fn == name_bytes and raw[lfn_pos + 22 : lfn_pos + 26] == real_size_le:
            raw[lfn_pos + 22 : lfn_pos + 26] = forged_size_le
            break
        lfn_pos = raw.find(b"PK\x03\x04", lfn_pos + 4)

    cd_pos = raw.find(b"PK\x01\x02")
    while cd_pos != -1:
        fn_len = struct.unpack_from("<H", raw, cd_pos + 28)[0]
        fn = bytes(raw[cd_pos + 46 : cd_pos + 46 + fn_len])
        if fn == name_bytes and raw[cd_pos + 24 : cd_pos + 28] == real_size_le:
            raw[cd_pos + 24 : cd_pos + 28] = forged_size_le
            break
        cd_pos = raw.find(b"PK\x01\x02", cd_pos + 4)

    return bytes(raw)


@pytest.mark.asyncio
async def test_p95_unified_across_all_three_runners() -> None:
    """验证 Golden/RemoteSse/AsyncMultiTurn 三处 P95 均统一为 nearest-rank 公式。"""
    latencies = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110, 120, 130, 140, 150, 160, 170, 180, 190, 200]
    expected_p95 = int(round(percentile_value(latencies, 95)))
    assert expected_p95 == 190

    eval_results = [
        EvalCaseResult(
            case_id=f"c_{i}",
            passed=True,
            latency_ms=ms,
            finish_reason="stop",
            events=("done",),
            response_text="ok",
        )
        for i, ms in enumerate(latencies)
    ]
    suite_report = _build_suite_report(eval_results)
    assert suite_report.p95_latency_ms == expected_p95

    class _FakeTransport:
        def __init__(self, items: list[int]) -> None:
            self._items = iter(items)

        async def execute_case(self, case: AsyncEvalCase) -> AsyncEvalResult:
            ms = next(self._items)
            return AsyncEvalResult(
                case_id=case.case_id,
                passed=True,
                latency_ms=ms,
                turns_executed=1,
                hitl_rounds=0,
                events=("done",),
                response_text="ok",
            )

    async_runner = AsyncMultiTurnEvalRunner(_FakeTransport(latencies), concurrency=1)
    async_cases = [AsyncEvalCase(case_id=f"a_{i}", turns=("hi",)) for i in range(len(latencies))]
    async_report = await async_runner.run(async_cases)
    assert async_report.p95_latency_ms == expected_p95

    # 验证单元素/双元素场景下三处均严格等于 nearest-rank（而非 int(N*0.95) 偏大或偏小）
    for sample in ([42], [10, 500], [1, 2, 3, 4, 5]):
        exp = int(round(percentile_value(sample, 95)))
        sr = _build_suite_report(
            [
                EvalCaseResult(
                    case_id=f"s_{i}",
                    passed=True,
                    latency_ms=ms,
                    finish_reason="stop",
                    events=("done",),
                    response_text="ok",
                )
                for i, ms in enumerate(sample)
            ]
        )
        ar = await AsyncMultiTurnEvalRunner(_FakeTransport(sample), concurrency=1).run(
            [AsyncEvalCase(case_id=f"sa_{i}", turns=("hi",)) for i in range(len(sample))]
        )
        assert sr.p95_latency_ms == exp
        assert ar.p95_latency_ms == exp


def test_xlsx_zip_bomb_and_forged_header_and_entry_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证真实高压缩比 Zip Bomb、伪造 zip header（绕过预检后由分块流读兜底）及条目数超限均返回 XLSX_ZIP_BOMB。"""
    # 1. 真实高压缩比 Zip Bomb（声明与真实解压均超出上限）
    bomb_payload = b"<sst>" + (b"<si><t>AAAA</t></si>" * 4000) + b"</sst>"
    bomb_bio = io.BytesIO()
    with zipfile.ZipFile(bomb_bio, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", '<workbook><sheets><sheet name="S1" sheetId="1"/></sheets></workbook>')
        zf.writestr("xl/sharedStrings.xml", bomb_payload)
    bomb_bytes = bomb_bio.getvalue()
    assert len(bomb_bytes) < 4096
    rep_real = XlsxArtifactValidator(max_uncompressed_bytes=4096).validate(bomb_bytes)
    assert not rep_real.valid
    assert any(i.code == "XLSX_ZIP_BOMB" for i in rep_real.issues)

    # 2. 伪造中央目录与本地头 file_size=10（CPython 层直接因 CRC 不匹配拒绝，不发生解压放大）
    forged_zip = _build_forged_size_zip_bytes("xl/sharedStrings.xml", bomb_payload, forged_file_size=10)
    with zipfile.ZipFile(io.BytesIO(forged_zip)) as zf:
        assert zf.getinfo("xl/sharedStrings.xml").file_size == 10
    rep_raw_forged = XlsxArtifactValidator(max_uncompressed_bytes=4096).validate(forged_zip)
    assert not rep_raw_forged.valid

    # 3. 模拟绕过解压前声称大小预检（infolist 伪造为 0），验证分块流读真实解压封顶仍报 XLSX_ZIP_BOMB
    orig_infolist = zipfile.ZipFile.infolist

    def _spoofed_infolist(self: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
        infos = orig_infolist(self)
        spoofed: list[zipfile.ZipInfo] = []
        for info in infos:
            clone = zipfile.ZipInfo(filename=info.filename)
            clone.file_size = 0
            spoofed.append(clone)
        return spoofed

    with monkeypatch.context() as mp:
        mp.setattr(zipfile.ZipFile, "infolist", _spoofed_infolist)
        rep_spoofed = XlsxArtifactValidator(max_uncompressed_bytes=4096).validate(bomb_bytes)
    assert not rep_spoofed.valid
    assert any(i.code == "XLSX_ZIP_BOMB" for i in rep_spoofed.issues)

    # 4. 直接验证 _read_zip_member_bounded 负数剩余预算与超限阻断
    with zipfile.ZipFile(io.BytesIO(bomb_bytes)) as zf:
        with pytest.raises(_ZipBombError):
            _read_zip_member_bounded(zf, "xl/sharedStrings.xml", -1)
        with pytest.raises(_ZipBombError):
            _read_zip_member_bounded(zf, "xl/sharedStrings.xml", 128)

    # 5. 条目数超过 max_entries 拦截
    many_bio = io.BytesIO()
    with zipfile.ZipFile(many_bio, "w") as zf:
        zf.writestr("xl/workbook.xml", '<workbook><sheets><sheet name="S1" sheetId="1"/></sheets></workbook>')
        for idx in range(5):
            zf.writestr(f"xl/extra_{idx}.xml", "<x/>")
    rep_entries = XlsxArtifactValidator(max_entries=3).validate(many_bio.getvalue())
    assert not rep_entries.valid
    assert any(i.code == "XLSX_ZIP_BOMB" for i in rep_entries.issues)


def test_xlsx_formula_injection_leading_whitespace_and_newline() -> None:
    """验证公式注入检测覆盖前导空白、换行与制表符包裹变体，且放行已转义单引号前缀。"""
    validator = XlsxArtifactValidator(check_formula_injection=True)
    for dangerous in (" =CMD|'/C calc'!A0", "\n=1+1", "\t+1", "\r=1+1", " \u00a0@SUM(1,2)"):
        rep = validator.validate(_make_xlsx_with_cell(dangerous))
        assert not rep.valid, f"应拦截公式注入: {dangerous!r}"
        assert any(i.code == "XLSX_UNESCAPED_FORMULA" for i in rep.issues)

    # XML 1.0 规范禁止原始 \x0b / \x0c 控制字符，单独验证字符级检测函数同样覆盖
    assert _is_formula_injection_text("\x0b-2+3") is True
    assert _is_formula_injection_text("\x0c=1+1") is True
    assert _is_formula_injection_text("") is False
    assert _is_formula_injection_text("'=CMD()") is False

    safe_rep = validator.validate(_make_xlsx_with_cell("'=CMD()"))
    assert safe_rep.valid


@pytest.mark.asyncio
async def test_url_path_quoting_prevents_traversal_injection() -> None:
    """验证 format_url_path 与两个远端执行器均对路径参数进行 percent-encoding 防 `../` 注入。"""
    assert format_url_path("/runs/{run_id}/stream", run_id="../admin?x=1#y") == "/runs/..%2Fadmin%3Fx%3D1%23y/stream"
    assert format_url_path("/runs/{{v1}}") == "/runs/{v1}"

    raw_paths: list[bytes] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        raw_paths.append(req.url.raw_path)
        if req.method == "POST" and req.url.path == "/api/runs":
            return httpx.Response(200, json={"runId": "../secret"})
        if req.method == "GET" and b"..%2Fsecret" in req.url.raw_path:
            sse = (
                "event: async_task_created\n"
                'data: {"seq":1,"taskUid":"t/../evil","taskType":"pdf","title":"T","status":"queued"}\n\n'
                'event: done\ndata: {"seq":2,"finishReason":"stop"}\n\n'
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        if req.method == "GET" and b"t%2F..%2Fevil" in req.url.raw_path:
            return httpx.Response(
                200,
                json={"status": "succeeded", "artifact": {"storageKey": "../etc/passwd"}},
            )
        if req.method == "GET" and b"..%2Fetc%2Fpasswd" in req.url.raw_path:
            return httpx.Response(200, content=b"SAFE")
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as cli:
        runner = RemoteSseEvalRunner(
            "https://eval.local",
            transport_config=RemoteSseTransportConfig(
                http_client=cli, start_run_path="/api/runs", stream_run_path="/api/runs/{run_id}/stream"
            ),
        )
        rep = await runner.run([EvalCase(case_id="q1", prompt="hi")])
        assert rep.passed == 1

        transport = RemoteHttpSseEvalTransport(
            "https://eval.local",
            config=RemoteSseTransportConfig(
                http_client=cli,
                start_run_path="/api/runs",
                stream_run_path="/api/runs/{run_id}/stream",
                task_status_path="/api/tasks/{task_uid}",
                artifact_download_path="/api/artifacts/{storage_key}",
                poll_interval_seconds=0.01,
            ),
        )
        res = await transport.execute_case(AsyncEvalCase(case_id="q2", turns=("hi",)))
        assert res.passed is True
        assert res.artifact_bytes == b"SAFE"

    assert any(p == b"/api/runs/..%2Fsecret/stream" for p in raw_paths)
    assert any(p == b"/api/tasks/t%2F..%2Fevil" for p in raw_paths)
    assert any(p == b"/api/artifacts/..%2Fetc%2Fpasswd" for p in raw_paths)


def test_coverage_scan_branch_calls_multiple_object_names(tmp_path: Path) -> None:
    """验证 scan_branch_calls_ast 支持 `object_name` 传入字符串集合，且不再提示过时 extras 文案。"""
    (tmp_path / "sample.py").write_text(
        "def f(trace, collector, other):\n"
        '    trace.branch("b_trace", took="a")\n'
        '    collector.branch("r1", "b_collector", "b")\n'
        '    self.collector.branch("r2", "b_self_collector", "c")\n'
        '    other.branch("ignored", took="d")\n',
        encoding="utf-8",
    )
    found, dyn = scan_branch_calls_ast(tmp_path, object_name=("trace", "collector"))
    assert set(found) == {"b_trace", "b_collector", "b_self_collector"}
    assert "ignored" not in found
    assert dyn == []

    coverage_src = (_SRC_ROOT / "coverage.py").read_text(encoding="utf-8")
    assert "agent-plugins[eval]" not in coverage_src


@pytest.mark.asyncio
async def test_decision_trace_collector_protects_active_runs() -> None:
    """验证缓冲超限时优先淘汰最旧已完成 run，避免误杀并发在途 run。"""
    collector = DecisionTraceCollector(max_runs=2)
    collector.emit("active_1", "start")
    collector.emit("done_1", "start")
    collector.mark_completed("done_1")

    # 即使 active_1 更早插入，新 run 触发淘汰时也应优先淘汰已完成的 done_1
    collector.emit("active_2", "start")
    assert len(collector.get_events("active_1")) == 1
    assert collector.get_events("done_1") == []
    assert len(collector.get_events("active_2")) == 1

    # 通过 on_transition 观测终态阶段自动标记完成
    terminal_phase = next(iter(sorted(TERMINAL_TURN_PHASES)))
    sub_ctx = SimpleNamespace(run_id="active_2", subagent_id=None, metadata={})
    sub_spec = SimpleNamespace(profile=SimpleNamespace(is_subagent=False))
    await collector.on_transition(
        TransitionRecord(from_phase="call_llm", to_phase=terminal_phase, step=1, reason="finish"),
        SimpleNamespace(ctx=sub_ctx, spec=sub_spec),  # type: ignore[arg-type]
    )

    collector.emit("active_3", "start")
    assert len(collector.get_events("active_1")) == 1
    assert collector.get_events("active_2") == []
    assert len(collector.get_events("active_3")) == 1


def test_xlsx_compression_ratio_limit_and_small_xml_exempt(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证高压缩比恶意 xlsx 触发 XLSX_ZIP_BOMB（含声明检查与流读检查），且极小正常 XML 不误杀。"""
    # 1. 高压缩比（重复大 XML 远超默认 100x），但总解压字节仍在 max_uncompressed_bytes 内
    high_ratio_payload = b"<sst>" + (b"<si><t>AAAAAAAAAAAA</t></si>" * 12000) + b"</sst>"
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("xl/workbook.xml", '<workbook><sheets><sheet name="S1" sheetId="1"/></sheets></workbook>')
        zf.writestr("xl/sharedStrings.xml", high_ratio_payload)
    bomb_bytes = bio.getvalue()
    with zipfile.ZipFile(io.BytesIO(bomb_bytes)) as zf:
        info = zf.getinfo("xl/sharedStrings.xml")
        assert info.file_size / max(info.compress_size, 1) > 100.0

    rep_declared = XlsxArtifactValidator(max_compression_ratio=100.0).validate(bomb_bytes)
    assert not rep_declared.valid
    assert any(i.code == "XLSX_ZIP_BOMB" for i in rep_declared.issues)

    # 2. 绕过预检（infolist 伪造为 0），仍由分块流读后的实际压缩比拦截
    orig_infolist = zipfile.ZipFile.infolist

    def _spoofed_infolist(self: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
        infos = orig_infolist(self)
        spoofed: list[zipfile.ZipInfo] = []
        for entry in infos:
            clone = zipfile.ZipInfo(filename=entry.filename)
            clone.file_size = 0
            clone.compress_size = entry.compress_size
            spoofed.append(clone)
        return spoofed

    with monkeypatch.context() as mp:
        mp.setattr(zipfile.ZipFile, "infolist", _spoofed_infolist)
        rep_actual = XlsxArtifactValidator(max_compression_ratio=100.0).validate(bomb_bytes)
    assert not rep_actual.valid
    assert any(i.code == "XLSX_ZIP_BOMB" for i in rep_actual.issues)

    # 3. 极小正常 xlsx（< 1024 字节，即使压缩比设置严格为 1.0）也不应误杀
    small_rep = XlsxArtifactValidator(max_compression_ratio=1.0).validate(_make_xlsx_with_cell("正常文本"))
    assert small_rep.valid


def test_xlsx_formula_injection_unicode_invisible_prefixes() -> None:
    """验证全角空格（\\u3000）、BOM（\\ufeff）、零宽空格（\\u200b）包裹公式注入均被拦截。"""
    validator = XlsxArtifactValidator(check_formula_injection=True)
    for dangerous in ("\u3000=1+1", "\ufeff=1+1", "\u200b=1+1", "\u3000\u200b+1"):
        rep = validator.validate(_make_xlsx_with_cell(dangerous))
        assert not rep.valid, f"应拦截公式注入: {dangerous!r}"
        assert any(i.code == "XLSX_UNESCAPED_FORMULA" for i in rep.issues)


def test_decision_trace_collector_warns_when_evicting_active_run(caplog: pytest.LogCaptureFixture) -> None:
    """验证 max_runs 满且全为在途 run 兜底淘汰最旧在途 run 时记录 warning 日志。"""
    collector = DecisionTraceCollector(max_runs=2)
    collector.emit("inflight_1", "start")
    collector.emit("inflight_2", "start")
    with caplog.at_level("WARNING", logger="tidaltolabs.agent_eval.trace"):
        collector.emit("inflight_3", "start")
    assert collector.get_events("inflight_1") == []
    assert any(
        rec.levelname == "WARNING" and "inflight_1" in rec.message and "max_runs=2" in rec.message
        for rec in caplog.records
    )


def test_source_size_pep420_and_zero_forbidden_imports() -> None:
    """静态校验：单文件 < 800 LOC、PEP 420 无顶层 `__init__.py`、零 `agent_runtime` 与反向依赖导入。"""
    # PEP 420 命名空间包校验
    assert not (_PKG_ROOT / "src" / "tidaltolabs" / "__init__.py").exists()

    py_files = sorted(_SRC_ROOT.glob("*.py"))
    assert py_files
    for path in py_files:
        text = path.read_text(encoding="utf-8")
        loc = len(text.splitlines())
        assert loc < 800, f"{path.name} 行数 {loc} 超过 800 上限"

        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("tidaltolabs.agent_runtime"), f"{path.name} 违规导入 {alias.name}"
                    assert not alias.name.startswith("tidaltolabs.agent_plugins"), f"{path.name} 违规导入 {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("tidaltolabs.agent_runtime"), f"{path.name} 违规导入 {mod}"
                assert not mod.startswith("tidaltolabs.agent_plugins"), f"{path.name} 违规导入 {mod}"
                if mod == "tidaltolabs.agent_core":
                    imported: set[str] = {alias.name for alias in node.names}
                    assert "UNFINISHED_OPENING" not in imported
                    assert "language_ratio" not in imported
