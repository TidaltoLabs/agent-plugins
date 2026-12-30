"""PDF 渲染窄端口协议、零依赖请求 DTO 与内存参考桩（零 `morphdoc` / `httpx` 依赖）。"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n\x00]+')


def _sanitize_filename_stem(raw: str | None) -> str:
    """过滤非法字符及 Unicode 控制/格式（含 Bidi）字符并剥离尾随扩展名。"""
    if raw is None:
        return ""
    replaced = _UNSAFE_FILENAME_RE.sub("_", str(raw))
    filtered = "".join(ch for ch in replaced if unicodedata.category(ch) not in ("Cc", "Cf"))
    cleaned = filtered.replace("..", "_").strip(" ._")
    if cleaned.lower().endswith(".pdf"):
        cleaned = cleaned[:-4].strip(" ._")
    elif cleaned.lower().endswith(".md"):
        cleaned = cleaned[:-3].strip(" ._")
    return cleaned


def fallback_normalize_pdf_filename(source_file_name: str | None, fallback_title: str | None = None) -> str:
    """在未安装 `tidaltolabs-morphdoc` 时，将源文件名或标题清洗为安全的 `.pdf` 文件名。"""
    cleaned = _sanitize_filename_stem(source_file_name)
    if not cleaned:
        cleaned = _sanitize_filename_stem(fallback_title)
    if not cleaned:
        cleaned = "document"
    return f"{cleaned}.pdf"


@dataclass(frozen=True)
class SimplePdfRenderRequest:
    """零依赖 PDF 渲染请求 DTO（字段与 `tidaltolabs.morphdoc.PdfRenderRequest` 保持对齐）。"""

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
    locked_theme: str | None = None
    breaks: bool | None = None
    enable_block_styler: bool | None = None


@dataclass(frozen=True)
class SimpleReportThemeSummary:
    """零依赖主题摘要 DTO（字段对齐 `tidaltolabs.morphdoc.ReportThemeSummary`）。"""

    id: str
    name: str
    description: str = ""
    compatible_profiles: tuple[str, ...] = ()
    default_margins: Mapping[str, str] | None = None
    default_cover: bool = False
    locked: bool = False


@dataclass(frozen=True)
class SimpleRenderedPreviewHtml:
    """零依赖分页预览 HTML 响应 DTO（字段对齐 `tidaltolabs.morphdoc.RenderedPreviewHtml`）。"""

    html: str
    page_count: int = 1
    body_page_count: int = 1
    theme_id: str = "formal-report"
    render_ms: int = 0
    blocked_requests: int = 0
    diagnostics: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class SimpleRenderedPdf:
    """零依赖 PDF 渲染产物 DTO（字段对齐 `tidaltolabs.morphdoc.RenderedPdf`）。"""

    pdf_bytes: bytes
    file_name: str
    page_count: int = 1
    body_page_count: int = 1
    theme_id: str = "formal-report"
    render_ms: int = 0


@runtime_checkable
class PdfRendererPort(Protocol):
    """PDF 渲染后端窄端口（`PdfRenderClient` 与内存参考桩均天然满足）。"""

    async def list_themes(
        self,
        *,
        allowed_theme_ids: Sequence[str] | None = None,
        fallback_themes: Sequence[Mapping[str, Any]] | None = None,
        timeout_seconds: float = 5.0,
    ) -> Sequence[Any]: ...

    async def render_preview_html(
        self,
        request: Any,
        *,
        timeout_seconds: float | None = None,
    ) -> Any: ...

    async def render_pdf_artifact(
        self,
        request: Any,
        *,
        timeout_seconds: float | None = None,
    ) -> Any: ...

    async def render_pdf(
        self,
        request: Any,
        *,
        timeout_seconds: float | None = None,
    ) -> bytes: ...

    async def aclose(self) -> None: ...


@dataclass
class InMemoryPdfRenderer:
    """内存级 `PdfRendererPort` 参考桩（用于离线单测与无 `morphdoc` 环境契约校验）。"""

    pdf_bytes: bytes = b"%PDF-1.4\n%in-memory-stub\n%%EOF\n"
    preview_html: str = "<html><body><p>preview</p></body></html>"
    default_theme: str = "formal-report"
    locked_theme: str | None = None
    themes: Sequence[SimpleReportThemeSummary] = (
        SimpleReportThemeSummary(id="formal-report", name="Formal Report"),
        SimpleReportThemeSummary(id="business-brief", name="Business Brief"),
    )
    requests: list[Any] = field(default_factory=list)
    closed: bool = False

    def resolve_effective_theme(self, request_theme: str | None = None) -> str:
        """按 `locked_theme > request_theme > default_theme > formal-report` 解析主题。"""
        req_theme = str(request_theme).strip() if request_theme is not None else ""
        return self.locked_theme or req_theme or self.default_theme or "formal-report"

    async def list_themes(
        self,
        *,
        allowed_theme_ids: Sequence[str] | None = None,
        fallback_themes: Sequence[Mapping[str, Any]] | None = None,
        timeout_seconds: float = 5.0,
    ) -> list[SimpleReportThemeSummary]:
        """返回内存主题列表（支持 `allowed_theme_ids` 过滤与 `fallback_themes` 回退）。"""
        _ = timeout_seconds
        source = list(self.themes)
        if not source and fallback_themes:
            source = [
                SimpleReportThemeSummary(
                    id=str(item.get("id") or ""),
                    name=str(item.get("name") or item.get("id") or ""),
                    description=str(item.get("description") or ""),
                )
                for item in fallback_themes
            ]
        if allowed_theme_ids is not None:
            allowed = {str(tid).strip() for tid in allowed_theme_ids if str(tid).strip()}
            source = [t for t in source if t.id in allowed]
        return source

    async def render_preview_html(
        self,
        request: Any,
        *,
        timeout_seconds: float | None = None,
    ) -> SimpleRenderedPreviewHtml:
        """记录请求并返回内存分页预览 HTML。"""
        _ = timeout_seconds
        self.requests.append(request)
        theme_id = self.resolve_effective_theme(getattr(request, "theme", None))
        return SimpleRenderedPreviewHtml(html=self.preview_html, theme_id=theme_id)

    async def render_pdf_artifact(
        self,
        request: Any,
        *,
        timeout_seconds: float | None = None,
    ) -> SimpleRenderedPdf:
        """记录请求并返回内存 PDF 产物。"""
        _ = timeout_seconds
        self.requests.append(request)
        theme_id = self.resolve_effective_theme(getattr(request, "theme", None))
        file_name = fallback_normalize_pdf_filename(
            getattr(request, "file_name", None),
            fallback_title=getattr(request, "title", None),
        )
        return SimpleRenderedPdf(
            pdf_bytes=self.pdf_bytes,
            file_name=file_name,
            theme_id=theme_id,
        )

    async def render_pdf(
        self,
        request: Any,
        *,
        timeout_seconds: float | None = None,
    ) -> bytes:
        """记录请求并返回内存 PDF 字节流。"""
        artifact = await self.render_pdf_artifact(request, timeout_seconds=timeout_seconds)
        return artifact.pdf_bytes

    async def aclose(self) -> None:
        """标记内存桩已关闭。"""
        self.closed = True


__all__ = [
    "InMemoryPdfRenderer",
    "PdfRendererPort",
    "SimplePdfRenderRequest",
    "SimpleRenderedPdf",
    "SimpleRenderedPreviewHtml",
    "SimpleReportThemeSummary",
    "fallback_normalize_pdf_filename",
]
