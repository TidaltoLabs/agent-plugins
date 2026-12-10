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
    ws = wb["Ledger"]
    loaded_rows = list(ws.iter_rows(values_only=True))
    assert len(loaded_rows) == 4  # 1 表头 + 3 数据行
    assert loaded_rows[1][1] == "'=HYPERLINK(\"http://evil\")"
    assert loaded_rows[2][1] == "'+200"

    # 空表头应抛 CoreError
    async def bad_fetcher(payload: dict[str, Any], ctx: AgentContext) -> tuple[list[str], Iterable[Sequence[Any]]]:
        _ = (payload, ctx)
        return [], []

    bad_exec = ExcelExportExecutor(bad_fetcher)
    with pytest.raises(CoreError):
        await bad_exec.run("x_bad", {"title": "空表"}, ctx, prog)
