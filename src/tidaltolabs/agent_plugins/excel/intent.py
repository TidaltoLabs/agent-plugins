"""Excel 导出 Top-N 意图裁决、LIMIT 智能剥离与 `safe_sql.AllowedTableSpec` 对接。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from tidaltolabs.safe_sql import (
    AllowedTableSpec,
    QueryStaticResult,
    check_query_static,
    scan_top_level_order_and_limit,
    strip_top_level_limit,
    strip_trailing_sql_comments,
)

from tidaltolabs.agent_plugins.excel.dialects import SqlDialectAdapter, resolve_dialect_adapter

DEFAULT_TOP_N_INTENT_RE = re.compile(
    r"(前\s*\d+|top\s*\d+|排名|排行|榜首|最多|最高|最大|最少|最低|最小|前几|最前|最后)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class ExportLimitResult:
    """导出 SQL 顶层 `LIMIT` 意图裁决与改写结果。"""

    sql: str
    limit_mode: str
    top_n_limit: int | None = None
    stripped_preview_limit: int | None = None


@dataclass(frozen=True)
class ExportIntentPolicy:
    """Top-N 导出意图策略配置对象（支持透传 `sql_profile` / `dialect`）。"""

    top_n_intent_pattern: re.Pattern[str] = DEFAULT_TOP_N_INTENT_RE
    default_top_cap: int = 100
    explicit_top_cap: int = 500
    dialect: str | SqlDialectAdapter | None = None
    sql_profile: Any = None


def _pick_dialect_source(
    dialect: str | SqlDialectAdapter | None,
    sql_profile: Any,
    policy: ExportIntentPolicy | None = None,
) -> Any:
    """按显式 `dialect > sql_profile > policy.dialect > policy.sql_profile > ansi` 解析方言源。"""
    if dialect is not None:
        return dialect
    if sql_profile is not None:
        return sql_profile
    if policy is not None:
        if policy.dialect is not None:
            return policy.dialect
        if policy.sql_profile is not None:
            return policy.sql_profile
    return None


def strip_or_preserve_export_limit(
    sql: str,
    *,
    user_goal: str = "",
    query_code: str | None = None,
    policy: ExportIntentPolicy | None = None,
    top_n_intent_pattern: re.Pattern[str] | None = None,
    default_top_cap: int | None = None,
    explicit_top_cap: int | None = None,
    dialect: str | SqlDialectAdapter | None = None,
    sql_profile: Any = None,
) -> ExportLimitResult:
    """结合用户意图与顶层 `ORDER BY` 语义，智能决定保留 Top-N 还是剥离抽样预览 `LIMIT`。

    底层严格组合 `safe_sql.scan_top_level_order_and_limit` 与 `safe_sql.strip_top_level_limit`。
    """
    raw_sql = (sql or "").strip()
    if not raw_sql:
        return ExportLimitResult(sql=raw_sql, limit_mode="full_export_capped")

    eff_policy = policy or ExportIntentPolicy()
    adapter = resolve_dialect_adapter(_pick_dialect_source(dialect, sql_profile, eff_policy))
    eff_re = top_n_intent_pattern or eff_policy.top_n_intent_pattern
    eff_default_cap = eff_policy.default_top_cap if default_top_cap is None else int(default_top_cap)
    eff_explicit_cap = eff_policy.explicit_top_cap if explicit_top_cap is None else int(explicit_top_cap)

    scan = scan_top_level_order_and_limit(raw_sql, dialect=adapter.safe_sql_dialect)
    if scan.limit_start is None:
        return ExportLimitResult(sql=raw_sql, limit_mode="full_export_capped")

    intent_text = f"{user_goal or ''} {query_code or ''}"
    intent_matches = list(eff_re.finditer(intent_text))
    explicit_nums = [int(num) for m in intent_matches for num in re.findall(r"\d+", m.group(0))]
    max_top_cap = (
        eff_explicit_cap
        if (explicit_nums and scan.limit_count is not None and scan.limit_count in explicit_nums)
        else eff_default_cap
    )
    is_top_n = bool(
        scan.has_order_by
        and scan.offset == 0
        and scan.limit_count is not None
        and 1 <= scan.limit_count <= max_top_cap
        and bool(intent_matches)
    )
    if is_top_n:
        return ExportLimitResult(
            sql=raw_sql,
            limit_mode="preserved_top_n",
            top_n_limit=scan.limit_count,
        )

    stripped = strip_top_level_limit(
        raw_sql,
        dialect=adapter.safe_sql_dialect,
        preserve_semicolon=True,
        scan=scan,
    )
    if scan.trailing_semicolon:
        body = strip_trailing_sql_comments(stripped.rstrip()[:-1].rstrip(), dialect=adapter.safe_sql_dialect).rstrip()
        stripped = f"{body};"
    return ExportLimitResult(
        sql=stripped,
        limit_mode="full_export_capped",
        stripped_preview_limit=scan.limit_count,
    )


def validate_export_sql_tables(
    sql: str,
    allowed_tables: Sequence[AllowedTableSpec],
    *,
    dialect: str | SqlDialectAdapter | None = None,
    sql_profile: Any = None,
    require_schema: bool = False,
) -> QueryStaticResult:
    """对接 `safe_sql.AllowedTableSpec` 对待导出 SQL 执行只读表/列静态白名单校验。"""
    adapter = resolve_dialect_adapter(dialect if dialect is not None else sql_profile)
    return check_query_static(
        sql,
        {"type": "object", "properties": {}},
        allowed_tables,
        dialect=adapter.safe_sql_dialect,
        require_schema=require_schema,
    )


__all__ = [
    "AllowedTableSpec",
    "DEFAULT_TOP_N_INTENT_RE",
    "ExportIntentPolicy",
    "ExportLimitResult",
    "strip_or_preserve_export_limit",
    "validate_export_sql_tables",
]
