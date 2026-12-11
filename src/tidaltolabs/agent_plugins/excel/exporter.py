"""流式全量表格 Excel 导出执行器与防公式注入工具。"""

from __future__ import annotations

import io
import math
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any

from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    ArtifactResult,
    CoreError,
    ToolResult,
    ToolRiskLevel,
    local_tool,
)

TabularBatchFetcher = Callable[
    [dict[str, Any], AgentContext],
    Awaitable[tuple[list[str], Iterable[Sequence[Any]]]],
]

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')
_NUMERIC_TEXT_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def display_width(text: str) -> int:
    """按全角汉字计 2、ASCII 计 1 估算电子表格列宽。"""
    w = 0
    for ch in text:
        w += 2 if ord(ch) > 127 else 1
    return w


def sanitize_export_filename(title: str, *, fallback: str = "export", max_len: int = 60) -> str:
    """将任意标题清洗为安全的无路径注入导出文件基名。"""
    clean = _UNSAFE_FILENAME_RE.sub("_", str(title or "").strip())
    clean = re.sub(r"_+", "_", clean).strip(" ._")
    if not clean:
        return fallback
    return clean[: max(1, int(max_len))].rstrip(" ._") or fallback


def sanitize_spreadsheet_cell(value: Any) -> Any:
    """对以危险公式触发符开头的字符串单元格前置单引号，防 CSV/Excel 公式注入。"""
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return f"'{value}"
    return value


def normalize_excel_cell(
    value: Any,
    *,
    id_like: bool = False,
    bool_labels: tuple[str, str] = ("是", "否"),
) -> Any:
    """规范化电子表格单元格值：防长数字/前导零丢精、防 NaN/Inf、防公式注入。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return bool_labels[0] if value else bool_labels[1]
    if isinstance(value, int):
        if abs(value) > 99_999_999_999 or id_like:
            return sanitize_spreadsheet_cell(str(value))
        return value
    if isinstance(value, float):
        return "" if (math.isnan(value) or math.isinf(value)) else value

    text = str(value)
    stripped = text.strip()
    if not stripped:
        return ""
    if id_like:
        return sanitize_spreadsheet_cell(text)
    if stripped.startswith("0") and len(stripped) > 1 and not stripped.startswith(("0.", "-0.")):
        return sanitize_spreadsheet_cell(text)
    if _NUMERIC_TEXT_RE.match(stripped):
        digits_only = stripped.lstrip("-").split(".", 1)[0]
        if len(digits_only) > 11:
            return sanitize_spreadsheet_cell(text)
        if "." in stripped:
            try:
                num_val = float(stripped)
                return "" if (math.isnan(num_val) or math.isinf(num_val)) else num_val
            except ValueError:
                return sanitize_spreadsheet_cell(text)
        try:
            int_val = int(stripped)
            return sanitize_spreadsheet_cell(text) if abs(int_val) > 99_999_999_999 else int_val
        except ValueError:
            return sanitize_spreadsheet_cell(text)
    return sanitize_spreadsheet_cell(text)


class ExcelExportExecutor:
    """基于 openpyxl write_only 流式模式的 Excel 异步导出执行器。"""

    def __init__(
        self,
        fetcher: TabularBatchFetcher,
        *,
        max_rows: int = 50_000,
    ) -> None:
        self._fetcher = fetcher
        self._max_rows = max(1, max_rows)

    @property
    def task_kind(self) -> str:
        return "excel_export"

    async def run(
        self,
        task_uid: str,
        payload: dict[str, Any],
        ctx: AgentContext,
        progress: Callable[[str, int, str], Awaitable[None]],
    ) -> ArtifactResult:
        _ = task_uid
        title = str(payload.get("title") or "数据导出")
        sheet_name = str(payload.get("sheet_name") or "Data")[:31] or "Data"

        await progress("querying_data", 25, "正在拉取待导出全量数据集")
        columns, rows_iter = await self._fetcher(payload, ctx)
        if not columns:
            raise CoreError("EXCEL_EMPTY_COLUMNS", "导出表头列不能为空", status_code=400)

        await progress("writing_workbook", 70, "正在以流式写入方式构建 Excel 工作簿")
        try:
            from openpyxl import Workbook
        except ImportError as exc:
            raise CoreError(
                "EXCEL_DEPENDENCY_MISSING",
                "缺少 openpyxl 依赖，请执行 `pip install tidaltolabs-agent-plugins[excel]`。",
                status_code=500,
            ) from exc
        wb = Workbook(write_only=True)
        ws = wb.create_sheet(title=sheet_name)
        ws.append([sanitize_spreadsheet_cell(c) for c in columns])

        exported_rows = 0
        truncated = False
        for row in rows_iter:
            if exported_rows >= self._max_rows:
                truncated = True
                break
            ws.append([sanitize_spreadsheet_cell(cell) for cell in row])
            exported_rows += 1

        buf = io.BytesIO()
        wb.save(buf)
        raw_bytes = buf.getvalue()
        safe_title = title.replace("/", "_").strip() or "export"
        return ArtifactResult(
            filename=f"{safe_title}.xlsx",
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            content=raw_bytes,
            summary_payload={
                "title": title,
                "exportedRows": exported_rows,
                "truncated": truncated,
                "maxRowsLimit": self._max_rows,
            },
        )


class ExcelExportCapability:
    """流式全量表格 Excel 导出积木。"""

    def __init__(
        self,
        fetcher: TabularBatchFetcher,
        *,
        max_rows: int = 50_000,
        modes: tuple[str, ...] = (),
    ) -> None:
        self._fetcher = fetcher
        self._max_rows = max_rows
        self._modes = frozenset(modes)

    @property
    def name(self) -> str:
        return "excel"

    @property
    def version(self) -> str:
        return "0.1.0"

    def install(self, app: AgentRuntimeApp) -> None:
        """注册 Excel 执行器与全量导出委派工具。"""
        app.register_executor(ExcelExportExecutor(self._fetcher, max_rows=self._max_rows))

        @local_tool(
            name="delegate_excel_export",
            description="提交异步全量数据 Excel 导出任务（支持安全公式转义与上限流式写出）。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "导出文件名标题"},
                    "sheet_name": {"type": "string", "description": "工作表标签名"},
                    "query": {"type": "object", "description": "透传给业务查询器的过滤条件"},
                },
                "required": ["title"],
            },
            modes=self._modes,
            risk_level=ToolRiskLevel.READ,
            pack="delivery",
            stage="导出明细",
            title="导出 Excel 文件",
        )
        async def delegate_excel_export(args: dict[str, Any], ctx: AgentContext) -> ToolResult:
            _ = ctx
            task_uid = f"xls_{uuid.uuid4().hex[:10]}"
            title = str(args.get("title") or "全量明细导出")
            return ToolResult(
                ok=True,
                text=f"已提交 Excel 导出任务「{title}」（{task_uid}）。",
                data={"taskUid": task_uid, "title": title},
                extra_events=[
                    {
                        "event": "async_task_created",
                        "data": {
                            "taskUid": task_uid,
                            "taskType": "excel_export",
                            "title": title,
                            "status": "queued",
                            "summaryPayload": dict(args),
                        },
                    }
                ],
            )

        app.register_tool(delegate_excel_export)
