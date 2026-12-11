"""同源分页 PDF 渲染服务客户端与异步导出积木（对齐 morphdoc-server v0.5.0 HTTP 契约）。"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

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

if TYPE_CHECKING:
    from tidaltolabs.morphdoc import MorphdocClient, MorphdocError, RenderRequest

DEFAULT_MARGINS: dict[str, str] = {
    "top": "16mm",
    "right": "16mm",
    "bottom": "16mm",
    "left": "16mm",
}


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or str(value).strip() == "":
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def normalize_pdf_filename(source_file_name: str | None, fallback_title: str | None = None) -> str:
    """将源 `.md` 文件名或标题清洗为安全的 `.pdf` 下载文件名。"""
    raw = (source_file_name or fallback_title or "专项报告").strip()
    if raw.lower().endswith(".md"):
        raw = raw[:-3]
    elif raw.lower().endswith(".pdf"):
        raw = raw[:-4]
    cleaned = "".join("_" if ch in '\\/:*?"<>|\r\n' else ch for ch in raw).strip()
    return f"{cleaned or '专项报告'}.pdf"


@dataclass(frozen=True)
class PdfRenderRequest:
    """同源分页 PDF / 预览 HTML 渲染请求参数（兼容 morphdoc-server v0.5.0）。"""

    markdown: str
    title: str = "专项报告"
    theme: str = "formal-report"
    page_size: str = "A4"
    header_text: str = ""
    footer_text: str = ""
    paper_size: str | None = None
    orientation: str | None = None
    margins: Mapping[str, str] | None = None
    include_cover: bool | None = None
    scale: float | None = None
    file_name: str | None = None
    export_config: Mapping[str, Any] | None = None
    echarts_auto_polish: bool | None = None
    mermaid_auto_fallback: bool | None = None
    extra_css: str | None = None


@dataclass(frozen=True)
class ReportThemeSummary:
    """报告排版主题摘要元数据。"""

    id: str
    name: str
    description: str = ""
    compatible_profiles: tuple[str, ...] = ()
    default_margins: Mapping[str, str] | None = None
    default_cover: bool = False


@dataclass(frozen=True)
class RenderedPreviewHtml:
    """同源分页预览 HTML 渲染产物。"""

    html: str
    page_count: int
    body_page_count: int
    theme_id: str
    render_ms: int
    blocked_requests: int
    diagnostics: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class RenderedPdf:
    """可搜索同源分页 PDF 二进制渲染产物。"""

    pdf_bytes: bytes
    file_name: str
    page_count: int
    body_page_count: int
    theme_id: str
    render_ms: int


def _normalize_themes_payload(
    raw_themes: Sequence[Any],
    *,
    allowed_theme_ids: Sequence[str] | None,
) -> list[dict[str, Any]]:
    order_map: dict[str, int] | None = (
        {tid: idx for idx, tid in enumerate(allowed_theme_ids)} if allowed_theme_ids is not None else None
    )
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_themes:
        if not isinstance(raw, Mapping):
            continue
        tid = str(raw.get("id") or "").strip()
        if not tid or tid in seen:
            continue
        if order_map is not None and tid not in order_map:
            continue
        seen.add(tid)

        raw_margins = raw.get("defaultMargins")
        if not isinstance(raw_margins, Mapping):
            page_defaults = raw.get("pageDefaults")
            if isinstance(page_defaults, Mapping) and isinstance(page_defaults.get("margins"), Mapping):
                raw_margins = page_defaults["margins"]
        margins = dict(DEFAULT_MARGINS)
        if isinstance(raw_margins, Mapping):
            for edge in ("top", "right", "bottom", "left"):
                val = raw_margins.get(edge)
                if val is not None and str(val).strip():
                    margins[edge] = str(val).strip()

        raw_profiles = raw.get("compatibleProfiles")
        profiles = (
            [str(p) for p in raw_profiles]
            if isinstance(raw_profiles, Sequence) and not isinstance(raw_profiles, (str, bytes))
            else []
        )
        out.append(
            {
                "id": tid,
                "name": str(raw.get("name") or tid),
                "description": str(raw.get("description") or ""),
                "compatibleProfiles": profiles,
                "defaultMargins": margins,
                "defaultCover": bool(raw.get("defaultCover", False)),
            }
        )
    if order_map is not None:
        out.sort(key=lambda item: order_map[str(item["id"])])
    return out


class PdfRenderClient:
    """对接 TidaltoLabs morphdoc-server v0.5.0+ 的异步客户端（底层委托 MorphdocClient）。"""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 60.0,
        max_concurrency: int | None = None,
    ) -> None:
        try:
            from tidaltolabs.morphdoc import MorphdocClient as _MorphdocClient
        except ImportError as exc:
            raise CoreError(
                "PDF_DEPENDENCY_MISSING",
                "缺少 tidaltolabs-morphdoc 依赖，请执行 `pip install tidaltolabs-agent-plugins[pdf]`。",
                status_code=500,
            ) from exc
        self._morphdoc: MorphdocClient = _MorphdocClient(
            base_url,
            api_key=api_key,
            http_client=http_client,
            timeout_seconds=timeout_seconds,
            max_concurrency=max_concurrency,
        )

    @staticmethod
    def _to_core_error(exc: MorphdocError) -> CoreError:
        code = exc.error_code.replace("MORPHDOC_", "PDF_")
        return CoreError(code, exc.message, status_code=exc.status_code)

    @staticmethod
    def _to_render_request(request: PdfRenderRequest) -> RenderRequest:
        from tidaltolabs.morphdoc import RenderRequest as _RenderRequest

        return _RenderRequest(
            markdown=request.markdown,
            title=request.title,
            theme=request.theme,
            page_size=request.page_size,
            header_text=request.header_text,
            footer_text=request.footer_text,
            paper_size=request.paper_size,
            orientation=request.orientation,
            margins=request.margins,
            include_cover=request.include_cover,
            scale=request.scale,
            file_name=request.file_name,
            export_config=request.export_config,
            echarts_auto_polish=request.echarts_auto_polish,
            mermaid_auto_fallback=request.mermaid_auto_fallback,
            extra_css=request.extra_css,
        )

    async def health_check(self) -> bool:
        """检查分页 PDF 渲染服务是否健康就绪（GET /health/ready）。"""
        return bool(await self._morphdoc.health_check())

    async def list_themes(
        self,
        *,
        allowed_theme_ids: Sequence[str] | None = None,
        fallback_themes: Sequence[Mapping[str, Any]] | None = None,
        timeout_seconds: float = 5.0,
    ) -> list[dict[str, Any]]:
        """获取可用排版主题列表（支持白名单排序过滤、边距归一化与静态兜底）。"""
        themes: list[dict[str, Any]] = await self._morphdoc.list_themes(
            allowed_theme_ids=allowed_theme_ids,
            fallback_themes=fallback_themes,
            timeout_seconds=timeout_seconds,
        )
        return themes

    async def render_preview_html(
        self,
        request: PdfRenderRequest,
        *,
        timeout_seconds: float | None = None,
    ) -> RenderedPreviewHtml:
        """调用 morphdoc-server 生成同源独立分页预览 HTML。"""
        from tidaltolabs.morphdoc import MorphdocError as _MorphdocError

        try:
            art = await self._morphdoc.render_preview_html(
                self._to_render_request(request),
                timeout_seconds=timeout_seconds,
            )
        except _MorphdocError as exc:
            raise self._to_core_error(exc) from exc
        return RenderedPreviewHtml(
            html=art.html,
            page_count=art.page_count,
            body_page_count=art.body_page_count,
            theme_id=art.theme_id,
            render_ms=art.render_ms,
            blocked_requests=art.blocked_requests,
            diagnostics=art.diagnostics,
        )

    async def render_pdf_artifact(
        self,
        request: PdfRenderRequest,
        *,
        timeout_seconds: float | None = None,
    ) -> RenderedPdf:
        """调用 morphdoc-server 生成可搜索矢量 PDF 并强校验 `%PDF-` 魔数与响应头。"""
        from tidaltolabs.morphdoc import MorphdocError as _MorphdocError

        try:
            art = await self._morphdoc.render_pdf_artifact(
                self._to_render_request(request),
                timeout_seconds=timeout_seconds,
            )
        except _MorphdocError as exc:
            raise self._to_core_error(exc) from exc
        return RenderedPdf(
            pdf_bytes=art.pdf_bytes,
            file_name=art.file_name,
            page_count=art.page_count,
            body_page_count=art.body_page_count,
            theme_id=art.theme_id,
            render_ms=art.render_ms,
        )

    async def render_pdf(self, request: PdfRenderRequest, *, timeout_seconds: float | None = None) -> bytes:
        """将 Markdown 正文渲染为同源分页 PDF 二进制字节流。"""
        artifact = await self.render_pdf_artifact(request, timeout_seconds=timeout_seconds)
        return artifact.pdf_bytes

    async def aclose(self) -> None:
        """释放自持的异步 HTTP 连接池。"""
        await self._morphdoc.aclose()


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
        return "0.3.0"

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
                    "theme": {"type": "string", "description": "排版主题名（如 formal-feasibility）"},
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
