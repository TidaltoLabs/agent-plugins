"""同源分页 PDF 渲染服务客户端与异步导出积木（对齐 morphdoc-server v0.5.0 HTTP 契约）。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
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
    """对接 TidaltoLabs morphdoc-server v0.5.0 HTTP 接口的异步客户端。"""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 60.0,
        max_concurrency: int | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = (api_key or "").strip()
        self._timeout_seconds = float(timeout_seconds)
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=self._timeout_seconds)
        self._sem: asyncio.Semaphore | None = (
            asyncio.Semaphore(max(1, int(max_concurrency))) if max_concurrency is not None else None
        )

    def _headers(self) -> dict[str, str]:
        if not self._api_key:
            return {}
        return {
            "Authorization": f"Bearer {self._api_key}",
            "X-API-Key": self._api_key,
        }

    @staticmethod
    def _extract_error_message(resp: httpx.Response, default_msg: str) -> str:
        try:
            data = resp.json()
            if isinstance(data, Mapping) and data.get("message"):
                return str(data["message"])
        except Exception:
            pass
        return default_msg

    @classmethod
    def _map_upstream_error(cls, resp: httpx.Response) -> CoreError:
        st = int(resp.status_code)
        if st in (400, 422):
            return CoreError(
                "PDF_INVALID_PARAMS",
                cls._extract_error_message(resp, "报告排版参数非法"),
                status_code=400,
            )
        if st == 413:
            return CoreError("PDF_PAYLOAD_TOO_LARGE", "报告 Markdown 正文体积过大，无法渲染为分页 PDF", status_code=413)
        if st == 429:
            return CoreError("PDF_QUEUE_FULL", "PDF 渲染服务当前排队较满，请稍后再试", status_code=429)
        if st == 504:
            return CoreError("PDF_RENDER_TIMEOUT", "报告分页渲染超时，请适当缩减篇幅或稍后重试", status_code=504)
        return CoreError(
            "PDF_RENDER_FAILED",
            cls._extract_error_message(resp, f"PDF 渲染服务返回异常状态 HTTP {st}"),
            status_code=502,
        )

    @staticmethod
    def _build_payload(request: PdfRenderRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "markdown": request.markdown,
            "theme": request.theme,
            "paperSize": request.paper_size or request.page_size or "A4",
        }
        if request.orientation:
            payload["orientation"] = request.orientation
        if request.margins is not None:
            payload["margins"] = {str(k): str(v) for k, v in request.margins.items()}
        if request.include_cover is not None:
            payload["includeCover"] = bool(request.include_cover)
        if request.scale is not None:
            payload["scale"] = float(request.scale)
        if request.file_name:
            payload["fileName"] = request.file_name
        elif request.title:
            payload["fileName"] = normalize_pdf_filename(request.title, request.title)
        if request.export_config is not None:
            payload["exportConfig"] = dict(request.export_config)
        if request.echarts_auto_polish is not None:
            payload["echartsAutoPolish"] = bool(request.echarts_auto_polish)
        if request.mermaid_auto_fallback is not None:
            payload["mermaidAutoFallback"] = bool(request.mermaid_auto_fallback)
        if request.extra_css:
            payload["extraCss"] = request.extra_css
        if request.header_text:
            payload["headerText"] = request.header_text
        if request.footer_text:
            payload["footerText"] = request.footer_text
        return payload

    async def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        timeout_seconds: float | None = None,
    ) -> httpx.Response:
        url = f"{self._base_url}{path}"
        eff_timeout = float(timeout_seconds if timeout_seconds is not None else self._timeout_seconds)

        async def _send() -> httpx.Response:
            return await self._client.post(url, json=payload, headers=self._headers(), timeout=eff_timeout)

        try:
            if self._sem is not None:
                async with self._sem:
                    resp = await _send()
            else:
                resp = await _send()
        except httpx.TimeoutException as exc:
            raise CoreError("PDF_RENDER_TIMEOUT", f"调用 PDF 渲染服务超时: {exc}", status_code=504) from exc
        except httpx.HTTPError as exc:
            raise CoreError("PDF_SERVICE_UNAVAILABLE", f"连接 PDF 渲染服务失败: {exc}", status_code=503) from exc

        if resp.status_code >= 400:
            raise self._map_upstream_error(resp)
        return resp

    async def health_check(self) -> bool:
        """检查分页 PDF 渲染服务是否健康就绪（GET /health/ready）。"""
        try:
            resp = await self._client.get(f"{self._base_url}/health/ready", headers=self._headers(), timeout=5.0)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    async def list_themes(
        self,
        *,
        allowed_theme_ids: Sequence[str] | None = None,
        fallback_themes: Sequence[Mapping[str, Any]] | None = None,
        timeout_seconds: float = 5.0,
    ) -> list[dict[str, Any]]:
        """获取可用排版主题列表（支持白名单排序过滤、边距归一化与静态兜底）。"""
        try:
            resp = await self._client.get(
                f"{self._base_url}/api/v1/themes",
                headers=self._headers(),
                timeout=timeout_seconds,
            )
            if resp.status_code == 200:
                data = resp.json()
                raw_themes = data.get("themes") if isinstance(data, Mapping) else None
                if isinstance(raw_themes, Sequence) and not isinstance(raw_themes, (str, bytes)):
                    normalized = _normalize_themes_payload(
                        raw_themes,
                        allowed_theme_ids=allowed_theme_ids,
                    )
                    if normalized:
                        return normalized
        except Exception:
            pass
        if fallback_themes is not None:
            return [dict(item) for item in fallback_themes]
        return []

    async def render_preview_html(
        self,
        request: PdfRenderRequest,
        *,
        timeout_seconds: float | None = None,
    ) -> RenderedPreviewHtml:
        """调用 morphdoc-server 生成同源独立分页预览 HTML。"""
        resp = await self._post(
            "/api/v1/render/preview-html",
            self._build_payload(request),
            timeout_seconds=timeout_seconds,
        )
        try:
            data = resp.json()
        except Exception as exc:
            raise CoreError("PDF_INVALID_ARTIFACT", "报告分页预览响应格式无效", status_code=502) from exc

        if not isinstance(data, Mapping):
            raise CoreError("PDF_INVALID_ARTIFACT", "报告分页预览响应格式无效", status_code=502)

        html = str(data.get("html") or "")
        if not html:
            raise CoreError("PDF_INVALID_ARTIFACT", "未能生成有效的分页预览 HTML", status_code=502)

        raw_diags = data.get("diagnostics")
        diags = (
            tuple(dict(d) for d in raw_diags if isinstance(d, Mapping))
            if isinstance(raw_diags, Sequence) and not isinstance(raw_diags, (str, bytes))
            else ()
        )
        return RenderedPreviewHtml(
            html=html,
            page_count=max(1, _safe_int(data.get("pageCount"), 1)),
            body_page_count=max(1, _safe_int(data.get("bodyPageCount") or data.get("pageCount"), 1)),
            theme_id=str(data.get("themeId") or request.theme),
            render_ms=max(0, _safe_int(data.get("renderMs"), 0)),
            blocked_requests=max(0, _safe_int(data.get("blockedRequests"), 0)),
            diagnostics=diags,
        )

    async def render_pdf_artifact(
        self,
        request: PdfRenderRequest,
        *,
        timeout_seconds: float | None = None,
    ) -> RenderedPdf:
        """调用 morphdoc-server 生成可搜索矢量 PDF 并强校验 `%PDF-` 魔数与响应头。"""
        target_name = normalize_pdf_filename(request.file_name or request.title, request.title)
        payload = self._build_payload(request)
        payload["fileName"] = target_name
        resp = await self._post("/api/v1/render/pdf", payload, timeout_seconds=timeout_seconds)

        pdf_bytes = bytes(resp.content)
        if not pdf_bytes or not pdf_bytes.startswith(b"%PDF-"):
            raise CoreError("PDF_INVALID_ARTIFACT", "PDF 渲染容器未返回有效 `%PDF-` 文件流", status_code=502)

        hdrs = resp.headers
        return RenderedPdf(
            pdf_bytes=pdf_bytes,
            file_name=target_name,
            page_count=max(1, _safe_int(hdrs.get("x-page-count"), 1)),
            body_page_count=max(1, _safe_int(hdrs.get("x-body-page-count") or hdrs.get("x-page-count"), 1)),
            theme_id=str(hdrs.get("x-theme-id") or request.theme),
            render_ms=max(0, _safe_int(hdrs.get("x-render-ms"), 0)),
        )

    async def render_pdf(self, request: PdfRenderRequest, *, timeout_seconds: float | None = None) -> bytes:
        """将 Markdown 正文渲染为同源分页 PDF 二进制字节流。"""
        artifact = await self.render_pdf_artifact(request, timeout_seconds=timeout_seconds)
        return artifact.pdf_bytes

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
        return "0.2.0"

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
