"""零 `agent-runtime` 依赖的受保护字段递归脱敏纯工具（供 `pdf`/`hitl_confirm` 等模块复用）。"""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Mapping
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_PROTECTED_ARG_KEYS: frozenset[str] = frozenset(
    {"sql", "export_ticket", "ticket_id", "space_code", "datasource_id"}
)

_MAX_SANITIZE_DEPTH = 64


def _snake_to_camel(key: str) -> str:
    """将 snake_case 键名转为 camelCase 形式。"""
    parts = key.split("_")
    if len(parts) <= 1:
        return key
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:] if p)


def _camel_to_snake(key: str) -> str:
    """将 camelCase 键名转为 snake_case 形式。"""
    return re.sub(r"([A-Z])", lambda m: f"_{m.group(1).lower()}", key).lstrip("_")


def _expand_protected_keys(protected_keys: Collection[str]) -> frozenset[str]:
    """双向展开 snake_case / camelCase 保护键集合并统一 `casefold()` 归一化比较。"""
    expanded: set[str] = set()
    for raw in protected_keys:
        k = str(raw).strip()
        if not k:
            continue
        expanded.add(k.casefold())
        expanded.add(_snake_to_camel(k).casefold())
        expanded.add(_camel_to_snake(k).casefold())
    return frozenset(expanded)


def _strip_keys_recursive(
    obj: Any,
    blocked: frozenset[str],
    *,
    max_depth: int = _MAX_SANITIZE_DEPTH,
    _depth: int = 0,
    _seen: set[int] | None = None,
) -> Any:
    """递归剥离任意嵌套映射/序列中的受保护键（含大小写无关匹配、环检测与深度保护）。"""
    if _depth > max_depth:
        logger.warning("[agent_plugins.sanitize] 递归脱敏超过最大深度 %d，已安全截断", max_depth)
        return "[REDACTED_DEPTH]"
    if isinstance(obj, Mapping):
        oid = id(obj)
        seen = _seen if _seen is not None else set()
        if oid in seen:
            logger.warning("[agent_plugins.sanitize] 递归脱敏检测到映射循环引用，已安全截断")
            return "[REDACTED_CYCLE]"
        seen.add(oid)
        try:
            return {
                str(k): _strip_keys_recursive(v, blocked, max_depth=max_depth, _depth=_depth + 1, _seen=seen)
                for k, v in obj.items()
                if str(k).casefold() not in blocked
            }
        finally:
            seen.discard(oid)
    if isinstance(obj, (list, tuple)):
        oid = id(obj)
        seen = _seen if _seen is not None else set()
        if oid in seen:
            logger.warning("[agent_plugins.sanitize] 递归脱敏检测到序列循环引用，已安全截断")
            return "[REDACTED_CYCLE]"
        seen.add(oid)
        try:
            return [
                _strip_keys_recursive(it, blocked, max_depth=max_depth, _depth=_depth + 1, _seen=seen)
                for it in obj
            ]
        finally:
            seen.discard(oid)
    return obj


def strip_protected_dict_keys(
    data: Mapping[str, Any],
    protected_keys: Collection[str] = DEFAULT_PROTECTED_ARG_KEYS,
) -> dict[str, Any]:
    """按双向展开的受保护键集合递归剥离摘要字典中的全部内部字段，绝不回传敏感载荷。"""
    blocked = _expand_protected_keys(protected_keys)
    if not blocked:
        return dict(data)
    res: Any = _strip_keys_recursive(data, blocked)
    return dict(res) if isinstance(res, Mapping) else {}


__all__ = [
    "DEFAULT_PROTECTED_ARG_KEYS",
    "_MAX_SANITIZE_DEPTH",
    "_expand_protected_keys",
    "_strip_keys_recursive",
    "strip_protected_dict_keys",
]
