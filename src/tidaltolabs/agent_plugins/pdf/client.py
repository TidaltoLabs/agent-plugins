"""同源分页 PDF 渲染服务客户端与异步导出积木。"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    ArtifactResult,
    CoreError,
    ToolResult,
    ToolRiskLevel,
    local_tool,
)


@dataclass(frozen=True)
class PdfRenderRequest:
    """同源分页 PDF 渲染请求参数。"""

    markdown: str
    title: str = "专项报告"
    theme: str = "formal-report"
    page_size: str = "A4"
    header_text: str = ""
    footer_text: str = ""


class PdfRenderClient:
    """对接 report-pdf-service / TidaltoLabs paging-pdf HTTP 接口的异步客户端。"""

    def __init__(
        self,
        base_url: str,
        *,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 60.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=timeout_seconds)

    async def health_check(self) -> bool:
        """检查分页 PDF 渲染服务是否健康就绪。"""
        try:
            resp = await self._client.get(f"{self._base_url}/healthz")
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    async def render_pdf(self, request: PdfRenderRequest) -> bytes:
        """将 Markdown 正文渲染为同源分页 PDF 二进制字节流。"""
        payload = {
            "markdown": request.markdown,
            "title": request.title,
            "theme": request.theme,
            "pageSize": request.page_size,
            "headerText": request.header_text,
            "footerText": request.footer_text,
        }
        try:
            resp = await self._client.post(f"{self._base_url}/render", json=payload)
        except httpx.HTTPError as exc:
            raise CoreError("PDF_RENDER_FAILED", f"请求 PDF 渲染服务失败: {exc}", status_code=502) from exc

        if resp.status_code != 200 or not resp.content:
            raise CoreError(
                "PDF_RENDER_FAILED",
                f"PDF 渲染服务返回异常状态 HTTP {resp.status_code}",
                status_code=502,
            )
        return bytes(resp.content)

    async def aclose(self) -> None:
        """释放自持的异步 HTTP 连接池。"""
        if self._owns_client:
            await self._client.aclose()


class PdfExportExecutor:
    """将 Markdown 文档转绘为可下载 PDF 产物的异步执行器。"""

    def __init__(self, pdf_client: PdfRenderClient, *, default_theme: str = "formal-report") -> None:
        self._client = pdf_client
        self._default_theme = default_theme

    @property
    def task_kind(self) -> str:
        return "pdf_export"

    async def run(
        self,
        task_uid: str,
        payload: dict[str, Any],
        ctx: AgentContext,
        progress: Callable[[str, int, str], Awaitable[None]],
    ) -> ArtifactResult:
        _ = (task_uid, ctx)
        markdown = str(payload.get("markdown") or "").strip()
        if not markdown:
            raise CoreError("PDF_EMPTY_MARKDOWN", "待导出的 Markdown 内容不能为空", status_code=400)
        title = str(payload.get("title") or "导出文档")
        theme = str(payload.get("theme") or self._default_theme)
        await progress("rendering_pdf", 60, "正在通过同源分页引擎排版生成 PDF")
        pdf_bytes = await self._client.render_pdf(
            PdfRenderRequest(
                markdown=markdown,
                title=title,
                theme=theme,
                page_size=str(payload.get("page_size") or "A4"),
            )
        )
        safe_title = title.replace("/", "_").strip() or "report"
        return ArtifactResult(
            filename=f"{safe_title}.pdf",
            mime_type="application/pdf",
            content=pdf_bytes,
            summary_payload={"title": title, "theme": theme, "sizeBytes": len(pdf_bytes)},
        )


class PdfCapability:
    """同源分页 PDF 打印积木，一键向控制平面挂载工具与异步执行器。"""

    def __init__(
        self,
        pdf_client: PdfRenderClient,
        *,
        default_theme: str = "formal-report",
        modes: tuple[str, ...] = (),
    ) -> None:
        self._client = pdf_client
        self._default_theme = default_theme
        self._modes = frozenset(modes)

    @property
    def name(self) -> str:
        return "pdf"

    @property
    def version(self) -> str:
        return "0.1.0"

    def install(self, app: AgentRuntimeApp) -> None:
        """向控制平面注册 PDF 异步执行器与委派工具。"""
        app.register_executor(PdfExportExecutor(self._client, default_theme=self._default_theme))

        @local_tool(
            name="delegate_pdf_export",
            description="提交异步 PDF 分页排版导出任务并返回任务凭证与说明。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "文档标题"},
                    "markdown": {"type": "string", "description": "待排版渲染的 Markdown 内容"},
                    "theme": {"type": "string", "description": "排版主题名（如 formal-report）"},
                },
                "required": ["title", "markdown"],
            },
            modes=self._modes,
            risk_level=ToolRiskLevel.READ,
            pack="delivery",
            stage="交付",
            title="导出 PDF 文档",
        )
        async def delegate_pdf_export(args: dict[str, Any], ctx: AgentContext) -> ToolResult:
            _ = ctx
            task_uid = f"pdf_{uuid.uuid4().hex[:10]}"
            doc_title = str(args.get("title") or "导出文档")
            return ToolResult(
                ok=True,
                text="已登记 PDF 排版导出任务。",
                data={
                    "taskUid": task_uid,
                    "task_kind": "pdf_export",
                    "title": doc_title,
                    "markdown": str(args.get("markdown") or ""),
                    "theme": str(args.get("theme") or self._default_theme),
                },
                extra_events=[
                    {
                        "event": "async_task_created",
                        "data": {
                            "taskUid": task_uid,
                            "taskType": "pdf_export",
                            "title": doc_title,
                            "status": "queued",
                            "summaryPayload": dict(args),
                        },
                    }
                ],
            )

        app.register_tool(delegate_pdf_export)
