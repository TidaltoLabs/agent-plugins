"""M22 (1.0.0b8) `agent-plugins` 原位分块重写、多 Sheet 扩展执行器、Policy P2-2 与 PDF 去反射单测。"""

from __future__ import annotations

import asyncio
import inspect
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from openpyxl import load_workbook
from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    ModeSpec,
    ToolCallRequest,
    ToolResult,
)
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter

from tidaltolabs.agent_plugins.excel import (
    ChainedChunkStrategy,
    ChunkExecutionStats,
    DateRangeChunkStrategy,
    DefaultExportSqlCapturePolicy,
    ExcelExportCapability,
    ExcelExportConfig,
    ExcelExportExecutor,
    ExcelFormattingConfig,
    ExcelWriteConfig,
    KeyPrefixBucketChunkStrategy,
    KeyPrefixChunkConfig,
    StreamingDualSheetWorkbookWriter,
    SummaryTableSection,
    WorkbookStyleConfig,
    analyze_plain_select,
    prepare_export_sql,
    stream_chunked_export_rows,
)
from tidaltolabs.agent_plugins.pdf import PdfClientConfig, PdfRenderClient, PdfRenderRequest


async def test_chunker_chinese_aliases_join_subquery_and_auto_date_discovery() -> None:
    """验证 FROM 子查询拦截、中文别名与多表 JOIN 下 u.dt 原位重写 + GROUP BY + 冗余边界折叠 1=1。"""
    sub_ctx = analyze_plain_select("SELECT a FROM (SELECT id AS a FROM emp) t")
    assert sub_ctx.is_plain_select is False
    assert sub_ctx.has_subquery_from is True
    assert sub_ctx.reason == "SUBQUERY_IN_FROM"

    sql = (
        "SELECT u.dt AS 业务日期, p.real_name AS 姓名 "
        "FROM fact_emp u LEFT JOIN dim_person p ON u.id = p.id "
        "WHERE u.status = 'A' AND u.dt BETWEEN '2026-01-01' AND '2026-01-05' "
        "AND u.dt >= '2026-01-01'"
    )
    prep = prepare_export_sql(sql, max_rows=50_000, strip_sample_limit=True)
    assert prep.plain_context.is_plain_select is True
    assert prep.plain_context.has_joins is True
    assert "fact_emp u LEFT JOIN dim_person p" in prep.plain_context.from_clause

    seen_probes: list[str] = []

    async def _probe(probe_sql: str) -> tuple[tuple[str, str], list[tuple[Any, int]]]:
        seen_probes.append(probe_sql)
        return (
            ("_chunk_dt", "_chunk_cnt"),
            [
                ("2026-01-01", 80),
                ("2026-01-02", 20),
                ("2026-01-03", 120),
                ("2026-01-05", 40),
            ],
        )

    # date_column=None 自动探测闭合日期列，真实分布贪心打包（80+20<=110 -> 一块；120 -> 一块；40 -> 一块）
    ds = DateRangeChunkStrategy(
        date_column=None,
        target_rows_per_chunk=110,
        min_rows_to_chunk=10,
        allow_joins=True,
    )
    plan = await ds.plan_chunks(prep, probe_query=_probe)
    assert len(seen_probes) == 1
    assert "_t_probe" not in seen_probes[0]
    assert "FROM fact_emp u LEFT JOIN dim_person p ON u.id = p.id WHERE" in seen_probes[0]
    assert "GROUP BY u.dt" in seen_probes[0]

    assert len(plan.chunks) == 3
    assert plan.chunks[0].where_predicate == "u.dt BETWEEN '2026-01-01' AND '2026-01-02'"
    assert plan.chunks[1].where_predicate == "u.dt = '2026-01-03'"
    assert plan.chunks[2].where_predicate == "u.dt = '2026-01-05'"
    # 原位替换第一个 BETWEEN 并把冗余 u.dt >= '2026-01-01' 折叠为 1=1，且保留中文别名
    assert "业务日期" in plan.chunks[0].sql and "u.status = 'A'" in plan.chunks[0].sql
    assert "1=1" in plan.chunks[0].sql
    # P0-13：含 ORDER BY 的查询必须禁止分块并显式降级为 ORDER_BY_REQUIRES_GLOBAL_SORT
    ordered_prep = prepare_export_sql(f"{sql} ORDER BY u.dt", max_rows=50_000, strip_sample_limit=True)
    ordered_plan = await ds.plan_chunks(ordered_prep, probe_query=_probe)
    assert ordered_plan.chunks == () and ordered_plan.fallback_reason == "ORDER_BY_REQUIRES_GLOBAL_SORT"

    # 越界日期校验拦截（例如 mock 返回不在闭合区间内的日期）
    oob_plan = await ds.plan_chunks(
        prep,
        probe_query=lambda _s: asyncio.sleep(0, result=(("_chunk_dt", "_chunk_cnt"), [("2026-02-01", 100)])),
    )
    assert oob_plan.chunks == () and oob_plan.fallback_reason == "DATE_OUT_OF_BOUNDS"

    # 严格开区间 > / < 解析 + month 分桶验证
    sql_open = "SELECT id, dt FROM emp WHERE dt > '2026-01-31' AND dt < '2026-03-01'"
    ds_month = DateRangeChunkStrategy(None, bucket="month", target_rows_per_chunk=500, min_rows_to_chunk=10)
    m_plan = await ds_month.plan_chunks(
        prepare_export_sql(sql_open, max_rows=5000),
        probe_query=lambda _s: asyncio.sleep(
            0,
            result=(("_chunk_dt", "_chunk_cnt"), [(date(2026, 2, 1), 100), (date(2026, 2, 15), 200)]),
        ),
    )
    assert len(m_plan.chunks) == 1
    assert m_plan.chunks[0].where_predicate == "dt BETWEEN '2026-02-01' AND '2026-02-28'"

    # 非整月边界 + bucket="month" 不得向月初/月末外扩原 WHERE 过滤区间
    sql_partial_m = "SELECT id, dt FROM emp WHERE dt BETWEEN '2026-01-15' AND '2026-02-10'"
    pm_plan = await ds_month.plan_chunks(
        prepare_export_sql(sql_partial_m, max_rows=5000),
        probe_query=lambda _s: asyncio.sleep(
            0,
            result=(("_chunk_dt", "_chunk_cnt"), [(date(2026, 1, 20), 100), (date(2026, 2, 5), 100)]),
        ),
    )
    assert len(pm_plan.chunks) == 1
    assert pm_plan.chunks[0].where_predicate == "dt BETWEEN '2026-01-15' AND '2026-02-10'"
    assert "2026-01-01" not in pm_plan.chunks[0].sql and "2026-02-28" not in pm_plan.chunks[0].sql


async def test_key_prefix_bucket_zero_sentinel_collision_in_clause_and_chained() -> None:
    """验证 3 列标志消除 __NULL__ 碰撞、IN (...) 与空串合并、cast_type=None 与 ChainedChunkStrategy。"""
    prep = prepare_export_sql("SELECT code, amt FROM orders WHERE amt > 0", max_rows=10_000)
    seen_sql: list[str] = []

    async def _probe_3col(probe_sql: str) -> tuple[tuple[str, str, str], list[tuple[int, str, int]]]:
        seen_sql.append(probe_sql)
        return (
            ("_is_empty", "bucket_key", "cnt"),
            [
                (0, "__NULL__", 60),
                (0, "O101", 20),
                (0, "O102", 25),
                (1, "", 15),
            ],
        )

    ks = KeyPrefixBucketChunkStrategy(
        "code",
        config=KeyPrefixChunkConfig(
            prefix_length=4,
            cast_type=None,
            merge_empty_with_null=True,
            escape_backslash=False,
            target_rows_per_chunk=50,
            min_rows_to_chunk=10,
            dialect="starrocks",
        ),
    )
    plan = await ks.plan_chunks(prep, probe_query=_probe_3col)
    assert "_t_probe" not in seen_sql[0]
    assert "CAST(" not in seen_sql[0]
    assert "GROUP BY bucket_key, _is_empty" in seen_sql[0]

    # 默认 auto 模式必须输出 collation 安全的 SUBSTR(...) IN (...)，防止 PG/MySQL 默认排序规则重行/漏行
    preds = [c.where_predicate for c in plan.chunks]
    assert any("SUBSTR(code, 1, 4) IN ('__NULL__')" in p for p in preds)
    assert any("SUBSTR(code, 1, 4) IN ('O101', 'O102')" in p for p in preds)
    assert any("code IS NULL OR code = ''" in p for p in preds)

    # StarRocks 无安全二进制 COLLATE 修饰，即使显式开启 predicate_mode="range" 也必须强制回退 SUBSTR
    ks_range = KeyPrefixBucketChunkStrategy(
        "code",
        config=KeyPrefixChunkConfig(
            prefix_length=4,
            cast_type=None,
            merge_empty_with_null=True,
            escape_backslash=False,
            target_rows_per_chunk=50,
            min_rows_to_chunk=10,
            dialect="starrocks",
            predicate_mode="range",
        ),
    )
    range_plan = await ks_range.plan_chunks(prep, probe_query=_probe_3col)
    range_preds = [c.where_predicate for c in range_plan.chunks]
    assert any("SUBSTR(code, 1, 4) IN ('__NULL__')" in p for p in range_preds)
    assert any("SUBSTR(code, 1, 4) IN ('O101', 'O102')" in p for p in range_preds)

    # Postgres 具备安全二进制 COLLATE "C"，显式 predicate_mode="range" 可合并相邻定长前缀
    ks_range_pg = KeyPrefixBucketChunkStrategy(
        "code",
        config=KeyPrefixChunkConfig(
            prefix_length=4,
            cast_type=None,
            merge_empty_with_null=True,
            escape_backslash=False,
            target_rows_per_chunk=50,
            min_rows_to_chunk=10,
            dialect="postgres",
            predicate_mode="range",
        ),
    )
    pg_range_preds = [c.where_predicate for c in (await ks_range_pg.plan_chunks(prep, probe_query=_probe_3col)).chunks]
    assert any("SUBSTR(code, 1, 4) IN ('__NULL__')" in p for p in pg_range_preds)
    assert any("(code COLLATE \"C\" >= 'O101' AND code COLLATE \"C\" < 'O103')" in p for p in pg_range_preds)

    # ChainedChunkStrategy：策略 1 无日期范围自动回退策略 2
    chain = ChainedChunkStrategy([DateRangeChunkStrategy(None, min_rows_to_chunk=10), ks])
    c_plan = await chain.plan_chunks(prep, probe_query=_probe_3col)
    assert c_plan.strategy_name == "key_prefix_bucket" and len(c_plan.chunks) == 3


async def test_stream_chunked_three_bug_fixes_and_stats() -> None:
    """验证 stream_chunked_export_rows 的 +1 行真实截断信号、首块 0 行保表头与首块前取消检查。"""
    prep = prepare_export_sql("SELECT id, name FROM emp WHERE status = 'ACTIVE'", max_rows=100)
    ks = KeyPrefixBucketChunkStrategy(
        "id", config=KeyPrefixChunkConfig(min_rows_to_chunk=1, target_rows_per_chunk=1, dialect="starrocks")
    )

    # 1. Bug 3: 首块探测或执行前检查取消
    exec_called = False

    async def _never_call(_sql: str, _c: Any) -> tuple[list[str], list[list[Any]]]:
        nonlocal exec_called
        exec_called = True
        return ["id"], [[1]]

    with pytest.raises(asyncio.CancelledError):
        await stream_chunked_export_rows(
            prep,
            strategy=ks,
            execute_chunk_query=_never_call,
            is_cancelled=lambda: asyncio.sleep(0, result=True),
        )
    assert exec_called is False

    # 2. Bug 1 & Bug 2: 首块返回空列头与 0 行 -> 自动切至下一块取列头；超 limit_cap -> stats.truncated=True
    captured_stats: list[ChunkExecutionStats] = []
    chunk_events: list[tuple[int, int]] = []

    async def _exec_empty_first_then_trunc(sql: str, _c: Any) -> tuple[list[str], list[list[Any]]]:
        if "GROUP BY bucket_key" in sql:
            return ["_is_empty", "bucket_key", "cnt"], [[0, "A", 1], [0, "B", 3]]
        if "'A'" in sql:
            return [], []  # 首块无数据且驱动未返回列头
        return ["id", "name"], [[1, "alice"], [2, "bob"], [3, "carol"]]

    cols, row_it = await stream_chunked_export_rows(
        prep,
        strategy=ks,
        execute_chunk_query=_exec_empty_first_then_trunc,
        max_rows=2,
        on_stats=captured_stats.append,
        on_chunk_complete=lambda idx, done, _spec: chunk_events.append((idx, done)),
    )
    assert cols == ["id", "name"]
    rows = [r async for r in row_it]
    assert len(rows) == 2
    assert getattr(row_it, "truncated", False) is True
    assert captured_stats and captured_stats[-1].truncated is True
    assert chunk_events == [(0, 1)]

    # 3. 多分块恰好在第 1 块末尾踩满 limit_cap=2 时，必须续探第 2 块并感知 truncated=True
    async def _exact_boundary_exec(sql: str, _c: Any) -> tuple[list[str], list[list[Any]]]:
        if "GROUP BY bucket_key" in sql:
            return ["_is_empty", "bucket_key", "cnt"], [[0, "A", 2], [0, "B", 2]]
        if "'A'" in sql:
            return ["id", "name"], [[1, "a1"], [2, "a2"]]
        return ["id", "name"], [[3, "b1"]]

    _, exact_it = await stream_chunked_export_rows(
        prep,
        strategy=KeyPrefixBucketChunkStrategy(
            "id", config=KeyPrefixChunkConfig(min_rows_to_chunk=1, target_rows_per_chunk=2, dialect="starrocks")
        ),
        execute_chunk_query=_exact_boundary_exec,
        max_rows=2,
    )
    exact_rows = [r async for r in exact_it]
    assert len(exact_rows) == 2
    assert getattr(exact_it, "truncated", False) is True


async def test_exporter_multisheet_auto_partitions_callables_profile_caliber_and_executor_hooks(
    tmp_path: Path,
) -> None:
    """验证自动分片摘要表、Callable 延迟节、_write_profile_sheet caliberNote、ExcelExportExecutor 全钩子。"""
    # 1. profile 模式下校验自动分片表 + 口径说明写入 + Callable 延迟构造
    prof_path = tmp_path / "prof_multi.xlsx"
    writer = StreamingDualSheetWorkbookWriter(
        prof_path,
        display_headers=["编号", "金额"],
        raw_headers=["id", "amt"],
        write_config=ExcelWriteConfig(sheet_max_rows=2),
        style_config=WorkbookStyleConfig(
            summary_style="profile",
            caliber_note_suffix=lambda s: f"动态分片数={s['sheetCount']}",
            extra_summary_sections=lambda s: (
                SummaryTableSection("延迟追加", ("键", "值"), (("总表数", s["sheetCount"]),)),
            ),
        ),
    )
    writer.write_rows([[1, 10], [2, 20], [3, 30]])
    summary = writer.close()
    assert summary["sheetCount"] == 2
    assert "自动拆分为 2 个明细工作表" in summary["caliberNote"]
    assert "动态分片数=2" in summary["caliberNote"]

    wb = load_workbook(prof_path, read_only=True)
    try:
        ws = wb["数据说明与覆盖摘要"]
        flat = [str(cell) for row in ws.iter_rows(values_only=True) for cell in row if cell is not None]
        assert "量级与口径说明" in flat
        assert any("动态分片数=2" in v for v in flat)
        assert "多工作表分片明细" in flat
        assert "延迟追加" in flat
    finally:
        wb.close()

    # 2. ExcelExportExecutor 全钩子（summary_style="rich" + 上游流截断透传）
    app = AgentRuntimeApp(llm=LlmRouter(LlmKitConfig()))
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))

    async def _chunked_fetcher(payload: dict[str, Any], _ctx: AgentContext) -> tuple[list[str], Any]:
        _ = payload
        prep = prepare_export_sql("SELECT id, dept FROM emp WHERE dt = '2026-01-01'", max_rows=100)

        async def _q(sql: str, _c: Any) -> tuple[list[str], list[list[Any]]]:
            if "GROUP BY bucket_key" in sql:
                return ["_is_empty", "bucket_key", "cnt"], [[0, "1", 5]]
            return ["id", "dept"], [[1, "研发"], [2, "产品"], [3, "测试"], [4, "财务"]]

        return await stream_chunked_export_rows(
            prep,
            strategy=KeyPrefixBucketChunkStrategy("id", config=KeyPrefixChunkConfig(min_rows_to_chunk=1)),
            execute_chunk_query=_q,
            max_rows=2,
        )

    cap = ExcelExportCapability(
        _chunked_fetcher,
        config=ExcelExportConfig(
            write=ExcelWriteConfig(
                max_rows=10,
                sheet_max_rows=1,
                spool_to_disk=False,
                limit_meta={"sourceLimit": 2},
                filename_builder=lambda t, _p, _c: f"{t}_自定义.xlsx",
                progress_interval_rows=1,
            ),
            formatting=ExcelFormattingConfig(
                summary_style="rich",
                header_resolver=lambda cols, _p, _c: (["员工号" if c == "id" else "部门" for c in cols], ["部门"]),
                row_transformer=lambda r: [r[0], f"{r[1]}*"],
                space_name=lambda _p, ctx: f"主题({ctx.username})",
                scope_name_sanitizer=lambda s: s.upper(),
            ),
        ),
    )
    cap.install(app)
    executor = app.get_executor("excel_export")
    assert isinstance(executor, ExcelExportExecutor)

    progress_msgs: list[tuple[str, int]] = []

    async def _prog(stage: str, pct: int, _msg: str) -> None:
        progress_msgs.append((stage, pct))

    ctx = app.create_context(user_id="u1", username="alice")
    res = await executor.run("task_1", {"title": "绩效"}, ctx, _prog)
    assert res.filename == "绩效_自定义.xlsx"
    # 执行器 max_rows=10，但上游 chunker 在 limit=2 截断 -> 必须保留 truncated=True
    assert res.summary_payload["truncated"] is True
    assert res.summary_payload["exportedRows"] == 2
    assert res.summary_payload["sheetCount"] == 2
    assert res.summary_payload["chunkStats"]["truncated"] is True
    assert "CALIBER" not in res.summary_payload  # camelCase 契约校验
    assert "caliberNote" in res.summary_payload
    assert "自动拆分为 2 个明细工作表" in res.summary_payload["caliberNote"]
    assert len(progress_msgs) >= 3  # 含逐行增量 progress
    await app.aclose()


def test_policies_p2_2_packed_json_blocking_and_pdf_build_render_payload() -> None:
    """验证 P2-2 单列多行打包 JSON 阻断初始兜底，及 PdfRenderClient 去反射与 build_render_payload。"""
    pol = DefaultExportSqlCapturePolicy(
        reject_packed_single_column=True,
        allow_initial_probe_fallback=True,
    )
    app = AgentRuntimeApp(llm=LlmRouter(LlmKitConfig()))
    ctx = app.create_context(user_id="u1", username="alice")
    call = ToolCallRequest(call_id="c1", name="run_sql", arguments={"sql": "SELECT payload FROM emp"})
    # 第 1 行普通字符串，第 2 行 JSON 数组（验证最多 3 行抽检 + len=1, row=2 仍被 metadata 阻断）
    res = ToolResult(ok=True, text="ok", data={"rows": [{"payload": "ok"}, {"payload": '[{"id": 1}]'}]})
    cand = pol.evaluate(call, res, ctx, None)
    assert cand is not None
    assert cand.granularity == "probe"
    assert cand.metadata.get("packedSingleColumn") is True
    assert pol.should_replace(None, cand) is False

    # 已反序列化为 dict/list 的单列同样应被打包判定拦截
    res_obj = ToolResult(ok=True, text="ok", data={"rows": [{"payload": {"k": 1}}, {"payload": {"k": 2}}]})
    cand_obj = pol.evaluate(call, res_obj, ctx, None)
    assert cand_obj is not None and cand_obj.metadata.get("packedSingleColumn") is True
    assert pol.should_replace(None, cand_obj) is False

    # 验证 pdf/client.py 已无 inspect.signature 反射，且 build_render_payload 优先级与深合并正确
    src = inspect.getsource(PdfRenderClient)
    assert "inspect.signature" not in src

    client = PdfRenderClient(
        "http://morphdoc.local",
        config=PdfClientConfig(
            http_client=httpx.AsyncClient(),
            default_theme="slate",
            locked_theme="locked-corp",
            default_margins={"top": "10mm", "left": "12mm"},
            default_export_config={"pageSize": "A4", "footer": True},
            strip_loopback_assets=False,
        ),
    )
    payload = client.build_render_payload(
        PdfRenderRequest(
            markdown="# 标题",
            theme="ignored-theme",
            margins={"top": "25mm"},
            export_config={"footer": False},
        )
    )
    assert payload["theme"] == "locked-corp"
    assert payload["margins"] == {"top": "25mm", "left": "12mm"}
    assert payload["exportConfig"] == {"pageSize": "A4", "footer": False}
