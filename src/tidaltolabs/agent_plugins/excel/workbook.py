"""流式多 Sheet Excel 工作簿写入器（`constant_memory=True`、懒分片与覆盖摘要渲染）。"""

from __future__ import annotations

import io
import math
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO, Literal

from tidaltolabs.agent_core import CoreError

from tidaltolabs.agent_plugins.excel._write_config import ExcelWriteConfig, WorkbookStyleConfig
from tidaltolabs.agent_plugins.excel.cells import (
    _matches_id_keyword,
    display_width,
    normalize_excel_cell,
    sanitize_sheet_name,
    sanitize_spreadsheet_cell,
)
from tidaltolabs.agent_plugins.excel.ports import ExportArtifactMeta
from tidaltolabs.agent_plugins.excel.profiler import (
    ColumnCoverageProfile,
    RichCoverageProfiler,
    StreamingCoverageProfiler,
    SummaryTableSection,
)


class StreamingDualSheetWorkbookWriter:
    """流式多 Sheet（数据明细自动分片 + 数据说明与覆盖摘要）`.xlsx` 写入器（`constant_memory=True`）。"""

    def __init__(
        self,
        output_path: Path | str | BinaryIO,
        *,
        display_headers: Sequence[str],
        raw_headers: Sequence[str],
        write_config: ExcelWriteConfig | None = None,
        style_config: WorkbookStyleConfig | None = None,
    ) -> None:
        try:
            import xlsxwriter
        except ImportError as exc:
            raise CoreError(
                "EXCEL_DEPENDENCY_MISSING",
                "缺少 XlsxWriter 依赖，请执行 `pip install tidaltolabs-agent-plugins[excel]`。",
                status_code=500,
            ) from exc

        w_cfg = write_config or ExcelWriteConfig()
        s_cfg = style_config or WorkbookStyleConfig()
        self.write_config = w_cfg
        self.style_config = s_cfg

        if isinstance(output_path, (str, Path, os.PathLike)):
            self._in_memory = False
            self._output_stream: BinaryIO | None = None
            self.output_path: Path | None = Path(output_path)
        else:
            self._in_memory = True
            self._output_stream = output_path
            self.output_path = None
        self._summary_style: Literal["rich", "profile"] = s_cfg.summary_style
        self._row_transformer = s_cfg.row_transformer
        self._extra_sections_builder = (
            s_cfg.extra_summary_sections
            if callable(s_cfg.extra_summary_sections)
            else tuple(s_cfg.extra_summary_sections)
        )
        self._caliber_suffix_builder: Any = (
            s_cfg.caliber_note_suffix
            if callable(s_cfg.caliber_note_suffix)
            else str(s_cfg.caliber_note_suffix or "")
        )
        self._auto_render_sheet_partitions = bool(s_cfg.auto_render_sheet_partitions)
        self._column_profiler = (
            StreamingCoverageProfiler(display_headers) if s_cfg.summary_style == "profile" else None
        )
        self.title = str(s_cfg.title or "全量数据导出")
        self.space_name = (
            s_cfg.scope_name_sanitizer(s_cfg.space_name)
            if s_cfg.scope_name_sanitizer is not None
            else (str(s_cfg.space_name or "").strip() or "授权数据空间")
        )
        self.max_rows_limit = int(w_cfg.max_rows)
        self._sheet_max_rows = max(1, min(1_048_575, int(w_cfg.sheet_max_rows)))
        raw_lm = w_cfg.limit_meta
        self.limit_meta: dict[str, Any] = dict(raw_lm) if isinstance(raw_lm, Mapping) else {}
        self._used_sheet_names_lower: set[str] = set()
        self._data_sheet_name = sanitize_sheet_name(
            s_cfg.data_sheet_name,
            fallback="数据明细",
            used_names=self._used_sheet_names_lower,
        )
        self._data_sheet_base = self._data_sheet_name
        self._summary_sheet_name = sanitize_sheet_name(
            s_cfg.summary_sheet_name,
            fallback="数据说明与覆盖摘要",
            used_names=self._used_sheet_names_lower,
        )
        self._escape_formulas = bool(w_cfg.escape_formulas)
        self.masked_set = {str(m).strip() for m in s_cfg.masked_headers if str(m).strip()}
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
                id_header_keywords=s_cfg.id_header_keywords,
                scope_name_sanitizer=s_cfg.scope_name_sanitizer,
            )
            if s_cfg.summary_style == "rich"
            else None
        )
        id_kw = tuple(str(k).lower() for k in s_cfg.id_header_keywords)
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

    def write_row(self, row: Sequence[Any]) -> int:
        """流式写入单行明细并返回累计写入总行数。"""
        return self.write_rows((row,))

    def write_rows(self, rows: Sequence[Sequence[Any]]) -> int:
        """流式写入一批明细行并按需懒切换数据分片，返回当前累计写入总行数（线程锁串行保护）。"""
        with self._io_lock:
            if self._closed or self._workbook_closed:
                raise RuntimeError("StreamingDualSheetWorkbookWriter 已关闭，禁止继续写入")
            for raw_row in rows:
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
        for ci in (1, 2, 3):
            ws.write_blank(r, ci, None, self._sec_fmt)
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
            for ci in (1, 2, 3):
                ws.write_blank(r, ci, None, self._sec_fmt)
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
            for ci in (1, 2, 3):
                ws.write_blank(r, ci, None, self._sec_fmt)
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
        for ci in (1, 2, 3):
            ws.write_blank(r, ci, None, self._sec_fmt)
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
        """写入覆盖率摘要（含多表分片明细与延迟扩展区段）、关闭并落盘 `.xlsx`。"""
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
            elif eff_sections:
                self._write_summary_sheet(summary, extra_sections=eff_sections)
            else:
                self._write_summary_sheet(summary)

            self._workbook.close()
            self._workbook_closed = True
            return summary

    def finalize(
        self,
        *,
        truncated: bool = False,
        caliber_note_suffix: str | Callable[[Mapping[str, Any]], str] = "",
        extra_summary_sections: (
            Sequence[SummaryTableSection]
            | Callable[[Mapping[str, Any]], Sequence[SummaryTableSection]]
        ) = (),
    ) -> ExportArtifactMeta:
        """完成工作簿写入并返回标准化 `ExportArtifactMeta`（委托 `close(...)` 并回填路径与字节数）。"""
        summary = self.close(
            truncated=truncated,
            caliber_note_suffix=caliber_note_suffix,
            extra_summary_sections=extra_summary_sections,
        )
        byte_size: int | None = None
        output_path_str: str | None = None
        if self.output_path is not None:
            output_path_str = str(self.output_path)
            try:
                if self.output_path.exists():
                    byte_size = self.output_path.stat().st_size
            except OSError:
                byte_size = None
        elif self._output_stream is not None and not getattr(self._output_stream, "closed", False):
            try:
                cur_pos = self._output_stream.tell()
                end_pos = self._output_stream.seek(0, io.SEEK_END)
                byte_size = int(end_pos)
                self._output_stream.seek(cur_pos)
            except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
                byte_size = None
        return ExportArtifactMeta(
            row_count=int(summary.get("rowCount", self._total_rows)),
            truncated=bool(summary.get("truncated", truncated)),
            sheet_names=tuple(str(n) for n in summary.get("sheetNames", ())),
            output_path=output_path_str,
            byte_size=byte_size,
            summary=summary,
        )

    def abort(self) -> None:
        """异常或取消时串行安全关闭底层工作簿句柄并删除残缺临时文件。"""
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


__all__ = ["ExcelWriteConfig", "StreamingDualSheetWorkbookWriter", "WorkbookStyleConfig"]
