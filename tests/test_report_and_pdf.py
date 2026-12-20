"""[report] 与 [pdf] 插件离线单测。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from tidaltolabs.agent_core import (
    AgentRuntimeApp,
    CoreError,
    ModeSpec,
    TurnInput,
)
from tidaltolabs.agent_core.hooks import ExitForceContinue
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter, ModelSpec, ProviderConfig, RouterOptions, SlotBinding
from tidaltolabs.agent_protocol import AsyncTaskCreatedPayload

from tidaltolabs.agent_plugins.pdf import (
    DEFAULT_MARGINS,
    PdfCapability,
    PdfClientConfig,
    PdfRenderClient,
    PdfRenderRequest,
    normalize_pdf_filename,
)
from tidaltolabs.agent_plugins.report import (
    ReportCapability,
    ReportExecutionConfig,
    ReportPipelineConfig,
    SingleReportPerTurnGateHook,
    sanitize_report_markdown,
)


def _sse(chunks: list[dict[str, object]]) -> httpx.Response:
    lines = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    return httpx.Response(200, text="".join(lines), headers={"content-type": "text/event-stream"})


async def test_sanitize_report_markdown_echarts_and_mermaid() -> None:
    """验证 report 围栏净化器同时保留合法图表/结构图并拦截非法 ECharts/Mermaid。"""
    md = (
        "# 年度巡检\n\n"
        "```echarts\n"
        "version: 1\n"
        "option:\n"
        "  title:\n"
        "    text: 月度趋势\n"
        "  xAxis:\n"
        "    type: category\n"
        "    data: [1月, 2月]\n"
        "  yAxis:\n"
        "    type: value\n"
        "  series:\n"
        "    - name: 指标\n"
        "      type: bar\n"
        "      data: [10, 20]\n"
        "```\n\n"
        "```echarts\n"
        "type: invalid_unknown\n"
        "```\n\n"
        "```mermaid\n"
        "flowchart LR\n"
        "  A[开始] --> B[结束]\n"
        "```\n\n"
        "```mermaid\n"
        "   \n"
        "```\n"
    )
    cleaned, chart_cnt, mermaid_cnt = sanitize_report_markdown(md)
    assert chart_cnt == 1
    assert mermaid_cnt == 1
    assert "月度趋势" in cleaned
    assert "已拦截不合规 ECharts" in cleaned
    assert "已拦截不合规 Mermaid" in cleaned


async def test_pdf_client_and_capability_end_to_end() -> None:
    """验证 PdfRenderClient（morphdoc-server v0.5.0 契约）、PdfCapability 与异常处理。"""
    assert normalize_pdf_filename("各单位月报_202612.md") == "各单位月报_202612.pdf"
    assert normalize_pdf_filename(None, "周度/巡检:报告") == "周度_巡检_报告.pdf"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health/ready":
            return httpx.Response(200, json={"ready": True})
        if req.url.path == "/api/v1/themes":
            return httpx.Response(
                200,
                json={
                    "themes": [
                        {
                            "id": "github",
                            "name": "GitHub",
                            "pageDefaults": {
                                "margins": {"top": "20mm", "right": "20mm", "bottom": "20mm", "left": "20mm"}
                            },
                        },
                        {
                            "id": "slate",
                            "name": "Slate",
                            "description": "轻量主题",
                            "compatibleProfiles": ["project-report"],
                            "pageDefaults": {
                                "margins": {"top": "16mm", "right": "16mm", "bottom": "16mm", "left": "16mm"}
                            },
                            "defaultCover": False,
                        },
                        {
                            "id": "formal-feasibility",
                            "name": "政企正式·可研报告",
                            "compatibleProfiles": ["project-report"],
                            "pageDefaults": {
                                "margins": {"top": "25mm", "right": "20mm", "bottom": "25mm", "left": "30mm"}
                            },
                            "defaultCover": True,
                        },
                    ]
                },
            )
        if req.url.path == "/api/v1/render/preview-html":
            return httpx.Response(
                200,
                json={
                    "html": "<html><div class='pagedjs_page'>P1</div></html>",
                    "pageCount": 3,
                    "bodyPageCount": 2,
                    "themeId": "formal-feasibility",
                    "renderMs": 210,
                    "blockedRequests": 0,
                    "diagnostics": [],
                },
            )
        if req.url.path == "/api/v1/render/pdf":
            body = json.loads(req.content.decode("utf-8"))
            if body.get("fileName") == "FAIL.pdf":
                return httpx.Response(429, json={"message": "queue full"})
            if body.get("fileName") == "TOO_LARGE.pdf":
                return httpx.Response(413, json={"message": "too large"})
            if body.get("fileName") == "BAD_MAGIC.pdf":
                return httpx.Response(200, content=b"<html>not-pdf</html>")
            return httpx.Response(
                200,
                content=b"%PDF-1.7\nMOCK_PDF",
                headers={"x-page-count": "4", "x-body-page-count": "3", "x-theme-id": "slate", "x-render-ms": "320"},
            )
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pdf_client = PdfRenderClient(
        "http://pdf.local", config=PdfClientConfig(api_key="k1", http_client=http, max_concurrency=2)
    )
    assert await pdf_client.health_check() is True

    themes = await pdf_client.list_themes(allowed_theme_ids=("formal-feasibility", "slate"))
    assert [t.id for t in themes] == ["formal-feasibility", "slate"]
    assert themes[0].default_margins is not None
    assert themes[0].default_margins["top"] == "25mm"
    assert themes[1].default_margins == DEFAULT_MARGINS

    prev = await pdf_client.render_preview_html(
        PdfRenderRequest(markdown="# 预览", theme="formal-feasibility", margins=DEFAULT_MARGINS)
    )
    assert prev.page_count == 3 and prev.body_page_count == 2 and "pagedjs_page" in prev.html

    art = await pdf_client.render_pdf_artifact(PdfRenderRequest(markdown="# 测试", title="月报", theme="slate"))
    assert art.pdf_bytes.startswith(b"%PDF-1.7") and art.page_count == 4 and art.theme_id == "slate"

    raw = await pdf_client.render_pdf(PdfRenderRequest(markdown="# 测试", title="月报"))
    assert raw.startswith(b"%PDF-1.7")

    with pytest.raises(CoreError) as exc_429:
        await pdf_client.render_pdf(PdfRenderRequest(markdown="# 测试", title="FAIL"))
    assert exc_429.value.status_code == 429

    with pytest.raises(CoreError) as exc_413:
        await pdf_client.render_pdf(PdfRenderRequest(markdown="# 测试", title="TOO_LARGE"))
    assert exc_413.value.status_code == 413

    with pytest.raises(CoreError) as exc_bad:
        await pdf_client.render_pdf(PdfRenderRequest(markdown="# 测试", title="BAD_MAGIC"))
    assert exc_bad.value.error_code == "PDF_INVALID_ARTIFACT"

    # 测试离线回退主题列表
    down_http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: (_ for _ in ()).throw(httpx.ConnectError("down")))
    )
    down_client = PdfRenderClient("http://down.local", config=PdfClientConfig(http_client=down_http))
    assert await down_client.health_check() is False
    fb = await down_client.list_themes(fallback_themes=[{"id": "slate", "name": "Slate"}])
    assert len(fb) == 1 and fb[0].id == "slate" and fb[0].name == "Slate"
    await down_client.aclose()

    app = AgentRuntimeApp(llm=LlmRouter(LlmKitConfig()))
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    app.register_capability(PdfCapability(pdf_client))

    executor = app.get_executor("pdf_export")
    assert executor is not None
    steps: list[str] = []

    async def prog(stage: str, pct: int, msg: str) -> None:
        _ = (pct, msg)
        steps.append(stage)

    ctx = app.create_context(user_id="u1", username="alice")
    res = await executor.run("t_pdf", {"markdown": "# 正文", "title": "演示文档"}, ctx, prog)
    assert res.filename == "演示文档.pdf"
    assert res.mime_type == "application/pdf"
    assert res.content is not None and res.content.startswith(b"%PDF-1.7")
    assert "rendering_pdf" in steps

    await pdf_client.aclose()


async def test_report_capability_four_stages_fast_route_and_gate() -> None:
    """验证 ReportCapability 全链路（直连路由、四阶段 LLM/Collector 产出、PDF/MD 输出及防空承诺门控）。"""
    llm_calls = 0

    def llm_handler(req: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        _ = req
        llm_calls += 1
        if llm_calls == 1:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": "## 大纲\n1. 总览"}}]},
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": (
                                "# Q4 报告\n\n```echarts\nversion: 1\noption:\n  xAxis:\n    type: category\n"
                                "    data: [A, B]\n  yAxis:\n    type: value\n  series:\n    - name: S\n"
                                "      type: line\n      data: [1, 2]\n```\n"
                            ),
                        }
                    }
                ]
            },
        )

    def pdf_handler(req: httpx.Request) -> httpx.Response:
        _ = req
        return httpx.Response(200, content=b"%PDF-1.4\nREPORT_PDF")

    router = LlmRouter(
        LlmKitConfig(
            providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
            models={"p/c": ModelSpec(id="p/c", provider="p", model_name="c", kind="chat", api="openai-completions")},
            slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/c")},
        ),
        options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(llm_handler))),
    )
    pdf_client = PdfRenderClient(
        "http://pdf.local",
        config=PdfClientConfig(http_client=httpx.AsyncClient(transport=httpx.MockTransport(pdf_handler))),
    )

    async def collector(topic: str, payload: dict[str, Any], ctx: object) -> str:
        _ = (payload, ctx)
        return f"采集到专题「{topic}」的 3 条权威指标。"

    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    app.register_capability(
        ReportCapability(
            config=ReportPipelineConfig(
                execution=ReportExecutionConfig(evidence_collector=collector, pdf_client=pdf_client),
                enable_fast_route=True,
            )
        )
    )

    # 1. 快车道路由命中 "生成专项报告" 直接下发 async_task_created
    frames = [
        f
        async for f in app.run_turn(
            TurnInput(message="请生成专项报告分析Q4核心指标"),
            user_id="u1",
            username="alice",
        )
    ]
    assert any(isinstance(f.payload, AsyncTaskCreatedPayload) and f.payload.task_type == "deep_report" for f in frames)

    # 2. 执行 4 阶段报告（Markdown 与 PDF 双格式验证）
    executor = app.get_executor("deep_report")
    assert executor is not None
    stages: list[str] = []

    async def prog(stage: str, pct: int, msg: str) -> None:
        _ = (pct, msg)
        stages.append(stage)

    ctx = app.create_context(user_id="u1", username="alice")
    md_res = await executor.run("r1", {"topic": "营收分析", "title": "Q4分析"}, ctx, prog)
    assert stages == ["plan", "gather", "draft", "validate_and_export"]
    assert md_res.filename.endswith(".md")
    assert md_res.summary_payload["chartCount"] == 1

    pdf_res = await executor.run(
        "r2",
        {"topic": "营收分析", "title": "Q4分析", "output_format": "pdf"},
        ctx,
        prog,
    )
    assert pdf_res.mime_type == "application/pdf"
    assert pdf_res.content is not None and pdf_res.content.startswith(b"%PDF-1.4")

    # 3. 验证 SingleReportPerTurnGateHook 拦截空口承诺未调用工具的退出草稿
    gate = SingleReportPerTurnGateHook()
    mode = app.get_mode("default")
    fresh_ctx = app.create_context(user_id="u1", username="alice")
    verdict = await gate.check_exit("好的，报告已加入后台生成，请稍候。", mode, fresh_ctx)
    assert isinstance(verdict, ExitForceContinue)

    await pdf_client.aclose()
    await app.aclose()


@pytest.mark.asyncio
async def test_pdf_render_client_http_limits_and_verify_passthrough() -> None:
    """校验 PdfRenderClient 将 http_limits 与 verify 透传给 MorphdocClient。"""
    import httpx

    limits = httpx.Limits(max_connections=12, max_keepalive_connections=6)
    client = PdfRenderClient(
        "https://pdf.local", config=PdfClientConfig(loop_isolated_client=True, http_limits=limits, verify=False)
    )
    assert client._morphdoc._http_limits == limits
    assert client._morphdoc._verify is False
    await client.aclose()


def test_pdf_render_client_morphdoc_injection_and_mutual_exclusion() -> None:
    """验证 PdfRenderClient 支持直接注入 MorphdocClient，且全空或同时传入抛 ValueError。"""
    from tidaltolabs.morphdoc import MorphdocClient

    raw_client = MorphdocClient("http://morphdoc.local")
    wrapped = PdfRenderClient(morphdoc_client=raw_client)
    assert wrapped.morphdoc is raw_client

    with pytest.raises(ValueError, match="必须且只能传入"):
        PdfRenderClient()
    with pytest.raises(ValueError, match="必须且只能传入"):
        PdfRenderClient("http://morphdoc.local", morphdoc_client=raw_client)
