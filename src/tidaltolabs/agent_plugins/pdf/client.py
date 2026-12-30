"""同源分页 PDF 渲染服务薄桥接客户端与异步导出积木（核心 DTO 与客户端能力已收敛至 `tidaltolabs-morphdoc`）。"""

from __future__ import annotations

import asyncio
import importlib
import ssl
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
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
from tidaltolabs.agent_plugins.pdf.ports import (
    PdfRendererPort,
    SimplePdfRenderRequest,
    fallback_normalize_pdf_filename,
)

if TYPE_CHECKING:
    from tidaltolabs.morphdoc import (
        DEFAULT_MARGINS as DEFAULT_MARGINS,
    )
    from tidaltolabs.morphdoc import (
        MorphdocClient as MorphdocClient,
    )
    from tidaltolabs.morphdoc import (
        MorphdocError as MorphdocError,
    )
    from tidaltolabs.morphdoc import (
        PdfRenderRequest as PdfRenderRequest,
    )
    from tidaltolabs.morphdoc import (
        RenderedPdf as RenderedPdf,
    )
    from tidaltolabs.morphdoc import (
        RenderedPreviewHtml as RenderedPreviewHtml,
    )
    from tidaltolabs.morphdoc import (
        ReportThemeSummary as ReportThemeSummary,
    )
    from tidaltolabs.morphdoc import (
        build_render_payload as build_render_payload,
    )
    from tidaltolabs.morphdoc import (
        deep_merge_config as deep_merge_config,
    )
    from tidaltolabs.morphdoc import (
        normalize_pdf_filename as normalize_pdf_filename,
    )

_MORPHDOC_REEXPORTS: frozenset[str] = frozenset(
    {
        "DEFAULT_MARGINS",
        "MorphdocClient",
        "MorphdocError",
        "PdfRenderRequest",
        "RenderedPdf",
        "RenderedPreviewHtml",
        "ReportThemeSummary",
        "build_render_payload",
        "deep_merge_config",
        "normalize_pdf_filename",
    }
)


def _load_morphdoc_attr(name: str) -> Any:
    """按需从可选依赖 `tidaltolabs.morphdoc` 懒加载符号。"""
    try:
        mod = importlib.import_module("tidaltolabs.morphdoc")
    except ImportError as exc:
        raise CoreError(
            "PDF_DEPENDENCY_MISSING",
            "缺少 tidaltolabs-morphdoc 依赖，请执行 `pip install tidaltolabs-agent-plugins[pdf]`。",
            status_code=500,
        ) from exc
    return getattr(mod, name)


def __getattr__(name: str) -> Any:
    if name in _MORPHDOC_REEXPORTS:
        return _load_morphdoc_attr(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)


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


@dataclass(frozen=True, kw_only=True)
class PdfClientConfig:
    """`PdfRenderClient` 连接、鉴权、主题与排版默认配置对象。"""

    api_key: str | None = None
    http_client: httpx.AsyncClient | None = None
    timeout_seconds: float = 60.0
    max_concurrency: int | None = None
    default_theme: str = "formal-report"
    locked_theme: str | None = None
    default_margins: Mapping[str, str] | None = None
    default_export_config: Mapping[str, Any] | None = None
    default_echarts_auto_polish: bool | None = None
    default_mermaid_auto_fallback: bool | None = None
    strip_loopback_assets: bool = True
    loop_isolated_client: bool = False
    http_limits: httpx.Limits | None = None
    verify: bool | str | ssl.SSLContext = True


class PdfRenderClient:
    """面向 Agent 编排的 MorphDoc 异步客户端薄桥接（将 `MorphdocError` 统一转为 `CoreError`）。"""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        morphdoc_client: MorphdocClient | None = None,
        config: PdfClientConfig | None = None,
    ) -> None:
        if (base_url is None) == (morphdoc_client is None):
            raise ValueError("PdfRenderClient 必须且只能传入 base_url 或 morphdoc_client 其中之一")
        cfg = config or PdfClientConfig()
        self.config = cfg
        try:
            morphdoc_mod = importlib.import_module("tidaltolabs.morphdoc")
            morphdoc_cls = morphdoc_mod.MorphdocClient
        except (ImportError, AttributeError) as exc:
            raise CoreError(
                "PDF_DEPENDENCY_MISSING",
                "缺少 tidaltolabs-morphdoc 依赖，请执行 `pip install tidaltolabs-agent-plugins[pdf]`。",
                status_code=500,
            ) from exc
        self._morphdoc_error_cls: type[Exception] | None = getattr(morphdoc_mod, "MorphdocError", None)
        self._default_theme = str(cfg.default_theme or "").strip() or "formal-report"
        self._locked_theme = (
            str(cfg.locked_theme).strip() if cfg.locked_theme and str(cfg.locked_theme).strip() else None
        )
        self._default_margins: dict[str, str] | None = (
            {str(k): str(v) for k, v in cfg.default_margins.items()} if cfg.default_margins is not None else None
        )
        if morphdoc_client is not None:
            self._morphdoc: MorphdocClient = morphdoc_client
        else:
            assert base_url is not None
            self._morphdoc = morphdoc_cls(
                base_url,
                api_key=cfg.api_key,
                http_client=cfg.http_client,
                timeout_seconds=cfg.timeout_seconds,
                max_concurrency=cfg.max_concurrency,
                strip_loopback_assets=bool(cfg.strip_loopback_assets),
                default_theme=self._default_theme,
                locked_theme=self._locked_theme,
                default_margins=self._default_margins,
                default_export_config=cfg.default_export_config,
                default_echarts_auto_polish=cfg.default_echarts_auto_polish,
                default_mermaid_auto_fallback=cfg.default_mermaid_auto_fallback,
                loop_isolated_client=bool(cfg.loop_isolated_client),
                http_limits=cfg.http_limits,
                verify=cfg.verify,
            )

    def _prepare_request(self, request: PdfRenderRequest) -> PdfRenderRequest:
        """若同时存在默认边距与请求边距，按向后兼容语义深合并保留未覆写边栏。"""
        if self._default_margins is not None and request.margins is not None:
            merge_fn = _load_morphdoc_attr("deep_merge_config")
            merged_margins = {
                str(k): str(v) for k, v in merge_fn(self._default_margins, request.margins).items()
            }
            return replace(request, margins=merged_margins)
        return request

    @property
    def morphdoc(self) -> MorphdocClient:
        """返回底层托管的 `MorphdocClient` 实例。"""
        return self._morphdoc

    def build_render_payload(
        self,
        request: PdfRenderRequest,
        *,
        omit_empty_theme: bool = False,
        default_ext: str = "pdf",
    ) -> dict[str, Any]:
        """构建可直接提交至 morphdoc `/api/v1/render` 的规范 JSON 载荷（将 `MorphdocError` 转为 `CoreError`）。"""
        try:
            return dict(
                self._morphdoc.build_render_payload(
                    self._prepare_request(request),
                    omit_empty_theme=omit_empty_theme,
                    default_ext=default_ext,
                )
            )
        except Exception as exc:
            converted = self._maybe_convert_error(exc)
            if converted is not None:
                raise converted from exc
            raise

    @staticmethod
    def _to_core_error(exc: Any) -> CoreError:
        raw_code = getattr(exc, "error_code", None)
        code_str = str(raw_code).strip() if raw_code is not None else ""
        code = (code_str or "MORPHDOC_ERROR").replace("MORPHDOC_", "PDF_") or "PDF_ERROR"
        msg = str(getattr(exc, "message", str(exc)))
        status_code = int(getattr(exc, "status_code", 502))
        return CoreError(code, msg, status_code=status_code)

    def _maybe_convert_error(self, exc: Exception) -> CoreError | None:
        if self._morphdoc_error_cls is not None and isinstance(exc, self._morphdoc_error_cls):
            return self._to_core_error(exc)
        return None

    def resolve_effective_theme(self, request_theme: str | None = None) -> str:
        """按 `D15` 严格优先级解析最终排版主题：`locked_theme > request_theme > default_theme > formal-report`。"""
        req_theme = str(request_theme).strip() if request_theme is not None else ""
        return self._locked_theme or req_theme or self._default_theme or "formal-report"

    async def health_check(self) -> bool:
        """检查分页 PDF 渲染服务是否健康就绪（GET /health/ready，将 `MorphdocError` 转为 `CoreError`）。"""
        try:
            return bool(await self._morphdoc.health_check())
        except Exception as exc:
            converted = self._maybe_convert_error(exc)
            if converted is not None:
                raise converted from exc
            raise

    async def get_capabilities(
        self,
        *,
        timeout_seconds: float = 5.0,
        fallback_on_404: bool = False,
    ) -> dict[str, Any]:
        """透传查询 morphdoc 服务端版本与能力协商结果（将 `MorphdocError` 转为 `CoreError`）。"""
        try:
            raw = await self._morphdoc.get_capabilities(
                timeout_seconds=timeout_seconds,
                fallback_on_404=fallback_on_404,
            )
            return dict(raw)
        except Exception as exc:
            converted = self._maybe_convert_error(exc)
            if converted is not None:
                raise converted from exc
            raise

    async def supports_async_jobs(self, *, timeout_seconds: float = 5.0) -> bool:
        """探测 morphdoc 服务端是否支持异步渲染作业端点。"""
        try:
            return bool(await self._morphdoc.supports_async_jobs(timeout_seconds=timeout_seconds))
        except Exception as exc:
            converted = self._maybe_convert_error(exc)
            if converted is not None:
                raise converted from exc
            raise

    async def list_themes(
        self,
        *,
        allowed_theme_ids: Sequence[str] | None = None,
        fallback_themes: Sequence[Mapping[str, Any]] | None = None,
        timeout_seconds: float = 5.0,
    ) -> list[ReportThemeSummary]:
        """获取可用排版主题摘要列表（委托 `MorphdocClient.list_theme_summaries`，异常统一转为 `CoreError`）。"""
        try:
            res = await self._morphdoc.list_theme_summaries(
                allowed_theme_ids=allowed_theme_ids,
                fallback_themes=fallback_themes,
                timeout_seconds=timeout_seconds,
            )
            return list(res)
        except Exception as exc:
            converted = self._maybe_convert_error(exc)
            if converted is not None:
                raise converted from exc
            raise

    async def render_preview_html(
        self,
        request: PdfRenderRequest,
        *,
        timeout_seconds: float | None = None,
    ) -> RenderedPreviewHtml:
        """调用 morphdoc-server 生成同源独立分页预览 HTML。"""
        try:
            res = await self._morphdoc.render_preview_html(
                self._prepare_request(request),
                timeout_seconds=timeout_seconds,
            )
            return res
        except Exception as exc:
            converted = self._maybe_convert_error(exc)
            if converted is not None:
                raise converted from exc
            raise

    async def render_pdf_artifact(
        self,
        request: PdfRenderRequest,
        *,
        timeout_seconds: float | None = None,
    ) -> RenderedPdf:
        """调用 morphdoc-server 生成可搜索矢量 PDF 并强校验 `%PDF-` 魔数与响应头。"""
        try:
            res = await self._morphdoc.render_pdf_artifact(
                self._prepare_request(request),
                timeout_seconds=timeout_seconds,
            )
            return res
        except Exception as exc:
            converted = self._maybe_convert_error(exc)
            if converted is not None:
                raise converted from exc
            raise

    async def render_pdf(self, request: PdfRenderRequest, *, timeout_seconds: float | None = None) -> bytes:
        """将 Markdown 正文渲染为同源分页 PDF 二进制字节流。"""
        artifact = await self.render_pdf_artifact(request, timeout_seconds=timeout_seconds)
        return bytes(artifact.pdf_bytes)

    async def __aenter__(self) -> PdfRenderClient:
        await self._morphdoc.__aenter__()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self._morphdoc.__aexit__(exc_type, exc, tb)

    async def aclose(self) -> None:
        """释放自持的异步 HTTP 连接池。"""
        await self._morphdoc.aclose()


def _build_pdf_render_request(pdf_client: PdfRendererPort, **kwargs: Any) -> Any:
    """按端口类型与依赖可用性构造请求 DTO（无 `morphdoc` 且非 `PdfRenderClient` 时回退 `SimplePdfRenderRequest`）。"""
    if isinstance(pdf_client, PdfRenderClient):
        req_cls: Any = _load_morphdoc_attr("PdfRenderRequest")
    else:
        try:
            req_cls = _load_morphdoc_attr("PdfRenderRequest")
        except CoreError:
            req_cls = SimplePdfRenderRequest
    return req_cls(**kwargs)


def _normalize_pdf_filename_for_client(
    pdf_client: PdfRendererPort,
    source_file_name: str | None,
    *,
    fallback_title: str | None = None,
) -> str:
    """按端口类型与可选依赖可用性清洗输出 PDF 文件名。"""
    if isinstance(pdf_client, PdfRenderClient):
        norm_fn = _load_morphdoc_attr("normalize_pdf_filename")
        return str(norm_fn(source_file_name, fallback_title=fallback_title))
    try:
        norm_fn = _load_morphdoc_attr("normalize_pdf_filename")
        return str(norm_fn(source_file_name, fallback_title=fallback_title))
    except CoreError:
        return fallback_normalize_pdf_filename(source_file_name, fallback_title=fallback_title)


class PdfExportExecutor:
    """将 Markdown 文档转绘为可下载 PDF 产物的异步执行器。"""

    def __init__(self, pdf_client: PdfRendererPort, *, default_theme: str | None = None) -> None:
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
        request = _build_pdf_render_request(
            self._client,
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
            filename=_normalize_pdf_filename_for_client(
                self._client,
                resolved_file_name,
                fallback_title=title,
            ),
            mime_type="application/pdf",
            content=pdf_bytes,
            summary_payload={"title": title, "theme": resolved_theme, "sizeBytes": len(pdf_bytes)},
        )


class PdfCapability:
    """同源分页 PDF 打印积木，一键向控制平面挂载工具与异步执行器。"""

    def __init__(
        self,
        pdf_client: PdfRendererPort,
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
            raw_md = str(args.get("markdown") or "")
            exec_payload = {
                **dict(args),
                "taskUid": task_uid,
                "taskKind": "pdf_export",
                "title": doc_title,
                "markdown": raw_md,
                "theme": resolved_theme,
            }
            if ctx.dispatch_payload_store is not None:
                await ctx.dispatch_payload_store.stash(task_uid, exec_payload)
            # P0-14：无论有无 stash store，公开摘要与 ToolResult.data 均递归脱敏并剥离原始 markdown 改记 markdownLength
            from tidaltolabs.agent_plugins._sanitize import DEFAULT_PROTECTED_ARG_KEYS, strip_protected_dict_keys

            sanitized_exec = strip_protected_dict_keys(
                exec_payload,
                frozenset(DEFAULT_PROTECTED_ARG_KEYS) | {"markdown"},
            )
            summary_payload = {
                **sanitized_exec,
                "markdownLength": len(raw_md),
            }
            return ToolResult(
                ok=True,
                text="已登记 PDF 排版导出任务。",
                data={
                    "taskUid": task_uid,
                    "taskKind": "pdf_export",
                    "title": doc_title,
                    "markdownLength": len(raw_md),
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
