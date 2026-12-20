"""自适应全量导出分块探测策略（日期范围、方言感知键前缀分桶与多策略优先级链）。"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Literal, Protocol

from tidaltolabs.agent_plugins.excel.dialects import SqlDialectAdapter, resolve_dialect_adapter
from tidaltolabs.agent_plugins.excel.sql_parser import (
    PreparedExportSql,
    _discover_date_bounds,
    _inject_where_predicate,
    _pack_weighted_buckets,
    _parse_strict_date_only,
    _rewrite_where_spans,
    _safe_subquery_fragment,
)

_SAFE_QUAL_COL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?$")
_SAFE_CAST_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\(\s*\d+(?:\s*,\s*\d+)?\s*\))?$")
_UNSET: Any = object()

SimpleProbeFn = Awaitable[Sequence[Mapping[str, Any]] | tuple[Sequence[str], Sequence[Sequence[Any]]]]


@dataclass(frozen=True)
class ExportChunkSpec:
    """单个导出数据分块规格（谓词或可直接执行的完整分块 SQL）。"""

    chunk_id: str
    label: str
    where_predicate: str
    sql: str
    estimated_rows: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ChunkProbePlan:
    """分块策略探测与贪心打包计划；`probe_truncated=True` 时执行器必须安全退化为单流执行。"""

    chunks: tuple[ExportChunkSpec, ...]
    strategy_name: str = ""
    probe_truncated: bool = False
    fallback_reason: str | None = None


class ExportChunkStrategy(Protocol):
    """自适应全量导出分块探测策略协议。"""

    name: str

    async def plan_chunks(
        self,
        prepared: PreparedExportSql,
        *,
        probe_query: Any,
    ) -> ChunkProbePlan: ...


def _extract_rows_from_probe(
    res: Sequence[Mapping[str, Any]] | tuple[Sequence[str], Sequence[Sequence[Any]]],
) -> tuple[list[str], list[tuple[Any, ...]]]:
    if isinstance(res, tuple) and len(res) == 2:
        cols = [str(c) for c in res[0]]
        rows = [tuple(r) for r in res[1]]
        return cols, rows
    mappings = list(res)
    if not mappings:
        return [], []
    cols = [str(k) for k in mappings[0].keys()]
    rows = [tuple(m.get(c) for c in cols) for m in mappings]
    return cols, rows


class DateRangeChunkStrategy:
    """纯日期列原位重写 + 原表 `GROUP BY` 真实分布贪心分块策略（含 `ORDER BY` 全局序降级保护）。"""

    name = "date_range"

    def __init__(
        self,
        date_column: str | None = None,
        *,
        bucket: Literal["day", "month"] = "day",
        target_rows_per_chunk: int = 50_000,
        max_chunks: int = 128,
        min_rows_to_chunk: int = 2_000,
        allow_joins: bool = False,
        max_probe_groups: int = 2048,
        dialect: str | SqlDialectAdapter | None = None,
        sql_profile: Any = None,
    ) -> None:
        if date_column is not None:
            col = str(date_column or "").strip()
            if not _SAFE_QUAL_COL_RE.fullmatch(col):
                raise ValueError(f"非法的日期分块列名: {date_column!r}")
            self._column: str | None = col
        else:
            self._column = None
        self._bucket = bucket
        self._target_rows = max(1, int(target_rows_per_chunk))
        self._max_chunks = max(1, int(max_chunks))
        self._min_rows = max(1, int(min_rows_to_chunk))
        self._allow_joins = bool(allow_joins)
        self._max_probe_groups = max(1, int(max_probe_groups))
        self._dialect = resolve_dialect_adapter(dialect if dialect is not None else sql_profile)

    @staticmethod
    def _advance_bucket(cur: date, bucket: Literal["day", "month"]) -> date:
        if bucket == "day":
            return cur + timedelta(days=1)
        year = cur.year + (1 if cur.month == 12 else 0)
        month = 1 if cur.month == 12 else cur.month + 1
        return date(year, month, 1)

    async def plan_chunks(
        self,
        prepared: PreparedExportSql,
        *,
        probe_query: Any,
    ) -> ChunkProbePlan:
        ctx = prepared.plain_context
        if not ctx.is_plain_select or ctx.outer_limit is not None:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="UNSUPPORTED_SQL")
        # P0-13：含顶层 ORDER BY 查询禁止分块，显式降级单流保证全局排序语义
        if ctx.has_order_by:
            return ChunkProbePlan(
                chunks=(),
                strategy_name=self.name,
                fallback_reason="ORDER_BY_REQUIRES_GLOBAL_SORT",
            )
        if ctx.has_joins and not self._allow_joins:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="JOIN_NOT_ALLOWED")

        disc_col, bound_start, bound_end, matched_spans, has_time = _discover_date_bounds(
            ctx.where_body,
            preferred_col=self._column,
            escape_backslash=ctx.escape_backslash,
        )
        if has_time:
            return ChunkProbePlan(
                chunks=(),
                strategy_name=self.name,
                fallback_reason="DATETIME_WITH_TIME_NOT_SUPPORTED",
            )

        target_col = disc_col or self._column
        if not target_col:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="NO_DATE_RANGE_DETECTED")

        safe_from = (
            _safe_subquery_fragment(ctx.from_clause, escape_backslash=ctx.escape_backslash)
            if ctx.from_clause
            else ctx.from_table
        )
        where_clause = (
            f" WHERE {_safe_subquery_fragment(ctx.where_body, escape_backslash=ctx.escape_backslash)}"
            if ctx.where_body
            else ""
        )
        probe_sql = (
            f"SELECT {target_col} AS _chunk_dt, COUNT(1) AS _chunk_cnt "
            f"FROM {safe_from}{where_clause} "
            f"GROUP BY {target_col} ORDER BY {target_col} {self._dialect.limit_clause(self._max_probe_groups + 1)}"
        )
        _, rows = _extract_rows_from_probe(await probe_query(probe_sql))
        if not rows:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="EMPTY_PROBE")
        if len(rows) > self._max_probe_groups:
            return ChunkProbePlan(
                chunks=(),
                strategy_name=self.name,
                probe_truncated=True,
                fallback_reason="PROBE_TRUNCATED",
            )

        null_cnt = 0
        bucket_counts: dict[date, int] = {}
        for r in rows:
            dt_raw = r[0] if len(r) >= 1 else None
            cnt_val = max(0, int((r[1] if len(r) >= 2 else 0) or 0))
            if dt_raw is None:
                null_cnt += cnt_val
                continue
            parsed_d = _parse_strict_date_only(dt_raw)
            if parsed_d is None:
                return ChunkProbePlan(
                    chunks=(),
                    strategy_name=self.name,
                    probe_truncated=False,
                    fallback_reason="DATETIME_WITH_TIME_NOT_SUPPORTED",
                )
            if bound_start is not None and parsed_d < bound_start:
                return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="DATE_OUT_OF_BOUNDS")
            if bound_end is not None and parsed_d > bound_end:
                return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="DATE_OUT_OF_BOUNDS")
            b_key = parsed_d if self._bucket == "day" else date(parsed_d.year, parsed_d.month, 1)
            bucket_counts[b_key] = bucket_counts.get(b_key, 0) + cnt_val

        total_cnt = null_cnt + sum(bucket_counts.values())
        if total_cnt < self._min_rows:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="BELOW_MIN_ROWS")

        base = ctx.sql_without_limit
        chunks: list[ExportChunkSpec] = []
        if bucket_counts:
            sorted_days = sorted(bucket_counts.keys())
            max_date_chunks = max(1, self._max_chunks - (1 if null_cnt > 0 else 0))
            items = [(d.isoformat(), d.isoformat(), bucket_counts[d]) for d in sorted_days]
            packed = _pack_weighted_buckets(items, target_rows_per_chunk=self._target_rows)
            if len(packed) > max_date_chunks:
                escalated = max(
                    self._target_rows + 1,
                    (sum(bucket_counts.values()) + max_date_chunks - 1) // max_date_chunks,
                )
                packed = _pack_weighted_buckets(items, target_rows_per_chunk=escalated)
                while len(packed) > max_date_chunks and len(packed) >= 2:
                    best_i = min(
                        range(len(packed) - 1),
                        key=lambda i: sum(x[2] for x in packed[i]) + sum(x[2] for x in packed[i + 1]),
                    )
                    packed[best_i : best_i + 2] = [packed[best_i] + packed[best_i + 1]]

            for grp in packed:
                s_date = date.fromisoformat(grp[0][0])
                e_date = date.fromisoformat(grp[-1][0])
                est_rows = sum(it[2] for it in grp)
                if self._bucket == "month":
                    next_m = self._advance_bucket(e_date, "month")
                    s_bound = max(s_date, bound_start) if bound_start is not None else s_date
                    e_bound = next_m - timedelta(days=1)
                    if bound_end is not None:
                        e_bound = min(e_bound, bound_end)
                    s_iso = s_bound.isoformat()
                    e_iso = e_bound.isoformat()
                    if s_bound == e_bound:
                        pred = f"{target_col} = '{s_iso}'"
                        lbl = s_iso
                    else:
                        pred = f"{target_col} BETWEEN '{s_iso}' AND '{e_iso}'"
                        lbl = f"[{s_iso}, {e_iso}]"
                elif s_date == e_date:
                    s_iso = s_date.isoformat()
                    pred = f"{target_col} = '{s_iso}'"
                    lbl = s_iso
                else:
                    s_iso = s_date.isoformat()
                    e_iso = e_date.isoformat()
                    pred = f"{target_col} BETWEEN '{s_iso}' AND '{e_iso}'"
                    lbl = f"[{s_iso}, {e_iso}]"
                chunk_sql = (
                    _rewrite_where_spans(ctx, spans=matched_spans, predicate=pred)
                    if matched_spans
                    else _inject_where_predicate(base, pred, ctx=ctx, escape_backslash=ctx.escape_backslash)
                )
                chunks.append(
                    ExportChunkSpec(
                        chunk_id=f"date_{len(chunks) + 1}",
                        label=lbl,
                        where_predicate=pred,
                        sql=chunk_sql,
                        estimated_rows=est_rows,
                    )
                )

        if null_cnt > 0:
            null_pred = f"{target_col} IS NULL"
            null_sql = (
                _rewrite_where_spans(ctx, spans=matched_spans, predicate=null_pred)
                if matched_spans
                else _inject_where_predicate(base, null_pred, ctx=ctx, escape_backslash=ctx.escape_backslash)
            )
            chunks.append(
                ExportChunkSpec(
                    chunk_id="date_null",
                    label="空值组",
                    where_predicate=null_pred,
                    sql=null_sql,
                    estimated_rows=null_cnt,
                )
            )
        if len(chunks) > self._max_chunks:
            return ChunkProbePlan(
                chunks=(),
                strategy_name=self.name,
                probe_truncated=True,
                fallback_reason="PROBE_TRUNCATED",
            )
        return ChunkProbePlan(chunks=tuple(chunks), strategy_name=self.name)


def _is_safe_ascii_prefix(value: str) -> bool:
    """判定前缀是否全部为可安全做代码点字典序递增的可见 ASCII 字符（排除 `~` 及以上边界）。"""
    if not value:
        return False
    return all(0x20 <= ord(ch) <= 0x7E for ch in value) and ord(value[-1]) < 0x7E


def _next_ascii_prefix(value: str) -> str:
    """计算定长 ASCII 前缀的排他上界（末字符码点 + 1）。"""
    return value[:-1] + chr(ord(value[-1]) + 1)


def _binary_collate_suffix(dialect_name: str) -> str:
    """返回指定方言用于显式 `range` 模式的二进制/代码点排序修饰符。"""
    key = (dialect_name or "").strip().lower()
    if key in {"postgres", "postgresql", "pg", "duckdb", "ansi"}:
        return ' COLLATE "C"'
    if key in {"sqlite", "sqlite3"}:
        return " COLLATE BINARY"
    # MySQL / StarRocks / Doris 等无安全二进制 COLLATE 修饰，返回空串由上层强制回退到 SUBSTR(...) IN (...)
    return ""


def _build_prefix_chunk_predicate(
    *,
    column: str,
    cast_expr: str,
    prefix_length: int,
    keys: Sequence[str],
    quote_fn: Callable[[str], str],
    substr_fn: Callable[[str, int], str],
    predicate_mode: Literal["auto", "range", "substr"],
    dialect_name: str = "ansi",
) -> str:
    """构造键前缀分块 WHERE 谓词。

    安全策略（防默认 `en_US.UTF-8`/`zh_CN.UTF-8`/`utf8mb4_0900_ai_ci` collation 重行或漏行）：
    - `auto`（默认）与 `substr` 统一输出 collation 安全的 `SUBSTR(...) IN (...)`；
    - 仅当调用方显式指定 `predicate_mode="range"` 且方言具备安全二进制 `COLLATE` 修饰符
      （PG/DuckDB/ANSI 附带 `COLLATE "C"`，SQLite 附带 `COLLATE BINARY`）时才生成合并半开区间；
    - 对无安全二进制 `COLLATE` 修饰的方言（MySQL/StarRocks/Doris 等），即使显式传入
      `predicate_mode="range"` 也强制回退到 `SUBSTR(...) IN (...)`。
    """
    unique_keys = sorted(dict.fromkeys(keys))
    if not unique_keys:
        return "1=0"

    collate_expr = _binary_collate_suffix(dialect_name) if predicate_mode == "range" else ""
    if not collate_expr:
        sub_expr = substr_fn(cast_expr, prefix_length)
        in_vals = ", ".join(quote_fn(k) for k in unique_keys)
        return f"{sub_expr} IN ({in_vals})"
    col_cmp = f"{column}{collate_expr}"
    clauses: list[str] = []
    full_range_keys: list[str] = []
    fallback_keys: list[str] = []
    for k in unique_keys:
        if len(k) < prefix_length and _is_safe_ascii_prefix(k):
            clauses.append(f"{col_cmp} = {quote_fn(k)}")
        elif len(k) == prefix_length and _is_safe_ascii_prefix(k):
            full_range_keys.append(k)
        else:
            fallback_keys.append(k)

    # 合并相邻可递增定长前缀为单一半开区间 `[lo, hi)`，减少 OR 分支并最大化索引命中率
    if full_range_keys:
        run_lo = full_range_keys[0]
        run_hi = _next_ascii_prefix(run_lo)
        for k in full_range_keys[1:]:
            if k == run_hi:
                run_hi = _next_ascii_prefix(k)
            else:
                clauses.append(f"({col_cmp} >= {quote_fn(run_lo)} AND {col_cmp} < {quote_fn(run_hi)})")
                run_lo = k
                run_hi = _next_ascii_prefix(k)
        clauses.append(f"({col_cmp} >= {quote_fn(run_lo)} AND {col_cmp} < {quote_fn(run_hi)})")

    if fallback_keys:
        sub_expr = substr_fn(cast_expr, prefix_length)
        in_vals = ", ".join(quote_fn(k) for k in fallback_keys)
        clauses.append(f"{sub_expr} IN ({in_vals})")

    if len(clauses) == 1:
        return clauses[0]
    return "(" + " OR ".join(clauses) + ")"


@dataclass(frozen=True, kw_only=True)
class KeyPrefixChunkConfig:
    """键前缀分桶分块策略配置对象（`cast_type=None` 显式禁用 CAST，默认跟随方言）。"""

    prefix_length: int = 6
    cast_type: str | None = _UNSET
    null_sentinel: str = "__NULL__"
    null_label: str = "空值组"
    merge_empty_with_null: bool = True
    escape_backslash: bool | None = None
    target_rows_per_chunk: int = 50_000
    max_buckets: int = 128
    min_rows_to_chunk: int = 2_000
    allow_joins: bool = False
    dialect: str | SqlDialectAdapter | None = None
    sql_profile: Any = None
    predicate_mode: Literal["auto", "range", "substr"] = "auto"


class KeyPrefixBucketChunkStrategy:
    """方言感知两段式 NULL/空串隔离键前缀分桶策略（默认安全 `SUBSTR`，显式 `range` 启用范围合并）。"""

    name = "key_prefix_bucket"

    def __init__(
        self,
        column: str,
        *,
        config: KeyPrefixChunkConfig | None = None,
    ) -> None:
        cfg = config or KeyPrefixChunkConfig()
        self.config = cfg
        col = str(column or "").strip()
        if not _SAFE_QUAL_COL_RE.fullmatch(col):
            raise ValueError(f"非法的分桶列名: {column!r}")
        self._dialect = resolve_dialect_adapter(cfg.dialect if cfg.dialect is not None else cfg.sql_profile)
        # 显式传入 cast_type=None 或 "" 表示禁用 CAST；未传时使用方言默认字符串类型
        if cfg.cast_type is _UNSET:
            self._cast_type: str | None = self._dialect.default_string_cast_type
        elif cfg.cast_type is None:
            self._cast_type = None
        else:
            raw_ct = str(cfg.cast_type).strip()
            if raw_ct and not _SAFE_CAST_TYPE_RE.fullmatch(raw_ct):
                raise ValueError(f"非法的 SQL CAST 目标类型: {cfg.cast_type!r}")
            self._cast_type = raw_ct if raw_ct else None
        self._escape_backslash: bool | None = cfg.escape_backslash
        self._null_sentinel = cfg.null_sentinel
        self._column = col
        self._prefix_length = max(1, int(cfg.prefix_length))
        self._null_label = str(cfg.null_label or "空值组")
        self._merge_empty_with_null = bool(cfg.merge_empty_with_null)
        self._target_rows = max(1, int(cfg.target_rows_per_chunk))
        self._max_buckets = max(1, int(cfg.max_buckets))
        self._min_rows = max(1, int(cfg.min_rows_to_chunk))
        self._allow_joins = bool(cfg.allow_joins)
        if cfg.predicate_mode not in ("auto", "range", "substr"):
            raise ValueError(f"不支持的分桶谓词模式: {cfg.predicate_mode!r}")
        self._predicate_mode: Literal["auto", "range", "substr"] = cfg.predicate_mode

    def _quote(self, value: str) -> str:
        if self._escape_backslash is not None:
            body = value.replace("\\", "\\\\") if self._escape_backslash else value
            return "'" + body.replace("'", "''") + "'"
        return self._dialect.quote_string(value)

    async def plan_chunks(
        self,
        prepared: PreparedExportSql,
        *,
        probe_query: Any,
    ) -> ChunkProbePlan:
        ctx = prepared.plain_context
        if not ctx.is_plain_select or ctx.outer_limit is not None:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="UNSUPPORTED_SQL")
        # P0-13：含顶层 ORDER BY 查询禁止分块，显式降级单流保证全局排序语义
        if ctx.has_order_by:
            return ChunkProbePlan(
                chunks=(),
                strategy_name=self.name,
                fallback_reason="ORDER_BY_REQUIRES_GLOBAL_SORT",
            )
        if ctx.has_joins and not self._allow_joins:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="JOIN_NOT_ALLOWED")

        base = ctx.sql_without_limit
        cast_expr = (
            self._dialect.cast_to_string(self._column, self._cast_type)
            if self._cast_type
            else self._column
        )
        empty_expr = (
            f"({self._column} IS NULL OR {cast_expr} = '')"
            if self._merge_empty_with_null
            else f"{self._column} IS NULL"
        )
        safe_from = (
            _safe_subquery_fragment(ctx.from_clause, escape_backslash=ctx.escape_backslash)
            if ctx.from_clause
            else ctx.from_table
        )
        where_clause = (
            f" WHERE {_safe_subquery_fragment(ctx.where_body, escape_backslash=ctx.escape_backslash)}"
            if ctx.where_body
            else ""
        )
        probe_sql = self._dialect.build_prefix_probe_sql(
            empty_expr=empty_expr,
            cast_expr=cast_expr,
            prefix_length=self._prefix_length,
            from_clause=safe_from,
            where_clause=where_clause,
            max_buckets=self._max_buckets,
        )
        cols, rows = _extract_rows_from_probe(await probe_query(probe_sql))
        if not rows:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="EMPTY_PROBE")
        if len(rows) > self._max_buckets:
            return ChunkProbePlan(
                chunks=(),
                strategy_name=self.name,
                probe_truncated=True,
                fallback_reason="PROBE_TRUNCATED",
            )

        is_three_col = len(cols) >= 3 or len(rows[0]) >= 3
        empty_rows_cnt = 0
        items: list[tuple[str, str, int]] = []
        total_rows = 0
        for r in rows:
            if is_three_col:
                is_empty = bool(int(r[0] or 0))
                key_val = "" if r[1] is None else str(r[1])
                cnt = max(0, int(r[2] or 0))
                if not is_empty and r[1] is None:
                    is_empty = True
            else:
                key_val = "" if r[0] is None else str(r[0])
                cnt = max(0, int(r[1] or 0))
                is_empty = (
                    r[0] is None
                    or key_val == self._null_sentinel
                    or (self._merge_empty_with_null and key_val == "")
                )
            total_rows += cnt
            if is_empty:
                empty_rows_cnt += cnt
            else:
                items.append((key_val, key_val, cnt))

        if total_rows < self._min_rows:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="BELOW_MIN_ROWS")

        packed = _pack_weighted_buckets(items, target_rows_per_chunk=self._target_rows)
        chunks: list[ExportChunkSpec] = []
        for idx, grp in enumerate(packed, start=1):
            combined_pred = _build_prefix_chunk_predicate(
                column=self._column,
                cast_expr=cast_expr,
                prefix_length=self._prefix_length,
                keys=[it[1] for it in grp],
                quote_fn=self._quote,
                substr_fn=self._dialect.substr_prefix,
                predicate_mode=self._predicate_mode,
                dialect_name=self._dialect.safe_sql_dialect,
            )
            lbl = grp[0][0] if len(grp) == 1 else f"{grp[0][0]}..{grp[-1][0]}"
            est = sum(it[2] for it in grp)
            chunks.append(
                ExportChunkSpec(
                    chunk_id=f"prefix_{idx}",
                    label=lbl,
                    where_predicate=combined_pred,
                    sql=_inject_where_predicate(base, combined_pred, ctx=ctx, escape_backslash=ctx.escape_backslash),
                    estimated_rows=est,
                )
            )
        if empty_rows_cnt > 0:
            chunks.append(
                ExportChunkSpec(
                    chunk_id="prefix_empty",
                    label=self._null_label,
                    where_predicate=empty_expr,
                    sql=_inject_where_predicate(base, empty_expr, ctx=ctx, escape_backslash=ctx.escape_backslash),
                    estimated_rows=empty_rows_cnt,
                )
            )
        return ChunkProbePlan(chunks=tuple(chunks), strategy_name=self.name)


class ChainedChunkStrategy:
    """多策略优先级链：按序探测候选分块策略，首个产生活跃分块即命中。"""

    def __init__(self, strategies: Sequence[ExportChunkStrategy], *, name: str = "chained") -> None:
        self._strategies = tuple(strategies)
        self.name = name

    async def plan_chunks(
        self,
        prepared: PreparedExportSql,
        *,
        probe_query: Any,
    ) -> ChunkProbePlan:
        last_plan: ChunkProbePlan | None = None
        for strat in self._strategies:
            try:
                plan = await strat.plan_chunks(prepared, probe_query=probe_query)
            except Exception:
                last_plan = ChunkProbePlan(chunks=(), strategy_name=strat.name, fallback_reason="PROBE_ERROR")
                continue
            last_plan = plan
            if plan.chunks and not plan.probe_truncated:
                return plan
            if plan.fallback_reason in {"BELOW_MIN_ROWS", "ORDER_BY_REQUIRES_GLOBAL_SORT"}:
                return plan
        return last_plan or ChunkProbePlan(
            chunks=(),
            strategy_name=self.name,
            fallback_reason="ALL_STRATEGIES_SKIPPED",
        )


__all__ = [
    "ChainedChunkStrategy",
    "ChunkProbePlan",
    "DateRangeChunkStrategy",
    "ExportChunkSpec",
    "ExportChunkStrategy",
    "KeyPrefixBucketChunkStrategy",
    "KeyPrefixChunkConfig",
    "SimpleProbeFn",
]
