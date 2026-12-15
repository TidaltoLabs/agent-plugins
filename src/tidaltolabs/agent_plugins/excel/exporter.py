"""流式全量表格 Excel 导出执行器与防公式注入工具。"""

from __future__ import annotations

import asyncio
import io
import math
import os
import re
import tempfile
import threading
import uuid
from collections.abc import AsyncIterable, Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    ArtifactResult,
    CoreError,
    ToolCallRequest,
    ToolResult,
    ToolRiskLevel,
    local_tool,
)
from tidaltolabs.agent_protocol import HitlFormField, HitlOption, HitlRequestPayload

from tidaltolabs.agent_plugins._version import __version__
from tidaltolabs.agent_plugins.excel.chunker import analyze_plain_select
from tidaltolabs.agent_plugins.excel.policies import (
    DEFAULT_AGGREGATE_INTENT_KEYWORDS,
    DEFAULT_DETAIL_INTENT_KEYWORDS,
    ExportCandidate,
    ExportGranularity,
    classify_sql_granularity,
    detect_aggregate_intent,
    detect_detail_intent,
)
from tidaltolabs.agent_plugins.hitl_confirm import (
    DEFAULT_PROTECTED_ARG_KEYS,
    AmbiguityDetectorFn,
    BeforeConfirmGuardFn,
    DraftDispatchPayloadFn,
    DraftEnricherFn,
    DraftInspectionResult,
    DraftInspectorFn,
    HitlDraft,
    HitlDraftStore,
    InMemoryHitlDraftStore,
    MultiRoundHitlConfirmHook,
    ReviseHandlerFn,
    strip_protected_dict_keys,
)

TabularBatchFetcher = Callable[
    [dict[str, Any], AgentContext],
    Awaitable[tuple[list[str], Iterable[Sequence[Any]] | AsyncIterable[Sequence[Any]]]],
]

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')
_NUMERIC_TEXT_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_CST_TZ = timezone(timedelta(hours=8))
_MAX_DISTINCT_TRACK = 2000
_MAX_PERIOD_TRACK = 500
_WIDTH_SAMPLE_ROWS = 200
_DATE_STR_RE = re.compile(r"^\d{4}[-/]\d{2}(?:[-/]\d{2})?(?:[T ]\d{2}:\d{2}(?::\d{2})?)?$")
_YEAR_STR_RE = re.compile(r"^(?:19|20)\d{2}$")

_DEFAULT_PERIOD_HEADER_KEYWORDS = ("日期", "时间", "年份", "年月", "月份", "周次", "统计周期")
_DEFAULT_PERIOD_RAW_KEYS = frozenset(
    {
        "dt", "etl_date", "stat_date",
        "yr", "year", "stat_year",
        "ym", "year_month", "month", "week",
    }
)
_DEFAULT_ID_HEADER_KEYWORDS = ("编号", "编码", "工号", "id", "手机", "电话", "身份证", "证件")


def _matches_id_keyword(header: str, keywords: Sequence[str]) -> bool:
    """判断单个表头是否命中标识列关键字。

    对短纯 ASCII 关键字（如 `id`）按词/下划线/驼峰边界匹配，防止误杀 `paid_amount`/`width` 等数值列。
    """
    low = header.lower()
    for kw in keywords:
        kw_low = kw.lower()
        if not kw_low:
            continue
        if kw_low.isascii() and len(kw_low) <= 3:
            esc = re.escape(kw_low)
            if re.search(rf"(?:^|[^a-z0-9]){esc}(?:$|[^a-z0-9])", low):
                return True
            # 兼容驼峰后缀命名（如 userId / orderID）
            camel_pat = rf"[a-z0-9](?:{re.escape(kw_low.capitalize())}|{re.escape(kw_low.upper())})(?:$|[^a-z])"
            if re.search(camel_pat, header):
                return True
        elif kw_low in low:
            return True
    return False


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
    escape_formulas: bool = True,
) -> Any:
    """规范化电子表格单元格值：防长数字/前导零丢精、防 NaN/Inf、可选公式前缀安全转义。"""

    def _safe_str(raw: str) -> str:
        return str(sanitize_spreadsheet_cell(raw)) if escape_formulas else raw

    if value is None:
        return ""
    if isinstance(value, bool):
        return bool_labels[0] if value else bool_labels[1]
    if isinstance(value, int):
        if abs(value) > 99_999_999_999 or id_like:
            return _safe_str(str(value))
        return value
    if isinstance(value, float):
        return "" if (math.isnan(value) or math.isinf(value)) else value
    if isinstance(value, Decimal):
        if value.is_nan() or value.is_infinite():
            return ""
        # 防止极端指数（如 Decimal('1E+10000000')）调用 format(..., 'f') 触发内存放大
        exp_adj = value.adjusted()
        if exp_adj > 30 or exp_adj < -30:
            return _safe_str(str(value))
        text_dec = format(value, "f")
        digits_only = text_dec.lstrip("-").split(".", 1)[0]
        sig_digits = len(text_dec.lstrip("-").replace(".", "").lstrip("0") or "0")
        if id_like or len(digits_only) > 11 or sig_digits > 15:
            return _safe_str(text_dec)
        if value == value.to_integral_value():
            int_dec = int(value)
            return _safe_str(text_dec) if abs(int_dec) > 99_999_999_999 else int_dec
        float_val = float(value)
        return "" if (math.isnan(float_val) or math.isinf(float_val)) else float_val

    text = str(value)
    stripped = text.strip()
    if not stripped:
        return ""
    if id_like:
        return _safe_str(text)
    if stripped.startswith("0") and len(stripped) > 1 and not stripped.startswith(("0.", "-0.")):
        return _safe_str(text)
    if _NUMERIC_TEXT_RE.match(stripped):
        digits_only = stripped.lstrip("-").split(".", 1)[0]
        if len(digits_only) > 11:
            return _safe_str(text)
        if "." in stripped:
            try:
                num_val = float(stripped)
                return "" if (math.isnan(num_val) or math.isinf(num_val)) else num_val
            except ValueError:
                return _safe_str(text)
        try:
            int_val = int(stripped)
            return _safe_str(text) if abs(int_val) > 99_999_999_999 else int_val
        except ValueError:
            return _safe_str(text)
    return _safe_str(text)


def build_timestamped_export_filename(
    title: str,
    *,
    ext: str = ".xlsx",
    fallback: str = "全量数据导出",
    max_len: int = 60,
    now: datetime | None = None,
) -> str:
    """生成经过路径字符清洗且附带时间戳的导出文件名。"""
    clean = sanitize_export_filename(title, fallback=fallback, max_len=max_len)
    ts = now or datetime.now(_CST_TZ)
    suffix = ext if ext.startswith(".") else f".{ext}"
    return f"{clean}_{ts:%Y%m%d_%H%M%S}{suffix}"


class RichCoverageProfiler:
    """面向双 Sheet 专业导出工作簿的单遍流式 O(1) 覆盖率与周期/维度分布画像器。"""

    def __init__(
        self,
        *,
        display_headers: Sequence[str],
        raw_headers: Sequence[str],
        masked_flags: Sequence[bool] = (),
        period_header_keywords: Sequence[str] = _DEFAULT_PERIOD_HEADER_KEYWORDS,
        period_raw_keys: Iterable[str] = _DEFAULT_PERIOD_RAW_KEYS,
        id_header_keywords: Sequence[str] = _DEFAULT_ID_HEADER_KEYWORDS,
        scope_name_sanitizer: Callable[[str], str] | None = None,
    ) -> None:
        self.display_headers = [str(h) for h in display_headers]
        self.raw_headers = [str(h) for h in raw_headers]
        n = len(self.display_headers)
        if len(self.raw_headers) != n:
            raise ValueError("display_headers 与 raw_headers 长度必须一致")
        self.col_count = n
        self.masked_flags = (
            [bool(m) for m in masked_flags] if len(masked_flags) == n else [False] * n
        )
        self._scope_sanitizer = scope_name_sanitizer
        period_raw_set = {str(k).strip().lower() for k in period_raw_keys}
        id_kw = tuple(str(k).lower() for k in id_header_keywords)

        self.total_rows = 0
        self.non_null_counts = [0] * n
        self.width_max = [max(12, min(48, display_width(h) + 4)) for h in self.display_headers]

        self._period_candidates: list[bool] = [
            any(kw in h for kw in period_header_keywords) or r.strip().lower() in period_raw_set
            for h, r in zip(self.display_headers, self.raw_headers, strict=True)
        ]
        self._id_like: list[bool] = [
            _matches_id_keyword(h, id_kw) or _matches_id_keyword(r, id_kw)
            for h, r in zip(self.display_headers, self.raw_headers, strict=True)
        ]
        self._period_min: list[str | None] = [None] * n
        self._period_max: list[str | None] = [None] * n
        self._period_distinct: list[set[str]] = [set() for _ in range(n)]
        self._period_overflow: list[bool] = [False] * n

        self._dim_counts: list[dict[str, int]] = [{} for _ in range(n)]
        self._dim_disabled: list[bool] = [
            masked or is_period or is_id
            for masked, is_period, is_id in zip(
                self.masked_flags, self._period_candidates, self._id_like, strict=True
            )
        ]
        self._numeric_hits: list[int] = [0] * n

    def observe_row(self, row: Sequence[Any]) -> None:
        """流式消费一行数据，更新字段宽度采样、周期极值与维度频次分布。"""
        self.total_rows += 1
        row_idx = self.total_rows
        for i in range(self.col_count):
            raw_val = row[i] if i < len(row) else None
            text = "" if raw_val is None else str(raw_val).strip()
            if not text:
                continue
            self.non_null_counts[i] += 1

            if row_idx <= _WIDTH_SAMPLE_ROWS:
                w = display_width(text[:80]) + 3
                if w > self.width_max[i]:
                    self.width_max[i] = min(48, w)

            is_date_val = bool(_DATE_STR_RE.match(text))
            is_year_val = bool(_YEAR_STR_RE.match(text)) and self._period_candidates[i]
            if self._period_candidates[i] and (is_date_val or is_year_val or len(text) <= 20):
                norm_p = text[:10] if is_date_val and len(text) > 10 else text
                pmin = self._period_min[i]
                pmax = self._period_max[i]
                if pmin is None or norm_p < pmin:
                    self._period_min[i] = norm_p
                if pmax is None or norm_p > pmax:
                    self._period_max[i] = norm_p
                if not self._period_overflow[i]:
                    pset = self._period_distinct[i]
                    if norm_p in pset or len(pset) < _MAX_PERIOD_TRACK:
                        pset.add(norm_p)
                    else:
                        self._period_overflow[i] = True
                continue

            if self._dim_disabled[i]:
                continue
            if _NUMERIC_TEXT_RE.match(text):
                self._numeric_hits[i] += 1
                if self._numeric_hits[i] >= 5 and len(self._dim_counts[i]) <= 5:
                    self._dim_disabled[i] = True
                    self._dim_counts[i].clear()
                continue

            cmap = self._dim_counts[i]
            if text in cmap:
                cmap[text] += 1
            elif len(cmap) < _MAX_DISTINCT_TRACK:
                cmap[text] = 1
            else:
                self._dim_disabled[i] = True
                cmap.clear()

    def build_summary(
        self,
        *,
        title: str,
        space_name: str,
        truncated: bool,
        max_rows_limit: int,
        limit_meta: Mapping[str, Any] | None = None,
        masked_headers: Sequence[str] = (),
        now_cst: datetime | None = None,
        caliber_note_suffix: str = "",
    ) -> dict[str, Any]:
        """汇总覆盖摘要字典，兼容摘要 Sheet 渲染与异步任务摘要 JSON。"""
        ts = now_cst or datetime.now(_CST_TZ)
        total = self.total_rows
        meta = dict(limit_meta or {})
        limit_mode = str(meta.get("limit_mode") or "full_export_capped")
        top_n_limit = meta.get("top_n_limit")

        periods: list[dict[str, Any]] = []
        for i, h in enumerate(self.display_headers):
            if self._period_min[i] is not None and self._period_max[i] is not None:
                periods.append(
                    {
                        "column": h,
                        "min": self._period_min[i],
                        "max": self._period_max[i],
                        "distinctCount": len(self._period_distinct[i]),
                        "distinctOverflow": self._period_overflow[i],
                    }
                )

        dims: list[dict[str, Any]] = []
        for i, h in enumerate(self.display_headers):
            cmap = self._dim_counts[i]
            if self._dim_disabled[i] or not cmap:
                continue
            distinct_cnt = len(cmap)
            if 2 <= distinct_cnt <= 200 and total > 0:
                top_items = sorted(cmap.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
                dims.append(
                    {
                        "column": h,
                        "distinctCount": distinct_cnt,
                        "topValues": [
                            {"value": k, "count": v, "pct": round(v / total * 100.0, 1)}
                            for k, v in top_items
                        ],
                    }
                )
            if len(dims) >= 6:
                break

        completeness = [
            {
                "column": h,
                "nonNull": self.non_null_counts[i],
                "nullCount": max(0, total - self.non_null_counts[i]),
                "nonNullRate": round(self.non_null_counts[i] / total * 100.0, 1) if total > 0 else 0.0,
            }
            for i, h in enumerate(self.display_headers)
        ]

        if limit_mode == "preserved_top_n" and top_n_limit:
            caliber_note = f"按排行榜单口径保留前 {int(top_n_limit)} 条"
        elif truncated:
            caliber_note = (
                f"已达单次导出上限 {max_rows_limit:,} 行，结果已按上限截断"
                "（可通过缩小时间范围或筛选条件分批导出）"
            )
        else:
            caliber_note = f"完整导出全量结果（单次上限 {max_rows_limit:,} 行，未触发截断）"
        suffix_clean = str(caliber_note_suffix or "").strip()
        if suffix_clean:
            caliber_note = f"{caliber_note}；{suffix_clean}"

        period_brief = "未识别独立日期周期列"
        if periods:
            p0 = periods[0]
            span = f"{p0['min']} 至 {p0['max']}" if p0["min"] != p0["max"] else str(p0["min"])
            cnt_txt = f"{p0['distinctCount']}+ 个周期" if p0["distinctOverflow"] else f"{p0['distinctCount']} 个"
            period_brief = f"{p0['column']}覆盖 {span}（共 {cnt_txt}）"

        dim_brief = ""
        if dims:
            d0 = dims[0]
            top_str = "、".join(f"{it['value']}({it['count']})" for it in d0["topValues"][:3])
            dim_brief = f"{d0['column']}共 {d0['distinctCount']} 项（主要：{top_str}）"

        safe_space = (
            self._scope_sanitizer(space_name)
            if self._scope_sanitizer is not None
            else (str(space_name or "").strip() or "授权数据空间")
        )
        return {
            "title": title,
            "spaceName": safe_space,
            "generatedAtCst": ts.strftime("%Y-%m-%d %H:%M:%S (UTC+8)"),
            "rowCount": total,
            "colCount": self.col_count,
            "truncated": bool(truncated),
            "maxRowsLimit": int(max_rows_limit),
            "limitMode": limit_mode,
            "topNLimit": int(top_n_limit) if top_n_limit else None,
            "caliberNote": caliber_note,
            "periodCoverage": periods,
            "dimensionDistributions": dims,
            "columnCompleteness": completeness,
            "maskedColumns": [str(m) for m in masked_headers if m],
            "periodBrief": period_brief,
            "dimensionBrief": dim_brief,
        }


@dataclass(frozen=True)
class SummaryTableSection:
    """附加渲染于 Excel 摘要页尾部的扩展表格区段（如分块口径说明、权限审计摘录）。"""

    title: str
    headers: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...] = ()


def sanitize_sheet_name(
    name: str,
    *,
    fallback: str = "Sheet",
    used_names: set[str] | None = None,
) -> str:
    """清洗 Excel 工作表名称（剔除非法字符与控制符 `\x00-\x1f\x7f`、限制 31 字符、支持大小写不敏感去重）。"""
    cleaned = re.sub(r"[\x00-\x1f\x7f\\/?*\[\]:]+", "_", str(name or "")).strip("' ")
    if len(cleaned) > 31:
        cleaned = cleaned[:31].rstrip("' ")
    if not cleaned:
        fb = re.sub(r"[\x00-\x1f\x7f\\/?*\[\]:]+", "_", str(fallback or "Sheet")).strip("' ")[:31]
        cleaned = fb or "Sheet"
    if used_names is None:
        return cleaned

    cand = cleaned
    idx = 2
    while cand.lower() in used_names:
        suffix = f"_{idx}"
        head = cleaned[: max(1, 31 - len(suffix))].rstrip("' ")
        cand = f"{head}{suffix}"
        idx += 1
    used_names.add(cand.lower())
    return cand


_sanitize_sheet_name = sanitize_sheet_name


class StreamingDualSheetWorkbookWriter:
    """流式多 Sheet（数据明细自动分片 + 数据说明与覆盖摘要）`.xlsx` 写入器（`constant_memory=True`）。"""

    def __init__(
        self,
        output_path: Path | str | io.BytesIO,
        *,
        display_headers: Sequence[str],
        raw_headers: Sequence[str],
        masked_headers: Sequence[str] = (),
        title: str = "全量数据导出",
        space_name: str = "",
        max_rows_limit: int = 50000,
        sheet_max_rows: int = 1_000_000,
        limit_meta: Mapping[str, Any] | None = None,
        data_sheet_name: str = "数据明细",
        summary_sheet_name: str = "数据说明与覆盖摘要",
        escape_formulas: bool = True,
        id_header_keywords: Sequence[str] = _DEFAULT_ID_HEADER_KEYWORDS,
        scope_name_sanitizer: Callable[[str], str] | None = None,
        summary_style: Literal["rich", "profile"] = "rich",
        row_transformer: Callable[[Sequence[Any]], Sequence[Any]] | None = None,
        extra_summary_sections: (
            Sequence[SummaryTableSection]
            | Callable[[Mapping[str, Any]], Sequence[SummaryTableSection]]
        ) = (),
        caliber_note_suffix: str | Callable[[Mapping[str, Any]], str] = "",
        auto_render_sheet_partitions: bool = True,
    ) -> None:
        try:
            import xlsxwriter
        except ImportError as exc:
            raise CoreError(
                "EXCEL_DEPENDENCY_MISSING",
                "缺少 XlsxWriter 依赖，请执行 `pip install tidaltolabs-agent-plugins[excel]`。",
                status_code=500,
            ) from exc

        self._in_memory = isinstance(output_path, io.BytesIO)
        self.output_path: Path | None = None if self._in_memory else Path(output_path)  # type: ignore[arg-type]
        self._summary_style: Literal["rich", "profile"] = summary_style
        self._row_transformer = row_transformer
        self._extra_sections_builder: (
            tuple[SummaryTableSection, ...]
            | Callable[[Mapping[str, Any]], Sequence[SummaryTableSection]]
        ) = (
            extra_summary_sections
            if callable(extra_summary_sections)
            else tuple(extra_summary_sections)
        )
        self._caliber_suffix_builder: str | Callable[[Mapping[str, Any]], str] = (
            caliber_note_suffix
            if callable(caliber_note_suffix)
            else str(caliber_note_suffix or "")
        )
        self._auto_render_sheet_partitions = bool(auto_render_sheet_partitions)
        self._column_profiler = StreamingCoverageProfiler(display_headers) if summary_style == "profile" else None
        self.title = str(title or "全量数据导出")
        self.space_name = (
            scope_name_sanitizer(space_name)
            if scope_name_sanitizer is not None
            else (str(space_name or "").strip() or "授权数据空间")
        )
        self.max_rows_limit = int(max_rows_limit)
        self._sheet_max_rows = max(1, min(1_048_575, int(sheet_max_rows)))
        self.limit_meta = dict(limit_meta or {})
        self._used_sheet_names_lower: set[str] = set()
        self._data_sheet_name = sanitize_sheet_name(
            data_sheet_name,
            fallback="数据明细",
            used_names=self._used_sheet_names_lower,
        )
        self._data_sheet_base = self._data_sheet_name
        # 预先注册摘要 Sheet 名称防止后续懒切换生成的明细_2 / 明细_3 与摘要页撞名
        self._summary_sheet_name = sanitize_sheet_name(
            summary_sheet_name,
            fallback="数据说明与覆盖摘要",
            used_names=self._used_sheet_names_lower,
        )
        self._escape_formulas = escape_formulas
        self.masked_set = {str(m).strip() for m in masked_headers if str(m).strip()}
        self.masked_set_lower = {m.lower() for m in self.masked_set}

        self.masked_flags: list[bool] = []
        self.sheet_headers: list[str] = []
        for disp, raw in zip(display_headers, raw_headers, strict=True):
            is_masked = (
                str(disp).strip() in self.masked_set
                or str(disp).strip().lower() in self.masked_set_lower
                or str(raw).strip() in self.masked_set
                or str(raw).strip().lower() in self.masked_set_lower
            )
            self.masked_flags.append(is_masked)
            hdr = str(disp)
            if is_masked and "脱敏" not in hdr:
                hdr = f"{hdr}（已脱敏）"
            self.sheet_headers.append(hdr)

        self._col_count = len(self.sheet_headers)
        self._total_rows = 0
        self.profiler: RichCoverageProfiler | None = (
            RichCoverageProfiler(
                display_headers=self.sheet_headers,
                raw_headers=raw_headers,
                masked_flags=self.masked_flags,
                id_header_keywords=id_header_keywords,
                scope_name_sanitizer=scope_name_sanitizer,
            )
            if summary_style == "rich"
            else None
        )
        id_kw = tuple(str(k).lower() for k in id_header_keywords)
        self._id_flags = [
            _matches_id_keyword(h, id_kw) or _matches_id_keyword(str(r), id_kw)
            for h, r in zip(self.sheet_headers, raw_headers, strict=True)
        ]
        self._io_lock = threading.Lock()
        self._closed = False
        self._workbook_closed = False
        wb_opts: dict[str, Any] = {
            "constant_memory": True,
            "strings_to_urls": False,
            "strings_to_formulas": False,
        }
        if self._in_memory:
            wb_opts["in_memory"] = True
        self._workbook: Any = xlsxwriter.Workbook(
            output_path if self._in_memory else str(self.output_path),
            wb_opts,
        )
        self._hdr_fmt = self._workbook.add_format(
            {
                "bold": True,
                "font_name": "Microsoft YaHei",
                "font_size": 10,
                "font_color": "#0F172A",
                "bg_color": "#F1F5F9",
                "border": 1,
                "border_color": "#CBD5E1",
                "align": "left",
                "valign": "vcenter",
            }
        )
        self._sec_fmt = self._workbook.add_format(
            {
                "bold": True,
                "font_name": "Microsoft YaHei",
                "font_size": 11,
                "font_color": "#0F172A",
                "bg_color": "#E2E8F0",
            }
        )
        self._cell_fmt = self._workbook.add_format({"font_name": "Microsoft YaHei", "font_size": 10})

        self._ws_data: Any = None
        self._next_row = 1
        self._current_sheet_rows = 0
        self._sheet_partitions: list[dict[str, Any]] = [
            {"sheetName": self._data_sheet_name, "startRow": 1, "endRow": 0, "rowCount": 0}
        ]
        self._open_data_worksheet(self._data_sheet_name)

    def _open_data_worksheet(self, sheet_name: str) -> None:
        ws = self._workbook.add_worksheet(sheet_name)
        ws.freeze_panes(1, 0)
        for col_idx, header_text in enumerate(self.sheet_headers):
            init_width = max(14, min(42, display_width(header_text) + 6))
            ws.set_column(col_idx, col_idx, init_width)
            ws.write_string(0, col_idx, self._safe_summary_text(header_text), self._hdr_fmt)
        self._ws_data = ws
        self._next_row = 1
        self._current_sheet_rows = 0

    def write_rows(self, rows: Sequence[Sequence[Any]]) -> int:
        """流式写入一批明细行并按需懒切换数据分片，返回当前累计写入总行数（线程锁串行保护）。"""
        with self._io_lock:
            if self._closed or self._workbook_closed:
                raise RuntimeError("StreamingDualSheetWorkbookWriter 已关闭，禁止继续写入")
            for raw_row in rows:
                # 严格遵循 C45：先执行 row_transformer（如异常则中止且不提前开空分片），再检查懒分片切换
                eff_row = self._row_transformer(raw_row) if self._row_transformer is not None else raw_row
                if self._current_sheet_rows >= self._sheet_max_rows:
                    part_idx = len(self._sheet_partitions) + 1
                    next_sheet_name = sanitize_sheet_name(
                        f"{self._data_sheet_base}_{part_idx}",
                        fallback=f"Sheet_{part_idx}",
                        used_names=self._used_sheet_names_lower,
                    )
                    self._open_data_worksheet(next_sheet_name)
                    self._sheet_partitions.append(
                        {
                            "sheetName": next_sheet_name,
                            "startRow": self._total_rows + 1,
                            "endRow": self._total_rows,
                            "rowCount": 0,
                        }
                    )

                self._total_rows += 1
                self._current_sheet_rows += 1
                cur_part = self._sheet_partitions[-1]
                cur_part["endRow"] = self._total_rows
                cur_part["rowCount"] = self._current_sheet_rows

                if self.profiler is not None:
                    self.profiler.observe_row(eff_row)
                if self._column_profiler is not None:
                    self._column_profiler.observe_row(eff_row)
                r_idx = self._next_row
                for c_idx in range(self._col_count):
                    val = eff_row[c_idx] if c_idx < len(eff_row) else None
                    norm = normalize_excel_cell(
                        val,
                        id_like=self._id_flags[c_idx],
                        escape_formulas=self._escape_formulas,
                    )
                    if isinstance(norm, str):
                        self._ws_data.write_string(r_idx, c_idx, norm, self._cell_fmt)
                    else:
                        self._ws_data.write_number(r_idx, c_idx, norm, self._cell_fmt)
                self._next_row += 1
            return self._total_rows

    def _safe_summary_text(self, value: Any) -> str:
        raw = str(value)
        return str(sanitize_spreadsheet_cell(raw)) if self._escape_formulas else raw

    def _write_extra_sections(self, ws: Any, start_row: int, sections: Sequence[SummaryTableSection]) -> None:
        r = start_row
        for sec in sections:
            r += 1
            col_span = max(2, len(sec.headers))
            ws.write_string(r, 0, self._safe_summary_text(sec.title), self._sec_fmt)
            for ci in range(1, col_span):
                ws.write_blank(r, ci, None, self._sec_fmt)
            r += 1
            for ci, h in enumerate(sec.headers):
                ws.write_string(r, ci, self._safe_summary_text(h), self._hdr_fmt)
            r += 1
            for row in sec.rows:
                for ci, val in enumerate(row):
                    if isinstance(val, (int, float)) and not isinstance(val, bool) and not (
                        isinstance(val, float) and (math.isnan(val) or math.isinf(val))
                    ):
                        ws.write_number(r, ci, val, self._cell_fmt)
                    else:
                        ws.write_string(r, ci, self._safe_summary_text("" if val is None else val), self._cell_fmt)
                r += 1

    def _write_summary_sheet(
        self,
        summary: dict[str, Any],
        extra_sections: Sequence[SummaryTableSection] = (),
    ) -> None:
        ws = self._workbook.add_worksheet(self._summary_sheet_name)
        ws.set_column(0, 0, 26)
        ws.set_column(1, 1, 24)
        ws.set_column(2, 2, 24)
        ws.set_column(3, 3, 44)

        r = 0
        ws.write_string(r, 0, "一、数据概览与导出说明", self._sec_fmt)
        ws.write_blank(r, 1, None, self._sec_fmt)
        ws.write_blank(r, 2, None, self._sec_fmt)
        ws.write_blank(r, 3, None, self._sec_fmt)
        r += 1

        masked_text = (
            "、".join(summary["maskedColumns"])
            if summary["maskedColumns"]
            else "无敏感字段脱敏（已按当前账号数据域权限受控导出）"
        )
        overview_rows = [
            ("报表业务名称", summary["title"]),
            ("所属业务主题", summary["spaceName"]),
            ("生成时间", summary["generatedAtCst"]),
            ("导出总行数", f"{summary['rowCount']:,} 行"),
            ("导出字段数", f"{summary['colCount']} 列"),
            ("量级与口径说明", summary["caliberNote"]),
            ("时间周期覆盖", summary["periodBrief"]),
            ("脱敏保护说明", masked_text),
        ]
        for k, v in overview_rows:
            ws.write_string(r, 0, k, self._hdr_fmt)
            ws.write_string(r, 1, self._safe_summary_text(v), self._cell_fmt)
            r += 1

        if summary["periodCoverage"]:
            r += 1
            ws.write_string(r, 0, "二、时间周期覆盖明细", self._sec_fmt)
            ws.write_blank(r, 1, None, self._sec_fmt)
            ws.write_blank(r, 2, None, self._sec_fmt)
            ws.write_blank(r, 3, None, self._sec_fmt)
            r += 1
            for ci, label in enumerate(("周期字段", "起始值", "结束值", "覆盖周期数")):
                ws.write_string(r, ci, label, self._hdr_fmt)
            r += 1
            for p in summary["periodCoverage"]:
                cnt_s = f"{p['distinctCount']}+ 个" if p["distinctOverflow"] else f"{p['distinctCount']} 个"
                ws.write_string(r, 0, self._safe_summary_text(p["column"]), self._cell_fmt)
                ws.write_string(r, 1, self._safe_summary_text(p["min"]), self._cell_fmt)
                ws.write_string(r, 2, self._safe_summary_text(p["max"]), self._cell_fmt)
                ws.write_string(r, 3, cnt_s, self._cell_fmt)
                r += 1

        if summary["dimensionDistributions"]:
            r += 1
            ws.write_string(r, 0, "三、核心维度分类覆盖分布（Top 5）", self._sec_fmt)
            ws.write_blank(r, 1, None, self._sec_fmt)
            ws.write_blank(r, 2, None, self._sec_fmt)
            ws.write_blank(r, 3, None, self._sec_fmt)
            r += 1
            for ci, label in enumerate(("分类维度", "去重项数", "主要分布（前 5 项及占比）", "说明")):
                ws.write_string(r, ci, label, self._hdr_fmt)
            r += 1
            for d in summary["dimensionDistributions"]:
                top_text = "；".join(f"{it['value']}：{it['count']:,} ({it['pct']}%)" for it in d["topValues"])
                ws.write_string(r, 0, self._safe_summary_text(d["column"]), self._cell_fmt)
                ws.write_string(r, 1, f"{d['distinctCount']} 项", self._cell_fmt)
                ws.write_string(r, 2, self._safe_summary_text(top_text), self._cell_fmt)
                ws.write_string(r, 3, "按全量导出结果实时统计", self._cell_fmt)
                r += 1

        r += 1
        ws.write_string(r, 0, "四、字段完整性（非空率）体检", self._sec_fmt)
        ws.write_blank(r, 1, None, self._sec_fmt)
        ws.write_blank(r, 2, None, self._sec_fmt)
        ws.write_blank(r, 3, None, self._sec_fmt)
        r += 1
        for ci, label in enumerate(("业务列名", "有效非空行数", "空值行数", "非空率")):
            ws.write_string(r, ci, label, self._hdr_fmt)
        r += 1
        for item in summary["columnCompleteness"]:
            ws.write_string(r, 0, self._safe_summary_text(item["column"]), self._cell_fmt)
            ws.write_number(r, 1, int(item["nonNull"]), self._cell_fmt)
            ws.write_number(r, 2, int(item["nullCount"]), self._cell_fmt)
            ws.write_string(r, 3, f"{item['nonNullRate']:.1f}%", self._cell_fmt)
            r += 1

        if extra_sections:
            self._write_extra_sections(ws, r, extra_sections)

    def _write_profile_sheet(
        self,
        *,
        truncated: bool,
        caliber_note: str = "",
        extra_sections: Sequence[SummaryTableSection] = (),
        profiles: tuple[ColumnCoverageProfile, ...] | None = None,
    ) -> list[dict[str, Any]]:
        assert self._column_profiler is not None
        eff_profiles = profiles if profiles is not None else self._column_profiler.finalize()
        ws_prof = self._workbook.add_worksheet(self._summary_sheet_name)
        ws_prof.freeze_panes(1, 0)
        prof_headers = ["字段名", "非空行数", "总导出行数", "覆盖率(%)", "推断类型", "首条示例值"]
        for c_idx, h in enumerate(prof_headers):
            ws_prof.set_column(c_idx, c_idx, 18 if c_idx < 5 else 30)
            ws_prof.write_string(0, c_idx, h, self._hdr_fmt)
        for p_idx, prof in enumerate(eff_profiles, start=1):
            ws_prof.write_string(p_idx, 0, self._safe_summary_text(prof.column_name), self._cell_fmt)
            ws_prof.write_number(p_idx, 1, prof.non_null_count, self._cell_fmt)
            ws_prof.write_number(p_idx, 2, prof.total_rows, self._cell_fmt)
            ws_prof.write_number(p_idx, 3, prof.coverage_pct, self._cell_fmt)
            ws_prof.write_string(p_idx, 4, prof.inferred_type, self._cell_fmt)
            ws_prof.write_string(p_idx, 5, self._safe_summary_text(prof.sample_value), self._cell_fmt)
        meta_start = len(eff_profiles) + 2
        ws_prof.write_string(meta_start, 0, "导出标题", self._cell_fmt)
        ws_prof.write_string(meta_start, 1, self._safe_summary_text(self.title), self._cell_fmt)
        ws_prof.write_string(meta_start + 1, 0, "所属业务主题", self._cell_fmt)
        ws_prof.write_string(meta_start + 1, 1, self._safe_summary_text(self.space_name), self._cell_fmt)
        ws_prof.write_string(meta_start + 2, 0, "是否截断", self._cell_fmt)
        ws_prof.write_string(meta_start + 2, 1, "是" if truncated else "否", self._cell_fmt)
        ws_prof.write_string(meta_start + 3, 0, "量级与口径说明", self._cell_fmt)
        ws_prof.write_string(meta_start + 3, 1, self._safe_summary_text(caliber_note), self._cell_fmt)
        if extra_sections:
            self._write_extra_sections(ws_prof, meta_start + 4, extra_sections)
        return [
            {
                "column": p.column_name,
                "nonNullCount": p.non_null_count,
                "coveragePct": p.coverage_pct,
                "inferredType": p.inferred_type,
            }
            for p in eff_profiles
        ]

    @staticmethod
    def _resolve_caliber_suffix(
        builder: str | Callable[[Mapping[str, Any]], str],
        summary: Mapping[str, Any],
    ) -> str:
        if callable(builder):
            return str(builder(summary) or "").strip()
        return str(builder or "").strip()

    @staticmethod
    def _resolve_extra_sections(
        builder: Sequence[SummaryTableSection] | Callable[[Mapping[str, Any]], Sequence[SummaryTableSection]],
        summary: Mapping[str, Any],
    ) -> list[SummaryTableSection]:
        if callable(builder):
            return list(builder(summary))
        return list(builder)

    def close(
        self,
        *,
        truncated: bool = False,
        caliber_note_suffix: str | Callable[[Mapping[str, Any]], str] = "",
        extra_summary_sections: (
            Sequence[SummaryTableSection]
            | Callable[[Mapping[str, Any]], Sequence[SummaryTableSection]]
        ) = (),
    ) -> dict[str, Any]:
        """写入覆盖率摘要（含多表分片明细与延迟扩展区段）、关闭并落盘 `.xlsx`，返回完整 camelCase 摘要字典。"""
        with self._io_lock:
            if self._closed:
                raise RuntimeError("StreamingDualSheetWorkbookWriter 已关闭，禁止重复调用")
            self._closed = True
            masked_hdrs = [h for h, flagged in zip(self.sheet_headers, self.masked_flags, strict=True) if flagged]
            partitions = [dict(p) for p in self._sheet_partitions]
            sheet_names = [str(p["sheetName"]) for p in partitions]

            prof_tuple: tuple[ColumnCoverageProfile, ...] | None = None
            if self._summary_style == "profile" and self._column_profiler is not None:
                prof_tuple = self._column_profiler.finalize()
                column_profiles = [
                    {
                        "column": p.column_name,
                        "nonNullCount": p.non_null_count,
                        "coveragePct": p.coverage_pct,
                        "inferredType": p.inferred_type,
                    }
                    for p in prof_tuple
                ]
                base_note = (
                    f"已达单次导出上限 {self.max_rows_limit:,} 行，结果已按上限截断"
                    if truncated
                    else f"完整导出全量结果（单次上限 {self.max_rows_limit:,} 行，未触发截断）"
                )
                summary: dict[str, Any] = {
                    "title": self.title,
                    "spaceName": self.space_name,
                    "rowCount": self._total_rows,
                    "truncated": truncated,
                    "maxRowsLimit": self.max_rows_limit,
                    "limitMeta": dict(self.limit_meta),
                    "caliberNote": base_note,
                    "maskedColumns": masked_hdrs,
                    "columnProfiles": column_profiles,
                }
            else:
                assert self.profiler is not None
                summary = self.profiler.build_summary(
                    title=self.title,
                    space_name=self.space_name,
                    truncated=truncated,
                    max_rows_limit=self.max_rows_limit,
                    limit_meta=self.limit_meta,
                    masked_headers=masked_hdrs,
                    caliber_note_suffix="",
                )

            summary["sheetCount"] = len(partitions)
            summary["sheetNames"] = sheet_names
            summary["sheetMaxRows"] = self._sheet_max_rows
            summary["sheetPartitions"] = partitions

            auto_sections: list[SummaryTableSection] = []
            if self._auto_render_sheet_partitions and len(partitions) > 1:
                part_note = (
                    f"本次结果共 {self._total_rows:,} 行，已按单表 {self._sheet_max_rows:,} 行上限自动拆分为 "
                    f"{len(partitions)} 个明细工作表（{'、'.join(sheet_names)}）"
                )
                summary["caliberNote"] = f"{summary['caliberNote']}；{part_note}"
                sec_title = "多工作表分片明细" if self._summary_style == "profile" else "五、多工作表分片明细"
                auto_sections.append(
                    SummaryTableSection(
                        title=sec_title,
                        headers=("序号", "工作表名称", "数据行区间", "包含行数"),
                        rows=tuple(
                            (
                                idx + 1,
                                str(p["sheetName"]),
                                (
                                    f"{int(p['startRow']):,}～{int(p['endRow']):,}"
                                    if int(p["rowCount"]) > 0
                                    else "0"
                                ),
                                int(p["rowCount"]),
                            )
                            for idx, p in enumerate(partitions)
                        ),
                    )
                )

            suffix_builder = (
                caliber_note_suffix
                if (callable(caliber_note_suffix) or caliber_note_suffix)
                else self._caliber_suffix_builder
            )
            eff_suffix = self._resolve_caliber_suffix(suffix_builder, summary)
            if eff_suffix:
                summary["caliberNote"] = f"{summary['caliberNote']}；{eff_suffix}"

            eff_sections = [
                *auto_sections,
                *self._resolve_extra_sections(self._extra_sections_builder, summary),
                *self._resolve_extra_sections(extra_summary_sections, summary),
            ]

            if self._summary_style == "profile" and self._column_profiler is not None:
                self._write_profile_sheet(
                    truncated=truncated,
                    caliber_note=str(summary["caliberNote"]),
                    extra_sections=eff_sections,
                    profiles=prof_tuple,
                )
            else:
                if eff_sections:
                    self._write_summary_sheet(summary, extra_sections=eff_sections)
                else:
                    self._write_summary_sheet(summary)

            self._workbook.close()
            self._workbook_closed = True
            return summary

    def abort(self) -> None:
        """异常或取消时串行安全关闭底层工作簿句柄并删除残缺临时文件，避免与后台写线程竞态。"""
        with self._io_lock:
            self._closed = True
            if not self._workbook_closed:
                self._workbook_closed = True
                try:
                    self._workbook.close()
                except Exception:
                    pass
            if self.output_path is not None:
                try:
                    if self.output_path.exists():
                        os.unlink(self.output_path)
                except OSError:
                    pass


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
            elif isinstance(val, (int, float, Decimal)):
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


_GRANULARITY_LABELS: dict[str, str] = {
    "detail": "逐条明细数据",
    "aggregate": "聚合汇总统计",
    "probe": "探查样本（建议核实）",
}


class ExcelHitlGranularityInspector:
    """Excel HITL 草案粒度预检器（LT 自纠偏扩展点实现）。

    在草案落库与弹卡前检查 SQL 粒度、实测/预估行数与用户明细意图是否一致：
    - 纯探查 SQL 或「纯明细意图 + 微小汇总」默认返回 `ok=False` 驱动 LT 内核自纠偏重查；
    - 触发轮次级上限 `max_self_corrections` 后自动降级为 `ok=True` + 告警提示，避免模型无限循环。
    """

    def __init__(
        self,
        *,
        tiny_aggregate_max_rows: int = 10,
        detail_keywords: Sequence[str] = DEFAULT_DETAIL_INTENT_KEYWORDS,
        aggregate_keywords: Sequence[str] = DEFAULT_AGGREGATE_INTENT_KEYWORDS,
        respect_aggregate_intent: bool = True,
        block_probe_sql: bool = True,
        block_detail_mismatch: bool = True,
        max_self_corrections: int = 2,
        candidate_state_key: str = "_excel_export_candidate",
        intent_resolver: Callable[[HitlDraft, AgentContext], str] | None = None,
        preaggregated_classifier: Callable[[str], bool] | None = None,
    ) -> None:
        self._tiny_agg_max_rows = max(1, int(tiny_aggregate_max_rows))
        self._detail_keywords = tuple(detail_keywords)
        self._aggregate_keywords = tuple(aggregate_keywords)
        self._respect_aggregate_intent = bool(respect_aggregate_intent)
        self._block_probe_sql = bool(block_probe_sql)
        self._block_detail_mismatch = bool(block_detail_mismatch)
        self._max_self_corrections = max(0, int(max_self_corrections))
        self._candidate_state_key = str(candidate_state_key)
        self._intent_resolver = intent_resolver
        self._preaggregated_classifier = preaggregated_classifier

    @staticmethod
    def _normalize_sql_ws(sql: str) -> str:
        return " ".join(str(sql or "").strip().split()).lower()

    def _resolve_user_text(self, ctx: AgentContext) -> str:
        """提取用户侧原始表达与多轮修订意见（不含模型自填草案标题，防模型误填“统计”绕过预检）。"""
        hitl_custom = ctx.hitl_resolution.custom_input if ctx.hitl_resolution is not None else None
        parts: list[str] = []
        for raw in (ctx.latest_user_text, hitl_custom):
            if isinstance(raw, str) and raw.strip():
                parts.append(raw.strip())
        return " ".join(parts)

    def _resolve_draft_text(self, draft: HitlDraft) -> str:
        parts: list[str] = []
        for raw in (
            draft.title,
            draft.public_args.get("title"),
            draft.public_args.get("scope_desc"),
            draft.public_args.get("scope"),
            draft.public_args.get("sheet_name"),
        ):
            if isinstance(raw, str) and raw.strip():
                parts.append(raw.strip())
        return " ".join(parts)

    def _resolve_intent_flags(self, draft: HitlDraft, ctx: AgentContext) -> tuple[bool, bool]:
        """分别判定明细诉求与聚合诉求：聚合放行仅采信用户自身表达，避免被模型标题“统计”误导。"""
        if self._intent_resolver is not None:
            resolved = str(self._intent_resolver(draft, ctx) or "")
            return (
                detect_detail_intent(resolved, detail_keywords=self._detail_keywords),
                self._respect_aggregate_intent
                and detect_aggregate_intent(resolved, aggregate_keywords=self._aggregate_keywords),
            )
        user_text = self._resolve_user_text(ctx)
        draft_text = self._resolve_draft_text(draft)
        wants_detail = detect_detail_intent(
            user_text, detail_keywords=self._detail_keywords
        ) or detect_detail_intent(draft_text, detail_keywords=self._detail_keywords)
        agg_source = user_text if user_text else draft_text
        wants_aggregate = self._respect_aggregate_intent and detect_aggregate_intent(
            agg_source, aggregate_keywords=self._aggregate_keywords
        )
        return wants_detail, wants_aggregate

    def _resolve_sql_and_rows(
        self,
        draft: HitlDraft,
        ctx: AgentContext,
    ) -> tuple[str, int | None, ExportGranularity]:
        sql = str(draft.protected_payload.get("sql") or draft.public_args.get("sql") or "").strip()
        raw_est = draft.public_args.get("estimated_rows")
        if raw_est is None:
            raw_est = draft.protected_payload.get("estimated_rows")
        est_rows: int | None = None
        if isinstance(raw_est, (int, float)) and not isinstance(raw_est, bool):
            est_rows = max(0, int(raw_est))

        cand = ctx.extras.get(self._candidate_state_key)
        if cand is not None and isinstance(cand, ExportCandidate):
            if not sql:
                sql = cand.sql
                eff_rows = (
                    min(est_rows, cand.row_count)
                    if (est_rows is not None and cand.row_count > 0)
                    else (cand.row_count if cand.row_count > 0 else est_rows)
                )
                gran: ExportGranularity = cand.granularity
                if self._preaggregated_classifier is not None and sql and self._preaggregated_classifier(sql):
                    if gran in {"detail", "unknown"}:
                        gran = "aggregate"
                return sql, eff_rows, gran
            # 若草案 SQL 与已捕获候选一致，以实测行数校准模型自报行数，防止虚报数万行绕过预检
            if self._normalize_sql_ws(sql) == self._normalize_sql_ws(cand.sql) and cand.row_count > 0:
                eff_rows = min(est_rows, cand.row_count) if est_rows is not None else cand.row_count
                gran = classify_sql_granularity(sql, row_count=eff_rows)
                if self._preaggregated_classifier is not None and self._preaggregated_classifier(sql):
                    if gran in {"detail", "unknown"}:
                        gran = "aggregate"
                return sql, eff_rows, gran

        if sql:
            gran = classify_sql_granularity(sql, row_count=est_rows)
            if self._preaggregated_classifier is not None and self._preaggregated_classifier(sql):
                if gran in {"detail", "unknown"}:
                    gran = "aggregate"
            return sql, est_rows, gran
        return "", est_rows, "unknown"

    _REJECT_BUCKETS_KEY = "_excel_hitl_inspector_reject_buckets"

    @staticmethod
    def _quota_bucket_key(draft: HitlDraft, ctx: AgentContext) -> str:
        turn_token = ctx.turn_id or ctx.run_id or ""
        user_text = (ctx.latest_user_text or "")[:64]
        return f"{turn_token}:{draft.round_num}:{user_text}"

    def _consume_correction_quota(self, draft: HitlDraft, ctx: AgentContext) -> bool:
        buckets = ctx.extras.get(self._REJECT_BUCKETS_KEY)
        if not isinstance(buckets, dict):
            buckets = {}
            ctx.extras[self._REJECT_BUCKETS_KEY] = buckets
        bkey = self._quota_bucket_key(draft, ctx)
        used = int(buckets.get(bkey) or 0)
        if used >= self._max_self_corrections:
            return False
        buckets[bkey] = used + 1
        # 控制历史桶数量上限，防止长会话复用 ctx 时字典增长
        if len(buckets) > 32:
            oldest = next(iter(buckets))
            if oldest != bkey:
                buckets.pop(oldest, None)
        return True

    def _clear_correction_quota(self, draft: HitlDraft, ctx: AgentContext) -> None:
        buckets = ctx.extras.get(self._REJECT_BUCKETS_KEY)
        if isinstance(buckets, dict):
            buckets.pop(self._quota_bucket_key(draft, ctx), None)

    def __call__(
        self,
        draft: HitlDraft,
        call: ToolCallRequest,
        ctx: AgentContext,
    ) -> DraftInspectionResult:
        _ = call
        sql, est_rows, gran = self._resolve_sql_and_rows(draft, ctx)
        if not sql and gran == "unknown":
            self._clear_correction_quota(draft, ctx)
            return DraftInspectionResult(ok=True)

        wants_detail, wants_aggregate = self._resolve_intent_flags(draft, ctx)

        if self._block_probe_sql and gran == "probe":
            if self._consume_correction_quota(draft, ctx):
                return DraftInspectionResult(
                    ok=False,
                    error_code="EXCEL_PROBE_SQL_NOT_EXPORTABLE",
                    hint=(
                        "当前待导出 SQL 仅属于探查/计数或小样本窥探口径，不可作为 Excel 导出数据源。"
                        "请先查询完整的目标数据集或明细表后再重新调用导出工具。"
                    ),
                    granularity="probe",
                )
            return DraftInspectionResult(
                ok=True,
                granularity="probe",
                warnings=("当前候选 SQL 疑似探查口径，建议先通过自定义意见调整范围后再确认导出。",),
            )

        if self._block_detail_mismatch and wants_detail and not wants_aggregate and gran == "aggregate":
            if est_rows is None or est_rows <= self._tiny_agg_max_rows:
                if self._consume_correction_quota(draft, ctx):
                    return DraftInspectionResult(
                        ok=False,
                        error_code="EXCEL_GRANULARITY_MISMATCH",
                        hint=(
                            "用户明确需要导出明细清单，但当前候选 SQL 为聚合汇总口径"
                            "（含 GROUP BY / 聚合函数且行数较少）。"
                            "请先切换至明细表或下钻数据空间查询逐条明细数据，再重新调用导出工具。"
                        ),
                        granularity="aggregate",
                    )
                return DraftInspectionResult(
                    ok=True,
                    granularity="aggregate",
                    warnings=("当前候选为聚合汇总口径且行数较少，与明细导出诉求可能存在差异，请核实后确认或修订。",),
                )
            self._clear_correction_quota(draft, ctx)
            return DraftInspectionResult(
                ok=True,
                granularity="aggregate",
                warnings=(
                    "检测到当前待导出数据为聚合汇总口径（非逐条原始明细）；如只需汇总结果可直接确认，如需逐条明细请填写修订意见。",
                ),
            )

        self._clear_correction_quota(draft, ctx)
        return DraftInspectionResult(ok=True, granularity=gran if gran != "unknown" else None)


def build_export_count_sql(sql: str) -> str:
    """将安全导出 SELECT SQL 包装为真实总行数探查 SQL（去除外层尾部 LIMIT/OFFSET；非纯 SELECT 返回空串）。"""
    ctx = analyze_plain_select(sql)
    if not ctx.is_plain_select or not ctx.sql_without_limit:
        return ""
    return f"SELECT COUNT(1) AS total_cnt FROM ({ctx.sql_without_limit}) AS _export_cnt_q"


def _opt_nonneg_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return max(0, int(val))
    return None


@dataclass(frozen=True)
class ExcelExportHitlSpec:
    """Excel 导出多轮 HITL 确认卡表单配置规格（强制标配自定义输入出口与真实量级预估提示）。"""

    prompt_prefix: str = (
        "请确认以下 Excel 导出配置；如需调整时间范围、过滤条件或字段口径，"
        "可直接修改表单或在下方填写自定义意见："
    )
    submit_label: str = "确认并开始导出"
    custom_input_label: str = "其他导出调整意见"
    custom_input_placeholder: str = "例如：仅导出近 7 天、按金额降序排列或补充部门列"
    available_columns: tuple[str, ...] = ()
    extra_fields: tuple[HitlFormField, ...] = field(default_factory=tuple)
    show_granularity_notice: bool = True
    sheet_max_rows: int = 1_000_000
    hard_max_rows: int = 1_000_000
    warning_max_rows: int | None = None
    show_estimate_details: bool = True

    @staticmethod
    def build_export_count_sql(sql: str) -> str:
        """便捷代理：构建剥离外层 LIMIT 的真实总行数探查 SQL。"""
        return build_export_count_sql(sql)


def build_excel_confirm_request(
    draft: HitlDraft,
    *,
    spec: ExcelExportHitlSpec | None = None,
) -> HitlRequestPayload:
    """为 Excel 全量导出草案构造标准多轮 HITL 动态表单确认请求（含自定义输入防卡死出口与结构化估算元数据）。"""
    eff_spec = spec or ExcelExportHitlSpec()
    pub = draft.public_args
    meta = draft.metadata
    title = str(pub.get("title") or draft.title or "全量明细导出")
    sheet_name = str(pub.get("sheet_name") or "数据明细")
    scope_desc = str(pub.get("scope_desc") or pub.get("scope") or pub.get("space_name") or "").strip()

    real_total_est = _opt_nonneg_int(meta.get("realTotalEstimated"))
    sample_rows = _opt_nonneg_int(meta.get("sampleRows"))
    meta_est_rows = _opt_nonneg_int(meta.get("estimatedRows"))
    pub_est_rows = _opt_nonneg_int(pub.get("estimated_rows"))
    est_rows = (
        real_total_est
        if real_total_est is not None
        else (meta_est_rows if meta_est_rows is not None else pub_est_rows)
    )
    sheet_cap = max(1, int(eff_spec.sheet_max_rows))
    hard_cap = max(1, int(eff_spec.hard_max_rows))
    estimated_sheet_count = max(1, (est_rows + sheet_cap - 1) // sheet_cap) if est_rows and est_rows > 0 else None
    exceeds_hard_max = bool(est_rows is not None and est_rows > hard_cap)

    raw_cols = pub.get("columns")
    col_list = (
        [str(c) for c in raw_cols]
        if isinstance(raw_cols, (list, tuple)) and raw_cols
        else list(eff_spec.available_columns)
    )

    prompt_lines = [eff_spec.prompt_prefix]
    if scope_desc:
        prompt_lines.append(f"- 导出范围：{scope_desc}")
    if est_rows is not None:
        if eff_spec.show_estimate_details and real_total_est is not None:
            sheet_note = (
                f"（预计自动分片为 {estimated_sheet_count} 个工作表）"
                if estimated_sheet_count and estimated_sheet_count > 1
                else ""
            )
            prompt_lines.append(f"- 预估量级：真实总计约 {real_total_est:,} 行{sheet_note}")
        else:
            prompt_lines.append(f"- 预估量级：约 {est_rows:,} 行")
    if eff_spec.show_estimate_details and exceeds_hard_max:
        prompt_lines.append(
            f"- ⚠️ 注意：预计总行数已超过单次硬上限（{hard_cap:,} 行），执行时将按上限截断或建议缩小筛选范围。"
        )
    elif (
        eff_spec.show_estimate_details
        and eff_spec.warning_max_rows is not None
        and est_rows is not None
        and est_rows > eff_spec.warning_max_rows
    ):
        prompt_lines.append(
            f"- ⚠️ 注意：预计导出超过 {eff_spec.warning_max_rows:,} 行，耗时可能较长。"
        )
    granularity = str(meta.get("granularity") or "").strip()
    raw_warnings = meta.get("inspectionWarnings")
    warnings: list[str] = (
        [str(w).strip() for w in raw_warnings if str(w).strip()]
        if isinstance(raw_warnings, (list, tuple))
        else []
    )
    if eff_spec.show_granularity_notice:
        gran_label = _GRANULARITY_LABELS.get(granularity)
        if gran_label:
            prompt_lines.append(f"- 数据粒度：{gran_label}")
        for warn_text in warnings:
            prompt_lines.append(f"- ⚠️ 注意：{warn_text}")
    if draft.round_num > 1:
        prompt_lines.append(f"- 当前修订轮次：第 {draft.round_num} / {draft.max_revisions} 轮")

    fields: list[HitlFormField] = [
        HitlFormField(
            name="title",
            label="导出文件标题",
            field_type="text",
            required=True,
            placeholder="请输入导出文件名标题",
        ),
        HitlFormField(
            name="sheet_name",
            label="工作表名称",
            field_type="text",
            required=False,
            placeholder="默认：数据明细",
        ),
    ]
    initial_values: dict[str, Any] = {
        "title": title,
        "sheet_name": sheet_name,
    }
    if col_list:
        fields.append(
            HitlFormField(
                name="columns",
                label="导出字段列（按业务表头勾选）",
                field_type="multiselect",
                required=False,
                allow_custom=False,
                options=[HitlOption(id=c, label=c) for c in col_list],
            )
        )
        initial_values["columns"] = list(col_list)
    if eff_spec.extra_fields:
        fields.extend(eff_spec.extra_fields)

    out_meta: dict[str, Any] = {
        "taskKind": "excel_export",
        "scopeDesc": scope_desc,
        "estimatedRows": est_rows,
        "exceedsHardMaxRows": exceeds_hard_max,
        "round": draft.round_num,
        "maxRevisions": draft.max_revisions,
    }
    if real_total_est is not None:
        out_meta["realTotalEstimated"] = real_total_est
    if sample_rows is not None:
        out_meta["sampleRows"] = sample_rows
    if estimated_sheet_count is not None:
        out_meta["estimatedSheetCount"] = estimated_sheet_count
    if granularity:
        out_meta["granularity"] = granularity
    if warnings:
        out_meta["inspectionWarnings"] = warnings

    return HitlRequestPayload(
        request_id=draft.draft_id,
        kind="form",
        prompt="\n".join(prompt_lines),
        entity_type="excel_export",
        options=[
            HitlOption(id="confirm", label=eff_spec.submit_label, description="按当前配置立即异步生成 Excel"),
            HitlOption(id="revise", label="按意见调整方案", description="携带表单改动或自定义意见继续修订"),
            HitlOption(id="cancel", label="取消导出", description="终止本次导出且不创建任务"),
        ],
        fields=fields,
        initial_values=initial_values,
        submit_label=eff_spec.submit_label,
        allow_custom_input=True,
        custom_input_label=eff_spec.custom_input_label,
        custom_input_placeholder=eff_spec.custom_input_placeholder,
        metadata=out_meta,
    )


class ExcelExportExecutor:
    """基于 XlsxWriter constant_memory 流式多 Sheet 的异步 Excel 导出执行器（默认临时文件零内存落盘）。"""

    def __init__(
        self,
        fetcher: TabularBatchFetcher,
        *,
        max_rows: int = 50_000,
        sheet_max_rows: int = 1_000_000,
        is_cancelled: Callable[[], Awaitable[bool]] | None = None,
        spool_to_disk: bool = True,
        temp_dir: str | Path | None = None,
        summary_style: Literal["rich", "profile"] = "profile",
        header_resolver: (
            Callable[[Sequence[str], Mapping[str, Any], AgentContext], tuple[Sequence[str], Sequence[str]]] | None
        ) = None,
        masked_headers: Sequence[str] = (),
        row_transformer: Callable[[Sequence[Any]], Sequence[Any]] | None = None,
        space_name: str | Callable[[Mapping[str, Any], AgentContext], str] = "",
        scope_name_sanitizer: Callable[[str], str] | None = None,
        limit_meta: Mapping[str, Any] | Callable[[Mapping[str, Any], AgentContext], Mapping[str, Any]] | None = None,
        escape_formulas: bool = True,
        filename_builder: Callable[[str, Mapping[str, Any], AgentContext], str] | None = None,
        auto_render_sheet_partitions: bool = True,
        extra_summary_sections: (
            Sequence[SummaryTableSection]
            | Callable[[Mapping[str, Any]], Sequence[SummaryTableSection]]
        ) = (),
        caliber_note_suffix: str | Callable[[Mapping[str, Any]], str] = "",
        progress_interval_rows: int = 5000,
    ) -> None:
        self._fetcher = fetcher
        self._max_rows = max(1, max_rows)
        self._sheet_max_rows = max(1, min(1_048_575, int(sheet_max_rows)))
        self._is_cancelled = is_cancelled
        self._spool_to_disk = bool(spool_to_disk)
        self._temp_dir = Path(temp_dir) if temp_dir is not None else None
        self._summary_style: Literal["rich", "profile"] = summary_style
        self._header_resolver = header_resolver
        self._masked_headers = tuple(str(m) for m in masked_headers)
        self._row_transformer = row_transformer
        self._space_name = space_name
        self._scope_name_sanitizer = scope_name_sanitizer
        self._limit_meta = limit_meta
        self._escape_formulas = bool(escape_formulas)
        self._filename_builder = filename_builder
        self._auto_render_sheet_partitions = bool(auto_render_sheet_partitions)
        self._extra_summary_sections = extra_summary_sections
        self._caliber_note_suffix = caliber_note_suffix
        self._progress_interval_rows = max(0, int(progress_interval_rows))

    @property
    def task_kind(self) -> str:
        return "excel_export"

    async def _check_cancelled(self, ctx: AgentContext | None = None) -> None:
        if ctx is not None and await ctx.is_cancelled():
            raise asyncio.CancelledError("Excel 导出任务已被取消")
        if self._is_cancelled is not None and await self._is_cancelled():
            raise asyncio.CancelledError("Excel 导出任务已被取消")

    def _create_temp_xlsx_path(self) -> Path:
        if self._temp_dir is not None:
            self._temp_dir.mkdir(parents=True, exist_ok=True)
        fd, raw_path = tempfile.mkstemp(
            prefix="excel_export_",
            suffix=".xlsx",
            dir=str(self._temp_dir) if self._temp_dir is not None else None,
        )
        os.close(fd)
        return Path(raw_path)

    async def run(
        self,
        task_uid: str,
        payload: dict[str, Any],
        ctx: AgentContext,
        progress: Callable[[str, int, str], Awaitable[None]],
    ) -> ArtifactResult:
        _ = task_uid
        title = str(payload.get("title") or "数据导出")
        default_sheet = "数据明细"
        default_summary = "数据说明与覆盖摘要" if self._summary_style == "rich" else "数据覆盖率与字段画像"
        sheet_name = sanitize_sheet_name(str(payload.get("sheet_name") or default_sheet), fallback=default_sheet)
        profile_sheet = sanitize_sheet_name(
            str(payload.get("summary_sheet_name") or payload.get("profile_sheet_name") or default_summary),
            fallback="字段画像",
        )

        await self._check_cancelled(ctx)
        await progress("querying_data", 25, "正在拉取待导出全量数据集")
        columns, rows_iter = await self._fetcher(payload, ctx)
        if not columns:
            raise CoreError("EXCEL_EMPTY_COLUMNS", "导出表头列不能为空", status_code=400)

        if self._header_resolver is not None:
            resolved_disp, resolved_masked = self._header_resolver(columns, payload, ctx)
            display_headers = list(resolved_disp)
            masked_headers = [*self._masked_headers, *resolved_masked, *(payload.get("masked_headers") or ())]
        else:
            display_headers = list(columns)
            masked_headers = [*self._masked_headers, *(payload.get("masked_headers") or ())]

        eff_space = (
            self._space_name(payload, ctx)
            if callable(self._space_name)
            else (self._space_name or str(payload.get("space_name") or ""))
        )
        eff_limit_meta: Mapping[str, Any] | None
        if callable(self._limit_meta):
            eff_limit_meta = self._limit_meta(payload, ctx)
        elif self._limit_meta is not None:
            eff_limit_meta = self._limit_meta
        else:
            raw_lm = payload.get("limit_meta")
            eff_limit_meta = raw_lm if isinstance(raw_lm, Mapping) else None

        await self._check_cancelled(ctx)
        await progress("writing_workbook", 70, "正在以 StreamingDualSheetWorkbookWriter 流式构建 Excel 工作簿")

        tmp_path: Path | None = None
        buf: io.BytesIO | None = None
        if self._spool_to_disk:
            tmp_path = await asyncio.to_thread(self._create_temp_xlsx_path)
            target_dest: Path | io.BytesIO = tmp_path
        else:
            buf = io.BytesIO()
            target_dest = buf

        writer: StreamingDualSheetWorkbookWriter | None = None
        try:
            writer = await asyncio.to_thread(
                StreamingDualSheetWorkbookWriter,
                target_dest,
                display_headers=display_headers,
                raw_headers=columns,
                masked_headers=masked_headers,
                title=title,
                space_name=eff_space,
                scope_name_sanitizer=self._scope_name_sanitizer,
                max_rows_limit=self._max_rows,
                sheet_max_rows=self._sheet_max_rows,
                limit_meta=eff_limit_meta,
                data_sheet_name=sheet_name,
                summary_sheet_name=profile_sheet,
                escape_formulas=self._escape_formulas,
                summary_style=self._summary_style,
                row_transformer=self._row_transformer,
                extra_summary_sections=self._extra_summary_sections,
                caliber_note_suffix=self._caliber_note_suffix,
                auto_render_sheet_partitions=self._auto_render_sheet_partitions,
            )

            exported_rows = 0
            truncated = False
            batch: list[Sequence[Any]] = []
            if isinstance(rows_iter, AsyncIterable):
                async for row in rows_iter:
                    if exported_rows >= self._max_rows:
                        truncated = True
                        break
                    batch.append(list(row))
                    exported_rows += 1
                    if self._progress_interval_rows > 0 and exported_rows % self._progress_interval_rows == 0:
                        pct = min(94, 70 + int(24 * exported_rows / max(1, self._max_rows)))
                        await progress("writing_workbook", pct, f"已流式写入 {exported_rows:,} 行明细")
                    if len(batch) >= 256:
                        await self._check_cancelled(ctx)
                        chunk = list(batch)
                        batch.clear()
                        await asyncio.to_thread(writer.write_rows, chunk)
            else:
                # 同步 Iterable 在事件循环按 256 行分片推进；若上游为阻塞数据库游标建议封装为 AsyncIterable
                for row in rows_iter:
                    if exported_rows >= self._max_rows:
                        truncated = True
                        break
                    batch.append(list(row))
                    exported_rows += 1
                    if self._progress_interval_rows > 0 and exported_rows % self._progress_interval_rows == 0:
                        pct = min(94, 70 + int(24 * exported_rows / max(1, self._max_rows)))
                        await progress("writing_workbook", pct, f"已流式写入 {exported_rows:,} 行明细")
                    if len(batch) >= 256:
                        await self._check_cancelled(ctx)
                        chunk = list(batch)
                        batch.clear()
                        await asyncio.to_thread(writer.write_rows, chunk)
            if batch:
                await self._check_cancelled(ctx)
                await asyncio.to_thread(writer.write_rows, batch)

            # 透传上游分块执行器探测到的真实超限截断状态（防止受 LIMIT/分块限流后误判 truncated=False）
            upstream_stats = getattr(rows_iter, "stats", None)
            if not truncated and bool(
                getattr(rows_iter, "truncated", False) or getattr(upstream_stats, "truncated", False)
            ):
                truncated = True

            summary = await asyncio.to_thread(writer.close, truncated=truncated)
        except BaseException:
            if writer is not None:
                await asyncio.shield(asyncio.to_thread(writer.abort))
            if tmp_path is not None:
                await asyncio.shield(asyncio.to_thread(tmp_path.unlink, True))
            raise

        if self._filename_builder is not None:
            raw_fname = str(self._filename_builder(title, payload, ctx) or "").strip()
            stem = raw_fname[:-5] if raw_fname.lower().endswith(".xlsx") else raw_fname
            out_filename = f"{sanitize_export_filename(stem, fallback='export', max_len=120)}.xlsx"
        else:
            out_filename = f"{sanitize_export_filename(title, fallback='export')}.xlsx"

        sum_payload: dict[str, Any] = {
            **summary,
            "title": title,
            "exportedRows": exported_rows,
            "truncated": truncated,
            "maxRowsLimit": self._max_rows,
        }
        if upstream_stats is not None:
            sum_payload["chunkStats"] = {
                "strategyName": getattr(upstream_stats, "strategy_name", ""),
                "chunked": bool(getattr(upstream_stats, "chunked", False)),
                "totalChunks": int(getattr(upstream_stats, "total_chunks", 0)),
                "completedChunks": int(getattr(upstream_stats, "completed_chunks", 0)),
                "totalRows": int(getattr(upstream_stats, "total_rows", 0)),
                "truncated": bool(getattr(upstream_stats, "truncated", False)),
                "fallbackReason": getattr(upstream_stats, "fallback_reason", None),
            }
        if tmp_path is not None:
            return ArtifactResult(
                filename=out_filename,
                mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                file_path=tmp_path,
                delete_source_after_save=True,
                summary_payload=sum_payload,
            )
        assert buf is not None
        return ArtifactResult(
            filename=out_filename,
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            content=buf.getvalue(),
            summary_payload=sum_payload,
        )


class ExcelExportCapability:
    """流式全量表格 Excel 导出积木（可选开启多轮 HITL 确认流、摘要扩展钩子与落盘零内存模式）。"""

    def __init__(
        self,
        fetcher: TabularBatchFetcher,
        *,
        max_rows: int = 50_000,
        sheet_max_rows: int = 1_000_000,
        spool_to_disk: bool = True,
        temp_dir: str | Path | None = None,
        is_cancelled: Callable[[], Awaitable[bool]] | None = None,
        summary_style: Literal["rich", "profile"] = "profile",
        header_resolver: (
            Callable[[Sequence[str], Mapping[str, Any], AgentContext], tuple[Sequence[str], Sequence[str]]] | None
        ) = None,
        masked_headers: Sequence[str] = (),
        row_transformer: Callable[[Sequence[Any]], Sequence[Any]] | None = None,
        space_name: str | Callable[[Mapping[str, Any], AgentContext], str] = "",
        scope_name_sanitizer: Callable[[str], str] | None = None,
        limit_meta: Mapping[str, Any] | Callable[[Mapping[str, Any], AgentContext], Mapping[str, Any]] | None = None,
        escape_formulas: bool = True,
        filename_builder: Callable[[str, Mapping[str, Any], AgentContext], str] | None = None,
        auto_render_sheet_partitions: bool = True,
        extra_summary_sections: (
            Sequence[SummaryTableSection]
            | Callable[[Mapping[str, Any]], Sequence[SummaryTableSection]]
        ) = (),
        caliber_note_suffix: str | Callable[[Mapping[str, Any]], str] = "",
        progress_interval_rows: int = 5000,
        modes: tuple[str, ...] = (),
        require_confirmation: bool = False,
        draft_store: HitlDraftStore | None = None,
        confirm_policy: Literal["always", "when_ambiguous", "never"] = "always",
        ambiguity_detector: AmbiguityDetectorFn | None = None,
        protected_arg_keys: Collection[str] = DEFAULT_PROTECTED_ARG_KEYS,
        dispatch_payload_builder: DraftDispatchPayloadFn | None = None,
        draft_inspector: DraftInspectorFn | None = None,
        draft_enricher: DraftEnricherFn | None = None,
        on_revise: ReviseHandlerFn | None = None,
        on_before_confirm: BeforeConfirmGuardFn | None = None,
        max_revisions: int = 3,
        confirm_spec: ExcelExportHitlSpec | None = None,
        expose_tool_name_in_metadata: bool | Callable[[AgentContext], bool] = True,
    ) -> None:
        self._fetcher = fetcher
        self._max_rows = max_rows
        self._sheet_max_rows = max(1, min(1_048_575, int(sheet_max_rows)))
        self._spool_to_disk = bool(spool_to_disk)
        self._temp_dir = temp_dir
        self._is_cancelled = is_cancelled
        self._summary_style: Literal["rich", "profile"] = summary_style
        self._header_resolver = header_resolver
        self._masked_headers = tuple(str(m) for m in masked_headers)
        self._row_transformer = row_transformer
        self._space_name = space_name
        self._scope_name_sanitizer = scope_name_sanitizer
        self._limit_meta = limit_meta
        self._escape_formulas = bool(escape_formulas)
        self._filename_builder = filename_builder
        self._auto_render_sheet_partitions = bool(auto_render_sheet_partitions)
        self._extra_summary_sections = extra_summary_sections
        self._caliber_note_suffix = caliber_note_suffix
        self._progress_interval_rows = max(0, int(progress_interval_rows))
        self._modes = frozenset(modes)
        self._require_confirmation = bool(require_confirmation)
        self._draft_store = draft_store
        self._confirm_policy = confirm_policy
        self._ambiguity_detector = ambiguity_detector
        self._protected_arg_keys = tuple(protected_arg_keys)
        self._dispatch_payload_builder = dispatch_payload_builder
        self._draft_inspector = draft_inspector
        self._draft_enricher = draft_enricher
        self._on_revise = on_revise
        self._on_before_confirm = on_before_confirm
        self._max_revisions = max(1, int(max_revisions))
        self._confirm_spec = confirm_spec
        self._expose_tool_name_in_metadata = expose_tool_name_in_metadata

    @property
    def name(self) -> str:
        return "excel"

    @property
    def version(self) -> str:
        return __version__

    def install(self, app: AgentRuntimeApp) -> None:
        """注册 Excel 执行器、全量导出委派工具及可选多轮 HITL 确认 Hook。"""
        app.register_executor(
            ExcelExportExecutor(
                self._fetcher,
                max_rows=self._max_rows,
                sheet_max_rows=self._sheet_max_rows,
                is_cancelled=self._is_cancelled,
                spool_to_disk=self._spool_to_disk,
                temp_dir=self._temp_dir,
                summary_style=self._summary_style,
                header_resolver=self._header_resolver,
                masked_headers=self._masked_headers,
                row_transformer=self._row_transformer,
                space_name=self._space_name,
                scope_name_sanitizer=self._scope_name_sanitizer,
                limit_meta=self._limit_meta,
                escape_formulas=self._escape_formulas,
                filename_builder=self._filename_builder,
                auto_render_sheet_partitions=self._auto_render_sheet_partitions,
                extra_summary_sections=self._extra_summary_sections,
                caliber_note_suffix=self._caliber_note_suffix,
                progress_interval_rows=self._progress_interval_rows,
            )
        )
        if self._require_confirmation:
            store = self._draft_store or InMemoryHitlDraftStore()
            app.register_hook(
                MultiRoundHitlConfirmHook(
                    tool_names=("delegate_excel_export",),
                    task_kind="excel_export",
                    draft_store=store,
                    request_builder=lambda draft, _ctx: build_excel_confirm_request(
                        draft,
                        spec=self._confirm_spec,
                    ),
                    confirm_policy=self._confirm_policy,
                    ambiguity_detector=self._ambiguity_detector,
                    protected_arg_keys=self._protected_arg_keys,
                    dispatch_payload_builder=self._dispatch_payload_builder,
                    draft_inspector=self._draft_inspector,
                    draft_enricher=self._draft_enricher,
                    on_revise=self._on_revise,
                    on_before_confirm=self._on_before_confirm,
                    max_revisions=self._max_revisions,
                    modes=self._modes or None,
                    expose_tool_name_in_metadata=self._expose_tool_name_in_metadata,
                    immediate_reply_builder=lambda _d, payload: (
                        f"已按您确认的配置提交 Excel 导出任务「{payload.get('title', '全量明细导出')}」，"
                        "完成后下载卡片将自动呈现在会话中。"
                    ),
                )
            )

        schema_props: dict[str, Any] = {
            "title": {"type": "string", "description": "导出文件名标题"},
            "sheet_name": {"type": "string", "description": "工作表标签名"},
            "query": {"type": "object", "description": "透传给业务查询器的过滤条件"},
        }
        if self._require_confirmation:
            schema_props["columns"] = {
                "type": "array",
                "items": {"type": "string"},
                "description": "可选：待确认的导出字段表头列表",
            }
            schema_props["scope_desc"] = {"type": "string", "description": "可选：导出数据范围与过滤口径说明"}
            schema_props["estimated_rows"] = {"type": "integer", "description": "可选：预估导出行数"}

        @local_tool(
            name="delegate_excel_export",
            description="提交异步全量数据 Excel 导出任务（支持安全公式转义与上限流式写出）。",
            parameters_schema={
                "type": "object",
                "properties": schema_props,
                "required": ["title"],
            },
            modes=self._modes,
            risk_level=ToolRiskLevel.READ,
            pack="delivery",
            stage="导出明细",
            title="导出 Excel 文件",
        )
        async def delegate_excel_export(args: dict[str, Any], ctx: AgentContext) -> ToolResult:
            task_uid = f"xls_{uuid.uuid4().hex[:10]}"
            title = str(args.get("title") or "全量明细导出")
            exec_payload = {**dict(args), "taskUid": task_uid, "title": title}
            if ctx.dispatch_payload_store is not None:
                await ctx.dispatch_payload_store.stash(task_uid, exec_payload)
                summary_payload = strip_protected_dict_keys(exec_payload, self._protected_arg_keys)
            else:
                summary_payload = strip_protected_dict_keys(args, self._protected_arg_keys)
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
                            "summaryPayload": summary_payload,
                        },
                    }
                ],
            )

        app.register_tool(delegate_excel_export)
