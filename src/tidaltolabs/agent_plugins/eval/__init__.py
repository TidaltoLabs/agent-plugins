"""黄金评测积木兼容转发垫片（实际实现已拆分至独立包 `tidaltolabs-agent-eval`）。"""

from __future__ import annotations

import importlib
from types import ModuleType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tidaltolabs.agent_eval import *  # noqa: F403


def _load_eval_pkg() -> ModuleType:
    """按需加载独立的 `tidaltolabs.agent_eval` 包，缺失时给出清晰安装提示。"""
    try:
        return importlib.import_module("tidaltolabs.agent_eval")
    except ImportError as exc:
        raise ImportError(
            "tidaltolabs.agent_plugins.eval 已拆分至独立发行包 `tidaltolabs-agent-eval>=1.0.0b10`；"
            "请执行 `pip install tidaltolabs-agent-eval` 或 `pip install 'tidaltolabs-agent-plugins[eval]'`。"
        ) from exc


def __getattr__(name: str) -> Any:
    pkg = _load_eval_pkg()
    try:
        return getattr(pkg, name)
    except AttributeError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc


def __dir__() -> list[str]:
    try:
        pkg = _load_eval_pkg()
        return sorted(set(getattr(pkg, "__all__", dir(pkg))))
    except ImportError:
        return []
