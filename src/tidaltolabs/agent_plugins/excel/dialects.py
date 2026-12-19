"""7 种 SQL 方言适配器协议与内置实现（规范化引号、CAST、SUBSTR、LIMIT 与探测查询）。"""

from __future__ import annotations

import re
from typing import Protocol, runtime_checkable

from tidaltolabs.safe_sql import strip_trailing_sql_comments

_SAFE_CAST_TYPE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\(\s*\d+(?:\s*,\s*\d+)?\s*\))?$")


def _has_embedded_semicolon(sql: str, *, escape_backslash: bool = False) -> bool:
    """单趟引号与注释感知扫描，检测顶层（深度 0）是否存在内嵌分号。"""
    n = len(sql)
    i = 0
    depth = 0
    while i < n:
        ch = sql[i]
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            end = sql.find("\n", i + 2)
            i = n if end == -1 else end + 1
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            j = i + 1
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
                    break
                j += 1
            i = j
            continue
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif ch == ";" and depth == 0:
            return True
        i += 1
    return False


def _clean_sql(sql: str, *, escape_backslash: bool = False, dialect: str = "ansi") -> str:
    """仅接收单句只读查询：剥离末尾注释与尾随分号，若存在顶层内嵌分号则抛出 `ValueError`。"""
    text = strip_trailing_sql_comments((sql or "").strip(), dialect=dialect).rstrip()
    while text.endswith(";"):
        text = strip_trailing_sql_comments(text[:-1].rstrip(), dialect=dialect).rstrip()
    if _has_embedded_semicolon(text, escape_backslash=escape_backslash):
        raise ValueError("方言包裹仅接收单句只读查询，禁止包含顶层内嵌分号。")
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


class _BaseDialectAdapter:
    """共享基础实现（子类通过属性区分转义规则、CAST 类型与 GROUP BY 形式）。"""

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
            _validate_cast_type(cast_type)
            if (cast_type and str(cast_type).strip())
            else self.default_string_cast_type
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
        """将单句只读查询安全包裹在派生表中并施加硬行数上限。"""
        cleaned = _clean_sql(sql, escape_backslash=self.escape_backslash, dialect=self.safe_sql_dialect)
        return f"SELECT * FROM ({cleaned}) AS _export_cap_q {self.limit_clause(limit)}"

    def build_exists_probe_sql(self, sql: str) -> str:
        """构造单句只读查询的零 `COUNT(*)` 存在性探测 SQL（最多扫描 1 行）。"""
        cleaned = _clean_sql(sql, escape_backslash=self.escape_backslash, dialect=self.safe_sql_dialect)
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


class AnsiDialectAdapter(_BaseDialectAdapter):
    """标准 ANSI SQL 方言适配器（反斜杠不转义，`GROUP BY 2, 1`）。"""

    name = "ansi"
    safe_sql_dialect = "ansi"
    escape_backslash = False
    default_string_cast_type = "VARCHAR"
    _group_by_positional = True


class PostgresDialectAdapter(_BaseDialectAdapter):
    """PostgreSQL 方言适配器（反斜杠不转义，`CAST(... AS TEXT)`，`GROUP BY 2, 1`）。"""

    name = "postgres"
    safe_sql_dialect = "postgres"
    escape_backslash = False
    default_string_cast_type = "TEXT"
    _group_by_positional = True


class MysqlDialectAdapter(_BaseDialectAdapter):
    """MySQL 方言适配器（反斜杠转义，`CAST(... AS CHAR)`）。"""

    name = "mysql"
    safe_sql_dialect = "mysql"
    escape_backslash = True
    default_string_cast_type = "CHAR"
    _group_by_positional = False


class StarRocksDialectAdapter(_BaseDialectAdapter):
    """StarRocks 方言适配器（反斜杠转义，`CAST(... AS STRING)`）。"""

    name = "starrocks"
    safe_sql_dialect = "starrocks"
    escape_backslash = True
    default_string_cast_type = "STRING"
    _group_by_positional = False


class DorisDialectAdapter(_BaseDialectAdapter):
    """Apache Doris 方言适配器（反斜杠转义，`CAST(... AS STRING)`）。"""

    name = "doris"
    safe_sql_dialect = "doris"
    escape_backslash = True
    default_string_cast_type = "STRING"
    _group_by_positional = False


class SqliteDialectAdapter(_BaseDialectAdapter):
    """SQLite 方言适配器（反斜杠不转义，`CAST(... AS TEXT)`，`GROUP BY 2, 1`）。"""

    name = "sqlite"
    safe_sql_dialect = "sqlite"
    escape_backslash = False
    default_string_cast_type = "TEXT"
    _group_by_positional = True


class DuckDbDialectAdapter(_BaseDialectAdapter):
    """DuckDB 方言适配器（反斜杠不转义，`CAST(... AS VARCHAR)`，`GROUP BY 2, 1`）。"""

    name = "duckdb"
    safe_sql_dialect = "duckdb"
    escape_backslash = False
    default_string_cast_type = "VARCHAR"
    _group_by_positional = True


_DIALECT_REGISTRY: dict[str, SqlDialectAdapter] = {
    "ansi": AnsiDialectAdapter(),
    "postgres": PostgresDialectAdapter(),
    "postgresql": PostgresDialectAdapter(),
    "pg": PostgresDialectAdapter(),
    "mysql": MysqlDialectAdapter(),
    "starrocks": StarRocksDialectAdapter(),
    "sr": StarRocksDialectAdapter(),
    "doris": DorisDialectAdapter(),
    "sqlite": SqliteDialectAdapter(),
    "sqlite3": SqliteDialectAdapter(),
    "duckdb": DuckDbDialectAdapter(),
}


def resolve_dialect_adapter(dialect: str | SqlDialectAdapter | None = None) -> SqlDialectAdapter:
    """将方言名称或适配器实例解析为标准 `SqlDialectAdapter`（默认返回 `AnsiDialectAdapter`）。"""
    if dialect is None:
        return _DIALECT_REGISTRY["ansi"]
    if not isinstance(dialect, str):
        return dialect
    key = dialect.strip().lower()
    if not key:
        return _DIALECT_REGISTRY["ansi"]
    adapter = _DIALECT_REGISTRY.get(key)
    if adapter is None:
        supported = ", ".join(sorted({"ansi", "postgres", "mysql", "starrocks", "doris", "sqlite", "duckdb"}))
        raise ValueError(f"不支持的 SQL 方言 {dialect!r}，可选值：{supported}")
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
