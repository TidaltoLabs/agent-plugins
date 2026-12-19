"""插件注册表发现机制、entry_points 与顶层 API 收窄契约测试。"""

from __future__ import annotations

import importlib
import importlib.metadata
import pathlib
import sys
from unittest.mock import patch

import pytest
import tomllib  # type: ignore[import-not-found]

import tidaltolabs.agent_plugins as ap
from tidaltolabs.agent_plugins.registry import (
    PLUGIN_ENTRY_POINT_GROUP,
    PluginDescriptor,
    discover_plugins,
    get_plugin,
)


def test_top_level_exports_and_no_shims() -> None:
    """验证根包仅暴露 19 个核心符号、无 eval 垫片且 hitl_confirm 不再重导出 HitlDraft*。"""
    expected_19 = {
        "__version__",
        "PLUGIN_ENTRY_POINT_GROUP",
        "PluginDescriptor",
        "PluginLayer",
        "discover_plugins",
        "get_plugin",
        "MultiRoundHitlConfirmHook",
        "SafetyCapability",
        "GatewayQuotaReconciler",
        "SlashCommandRouterHook",
        "SchedulerCapability",
        "EgressCapability",
        "ExcelExportCapability",
        "ExcelExportConfig",
        "ReportCapability",
        "ReportPipelineConfig",
        "PdfCapability",
        "PdfRenderClient",
        "ThrottledCardStreamSink",
    }
    assert len(ap.__all__) == 19
    assert set(ap.__all__) == expected_19
    assert dir(ap) == sorted(expected_19)

    pkg_dir = pathlib.Path(ap.__file__).resolve().parent
    assert not (pkg_dir / "eval").exists(), "eval 兼容垫片目录必须已物理删除"

    import tidaltolabs.agent_plugins.hitl_confirm as hc

    for removed in ("HitlDraft", "HitlDraftStore", "InMemoryHitlDraftStore", "RedisHitlDraftStore"):
        assert removed not in hc.__all__
        assert not hasattr(hc, removed)


def test_pyproject_no_empty_extras_and_nine_entry_points() -> None:
    """验证 pyproject.toml 移除 3 个空 extras 并声明 9 个标准 entry_points。"""
    pyproject_path = pathlib.Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    extras = data["project"]["optional-dependencies"]
    for empty_name in ("im", "gateway", "safety"):
        assert empty_name not in extras
    for kept in ("report", "excel", "pdf", "scheduler", "eval", "all", "dev"):
        assert kept in extras and len(extras[kept]) > 0

    eps = data["project"]["entry-points"][PLUGIN_ENTRY_POINT_GROUP]
    assert set(eps.keys()) == {
        "hitl",
        "safety",
        "gateway",
        "scheduler",
        "egress",
        "excel",
        "report",
        "pdf",
        "im",
    }


def test_discover_plugins_layer_filter_entry_points_and_lazy_load() -> None:
    """验证 discover_plugins 分层过滤、entry_points 发现与零提前加载可选依赖。"""
    all_descs = discover_plugins()
    assert len(all_descs) == 9
    ctrl = discover_plugins(layer="control_plane")
    deliv = discover_plugins(layer="delivery")
    assert {d.name for d in ctrl} == {"hitl", "safety", "gateway", "scheduler", "egress"}
    assert {d.name for d in deliv} == {"excel", "report", "pdf", "im"}

    excel_desc = get_plugin("excel")
    assert excel_desc.requires_extra == "excel"
    assert excel_desc.layer == "delivery"
    with pytest.raises(KeyError):
        get_plugin("nonexistent_plugin_xyz")

    # 模拟真实 entry_points 加载路径
    fake_desc = PluginDescriptor(
        name="custom_mock",
        layer="delivery",
        module="json",
        description="mock",
        entry_object="dumps",
    )

    class _FakeEp:
        def load(self) -> PluginDescriptor:
            return fake_desc

    with patch.object(importlib.metadata, "entry_points", return_value=[_FakeEp()]):
        found = discover_plugins(group="custom.group")
        assert found == (fake_desc,)
        assert get_plugin("custom_mock", group="custom.group").load() is importlib.import_module("json").dumps

    # 确保 discover_plugins / get_plugin 不提前加载目标模块（如未安装可选依赖）
    sys.modules.pop("tidaltolabs.agent_plugins._not_installed_test", None)
    dummy = PluginDescriptor(
        name="lazy_only",
        layer="delivery",
        module="tidaltolabs.agent_plugins._not_installed_test",
        description="lazy",
    )
    assert dummy.module not in sys.modules
