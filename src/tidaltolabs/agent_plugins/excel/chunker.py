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
from tidaltolabs.safe_sql import (
    ExportLimitResult as ExportLimitResult,
)
from tidaltolabs.safe_sql import (
    TopLevelLimitScan as TopLevelLimitScan,
)
from tidaltolabs.safe_sql import (
    scan_top_level_order_and_limit as scan_top_level_order_and_limit,
)
from tidaltolabs.safe_sql import (
    strip_or_preserve_export_limit as strip_or_preserve_export_limit,
)
from tidaltolabs.safe_sql import (
    strip_trailing_sql_comments as strip_trailing_sql_comments,
)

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
    """零依赖词法扫描解析后的顶层单句 SELECT 结构上下文（含原位重写所需分句切片）。"""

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


@dataclass
class ChunkExecutionStats:
    """自适应分块流式执行统计（记录真实截断状态、分块数与回退原因）。"""

    strategy_name: str = ""
    chunked: bool = False
    total_chunks: int = 0
    completed_chunks: int = 0
    total_rows: int = 0
    truncated: bool = False
    fallback_reason: str | None = None


class _TrackedChunkAsyncIterator:
    """附带执行统计 `.stats` 与 `.truncated` 属性的异步行迭代器包装（兼容二元组解包）。"""

    def __init__(self, inner: AsyncIterator[Sequence[Any]], stats: ChunkExecutionStats) -> None:
        self._inner = inner
        self.stats = stats

    @property
    def truncated(self) -> bool:
        return self.stats.truncated

    def __aiter__(self) -> AsyncIterator[Sequence[Any]]:
        return self

    async def __anext__(self) -> Sequence[Any]:
        return await self._inner.__anext__()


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

    # 仅看 FROM 之前投影头：不允许顶层 OVER 窗口关键字、FROM 子查询或 FROM 缺失
    from_pos: int | None = None
    where_tok: _SqlToken | None = None
    order_tok: _SqlToken | None = None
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
                    from_table = nxt.text.strip('`"')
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
) -> PreparedExportSql:
    """准备全量导出 SQL：可选剥离探查型小 LIMIT、识别并保留用户 Top-N 意图、收紧上限并保护隐藏列。"""
    cleaned = _strip_trailing_semicolons(sql)
    eff_sql = cleaned
    if preserve_dynamic_column is not None and eff_sql:
        eff_sql = str(preserve_dynamic_column(eff_sql) or eff_sql)

    ctx = analyze_plain_select(eff_sql)
    hard_limit = max(1, int(max_rows))

    # 启用 Top-N 保护或非 PlainSelect（CTE / GROUP BY / UNION 等）走 safe-sql 通用外层 LIMIT 解析
    if preserve_top_n or not ctx.is_plain_select:
        scan = scan_top_level_order_and_limit(eff_sql)
        if preserve_top_n:
            lim_res = strip_or_preserve_export_limit(eff_sql, user_goal=user_goal)
            if (
                lim_res.limit_mode == "preserved_top_n"
                and lim_res.top_n_limit is not None
                and lim_res.top_n_limit <= hard_limit
            ):
                preserved_sql = _strip_trailing_semicolons(lim_res.sql)
                return PreparedExportSql(
                    sql=preserved_sql,
                    raw_sql=sql,
                    plain_context=ctx,
                    effective_limit=lim_res.top_n_limit,
                    truncated_to_limit=False,
                    limit_stripped=False,
                )

        if not ctx.is_plain_select:
            if (
                strip_sample_limit
                and scan.limit_start is not None
                and scan.offset in (None, 0)
                and scan.limit_count is not None
                and scan.limit_count <= sample_limit_threshold
            ):
                lim_res = strip_or_preserve_export_limit(eff_sql, user_goal="")
                base_sql = strip_trailing_sql_comments(_strip_trailing_semicolons(lim_res.sql)).rstrip()
                return PreparedExportSql(
                    sql=f"{base_sql} LIMIT {hard_limit}",
                    raw_sql=sql,
                    plain_context=ctx,
                    effective_limit=hard_limit,
                    truncated_to_limit=False,
                    limit_stripped=True,
                )
            if scan.limit_start is not None and scan.limit_count is not None and scan.limit_count > hard_limit:
                lim_res = strip_or_preserve_export_limit(eff_sql, user_goal="")
                base_sql = strip_trailing_sql_comments(_strip_trailing_semicolons(lim_res.sql)).rstrip()
                offset_clause = f" OFFSET {scan.offset}" if scan.offset else ""
                return PreparedExportSql(
                    sql=f"{base_sql} LIMIT {hard_limit}{offset_clause}",
                    raw_sql=sql,
                    plain_context=ctx,
                    effective_limit=hard_limit,
                    truncated_to_limit=True,
                    limit_stripped=False,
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


def _sql_quote_str(value: str, *, escape_backslash: bool = True) -> str:
    body = value.replace("\\", "\\\\") if escape_backslash else value
    return "'" + body.replace("'", "''") + "'"


def _strip_outer_parens(text: str) -> str:
    s = text.strip()
    while len(s) >= 2 and s.startswith("(") and s.endswith(")"):
        tokens, balanced = _tokenize_sql(s)
        if not balanced or len(tokens) < 2:
            break
        # 仅当首尾括号互相闭合（中间未提前回到 depth=0）时才剥去最外层冗余括号
        if tokens[0].text == "(" and tokens[-1].text == ")" and all(
            not (t.kind == "symbol" and t.text == ")" and t.depth == 0 and idx < len(tokens) - 1)
            for idx, t in enumerate(tokens)
        ):
            s = s[1:-1].strip()
            continue
        break
    return s


def _split_top_level_and_conjuncts(where_body: str) -> list[tuple[int, int, str]] | None:
    """拆解顶层 `AND` 合取项并识别 `BETWEEN ... AND ...`；若存在顶层 `OR` 则返回 `None`。"""
    tokens, balanced = _tokenize_sql(where_body)
    if not balanced:
        return None
    depth0 = [t for t in tokens if t.depth == 0 and t.kind != "comment"]
    if not depth0:
        return []
    for t in depth0:
        if t.kind == "word" and t.text.upper() == "OR":
            return None

    conjuncts: list[tuple[int, int, str]] = []
    cur_start = depth0[0].start
    cur_last_end = depth0[0].end
    between_pending = False
    for t in depth0:
        if t.kind == "word":
            up = t.text.upper()
            if up == "BETWEEN":
                between_pending = True
                cur_last_end = t.end
                continue
            if up == "AND":
                if between_pending:
                    between_pending = False
                    cur_last_end = t.end
                    continue
                if cur_last_end > cur_start:
                    conjuncts.append((cur_start, cur_last_end, where_body[cur_start:cur_last_end]))
                cur_start = t.end
                cur_last_end = t.end
                continue
        if cur_start == depth0[0].start or t.start >= cur_start:
            if cur_last_end <= cur_start:
                cur_start = t.start
            cur_last_end = t.end
    if cur_last_end > cur_start:
        conjuncts.append((cur_start, cur_last_end, where_body[cur_start:cur_last_end]))
    return conjuncts


def _unwrap_sql_single_quoted(tok: _SqlToken) -> str | None:
    if tok.kind != "string" or not (tok.text.startswith("'") and tok.text.endswith("'")):
        return None
    return tok.text[1:-1].replace("''", "'")


def _extract_date_cond_from_conjunct(conjunct_text: str) -> tuple[str, date | None, date | None, bool] | None:
    """从单个合取表达式解析日期范围条件，返回 `(col, ge_date, le_date, has_time)`。"""
    inner = _strip_outer_parens(conjunct_text)
    tokens, balanced = _tokenize_sql(inner)
    if not balanced:
        return None
    d0 = [t for t in tokens if t.depth == 0 and t.kind != "comment"]
    if not d0 or d0[0].kind != "word" or not _SAFE_QUAL_COL_RE.fullmatch(d0[0].text):
        return None
    col = d0[0].text

    def _parse_lit(tok: _SqlToken) -> tuple[date | None, bool]:
        raw = _unwrap_sql_single_quoted(tok)
        if raw is None:
            return None, False
        parsed = _parse_strict_date_only(raw)
        if parsed is not None:
            return parsed, False
        s = raw.strip()
        if _DATETIME_WITH_TIME_RE.match(s) or ":" in s:
            return None, True
        return None, False

    if (
        len(d0) == 5
        and d0[1].kind == "word"
        and d0[1].text.upper() == "BETWEEN"
        and d0[3].kind == "word"
        and d0[3].text.upper() == "AND"
    ):
        d1, t1 = _parse_lit(d0[2])
        d2, t2 = _parse_lit(d0[4])
        if t1 or t2:
            return col, None, None, True
        if d1 is not None and d2 is not None:
            return col, d1, d2, False
        return None

    if len(d0) == 3 and d0[1].kind == "symbol" and d0[1].text in ("=", ">", "<"):
        d_val, has_time = _parse_lit(d0[2])
        if has_time:
            return col, None, None, True
        if d_val is None:
            return None
        op = d0[1].text
        if op == "=":
            return col, d_val, d_val, False
        if op == ">":
            return col, d_val + timedelta(days=1), None, False
        return col, None, d_val - timedelta(days=1), False

    if (
        len(d0) == 4
        and d0[1].kind == "symbol"
        and d0[1].text in (">", "<")
        and d0[2].kind == "symbol"
        and d0[2].text == "="
        and d0[1].end == d0[2].start
    ):
        d_val, has_time = _parse_lit(d0[3])
        if has_time:
            return col, None, None, True
        if d_val is None:
            return None
        if d0[1].text == ">":
            return col, d_val, None, False
        return col, None, d_val, False

    return None


def _discover_date_bounds(
    where_body: str | None,
    *,
    preferred_col: str | None = None,
) -> tuple[str | None, date | None, date | None, tuple[tuple[int, int], ...], bool]:
    """从 `WHERE` 顶层 `AND` 链发现闭合纯日期范围及其字符偏移，支持自动探测与指定列匹配。"""
    if not where_body:
        return None, None, None, (), False
    conjuncts = _split_top_level_and_conjuncts(where_body)
    if conjuncts is None:
        return None, None, None, (), False

    per_col: dict[str, dict[str, Any]] = {}
    ordered_keys: list[str] = []
    for start, end, text in conjuncts:
        parsed = _extract_date_cond_from_conjunct(text)
        if parsed is None:
            continue
        col, ge_d, le_d, has_time = parsed
        key = col.lower()
        entry = per_col.get(key)
        if entry is None:
            entry = {"col": col, "ge": None, "le": None, "spans": [], "has_time": False}
            per_col[key] = entry
            ordered_keys.append(key)
        if has_time:
            entry["has_time"] = True
        if ge_d is not None:
            entry["ge"] = ge_d if entry["ge"] is None else max(entry["ge"], ge_d)
        if le_d is not None:
            entry["le"] = le_d if entry["le"] is None else min(entry["le"], le_d)
        entry["spans"].append((start, end))

    if preferred_col is not None:
        entry = per_col.get(preferred_col.lower())
        if entry is None:
            return None, None, None, (), False
        if entry["has_time"]:
            return str(entry["col"]), None, None, (), True
        if entry["ge"] is not None and entry["le"] is not None and entry["le"] >= entry["ge"]:
            return str(entry["col"]), entry["ge"], entry["le"], tuple(entry["spans"]), False
        return None, None, None, (), False

    any_has_time = False
    for key in ordered_keys:
        entry = per_col[key]
        if entry["has_time"]:
            any_has_time = True
            continue
        if entry["ge"] is not None and entry["le"] is not None and entry["le"] >= entry["ge"]:
            return str(entry["col"]), entry["ge"], entry["le"], tuple(entry["spans"]), False
    return None, None, None, (), any_has_time


def _rewrite_where_spans(
    ctx: PlainSelectContext,
    *,
    spans: Sequence[tuple[int, int]],
    predicate: str,
) -> str:
    """在顶层 `PlainSelect` 的 `WHERE` 文本中对首个日期谓词原位替换并将冗余匹配折叠为 `1=1`。"""
    assert ctx.where_body is not None and spans
    parts: list[str] = []
    cursor = 0
    for idx, (start, end) in enumerate(sorted(spans)):
        parts.append(ctx.where_body[cursor:start])
        parts.append(f"({predicate})" if idx == 0 else "1=1")
        cursor = end
    parts.append(ctx.where_body[cursor:])
    new_where = "".join(parts)
    safe_prefix = _safe_subquery_fragment(ctx.select_prefix)
    if ctx.order_suffix:
        safe_where = _safe_subquery_fragment(new_where)
        return f"{safe_prefix} WHERE {safe_where} {ctx.order_suffix}"
    return f"{safe_prefix} WHERE {new_where}"


class DateRangeChunkStrategy:
    """纯日期列原位重写 + 原表 `GROUP BY` 真实分布贪心分块策略（彻底消除派生表包装）。"""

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

        disc_col, bound_start, bound_end, matched_spans, has_time = _discover_date_bounds(
            ctx.where_body,
            preferred_col=self._column,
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

        safe_from = _safe_subquery_fragment(ctx.from_clause) if ctx.from_clause else ctx.from_table
        where_clause = f" WHERE {_safe_subquery_fragment(ctx.where_body)}" if ctx.where_body else ""
        # 直接基于原表 FROM/JOIN 与 WHERE 条件按日期列 GROUP BY，避免派生表破坏多表前缀与中文别名
        probe_sql = (
            f"SELECT {target_col} AS _chunk_dt, COUNT(1) AS _chunk_cnt "
            f"FROM {safe_from}{where_clause} "
            f"GROUP BY {target_col} ORDER BY {target_col} LIMIT {self._max_probe_groups + 1}"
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
            # 若真实分桶超过 max_chunks，按最小均分阈值重打包确保块数严格受控
            if len(packed) > max_date_chunks:
                escalated = max(
                    self._target_rows + 1,
                    (sum(bucket_counts.values()) + max_date_chunks - 1) // max_date_chunks,
                )
                packed = _pack_weighted_buckets(items, target_rows_per_chunk=escalated)
                while len(packed) > max_date_chunks and len(packed) >= 2:
                    # 合并行数最少的一对相邻分组，消除极端长尾超限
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
                    else _inject_where_predicate(base, pred, ctx=ctx)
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
                else _inject_where_predicate(base, null_pred, ctx=ctx)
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


class KeyPrefixBucketChunkStrategy:
    """两段式 NULL/空串隔离与 `IN (...)` 参数化键前缀分桶策略（彻底消除哨兵文本碰撞）。"""

    name = "key_prefix_bucket"

    def __init__(
        self,
        column: str,
        *,
        prefix_length: int = 6,
        cast_type: str | None = "STRING",
        null_sentinel: str = "__NULL__",
        null_label: str = "空值组",
        merge_empty_with_null: bool = True,
        escape_backslash: bool = False,
        target_rows_per_chunk: int = 50_000,
        max_buckets: int = 128,
        min_rows_to_chunk: int = 2_000,
        allow_joins: bool = False,
    ) -> None:
        col = str(column or "").strip()
        if not _SAFE_QUAL_COL_RE.fullmatch(col):
            raise ValueError(f"非法的分桶列名: {column!r}")
        ct: str | None = None
        if cast_type is not None:
            raw_ct = str(cast_type).strip()
            if raw_ct:
                if not _SAFE_CAST_TYPE_RE.fullmatch(raw_ct):
                    raise ValueError(f"非法的 SQL CAST 目标类型: {cast_type!r}")
                ct = raw_ct
        # 保留 null_sentinel 仅为兼容老 2 列测试 mock 解析，不再写入 SQL 哨兵字面量
        self._null_sentinel = null_sentinel
        self._column = col
        self._prefix_length = max(1, int(prefix_length))
        self._cast_type = ct
        self._null_label = str(null_label or "空值组")
        self._merge_empty_with_null = bool(merge_empty_with_null)
        self._escape_backslash = bool(escape_backslash)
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
        cast_expr = f"CAST({self._column} AS {self._cast_type})" if self._cast_type else self._column
        empty_expr = (
            f"({self._column} IS NULL OR {cast_expr} = '')"
            if self._merge_empty_with_null
            else f"{self._column} IS NULL"
        )
        safe_from = _safe_subquery_fragment(ctx.from_clause) if ctx.from_clause else ctx.from_table
        where_clause = f" WHERE {_safe_subquery_fragment(ctx.where_body)}" if ctx.where_body else ""
        # 使用独立 _is_empty 标志列替代字符串哨兵，真实前缀等于 "__NULL__" 时零碰撞；保留 GROUP BY bucket_key 顺序
        probe_sql = (
            f"SELECT CASE WHEN {empty_expr} THEN 1 ELSE 0 END AS _is_empty, "
            f"CASE WHEN {empty_expr} THEN '' ELSE SUBSTR({cast_expr}, 1, {self._prefix_length}) END AS bucket_key, "
            f"COUNT(1) AS cnt "
            f"FROM {safe_from}{where_clause} "
            f"GROUP BY bucket_key, _is_empty ORDER BY _is_empty, bucket_key LIMIT {self._max_buckets + 1}"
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
                # 兼容老 2 列 (bucket_key, cnt) mock 返回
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
        sub_expr = f"SUBSTR({cast_expr}, 1, {self._prefix_length})"
        for idx, grp in enumerate(packed, start=1):
            in_vals = ", ".join(_sql_quote_str(it[1], escape_backslash=self._escape_backslash) for it in grp)
            combined_pred = f"{sub_expr} IN ({in_vals})"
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
        if empty_rows_cnt > 0:
            chunks.append(
                ExportChunkSpec(
                    chunk_id="prefix_empty",
                    label=self._null_label,
                    where_predicate=empty_expr,
                    sql=_inject_where_predicate(base, empty_expr, ctx=ctx),
                    estimated_rows=empty_rows_cnt,
                )
            )
        return ChunkProbePlan(chunks=tuple(chunks), strategy_name=self.name)


class ChainedChunkStrategy:
    """多策略优先级链：按序探测候选分块策略，首个产生活跃分块即命中，空探测/类型不匹配自动顺序回退。"""

    def __init__(self, strategies: Sequence[ExportChunkStrategy], *, name: str = "chained") -> None:
        self._strategies = tuple(strategies)
        self.name = name

    async def plan_chunks(
        self,
        prepared: PreparedExportSql,
        *,
        probe_query: SimpleProbeFn,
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
            if plan.fallback_reason == "BELOW_MIN_ROWS":
                return plan
        return last_plan or ChunkProbePlan(
            chunks=(),
            strategy_name=self.name,
            fallback_reason="ALL_STRATEGIES_SKIPPED",
        )


async def _maybe_await(res: Any) -> Any:
    if inspect.isawaitable(res):
        return await res
    return res


async def stream_chunked_export_rows(
    prepared: PreparedExportSql,
    *,
    strategy: ExportChunkStrategy | None,
    execute_chunk_query: ChunkQueryFn,
    max_rows: int = 1_000_000,
    max_chunk_retries: int = 1,
    credential_provider: CredentialProvider | None = None,
    is_cancelled: Callable[[], Awaitable[bool]] | None = None,
    on_stats: Callable[[ChunkExecutionStats], Awaitable[None] | None] | None = None,
    on_chunk_complete: Callable[[int, int, ExportChunkSpec | None], Awaitable[None] | None] | None = None,
) -> tuple[list[str], AsyncIterator[Sequence[Any]]]:
    """自适应分块流式执行器：探测失败安全退回单流，校验 CHUNK_SCHEMA_DRIFT、防重行重试与截断保真。"""

    async def _check_cancel() -> None:
        if is_cancelled is not None and await is_cancelled():
            raise asyncio.CancelledError("分块导出任务已取消")

    async def _get_cred() -> Any:
        if credential_provider is None:
            return None
        return await _maybe_await(credential_provider())

    async def _probe(probe_sql: str) -> Sequence[Mapping[str, Any]] | tuple[Sequence[str], Sequence[Sequence[Any]]]:
        cred = await _get_cred()
        res = await _maybe_await(execute_chunk_query(probe_sql, cred))
        if isinstance(res, tuple):
            return (list(res[0]), list(res[1]))
        return list(res)

    await _check_cancel()

    plan: ChunkProbePlan | None = None
    if strategy is not None and prepared.plain_context.is_plain_select:
        try:
            plan = await strategy.plan_chunks(prepared, probe_query=_probe)
        except Exception:
            plan = ChunkProbePlan(chunks=(), strategy_name=strategy.name, fallback_reason="PROBE_ERROR")

    chunk_specs: list[ExportChunkSpec | None]
    if plan is not None and plan.chunks and not plan.probe_truncated:
        chunk_specs = list(plan.chunks)
        exec_sqls = [c.sql for c in plan.chunks]
        stats = ChunkExecutionStats(
            strategy_name=plan.strategy_name or (strategy.name if strategy is not None else "chunked"),
            chunked=True,
            total_chunks=len(exec_sqls),
            truncated=prepared.truncated_to_limit,
        )
    else:
        chunk_specs = [None]
        exec_sqls = [prepared.sql]
        fallback_strategy_name = (
            plan.strategy_name
            if plan is not None
            else (strategy.name if strategy is not None else "single_stream")
        )
        stats = ChunkExecutionStats(
            strategy_name=fallback_strategy_name,
            chunked=False,
            total_chunks=1,
            truncated=prepared.truncated_to_limit,
            fallback_reason=plan.fallback_reason if plan is not None else None,
        )

    async def _run_single_sql(sql_str: str) -> tuple[list[str], Sequence[Sequence[Any]] | AsyncIterator[Sequence[Any]]]:
        cred = await _get_cred()
        res = await _maybe_await(execute_chunk_query(sql_str, cred))
        if isinstance(res, tuple) and len(res) == 2 and not isinstance(res[0], Mapping):
            cols = [str(c) for c in res[0]]
            return cols, res[1]
        cols, rows = _extract_rows_from_probe(res)
        return cols, rows

    async def _fetch_chunk_with_retry(
        sql_str: str,
    ) -> tuple[list[str], Sequence[Sequence[Any]] | AsyncIterator[Sequence[Any]]]:
        attempt = 0
        while True:
            try:
                return await _run_single_sql(sql_str)
            except CoreError:
                raise
            except Exception:
                if attempt >= max(0, int(max_chunk_retries)):
                    raise
                attempt += 1

    # 首块前检查取消；若前面分块返回 0 行且无表头，推进至首个返回有效列头的分块以免丢失表头
    start_chunk_idx = 0
    first_cols: list[str] = []
    first_iter: Sequence[Sequence[Any]] | AsyncIterator[Sequence[Any]] = ()
    buffered_first_rows: list[Sequence[Any]] = []
    while start_chunk_idx < len(exec_sqls):
        await _check_cancel()
        cols_candidate, iter_candidate = await _fetch_chunk_with_retry(exec_sqls[start_chunk_idx])
        if cols_candidate:
            first_cols = cols_candidate
            first_iter = iter_candidate
            break
        # 列头为空时检查是否真有行（避免误跳过非空数据）；若确实 0 行则记完成并继续探查下一分块
        drained: list[Sequence[Any]] = []
        if hasattr(iter_candidate, "__aiter__"):
            async for row in iter_candidate:
                drained.append(row)
        else:
            for row in iter_candidate:
                drained.append(row)
        if drained:
            buffered_first_rows = drained
            first_iter = ()
            break
        stats.completed_chunks += 1
        if on_chunk_complete is not None:
            await _maybe_await(on_chunk_complete(start_chunk_idx, stats.completed_chunks, chunk_specs[start_chunk_idx]))
        start_chunk_idx += 1

    async def _merged_rows() -> AsyncIterator[Sequence[Any]]:
        emitted_total = 0
        limit_cap = max(1, int(max_rows))
        if prepared.effective_limit is not None:
            limit_cap = min(limit_cap, max(1, int(prepared.effective_limit)))
        expected_norm = [c.strip() for c in first_cols]

        if buffered_first_rows:
            for row in buffered_first_rows:
                if emitted_total >= limit_cap:
                    stats.truncated = True
                    if on_stats is not None:
                        await _maybe_await(on_stats(stats))
                    return
                emitted_total += 1
                stats.total_rows = emitted_total
                yield row

        for chunk_idx in range(start_chunk_idx, len(exec_sqls)):
            chunk_sql = exec_sqls[chunk_idx]
            if emitted_total >= limit_cap:
                # 若上一分块恰好踩满 limit_cap，向后续分块续探至多 1 行确认是否真实存在超限数据
                for rem_idx in range(chunk_idx, len(exec_sqls)):
                    await _check_cancel()
                    if rem_idx == start_chunk_idx and not buffered_first_rows:
                        rem_src: Sequence[Sequence[Any]] | AsyncIterator[Sequence[Any]] = first_iter
                    else:
                        _, rem_src = await _fetch_chunk_with_retry(exec_sqls[rem_idx])
                    peek_more = False
                    if hasattr(rem_src, "__aiter__"):
                        async for _ in rem_src:
                            peek_more = True
                            break
                    else:
                        for _ in rem_src:
                            peek_more = True
                            break
                    if peek_more:
                        stats.truncated = True
                        break
                break
            await _check_cancel()

            attempt = 0
            while True:
                chunk_wrote_any = False
                try:
                    if chunk_idx == start_chunk_idx and attempt == 0:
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
                                stats.truncated = True
                                if on_stats is not None:
                                    await _maybe_await(on_stats(stats))
                                return
                            chunk_wrote_any = True
                            emitted_total += 1
                            stats.total_rows = emitted_total
                            yield row
                    else:
                        for row in row_src:
                            if emitted_total >= limit_cap:
                                stats.truncated = True
                                if on_stats is not None:
                                    await _maybe_await(on_stats(stats))
                                return
                            chunk_wrote_any = True
                            emitted_total += 1
                            stats.total_rows = emitted_total
                            yield row
                    stats.completed_chunks += 1
                    if on_chunk_complete is not None:
                        await _maybe_await(on_chunk_complete(chunk_idx, stats.completed_chunks, chunk_specs[chunk_idx]))
                    break
                except CoreError:
                    raise
                except Exception:
                    # 一旦该分块已产出至少一行（chunk_wrote_any=True），严禁重试以防止 Excel 出现重复行
                    if chunk_wrote_any or attempt >= max(0, int(max_chunk_retries)):
                        raise
                    attempt += 1

        if on_stats is not None:
            await _maybe_await(on_stats(stats))

    return first_cols, _TrackedChunkAsyncIterator(_merged_rows(), stats)


__all__ = [
    "PLAIN_SELECT_FORBIDDEN_KEYWORDS",
    "ChainedChunkStrategy",
    "ChunkExecutionStats",
    "ChunkProbePlan",
    "ChunkQueryFn",
    "CredentialProvider",
    "DateRangeChunkStrategy",
    "ExportChunkSpec",
    "ExportChunkStrategy",
    "ExportLimitResult",
    "KeyPrefixBucketChunkStrategy",
    "PlainSelectContext",
    "PreparedExportSql",
    "PreserveDynamicColumnFn",
    "SimpleProbeFn",
    "TopLevelLimitScan",
    "analyze_plain_select",
    "prepare_export_sql",
    "scan_top_level_order_and_limit",
    "stream_chunked_export_rows",
    "strip_or_preserve_export_limit",
    "strip_trailing_sql_comments",
]