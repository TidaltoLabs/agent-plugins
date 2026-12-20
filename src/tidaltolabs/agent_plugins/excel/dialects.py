"""7 种 SQL 方言适配器协议与数据驱动内置实现（基于 `safe_sql.iter_sql_tokens` 词法扫描）。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from tidaltolabs.safe_sql import SqlToken, iter_sql_tokens, strip_trailing_sql_comments

_SAFE_CAST_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\(\s*\d+(?:\s*,\s*\d+)?\s*\))?$")
_IDENT_SIMPLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SET_OP_KEYWORDS = frozenset({"UNION", "INTERSECT", "EXCEPT"})
_SELECT_END_KEYWORDS = frozenset({"FROM", "INTO", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "OFFSET", "FETCH"})


def _has_embedded_semicolon(sql: str, *, escape_backslash: bool = False, dialect: str = "ansi") -> bool:
    """基于 `safe_sql.iter_sql_tokens` 单趟检测顶层（深度 0）是否存在内嵌分号。"""
    depth = 0
    for tok in iter_sql_tokens(sql, dialect=dialect, backslash_escape=escape_backslash):
        if tok.kind == "lparen":
            depth += 1
        elif tok.kind == "rparen" and depth > 0:
            depth -= 1
        elif tok.kind == "semicolon" and depth == 0:
            return True
    return False


_NON_ALIAS_TRAILING_KEYWORDS = frozenset(
    {"END", "NULL", "TRUE", "FALSE", "UNKNOWN", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP"}
)


def _strip_alias_quotes(text: str) -> str:
    return text.strip("`'\"[]")


def _has_top_level_wildcard_star(item_tokens: list[SqlToken]) -> bool:
    """仅识别真正的通配符投影（`*`、`t.*`、`db.t.*`），不误伤 `a.amt * 2` 或 `COUNT(*)`。"""
    depth = 0
    for idx, tok in enumerate(item_tokens):
        if tok.kind == "lparen":
            depth += 1
        elif tok.kind == "rparen":
            depth = max(0, depth - 1)
        elif depth == 0 and tok.kind == "other" and tok.text == "*":
            if len(item_tokens) == 1:
                return True
            if (
                idx == len(item_tokens) - 1
                and idx >= 1
                and item_tokens[idx - 1].kind == "other"
                and item_tokens[idx - 1].text == "."
            ):
                return True
    return False


def _extract_projection_output_name(item_tokens: list[SqlToken]) -> str | None:
    """从单个顶层 SELECT 投影项的 token 列表推断有效输出列名（无法唯一推断时返回 None）。"""
    if not item_tokens or _has_top_level_wildcard_star(item_tokens):
        return None
    # 显式 `AS alias`（兼容裸词、反引号/双引号/方括号标识符与单引号字符串别名）
    if len(item_tokens) >= 2 and item_tokens[-2].kind == "word" and item_tokens[-2].text.upper() == "AS":
        last = item_tokens[-1]
        if last.kind in {"word", "ident", "string"}:
            return _strip_alias_quotes(last.text)
    # 尾随裸标识符 / 限定列名（排除 CASE ... END、IS NULL、IS TRUE/FALSE 等表达式关键字）
    last = item_tokens[-1]
    if last.kind in {"word", "ident"}:
        if last.kind == "word" and last.text.upper() in _NON_ALIAS_TRAILING_KEYWORDS:
            return None
        if len(item_tokens) == 1:
            return _strip_alias_quotes(last.text)
        prev = item_tokens[-2]
        if prev.kind == "other" and prev.text == ".":
            return _strip_alias_quotes(last.text)
        if prev.kind not in {"other", "lparen", "comma"}:
            return _strip_alias_quotes(last.text)
    return None


def _skip_leading_ctes(tokens: list[SqlToken], start_idx: int) -> int:
    """跳过前导 `WITH [RECURSIVE] ... AS (...), ...` CTE 声明并返回主查询起始 token 下标。"""
    if start_idx >= len(tokens) or tokens[start_idx].kind != "word" or tokens[start_idx].text.upper() != "WITH":
        return start_idx
    idx = start_idx + 1
    if idx < len(tokens) and tokens[idx].kind == "word" and tokens[idx].text.upper() == "RECURSIVE":
        idx += 1
    n = len(tokens)
    while idx < n:
        # 寻找当前 CTE 的 `AS (`
        while idx < n and not (
            tokens[idx].kind == "word"
            and tokens[idx].text.upper() == "AS"
            and idx + 1 < n
            and tokens[idx + 1].kind == "lparen"
        ):
            idx += 1
        if idx >= n:
            return start_idx
        depth = 0
        idx += 1  # 指向 `(`
        while idx < n:
            if tokens[idx].kind == "lparen":
                depth += 1
            elif tokens[idx].kind == "rparen":
                depth -= 1
                if depth == 0:
                    idx += 1
                    break
            idx += 1
        if depth != 0:
            return start_idx
        if idx < n and tokens[idx].kind == "comma":
            idx += 1
            continue
        return idx
    return start_idx


def _deduplicate_derived_select_columns(sql: str, *, dialect: str = "ansi", escape_backslash: bool = False) -> str:
    """为派生表内顶层 `SELECT` 的重复列名自动追加唯一别名（如 `a.id, b.id` -> `a.id, b.id AS id_dup_2`）。

    仅在无通配 `*`、无顶层集合操作（`UNION`/`INTERSECT`/`EXCEPT`）且确实检测到重复列名时改写，
    保证其余合法 SQL 字节级零变动。
    """
    sig_tokens = [
        t
        for t in iter_sql_tokens(sql, dialect=dialect, backslash_escape=escape_backslash)
        if t.kind not in {"whitespace", "line_comment", "block_comment"}
    ]
    if not sig_tokens:
        return sql

    main_idx = _skip_leading_ctes(sig_tokens, 0)
    if main_idx >= len(sig_tokens):
        return sql
    if sig_tokens[main_idx].kind != "word" or sig_tokens[main_idx].text.upper() != "SELECT":
        return sql

    # 检查顶层集合操作并定位主 SELECT 投影区间
    depth = 0
    select_start = main_idx + 1
    if select_start < len(sig_tokens) and sig_tokens[select_start].kind == "word":
        opt = sig_tokens[select_start].text.upper()
        if opt in {"ALL", "DISTINCT"}:
            select_start += 1

    select_end = len(sig_tokens)
    for i in range(select_start, len(sig_tokens)):
        tok = sig_tokens[i]
        if tok.kind == "lparen":
            depth += 1
        elif tok.kind == "rparen":
            depth = max(0, depth - 1)
        elif depth == 0 and tok.kind == "word":
            up = tok.text.upper()
            if up in _SET_OP_KEYWORDS:
                return sql
            if up in _SELECT_END_KEYWORDS and i < select_end:
                select_end = i
                break

    proj_tokens = sig_tokens[select_start:select_end]
    if not proj_tokens:
        return sql

    # 按深度 0 逗号切分投影项
    items: list[list[SqlToken]] = []
    cur: list[SqlToken] = []
    depth = 0
    for tok in proj_tokens:
        if tok.kind == "lparen":
            depth += 1
        elif tok.kind == "rparen":
            depth = max(0, depth - 1)
        if depth == 0 and tok.kind == "comma":
            items.append(cur)
            cur = []
        else:
            cur.append(tok)
    if cur:
        items.append(cur)

    # 检测是否包含顶层通配符 `*`（不含乘法 `a.amt * 2` 或函数 `COUNT(*)`）
    names: list[str | None] = []
    for item in items:
        if _has_top_level_wildcard_star(item):
            return sql
        names.append(_extract_projection_output_name(item))

    seen: set[str] = set()
    used_lower: set[str] = {n.lower() for n in names if n is not None}
    insertions: list[tuple[int, str]] = []
    for item, col_name in zip(items, names, strict=True):
        if col_name is None:
            continue
        key = col_name.lower()
        if key not in seen:
            seen.add(key)
            continue
        # 仅对常规安全标识符或普通列名追加唯一别名
        safe_base = (
            col_name
            if _IDENT_SIMPLE_RE.fullmatch(col_name)
            else (re.sub(r"[^A-Za-z0-9_]+", "_", col_name).strip("_") or "col")
        )
        suffix_idx = 2
        while f"{safe_base}_dup_{suffix_idx}".lower() in used_lower:
            suffix_idx += 1
        alias = f"{safe_base}_dup_{suffix_idx}"
        used_lower.add(alias.lower())
        # 若原项末尾已带 `AS dup_name`，直接替换该别名 token 区间；否则追加 ` AS alias`
        if len(item) >= 2 and item[-2].kind == "word" and item[-2].text.upper() == "AS":
            insertions.append((item[-1].start, alias))
        else:
            insertions.append((item[-1].end, f" AS {alias}"))

    if not insertions:
        return sql

    # 按字符偏移倒序精确改写原 SQL
    out = sql
    item_end_map: dict[int, int] = {}
    for item in items:
        if len(item) >= 2 and item[-2].kind == "word" and item[-2].text.upper() == "AS":
            item_end_map[item[-1].start] = item[-1].end
    for pos, text in sorted(insertions, key=lambda x: x[0], reverse=True):
        replace_end = item_end_map.get(pos, pos)
        out = f"{out[:pos]}{text}{out[replace_end:]}"
    return out


def _clean_sql(
    sql: str,
    *,
    escape_backslash: bool = False,
    dialect: str = "ansi",
    deduplicate_columns: bool = False,
) -> str:
    """仅接收单句只读查询：剥离末尾注释与尾随分号，若存在顶层内嵌分号则抛出 `ValueError`。"""
    text = strip_trailing_sql_comments((sql or "").strip(), dialect=dialect).rstrip()
    while text.endswith(";"):
        text = strip_trailing_sql_comments(text[:-1].rstrip(), dialect=dialect).rstrip()
    if _has_embedded_semicolon(text, escape_backslash=escape_backslash, dialect=dialect):
        raise ValueError("方言包裹仅接收单句只读查询，禁止包含顶层内嵌分号。")
    if deduplicate_columns:
        text = _deduplicate_derived_select_columns(text, dialect=dialect, escape_backslash=escape_backslash)
    return text


def _validate_cast_type(cast_type: str) -> str:
    ct = str(cast_type or "").strip()
    if not _SAFE_CAST_TYPE_RE.fullmatch(ct):
        raise ValueError(f"非法的 SQL CAST 目标类型: {cast_type!r}")
    return ct


@runtime_checkable
class SqlDialectAdapter(Protocol):
    """导出 SQL 分块与安全探测方言适配器协议。"""

    name: str
    safe_sql_dialect: str
    escape_backslash: bool
    default_string_cast_type: str

    def quote_string(self, value: str) -> str:
        """按方言规则安全转义并包裹单引号字符串字面量。"""
        ...

    def cast_to_string(self, expr: str, cast_type: str | None = None) -> str:
        """构造将表达式转换为字符串的方言 SQL。"""
        ...

    def substr_prefix(self, expr: str, length: int) -> str:
        """构造截取从 1 开始定长前缀的方言 SQL。"""
        ...

    def limit_clause(self, limit: int, offset: int = 0) -> str:
        """构造方言 `LIMIT`（含可选 `OFFSET`）尾部子句。"""
        ...

    def wrap_hard_limit(self, sql: str, limit: int) -> str:
        """将任意查询安全包裹在派生表中并施加硬行数上限。"""
        ...

    def build_exists_probe_sql(self, sql: str) -> str:
        """构造零 `COUNT(*)` 的存在性探测 SQL（最多扫描 1 行）。"""
        ...

    def build_prefix_probe_sql(
        self,
        *,
        empty_expr: str,
        cast_expr: str,
        prefix_length: int,
        from_clause: str,
        where_clause: str,
        max_buckets: int,
    ) -> str:
        """构造两段式 NULL/空串隔离键前缀分布探测 SQL。"""
        ...


@dataclass(frozen=True, slots=True)
class _DialectSpec:
    """数据驱动方言配置项，替代 7 个零方法空壳子类。"""

    name: str
    safe_sql_dialect: str
    escape_backslash: bool
    default_string_cast_type: str
    group_by_positional: bool
    aliases: tuple[str, ...] = ()
    doc: str = ""


class _BaseDialectAdapter:
    """共享基础方言实现（具体方言由 `_DialectSpec` 配置表驱动）。"""

    name: str = "ansi"
    safe_sql_dialect: str = "ansi"
    escape_backslash: bool = False
    default_string_cast_type: str = "VARCHAR"
    _group_by_positional: bool = True

    def quote_string(self, value: str) -> str:
        body = value.replace("\\", "\\\\") if self.escape_backslash else value
        return "'" + body.replace("'", "''") + "'"

    def cast_to_string(self, expr: str, cast_type: str | None = None) -> str:
        eff = (
            _validate_cast_type(cast_type) if (cast_type and str(cast_type).strip()) else self.default_string_cast_type
        )
        return f"CAST({expr} AS {eff})"

    def substr_prefix(self, expr: str, length: int) -> str:
        return f"SUBSTR({expr}, 1, {max(1, int(length))})"

    def limit_clause(self, limit: int, offset: int = 0) -> str:
        lim = max(0, int(limit))
        off = max(0, int(offset))
        if off > 0:
            return f"LIMIT {lim} OFFSET {off}"
        return f"LIMIT {lim}"

    def wrap_hard_limit(self, sql: str, limit: int) -> str:
        """将单句只读查询安全包裹在派生表中并施加硬行数上限（自动消解重复列名）。"""
        cleaned = _clean_sql(
            sql,
            escape_backslash=self.escape_backslash,
            dialect=self.safe_sql_dialect,
            deduplicate_columns=True,
        )
        return f"SELECT * FROM ({cleaned}) AS _export_cap_q {self.limit_clause(limit)}"

    def build_exists_probe_sql(self, sql: str) -> str:
        """构造单句只读查询的零 `COUNT(*)` 存在性探测 SQL（最多扫描 1 行，自动消解重复列名）。"""
        cleaned = _clean_sql(
            sql,
            escape_backslash=self.escape_backslash,
            dialect=self.safe_sql_dialect,
            deduplicate_columns=True,
        )
        return f"SELECT 1 FROM ({cleaned}) AS _export_exists_q {self.limit_clause(1)}"

    def build_prefix_probe_sql(
        self,
        *,
        empty_expr: str,
        cast_expr: str,
        prefix_length: int,
        from_clause: str,
        where_clause: str,
        max_buckets: int,
    ) -> str:
        prefix_expr = self.substr_prefix(cast_expr, prefix_length)
        # ANSI / Postgres / SQLite / DuckDB 的 GROUP BY 使用位置序号 2, 1（不依赖 SELECT 别名）
        group_expr = "2, 1" if self._group_by_positional else "bucket_key, _is_empty"
        order_expr = "1, 2" if self._group_by_positional else "_is_empty, bucket_key"
        return (
            f"SELECT CASE WHEN {empty_expr} THEN 1 ELSE 0 END AS _is_empty, "
            f"CASE WHEN {empty_expr} THEN '' ELSE {prefix_expr} END AS bucket_key, "
            f"COUNT(1) AS cnt "
            f"FROM {from_clause}{where_clause} "
            f"GROUP BY {group_expr} ORDER BY {order_expr} {self.limit_clause(max(1, int(max_buckets)) + 1)}"
        )


_DIALECT_SPECS: tuple[_DialectSpec, ...] = (
    _DialectSpec(
        "ansi",
        "ansi",
        False,
        "VARCHAR",
        True,
        doc="标准 ANSI SQL 方言适配器（反斜杠不转义，`GROUP BY 2, 1`）。",
    ),
    _DialectSpec(
        "postgres",
        "postgres",
        False,
        "TEXT",
        True,
        aliases=("postgresql", "pg"),
        doc="PostgreSQL 方言适配器（反斜杠不转义，`CAST(... AS TEXT)`，`GROUP BY 2, 1`）。",
    ),
    _DialectSpec(
        "mysql",
        "mysql",
        True,
        "CHAR",
        False,
        doc="MySQL 方言适配器（反斜杠转义，`CAST(... AS CHAR)`）。",
    ),
    _DialectSpec(
        "starrocks",
        "starrocks",
        True,
        "STRING",
        False,
        aliases=("sr",),
        doc="StarRocks 方言适配器（反斜杠转义，`CAST(... AS STRING)`）。",
    ),
    _DialectSpec(
        "doris",
        "doris",
        True,
        "STRING",
        False,
        doc="Apache Doris 方言适配器（反斜杠转义，`CAST(... AS STRING)`）。",
    ),
    _DialectSpec(
        "sqlite",
        "sqlite",
        False,
        "TEXT",
        True,
        aliases=("sqlite3",),
        doc="SQLite 方言适配器（反斜杠不转义，`CAST(... AS TEXT)`，`GROUP BY 2, 1`）。",
    ),
    _DialectSpec(
        "duckdb",
        "duckdb",
        False,
        "VARCHAR",
        True,
        doc="DuckDB 方言适配器（反斜杠不转义，`CAST(... AS VARCHAR)`，`GROUP BY 2, 1`）。",
    ),
)

_DIALECT_SPEC_BY_NAME: dict[str, _DialectSpec] = {spec.name: spec for spec in _DIALECT_SPECS}


def _build_dialect_class(class_name: str, spec: _DialectSpec) -> type[_BaseDialectAdapter]:
    """从配置表动态生成方言适配器类型，消除零方法空壳子类样板。"""
    return type(
        class_name,
        (_BaseDialectAdapter,),
        {
            "__doc__": spec.doc,
            "name": spec.name,
            "safe_sql_dialect": spec.safe_sql_dialect,
            "escape_backslash": spec.escape_backslash,
            "default_string_cast_type": spec.default_string_cast_type,
            "_group_by_positional": spec.group_by_positional,
        },
    )


AnsiDialectAdapter = _build_dialect_class("AnsiDialectAdapter", _DIALECT_SPEC_BY_NAME["ansi"])
PostgresDialectAdapter = _build_dialect_class("PostgresDialectAdapter", _DIALECT_SPEC_BY_NAME["postgres"])
MysqlDialectAdapter = _build_dialect_class("MysqlDialectAdapter", _DIALECT_SPEC_BY_NAME["mysql"])
StarRocksDialectAdapter = _build_dialect_class("StarRocksDialectAdapter", _DIALECT_SPEC_BY_NAME["starrocks"])
DorisDialectAdapter = _build_dialect_class("DorisDialectAdapter", _DIALECT_SPEC_BY_NAME["doris"])
SqliteDialectAdapter = _build_dialect_class("SqliteDialectAdapter", _DIALECT_SPEC_BY_NAME["sqlite"])
DuckDbDialectAdapter = _build_dialect_class("DuckDbDialectAdapter", _DIALECT_SPEC_BY_NAME["duckdb"])

_CANONICAL_ADAPTERS: dict[str, SqlDialectAdapter] = {
    "ansi": AnsiDialectAdapter(),
    "postgres": PostgresDialectAdapter(),
    "mysql": MysqlDialectAdapter(),
    "starrocks": StarRocksDialectAdapter(),
    "doris": DorisDialectAdapter(),
    "sqlite": SqliteDialectAdapter(),
    "duckdb": DuckDbDialectAdapter(),
}

_DIALECT_REGISTRY: dict[str, SqlDialectAdapter] = {}
for _spec in _DIALECT_SPECS:
    _inst = _CANONICAL_ADAPTERS[_spec.name]
    _DIALECT_REGISTRY[_spec.name] = _inst
    for _alias in _spec.aliases:
        _DIALECT_REGISTRY[_alias] = _inst


def resolve_dialect_adapter(dialect_or_profile: Any = None) -> SqlDialectAdapter:
    """将方言名称、`SqlDialectAdapter` 实例或 `SafeSqlProfile` 鸭子对象解析为标准适配器。

    参数:
        dialect_or_profile: 支持 `None`（默认 ANSI）、方言名称字符串、`SqlDialectAdapter` 实例，
            或携带字符串 `.dialect` 属性的 `SafeSqlProfile` 鸭子对象。

    返回:
        解析后的标准 `SqlDialectAdapter` 实例。

    异常:
        ValueError: 方言名称不受支持时抛出。
    """
    if dialect_or_profile is None:
        return _DIALECT_REGISTRY["ansi"]
    if not isinstance(dialect_or_profile, str):
        if isinstance(dialect_or_profile, SqlDialectAdapter):
            return dialect_or_profile
        # 鸭子识别 SafeSqlProfile 等携带字符串 `.dialect` 属性的配置对象
        profile_dialect = getattr(dialect_or_profile, "dialect", None)
        if isinstance(profile_dialect, str):
            return resolve_dialect_adapter(profile_dialect)
        raise TypeError(f"不支持的 SQL 方言参数类型：{type(dialect_or_profile).__name__}")
    key = dialect_or_profile.strip().lower()
    if not key:
        return _DIALECT_REGISTRY["ansi"]
    adapter = _DIALECT_REGISTRY.get(key)
    if adapter is None:
        supported = ", ".join(sorted(_CANONICAL_ADAPTERS))
        raise ValueError(f"不支持的 SQL 方言 {dialect_or_profile!r}，可选值：{supported}")
    return adapter


__all__ = [
    "AnsiDialectAdapter",
    "DorisDialectAdapter",
    "DuckDbDialectAdapter",
    "MysqlDialectAdapter",
    "PostgresDialectAdapter",
    "SqlDialectAdapter",
    "SqliteDialectAdapter",
    "StarRocksDialectAdapter",
    "resolve_dialect_adapter",
]
