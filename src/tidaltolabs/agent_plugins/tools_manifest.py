"""零 `agent_runtime` 依赖的 `tools_manifest.json` 精简导出辅助函数。"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from enum import Enum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ToolSpecLike(Protocol):
    """精简导出所需的工具规格鸭子协议。"""

    name: str
    description: str
    parameters_schema: Mapping[str, Any]
    risk_level: Any


@runtime_checkable
class ToolRegistryLike(Protocol):
    """工具注册表鸭子协议（兼容 `agent_core.ToolRegistry`）。"""

    def list_all_specs(self) -> Sequence[ToolSpecLike]: ...


@runtime_checkable
class RuntimeAppLike(Protocol):
    """运行时应用鸭子协议（兼容 `agent_core.AgentRuntimeApp`）。"""

    registry: ToolRegistryLike


def _to_plain_json(value: Any) -> Any:
    """递归将 `MappingProxyType`、元组或枚举归一化为纯 JSON 可序列化值。"""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(k): _to_plain_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain_json(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_to_plain_json(item) for item in value), key=str)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _normalize_risk_level(raw: Any) -> str:
    if isinstance(raw, Enum):
        return str(raw.value)
    return str(raw or "read")


def build_tools_manifest(
    source: ToolRegistryLike | RuntimeAppLike,
    *,
    schema_version: str = "1.0",
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """从 `ToolRegistry` 或 `AgentRuntimeApp` 鸭子协议构造确定性精简工具契约清单。

    严格零依赖 `tidaltolabs.agent_runtime` 与 `tidaltolabs.agent_evolve`。
    """
    registry = getattr(source, "registry", source)
    list_fn = getattr(registry, "list_all_specs", None)
    if not callable(list_fn):
        raise TypeError("source 必须实现 list_all_specs() 或持有包含 list_all_specs() 的 registry 属性")

    specs = sorted(list(list_fn()), key=lambda s: str(getattr(s, "name", "")))
    tools: list[dict[str, Any]] = []
    for spec in specs:
        entry: dict[str, Any] = {
            "name": str(getattr(spec, "name", "")),
            "description": str(getattr(spec, "description", "")),
            "parametersSchema": _to_plain_json(getattr(spec, "parameters_schema", {}) or {}),
            "riskLevel": _normalize_risk_level(getattr(spec, "risk_level", "read")),
        }
        pack = getattr(spec, "pack", None)
        if pack:
            entry["pack"] = str(pack)
        stage = getattr(spec, "stage", None)
        if stage:
            entry["stage"] = str(stage)
        modes = getattr(spec, "modes", None)
        if modes:
            entry["modes"] = sorted(str(m) for m in modes)
        tools.append(entry)

    manifest: dict[str, Any] = {
        "schemaVersion": schema_version,
        "toolCount": len(tools),
        "tools": tools,
    }
    if metadata:
        manifest["metadata"] = _to_plain_json(metadata)
    return manifest


def export_tools_manifest(
    source: ToolRegistryLike | RuntimeAppLike,
    output_path: str | Path,
    *,
    schema_version: str = "1.0",
    metadata: Mapping[str, Any] | None = None,
    indent: int = 2,
) -> Path:
    """将工具契约清单以临时文件 + `os.replace` 原子方式导出为 `tools_manifest.json`。"""
    manifest = build_tools_manifest(source, schema_version=schema_version, metadata=metadata)
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(manifest, ensure_ascii=False, indent=indent, sort_keys=True) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(rendered)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return target


__all__ = [
    "RuntimeAppLike",
    "ToolRegistryLike",
    "ToolSpecLike",
    "build_tools_manifest",
    "export_tools_manifest",
]
