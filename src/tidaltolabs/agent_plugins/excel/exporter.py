"""流式全量表格 Excel 导出执行器与防公式注入工具。"""

from __future__ import annotations

import io
import math
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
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


@dataclass(frozen=True)
class ColumnCoverageProfile:
    """单列数据覆盖率与类型推断画像。"""

    column_name: str
    non_null_count: int
    total_rows: int
    coverage_pct: float
    inferred_type: str
    sample_value: str


class StreamingCoverageProfiler:
    """单遍流式字段覆盖率与类型推断统计器（零全量内存缓冲）。"""

    def __init__(self, columns: Sequence[str]) -> None:
        self._columns = list(columns)
        self._total_rows = 0
        self._non_null = [0] * len(self._columns)
        self._types: list[set[str]] = [set() for _ in self._columns]
        self._samples: list[str] = [""] * len(self._columns)

    def observe_row(self, row: Sequence[Any]) -> None:
        """流式消费一行原始数据并实时更新列统计与示例值。"""
        self._total_rows += 1
        for idx in range(len(self._columns)):
            val = row[idx] if idx < len(row) else None
            if val is None or (isinstance(val, str) and not val.strip()):
                continue
            self._non_null[idx] += 1
            if isinstance(val, bool):
                self._types[idx].add("bool")
            elif isinstance(val, (int, float)):
                self._types[idx].add("number")
            else:
                self._types[idx].add("string")
            if not self._samples[idx]:
                self._samples[idx] = str(sanitize_spreadsheet_cell(val))[:48]

    def finalize(self) -> tuple[ColumnCoverageProfile, ...]:
        """输出全部列的最终覆盖率与画像元组。"""
        out: list[ColumnCoverageProfile] = []
        for idx, name in enumerate(self._columns):
            nn = self._non_null[idx]
            pct = round((nn / self._total_rows) * 100, 2) if self._total_rows > 0 else 0.0
            tset = self._types[idx]
            if not tset:
                inferred = "empty"
            elif len(tset) == 1:
                inferred = next(iter(tset))
            else:
                inferred = "mixed"
            out.append(
                ColumnCoverageProfile(
                    column_name=name,
                    non_null_count=nn,
                    total_rows=self._total_rows,
                    coverage_pct=pct,
                    inferred_type=inferred,
                    sample_value=self._samples[idx],
                )
            )
        return tuple(out)


class ExcelExportExecutor:
    """基于 XlsxWriter constant_memory 流式双 Sheet（明细 + 覆盖率画像）的 Excel 异步导出执行器。"""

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
        sheet_name = str(payload.get("sheet_name") or "数据明细")[:31] or "数据明细"
        profile_sheet_raw = str(payload.get("profile_sheet_name") or "数据覆盖率与字段画像")[:31] or "字段画像"
        profile_sheet = f"{profile_sheet_raw[:28]}_画像" if profile_sheet_raw == sheet_name else profile_sheet_raw

        await progress("querying_data", 25, "正在拉取待导出全量数据集")
        columns, rows_iter = await self._fetcher(payload, ctx)
        if not columns:
            raise CoreError("EXCEL_EMPTY_COLUMNS", "导出表头列不能为空", status_code=400)

        await progress("writing_workbook", 70, "正在以 XlsxWriter 流式双 Sheet 方式构建 Excel 工作簿")
        try:
            import xlsxwriter
        except ImportError as exc:
            raise CoreError(
                "EXCEL_DEPENDENCY_MISSING",
                "缺少 XlsxWriter 依赖，请执行 `pip install tidaltolabs-agent-plugins[excel]`。",
                status_code=500,
            ) from exc

        buf = io.BytesIO()
        wb = xlsxwriter.Workbook(
            buf,
            {
                "constant_memory": True,
                "in_memory": True,
                "strings_to_formulas": False,
                "strings_to_urls": False,
            },
        )
        header_fmt = wb.add_format({"bold": True, "bg_color": "#F1F5F9", "border": 1})
        ws = wb.add_worksheet(sheet_name)
        ws.freeze_panes(1, 0)
        for c_idx, col_name in enumerate(columns):
            ws.set_column(c_idx, c_idx, max(12, min(42, display_width(str(col_name)) + 6)))
            ws.write_string(0, c_idx, str(sanitize_spreadsheet_cell(col_name)), header_fmt)

        profiler = StreamingCoverageProfiler(columns)
        exported_rows = 0
        truncated = False
        for row in rows_iter:
            if exported_rows >= self._max_rows:
                truncated = True
                break
            row_seq = list(row)
            profiler.observe_row(row_seq)
            r_idx = exported_rows + 1
            for c_idx in range(len(columns)):
                raw_cell = row_seq[c_idx] if c_idx < len(row_seq) else ""
                safe_cell = sanitize_spreadsheet_cell(raw_cell)
                if isinstance(safe_cell, (int, float)) and not isinstance(safe_cell, bool):
                    if math.isnan(safe_cell) or math.isinf(safe_cell):
                        ws.write_string(r_idx, c_idx, "")
                    else:
                        ws.write_number(r_idx, c_idx, float(safe_cell) if isinstance(safe_cell, float) else safe_cell)
                elif safe_cell is None:
                    ws.write_string(r_idx, c_idx, "")
                else:
                    ws.write_string(r_idx, c_idx, str(safe_cell))
            exported_rows += 1

        # Sheet 2：数据覆盖率与字段画像
        profiles = profiler.finalize()
        ws_prof = wb.add_worksheet(profile_sheet)
        ws_prof.freeze_panes(1, 0)
        prof_headers = ["字段名", "非空行数", "总导出行数", "覆盖率(%)", "推断类型", "首条示例值"]
        for c_idx, h in enumerate(prof_headers):
            ws_prof.set_column(c_idx, c_idx, 18 if c_idx < 5 else 30)
            ws_prof.write_string(0, c_idx, h, header_fmt)
        for p_idx, prof in enumerate(profiles, start=1):
            ws_prof.write_string(p_idx, 0, prof.column_name)
            ws_prof.write_number(p_idx, 1, prof.non_null_count)
            ws_prof.write_number(p_idx, 2, prof.total_rows)
            ws_prof.write_number(p_idx, 3, prof.coverage_pct)
            ws_prof.write_string(p_idx, 4, prof.inferred_type)
            ws_prof.write_string(p_idx, 5, prof.sample_value)

        meta_start = len(profiles) + 2
        ws_prof.write_string(meta_start, 0, "导出标题")
        ws_prof.write_string(meta_start, 1, str(sanitize_spreadsheet_cell(title)))
        ws_prof.write_string(meta_start + 1, 0, "是否截断")
        ws_prof.write_string(meta_start + 1, 1, "是" if truncated else "否")

        wb.close()
        raw_bytes = buf.getvalue()
        safe_title = sanitize_export_filename(title, fallback="export")
        return ArtifactResult(
            filename=f"{safe_title}.xlsx",
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            content=raw_bytes,
            summary_payload={
                "title": title,
                "exportedRows": exported_rows,
                "truncated": truncated,
                "maxRowsLimit": self._max_rows,
                "columnProfiles": [
                    {
                        "column": p.column_name,
                        "nonNullCount": p.non_null_count,
                        "coveragePct": p.coverage_pct,
                        "inferredType": p.inferred_type,
                    }
                    for p in profiles
                ],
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
        return "0.3.0"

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
