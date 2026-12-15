"""同源分页 PDF 渲染服务客户端与异步导出积木（对齐 morphdoc HTTP 契约）。"""

from __future__ import annotations

import asyncio
import copy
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

from tidaltolabs.agent_plugins._version import __version__

if TYPE_CHECKING:
    from tidaltolabs.morphdoc import MorphdocClient, MorphdocError, RenderRequest

DEFAULT_MARGINS: dict[str, str] = {
    "top": "16mm",
    "right": "16mm",
    "bottom": "16mm",
    "left": "16mm",
}


def _parse_optional_bool(raw: Any) -> bool | None:
    """安全解析可选布尔参数，避免字符串 `\"false\"` 被 `bool()` 误判为 `True`。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in {"true", "1", "yes", "on"}:
            return True
        if norm in {"false", "0", "no", "off"}:
            return False
    return None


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
    """同源分页 PDF / 预览 HTML 渲染请求参数（对齐 morphdoc HTTP 契约，D15 theme 允许为 None）。"""

    markdown: str
    title: str = "专项报告"
    theme: str | None = None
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


def _deep_merge_dicts(
    base: Mapping[str, Any] | None,
    override: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if base is None and override is None:
        return None
    merged: dict[str, Any] = copy.deepcopy(dict(base)) if base is not None else {}
    if override is not None:
        for k, v in override.items():
            if isinstance(v, Mapping) and isinstance(merged.get(k), Mapping):
                merged[k] = _deep_merge_dicts(merged[k], v)
            else:
                merged[k] = copy.deepcopy(v)
    return merged


class PdfRenderClient:
    """对接 TidaltoLabs morphdoc 渲染服务的异步客户端（支持主题锁定、深合并预设与环回清洗透传）。"""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 60.0,
        max_concurrency: int | None = None,
        default_theme: str = "formal-report",
        locked_theme: str | None = None,
        default_margins: Mapping[str, str] | None = None,
        default_export_config: Mapping[str, Any] | None = None,
        default_echarts_auto_polish: bool | None = None,
        default_mermaid_auto_fallback: bool | None = None,
        strip_loopback_assets: bool = True,
    ) -> None:
        try:
            from tidaltolabs.morphdoc import MorphdocClient as _MorphdocClient
        except ImportError as exc:
            raise CoreError(
                "PDF_DEPENDENCY_MISSING",
                "缺少 tidaltolabs-morphdoc 依赖，请执行 `pip install tidaltolabs-agent-plugins[pdf]`。",
                status_code=500,
            ) from exc
        self._default_theme = str(default_theme or "").strip() or "formal-report"
        self._locked_theme = str(locked_theme).strip() if locked_theme and str(locked_theme).strip() else None
        self._default_margins: dict[str, str] | None = (
            copy.deepcopy(dict(default_margins)) if default_margins is not None else None
        )
        self._default_export_config: dict[str, Any] | None = (
            copy.deepcopy(dict(default_export_config)) if default_export_config is not None else None
        )
        self._default_echarts_auto_polish = default_echarts_auto_polish
        self._default_mermaid_auto_fallback = default_mermaid_auto_fallback
        self._strip_loopback_assets = bool(strip_loopback_assets)

        self._morphdoc: MorphdocClient = _MorphdocClient(
            base_url,
            api_key=api_key,
            http_client=http_client,
            timeout_seconds=timeout_seconds,
            max_concurrency=max_concurrency,
            strip_loopback_assets=self._strip_loopback_assets,
        )

    def build_render_payload(
        self,
        request: PdfRenderRequest,
        *,
        omit_empty_theme: bool = False,
        default_ext: str = "pdf",
    ) -> dict[str, Any]:
        """构建可直接提交至 morphdoc `/api/v1/render` 的规范 JSON 载荷（供宿主代理直接复用，替代私有方法调用）。"""
        return dict(
            self._to_render_request(request).to_payload(
                omit_empty_theme=omit_empty_theme,
                default_ext=default_ext,
            )
        )

    @staticmethod
    def _to_core_error(exc: MorphdocError) -> CoreError:
        code = exc.error_code.replace("MORPHDOC_", "PDF_")
        return CoreError(code, exc.message, status_code=exc.status_code)

    def resolve_effective_theme(self, request_theme: str | None = None) -> str:
        """按 `D15` 严格优先级解析最终排版主题：`locked_theme > request_theme > default_theme > formal-report`。"""
        req_theme = str(request_theme).strip() if request_theme is not None else ""
        return self._locked_theme or req_theme or self._default_theme or "formal-report"

    def _to_render_request(self, request: PdfRenderRequest) -> RenderRequest:
        from tidaltolabs.morphdoc import RenderRequest as _RenderRequest

        eff_theme = self.resolve_effective_theme(request.theme)
        eff_margins = _deep_merge_dicts(self._default_margins, request.margins)
        eff_export_cfg = _deep_merge_dicts(self._default_export_config, request.export_config)
        eff_echarts = (
            request.echarts_auto_polish
            if request.echarts_auto_polish is not None
            else self._default_echarts_auto_polish
        )
        eff_mermaid = (
            request.mermaid_auto_fallback
            if request.mermaid_auto_fallback is not None
            else self._default_mermaid_auto_fallback
        )

        return _RenderRequest(
            markdown=request.markdown,
            title=request.title,
            theme=eff_theme,
            page_size=request.page_size,
            header_text=request.header_text,
            footer_text=request.footer_text,
            paper_size=request.paper_size,
            orientation=request.orientation,
            margins=eff_margins,
            include_cover=request.include_cover,
            scale=request.scale,
            file_name=request.file_name,
            export_config=eff_export_cfg,
            echarts_auto_polish=eff_echarts,
            mermaid_auto_fallback=eff_mermaid,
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
    ) -> list[ReportThemeSummary]:
        """获取可用排版主题列表并返回强类型 `ReportThemeSummary`（支持白名单、边距归一化与静态兜底）。"""
        themes: list[dict[str, Any]] = await self._morphdoc.list_themes(
            allowed_theme_ids=allowed_theme_ids,
            fallback_themes=fallback_themes,
            timeout_seconds=timeout_seconds,
        )
        summaries: list[ReportThemeSummary] = []
        for item in themes:
            raw_profiles = item.get("compatibleProfiles")
            if raw_profiles is None:
                raw_profiles = item.get("compatible_profiles")
            profiles = (
                tuple(str(p) for p in raw_profiles)
                if isinstance(raw_profiles, Sequence) and not isinstance(raw_profiles, (str, bytes))
                else ()
            )
            raw_margins = item.get("defaultMargins")
            if raw_margins is None:
                raw_margins = item.get("default_margins")
            margins = dict(raw_margins) if isinstance(raw_margins, Mapping) else None
            default_cover = bool(
                item["defaultCover"] if "defaultCover" in item else item.get("default_cover", False)
            )
            summaries.append(
                ReportThemeSummary(
                    id=str(item.get("id") or ""),
                    name=str(item.get("name") or item.get("id") or ""),
                    description=str(item.get("description") or ""),
                    compatible_profiles=profiles,
                    default_margins=margins,
                    default_cover=default_cover,
                )
            )
        return summaries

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

    async def __aenter__(self) -> PdfRenderClient:
        await self._morphdoc.__aenter__()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self._morphdoc.__aexit__(exc_type, exc, tb)

    async def aclose(self) -> None:
        """释放自持的异步 HTTP 连接池。"""
        await self._morphdoc.aclose()


class PdfExportExecutor:
    """将 Markdown 文档转绘为可下载 PDF 产物的异步执行器。"""

    def __init__(self, pdf_client: PdfRenderClient, *, default_theme: str | None = None) -> None:
        self._client = pdf_client
        self._default_theme = str(default_theme).strip() if default_theme and str(default_theme).strip() else None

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
        _ = task_uid
        if await ctx.is_cancelled():
            raise asyncio.CancelledError("PDF 导出任务已取消")
        markdown = str(payload.get("markdown") or "").strip()
        if not markdown:
            raise CoreError("PDF_EMPTY_MARKDOWN", "待导出的 Markdown 内容不能为空", status_code=400)
        title = str(payload.get("title") or "导出文档")
        raw_theme = payload.get("theme")
        req_theme = str(raw_theme).strip() if raw_theme and str(raw_theme).strip() else self._default_theme
        page_size = str(payload.get("pageSize") or payload.get("page_size") or "A4")
        header_text = str(payload.get("headerText") or payload.get("header_text") or "")
        footer_text = str(payload.get("footerText") or payload.get("footer_text") or "")
        paper_size = payload.get("paperSize") if "paperSize" in payload else payload.get("paper_size")
        orientation = payload.get("orientation")
        raw_margins = payload.get("margins")
        margins = dict(raw_margins) if isinstance(raw_margins, Mapping) else None
        include_cover = _parse_optional_bool(
            payload["includeCover"] if "includeCover" in payload else payload.get("include_cover")
        )
        raw_scale = payload.get("scale")
        scale = float(raw_scale) if isinstance(raw_scale, (int, float)) and not isinstance(raw_scale, bool) else None
        file_name = payload.get("fileName") if "fileName" in payload else payload.get("file_name")
        raw_export_cfg = (
            payload["exportConfig"] if "exportConfig" in payload else payload.get("export_config")
        )
        export_config = dict(raw_export_cfg) if isinstance(raw_export_cfg, Mapping) else None
        echarts_auto_polish = _parse_optional_bool(
            payload["echartsAutoPolish"]
            if "echartsAutoPolish" in payload
            else payload.get("echarts_auto_polish")
        )
        mermaid_auto_fallback = _parse_optional_bool(
            payload["mermaidAutoFallback"]
            if "mermaidAutoFallback" in payload
            else payload.get("mermaid_auto_fallback")
        )
        extra_css = payload.get("extraCss") if "extraCss" in payload else payload.get("extra_css")
        await progress("rendering_pdf", 60, "正在通过同源分页引擎排版生成 PDF")
        request = PdfRenderRequest(
            markdown=markdown,
            title=title,
            theme=req_theme,
            page_size=page_size,
            header_text=header_text,
            footer_text=footer_text,
            paper_size=str(paper_size) if paper_size is not None else None,
            orientation=str(orientation) if orientation is not None else None,
            margins=margins,
            include_cover=include_cover,
            scale=scale,
            file_name=str(file_name) if file_name is not None else None,
            export_config=export_config,
            echarts_auto_polish=echarts_auto_polish,
            mermaid_auto_fallback=mermaid_auto_fallback,
            extra_css=str(extra_css) if extra_css is not None else None,
        )
        resolved_file_name: str | None = str(file_name) if file_name is not None else None
        resolved_theme = (
            self._client.resolve_effective_theme(req_theme)
            if hasattr(self._client, "resolve_effective_theme")
            else (req_theme or "formal-report")
        )
        if hasattr(self._client, "render_pdf_artifact"):
            rendered = await self._client.render_pdf_artifact(request)
            pdf_bytes = rendered.pdf_bytes
            if getattr(rendered, "file_name", None):
                resolved_file_name = rendered.file_name
            if getattr(rendered, "theme_id", None):
                resolved_theme = str(rendered.theme_id)
        else:
            pdf_bytes = await self._client.render_pdf(request)
        if await ctx.is_cancelled():
            raise asyncio.CancelledError("PDF 导出任务已取消")
        return ArtifactResult(
            filename=normalize_pdf_filename(resolved_file_name, fallback_title=title),
            mime_type="application/pdf",
            content=pdf_bytes,
            summary_payload={"title": title, "theme": resolved_theme, "sizeBytes": len(pdf_bytes)},
        )


class PdfCapability:
    """同源分页 PDF 打印积木，一键向控制平面挂载工具与异步执行器。"""

    def __init__(
        self,
        pdf_client: PdfRenderClient,
        *,
        default_theme: str | None = None,
        modes: tuple[str, ...] = (),
    ) -> None:
        self._client = pdf_client
        self._default_theme = str(default_theme).strip() if default_theme and str(default_theme).strip() else None
        self._modes = frozenset(modes)

    @property
    def name(self) -> str:
        return "pdf"

    @property
    def version(self) -> str:
        return __version__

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
                    "theme": {"type": "string", "description": "排版主题名（如 formal-report / business-brief）"},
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
            task_uid = f"pdf_{uuid.uuid4().hex[:10]}"
            doc_title = str(args.get("title") or "导出文档")
            raw_theme = args.get("theme")
            req_theme = str(raw_theme).strip() if raw_theme and str(raw_theme).strip() else self._default_theme
            resolved_theme = (
                self._client.resolve_effective_theme(req_theme)
                if hasattr(self._client, "resolve_effective_theme")
                else (req_theme or "formal-report")
            )
            exec_payload = {
                **dict(args),
                "taskUid": task_uid,
                "taskKind": "pdf_export",
                "title": doc_title,
                "markdown": str(args.get("markdown") or ""),
                "theme": resolved_theme,
            }
            if ctx.dispatch_payload_store is not None:
                await ctx.dispatch_payload_store.stash(task_uid, exec_payload)
                summary_payload = {
                    k: v
                    for k, v in exec_payload.items()
                    if k not in {"markdown"}
                }
            else:
                summary_payload = dict(args)
            return ToolResult(
                ok=True,
                text="已登记 PDF 排版导出任务。",
                data={
                    "taskUid": task_uid,
                    "taskKind": "pdf_export",
                    "title": doc_title,
                    "markdown": str(args.get("markdown") or ""),
                    "theme": resolved_theme,
                },
                extra_events=[
                    {
                        "event": "async_task_created",
                        "data": {
                            "taskUid": task_uid,
                            "taskType": "pdf_export",
                            "title": doc_title,
                            "status": "queued",
                            "summaryPayload": summary_payload,
                        },
                    }
                ],
            )

        app.register_tool(delegate_pdf_export)
