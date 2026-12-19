"""7 SQL 方言适配器、Top-N 意图策略、AllowedTableSpec 与公式注入防护单元测试。"""

from __future__ import annotations

import pytest
from tidaltolabs.safe_sql import AllowedTableSpec

from tidaltolabs.agent_plugins.excel import (
    AnsiDialectAdapter,
    DorisDialectAdapter,
    DuckDbDialectAdapter,
    ExportIntentPolicy,
    MysqlDialectAdapter,
    PostgresDialectAdapter,
    SqliteDialectAdapter,
    StarRocksDialectAdapter,
    prepare_export_sql,
    resolve_dialect_adapter,
    sanitize_spreadsheet_cell,
    strip_or_preserve_export_limit,
    validate_export_sql_tables,
)


def test_all_seven_dialects_contract() -> None:
    """验证 7 种内置方言的反斜杠转义、CAST 类型、GROUP BY 位置序与 EXISTS/硬上限包裹。"""
    positional = [
        (AnsiDialectAdapter(), "ansi", "VARCHAR"),
        (PostgresDialectAdapter(), "postgres", "TEXT"),
        (SqliteDialectAdapter(), "sqlite", "TEXT"),
        (DuckDbDialectAdapter(), "duckdb", "VARCHAR"),
    ]
    named = [
        (MysqlDialectAdapter(), "mysql", "CHAR"),
        (StarRocksDialectAdapter(), "starrocks", "STRING"),
        (DorisDialectAdapter(), "doris", "STRING"),
    ]

    for adapter, expected_name, expected_cast in positional:
        assert adapter.name == expected_name
        assert adapter.escape_backslash is False
        assert adapter.quote_string(r"a\b'c") == r"'a\b''c'"
        assert adapter.cast_to_string("id") == f"CAST(id AS {expected_cast})"
        probe = adapter.build_prefix_probe_sql(
            empty_expr="id IS NULL",
            cast_expr=adapter.cast_to_string("id"),
            prefix_length=4,
            from_clause="orders",
            where_clause="",
            max_buckets=10,
        )
        assert "GROUP BY 2, 1 ORDER BY 1, 2 LIMIT 11" in probe
        assert adapter.build_exists_probe_sql("SELECT * FROM orders;") == (
            "SELECT 1 FROM (SELECT * FROM orders) AS _export_exists_q LIMIT 1"
        )
        assert adapter.wrap_hard_limit("SELECT * FROM orders;", 100) == (
            "SELECT * FROM (SELECT * FROM orders) AS _export_cap_q LIMIT 100"
        )

    for adapter, expected_name, expected_cast in named:
        assert adapter.name == expected_name
        assert adapter.escape_backslash is True
        assert adapter.quote_string(r"a\b'c") == r"'a\\b''c'"
        assert adapter.cast_to_string("id") == f"CAST(id AS {expected_cast})"
        probe = adapter.build_prefix_probe_sql(
            empty_expr="id IS NULL",
            cast_expr=adapter.cast_to_string("id"),
            prefix_length=4,
            from_clause="orders",
            where_clause="",
            max_buckets=10,
        )
        assert "GROUP BY bucket_key, _is_empty" in probe

    assert resolve_dialect_adapter("postgresql").name == "postgres"
    assert resolve_dialect_adapter("pg").name == "postgres"
    assert resolve_dialect_adapter("sr").name == "starrocks"
    assert resolve_dialect_adapter("sqlite3").name == "sqlite"
    assert resolve_dialect_adapter(None).name == "ansi"
    with pytest.raises(ValueError, match="不支持的 SQL 方言"):
        resolve_dialect_adapter("oracle_invalid")


def test_export_intent_policy_and_cte_union_hard_limit() -> None:
    """验证 ExportIntentPolicy 智能保留 Top-N / 剥离预览 LIMIT 与 CTE+UNION 硬上限包裹。"""
    top_sql = "SELECT dept, total FROM sales ORDER BY total DESC LIMIT 20;"
    kept = strip_or_preserve_export_limit(
        top_sql,
        user_goal="帮我导出排名前20名部门",
        policy=ExportIntentPolicy(dialect="sqlite"),
    )
    assert kept.limit_mode == "preserved_top_n" and kept.top_n_limit == 20

    stripped = strip_or_preserve_export_limit(
        "SELECT dept, total FROM sales LIMIT 50;",
        user_goal="导出全部部门明细",
        policy=ExportIntentPolicy(dialect="postgres"),
    )
    assert stripped.limit_mode == "full_export_capped"
    assert stripped.stripped_preview_limit == 50
    assert "LIMIT 50" not in stripped.sql and stripped.sql.endswith(";")

    cte_union = (
        "WITH a AS (SELECT id, name FROM t1) "
        "SELECT id, name FROM a UNION ALL SELECT id, name FROM t2"
    )
    prep = prepare_export_sql(cte_union, max_rows=500, dialect="sqlite")
    assert prep.plain_context.is_plain_select is False
    assert prep.hard_limit_wrapped is True
    assert prep.effective_limit == 500
    assert prep.sql.startswith("SELECT * FROM (") and prep.sql.endswith(") AS _export_cap_q LIMIT 500")


def test_allowed_table_spec_validation_and_formula_injection() -> None:
    """验证 safe_sql.AllowedTableSpec 白名单委托及 P0-13 换行/前导空白公式注入转义。"""
    from unittest.mock import patch

    from tidaltolabs.safe_sql import QueryStaticResult

    import tidaltolabs.agent_plugins.excel.intent as intent_mod

    tables = [AllowedTableSpec(schema=None, table="orders", columns=frozenset({"id", "amount"}))]
    fake_ok = QueryStaticResult(
        problems=[],
        issues=[],
        example_sql="SELECT id, amount FROM orders",
        explain_sql="EXPLAIN SELECT id, amount FROM orders",
        referenced_tables=[tables[0]],
    )
    with patch.object(intent_mod, "check_query_static", return_value=fake_ok) as spy:
        ok_res = validate_export_sql_tables("SELECT id, amount FROM orders", tables, dialect="sqlite")
        assert ok_res.problems == []
        assert spy.call_args.kwargs["dialect"] == "sqlite"
        assert spy.call_args.args[2] == tables

    # P0-13：补齐 \n 与前导空白/不换行空格后的 =/+/-/@ 公式注入转义
    assert sanitize_spreadsheet_cell("\n=SUM(A1)") == "'\n=SUM(A1)"
    assert sanitize_spreadsheet_cell("   =1+1") == "'   =1+1"
    assert sanitize_spreadsheet_cell("\u00a0+CMD()") == "'\u00a0+CMD()"
    assert sanitize_spreadsheet_cell("\x0b-100") == "'\x0b-100"
    assert sanitize_spreadsheet_cell("\x0c@evil") == "'\x0c@evil"
    assert sanitize_spreadsheet_cell("正常文本") == "正常文本"
