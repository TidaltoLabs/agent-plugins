"""真实 sqlite3（5,200 行）端到端 Excel 分块导出、SQL 拦截与零 COUNT(*) 验证。"""

from __future__ import annotations

import asyncio
import io
import sqlite3
import zipfile
from typing import Any

from openpyxl import load_workbook
from tidaltolabs.agent_core import AgentContext, AgentRuntimeApp
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter

from tidaltolabs.agent_plugins.excel import (
    DateRangeChunkStrategy,
    ExcelExportExecutor,
    ExcelWriteConfig,
    KeyPrefixBucketChunkStrategy,
    KeyPrefixChunkConfig,
    prepare_export_sql,
    stream_chunked_export_rows,
)


def _create_seeded_sqlite(row_count: int = 5200) -> sqlite3.Connection:
    """在内存中构造含 5,200 行多日期与多前缀订单数据的真实 SQLite 数据库。"""
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute("CREATE TABLE orders (order_code TEXT, biz_date TEXT, dept TEXT, amount INTEGER, note TEXT)")
    rows: list[tuple[str | None, str | None, str, int, str]] = []
    for i in range(row_count):
        if i % 500 == 0:
            code: str | None = None
        else:
            prefix = ["ORD1", "ORD2", "ORD3", "ORD4"][i % 4]
            code = f"{prefix}_{i:05d}"
        day = f"2026-01-{(i % 10) + 1:02d}"
        dept = ["研发", "销售", "运营", "财务"][i % 4]
        note = "=CMD|' /C calc'!A0" if i == 1 else f"note_{i}"
        rows.append((code, day, dept, 10000 - i, note))
    conn.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    return conn


async def test_sqlite_5200_rows_key_prefix_chunking_and_xlsx_validation() -> None:
    """真实 sqlite3 实跑 SqliteDialectAdapter 分块探测、LIMIT 1 存在性探针与流式 xlsx 体检。"""
    conn = _create_seeded_sqlite(5200)
    executed_sqls: list[str] = []

    def _run_sql(sql: str, _cred: Any) -> tuple[list[str], list[tuple[Any, ...]]]:
        executed_sqls.append(sql)
        cur = conn.execute(sql)
        cols = [d[0] for d in (cur.description or [])]
        return cols, cur.fetchall()

    prep = prepare_export_sql(
        "SELECT order_code, biz_date, dept, amount, note FROM orders",
        max_rows=50_000,
        dialect="sqlite",
    )
    ks = KeyPrefixBucketChunkStrategy(
        "order_code",
        config=KeyPrefixChunkConfig(
            prefix_length=4, dialect="sqlite", target_rows_per_chunk=1500, min_rows_to_chunk=100
        ),
    )
    cols, row_it = await stream_chunked_export_rows(
        prep,
        strategy=ks,
        execute_chunk_query=_run_sql,
        max_rows=50_000,
        dialect="sqlite",
    )
    assert cols == ["order_code", "biz_date", "dept", "amount", "note"]
    # Sqlite 必须使用 GROUP BY 2, 1 而非别名
    assert "GROUP BY 2, 1 ORDER BY 1, 2" in executed_sqls[0]
    assert all("COUNT(*)" not in s.upper() for s in executed_sqls)

    # 通过 ExcelExportExecutor 消费流并落内存 xlsx
    app = AgentRuntimeApp(llm=LlmRouter(LlmKitConfig()))
    ctx = app.create_context(user_id="u1", username="alice")

    async def _fetcher(_p: dict[str, Any], _c: AgentContext) -> tuple[list[str], Any]:
        return cols, row_it

    executor = ExcelExportExecutor(
        _fetcher,
        write=ExcelWriteConfig(max_rows=50_000, spool_to_disk=False, escape_formulas=True),
    )

    async def _noop_prog(_s: str, _pct: int, _m: str) -> None:
        return None

    artifact = await executor.run("t_sql", {"title": "SQLite全量导出", "sheet_name": "数据明细"}, ctx, _noop_prog)
    assert artifact.content is not None
    assert artifact.summary_payload["exportedRows"] == 5200
    assert artifact.summary_payload["truncated"] is False
    assert artifact.summary_payload["chunkStats"]["chunked"] is True

    # 解包校验真实 xlsx 文件（含公式注入转义检查）
    with zipfile.ZipFile(io.BytesIO(artifact.content), "r") as zf:
        names = set(zf.namelist())
        assert "xl/workbook.xml" in names
        assert "xl/worksheets/sheet1.xml" in names
    wb = load_workbook(io.BytesIO(artifact.content), read_only=True)
    ws = wb["数据明细"]
    notes = [row[4] for row in ws.iter_rows(min_row=2, values_only=True)]
    assert len(notes) == 5200
    assert any(n == "'=CMD|' /C calc'!A0" for n in notes)
    assert not any(isinstance(n, str) and n.startswith("=CMD") for n in notes)
    wb.close()

    # 满额后触发 LIMIT 1 存在性探针，零全表 COUNT(*)
    cap_sqls: list[str] = []

    def _run_cap(sql: str, _cred: Any) -> tuple[list[str], list[tuple[Any, ...]]]:
        cap_sqls.append(sql)
        cur = conn.execute(sql)
        cols_c = [d[0] for d in (cur.description or [])]
        return cols_c, cur.fetchall()

    _, capped_it = await stream_chunked_export_rows(
        prep,
        strategy=ks,
        execute_chunk_query=_run_cap,
        max_rows=1300,
        dialect="sqlite",
    )
    capped_rows = [r async for r in capped_it]
    assert len(capped_rows) == 1300
    assert getattr(capped_it, "truncated", False) is True
    assert all("COUNT(*)" not in s.upper() for s in cap_sqls)

    # 精确在分块边界踩满 limit_cap 时，必须发射 SELECT 1 FROM (...) AS _export_exists_q LIMIT 1
    first_chunk_rows = conn.execute(
        "SELECT COUNT(1) FROM orders WHERE SUBSTR(CAST(order_code AS TEXT), 1, 4) IN ('ORD1')"
    ).fetchone()[0]
    boundary_sqls: list[str] = []

    def _run_boundary(sql: str, _cred: Any) -> tuple[list[str], list[tuple[Any, ...]]]:
        boundary_sqls.append(sql)
        cur = conn.execute(sql)
        return [d[0] for d in (cur.description or [])], cur.fetchall()

    ks_one = KeyPrefixBucketChunkStrategy(
        "order_code",
        config=KeyPrefixChunkConfig(prefix_length=4, dialect="sqlite", target_rows_per_chunk=1, min_rows_to_chunk=100),
    )
    _, boundary_it = await stream_chunked_export_rows(
        prep,
        strategy=ks_one,
        execute_chunk_query=_run_boundary,
        max_rows=first_chunk_rows,
        dialect="sqlite",
    )
    b_rows = [r async for r in boundary_it]
    assert len(b_rows) == first_chunk_rows
    assert getattr(boundary_it, "truncated", False) is True
    assert any("SELECT 1 FROM (" in s and "LIMIT 1" in s for s in boundary_sqls)
    assert all("COUNT(*)" not in s.upper() for s in boundary_sqls)

    await app.aclose()
    conn.close()


async def test_sqlite_order_by_degrades_global_sort_and_cte_union_hard_limit() -> None:
    """验证 ORDER BY 查询显式降级单流保全局序，以及 CTE+UNION 硬 LIMIT 包裹实跑 SQLite。"""
    conn = _create_seeded_sqlite(5200)
    seen_sqls: list[str] = []

    def _run_sql(sql: str, _cred: Any) -> tuple[list[str], list[tuple[Any, ...]]]:
        seen_sqls.append(sql)
        cur = conn.execute(sql)
        return [d[0] for d in (cur.description or [])], cur.fetchall()

    ordered_prep = prepare_export_sql(
        "SELECT order_code, biz_date, amount FROM orders ORDER BY amount DESC",
        max_rows=200,
        dialect="sqlite",
    )
    ds = DateRangeChunkStrategy("biz_date", min_rows_to_chunk=10, dialect="sqlite")
    cols, row_it = await stream_chunked_export_rows(
        ordered_prep,
        strategy=ds,
        execute_chunk_query=_run_sql,
        max_rows=200,
        dialect="sqlite",
    )
    assert cols == ["order_code", "biz_date", "amount"]
    rows = [r async for r in row_it]
    assert len(rows) == 200
    assert getattr(row_it, "truncated", False) is True
    row_it_any: Any = row_it
    assert row_it_any.stats.chunked is False
    assert row_it_any.stats.fallback_reason == "ORDER_BY_REQUIRES_GLOBAL_SORT"
    # 单流采用 limit_cap + 1 (201) 探测截断状态，零 COUNT(*)
    assert any("LIMIT 201" in s for s in seen_sqls)
    assert all("COUNT(*)" not in s.upper() for s in seen_sqls)
    # 校验全局严格降序
    amounts = [int(r[2]) for r in rows]
    assert amounts == sorted(amounts, reverse=True)

    # CTE + UNION 硬 LIMIT 包裹实跑
    cte_union = (
        "WITH d1 AS (SELECT order_code, amount FROM orders WHERE dept = '研发'), "
        "d2 AS (SELECT order_code, amount FROM orders WHERE dept = '销售') "
        "SELECT * FROM d1 UNION ALL SELECT * FROM d2"
    )
    cu_prep = prepare_export_sql(cte_union, max_rows=50, dialect="sqlite")
    assert cu_prep.hard_limit_wrapped is True
    cu_sqls: list[str] = []

    def _run_cu(sql: str, _cred: Any) -> tuple[list[str], list[tuple[Any, ...]]]:
        cu_sqls.append(sql)
        cur = conn.execute(sql)
        return [d[0] for d in (cur.description or [])], cur.fetchall()

    _, cu_it = await stream_chunked_export_rows(
        cu_prep,
        strategy=ds,
        execute_chunk_query=_run_cu,
        max_rows=50,
        dialect="sqlite",
    )
    cu_rows = [r async for r in cu_it]
    assert len(cu_rows) == 50
    assert getattr(cu_it, "truncated", False) is True
    assert any("SELECT * FROM (" in s and "LIMIT 51" in s for s in cu_sqls)
    assert all("COUNT(*)" not in s.upper() for s in cu_sqls)

    conn.close()


async def test_lazy_first_row_peek_and_sync_iterable_to_thread() -> None:
    """验证首块无列头惰性窥探仅拉取 1 行（不缓冲全量）及同步 Iterable 在后台线程分批拉取。"""
    pulled_before_iter = 0

    def _huge_empty_header_gen() -> Any:
        nonlocal pulled_before_iter
        for i in range(100):
            pulled_before_iter += 1
            yield [i, f"row_{i}"]

    prep = prepare_export_sql("SELECT id, name FROM t", max_rows=10, dialect="sqlite")

    async def _exec(_sql: str, _cred: Any) -> tuple[list[str], Any]:
        return [], _huge_empty_header_gen()

    cols, row_it = await stream_chunked_export_rows(
        prep,
        strategy=None,
        execute_chunk_query=_exec,
        max_rows=10,
        dialect="sqlite",
    )
    assert cols == []
    # 关键断言：返回前仅窥探 1 行，未触发全量 buffered_first_rows 缓冲
    assert pulled_before_iter == 1
    out = [r async for r in row_it]
    assert len(out) == 10
    assert out[0] == [0, "row_0"]
    assert getattr(row_it, "truncated", False) is True

    # 同步 Iterable 在 asyncio.to_thread 分批拉取时事件循环保持可响应
    app = AgentRuntimeApp(llm=LlmRouter(LlmKitConfig()))
    ctx = app.create_context(user_id="u1", username="alice")
    sync_rows = ([i, f"v{i}"] for i in range(600))

    async def _fetcher(_p: dict[str, Any], _c: AgentContext) -> tuple[list[str], Any]:
        return ["id", "val"], sync_rows

    executor = ExcelExportExecutor(
        _fetcher,
        write=ExcelWriteConfig(max_rows=300, spool_to_disk=False, progress_interval_rows=100),
    )
    progress_calls: list[int] = []

    async def _rec_prog(_s: str, pct: int, _m: str) -> None:
        progress_calls.append(pct)

    art = await asyncio.wait_for(
        executor.run("t_sync", {"title": "同步流导出"}, ctx, _rec_prog),
        timeout=5.0,
    )
    assert art.summary_payload["exportedRows"] == 300
    assert art.summary_payload["truncated"] is True
    assert len(progress_calls) >= 3
    await app.aclose()
