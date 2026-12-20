"""Excel 导出关键安全与分块逻辑的 Hypothesis 属性模糊测试。"""

from __future__ import annotations

import asyncio
import re
from datetime import date, timedelta
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from tidaltolabs.safe_sql import dialect_lex_flags

from tidaltolabs.agent_plugins.excel.cells import (
    _FORMULA_PREFIXES,
    _FORMULA_TRIGGERS,
    _LEADING_WS_FOR_FORMULA,
    normalize_excel_cell,
    sanitize_spreadsheet_cell,
)
from tidaltolabs.agent_plugins.excel.chunker import (
    DateRangeChunkStrategy,
    prepare_export_sql,
)
from tidaltolabs.agent_plugins.excel.date_bounds import (
    _lex_sql,
    _pack_weighted_buckets,
    _resolve_lex_dialect,
    _strip_trailing_semicolons,
)
from tidaltolabs.agent_plugins.excel.dialects import resolve_dialect_adapter

_ALL_DIALECTS = ("ansi", "postgres", "pg", "mysql", "starrocks", "sr", "doris", "sqlite", "duckdb")
_SAFE_IDENT_ST = st.from_regex(r"[a-z][a-z0-9_]{0,10}", fullmatch=True)
_LEADING_WS_ST = st.text(alphabet=_LEADING_WS_FOR_FORMULA, min_size=0, max_size=6)
_FORMULA_TRIGGER_ST = st.sampled_from(list(_FORMULA_TRIGGERS))
_DANGEROUS_PREFIX_ST = st.sampled_from(list(_FORMULA_PREFIXES))
_SQL_TEXT_FRAGMENT_ST = st.text(
    alphabet=st.characters(blacklist_categories=["Cs"], blacklist_characters=("\x00", ";", "'", "\\", "\n", "\r")),
    min_size=0,
    max_size=20,
)
_BETWEEN_RE = re.compile(r"dt BETWEEN '(\d{4}-\d{2}-\d{2})' AND '(\d{4}-\d{2}-\d{2})'")
_EQ_RE = re.compile(r"dt = '(\d{4}-\d{2}-\d{2})'")


# ---------------------------------------------------------------------------
# 1. Excel 公式注入中和属性
# ---------------------------------------------------------------------------


@settings(max_examples=120, deadline=None)
@given(
    prefix=st.one_of(
        _DANGEROUS_PREFIX_ST,
        st.tuples(_LEADING_WS_ST, _FORMULA_TRIGGER_ST).map(lambda pair: pair[0] + pair[1]),
    ),
    body=st.text(alphabet=st.characters(blacklist_categories=["Cs"]), min_size=0, max_size=40),
)
def test_formula_injection_always_neutralized(prefix: str, body: str) -> None:
    """任意危险触发前缀或前导空白隐藏触发符的 Unicode 文本必被前置单引号中和且保留原文。"""
    raw = prefix + body
    sanitized = sanitize_spreadsheet_cell(raw)
    assert isinstance(sanitized, str)
    assert sanitized.startswith("'")
    assert sanitized[1:] == raw
    assert not sanitized.startswith(_FORMULA_PREFIXES)
    assert not sanitized.lstrip(_LEADING_WS_FOR_FORMULA).startswith(_FORMULA_TRIGGERS)

    normalized = normalize_excel_cell(raw, escape_formulas=True)
    if isinstance(normalized, str) and normalized:
        assert not normalized.startswith(_FORMULA_PREFIXES), f"未中和危险前缀: {normalized!r}"
        assert not normalized.lstrip(_LEADING_WS_FOR_FORMULA).startswith(_FORMULA_TRIGGERS), (
            f"未中和前导空白隐藏触发符: {normalized!r}"
        )


@settings(max_examples=120, deadline=None)
@given(
    text=st.text(alphabet=st.characters(blacklist_categories=["Cs"]), min_size=0, max_size=40).filter(
        lambda s: (
            not s.startswith(_FORMULA_PREFIXES) and not s.lstrip(_LEADING_WS_FOR_FORMULA).startswith(_FORMULA_TRIGGERS)
        )
    )
)
def test_safe_unicode_text_is_lossless(text: str) -> None:
    """不含危险公式触发前缀的普通 Unicode 文本经中和后必须字节级无损。"""
    assert sanitize_spreadsheet_cell(text) == text


@settings(max_examples=60, deadline=None)
@given(value=st.one_of(st.none(), st.booleans(), st.integers(), st.floats(allow_nan=True, allow_infinity=True)))
def test_non_string_values_pass_through_sanitize(value: Any) -> None:
    """非字符串标量经过 `sanitize_spreadsheet_cell` 时应保持原值不变。"""
    res = sanitize_spreadsheet_cell(value)
    if isinstance(value, float) and value != value:
        assert isinstance(res, float) and res != res
    else:
        assert res == value


# ---------------------------------------------------------------------------
# 2. 方言解析一致性与顶层内嵌分号拦截属性
# ---------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(
    dialect=st.sampled_from(_ALL_DIALECTS),
    table1=_SAFE_IDENT_ST,
    table2=_SAFE_IDENT_ST,
    lit=_SQL_TEXT_FRAGMENT_ST,
    comment=_SQL_TEXT_FRAGMENT_ST,
    with_line_comment=st.booleans(),
    with_block_comment=st.booleans(),
    trailing_semis=st.integers(min_value=0, max_value=3),
)
def test_embedded_semicolon_always_rejected(
    dialect: str,
    table1: str,
    table2: str,
    lit: str,
    comment: str,
    with_line_comment: bool,
    with_block_comment: bool,
    trailing_semis: int,
) -> None:
    """任意含注释/字符串/方言的顶层多语句分号 SQL 必须被 `wrap_hard_limit` 与 `build_exists_probe_sql` 拦截。"""
    adapter = resolve_dialect_adapter(dialect)
    mid_parts: list[str] = []
    if with_block_comment:
        safe_blk = comment.replace("*/", "").replace("/*", "")
        mid_parts.append(f"/* {safe_blk} */")
    if with_line_comment:
        mid_parts.append(f"-- {comment}\n")
    mid = " ".join(mid_parts)
    sql = f"SELECT '{lit}' AS s FROM {table1} {mid}; SELECT * FROM {table2}" + (";" * trailing_semis)

    with pytest.raises(ValueError, match="内嵌分号"):
        adapter.wrap_hard_limit(sql, 100)
    with pytest.raises(ValueError, match="内嵌分号"):
        adapter.build_exists_probe_sql(sql)


@settings(max_examples=80, deadline=None)
@given(
    dialect_pair=st.sampled_from([("pg", "postgres"), ("sr", "starrocks")]),
    table=_SAFE_IDENT_ST,
    lit=_SQL_TEXT_FRAGMENT_ST,
    comment=_SQL_TEXT_FRAGMENT_ST,
    use_hash_comment=st.booleans(),
    use_backslash_quote=st.booleans(),
    semi_count=st.integers(min_value=0, max_value=3),
)
def test_dialect_alias_and_canonical_consistency(
    dialect_pair: tuple[str, str],
    table: str,
    lit: str,
    comment: str,
    use_hash_comment: bool,
    use_backslash_quote: bool,
    semi_count: int,
) -> None:
    """方言简称（`pg`/`sr`）与全称在 `dialect_lex_flags`、词法扫描与适配器解析上必须严格一致。"""
    short_name, full_name = dialect_pair
    assert dialect_lex_flags(short_name) == dialect_lex_flags(full_name)
    assert _resolve_lex_dialect(short_name, None)[1] == _resolve_lex_dialect(full_name, None)[1]
    assert resolve_dialect_adapter(short_name) is resolve_dialect_adapter(full_name)

    str_body = f"{lit}\\'{lit}" if use_backslash_quote else f"{lit}''{lit}"
    comment_prefix = "#" if use_hash_comment else "--"
    sql = f"SELECT '{str_body}' AS s FROM {table}" + (";" * semi_count) + f" {comment_prefix} {comment}"

    assert _lex_sql(sql, dialect=short_name) == _lex_sql(sql, dialect=full_name)
    assert _strip_trailing_semicolons(sql, dialect=short_name) == _strip_trailing_semicolons(sql, dialect=full_name)


@settings(max_examples=80, deadline=None)
@given(
    dialect=st.sampled_from(_ALL_DIALECTS),
    table=_SAFE_IDENT_ST,
    lit_left=_SQL_TEXT_FRAGMENT_ST,
    lit_right=_SQL_TEXT_FRAGMENT_ST,
    comment=_SQL_TEXT_FRAGMENT_ST,
)
def test_semicolon_inside_literal_or_comment_is_safe(
    dialect: str,
    table: str,
    lit_left: str,
    lit_right: str,
    comment: str,
) -> None:
    """位于单引号字面量或行注释内部的分号不得被误判为顶层多语句注入。"""
    adapter = resolve_dialect_adapter(dialect)
    sql = f"SELECT '{lit_left};{lit_right}' AS txt FROM {table}; -- {comment}; DROP TABLE x"
    wrapped = adapter.wrap_hard_limit(sql, 50)
    assert wrapped.startswith("SELECT * FROM (")
    assert wrapped.endswith(") AS _export_cap_q LIMIT 50")


# ---------------------------------------------------------------------------
# 3. 分块切分边界单调性与无重叠/无遗漏覆盖不变量
# ---------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(
    weights=st.lists(st.integers(min_value=0, max_value=500), min_size=0, max_size=40),
    target=st.integers(min_value=1, max_value=600),
)
def test_weighted_bucket_packing_invariants(weights: list[int], target: int) -> None:
    """`_pack_weighted_buckets` 必满足保序无遗漏、无重复、非空桶及多元素桶容量上限不变量。"""
    items = [(f"k{i}", f"k{i}", w) for i, w in enumerate(weights)]
    packed = _pack_weighted_buckets(items, target_rows_per_chunk=target)

    flattened = [elem for grp in packed for elem in grp]
    assert flattened == items
    for grp in packed:
        assert len(grp) >= 1
        if len(grp) > 1:
            assert sum(elem[2] for elem in grp) <= target


@settings(max_examples=80, deadline=None)
@given(
    day_offsets=st.lists(st.integers(min_value=0, max_value=45), min_size=1, max_size=25, unique=True),
    counts=st.lists(st.integers(min_value=1, max_value=500), min_size=25, max_size=25),
    null_count=st.integers(min_value=0, max_value=300),
    target_rows=st.integers(min_value=1, max_value=1200),
    max_chunks=st.integers(min_value=2, max_value=12),
    bucket=st.sampled_from(["day", "month"]),
)
def test_date_range_chunk_boundaries_monotonic_disjoint_and_complete(
    day_offsets: list[int],
    counts: list[int],
    null_count: int,
    target_rows: int,
    max_chunks: int,
    bucket: str,
) -> None:
    """`DateRangeChunkStrategy` 生成的分块须满足数量上限、严格单调无重叠、完整无遗漏覆盖与行数守恒。"""
    base_day = date(2025, 1, 1)
    sorted_offsets = sorted(day_offsets)
    input_day_counts: dict[date, int] = {
        base_day + timedelta(days=off): cnt for off, cnt in zip(sorted_offsets, counts, strict=False)
    }
    min_day = min(input_day_counts)
    max_day = max(input_day_counts)
    total_rows = null_count + sum(input_day_counts.values())

    probe_rows: list[tuple[str | None, int]] = [(d.isoformat(), c) for d, c in sorted(input_day_counts.items())]
    if null_count > 0:
        probe_rows.append((None, null_count))

    sql = f"SELECT id, dt FROM events WHERE dt BETWEEN '{min_day.isoformat()}' AND '{max_day.isoformat()}'"
    prepared = prepare_export_sql(sql, max_rows=100_000, dialect="postgres")
    strategy = DateRangeChunkStrategy(
        "dt",
        bucket="day" if bucket == "day" else "month",
        target_rows_per_chunk=target_rows,
        max_chunks=max_chunks,
        min_rows_to_chunk=1,
        dialect="postgres",
    )

    async def _fake_probe(_probe_sql: str) -> tuple[list[str], list[tuple[Any, ...]]]:
        return ["_chunk_dt", "_chunk_cnt"], probe_rows

    plan = asyncio.run(strategy.plan_chunks(prepared, probe_query=_fake_probe))
    assert not plan.probe_truncated
    assert 1 <= len(plan.chunks) <= max_chunks
    assert sum(c.estimated_rows or 0 for c in plan.chunks) == total_rows

    ranges: list[tuple[date, date]] = []
    null_chunks = 0
    for chunk in plan.chunks:
        pred = chunk.where_predicate
        if "IS NULL" in pred:
            null_chunks += 1
            assert chunk.estimated_rows == null_count
            continue
        m_between = _BETWEEN_RE.search(pred)
        if m_between is not None:
            s_d = date.fromisoformat(m_between.group(1))
            e_d = date.fromisoformat(m_between.group(2))
            assert s_d <= e_d
            ranges.append((s_d, e_d))
            continue
        m_eq = _EQ_RE.search(pred)
        assert m_eq is not None, f"无法解析分块谓词: {pred!r}"
        eq_d = date.fromisoformat(m_eq.group(1))
        ranges.append((eq_d, eq_d))

    # 验证 NULL 分块与非 NULL 日期区间严格单调递增、无重叠
    assert null_chunks == (1 if null_count > 0 else 0)
    for idx in range(1, len(ranges)):
        assert ranges[idx - 1][1] < ranges[idx][0], f"检测到重叠或非单调分块: {ranges[idx - 1]} vs {ranges[idx]}"

    # 验证每个输入数据日期都恰好落在唯一一个分块区间内（无遗漏、无重复）
    for d in input_day_counts:
        hits = sum(1 for s_d, e_d in ranges if s_d <= d <= e_d)
        assert hits == 1, f"日期 {d} 覆盖次数异常: {hits} (ranges={ranges})"
