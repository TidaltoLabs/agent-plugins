"""PDF 分页渲染积木导出入口。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tidaltolabs.agent_plugins.pdf.client import (
    _MORPHDOC_REEXPORTS,
    PdfCapability,
    PdfClientConfig,
    PdfExportExecutor,
    PdfRenderClient,
    _load_morphdoc_attr,
)

if TYPE_CHECKING:
    from tidaltolabs.agent_plugins.pdf.client import (
        DEFAULT_MARGINS as DEFAULT_MARGINS,
    )
    from tidaltolabs.agent_plugins.pdf.client import (
        MorphdocClient as MorphdocClient,
    )
    from tidaltolabs.agent_plugins.pdf.client import (
        MorphdocError as MorphdocError,
    )
    from tidaltolabs.agent_plugins.pdf.client import (
        PdfRenderRequest as PdfRenderRequest,
    )
    from tidaltolabs.agent_plugins.pdf.client import (
        RenderedPdf as RenderedPdf,
    )
    from tidaltolabs.agent_plugins.pdf.client import (
        RenderedPreviewHtml as RenderedPreviewHtml,
    )
    from tidaltolabs.agent_plugins.pdf.client import (
        ReportThemeSummary as ReportThemeSummary,
    )
    from tidaltolabs.agent_plugins.pdf.client import (
        build_render_payload as build_render_payload,
    )
    from tidaltolabs.agent_plugins.pdf.client import (
        deep_merge_config as deep_merge_config,
    )
    from tidaltolabs.agent_plugins.pdf.client import (
        normalize_pdf_filename as normalize_pdf_filename,
    )


def __getattr__(name: str) -> Any:
    if name in _MORPHDOC_REEXPORTS:
        return _load_morphdoc_attr(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = [
    "DEFAULT_MARGINS",
    "MorphdocClient",
    "MorphdocError",
    "PdfCapability",
    "PdfClientConfig",
    "PdfExportExecutor",
    "PdfRenderClient",
    "PdfRenderRequest",
    "RenderedPdf",
    "RenderedPreviewHtml",
    "ReportThemeSummary",
    "build_render_payload",
    "deep_merge_config",
    "normalize_pdf_filename",
]
