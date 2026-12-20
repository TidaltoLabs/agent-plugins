"""远端 HTTP/SSE 公共传输辅助层（请求头合并、401 单次刷新重试、URL 路径编码、SSE 分帧与信封解包）。"""

from __future__ import annotations

import copy
import inspect
import ssl
import string
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import quote

import httpx
from tidaltolabs.agent_protocol import (
    ChartArtifactPayload,
    CustomArtifactPayload,
    EvidenceMetaPayload,
    EvidenceTablePayload,
    ThinkingDeltaPayload,
    parse_sse_frame,
)

HeadersProviderFn = Callable[[], Awaitable[Mapping[str, str]] | Mapping[str, str]]


def normalize_url_path(path: str) -> str:
    """规范化 URL 路径，确保以 `/` 开头。"""
    return path if path.startswith("/") else f"/{path}"


def validate_path_template(param_name: str, template: str, allowed_fields: frozenset[str]) -> None:
    """在构造期严格校验 URL 路径模板占位符，仅允许白名单裸变量名，拒绝格式说明符/转换标记与语法错误。"""
    formatter = string.Formatter()
    try:
        parsed = list(formatter.parse(template))
    except ValueError as exc:
        raise ValueError(f"{param_name} 路径模板语法非法: {exc}") from exc
    for _literal, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue
        if format_spec or conversion:
            raise ValueError(f"{param_name} 占位符 {{{field_name}}} 不允许使用格式说明符或转换标记")
        if field_name not in allowed_fields:
            if not allowed_fields:
                raise ValueError(f"{param_name} 含非法占位符 {{{field_name}}}，不允许包含占位符")
            allowed = ", ".join(sorted(allowed_fields))
            raise ValueError(f"{param_name} 含非法占位符 {{{field_name}}}，仅允许: {allowed}")


def format_url_path(template: str, **params: Any) -> str:
    """使用 `urllib.parse.quote(..., safe="")` 编码所有路径参数后渲染模板，防范 `../` 等路径注入。"""
    quoted = {k: quote(str(v), safe="") for k, v in params.items()}
    return template.format(**quoted)


class RichTelemetryBuffer:
    """聚合远端 SSE 流中的富载荷（图表、自定义产物、证据表、引文元数据与思考文本）。"""

    def __init__(self) -> None:
        self.charts: list[dict[str, Any]] = []
        self.custom_artifacts: list[dict[str, Any]] = []
        self.evidence_tables: list[dict[str, Any]] = []
        self.evidence_meta: dict[str, Any] = {}
        self.thinking_chunks: list[str] = []

    def observe(self, payload: Any) -> bool:
        """若载荷属于富遥测事件则采集并返回 `True`，否则返回 `False`。"""
        if isinstance(payload, ThinkingDeltaPayload):
            self.thinking_chunks.append(payload.delta)
            return True
        if isinstance(payload, ChartArtifactPayload):
            self.charts.append(payload.model_dump(by_alias=True, exclude_none=True))
            return True
        if isinstance(payload, CustomArtifactPayload):
            self.custom_artifacts.append(payload.model_dump(by_alias=True, exclude_none=True))
            return True
        if isinstance(payload, EvidenceTablePayload):
            self.evidence_tables.append(payload.model_dump(by_alias=True, exclude_none=True))
            return True
        if isinstance(payload, EvidenceMetaPayload):
            self.evidence_meta.update(payload.model_dump(by_alias=True, exclude_none=True))
            return True
        return False

    def apply_defaults(self, telemetry: dict[str, Any]) -> None:
        """将采集到的富载荷以深拷贝 `setdefault` 方式合并至遥测字典，避免共享可变引用。"""
        if self.charts:
            telemetry.setdefault("charts", copy.deepcopy(self.charts))
        if self.custom_artifacts:
            telemetry.setdefault("customArtifacts", copy.deepcopy(self.custom_artifacts))
        if self.evidence_tables:
            telemetry.setdefault("evidenceTables", copy.deepcopy(self.evidence_tables))
        if self.evidence_meta:
            telemetry.setdefault("evidenceMeta", copy.deepcopy(self.evidence_meta))
        if self.thinking_chunks:
            telemetry.setdefault("thinkingText", "".join(self.thinking_chunks))


class HttpSseSession:
    """复用远端 HTTP/SSE 请求头构建、401 单次刷新重试、信封解包与 SSE 分帧解析。"""

    def __init__(
        self,
        base_url: str,
        *,
        headers: Mapping[str, str] | None = None,
        headers_provider: HeadersProviderFn | None = None,
        http_client: httpx.AsyncClient | None = None,
        verify: bool | str | ssl.SSLContext = True,
        timeout_seconds: float = 60.0,
        response_unwrapper: Callable[[Any], Any] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.headers = dict(headers or {})
        self.headers_provider = headers_provider
        self.verify = verify
        self.response_unwrapper = response_unwrapper
        self.owns_client = http_client is None
        self.client = http_client or httpx.AsyncClient(
            timeout=max(0.05, float(timeout_seconds)),
            verify=verify,
        )

    async def build_headers(self) -> dict[str, str]:
        """合并静态请求头与动态 `headers_provider` 提供的实时鉴权头。"""
        merged = dict(self.headers)
        if self.headers_provider is not None:
            provided = self.headers_provider()
            if inspect.isawaitable(provided):
                provided = await provided
            if provided:
                merged.update({str(k): str(v) for k, v in provided.items()})
        return merged

    def unwrap_json(self, doc: Any) -> Any:
        """支持企业网关 `{code, data}` 信封解包（未配置解包器时原样返回）。"""
        if self.response_unwrapper is not None:
            return self.response_unwrapper(doc)
        return doc

    async def request_with_auth_retry(
        self,
        method: str,
        url: str,
        *,
        json_body: Mapping[str, Any] | None = None,
    ) -> httpx.Response:
        """发送非流式请求；若遇 401 且配置了 `headers_provider`，刷新鉴权头后自动重试一次。"""
        headers = await self.build_headers()
        resp = await self.client.request(method, url, json=json_body, headers=headers)
        if resp.status_code == 401 and self.headers_provider is not None:
            headers = await self.build_headers()
            resp = await self.client.request(method, url, json=json_body, headers=headers)
        return resp

    async def start_two_stage_run(
        self,
        start_run_path: str,
        stream_run_path: str,
        *,
        json_body: Mapping[str, Any],
        run_id_extractor: Callable[[Mapping[str, Any]], str] | None = None,
        start_params: Mapping[str, Any] | None = None,
        stream_params: Mapping[str, Any] | None = None,
    ) -> tuple[str | None, int | None, str | None]:
        """执行两段式启动请求并安全编码生成 SSE 订阅 URL。

        返回 `(stream_url, http_error_status, error_message)` 三元组。
        """
        start_path = format_url_path(start_run_path, **(start_params or {}))
        start_url = f"{self.base_url}{start_path}"
        start_resp = await self.request_with_auth_retry("POST", start_url, json_body=json_body)
        if start_resp.status_code >= 400:
            return None, start_resp.status_code, f"HTTP 状态异常: {start_resp.status_code}"
        start_doc = self.unwrap_json(start_resp.json())
        if not isinstance(start_doc, Mapping):
            return None, None, "两段式启动端点返回格式非法"
        raw_id = (
            run_id_extractor(start_doc)
            if run_id_extractor is not None
            else (start_doc.get("runId") or start_doc.get("run_id"))
        )
        extracted_id = "" if raw_id is None else str(raw_id).strip()
        if not extracted_id:
            return None, None, "两段式启动端点未返回有效的 run_id"
        merged_params = dict(stream_params or {})
        merged_params["run_id"] = extracted_id
        suffix = format_url_path(stream_run_path, **merged_params)
        return f"{self.base_url}{suffix}", None, None

    async def stream_sse(
        self,
        method: str,
        url: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        on_frame: Callable[[Any], None],
    ) -> int:
        """发起 SSE 流式请求（遇 401 且有动态鉴权头提供者时自动刷新重试一次）并逐帧回调。"""
        max_attempts = 2 if self.headers_provider is not None else 1
        last_status = 0
        for attempt in range(max_attempts):
            req_headers = await self.build_headers()
            stream_kwargs: dict[str, Any] = {"headers": req_headers}
            if json_body is not None:
                stream_kwargs["json"] = json_body
            async with self.client.stream(method, url, **stream_kwargs) as resp:
                last_status = resp.status_code
                if resp.status_code == 401 and self.headers_provider is not None and attempt == 0:
                    continue
                if resp.status_code >= 400:
                    return resp.status_code
                block_lines: list[str] = []

                def _flush(lines: list[str]) -> None:
                    raw_block = "\n".join(lines) + "\n\n"
                    if not raw_block.startswith(":"):
                        on_frame(parse_sse_frame(raw_block))

                async for raw_line in resp.aiter_lines():
                    line = raw_line.rstrip("\r")
                    if not line:
                        if block_lines:
                            _flush(block_lines)
                            block_lines.clear()
                    elif line.startswith(":"):
                        continue
                    else:
                        block_lines.append(line)
                if block_lines:
                    _flush(block_lines)
                    block_lines.clear()
                return resp.status_code
        return last_status

    async def aclose(self) -> None:
        """仅在内部自建 `httpx.AsyncClient` 时关闭连接池。"""
        if self.owns_client:
            await self.client.aclose()


__all__ = [
    "HeadersProviderFn",
    "HttpSseSession",
    "RichTelemetryBuffer",
    "format_url_path",
    "normalize_url_path",
    "validate_path_template",
]
