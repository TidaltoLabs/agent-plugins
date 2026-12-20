"""[excel] 插件离线单测（流式写出、防公式注入与截断上限）。"""

from __future__ import annotations

import io
from collections.abc import Iterable, Sequence
from typing import Any

import pytest
from openpyxl import load_workbook
from tidaltolabs.agent_core import AgentContext, AgentRuntimeApp, CoreError, ModeSpec
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter

from tidaltolabs.agent_plugins.excel import (
    ExcelExportCapability,
    ExcelExportConfig,
    ExcelExportExecutor,
    ExcelWriteConfig,
    WorkbookStyleConfig,
    display_width,
    normalize_excel_cell,
    sanitize_export_filename,
    sanitize_spreadsheet_cell,
)


def test_sanitize_spreadsheet_cell() -> None:
    """验证危险公式前导字符均自动加上单引号安全转义，数值与普通文本原样保留。"""
    assert sanitize_spreadsheet_cell("=CMD|' /C calc'!A0") == "'=CMD|' /C calc'!A0"
    assert sanitize_spreadsheet_cell("+1+1") == "'+1+1"
    assert sanitize_spreadsheet_cell("-SUM(A1)") == "'-SUM(A1)"
    assert sanitize_spreadsheet_cell("@evil") == "'@evil"
    assert sanitize_spreadsheet_cell(123.45) == 123.45
    assert sanitize_spreadsheet_cell("正常单元格") == "正常单元格"


def test_excel_cell_helpers_and_filename_sanitizer() -> None:
    """验证 display_width、normalize_excel_cell（长整型/前导零/NaN）与安全文件名清洗。"""
    assert display_width("员工ID") == 6
    assert sanitize_export_filename("各单位/月度:汇总*表?") == "各单位_月度_汇总_表"
    assert sanitize_export_filename("///", fallback="默认导出") == "默认导出"

    assert normalize_excel_cell(None) == ""
    assert normalize_excel_cell(True) == "是"
    assert normalize_excel_cell(False) == "否"
    assert normalize_excel_cell(float("nan")) == ""
    assert normalize_excel_cell("00123") == "00123"
    assert normalize_excel_cell("1234567890123") == "1234567890123"
    assert normalize_excel_cell(1234567890123) == "1234567890123"
    assert normalize_excel_cell("42") == 42
    assert normalize_excel_cell("3.14") == 3.14
    assert normalize_excel_cell("1001", id_like=True) == "1001"
    assert normalize_excel_cell("=SUM(A1)") == "'=SUM(A1)"


async def test_excel_export_streaming_truncation_and_capability() -> None:
    """验证 ExcelExportExecutor 流式写表、max_rows 截断提示及公式注入防护。"""

    async def fetcher(payload: dict[str, Any], ctx: AgentContext) -> tuple[list[str], Iterable[Sequence[Any]]]:
        _ = (payload, ctx)
        cols = ["姓名", "备注", "金额"]
        rows = [
            ["张三", '=HYPERLINK("http://evil")', 100],
            ["李四", "+200", 200],
            ["王五", "常规数据", 300],
            ["赵六", "超出截断行", 400],
        ]
        return cols, rows

    rt_app = AgentRuntimeApp(llm=LlmRouter(LlmKitConfig()))
    rt_app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    rt_app.register_capability(
        ExcelExportCapability(fetcher, config=ExcelExportConfig(write=ExcelWriteConfig(max_rows=3)))
    )

    assert rt_app.registry.get("delegate_excel_export") is not None
    executor = rt_app.get_executor("excel_export")
    assert isinstance(executor, ExcelExportExecutor)

    stages: list[str] = []

    async def prog(stage: str, pct: int, msg: str) -> None:
        _ = (pct, msg)
        stages.append(stage)

    ctx = rt_app.create_context(user_id="u1", username="alice")
    res = await executor.run("x1", {"title": "财务导出", "sheet_name": "Ledger"}, ctx, prog)

    assert res.filename == "财务导出.xlsx"
    assert res.file_path is not None and res.delete_source_after_save is True
    assert res.content is None
    assert res.summary_payload["exportedRows"] == 3
    assert res.summary_payload["truncated"] is True
    assert stages == ["querying_data", "writing_workbook"]

    try:
        wb = load_workbook(res.file_path, read_only=True)
        try:
            assert "数据覆盖率与字段画像" in wb.sheetnames
            ws = wb["Ledger"]
            loaded_rows = list(ws.iter_rows(values_only=True))
            assert len(loaded_rows) == 4  # 1 表头 + 3 数据行
            assert loaded_rows[1][1] == '\'=HYPERLINK("http://evil")'
            assert loaded_rows[2][1] == "'+200"

            ws_prof = wb["数据覆盖率与字段画像"]
            prof_rows = list(ws_prof.iter_rows(values_only=True))
            assert prof_rows[0][0] == "字段名"
            assert prof_rows[1][0] == "姓名" and prof_rows[1][3] == 100.0
        finally:
            wb.close()
    finally:
        res.file_path.unlink(missing_ok=True)
    assert res.summary_payload["columnProfiles"][2]["inferredType"] == "number"

    # 验证独立 StreamingCoverageProfiler 空值与混合类型统计
    from tidaltolabs.agent_plugins.excel import StreamingCoverageProfiler

    profiler = StreamingCoverageProfiler(["部门", "评分"])
    profiler.observe_row(["研发", 95])
    profiler.observe_row(["", "N/A"])
    profs = profiler.finalize()
    assert profs[0].coverage_pct == 50.0
    assert profs[1].inferred_type == "mixed"

    # 空表头应抛 CoreError
    async def bad_fetcher(payload: dict[str, Any], ctx: AgentContext) -> tuple[list[str], Iterable[Sequence[Any]]]:
        _ = (payload, ctx)
        return [], []

    bad_exec = ExcelExportExecutor(bad_fetcher)
    with pytest.raises(CoreError):
        await bad_exec.run("x_bad", {"title": "空表"}, ctx, prog)


def test_rich_profiler_and_dual_sheet_workbook_writer(tmp_path: Any) -> None:
    """验证 RichCoverageProfiler、StreamingDualSheetWorkbookWriter 与时间戳文件名生成。"""
    from datetime import datetime, timedelta, timezone

    from tidaltolabs.agent_plugins.excel import (
        RichCoverageProfiler,
        StreamingDualSheetWorkbookWriter,
        build_timestamped_export_filename,
    )

    ts = datetime(2026, 12, 11, 14, 30, 0, tzinfo=timezone(timedelta(hours=8)))
    fname = build_timestamped_export_filename("月度明细:汇总/v2", now=ts)
    assert fname == "月度明细_汇总_v2_20261211_143000.xlsx"

    out_file = tmp_path / "dual_sheet.xlsx"
    writer = StreamingDualSheetWorkbookWriter(
        out_file,
        display_headers=["统计日期", "分厂名称", "员工编号", "考勤分", "手机号"],
        raw_headers=["dt", "factory", "emp_no", "score", "mobile"],
        write_config=ExcelWriteConfig(
            max_rows=50000, limit_meta={"limit_mode": "full_export_capped"}, escape_formulas=False
        ),
        style_config=WorkbookStyleConfig(
            masked_headers=["mobile"], title="月度在册考勤全量导出", space_name="健康台账"
        ),
    )
    rows: list[list[Any]] = [
        ["2026-12-01", "一厂", "00102", "=SUM(A1)", "138****0001"],
        ["2026-12-02", "二厂", "2072123362235691009", 95, "138****0002"],
        ["2026-12-03", "一厂", "E0003", None, "138****0003"],
    ]
    assert writer.write_rows(rows) == 3
    summary = writer.close(truncated=False)

    assert isinstance(writer.profiler, RichCoverageProfiler)
    assert summary["rowCount"] == 3
    assert summary["periodCoverage"][0]["min"] == "2026-12-01"
    assert summary["periodCoverage"][0]["max"] == "2026-12-03"
    assert summary["dimensionDistributions"][0]["column"] == "分厂名称"
    assert summary["dimensionDistributions"][0]["topValues"][0]["value"] == "一厂"
    assert summary["maskedColumns"] == ["手机号（已脱敏）"]

    wb = load_workbook(out_file, read_only=True)
    assert wb.sheetnames == ["数据明细", "数据说明与覆盖摘要"]
    data_rows = list(wb["数据明细"].iter_rows(values_only=True))
    assert data_rows[0] == ("统计日期", "分厂名称", "员工编号", "考勤分", "手机号（已脱敏）")
    assert data_rows[1][2] == "00102"
    assert data_rows[2][2] == "2072123362235691009"
    assert data_rows[1][3] == "=SUM(A1)"

    abort_file = tmp_path / "aborted.xlsx"
    writer2 = StreamingDualSheetWorkbookWriter(
        abort_file,
        display_headers=["列1"],
        raw_headers=["col1"],
    )
    writer2.write_rows([["val"]])
    writer2.abort()
    assert not abort_file.exists()

    # summary_style="profile" 时应跳过 RichCoverageProfiler，仅运行单遍 StreamingCoverageProfiler
    prof_buf = io.BytesIO()
    writer_prof = StreamingDualSheetWorkbookWriter(
        prof_buf,
        display_headers=["姓名", "分值"],
        raw_headers=["name", "score"],
        style_config=WorkbookStyleConfig(summary_style="profile"),
    )
    assert writer_prof.profiler is None
    assert writer_prof.write_rows([["张三", 98], ["李四", None]]) == 2
    prof_summary = writer_prof.close(truncated=False)
    assert prof_summary["rowCount"] == 2
    assert len(prof_summary["columnProfiles"]) == 2
    assert prof_summary["columnProfiles"][1]["coveragePct"] == 50.0
