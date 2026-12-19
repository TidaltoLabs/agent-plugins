"""单遍流式 Excel 数据覆盖率、周期极值与维度分布画像器。"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from tidaltolabs.agent_plugins.excel.cells import (
    _CST_TZ,
    _DEFAULT_ID_HEADER_KEYWORDS,
    _NUMERIC_TEXT_RE,
    _matches_id_keyword,
    display_width,
    sanitize_spreadsheet_cell,
)

_MAX_DISTINCT_TRACK = 2000
_MAX_PERIOD_TRACK = 500
_WIDTH_SAMPLE_ROWS = 200
DEFAULT_MAX_PROFILE_COLUMNS = 256
DEFAULT_MAX_DIM_SAMPLE_ROWS = 50_000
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


@dataclass(frozen=True)
class SummaryTableSection:
    """附加渲染于 Excel 摘要页尾部的扩展表格区段（如分块口径说明、权限审计摘录）。"""

    title: str
    headers: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...] = ()


@dataclass(frozen=True)
class ColumnCoverageProfile:
    """单列数据覆盖率与类型推断画像。"""

    column_name: str
    non_null_count: int
    total_rows: int
    coverage_pct: float
    inferred_type: str
    sample_value: str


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
        max_profile_columns: int = DEFAULT_MAX_PROFILE_COLUMNS,
        max_dim_sample_rows: int = DEFAULT_MAX_DIM_SAMPLE_ROWS,
    ) -> None:
        self.display_headers = [str(h) for h in display_headers]
        self.raw_headers = [str(h) for h in raw_headers]
        n = len(self.display_headers)
        if len(self.raw_headers) != n:
            raise ValueError("display_headers 与 raw_headers 长度必须一致")
        self.col_count = n
        self._max_profile_columns = max(1, int(max_profile_columns))
        self._max_dim_sample_rows = max(1, int(max_dim_sample_rows))
        self._profile_col_limit = min(n, self._max_profile_columns)
        self._profile_truncated = n > self._max_profile_columns
        self.masked_flags = [bool(m) for m in masked_flags] if len(masked_flags) == n else [False] * n
        self._scope_sanitizer = scope_name_sanitizer
        period_raw_set = {str(k).strip().lower() for k in period_raw_keys}
        id_kw = tuple(str(k).lower() for k in id_header_keywords)

        self.total_rows = 0
        self.non_null_counts = [0] * n
        self.width_max = [max(12, min(48, display_width(h) + 4)) for h in self.display_headers]

        self._period_candidates: list[bool] = [
            i < self._profile_col_limit
            and (any(kw in h for kw in period_header_keywords) or r.strip().lower() in period_raw_set)
            for i, (h, r) in enumerate(zip(self.display_headers, self.raw_headers, strict=True))
        ]
        self._id_like: list[bool] = [
            _matches_id_keyword(h, id_kw) or _matches_id_keyword(r, id_kw)
            for h, r in zip(self.display_headers, self.raw_headers, strict=True)
        ]
        self._period_min: list[str | None] = [None] * n
        self._period_max: list[str | None] = [None] * n
        self._period_distinct: list[set[str]] = [set() for _ in range(n)]
        self._period_overflow: list[bool] = [i >= self._profile_col_limit for i in range(n)]

        self._dim_counts: list[dict[str, int]] = [{} for _ in range(n)]
        self._dim_disabled: list[bool] = [
            (i >= self._profile_col_limit) or masked or is_period or is_id
            for i, (masked, is_period, is_id) in enumerate(
                zip(self.masked_flags, self._period_candidates, self._id_like, strict=True)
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

            # 宽表/超长表 OOM 防护：超出列数上限或维度采样行数上限后仅维护 O(1) 非空率计数
            if i >= self._profile_col_limit:
                continue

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

            if self._dim_disabled[i] or row_idx > self._max_dim_sample_rows:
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
            "profiledColumnCount": self._profile_col_limit,
            "profileTruncated": self._profile_truncated,
        }


class StreamingCoverageProfiler:
    """单遍流式字段覆盖率与类型推断统计器（零全量内存缓冲，含宽表列数与采样上限保护）。"""

    def __init__(
        self,
        columns: Sequence[str],
        *,
        max_profile_columns: int = DEFAULT_MAX_PROFILE_COLUMNS,
        max_sample_rows: int = DEFAULT_MAX_DIM_SAMPLE_ROWS,
    ) -> None:
        self._columns = list(columns)
        self._profile_col_limit = min(len(self._columns), max(1, int(max_profile_columns)))
        self._max_sample_rows = max(1, int(max_sample_rows))
        self.profile_truncated = len(self._columns) > self._profile_col_limit
        self._total_rows = 0
        self._non_null = [0] * len(self._columns)
        self._types: list[set[str]] = [set() for _ in range(self._profile_col_limit)]
        self._samples: list[str] = [""] * self._profile_col_limit

    def observe_row(self, row: Sequence[Any]) -> None:
        """流式消费一行原始数据并实时更新列统计与示例值（超列数上限仅记非空率）。"""
        self._total_rows += 1
        sample_types = self._total_rows <= self._max_sample_rows
        for idx in range(len(self._columns)):
            val = row[idx] if idx < len(row) else None
            if val is None or (isinstance(val, str) and not val.strip()):
                continue
            self._non_null[idx] += 1
            if idx >= self._profile_col_limit or not sample_types:
                continue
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
            if idx >= self._profile_col_limit:
                inferred = "unprofiled"
                sample_val = ""
            else:
                tset = self._types[idx]
                if not tset:
                    inferred = "empty"
                elif len(tset) == 1:
                    inferred = next(iter(tset))
                else:
                    inferred = "mixed"
                sample_val = self._samples[idx]
            out.append(
                ColumnCoverageProfile(
                    column_name=name,
                    non_null_count=nn,
                    total_rows=self._total_rows,
                    coverage_pct=pct,
                    inferred_type=inferred,
                    sample_value=sample_val,
                )
            )
        return tuple(out)


__all__ = [
    "ColumnCoverageProfile",
    "DEFAULT_MAX_DIM_SAMPLE_ROWS",
    "DEFAULT_MAX_PROFILE_COLUMNS",
    "RichCoverageProfiler",
    "StreamingCoverageProfiler",
    "SummaryTableSection",
]
