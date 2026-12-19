"""零依赖 SQL 词法分词、PlainSelect 解析、DATE 边界重写与导出硬上限规范化。"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Literal

from tidaltolabs.safe_sql import scan_top_level_order_and_limit, strip_trailing_sql_comments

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

_SAFE_QUAL_COL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_WITH_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}")

PreserveDynamicColumnFn = Callable[[str], str]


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


@dataclass(frozen=True)
class _SqlToken:
    kind: Literal["word", "symbol", "string", "comment"]
    text: str
    start: int
    end: int
    depth: int


def _tokenize_sql(sql: str, *, escape_backslash: bool = False) -> tuple[list[_SqlToken], bool]:
    """引号转义感知的轻量 SQL 分词器：按方言 `escape_backslash` 处理 `\\'` 与 `''`、`--`/`/* */` 注释。"""
    tokens: list[_SqlToken] = []
    n = len(sql)
    i = 0
    depth = 0
    while i < n:
        ch = sql[i]
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            end = sql.find("\n", i + 2)
            end = n if end == -1 else end + 1
            tokens.append(_SqlToken("comment", sql[i:end], i, end, depth))
            i = end
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            end = n if end == -1 else end + 2
            tokens.append(_SqlToken("comment", sql[i:end], i, end, depth))
            i = end
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            j = i + 1
            closed = False
            while j < n:
                cur = sql[j]
                if escape_backslash and cur == "\\" and quote != "`":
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


def _strip_trailing_semicolons(sql: str, *, escape_backslash: bool = False) -> str:
    """按方言 `escape_backslash` 剥离末尾注释与尾随分号，避免误截字符串内 `--` 及 `SELECT ...; -- comment` 误判。"""
    text = (sql or "").strip()
    if not text:
        return ""
    tokens, balanced = _tokenize_sql(text, escape_backslash=escape_backslash)
    if not balanced or not tokens:
        # 兜底仅去末尾裸分号
        while text.endswith(";"):
            text = text[:-1].rstrip()
        return text
    end_idx = len(tokens)
    while end_idx > 0:
        tok = tokens[end_idx - 1]
        if tok.kind == "comment" or (tok.depth == 0 and tok.kind == "symbol" and tok.text == ";"):
            end_idx -= 1
            continue
        break
    if end_idx == 0:
        return ""
    return text[: tokens[end_idx - 1].end].rstrip()


def analyze_plain_select(
    sql: str,
    *,
    escape_backslash: bool | None = None,
    dialect: str | SqlDialectAdapter | None = None,
) -> PlainSelectContext:
    """以严格词法状态机分析单句顶层 `SELECT` 结构并提取尾部外层 `LIMIT/OFFSET`。

    `escape_backslash` 未显式传入时按 `dialect` 取方言默认值；均未传入时按标准 ANSI（`False`）解析。
    """
    eff_escape_bs = (
        bool(escape_backslash)
        if escape_backslash is not None
        else (resolve_dialect_adapter(dialect).escape_backslash if dialect is not None else False)
    )
    cleaned = _strip_trailing_semicolons(sql, escape_backslash=eff_escape_bs)
    if not cleaned:
        return PlainSelectContext(is_plain_select=False, reason="EMPTY_SQL")

    tokens, balanced = _tokenize_sql(cleaned, escape_backslash=eff_escape_bs)
    if not balanced:
        return PlainSelectContext(is_plain_select=False, reason="UNBALANCED_SQL")

    depth0 = [t for t in tokens if t.depth == 0 and t.kind != "comment"]
    if not depth0:
        return PlainSelectContext(is_plain_select=False, reason="EMPTY_SQL")
    if any(t.kind == "symbol" and t.text == ";" for t in depth0):
        return PlainSelectContext(is_plain_select=False, reason="MULTIPLE_STATEMENTS")
    if depth0[0].kind != "word" or depth0[0].text.upper() != "SELECT":
        return PlainSelectContext(is_plain_select=False, reason="NOT_PLAIN_SELECT")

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
        if len(tail) == 1 and tail[0].kind == "word" and tail[0].text.isdigit():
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
    for t in body_tokens:
        if t.kind == "word":
            up = t.text.upper()
            if up in PLAIN_SELECT_FORBIDDEN_KEYWORDS:
                return PlainSelectContext(is_plain_select=False, reason=f"FORBIDDEN_KEYWORD_{up}")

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
    intent_policy: ExportIntentPolicy | None = None,
) -> PreparedExportSql:
    """准备全量导出 SQL：智能保留 Top-N、剥离探查小 LIMIT，对非 PlainSelect 自动补硬上限包裹。"""
    eff_dialect = dialect if dialect is not None else (intent_policy.dialect if intent_policy else None)
    adapter = resolve_dialect_adapter(eff_dialect)
    cleaned = _strip_trailing_semicolons(sql, escape_backslash=adapter.escape_backslash)
    eff_sql = cleaned
    if preserve_dynamic_column is not None and eff_sql:
        eff_sql = str(preserve_dynamic_column(eff_sql) or eff_sql)

    ctx = analyze_plain_select(eff_sql, escape_backslash=adapter.escape_backslash)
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
                preserved_sql = _strip_trailing_semicolons(lim_res.sql, escape_backslash=adapter.escape_backslash)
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
                base_sql = strip_trailing_sql_comments(
                    _strip_trailing_semicolons(lim_res.sql, escape_backslash=adapter.escape_backslash),
                    dialect=adapter.safe_sql_dialect,
                ).rstrip()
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
                base_sql = strip_trailing_sql_comments(
                    _strip_trailing_semicolons(lim_res.sql, escape_backslash=adapter.escape_backslash),
                    dialect=adapter.safe_sql_dialect,
                ).rstrip()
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


def _safe_subquery_fragment(sql_fragment: str, *, escape_backslash: bool = False) -> str:
    """若 SQL 片段末尾紧跟无换行单行 `--` 注释，补 `\n` 防止外包括号或拼接被吞入注释。"""
    tokens, _ = _tokenize_sql(sql_fragment, escape_backslash=escape_backslash)
    if tokens and tokens[-1].kind == "comment" and tokens[-1].text.startswith("--") and not sql_fragment.endswith("\n"):
        return f"{sql_fragment}\n"
    return sql_fragment


def _inject_where_predicate(
    base_sql_wo_limit: str, predicate: str, *, ctx: PlainSelectContext, escape_backslash: bool = False
) -> str:
    """向顶层 PlainSelect 安全追加 `AND (...)` / `WHERE (...)` 谓词并包裹 `base` 过滤条件。"""
    tokens, _ = _tokenize_sql(base_sql_wo_limit, escape_backslash=escape_backslash)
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
        existing_cond = _safe_subquery_fragment(head[where_tok.end :].strip(), escape_backslash=escape_backslash)
        return f"{prefix} ({existing_cond}) AND ({predicate}){tail}"
    _ = ctx
    safe_head = _safe_subquery_fragment(head, escape_backslash=escape_backslash)
    return f"{safe_head} WHERE ({predicate}){tail}"


def _parse_strict_date_only(value: Any) -> date | None:
    """严格解析纯日期边界：若检测到 DATETIME（含时分秒），返回 `None` 拒绝按天切片防漏行。"""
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


def _strip_outer_parens(text: str, *, escape_backslash: bool = False) -> str:
    s = text.strip()
    while len(s) >= 2 and s.startswith("(") and s.endswith(")"):
        tokens, balanced = _tokenize_sql(s, escape_backslash=escape_backslash)
        if not balanced or len(tokens) < 2:
            break
        if tokens[0].text == "(" and tokens[-1].text == ")" and all(
            not (t.kind == "symbol" and t.text == ")" and t.depth == 0 and idx < len(tokens) - 1)
            for idx, t in enumerate(tokens)
        ):
            s = s[1:-1].strip()
            continue
        break
    return s


def _split_top_level_and_conjuncts(
    where_body: str, *, escape_backslash: bool = False
) -> list[tuple[int, int, str]] | None:
    """拆解顶层 `AND` 合取项并识别 `BETWEEN ... AND ...`；若存在顶层 `OR` 则返回 `None`。"""
    tokens, balanced = _tokenize_sql(where_body, escape_backslash=escape_backslash)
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


def _extract_date_cond_from_conjunct(
    conjunct_text: str, *, escape_backslash: bool = False
) -> tuple[str, date | None, date | None, bool] | None:
    """从单个合取表达式解析日期范围条件，返回 `(col, ge_date, le_date, has_time)`。"""
    inner = _strip_outer_parens(conjunct_text, escape_backslash=escape_backslash)
    tokens, balanced = _tokenize_sql(inner, escape_backslash=escape_backslash)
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
    where_body: str | None, *, preferred_col: str | None = None, escape_backslash: bool = False
) -> tuple[str | None, date | None, date | None, tuple[tuple[int, int], ...], bool]:
    """从 `WHERE` 顶层 `AND` 链发现闭合纯日期范围及其字符偏移。"""
    if not where_body:
        return None, None, None, (), False
    conjuncts = _split_top_level_and_conjuncts(where_body, escape_backslash=escape_backslash)
    if conjuncts is None:
        return None, None, None, (), False

    per_col: dict[str, dict[str, Any]] = {}
    ordered_keys: list[str] = []
    for start, end, text in conjuncts:
        parsed = _extract_date_cond_from_conjunct(text, escape_backslash=escape_backslash)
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
    safe_prefix = _safe_subquery_fragment(ctx.select_prefix, escape_backslash=ctx.escape_backslash)
    if ctx.order_suffix:
        safe_where = _safe_subquery_fragment(new_where, escape_backslash=ctx.escape_backslash)
        return f"{safe_prefix} WHERE {safe_where} {ctx.order_suffix}"
    return f"{safe_prefix} WHERE {new_where}"


__all__ = [
    "PLAIN_SELECT_FORBIDDEN_KEYWORDS",
    "PlainSelectContext",
    "PreparedExportSql",
    "PreserveDynamicColumnFn",
    "analyze_plain_select",
    "prepare_export_sql",
]
