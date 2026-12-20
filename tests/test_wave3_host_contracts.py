"""Wave 3 上游公开契约补齐、`[pdf]` morphdoc 瘦身与 `[excel]` safe-sql 复用单元测试。"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from tidaltolabs.agent_core import CoreError
from tidaltolabs.agent_protocol import (
    ContentDeltaPayload,
    ContentResetPayload,
    DonePayload,
    ErrorPayload,
    HitlRequestEventPayload,
    RunStartedPayload,
    SseEventFrame,
    StepEndPayload,
    StepStartPayload,
)
from tidaltolabs.morphdoc import MorphdocClient, MorphdocError, RenderRequest, ThemeSummary
from tidaltolabs.morphdoc import deep_merge_config as morphdoc_deep_merge

from tidaltolabs.agent_plugins.excel import prepare_export_sql, scan_top_level_order_and_limit
from tidaltolabs.agent_plugins.gateway import (
    DailyTurnQuotaGuard,
    InFlightRegistry,
    InMemoryQuotaStore,
    MonotonicWatermarkStore,
)
from tidaltolabs.agent_plugins.im import (
    CardStreamConfig,
    FeishuProcessCardRenderer,
    ProcessCardState,
    ProcessStepView,
    ThrottledCardStreamSink,
    build_feishu_process_card,
)
from tidaltolabs.agent_plugins.pdf import (
    PdfClientConfig,
    PdfRenderClient,
    PdfRenderRequest,
    ReportThemeSummary,
    deep_merge_config,
)
from tidaltolabs.agent_plugins.safety import SemanticSafetyRechecker, extract_window_batches


async def test_im_sink_and_feishu_renderer_public_contracts() -> None:
    """验证 ThrottledCardStreamSink 公开只读状态/关闭正文预览，及 Feishu 隐藏摘要与预览开关。"""
    sent_cards: list[dict[str, Any]] = []
    patched_cards: list[dict[str, Any]] = []

    async def _send(card: dict[str, Any]) -> str:
        sent_cards.append(card)
        return "om_card_1"

    async def _patch(_msg_id: str, card: dict[str, Any]) -> bool:
        patched_cards.append(card)
        return True

    renderer = FeishuProcessCardRenderer(show_step_summary=False, show_preview_text=False)
    sink = ThrottledCardStreamSink(
        renderer=renderer,
        send_card_fn=_send,
        patch_card_fn=_patch,
        config=CardStreamConfig(
            initial_delay_seconds=0.0, min_patch_interval_seconds=0.0, include_content_preview=False
        ),
    )

    await sink.on_frame(
        SseEventFrame(
            event="run_started",
            seq=1,
            payload=RunStartedPayload(seq=1, run_id="r1", conversation_uid="c1", mode="default"),
        )
    )
    await sink.on_frame(
        SseEventFrame(
            event="step_start",
            seq=2,
            payload=StepStartPayload(seq=2, step_id="s1", tool_name="query", title="查询指标"),
        )
    )
    await sink.on_frame(
        SseEventFrame(
            event="step_end",
            seq=3,
            payload=StepEndPayload(seq=3, step_id="s1", status="ok", latency_ms=12, summary="120 行明细"),
        )
    )
    patch_count_before_delta = len(patched_cards)
    # include_content_preview=False 时必须跳过 content_delta 与 content_reset
    await sink.on_frame(
        SseEventFrame(event="content_delta", seq=4, payload=ContentDeltaPayload(seq=4, delta="过渡独白"))
    )
    await sink.on_frame(SseEventFrame(event="content_reset", seq=5, payload=ContentResetPayload(seq=5)))
    assert len(patched_cards) == patch_count_before_delta

    snap = sink.snapshot()
    assert snap.preview_text is None
    assert len(sink.steps) == 1 and sink.steps[0].summary == "120 行明细"
    assert sink.paused_for_hitl is False
    assert sink.failed is False
    assert sink.closed is False
    assert sink.error_text is None

    # 验证拷贝安全：外部改动 sink.steps 返回值成员不影响内部状态
    copied_steps = sink.steps
    copied_steps[0].title = "mutated"
    assert sink.steps[0].title == "查询指标"

    # show_step_summary=False / show_preview_text=False 时卡片中不出现摘要与预览分隔线
    direct_card = build_feishu_process_card(
        [ProcessStepView(step_id="s1", tool_name="q", title="查数", status="ok", summary="内部明细")],
        preview_text="内部预览草稿",
        show_step_summary=False,
        show_preview_text=False,
    )
    elements_text = " ".join(str(el.get("content") or "") for el in direct_card["body"]["elements"])
    assert "内部明细" not in elements_text
    assert "内部预览草稿" not in elements_text
    assert not any(el.get("tag") == "hr" for el in direct_card["body"]["elements"])

    # 校验 Renderer 的 show_preview_text=False 对显式带 preview_text 的快照也生效
    rendered_state = renderer.render(
        ProcessCardState(
            phase="running",
            steps=sink.steps,
            status_line="处理中",
            preview_text="强制预览文本",
        )
    )
    rendered_text = " ".join(str(el.get("content") or "") for el in rendered_state["body"]["elements"])
    assert "强制预览文本" not in rendered_text and "120 行明细" not in rendered_text

    await sink.on_frame(
        SseEventFrame(
            event="hitl_request",
            seq=6,
            payload=HitlRequestEventPayload(seq=6, request_id="req1", kind="approval", prompt="确认"),
        )
    )
    assert sink.paused_for_hitl is True
    await sink.on_frame(
        SseEventFrame(
            event="error",
            seq=7,
            payload=ErrorPayload(seq=7, error_code="E", message="挂起失败"),
        )
    )
    assert sink.closed is True and sink.error_text == "挂起失败"
    await sink.on_frame(SseEventFrame(event="done", seq=8, payload=DonePayload(seq=8, finish_reason="stop")))
    await sink.aclose()


def test_safety_public_extract_window_batches_function_and_method() -> None:
    """验证 extract_window_batches 纯函数与 SemanticSafetyRechecker 公开方法。"""
    text = (
        ("正常业务文本 " * 120)
        + "危险关键词第一处"
        + (" 中间背景文本 " * 120)
        + "危险关键词第二处"
        + (" 后续背景 " * 120)
        + "尾部文本"
    )
    batches_fn, overflow_fn = extract_window_batches(
        text,
        ("危险关键词第一处", "危险关键词第二处"),
        window_radius=120,
        max_excerpt_chars=500,
        max_batches=4,
    )
    assert overflow_fn is False
    assert batches_fn and any("危险关键词第一处" in b for b in batches_fn)

    rechecker = SemanticSafetyRechecker(window_radius=120, max_excerpt_chars=500, max_batches=1)
    batches_m, overflow_m = rechecker.extract_window_batches(text, ("危险关键词第一处", "危险关键词第二处"))
    assert overflow_m is True
    assert len(batches_m) == 1


async def test_gateway_public_contracts_and_quota_replay() -> None:
    """验证 InFlightRegistry、MonotonicWatermarkStore(Hashable) 与 DailyTurnQuotaGuard 重放越线。"""
    now = {"t": 100.0}
    reg = InFlightRegistry(stale_after_seconds=60.0, clock=lambda: now["t"])
    reg.mark("e1", "e2")
    assert reg.stale_after_seconds == 60.0
    assert reg.snapshot() == {"e1": 100.0, "e2": 100.0}
    reg.configure(stale_after_seconds=10.0)
    assert reg.stale_after_seconds == 10.0
    now["t"] = 115.0
    assert reg.is_in_flight("e1") is False
    reg.clear()
    assert reg.snapshot() == {}

    wm: MonotonicWatermarkStore[int] = MonotonicWatermarkStore(max_entries=3)
    u1, u2, u3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    wm.record(u1, 10)
    wm.record(u2, 20)
    wm.record(u3, 30)
    assert wm.get(u1) == 10 and wm.max_entries == 3
    wm.configure(max_entries=2)
    assert wm.max_entries == 2
    assert wm.get(u1) is None and wm.get(u2) == 20 and wm.get(u3) == 30
    snap = wm.snapshot()
    assert set(snap.keys()) == {u2, u3}

    store = InMemoryQuotaStore()
    guard_replay = DailyTurnQuotaGuard(store, daily_limit=2, preserve_first_over_on_replay=True)
    d1 = await guard_replay.charge("u1", charge_id="msg_1")
    d2 = await guard_replay.charge("u1", charge_id="msg_2")
    d3_first = await guard_replay.charge("u1", charge_id="msg_3")
    d3_replay = await guard_replay.charge("u1", charge_id="msg_3")
    d4_over = await guard_replay.charge("u1", charge_id="msg_4")
    assert (d1.over, d1.first_over) == (False, False)
    assert (d2.over, d2.first_over) == (False, False)
    assert (d3_first.over, d3_first.count, d3_first.first_over) == (True, 3, True)
    # 关键：PEL 重放刚好越线（count == limit + 1）时保留 first_over=True，后续第 4 条仍为 False
    assert (d3_replay.over, d3_replay.count, d3_replay.first_over) == (True, 3, True)
    assert (d4_over.over, d4_over.count, d4_over.first_over) == (True, 4, False)

    # 校验 preserve_first_over_on_replay=False 默认向后兼容语义
    store_default = InMemoryQuotaStore()
    guard_default = DailyTurnQuotaGuard(store_default, daily_limit=1)
    _ = await guard_default.charge("u2", charge_id="c1")
    first_over_def = await guard_default.charge("u2", charge_id="c2")
    replay_over_def = await guard_default.charge("u2", charge_id="c2")
    assert first_over_def.first_over is True and replay_over_def.first_over is False


async def test_pdf_thin_bridge_over_morphdoc_and_excel_safe_sql(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 [pdf] 懒加载隔离/深合并边距与能力探测，及 [excel] 复用 safe-sql 处理 CTE/Top-N/超限截断。"""
    import importlib
    import sys

    assert PdfRenderRequest is RenderRequest
    assert ReportThemeSummary is ThemeSummary
    assert deep_merge_config is morphdoc_deep_merge

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/capabilities":
            return httpx.Response(200, json={"service": "morphdoc-server", "version": "0.7.1", "asyncJobs": True})
        if req.url.path == "/api/v1/render/preview-html":
            return httpx.Response(422, json={"code": "MORPHDOC_BAD_MARKDOWN", "message": "markdown syntax error"})
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cli = PdfRenderClient(
        "http://morphdoc.local",
        config=PdfClientConfig(
            http_client=http,
            locked_theme="locked-x",
            default_margins={"top": "10mm", "left": "12mm"},
            loop_isolated_client=True,
        ),
    )
    assert isinstance(cli.morphdoc, MorphdocClient)
    merged_payload = cli.build_render_payload(PdfRenderRequest(markdown="# m", margins={"top": "20mm"}))
    assert merged_payload["margins"] == {"top": "20mm", "left": "12mm"}
    caps = await cli.get_capabilities()
    assert caps["asyncJobs"] is True
    assert await cli.supports_async_jobs() is True

    with pytest.raises(CoreError) as exc_info:
        await cli.render_preview_html(PdfRenderRequest(markdown="# test"))
    assert exc_info.value.error_code == "PDF_BAD_MARKDOWN"
    assert isinstance(exc_info.value.__cause__, MorphdocError)
    await cli.aclose()

    # 校验未安装 morphdoc 时：report.pipeline 可安全导入，且构造 PdfRenderClient 真实触发 PDF_DEPENDENCY_MISSING
    monkeypatch.setitem(sys.modules, "tidaltolabs.morphdoc", None)
    import tidaltolabs.agent_plugins.report.pipeline as report_pipeline

    importlib.reload(report_pipeline)
    with pytest.raises(CoreError) as missing_exc:
        PdfRenderClient("http://morphdoc.local")
    assert missing_exc.value.error_code == "PDF_DEPENDENCY_MISSING"

    # [excel] 非 PlainSelect CTE + 样本小 LIMIT 剥离、Top-N 保留，以及超 max_rows 强制截断
    cte_sql = (
        "WITH agg AS (SELECT dept, COUNT(*) AS cnt FROM emp GROUP BY dept) "
        "SELECT * FROM agg ORDER BY cnt DESC LIMIT 20;"
    )
    prep_stripped = prepare_export_sql(cte_sql, max_rows=50_000, strip_sample_limit=True, sample_limit_threshold=100)
    assert prep_stripped.limit_stripped is True
    assert prep_stripped.effective_limit == 50_000
    assert "LIMIT 50000" in prep_stripped.sql and "LIMIT 20" not in prep_stripped.sql

    prep_top_n = prepare_export_sql(
        cte_sql,
        max_rows=50_000,
        strip_sample_limit=True,
        user_goal="帮我导出前20名部门",
        preserve_top_n=True,
    )
    assert prep_top_n.limit_stripped is False
    assert prep_top_n.effective_limit == 20
    assert "LIMIT 20" in prep_top_n.sql

    cte_huge = (
        "WITH agg AS (SELECT dept, COUNT(*) AS cnt FROM emp GROUP BY dept) "
        "SELECT * FROM agg ORDER BY cnt DESC LIMIT 200000;"
    )
    prep_clamped = prepare_export_sql(cte_huge, max_rows=50_000, strip_sample_limit=True, sample_limit_threshold=1000)
    assert prep_clamped.truncated_to_limit is True
    assert prep_clamped.effective_limit == 50_000
    assert "LIMIT 50000" in prep_clamped.sql and "200000" not in prep_clamped.sql

    prep_top_n_clamped = prepare_export_sql(
        cte_sql,
        max_rows=10,
        strip_sample_limit=False,
        user_goal="前20名",
        preserve_top_n=True,
    )
    assert prep_top_n_clamped.truncated_to_limit is True
    assert prep_top_n_clamped.effective_limit == 10
    assert "LIMIT 10" in prep_top_n_clamped.sql

    scan = scan_top_level_order_and_limit(cte_sql)
    assert scan.has_order_by is True and scan.limit_count == 20

    # 非 PlainSelect 带不剥离/不超限外层 LIMIT 时，effective_limit 应保留原始扫描值而非 None
    cte_keep_limit = "WITH agg AS (SELECT id FROM t) SELECT * FROM agg LIMIT 2000;"
    prep_keep = prepare_export_sql(
        cte_keep_limit,
        max_rows=5_000,
        strip_sample_limit=False,
    )
    assert prep_keep.effective_limit == 2000
    assert prep_keep.limit_stripped is False
    assert prep_keep.truncated_to_limit is False


def test_agent_plugins_pep562_friendly_extra_errors(monkeypatch: Any) -> None:
    """验证顶层懒加载仅暴露 19 个核心符号，且缺失可选 extra 依赖时抛 ModuleNotFoundError/ImportError。"""
    import importlib

    import tidaltolabs.agent_plugins as ap

    assert len(ap.__all__) == 19
    cases = [
        ("ExcelExportCapability", "tidaltolabs.agent_plugins.excel", "tidaltolabs.safe_sql"),
        ("ReportCapability", "tidaltolabs.agent_plugins.report", "tidaltolabs.agent_runtime"),
        ("SchedulerCapability", "tidaltolabs.agent_plugins.scheduler", "tidaltolabs.agent_runtime"),
        ("PdfRenderClient", "tidaltolabs.agent_plugins.pdf", "tidaltolabs.morphdoc"),
    ]
    real_import = importlib.import_module
    for attr_name, target_mod, missing_dep in cases:
        ap.__dict__.pop(attr_name, None)

        def _fake_import(name: str, package: str | None = None, *, _t: str = target_mod, _m: str = missing_dep) -> Any:
            if name == _t:
                raise ModuleNotFoundError(f"No module named {_m!r}", name=_m)
            return real_import(name, package)

        monkeypatch.setattr(importlib, "import_module", _fake_import)
        with pytest.raises(ImportError):
            getattr(ap, attr_name)

    with pytest.raises(AttributeError):
        _ = ap.NotAnExportedSymbolXYZ
