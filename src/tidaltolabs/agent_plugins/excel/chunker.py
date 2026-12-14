"""零外部依赖的自适应全量 SQL 分块探测与防重行流式执行器（遵循 A05 约束 C44）。"""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any, Literal, Protocol

from tidaltolabs.agent_core import CoreError

# 严格 15 关键字白名单/禁止集合：凡外层 PlainSelect 出现下列关键词均判定不宜自动包层分页/分块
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

_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_QUAL_COL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?$")
_SAFE_CAST_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\(\s*\d+(?:\s*,\s*\d+)?\s*\))?$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_WITH_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}")

PreserveDynamicColumnFn = Callable[[str], str]
CredentialProvider = Callable[[], Any]
ChunkQueryFn = Callable[
    [str, Any],
    Sequence[Mapping[str, Any]] | tuple[Sequence[str], Sequence[Sequence[Any]]] | Awaitable[Any],
]
SimpleProbeFn = Callable[[str], Awaitable[Sequence[Mapping[str, Any]] | tuple[Sequence[str], Sequence[Sequence[Any]]]]]


@dataclass(frozen=True)
class PlainSelectContext:
    """零依赖词法扫描解析后的顶层单句 SELECT 结构上下文。"""

    is_plain_select: bool
    from_table: str = ""
    has_joins: bool = False
    has_where: bool = False
    has_order_by: bool = False
    outer_limit: int | None = None
    outer_offset: int | None = None
    sql_without_limit: str = ""
    reason: str = "OK"


@dataclass(frozen=True)
class PreparedExportSql:
    """导出 SQL 规范化结果：剥离安全注释/外层尾分号并可选保留动态隐藏列或改写外层 LIMIT。"""

    sql: str
    raw_sql: str
    plain_context: PlainSelectContext
    effective_limit: int | None = None
    truncated_to_limit: bool = False
    limit_stripped: bool = False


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
        probe_query: SimpleProbeFn,
    ) -> ChunkProbePlan: ...


@dataclass(frozen=True)
class _SqlToken:
    kind: Literal["word", "symbol", "string", "comment"]
    text: str
    start: int
    end: int
    depth: int


def _tokenize_sql(sql: str) -> tuple[list[_SqlToken], bool]:
    """引号转义感知的轻量 SQL 分词器：正确处理 `''`/`\\'`/`""`/`\\"` 与 `--`/`/* */` 注释。"""
    tokens: list[_SqlToken] = []
    n = len(sql)
    i = 0
    depth = 0
    while i < n:
        ch = sql[i]
        # 行注释 -- ...
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            end = sql.find("\n", i + 2)
            end = n if end == -1 else end + 1
            tokens.append(_SqlToken("comment", sql[i:end], i, end, depth))
            i = end
            continue
        # 块注释 /* ... */
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            end = n if end == -1 else end + 2
            tokens.append(_SqlToken("comment", sql[i:end], i, end, depth))
            i = end
            continue
        # 字符串 / 引号标识符（支持双写闭合与反斜杠转义）
        if ch in ("'", '"', "`"):
            quote = ch
            j = i + 1
            closed = False
            while j < n:
                cur = sql[j]
                if cur == "\\" and quote != "`":
                    j += 2
                    continue
                if cur == quote:
                    if j + 1 < n and sql[j + 1] == quote:
                        j += 2
                        continue
                    j += 1
                    closed = True
                    break
                j += 1
            if not closed:
                return tokens, False
            tokens.append(_SqlToken("string", sql[i:j], i, j, depth))
            i = j
            continue
        if ch.isspace():
            i += 1
            continue
        if ch == "(":
            tokens.append(_SqlToken("symbol", "(", i, i + 1, depth))
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth -= 1
            if depth < 0:
                return tokens, False
            tokens.append(_SqlToken("symbol", ")", i, i + 1, depth))
            i += 1
            continue
        if ch in (",", ";", "*"):
            tokens.append(_SqlToken("symbol", ch, i, i + 1, depth))
            i += 1
            continue
        if ch.isalnum() or ch in ("_", "."):
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] in ("_", ".")):
                j += 1
            tokens.append(_SqlToken("word", sql[i:j], i, j, depth))
            i = j
            continue
        tokens.append(_SqlToken("symbol", ch, i, i + 1, depth))
        i += 1
    return tokens, depth == 0


def _strip_trailing_semicolons(sql: str) -> str:
    text = (sql or "").strip()
    while text.endswith(";"):
        text = text[:-1].rstrip()
    return text


def analyze_plain_select(sql: str) -> PlainSelectContext:
    """以严格词法状态机分析单句顶层 `SELECT` 结构并提取尾部外层 `LIMIT/OFFSET`。"""
    cleaned = _strip_trailing_semicolons(sql)
    if not cleaned:
        return PlainSelectContext(is_plain_select=False, reason="EMPTY_SQL")

    tokens, balanced = _tokenize_sql(cleaned)
    if not balanced:
        return PlainSelectContext(is_plain_select=False, reason="UNBALANCED_SQL")

    depth0 = [t for t in tokens if t.depth == 0 and t.kind != "comment"]
    if not depth0:
        return PlainSelectContext(is_plain_select=False, reason="EMPTY_SQL")
    if any(t.kind == "symbol" and t.text == ";" for t in depth0):
        return PlainSelectContext(is_plain_select=False, reason="MULTIPLE_STATEMENTS")
    if depth0[0].kind != "word" or depth0[0].text.upper() != "SELECT":
        return PlainSelectContext(is_plain_select=False, reason="NOT_PLAIN_SELECT")

    # 检查外层 LIMIT / OFFSET 尾部并裁剪
    outer_limit: int | None = None
    outer_offset: int | None = None
    limit_cut_pos: int | None = None

    idx = 0
    limit_token_idx: int | None = None
    offset_token_idx: int | None = None
    for i, t in enumerate(depth0):
        if t.kind == "word":
            up = t.text.upper()
            if up == "LIMIT":
                limit_token_idx = i
            elif up == "OFFSET":
                offset_token_idx = i

    if limit_token_idx is not None:
        tail = depth0[limit_token_idx + 1 :]
        if (
            len(tail) == 1
            and tail[0].kind == "word"
            and tail[0].text.isdigit()
        ):
            outer_limit = int(tail[0].text)
            limit_cut_pos = depth0[limit_token_idx].start
        elif (
            len(tail) == 3
            and tail[0].kind == "word"
            and tail[0].text.isdigit()
            and tail[1].kind == "symbol"
            and tail[1].text == ","
            and tail[2].kind == "word"
            and tail[2].text.isdigit()
        ):
            outer_offset = int(tail[0].text)
            outer_limit = int(tail[2].text)
            limit_cut_pos = depth0[limit_token_idx].start
        elif (
            len(tail) == 3
            and tail[0].kind == "word"
            and tail[0].text.isdigit()
            and tail[1].kind == "word"
            and tail[1].text.upper() == "OFFSET"
            and tail[2].kind == "word"
            and tail[2].text.isdigit()
        ):
            outer_limit = int(tail[0].text)
            outer_offset = int(tail[2].text)
            limit_cut_pos = depth0[limit_token_idx].start
        else:
            return PlainSelectContext(is_plain_select=False, reason="COMPLEX_LIMIT_CLAUSE")
    elif offset_token_idx is not None:
        return PlainSelectContext(is_plain_select=False, reason="FORBIDDEN_KEYWORD_OFFSET")

    body_tokens = depth0[:limit_token_idx] if limit_token_idx is not None else depth0
    # 检测 15 个严格禁止关键字（注：上述合法尾部 LIMIT/OFFSET 已被先解析剥离）
    for t in body_tokens:
        if t.kind == "word":
            up = t.text.upper()
            if up in PLAIN_SELECT_FORBIDDEN_KEYWORDS:
                return PlainSelectContext(is_plain_select=False, reason=f"FORBIDDEN_KEYWORD_{up}")

    # 仅看 FROM 之前投影头：不允许顶层 OVER 窗口关键字或 FROM 缺失
    from_pos: int | None = None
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
            if i + 1 < len(body_tokens) and body_tokens[i + 1].kind in {"word", "string"}:
                from_table = body_tokens[i + 1].text.strip('`"')
        elif up == "JOIN" and from_pos is not None:
            has_joins = True
        elif up == "WHERE" and from_pos is not None:
            has_where = True
        elif up == "ORDER" and i + 1 < len(body_tokens) and body_tokens[i + 1].text.upper() == "BY":
            has_order_by = True
        elif up == "OVER" and from_pos is None:
            return PlainSelectContext(is_plain_select=False, reason="FORBIDDEN_KEYWORD_OVER")

    if from_pos is None or not from_table:
        return PlainSelectContext(is_plain_select=False, reason="NO_SIMPLE_FROM")

    # 检查 FROM..WHERE 之间是否存在逗号隐式连接
    if not has_joins:
        stop_pos = len(body_tokens)
        for j in range(from_pos + 1, len(body_tokens)):
            if body_tokens[j].kind == "word" and body_tokens[j].text.upper() in {"WHERE", "ORDER"}:
                stop_pos = j
                break
        if any(body_tokens[j].kind == "symbol" and body_tokens[j].text == "," for j in range(from_pos + 1, stop_pos)):
            has_joins = True

    sql_wo_limit = cleaned[:limit_cut_pos].rstrip() if limit_cut_pos is not None else cleaned
    _ = idx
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
    )


def prepare_export_sql(
    sql: str,
    *,
    max_rows: int = 1_000_000,
    strip_sample_limit: bool = False,
    sample_limit_threshold: int = 1000,
    preserve_dynamic_column: PreserveDynamicColumnFn | None = None,
) -> PreparedExportSql:
    """准备全量导出 SQL：可选安全剥离探查型小 LIMIT、收紧超限 LIMIT 并执行宿主动态隐藏列保护。"""
    cleaned = _strip_trailing_semicolons(sql)
    eff_sql = cleaned
    if preserve_dynamic_column is not None and eff_sql:
        eff_sql = str(preserve_dynamic_column(eff_sql) or eff_sql)

    ctx = analyze_plain_select(eff_sql)
    hard_limit = max(1, int(max_rows))
    if not ctx.is_plain_select:
        return PreparedExportSql(
            sql=eff_sql,
            raw_sql=sql,
            plain_context=ctx,
            effective_limit=None,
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
        final_sql = f"{ctx.sql_without_limit} LIMIT {hard_limit}"
        eff_limit = hard_limit
        stripped = True
        ctx = replace(ctx, outer_limit=None, outer_offset=None)
    elif ctx.outer_limit is None:
        final_sql = f"{ctx.sql_without_limit} LIMIT {hard_limit}"
        eff_limit = hard_limit
    elif ctx.outer_limit > hard_limit:
        offset_clause = f" OFFSET {ctx.outer_offset}" if ctx.outer_offset else ""
        final_sql = f"{ctx.sql_without_limit} LIMIT {hard_limit}{offset_clause}"
        eff_limit = hard_limit
        truncated = True

    return PreparedExportSql(
        sql=final_sql,
        raw_sql=sql,
        plain_context=ctx,
        effective_limit=eff_limit,
        truncated_to_limit=truncated,
        limit_stripped=stripped,
    )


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


def _safe_subquery_fragment(sql_fragment: str) -> str:
    """若 SQL 片段末尾紧跟无换行单行 `--` 注释，补 `\n` 防止外包括号或拼接 `AND (...)` 被吞入注释。"""
    tokens, _ = _tokenize_sql(sql_fragment)
    if tokens and tokens[-1].kind == "comment" and tokens[-1].text.startswith("--") and not sql_fragment.endswith("\n"):
        return f"{sql_fragment}\n"
    return sql_fragment


def _inject_where_predicate(base_sql_wo_limit: str, predicate: str, *, ctx: PlainSelectContext) -> str:
    """向顶层 PlainSelect 安全追加 `AND (...)` / `WHERE (...)` 谓词并包裹 `base` 过滤条件。"""
    tokens, _ = _tokenize_sql(base_sql_wo_limit)
    depth0 = [t for t in tokens if t.depth == 0 and t.kind != "comment"]
    where_tok: _SqlToken | None = None
    order_tok: _SqlToken | None = None
    for i, t in enumerate(depth0):
        if t.kind == "word":
            up = t.text.upper()
            if up == "WHERE" and where_tok is None:
                where_tok = t
            elif up == "ORDER" and i + 1 < len(depth0) and depth0[i + 1].text.upper() == "BY" and order_tok is None:
                order_tok = t

    split_pos = order_tok.start if order_tok is not None else len(base_sql_wo_limit)
    head = base_sql_wo_limit[:split_pos].rstrip()
    tail = (" " + base_sql_wo_limit[split_pos:].lstrip()) if order_tok is not None else ""

    if where_tok is not None:
        prefix = head[: where_tok.end]
        existing_cond = _safe_subquery_fragment(head[where_tok.end :].strip())
        sep = "" if existing_cond.endswith("\n") else ""
        _ = sep
        return f"{prefix} ({existing_cond}) AND ({predicate}){tail}"
    _ = ctx
    safe_head = _safe_subquery_fragment(head)
    return f"{safe_head} WHERE ({predicate}){tail}"


def _parse_strict_date_only(value: Any) -> date | None:
    """严格解析纯日期边界：若检测到 DATETIME（含非零或带格式时分秒），返回 `None` 拒绝按天切片防漏行。"""
    if isinstance(value, datetime):
        return None
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    s = value.strip()
    if _DATETIME_WITH_TIME_RE.match(s) or ":" in s:
        return None
    if not _DATE_ONLY_RE.match(s):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _pack_weighted_buckets(
    items: Sequence[tuple[str, str, int]],
    *,
    target_rows_per_chunk: int,
) -> list[list[tuple[str, str, int]]]:
    """按目标行数贪心打包相邻或离散桶，减少数据库往返同时约束单块体积。"""
    target = max(1, int(target_rows_per_chunk))
    packed: list[list[tuple[str, str, int]]] = []
    cur: list[tuple[str, str, int]] = []
    cur_rows = 0
    for item in items:
        cnt = max(0, int(item[2]))
        if cur and cur_rows + cnt > target:
            packed.append(cur)
            cur = [item]
            cur_rows = cnt
        else:
            cur.append(item)
            cur_rows += cnt
    if cur:
        packed.append(cur)
    return packed


def _sql_quote_str(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "''") + "'"


class DateRangeChunkStrategy:
    """按纯日期列闭开区间 `[start, next_end)` 分块策略（严格拒收带时分秒的 DATETIME 防止切片丢数）。"""

    name = "date_range"

    def __init__(
        self,
        date_column: str,
        *,
        bucket: Literal["day", "month"] = "day",
        target_rows_per_chunk: int = 50_000,
        max_chunks: int = 128,
        min_rows_to_chunk: int = 2_000,
        allow_joins: bool = False,
    ) -> None:
        col = str(date_column or "").strip()
        if not _SAFE_QUAL_COL_RE.fullmatch(col):
            raise ValueError(f"非法的日期分块列名: {date_column!r}")
        self._column = col
        self._bucket = bucket
        self._target_rows = max(1, int(target_rows_per_chunk))
        self._max_chunks = max(1, int(max_chunks))
        self._min_rows = max(1, int(min_rows_to_chunk))
        self._allow_joins = bool(allow_joins)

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
        probe_query: SimpleProbeFn,
    ) -> ChunkProbePlan:
        ctx = prepared.plain_context
        if not ctx.is_plain_select or ctx.outer_limit is not None:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="UNSUPPORTED_SQL")
        if ctx.has_joins and not self._allow_joins:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="JOIN_NOT_ALLOWED")

        base = ctx.sql_without_limit
        safe_base = _safe_subquery_fragment(base)
        probe_sql = (
            f"SELECT MIN({self._column}) AS min_d, MAX({self._column}) AS max_d, "
            f"COUNT(1) AS total_cnt, SUM(CASE WHEN {self._column} IS NULL THEN 1 ELSE 0 END) AS null_cnt "
            f"FROM ({safe_base}) AS _t_probe"
        )
        _, rows = _extract_rows_from_probe(await probe_query(probe_sql))
        if not rows or len(rows[0]) < 3:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="EMPTY_PROBE")
        min_raw, max_raw, cnt_raw = rows[0][0], rows[0][1], rows[0][2]
        null_cnt = int(rows[0][3] or 0) if len(rows[0]) >= 4 else 0
        total_cnt = int(cnt_raw or 0)
        if total_cnt < self._min_rows:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="BELOW_MIN_ROWS")

        chunks: list[ExportChunkSpec] = []
        non_null_cnt = max(0, total_cnt - max(0, null_cnt))
        if non_null_cnt > 0 or min_raw is not None or max_raw is not None:
            min_d = _parse_strict_date_only(min_raw)
            max_d = _parse_strict_date_only(max_raw)
            if min_d is None or max_d is None:
                return ChunkProbePlan(
                    chunks=(),
                    strategy_name=self.name,
                    probe_truncated=False,
                    fallback_reason="DATETIME_WITH_TIME_NOT_SUPPORTED",
                )
            if max_d < min_d:
                return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="INVALID_DATE_RANGE")

            cursor = min_d if self._bucket == "day" else date(min_d.year, min_d.month, 1)
            spans: list[tuple[date, date]] = []
            while cursor <= max_d:
                nxt = self._advance_bucket(cursor, self._bucket)
                spans.append((cursor, nxt))
                cursor = nxt
                if len(spans) > self._max_chunks * 16:
                    return ChunkProbePlan(
                        chunks=(),
                        strategy_name=self.name,
                        probe_truncated=True,
                        fallback_reason="DATE_SPAN_OVERFLOW",
                    )

            # 为可选的 IS NULL 分块预留 1 个槽位
            max_date_chunks = max(1, self._max_chunks - (1 if null_cnt > 0 else 0))
            avg_per_span = max(1, non_null_cnt // max(1, len(spans)))
            per_chunk_spans = max(1, (self._target_rows // avg_per_span))
            if len(spans) / per_chunk_spans > max_date_chunks:
                per_chunk_spans = max(per_chunk_spans, (len(spans) + max_date_chunks - 1) // max_date_chunks)

            for idx in range(0, len(spans), per_chunk_spans):
                group = spans[idx : idx + per_chunk_spans]
                s_d = group[0][0].isoformat()
                e_d = group[-1][1].isoformat()
                pred = f"{self._column} >= '{s_d}' AND {self._column} < '{e_d}'"
                chunk_sql = _inject_where_predicate(base, pred, ctx=ctx)
                chunks.append(
                    ExportChunkSpec(
                        chunk_id=f"date_{len(chunks) + 1}",
                        label=f"[{s_d}, {e_d})",
                        where_predicate=pred,
                        sql=chunk_sql,
                        estimated_rows=avg_per_span * len(group),
                    )
                )

        if null_cnt > 0:
            null_pred = f"{self._column} IS NULL"
            chunks.append(
                ExportChunkSpec(
                    chunk_id="date_null",
                    label="空值组",
                    where_predicate=null_pred,
                    sql=_inject_where_predicate(base, null_pred, ctx=ctx),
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


class KeyPrefixBucketChunkStrategy:
    """参数化键前缀分桶分块策略（支持 NULL 组隔离、`probe_truncated` 安全回退与贪心打包）。"""

    name = "key_prefix_bucket"

    def __init__(
        self,
        column: str,
        *,
        prefix_length: int = 6,
        cast_type: str = "STRING",
        null_sentinel: str = "__NULL__",
        null_label: str = "空值组",
        target_rows_per_chunk: int = 50_000,
        max_buckets: int = 128,
        min_rows_to_chunk: int = 2_000,
        allow_joins: bool = False,
    ) -> None:
        col = str(column or "").strip()
        if not _SAFE_QUAL_COL_RE.fullmatch(col):
            raise ValueError(f"非法的分桶列名: {column!r}")
        ct = str(cast_type or "STRING").strip()
        if not _SAFE_CAST_TYPE_RE.fullmatch(ct):
            raise ValueError(f"非法的 SQL CAST 目标类型: {cast_type!r}")
        if not null_sentinel or any(c in null_sentinel for c in "'\"\\\n\r\x00"):
            raise ValueError(f"非法的 null_sentinel: {null_sentinel!r}")
        self._column = col
        self._prefix_length = max(1, int(prefix_length))
        self._cast_type = ct
        self._null_sentinel = null_sentinel
        self._null_label = str(null_label or "空值组")
        self._target_rows = max(1, int(target_rows_per_chunk))
        self._max_buckets = max(1, int(max_buckets))
        self._min_rows = max(1, int(min_rows_to_chunk))
        self._allow_joins = bool(allow_joins)

    async def plan_chunks(
        self,
        prepared: PreparedExportSql,
        *,
        probe_query: SimpleProbeFn,
    ) -> ChunkProbePlan:
        ctx = prepared.plain_context
        if not ctx.is_plain_select or ctx.outer_limit is not None:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="UNSUPPORTED_SQL")
        if ctx.has_joins and not self._allow_joins:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="JOIN_NOT_ALLOWED")

        base = ctx.sql_without_limit
        safe_base = _safe_subquery_fragment(base)
        null_q = _sql_quote_str(self._null_sentinel)
        bucket_expr = (
            f"CASE WHEN {self._column} IS NULL THEN {null_q} "
            f"ELSE SUBSTR(CAST({self._column} AS {self._cast_type}), 1, {self._prefix_length}) END"
        )
        # 多探测 1 条以精确感知桶数是否被 LIMIT max_buckets 截断
        probe_sql = (
            f"SELECT {bucket_expr} AS bucket_key, COUNT(1) AS cnt "
            f"FROM ({safe_base}) AS _t_probe "
            f"GROUP BY bucket_key ORDER BY bucket_key LIMIT {self._max_buckets + 1}"
        )
        _, rows = _extract_rows_from_probe(await probe_query(probe_sql))
        if not rows:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="EMPTY_PROBE")
        if len(rows) > self._max_buckets:
            # 探测结果超出上限发生截断，严禁丢桶：强制退化为单流全量导出
            return ChunkProbePlan(
                chunks=(),
                strategy_name=self.name,
                probe_truncated=True,
                fallback_reason="PROBE_TRUNCATED",
            )

        total_rows = sum(int(r[1] or 0) for r in rows)
        if total_rows < self._min_rows:
            return ChunkProbePlan(chunks=(), strategy_name=self.name, fallback_reason="BELOW_MIN_ROWS")

        items: list[tuple[str, str, int]] = []
        for r in rows:
            key = str(r[0]) if r[0] is not None else self._null_sentinel
            cnt = max(0, int(r[1] or 0))
            if key == self._null_sentinel:
                pred = f"{self._column} IS NULL"
                lbl = self._null_label
            else:
                kq = _sql_quote_str(key)
                pred = f"SUBSTR(CAST({self._column} AS {self._cast_type}), 1, {self._prefix_length}) = {kq}"
                lbl = key
            items.append((lbl, pred, cnt))

        packed = _pack_weighted_buckets(items, target_rows_per_chunk=self._target_rows)
        chunks: list[ExportChunkSpec] = []
        for idx, grp in enumerate(packed, start=1):
            combined_pred = " OR ".join(f"({it[1]})" for it in grp) if len(grp) > 1 else grp[0][1]
            lbl = grp[0][0] if len(grp) == 1 else f"{grp[0][0]}..{grp[-1][0]}"
            est = sum(it[2] for it in grp)
            chunks.append(
                ExportChunkSpec(
                    chunk_id=f"prefix_{idx}",
                    label=lbl,
                    where_predicate=combined_pred,
                    sql=_inject_where_predicate(base, combined_pred, ctx=ctx),
                    estimated_rows=est,
                )
            )
        return ChunkProbePlan(chunks=tuple(chunks), strategy_name=self.name)


async def stream_chunked_export_rows(
    prepared: PreparedExportSql,
    *,
    strategy: ExportChunkStrategy | None,
    execute_chunk_query: ChunkQueryFn,
    max_rows: int = 1_000_000,
    max_chunk_retries: int = 1,
    credential_provider: CredentialProvider | None = None,
    is_cancelled: Callable[[], Awaitable[bool]] | None = None,
) -> tuple[list[str], AsyncIterator[Sequence[Any]]]:
    """自适应分块流式执行器：探测失败安全退回单流，校验 CHUNK_SCHEMA_DRIFT 与防重行重试守卫。"""

    async def _get_cred() -> Any:
        if credential_provider is None:
            return None
        cred = credential_provider()
        if inspect.isawaitable(cred):
            cred = await cred
        return cred

    async def _probe(probe_sql: str) -> Sequence[Mapping[str, Any]] | tuple[Sequence[str], Sequence[Sequence[Any]]]:
        cred = await _get_cred()
        res = execute_chunk_query(probe_sql, cred)
        if inspect.isawaitable(res):
            res = await res
        if isinstance(res, tuple):
            return (list(res[0]), list(res[1]))
        return list(res)

    plan: ChunkProbePlan | None = None
    if strategy is not None and prepared.plain_context.is_plain_select:
        try:
            plan = await strategy.plan_chunks(prepared, probe_query=_probe)
        except Exception:
            plan = ChunkProbePlan(chunks=(), strategy_name=strategy.name, fallback_reason="PROBE_ERROR")

    if plan is not None and plan.chunks and not plan.probe_truncated:
        exec_sqls = [c.sql for c in plan.chunks]
    else:
        exec_sqls = [prepared.sql]

    async def _run_single_sql(sql_str: str) -> tuple[list[str], Sequence[Sequence[Any]] | AsyncIterator[Sequence[Any]]]:
        cred = await _get_cred()
        res = execute_chunk_query(sql_str, cred)
        if inspect.isawaitable(res):
            res = await res
        if isinstance(res, tuple) and len(res) == 2 and not isinstance(res[0], Mapping):
            cols = [str(c) for c in res[0]]
            return cols, res[1]
        cols, rows = _extract_rows_from_probe(res)
        return cols, rows

    first_attempt = 0
    while True:
        try:
            first_cols, first_iter = await _run_single_sql(exec_sqls[0])
            break
        except CoreError:
            raise
        except Exception:
            if first_attempt >= max(0, int(max_chunk_retries)):
                raise
            first_attempt += 1

    async def _merged_rows() -> AsyncIterator[Sequence[Any]]:
        nonlocal first_cols
        emitted_total = 0
        limit_cap = max(1, int(max_rows))
        if prepared.effective_limit is not None:
            limit_cap = min(limit_cap, max(1, int(prepared.effective_limit)))
        expected_norm = [c.strip() for c in first_cols]

        for chunk_idx, chunk_sql in enumerate(exec_sqls):
            if emitted_total >= limit_cap:
                break
            if is_cancelled is not None and await is_cancelled():
                raise asyncio.CancelledError("分块导出任务已取消")

            attempt = 0
            while True:
                chunk_wrote_any = False
                try:
                    if chunk_idx == 0 and attempt == 0:
                        cols, row_src = first_cols, first_iter
                    else:
                        cols, row_src = await _run_single_sql(chunk_sql)
                        cur_norm = [c.strip() for c in cols]
                        if cur_norm and expected_norm and cur_norm != expected_norm:
                            raise CoreError(
                                "CHUNK_SCHEMA_DRIFT",
                                f"分块 #{chunk_idx} 返回列模式发生漂移：期望 {expected_norm}，实际 {cur_norm}",
                                status_code=500,
                            )

                    if hasattr(row_src, "__aiter__"):
                        async for row in row_src:
                            if emitted_total >= limit_cap:
                                return
                            chunk_wrote_any = True
                            emitted_total += 1
                            yield row
                    else:
                        for row in row_src:
                            if emitted_total >= limit_cap:
                                return
                            chunk_wrote_any = True
                            emitted_total += 1
                            yield row
                    break
                except CoreError:
                    raise
                except Exception:
                    # 一旦该分块已产出至少一行（chunk_wrote_any=True），严禁重试以防止 Excel 出现重复行
                    if chunk_wrote_any or attempt >= max(0, int(max_chunk_retries)):
                        raise
                    attempt += 1

    return first_cols, _merged_rows()


__all__ = [
    "PLAIN_SELECT_FORBIDDEN_KEYWORDS",
    "ChunkProbePlan",
    "ChunkQueryFn",
    "CredentialProvider",
    "DateRangeChunkStrategy",
    "ExportChunkSpec",
    "ExportChunkStrategy",
    "KeyPrefixBucketChunkStrategy",
    "PlainSelectContext",
    "PreparedExportSql",
    "PreserveDynamicColumnFn",
    "SimpleProbeFn",
    "analyze_plain_select",
    "prepare_export_sql",
    "stream_chunked_export_rows",
]