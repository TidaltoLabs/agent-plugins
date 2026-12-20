"""Excel 导出 SQL 粒度分类与用户意图识别纯函数工具。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Literal

from tidaltolabs.safe_sql import iter_sql_tokens

from tidaltolabs.agent_plugins.excel.dialects import _skip_leading_ctes, resolve_dialect_adapter

ExportGranularity = Literal["probe", "aggregate", "detail", "unknown"]

DEFAULT_SQL_TOOL_NAMES: frozenset[str] = frozenset(
    {"run_sql", "execute_sql", "query_sql", "sql_query"}
)
DEFAULT_DETAIL_INTENT_KEYWORDS: tuple[str, ...] = (
    "明细",
    "清单",
    "逐条",
    "逐人",
    "每人",
    "人员名单",
    "名单",
    "原始记录",
    "详细记录",
    "下钻",
    "明细表",
    "detail",
    "raw records",
)
DEFAULT_AGGREGATE_INTENT_KEYWORDS: tuple[str, ...] = (
    "汇总",
    "统计",
    "聚合",
    "按部门统计",
    "按组织统计",
    "按月统计",
    "占比",
    "分布",
    "排行",
    "趋势",
    "summary",
    "aggregate",
)
DEFAULT_DETAIL_TABLE_HINTS: tuple[str, ...] = (
    "dwd_",
    "ods_",
    "_detail",
    "_item",
    "_record",
    "_log",
    "_inc",
)
DEFAULT_AGGREGATE_TABLE_HINTS: tuple[str, ...] = (
    "ads_",
    "dws_",
    "_agg",
    "_stat",
    "_summary",
    "_rollup",
)

_AGG_FUNC_RE = re.compile(
    r"\b(?:count|sum|avg|min|max|approx_count_distinct|group_concat|"
    r"string_agg|array_agg|bitmap_union_count|hll_union_agg|percentile_approx)\s*\(",
    re.IGNORECASE,
)
_OVER_OPEN_RE = re.compile(r"\s*over\s*\(", re.IGNORECASE)
_WITH_PREFIX_RE = re.compile(r"^\s*with(?:\s+recursive)?\b", re.IGNORECASE)
_SELECT_WORD_RE = re.compile(r"\bselect\b", re.IGNORECASE)
_FROM_WORD_RE = re.compile(r"\bfrom\b", re.IGNORECASE)
_DISTINCT_HEAD_RE = re.compile(r"^\s*distinct\b", re.IGNORECASE)
_GROUP_BY_RE = re.compile(r"\bgroup\s+by\b", re.IGNORECASE)
_HAVING_RE = re.compile(r"\bhaving\b", re.IGNORECASE)
_ORDER_BY_RE = re.compile(r"\border\s+by\b", re.IGNORECASE)
_LIMIT_RE = re.compile(r"\blimit\s+(\d+)(?:\s*,\s*(\d+))?\b", re.IGNORECASE)
_META_PROBE_RE = re.compile(r"^\s*(?:show|describe|desc|explain)\b", re.IGNORECASE)
_TABLE_REF_RE = re.compile(r"\b(?:from|join)\s+([`\"'\w\.]+)", re.IGNORECASE)


def _resolve_effective_dialect(dialect: str | None, sql_profile: Any) -> str | None:
    """按显式 `dialect` 优先、`sql_profile` 其次的顺序解析标准方言名（零 `agent_runtime` 硬依赖）。"""
    if dialect is not None and str(dialect).strip():
        return resolve_dialect_adapter(dialect).safe_sql_dialect
    if sql_profile is not None:
        return resolve_dialect_adapter(sql_profile).safe_sql_dialect
    return None


def _strip_sql_comments_and_literals(
    sql: str,
    *,
    dialect: str | None = None,
    sql_profile: Any = None,
) -> str:
    """复用 `safe_sql.iter_sql_tokens` 单趟词法脱敏字符串字面量并剥离单行/块注释。

    未显式指定 `dialect` 与 `sql_profile` 时按宽松启发式开启 `backslash_escape=True`，
    避免 MySQL / StarRocks / Doris 等方言中的 `\\'` 转义引号截断后误识别关键字。
    """
    raw = str(sql or "")
    if not raw:
        return ""
    resolved = _resolve_effective_dialect(dialect, sql_profile)
    eff_dialect = resolved or "ansi"
    bs_override: bool | None = True if resolved is None else None
    parts: list[str] = []
    for tok in iter_sql_tokens(raw, dialect=eff_dialect, backslash_escape=bs_override):
        if tok.kind in {"string", "dollar_string"}:
            parts.append("''")
        elif tok.kind in {"line_comment", "block_comment"}:
            parts.append(" ")
        else:
            parts.append(tok.text)
    return "".join(parts).strip()


def _find_matching_paren(text: str, open_idx: int) -> int:
    """从指定左括号位置扫描并返回配对右括号索引；未闭合时返回 -1。"""
    depth = 0
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _extract_main_query(
    cleaned_sql: str,
    *,
    dialect: str | None = None,
    sql_profile: Any = None,
) -> str:
    """跳过前导 `WITH ... AS (...)` CTE 定义体，定位最外层主查询语句（复用 `dialects._skip_leading_ctes`）。"""
    if _WITH_PREFIX_RE.match(cleaned_sql) is None:
        return cleaned_sql
    resolved = _resolve_effective_dialect(dialect, sql_profile)
    eff_dialect = resolved or "ansi"
    sig_tokens = [
        tok
        for tok in iter_sql_tokens(cleaned_sql, dialect=eff_dialect)
        if tok.kind not in {"whitespace", "line_comment", "block_comment"}
    ]
    main_idx = _skip_leading_ctes(sig_tokens, 0)
    if main_idx == 0 or main_idx >= len(sig_tokens):
        return cleaned_sql
    return cleaned_sql[sig_tokens[main_idx].start :].strip()


def _mask_nested_parens(sql: str) -> str:
    """保留等长偏移，将括号深度 >= 1 的子查询与函数参数内容替换为空格以精准扫描顶层子句。"""
    out: list[str] = []
    depth = 0
    for ch in sql:
        if ch == "(":
            depth += 1
            out.append(" ")
        elif ch == ")":
            depth = max(0, depth - 1)
            out.append(" ")
        else:
            out.append(ch if depth == 0 else " ")
    return "".join(out)


def _strip_window_aggregates_and_subqueries(select_head: str) -> str:
    """剥离投影列中的窗口聚合（支持嵌套括号参数）与标量子查询，避免误判为普通聚合查询。"""
    parts: list[str] = []
    pos = 0
    while pos < len(select_head):
        m = _AGG_FUNC_RE.search(select_head, pos)
        if m is None:
            parts.append(select_head[pos:])
            break
        open_idx = m.end() - 1
        close_idx = _find_matching_paren(select_head, open_idx)
        if close_idx < 0:
            parts.append(select_head[pos:])
            break
        over_m = _OVER_OPEN_RE.match(select_head, close_idx + 1)
        if over_m is not None:
            over_close = _find_matching_paren(select_head, over_m.end() - 1)
            if over_close >= 0:
                parts.append(select_head[pos : m.start()])
                parts.append(" __win_expr__ ")
                pos = over_close + 1
                continue
        parts.append(select_head[pos : m.end()])
        pos = m.end()

    no_window = "".join(parts)
    out: list[str] = []
    i = 0
    n = len(no_window)
    while i < n:
        if no_window[i] == "(":
            close_idx = _find_matching_paren(no_window, i)
            if close_idx >= 0 and _SELECT_WORD_RE.search(no_window[i + 1 : close_idx]):
                out.append(" __subq__ ")
                i = close_idx + 1
                continue
        out.append(no_window[i])
        i += 1
    return "".join(out)


def _extract_limit_value(depth0_sql: str) -> int | None:
    """提取顶层 SQL 尾部 LIMIT 条数（兼容 `LIMIT n` 与 `LIMIT offset, n`）。"""
    matches = list(_LIMIT_RE.finditer(depth0_sql))
    if not matches:
        return None
    last = matches[-1]
    if last.group(2) is not None:
        return int(last.group(2))
    return int(last.group(1))


def _extract_table_names(cleaned_sql: str) -> tuple[str, ...]:
    """提取 FROM / JOIN 后的表名小写列表，用于辅助区分明细表与汇总表。"""
    names: list[str] = []
    for match in _TABLE_REF_RE.finditer(cleaned_sql):
        raw = match.group(1).strip("`\"'").lower()
        if raw:
            names.append(raw)
    return tuple(names)


def classify_sql_granularity(
    sql: str,
    *,
    row_count: int | None = None,
    columns: Sequence[str] = (),
    dialect: str | None = None,
    sql_profile: Any = None,
) -> ExportGranularity:
    """基于括号深度与 CTE 作用域感知的语法分析判定 SQL 粒度（probe / aggregate / detail / unknown）。

    支持通过 `dialect` 或 `sql_profile`（`SafeSqlProfile` / `SqlDialectAdapter`）解析目标方言词法规则，
    显式 `dialect` 优先级高于 `sql_profile`。
    """
    _ = columns
    resolved_dialect = _resolve_effective_dialect(dialect, sql_profile)
    cleaned = _strip_sql_comments_and_literals(sql, dialect=resolved_dialect)
    if not cleaned:
        return "unknown"

    if _META_PROBE_RE.match(cleaned):
        return "probe"

    main_sql = _extract_main_query(cleaned, dialect=resolved_dialect)
    depth0_sql = _mask_nested_parens(main_sql)

    sel_match = _SELECT_WORD_RE.search(depth0_sql)
    if sel_match is None:
        return "unknown"

    from_match = _FROM_WORD_RE.search(depth0_sql, sel_match.end())
    has_from = from_match is not None
    raw_select_head = main_sql[sel_match.end() : from_match.start()] if from_match else main_sql[sel_match.end() :]
    clean_select_head = _strip_window_aggregates_and_subqueries(raw_select_head)

    has_top_agg = bool(_AGG_FUNC_RE.search(clean_select_head))
    has_group_by = bool(_GROUP_BY_RE.search(depth0_sql) or _HAVING_RE.search(depth0_sql))
    has_order_by = bool(_ORDER_BY_RE.search(depth0_sql))
    is_distinct = bool(_DISTINCT_HEAD_RE.match(depth0_sql[sel_match.end() :]))
    limit_val = _extract_limit_value(depth0_sql)

    if has_top_agg and not has_group_by:
        if row_count is None or row_count <= 1:
            return "probe"
        return "aggregate"

    if limit_val is not None:
        if limit_val == 0:
            return "probe"
        if limit_val <= 5 and not has_group_by and not has_order_by:
            return "probe"
        if is_distinct and limit_val <= 20 and not has_order_by:
            return "probe"

    if has_group_by or has_top_agg:
        return "aggregate"

    if has_from:
        return "detail"

    return "unknown"


def detect_detail_intent(
    text: str,
    *,
    detail_keywords: Sequence[str] = DEFAULT_DETAIL_INTENT_KEYWORDS,
) -> bool:
    """检测用户表达是否包含明确的明细/清单/逐条/下钻导出意图。"""
    low = str(text or "").strip().lower()
    if not low:
        return False
    return any(str(kw).lower() in low for kw in detail_keywords if str(kw).strip())


def detect_aggregate_intent(
    text: str,
    *,
    aggregate_keywords: Sequence[str] = DEFAULT_AGGREGATE_INTENT_KEYWORDS,
) -> bool:
    """检测用户表达是否偏向聚合汇总/统计报表口径。"""
    low = str(text or "").strip().lower()
    if not low:
        return False
    return any(str(kw).lower() in low for kw in aggregate_keywords if str(kw).strip())


__all__ = [
    "DEFAULT_AGGREGATE_INTENT_KEYWORDS",
    "DEFAULT_AGGREGATE_TABLE_HINTS",
    "DEFAULT_DETAIL_INTENT_KEYWORDS",
    "DEFAULT_DETAIL_TABLE_HINTS",
    "DEFAULT_SQL_TOOL_NAMES",
    "ExportGranularity",
    "classify_sql_granularity",
    "detect_aggregate_intent",
    "detect_detail_intent",
]
