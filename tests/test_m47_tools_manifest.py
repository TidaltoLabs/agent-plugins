"""M47 单测：零 `agent_runtime` 依赖的 `tools_manifest.json` 导出辅助函数。"""

from __future__ import annotations

import json
import subprocess
import sys
from enum import Enum
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

from tidaltolabs.agent_plugins.tools_manifest import build_tools_manifest, export_tools_manifest


class _FakeRisk(Enum):
    READ = "read"
    APPROVAL_REQUIRED = "approval_required"


def _make_fake_registry() -> SimpleNamespace:
    specs = [
        SimpleNamespace(
            name="zeta_export",
            description="导出明细表",
            parameters_schema=MappingProxyType({"type": "object", "properties": {"id": {"type": "string"}}}),
            risk_level=_FakeRisk.APPROVAL_REQUIRED,
            pack="excel",
            stage="deliver",
            modes=frozenset({"report", "default"}),
        ),
        SimpleNamespace(
            name="alpha_query",
            description="只读查询",
            parameters_schema={"type": "object", "properties": {}},
            risk_level=_FakeRisk.READ,
            pack="core",
            stage="",
            modes=frozenset(),
        ),
    ]
    return SimpleNamespace(list_all_specs=lambda: specs)


def test_build_and_export_tools_manifest_from_registry_and_app(tmp_path: Path) -> None:
    """验证 ToolRegistry 与 AgentRuntimeApp 鸭子协议均可导出确定性精简清单。"""
    registry = _make_fake_registry()
    app = SimpleNamespace(registry=registry)

    m_reg = build_tools_manifest(registry, metadata={"env": "test"})
    m_app = build_tools_manifest(app, metadata={"env": "test"})
    assert m_reg == m_app
    assert m_reg["toolCount"] == 2
    assert [t["name"] for t in m_reg["tools"]] == ["alpha_query", "zeta_export"]
    assert m_reg["tools"][1]["riskLevel"] == "approval_required"
    assert m_reg["tools"][1]["modes"] == ["default", "report"]

    out_file = tmp_path / "out" / "tools_manifest.json"
    written = export_tools_manifest(app, out_file)
    assert written == out_file and out_file.is_file()
    assert list(out_file.parent.glob("*.tmp")) == []
    parsed = json.loads(out_file.read_text(encoding="utf-8"))
    assert parsed["toolCount"] == 2
    assert parsed["tools"][0]["name"] == "alpha_query"

    # R08 P2-8 回归：不同字典插入顺序导出字节级完全一致（sort_keys=True）
    reg_a = SimpleNamespace(
        list_all_specs=lambda: [
            SimpleNamespace(
                name="t1",
                description="d",
                parameters_schema={"z": 1, "a": 2},
                risk_level=_FakeRisk.READ,
                pack="core",
                stage="",
                modes=frozenset(),
            )
        ]
    )
    reg_b = SimpleNamespace(
        list_all_specs=lambda: [
            SimpleNamespace(
                name="t1",
                description="d",
                parameters_schema={"a": 2, "z": 1},
                risk_level=_FakeRisk.READ,
                pack="core",
                stage="",
                modes=frozenset(),
            )
        ]
    )
    out_a = tmp_path / "a.json"
    out_b = tmp_path / "b.json"
    export_tools_manifest(reg_a, out_a, metadata={"k2": 2, "k1": 1})
    export_tools_manifest(reg_b, out_b, metadata={"k1": 1, "k2": 2})
    assert out_a.read_bytes() == out_b.read_bytes()

    with pytest.raises(TypeError):
        build_tools_manifest(object())  # type: ignore[arg-type]


def test_tools_manifest_zero_runtime_and_evolve_import() -> None:
    """验证导入 tools_manifest 零加载 tidaltolabs.agent_runtime 与 tidaltolabs.agent_evolve。"""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; import tidaltolabs.agent_plugins.tools_manifest; "
                "assert not any(m.startswith(('tidaltolabs.agent_runtime', 'tidaltolabs.agent_evolve')) "
                "for m in sys.modules)"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
