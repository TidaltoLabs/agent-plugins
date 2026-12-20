"""统一的证据表（`evidenceTables`）与 `metadata` 读写检索辅助函数。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

_MISSING = object()
_UPPER_CHAR_RE = re.compile(r"([A-Z])")


def _snake_to_camel(key: str) -> str:
    """将 `snake_case` 键名转换为 `camelCase` 形式。"""
    parts = key.split("_")
    if len(parts) <= 1:
        return key
    return parts[0] + "".join(part[:1].upper() + part[1:] for part in parts[1:] if part)


def _camel_to_snake(key: str) -> str:
    """将 `camelCase` 键名转换为 `snake_case` 形式。"""
    return _UPPER_CHAR_RE.sub(lambda match: f"_{match.group(1).lower()}", key).lstrip("_")


def _candidate_keys(key: str) -> tuple[str, ...]:
    """按原始键、camelCase、snake_case 顺序生成去重候选键名元组。"""
    out: list[str] = []
    for cand in (key, _snake_to_camel(key), _camel_to_snake(key)):
        if cand and cand not in out:
            out.append(cand)
    return tuple(out)


def extract_evidence_tables(source: Any) -> list[dict[str, Any]]:
    """从评测结果、遥测字典或原始表列表中统一提取 `evidenceTables` 字典列表。

    参数:
        source: 支持传入 `EvalCaseResult`、`AsyncEvalResult`、`RuleTurnResult`、
            含 `evidenceTables` / `telemetry` 的映射，或直接传入证据表映射序列。

    返回:
        浅拷贝后的证据表字典列表。
    """
    raw_tables: Any = None
    if source is None:
        return []
    if isinstance(source, Mapping):
        if "evidenceTables" in source or "evidence_tables" in source or "tables" in source:
            raw_tables = (
                source.get("evidenceTables")
                if "evidenceTables" in source
                else (source.get("evidence_tables") if "evidence_tables" in source else source.get("tables"))
            )
        else:
            telem = source.get("telemetry")
            if isinstance(telem, Mapping):
                return extract_evidence_tables(telem)
    elif hasattr(source, "telemetry"):
        return extract_evidence_tables(source.telemetry)
    elif isinstance(source, Sequence) and not isinstance(source, (str, bytes)):
        raw_tables = source

    if not isinstance(raw_tables, Sequence) or isinstance(raw_tables, (str, bytes)):
        return []
    return [dict(item) for item in raw_tables if isinstance(item, Mapping)]


def get_evidence_table_meta(
    table: Mapping[str, Any],
    key: str,
    default: Any = None,
    *,
    fallback_top_level: bool = True,
) -> Any:
    """读取证据表元数据：优先查询 `table["metadata"]` 并自动互查 `camelCase`/`snake_case`。

    参数:
        table: 单张证据表映射字典。
        key: 目标元数据键名（支持 `camelCase` 或 `snake_case`）。
        default: 均未命中时的默认返回值。
        fallback_top_level: `metadata` 中未命中时是否允许回退读取旧顶层同名键。

    返回:
        命中的元数据值或 `default`。
    """
    if not isinstance(table, Mapping) or not key:
        return default
    candidates = _candidate_keys(str(key))
    meta = table.get("metadata")
    if isinstance(meta, Mapping):
        for cand in candidates:
            if cand in meta:
                return meta[cand]
    if fallback_top_level:
        for cand in candidates:
            if cand in table:
                return table[cand]
    return default


def _values_equal(left: Any, right: Any) -> bool:
    """严格值比较：区分 `bool` 与 `int`/`float`（避免 `0 == False` 与 `1 == True` 误判）。"""
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if left.keys() != right.keys():
            return False
        return all(_values_equal(left[k], right[k]) for k in left)
    if (
        isinstance(left, Sequence)
        and isinstance(right, Sequence)
        and not isinstance(left, (str, bytes))
        and not isinstance(right, (str, bytes))
    ):
        if len(left) != len(right):
            return False
        return all(_values_equal(a, b) for a, b in zip(left, right, strict=True))
    return bool(left == right)


def find_evidence_table(
    source: Any,
    *,
    table_id: str | None = None,
    title_contains: str | None = None,
    meta_equals: Mapping[str, Any] | None = None,
    fallback_top_level: bool = True,
) -> dict[str, Any] | None:
    """按表 ID、标题子串与元数据等值条件检索首张匹配的证据表。

    参数:
        source: 评测结果、遥测字典或原始证据表序列。
        table_id: 可选精确匹配的 `tableId` / `table_id`。
        title_contains: 可选要求表标题包含的子串。
        meta_equals: 可选要求全部满足的元数据键值对（底层复用 `get_evidence_table_meta`）。
        fallback_top_level: 元数据未命中时是否允许回退至旧顶层键。

    返回:
        命中的首张证据表字典副本；未命中返回 `None`。
    """
    for table in extract_evidence_tables(source):
        if table_id is not None:
            actual_id = table.get("tableId") if "tableId" in table else table.get("table_id")
            if str(actual_id or "") != str(table_id):
                continue
        if title_contains is not None and title_contains not in str(table.get("title") or ""):
            continue
        if meta_equals is not None:
            matched = True
            for meta_key, expected_val in meta_equals.items():
                actual_val = get_evidence_table_meta(
                    table,
                    str(meta_key),
                    _MISSING,
                    fallback_top_level=fallback_top_level,
                )
                if actual_val is _MISSING or not _values_equal(actual_val, expected_val):
                    matched = False
                    break
            if not matched:
                continue
        return table
    return None


__all__ = [
    "extract_evidence_tables",
    "find_evidence_table",
    "get_evidence_table_meta",
]
