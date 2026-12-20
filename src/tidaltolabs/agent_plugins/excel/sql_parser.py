"""SQL PlainSelect 结构分析与导出硬上限规范化（复用 `safe_sql.iter_sql_tokens`）。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from tidaltolabs.safe_sql import scan_top_level_order_and_limit

from tidaltolabs.agent_plugins.excel.date_bounds import (
    _DepthToken,
    _discover_date_bounds,
    _inject_where_predicate,
    _lex_sql,
    _pack_weighted_buckets,
    _parse_strict_date_only,
    _rewrite_where_spans,
    _safe_subquery_fragment,
    _strip_trailing_semicolons,
)
from tidaltolabs.agent_plugins.excel.dialects import SqlDialectAdapter, resolve_dialect_adapter
from tidaltolabs.agent_plugins.excel.intent import ExportIntentPolicy, strip_or_preserve_export_limit

PLAIN_SELECT_FORBIDDEN_KEYWORDS: frozenset[str] = frozenset(
    {
        "WITH",
        "UNION",
        "INTERSECT",
        "EXCEPT",
        "DISTINCT",
        "GROUP",
        "HAVING",
        "QUALIFY",
        "WINDOW",
        "LIMIT",
        "OFFSET",
        "FETCH",
        "FOR",
        "INTO",
        "VALUES",
    }
)

PreserveDynamicColumnFn = Callable[[str], str]


@dataclass(frozen=True)
class PlainSelectContext:
    """词法扫描解析后的顶层单句 SELECT 结构上下文（含原位重写所需分句切片）。"""

    is_plain_select: bool
    from_table: str = ""
    has_joins: bool = False
    has_where: bool = False
    has_order_by: bool = False
    outer_limit: int | None = None
    outer_offset: int | None = None
    sql_without_limit: str = ""
    reason: str = "OK"
    select_prefix: str = ""
    from_clause: str = ""
    where_body: str | None = None
    order_suffix: str = ""
    has_subquery_from: bool = False
    escape_backslash: bool = False


@dataclass(frozen=True)
class PreparedExportSql:
    """导出 SQL 规范化结果：剥离安全注释/外层尾分号并可选保留动态隐藏列或施加硬上限。"""

    sql: str
    raw_sql: str
    plain_context: PlainSelectContext
    effective_limit: int | None = None
    truncated_to_limit: bool = False
    limit_stripped: bool = False
    limit_mode: str = "full_export_capped"
    hard_limit_wrapped: bool = False
    # 记录已执行 preserve_dynamic_column 改写但尚未包裹外层 LIMIT 的基础 SQL（供单流探针复用）
    base_sql: str = ""


def _parse_outer_limit(depth0: list[_DepthToken]) -> tuple[int | None, int | None, int | None, int | None, str | None]:
    """从顶层 token 流解析尾部 `LIMIT` / `OFFSET` 子句。"""
    limit_token_idx: int | None = None
    offset_token_idx: int | None = None
    for i, t in enumerate(depth0):
        if t.kind == "word":
            up = t.text.upper()
            if up == "LIMIT":
                limit_token_idx = i
            elif up == "OFFSET":
                offset_token_idx = i

    if limit_token_idx is None:
        if offset_token_idx is not None:
            return None, None, None, None, "FORBIDDEN_KEYWORD_OFFSET"
        return None, None, None, None, None

    tail = depth0[limit_token_idx + 1 :]
    if len(tail) == 1 and tail[0].kind == "word" and tail[0].text.isdigit():
        return int(tail[0].text), None, depth0[limit_token_idx].start, limit_token_idx, None
    if (
        len(tail) == 3
        and tail[0].kind == "word"
        and tail[0].text.isdigit()
        and tail[1].kind == "symbol"
        and tail[1].text == ","
        and tail[2].kind == "word"
        and tail[2].text.isdigit()
    ):
        return int(tail[2].text), int(tail[0].text), depth0[limit_token_idx].start, limit_token_idx, None
    if (
        len(tail) == 3
        and tail[0].kind == "word"
        and tail[0].text.isdigit()
        and tail[1].kind == "word"
        and tail[1].text.upper() == "OFFSET"
        and tail[2].kind == "word"
        and tail[2].text.isdigit()
    ):
        return int(tail[0].text), int(tail[2].text), depth0[limit_token_idx].start, limit_token_idx, None
    return None, None, None, None, "COMPLEX_LIMIT_CLAUSE"


def analyze_plain_select(
    sql: str,
    *,
    escape_backslash: bool | None = None,
    dialect: str | SqlDialectAdapter | None = None,
    sql_profile: Any = None,
) -> PlainSelectContext:
    """复用 `safe_sql.iter_sql_tokens` 分析单句顶层 `SELECT` 结构并提取尾部外层 `LIMIT/OFFSET`。

    `escape_backslash` 未显式传入时按 `dialect > sql_profile` 取方言默认值；均未传入时按标准 ANSI（`False`）解析。
    """
    dialect_src = dialect if dialect is not None else sql_profile
    adapter = resolve_dialect_adapter(dialect_src) if dialect_src is not None else None
    dialect_name = adapter.safe_sql_dialect if adapter is not None else "ansi"
    eff_escape_bs = (
        bool(escape_backslash)
        if escape_backslash is not None
        else (adapter.escape_backslash if adapter is not None else False)
    )
    cleaned = _strip_trailing_semicolons(sql, escape_backslash=eff_escape_bs, dialect=dialect_name)
    if not cleaned:
        return PlainSelectContext(is_plain_select=False, reason="EMPTY_SQL")

    tokens, balanced = _lex_sql(cleaned, escape_backslash=eff_escape_bs, dialect=dialect_name)
    if not balanced:
        return PlainSelectContext(is_plain_select=False, reason="UNBALANCED_SQL")

    depth0 = [t for t in tokens if t.depth == 0 and t.kind != "comment"]
    if not depth0:
        return PlainSelectContext(is_plain_select=False, reason="EMPTY_SQL")
    if any(t.kind == "symbol" and t.text == ";" for t in depth0):
        return PlainSelectContext(is_plain_select=False, reason="MULTIPLE_STATEMENTS")
    if depth0[0].kind != "word" or depth0[0].text.upper() != "SELECT":
        return PlainSelectContext(is_plain_select=False, reason="NOT_PLAIN_SELECT")

    outer_limit, outer_offset, limit_cut_pos, limit_token_idx, limit_err = _parse_outer_limit(depth0)
    if limit_err is not None:
        return PlainSelectContext(is_plain_select=False, reason=limit_err)

    body_tokens = depth0[:limit_token_idx] if limit_token_idx is not None else depth0
    for t in body_tokens:
        if t.kind == "word":
            up = t.text.upper()
            if up in PLAIN_SELECT_FORBIDDEN_KEYWORDS:
                return PlainSelectContext(is_plain_select=False, reason=f"FORBIDDEN_KEYWORD_{up}")

    from_pos: int | None = None
    where_tok: _DepthToken | None = None
    order_tok: _DepthToken | None = None
    has_joins = False
    has_where = False
    has_order_by = False
    from_table = ""
    for i, t in enumerate(body_tokens):
        if t.kind != "word":
            continue
        up = t.text.upper()
        if up == "FROM" and from_pos is None:
            from_pos = i
            if i + 1 < len(body_tokens):
                nxt = body_tokens[i + 1]
                if nxt.kind == "symbol" and nxt.text == "(":
                    return PlainSelectContext(
                        is_plain_select=False,
                        has_subquery_from=True,
                        reason="SUBQUERY_IN_FROM",
                    )
                if nxt.kind in {"word", "string"}:
                    from_table = nxt.text.strip('`"[]')
        elif up == "JOIN" and from_pos is not None:
            has_joins = True
        elif up == "WHERE" and from_pos is not None and where_tok is None:
            has_where = True
            where_tok = t
        elif (
            up == "ORDER"
            and i + 1 < len(body_tokens)
            and body_tokens[i + 1].text.upper() == "BY"
            and order_tok is None
        ):
            has_order_by = True
            order_tok = t
        elif up == "OVER" and from_pos is None:
            return PlainSelectContext(is_plain_select=False, reason="FORBIDDEN_KEYWORD_OVER")

    if from_pos is None or not from_table:
        return PlainSelectContext(is_plain_select=False, reason="NO_SIMPLE_FROM")

    if not has_joins:
        stop_pos = len(body_tokens)
        for j in range(from_pos + 1, len(body_tokens)):
            if body_tokens[j].kind == "word" and body_tokens[j].text.upper() in {"WHERE", "ORDER"}:
                stop_pos = j
                break
        if any(body_tokens[j].kind == "symbol" and body_tokens[j].text == "," for j in range(from_pos + 1, stop_pos)):
            has_joins = True

    sql_wo_limit = cleaned[:limit_cut_pos].rstrip() if limit_cut_pos is not None else cleaned
    from_tok = body_tokens[from_pos]
    from_end = (
        where_tok.start
        if where_tok is not None
        else (order_tok.start if order_tok is not None else len(sql_wo_limit))
    )
    select_prefix = sql_wo_limit[:from_end].rstrip()
    from_clause = sql_wo_limit[from_tok.end : from_end].strip()
    where_end = order_tok.start if order_tok is not None else len(sql_wo_limit)
    where_body = sql_wo_limit[where_tok.end : where_end].strip() if where_tok is not None else None
    order_suffix = sql_wo_limit[order_tok.start :].strip() if order_tok is not None else ""
    return PlainSelectContext(
        is_plain_select=True,
        from_table=from_table,
        has_joins=has_joins,
        has_where=has_where,
        has_order_by=has_order_by,
        outer_limit=outer_limit,
        outer_offset=outer_offset,
        sql_without_limit=sql_wo_limit,
        reason="OK",
        select_prefix=select_prefix,
        from_clause=from_clause,
        where_body=where_body,
        order_suffix=order_suffix,
        has_subquery_from=False,
        escape_backslash=eff_escape_bs,
    )


def prepare_export_sql(
    sql: str,
    *,
    max_rows: int = 1_000_000,
    strip_sample_limit: bool = False,
    sample_limit_threshold: int = 1000,
    preserve_dynamic_column: PreserveDynamicColumnFn | None = None,
    user_goal: str = "",
    preserve_top_n: bool = False,
    dialect: str | SqlDialectAdapter | None = None,
    sql_profile: Any = None,
    intent_policy: ExportIntentPolicy | None = None,
) -> PreparedExportSql:
    """准备全量导出 SQL：智能保留 Top-N、剥离探查小 LIMIT，对非 PlainSelect 自动补硬上限包裹。"""
    if dialect is not None:
        eff_dialect: Any = dialect
    elif sql_profile is not None:
        eff_dialect = sql_profile
    elif intent_policy is not None:
        eff_dialect = intent_policy.dialect if intent_policy.dialect is not None else intent_policy.sql_profile
    else:
        eff_dialect = None
    adapter = resolve_dialect_adapter(eff_dialect)
    cleaned = _strip_trailing_semicolons(
        sql,
        escape_backslash=adapter.escape_backslash,
        dialect=adapter.safe_sql_dialect,
    )
    eff_sql = cleaned
    if preserve_dynamic_column is not None and eff_sql:
        eff_sql = str(preserve_dynamic_column(eff_sql) or eff_sql)

    ctx = analyze_plain_select(eff_sql, escape_backslash=adapter.escape_backslash, dialect=adapter)
    hard_limit = max(1, int(max_rows))

    if preserve_top_n or not ctx.is_plain_select:
        scan = scan_top_level_order_and_limit(eff_sql, dialect=adapter.safe_sql_dialect)
        if preserve_top_n:
            lim_res = strip_or_preserve_export_limit(
                eff_sql,
                user_goal=user_goal,
                policy=intent_policy,
                dialect=adapter,
            )
            if (
                lim_res.limit_mode == "preserved_top_n"
                and lim_res.top_n_limit is not None
                and lim_res.top_n_limit <= hard_limit
            ):
                preserved_sql = _strip_trailing_semicolons(
                    lim_res.sql,
                    escape_backslash=adapter.escape_backslash,
                    dialect=adapter.safe_sql_dialect,
                )
                return PreparedExportSql(
                    sql=preserved_sql,
                    raw_sql=sql,
                    plain_context=ctx,
                    effective_limit=lim_res.top_n_limit,
                    truncated_to_limit=False,
                    limit_stripped=False,
                    limit_mode="preserved_top_n",
                )

        if not ctx.is_plain_select:
            if (
                strip_sample_limit
                and scan.limit_start is not None
                and scan.offset in (None, 0)
                and scan.limit_count is not None
                and scan.limit_count <= sample_limit_threshold
            ):
                lim_res = strip_or_preserve_export_limit(eff_sql, user_goal="", dialect=adapter)
                base_sql = _strip_trailing_semicolons(
                    lim_res.sql,
                    escape_backslash=adapter.escape_backslash,
                    dialect=adapter.safe_sql_dialect,
                )
                return PreparedExportSql(
                    sql=f"{base_sql} {adapter.limit_clause(hard_limit)}",
                    raw_sql=sql,
                    plain_context=ctx,
                    effective_limit=hard_limit,
                    truncated_to_limit=False,
                    limit_stripped=True,
                )
            if scan.limit_start is not None and scan.limit_count is not None and scan.limit_count > hard_limit:
                lim_res = strip_or_preserve_export_limit(eff_sql, user_goal="", dialect=adapter)
                base_sql = _strip_trailing_semicolons(
                    lim_res.sql,
                    escape_backslash=adapter.escape_backslash,
                    dialect=adapter.safe_sql_dialect,
                )
                return PreparedExportSql(
                    sql=f"{base_sql} {adapter.limit_clause(hard_limit, scan.offset)}",
                    raw_sql=sql,
                    plain_context=ctx,
                    effective_limit=hard_limit,
                    truncated_to_limit=True,
                    limit_stripped=False,
                )
            # P0-13：非 PlainSelect 且无外层 LIMIT 时，使用方言派生表包裹硬 LIMIT 防全表无界拉取
            if scan.limit_start is None and eff_sql:
                wrapped_sql = adapter.wrap_hard_limit(eff_sql, hard_limit)
                return PreparedExportSql(
                    sql=wrapped_sql,
                    raw_sql=sql,
                    plain_context=ctx,
                    effective_limit=hard_limit,
                    truncated_to_limit=False,
                    limit_stripped=False,
                    hard_limit_wrapped=True,
                    base_sql=eff_sql,
                )
            return PreparedExportSql(
                sql=eff_sql,
                raw_sql=sql,
                plain_context=ctx,
                effective_limit=scan.limit_count if scan.limit_start is not None else None,
                truncated_to_limit=False,
                limit_stripped=False,
            )

    final_sql = eff_sql
    eff_limit = ctx.outer_limit
    truncated = False
    stripped = False

    if (
        strip_sample_limit
        and ctx.outer_limit is not None
        and ctx.outer_offset in (None, 0)
        and ctx.outer_limit <= sample_limit_threshold
    ):
        final_sql = f"{ctx.sql_without_limit} {adapter.limit_clause(hard_limit)}"
        eff_limit = hard_limit
        stripped = True
        ctx = replace(ctx, outer_limit=None, outer_offset=None)
    elif ctx.outer_limit is None:
        final_sql = f"{ctx.sql_without_limit} {adapter.limit_clause(hard_limit)}"
        eff_limit = hard_limit
    elif ctx.outer_limit > hard_limit:
        final_sql = f"{ctx.sql_without_limit} {adapter.limit_clause(hard_limit, ctx.outer_offset or 0)}"
        eff_limit = hard_limit
        truncated = True

    return PreparedExportSql(
        sql=final_sql,
        raw_sql=sql,
        plain_context=ctx,
        effective_limit=eff_limit,
        truncated_to_limit=truncated,
        limit_stripped=stripped,
        base_sql=ctx.sql_without_limit or eff_sql,
    )


__all__ = [
    "PLAIN_SELECT_FORBIDDEN_KEYWORDS",
    "PlainSelectContext",
    "PreparedExportSql",
    "PreserveDynamicColumnFn",
    "_discover_date_bounds",
    "_inject_where_predicate",
    "_pack_weighted_buckets",
    "_parse_strict_date_only",
    "_rewrite_where_spans",
    "_safe_subquery_fragment",
    "analyze_plain_select",
    "prepare_export_sql",
]
