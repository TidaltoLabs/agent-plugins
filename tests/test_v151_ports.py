"""v1.5.1 窄端口契约测试：覆盖 `pdf`、`safety`、`excel` 三组端口、内存桩与零依赖隔离。"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import io
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from tidaltolabs.agent_core import AgentContext, AgentRuntimeApp, ModeSpec, TurnInput
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter, ModelSpec, ProviderConfig, RouterOptions, SlotBinding

from tidaltolabs.agent_plugins.excel import (
    ExcelExportExecutor,
    ExcelWriteConfig,
    ExportArtifactMeta,
    InMemoryTabularExportWriter,
    StreamingDualSheetWorkbookWriter,
    TabularExportWriter,
)
from tidaltolabs.agent_plugins.pdf import (
    InMemoryPdfRenderer,
    PdfCapability,
    PdfExportExecutor,
    PdfRendererPort,
    PdfRenderRequest,
    SimplePdfRenderRequest,
    fallback_normalize_pdf_filename,
)
from tidaltolabs.agent_plugins.pdf.client import PdfRenderClient
from tidaltolabs.agent_plugins.report.config import ReportExecutionConfig
from tidaltolabs.agent_plugins.report.executor import DeepReportExecutor
from tidaltolabs.agent_plugins.safety import (
    AhoCorasickMatcher,
    InMemoryLexicalMatcher,
    LexicalSafetyMatcher,
    SemanticSafetyRechecker,
    SemanticSafetyRecheckerPort,
    StubSemanticSafetyRechecker,
    TwoStageSafetyGuardHook,
)


def _make_ctx(*, reply_text: str = "# 报告\n\n正文内容。") -> AgentContext:
    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-stub",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": reply_text},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    router = LlmRouter(
        LlmKitConfig(
            providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
            models={"p/c": ModelSpec(id="p/c", provider="p", model_name="c", kind="chat", api="openai-completions")},
            slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/c")},
        ),
        options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(_handler))),
    )
    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    return app.create_context(
        user_id="u1",
        username="tester",
        mode="default",
        conversation_uid="conv_test",
        turn=TurnInput(message="test", mode="default"),
    )


class _DummyLegacyMorphdocClient:
    """仅用于校验 `PdfRenderClient` 结构满足 `PdfRendererPort` 的最小替身。"""

    def __init__(self) -> None:
        self.closed = False

    async def list_theme_summaries(self, **kwargs: Any) -> list[Any]:
        _ = kwargs
        return []

    async def render_preview_html(self, request: Any, **kwargs: Any) -> Any:
        _ = (request, kwargs)
        return None

    async def render_pdf_artifact(self, request: Any, **kwargs: Any) -> Any:
        _ = (request, kwargs)
        return None

    async def aclose(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# 1. PDF 窄端口
# ---------------------------------------------------------------------------


def test_pdf_port_runtime_checkable_and_dto_parity() -> None:
    stub = InMemoryPdfRenderer()
    assert isinstance(stub, PdfRendererPort)

    client = PdfRenderClient(morphdoc_client=_DummyLegacyMorphdocClient())  # type: ignore[arg-type]
    assert isinstance(client, PdfRendererPort)

    simple_fields = [(f.name, f.default) for f in dataclasses.fields(SimplePdfRenderRequest)]
    morphdoc_fields = [(f.name, f.default) for f in dataclasses.fields(PdfRenderRequest)]
    assert simple_fields == morphdoc_fields

    assert fallback_normalize_pdf_filename("a/b:c.md", fallback_title="t") == "a_b_c.pdf"
    assert fallback_normalize_pdf_filename(None, fallback_title="季度报告.pdf") == "季度报告.pdf"
    assert fallback_normalize_pdf_filename("..", fallback_title="   ") == "document.pdf"
    # P1-6: 过滤 Unicode Cc/Cf（含 Bidi U+202E）并在源名清洗为空时回退 fallback_title
    assert fallback_normalize_pdf_filename("bad\x01\x1f\u202ename.pdf", fallback_title="t") == "badname.pdf"
    assert fallback_normalize_pdf_filename("../../", fallback_title="My Report") == "My Report.pdf"
    assert fallback_normalize_pdf_filename("...", fallback_title="My Report") == "My Report.pdf"
    assert fallback_normalize_pdf_filename("\x01\u202e", fallback_title="备用标题") == "备用标题.pdf"


async def test_in_memory_pdf_renderer_and_executors_without_morphdoc(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = InMemoryPdfRenderer(locked_theme="executive")
    themes = await stub.list_themes(allowed_theme_ids=("business-brief",))
    assert [t.id for t in themes] == ["business-brief"]

    empty_stub = InMemoryPdfRenderer(themes=())
    fb_themes = await empty_stub.list_themes(fallback_themes=[{"id": "fb", "name": "Fallback"}])
    assert [t.id for t in fb_themes] == ["fb"]

    preview = await stub.render_preview_html(SimplePdfRenderRequest(markdown="# Hi", title="T"))
    assert preview.theme_id == "executive"
    assert "<p>preview</p>" in preview.html

    # 模拟未安装 tidaltolabs.morphdoc
    real_import = importlib.import_module

    def _fake_import(name: str, package: str | None = None) -> Any:
        if name == "tidaltolabs.morphdoc":
            raise ImportError("morphdoc not installed")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _fake_import)

    events: list[tuple[str, int, str]] = []

    async def _progress(stage: str, pct: int, msg: str) -> None:
        events.append((stage, pct, msg))

    executor = PdfExportExecutor(stub)
    art = await executor.run(
        "task_1",
        {"markdown": "# Hello", "title": "演示/报告", "theme": "custom"},
        _make_ctx(),
        _progress,
    )
    assert art.mime_type == "application/pdf"
    assert art.filename == "演示_报告.pdf"
    assert art.content is not None and art.content.startswith(b"%PDF-1.4")
    assert isinstance(stub.requests[-1], SimplePdfRenderRequest)
    assert art.summary_payload["theme"] == "executive"
    assert events

    # 极简自定义端口（不提供 resolve_effective_theme）接入 DeepReportExecutor
    class _MinimalPdfPort:
        def __init__(self) -> None:
            self.last_request: Any = None

        async def list_themes(self, **kwargs: Any) -> list[Any]:
            _ = kwargs
            return []

        async def render_preview_html(self, request: Any, **kwargs: Any) -> Any:
            _ = (request, kwargs)
            return None

        async def render_pdf_artifact(self, request: Any, **kwargs: Any) -> Any:
            _ = (request, kwargs)
            return None

        async def render_pdf(self, request: Any, **kwargs: Any) -> bytes:
            _ = kwargs
            self.last_request = request
            return b"%PDF-1.4\n%minimal\n%%EOF\n"

        async def aclose(self) -> None:
            return None

    minimal = _MinimalPdfPort()
    assert isinstance(minimal, PdfRendererPort)
    report_exec = DeepReportExecutor(execution=ReportExecutionConfig(pdf_client=minimal))
    rep_art = await report_exec.run(
        "rep_1",
        {"topic": "营收分析", "output_format": "pdf", "title": "营收专项"},
        _make_ctx(),
        _progress,
    )
    assert rep_art.filename == "营收专项.pdf"
    assert rep_art.content is not None and rep_art.content.startswith(b"%PDF-1.4")
    assert isinstance(minimal.last_request, SimplePdfRenderRequest)

    # PdfCapability 可直接挂载内存桩
    app = AgentRuntimeApp(llm=LlmRouter(LlmKitConfig()))
    PdfCapability(stub).install(app)
    assert app.get_executor("pdf_export") is not None

    await stub.aclose()
    assert stub.closed is True


# ---------------------------------------------------------------------------
# 2. Safety 窄端口
# ---------------------------------------------------------------------------


async def test_safety_ports_and_backwards_compat() -> None:
    ac = AhoCorasickMatcher(["违规词"])
    mem_matcher = InMemoryLexicalMatcher(["Secret", "secret", "违规"])
    assert isinstance(ac, LexicalSafetyMatcher)
    assert isinstance(mem_matcher, LexicalSafetyMatcher)
    assert mem_matcher.scan("my SECRET and 违规") == ["secret", "违规"]
    assert mem_matcher.scan_spans("") == []

    default_rechecker = SemanticSafetyRechecker()
    stub_rechecker = StubSemanticSafetyRechecker(blocked=False, reason="误报放行")
    assert isinstance(default_rechecker, SemanticSafetyRecheckerPort)
    assert isinstance(stub_rechecker, SemanticSafetyRecheckerPort)

    # SemanticSafetyRechecker.recheck 支持 router=None 与 context 透传
    r_closed = await default_rechecker.recheck("违规词", ("违规词",), router=None, context={"tenant": "t1"})
    assert r_closed.blocked is True and r_closed.stage == "fail_closed"
    r_open = await default_rechecker.recheck(
        "违规词", ("违规词",), router=None, failure_policy="fail_open", context={"tenant": "t1"}
    )
    assert r_open.blocked is False and r_open.stage == "fail_open"

    # 向后兼容：注入默认 SemanticSafetyRechecker 且 ctx=None 保持 stage="lexical" 直接拦截
    hook_default = TwoStageSafetyGuardHook(ac, rechecker=default_rechecker)
    res_lex = await hook_default.check("包含违规词", ctx=None)
    assert res_lex.blocked is True and res_lex.stage == "lexical"

    # 外部自定义复核器 + ctx=None 仍触发外部复核并透传 context
    hook_ext = TwoStageSafetyGuardHook(mem_matcher, rechecker=stub_rechecker)
    res_ext = await hook_ext.check("discuss secret safely", ctx=None, context={"trace_id": "tr-1"})
    assert res_ext.blocked is False and res_ext.stage == "semantic"
    assert len(stub_rechecker.calls) == 1
    assert stub_rechecker.calls[0]["router"] is None
    assert stub_rechecker.calls[0]["context"] == {"trace_id": "tr-1"}

    # 外部复核器抛异常：按 failure_policy 兜底
    boom_rechecker = StubSemanticSafetyRechecker(raise_error=RuntimeError("boom"))
    hook_fail_closed = TwoStageSafetyGuardHook(mem_matcher, rechecker=boom_rechecker, failure_policy="fail_closed")
    res_fc = await hook_fail_closed.check("secret", ctx=None)
    assert res_fc.blocked is True and res_fc.stage == "fail_closed"

    hook_fail_open = TwoStageSafetyGuardHook(mem_matcher, rechecker=boom_rechecker, failure_policy="fail_open")
    res_fo = await hook_fail_open.check("secret", ctx=None)
    assert res_fo.blocked is False and res_fo.stage == "fail_open"

    # 绝不吞掉 CancelledError
    cancel_rechecker = StubSemanticSafetyRechecker(raise_error=asyncio.CancelledError())
    hook_cancel = TwoStageSafetyGuardHook(mem_matcher, rechecker=cancel_rechecker, failure_policy="fail_open")
    with pytest.raises(asyncio.CancelledError):
        await hook_cancel.check("secret", ctx=None)

    # decision_fn 回调
    dyn_rechecker = StubSemanticSafetyRechecker(
        decision_fn=lambda **kw: default_rechecker._fallback_result("fail_closed", kw["hits"], "dyn")
    )
    res_dyn = await dyn_rechecker.recheck("x", ("x",))
    assert res_dyn.blocked is True and res_dyn.reason == "dyn"


# ---------------------------------------------------------------------------
# 3. Excel 窄端口
# ---------------------------------------------------------------------------


def test_excel_port_meta_and_streaming_writer(tmp_path: Path) -> None:
    mem_writer = InMemoryTabularExportWriter(display_headers=("ID", "名称"), raw_headers=("id", "name"))
    assert isinstance(mem_writer, TabularExportWriter)
    assert mem_writer.write_row((1, "alpha")) == 1
    assert mem_writer.write_rows([(2, "beta")]) == 2
    meta = mem_writer.finalize(truncated=True)
    assert isinstance(meta, ExportArtifactMeta)
    assert meta.row_count == 2
    assert meta.truncated is True
    assert meta.to_dict()["rowCount"] == 2
    assert meta.to_dict()["sheetNames"] == ["数据明细", "数据说明与覆盖摘要"]

    with pytest.raises(RuntimeError):
        mem_writer.write_row((3, "gamma"))
    mem_writer.abort()
    assert mem_writer.aborted is True

    # StreamingDualSheetWorkbookWriter: BytesIO + write_row + finalize
    buf = io.BytesIO()
    wb_mem = StreamingDualSheetWorkbookWriter(buf, display_headers=("A", "B"), raw_headers=("a", "b"))
    assert isinstance(wb_mem, TabularExportWriter)
    assert wb_mem.write_row((1, "one")) == 1
    mem_meta = wb_mem.finalize()
    assert mem_meta.row_count == 1
    assert mem_meta.output_path is None
    assert mem_meta.byte_size is not None and mem_meta.byte_size > 0
    assert len(mem_meta.sheet_names) >= 1

    # 磁盘 Path 落盘 + finalize
    xlsx_path = tmp_path / "port_test.xlsx"
    wb_disk = StreamingDualSheetWorkbookWriter(xlsx_path, display_headers=("A", "B"), raw_headers=("a", "b"))
    wb_disk.write_row((10, "disk"))
    disk_meta = wb_disk.finalize()
    assert disk_meta.row_count == 1
    assert disk_meta.output_path == str(xlsx_path)
    assert disk_meta.byte_size == xlsx_path.stat().st_size

    # 自定义非 BytesIO BinaryIO 包装器
    class _WrappedStream:
        def __init__(self) -> None:
            self._inner = io.BytesIO()

        def write(self, data: bytes) -> int:
            return self._inner.write(data)

        def tell(self) -> int:
            return self._inner.tell()

        def seek(self, offset: int, whence: int = 0) -> int:
            return self._inner.seek(offset, whence)

        def flush(self) -> None:
            self._inner.flush()

    wrapped = _WrappedStream()
    wb_wrap = StreamingDualSheetWorkbookWriter(wrapped, display_headers=("A",), raw_headers=("a",))  # type: ignore[arg-type]
    wb_wrap.write_row(("ok",))
    wrap_meta = wb_wrap.finalize()
    assert wrap_meta.byte_size is not None and wrap_meta.byte_size > 0

    # P1-5: 无 tell()/seek() 属性的纯只写流不得抛 AttributeError
    class _WriteOnlyNoSeekStream:
        def __init__(self) -> None:
            self._buf = io.BytesIO()

        def write(self, data: bytes) -> int:
            return self._buf.write(data)

        def flush(self) -> None:
            self._buf.flush()

    wo = _WriteOnlyNoSeekStream()
    wb_wo = StreamingDualSheetWorkbookWriter(wo, display_headers=("A",), raw_headers=("a",))  # type: ignore[arg-type]
    wb_wo.write_row(("ok",))
    wo_meta = wb_wo.finalize()
    assert wo_meta.row_count == 1
    assert wo_meta.byte_size is None
    assert wo._buf.getvalue().startswith(b"PK")


async def test_excel_executor_custom_writer_factory() -> None:
    captured: list[InMemoryTabularExportWriter] = []

    def _factory(dest: Any, **kwargs: Any) -> InMemoryTabularExportWriter:
        writer = InMemoryTabularExportWriter(dest, **kwargs)
        captured.append(writer)
        return writer

    async def _fetcher(_payload: dict[str, Any], _ctx: AgentContext) -> tuple[list[str], list[list[Any]]]:
        return ["id", "name"], [[1, "alice"], [2, "bob"]]

    async def _progress(_stage: str, _pct: int, _msg: str) -> None:
        return None

    executor = ExcelExportExecutor(
        _fetcher,
        write=ExcelWriteConfig(spool_to_disk=False),
        writer_factory=_factory,
    )
    art = await executor.run("xls_1", {"title": "测试导出"}, _make_ctx(), _progress)
    assert len(captured) == 1
    assert captured[0].finalized is True
    assert captured[0].rows == [[1, "alice"], [2, "bob"]]
    assert art.summary_payload["exportedRows"] == 2
    assert art.summary_payload["rowCount"] == 2

    # 兼容仅实现 close() 的旧写入器
    legacy_closed: list[bool] = []

    class _LegacyWriter:
        def __init__(self, dest: Any, **kwargs: Any) -> None:
            _ = (dest, kwargs)
            self.rows: list[Any] = []

        def write_rows(self, rows: Any) -> int:
            self.rows.extend(rows)
            return len(self.rows)

        def close(self, *, truncated: bool = False) -> dict[str, Any]:
            legacy_closed.append(True)
            return {"rowCount": len(self.rows), "truncated": truncated}

        def abort(self) -> None:
            return None

    legacy_exec = ExcelExportExecutor(
        _fetcher,
        write=ExcelWriteConfig(spool_to_disk=False),
        writer_factory=_LegacyWriter,
    )
    art2 = await legacy_exec.run("xls_2", {"title": "旧写入器"}, _make_ctx(), _progress)
    assert legacy_closed == [True]
    assert art2.summary_payload["rowCount"] == 2


async def test_excel_executor_abort_missing_or_failing_preserves_error_and_cleans_tmp(tmp_path: Path) -> None:
    """P1-4：自定义 writer 缺失 abort() 或 abort() 抛错时不得掩盖原异常且必须删除临时文件。"""

    async def _fetcher(_payload: dict[str, Any], _ctx: AgentContext) -> tuple[list[str], list[list[Any]]]:
        return ["id"], [[1]]

    async def _progress(_stage: str, _pct: int, _msg: str) -> None:
        return None

    class _NoAbortWriter:
        def __init__(self, dest: Any, **kwargs: Any) -> None:
            _ = (dest, kwargs)

        def write_rows(self, rows: Any) -> int:
            _ = rows
            raise RuntimeError("REAL_ERROR")

        def finalize(self, *, truncated: bool = False) -> ExportArtifactMeta:
            return ExportArtifactMeta(row_count=0, truncated=truncated)

    no_abort_dir = tmp_path / "no_abort"
    exec_no_abort = ExcelExportExecutor(
        _fetcher,
        write=ExcelWriteConfig(spool_to_disk=True, temp_dir=no_abort_dir),
        writer_factory=_NoAbortWriter,
    )
    with pytest.raises(RuntimeError, match="REAL_ERROR"):
        await exec_no_abort.run("xls_no_abort", {"title": "t"}, _make_ctx(), _progress)
    assert list(no_abort_dir.glob("*.xlsx")) == []

    abort_called: list[bool] = []

    class _BoomAbortWriter(_NoAbortWriter):
        def abort(self) -> None:
            abort_called.append(True)
            raise RuntimeError("ABORT_FAIL")

    boom_abort_dir = tmp_path / "boom_abort"
    exec_boom_abort = ExcelExportExecutor(
        _fetcher,
        write=ExcelWriteConfig(spool_to_disk=True, temp_dir=boom_abort_dir),
        writer_factory=_BoomAbortWriter,
    )
    with pytest.raises(RuntimeError, match="REAL_ERROR"):
        await exec_boom_abort.run("xls_boom_abort", {"title": "t"}, _make_ctx(), _progress)
    assert abort_called == [True]
    assert list(boom_abort_dir.glob("*.xlsx")) == []


def test_excel_ports_and_package_zero_agent_runtime_import() -> None:
    code = (
        "import sys; "
        "import tidaltolabs.agent_plugins.excel.ports; "
        "import tidaltolabs.agent_plugins.excel; "
        "loaded = sorted(m for m in sys.modules if m.startswith('tidaltolabs.agent_runtime') "
        "or m.startswith('tidaltolabs.safe_sql')); "
        "assert not loaded, f'unexpected imports: {loaded}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"stderr={proc.stderr}"
