"""基于 `safe_sql.iter_sql_tokens` 的词法深度适配、日期范围发现与 WHERE 谓词安全重写工具。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal

from tidaltolabs.safe_sql import SqlToken, iter_sql_tokens

_SAFE_QUAL_COL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?$")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_WITH_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}")
_DOLLAR_TAG_RE = re.compile(r"^\$[A-Za-z_][A-Za-z0-9_]*\$|^\$\$")
_PG_ESCAPE_DIALECTS = frozenset({"postgres", "postgresql", "pg", "duckdb"})
_BACKSLASH_DIALECTS = frozenset({"mysql", "starrocks", "sr", "doris"})


@dataclass(frozen=True, slots=True)
class _DepthToken:
    """基于 `safe_sql.SqlToken` 附加括号深度的解析视图。"""

    kind: Literal["word", "symbol", "string", "comment"]
    text: str
    start: int
    end: int
    depth: int
    source_kind: str = ""


def _is_quoted_closed(text: str, quote: str, close_quote: str, *, allow_backslash: bool) -> bool:
    """判定单趟词法切分出的引号字面量/标识符是否正常闭合（处理双写转义与可选反斜杠转义）。"""
    n = len(text)
    if n < 2 or not text.startswith(quote):
        return False
    j = 1
    while j < n:
        cur = text[j]
        if allow_backslash and cur == "\\":
            j += 2
            continue
        if cur == close_quote:
            if j + 1 < n and text[j + 1] == close_quote:
                j += 2
                continue
            return j == n - 1
        j += 1
    return False


def _is_sql_token_closed(
    tok: SqlToken,
    *,
    sql: str,
    dialect: str,
    escape_backslash: bool,
) -> bool:
    """检测 `iter_sql_tokens` 产出的字符串/标识符/美元引号是否完整闭合。"""
    txt = tok.text
    if tok.kind == "string":
        eff_bs = escape_backslash
        if not eff_bs and dialect in _PG_ESCAPE_DIALECTS and tok.start > 0 and sql[tok.start - 1] in ("e", "E"):
            if tok.start == 1 or not (sql[tok.start - 2].isalnum() or sql[tok.start - 2] == "_"):
                eff_bs = True
        return _is_quoted_closed(txt, "'", "'", allow_backslash=eff_bs)
    if tok.kind == "ident":
        if txt.startswith('"'):
            return _is_quoted_closed(txt, '"', '"', allow_backslash=False)
        if txt.startswith("`"):
            return _is_quoted_closed(txt, "`", "`", allow_backslash=False)
        if txt.startswith("["):
            return _is_quoted_closed(txt, "[", "]", allow_backslash=False)
        return False
    if tok.kind == "dollar_string":
        m = _DOLLAR_TAG_RE.match(txt)
        if m is None:
            return False
        tag = m.group(0)
        return len(txt) >= 2 * len(tag) and txt.endswith(tag)
    return True


def _resolve_lex_dialect(dialect: str | None, escape_backslash: bool | None) -> tuple[str, bool]:
    """统一解析传给 `iter_sql_tokens` 的方言名与反斜杠转义开关。"""
    norm_dialect = (dialect or "ansi").strip().lower() or "ansi"
    if escape_backslash is not None:
        return norm_dialect, bool(escape_backslash)
    return norm_dialect, norm_dialect in _BACKSLASH_DIALECTS


def _lex_sql(
    sql: str,
    *,
    escape_backslash: bool | None = None,
    dialect: str | None = None,
) -> tuple[list[_DepthToken], bool]:
    """复用 `safe_sql.iter_sql_tokens` 生成带括号深度与点号合并的 token 列表。

    返回值 `(tokens, balanced)`：当括号不配对或引号/美元引号未闭合时 `balanced=False`。
    """
    eff_dialect, eff_bs = _resolve_lex_dialect(dialect, escape_backslash)
    raw_tokens = list(
        iter_sql_tokens(
            sql,
            dialect=eff_dialect,
            backslash_escape=eff_bs if escape_backslash is not None else None,
        )
    )
    out: list[_DepthToken] = []
    depth = 0
    pending_dot: _DepthToken | None = None

    def _flush_dot() -> None:
        nonlocal pending_dot
        if pending_dot is not None:
            out.append(pending_dot)
            pending_dot = None

    for tok in raw_tokens:
        if tok.kind == "whitespace":
            _flush_dot()
            continue
        if not _is_sql_token_closed(tok, sql=sql, dialect=eff_dialect, escape_backslash=eff_bs):
            return out, False
        if tok.kind in {"line_comment", "block_comment"}:
            _flush_dot()
            out.append(_DepthToken("comment", tok.text, tok.start, tok.end, depth, tok.kind))
            continue
        if tok.kind == "lparen":
            _flush_dot()
            out.append(_DepthToken("symbol", "(", tok.start, tok.end, depth, tok.kind))
            depth += 1
            continue
        if tok.kind == "rparen":
            _flush_dot()
            depth -= 1
            if depth < 0:
                return out, False
            out.append(_DepthToken("symbol", ")", tok.start, tok.end, depth, tok.kind))
            continue
        if tok.kind == "other" and tok.text == ".":
            if out and out[-1].kind == "word" and out[-1].end == tok.start:
                pending_dot = _DepthToken("symbol", ".", tok.start, tok.end, depth, tok.kind)
                continue
            _flush_dot()
            out.append(_DepthToken("symbol", ".", tok.start, tok.end, depth, tok.kind))
            continue
        if pending_dot is not None and tok.kind in {"word", "ident"} and pending_dot.end == tok.start:
            prev = out.pop()
            merged_text = sql[prev.start : tok.end]
            out.append(_DepthToken("word", merged_text, prev.start, tok.end, depth, "qualified_word"))
            pending_dot = None
            continue
        _flush_dot()
        if tok.kind in {"word", "number"}:
            out.append(_DepthToken("word", tok.text, tok.start, tok.end, depth, tok.kind))
        elif tok.kind in {"string", "ident", "dollar_string"}:
            out.append(_DepthToken("string", tok.text, tok.start, tok.end, depth, tok.kind))
        else:
            out.append(_DepthToken("symbol", tok.text, tok.start, tok.end, depth, tok.kind))

    _flush_dot()
    return out, depth == 0


def _strip_trailing_semicolons(
    sql: str,
    *,
    escape_backslash: bool = False,
    dialect: str | None = None,
) -> str:
    """按方言剥离末尾注释与尾随分号，避免误截字符串内 `--` 及 `SELECT ...; -- comment` 误判。"""
    text = (sql or "").strip()
    if not text:
        return ""
    tokens, balanced = _lex_sql(text, escape_backslash=escape_backslash, dialect=dialect)
    if not balanced or not tokens:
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


def _safe_subquery_fragment(
    sql_fragment: str,
    *,
    escape_backslash: bool = False,
    dialect: str | None = None,
) -> str:
    """若 SQL 片段末尾紧跟无换行单行注释（`--` 或方言 `#`），补 `\n` 防外包括号或拼接被吞入注释。"""
    tokens, _ = _lex_sql(sql_fragment, escape_backslash=escape_backslash, dialect=dialect)
    if (
        tokens
        and tokens[-1].kind == "comment"
        and tokens[-1].source_kind == "line_comment"
        and not sql_fragment.endswith("\n")
    ):
        return f"{sql_fragment}\n"
    return sql_fragment


def _inject_where_predicate(
    base_sql_wo_limit: str,
    predicate: str,
    *,
    ctx: Any,
    escape_backslash: bool = False,
    dialect: str | None = None,
) -> str:
    """向顶层 PlainSelect 安全追加 `AND (...)` / `WHERE (...)` 谓词并包裹既有过滤条件。"""
    tokens, _ = _lex_sql(base_sql_wo_limit, escape_backslash=escape_backslash, dialect=dialect)
    depth0 = [t for t in tokens if t.depth == 0 and t.kind != "comment"]
    where_tok: _DepthToken | None = None
    order_tok: _DepthToken | None = None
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
        existing_cond = _safe_subquery_fragment(
            head[where_tok.end :].strip(),
            escape_backslash=escape_backslash,
            dialect=dialect,
        )
        return f"{prefix} ({existing_cond}) AND ({predicate}){tail}"
    _ = ctx
    safe_head = _safe_subquery_fragment(head, escape_backslash=escape_backslash, dialect=dialect)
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


def _strip_outer_parens(text: str, *, escape_backslash: bool = False, dialect: str | None = None) -> str:
    s = text.strip()
    while len(s) >= 2 and s.startswith("(") and s.endswith(")"):
        tokens, balanced = _lex_sql(s, escape_backslash=escape_backslash, dialect=dialect)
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
    where_body: str,
    *,
    escape_backslash: bool = False,
    dialect: str | None = None,
) -> list[tuple[int, int, str]] | None:
    """拆解顶层 `AND` 合取项并识别 `BETWEEN ... AND ...`；若存在顶层 `OR` 则返回 `None`。"""
    tokens, balanced = _lex_sql(where_body, escape_backslash=escape_backslash, dialect=dialect)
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


def _unwrap_sql_single_quoted(tok: _DepthToken) -> str | None:
    if tok.kind != "string" or not (tok.text.startswith("'") and tok.text.endswith("'")):
        return None
    return tok.text[1:-1].replace("''", "'")


def _extract_date_cond_from_conjunct(
    conjunct_text: str,
    *,
    escape_backslash: bool = False,
    dialect: str | None = None,
) -> tuple[str, date | None, date | None, bool] | None:
    """从单个合取表达式解析日期范围条件，返回 `(col, ge_date, le_date, has_time)`。"""
    inner = _strip_outer_parens(conjunct_text, escape_backslash=escape_backslash, dialect=dialect)
    tokens, balanced = _lex_sql(inner, escape_backslash=escape_backslash, dialect=dialect)
    if not balanced:
        return None
    d0 = [t for t in tokens if t.depth == 0 and t.kind != "comment"]
    if not d0 or d0[0].kind != "word" or not _SAFE_QUAL_COL_RE.fullmatch(d0[0].text):
        return None
    col = d0[0].text

    def _parse_lit(tok: _DepthToken) -> tuple[date | None, bool]:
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
    escape_backslash: bool = False,
    dialect: str | None = None,
) -> tuple[str | None, date | None, date | None, tuple[tuple[int, int], ...], bool]:
    """从 `WHERE` 顶层 `AND` 链发现闭合纯日期范围及其字符偏移。"""
    if not where_body:
        return None, None, None, (), False
    conjuncts = _split_top_level_and_conjuncts(
        where_body,
        escape_backslash=escape_backslash,
        dialect=dialect,
    )
    if conjuncts is None:
        return None, None, None, (), False

    per_col: dict[str, dict[str, Any]] = {}
    ordered_keys: list[str] = []
    for start, end, text in conjuncts:
        parsed = _extract_date_cond_from_conjunct(text, escape_backslash=escape_backslash, dialect=dialect)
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
    ctx: Any,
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
    "_DepthToken",
    "_discover_date_bounds",
    "_inject_where_predicate",
    "_lex_sql",
    "_pack_weighted_buckets",
    "_parse_strict_date_only",
    "_rewrite_where_spans",
    "_safe_subquery_fragment",
    "_strip_trailing_semicolons",
]
