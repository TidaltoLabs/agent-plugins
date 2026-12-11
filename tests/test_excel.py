"""[excel] 插件离线单测（流式写出、防公式注入与截断上限）。"""

from __future__ import annotations

import io
from collections.abc import Iterable, Sequence
from typing import Any

import pytest
from openpyxl import load_workbook
from tidaltolabs.agent_core import AgentContext, AgentRuntimeApp, CoreError, ModeSpec
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter

from tidaltolabs.agent_plugins import (
    ExcelExportCapability,
    ExcelExportExecutor,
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
            ["张三", "=HYPERLINK(\"http://evil\")", 100],
            ["李四", "+200", 200],
            ["王五", "常规数据", 300],
            ["赵六", "超出截断行", 400],
        ]
        return cols, rows

    rt_app = AgentRuntimeApp(llm=LlmRouter(LlmKitConfig()))
    rt_app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    rt_app.register_capability(ExcelExportCapability(fetcher, max_rows=3))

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
    assert res.summary_payload["exportedRows"] == 3
    assert res.summary_payload["truncated"] is True
    assert stages == ["querying_data", "writing_workbook"]

    wb = load_workbook(io.BytesIO(res.content), read_only=True)
    assert "数据覆盖率与字段画像" in wb.sheetnames
    ws = wb["Ledger"]
    loaded_rows = list(ws.iter_rows(values_only=True))
    assert len(loaded_rows) == 4  # 1 表头 + 3 数据行
    assert loaded_rows[1][1] == "'=HYPERLINK(\"http://evil\")"
    assert loaded_rows[2][1] == "'+200"

    ws_prof = wb["数据覆盖率与字段画像"]
    prof_rows = list(ws_prof.iter_rows(values_only=True))
    assert prof_rows[0][0] == "字段名"
    assert prof_rows[1][0] == "姓名" and prof_rows[1][3] == 100.0
    assert res.summary_payload["columnProfiles"][2]["inferredType"] == "number"

    # 验证独立 StreamingCoverageProfiler 空值与混合类型统计
    from tidaltolabs.agent_plugins import StreamingCoverageProfiler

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
