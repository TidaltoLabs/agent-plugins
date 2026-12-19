"""TidaltoLabs 官方插件集顶层入口（仅导出 19 个核心符号，其余请从规范子包导入）。"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from tidaltolabs.agent_plugins._version import __version__
from tidaltolabs.agent_plugins.registry import (
    PLUGIN_ENTRY_POINT_GROUP,
    PluginDescriptor,
    PluginLayer,
    discover_plugins,
    get_plugin,
)

if TYPE_CHECKING:
    from tidaltolabs.agent_plugins.egress import EgressCapability
    from tidaltolabs.agent_plugins.excel import ExcelExportCapability, ExcelExportConfig
    from tidaltolabs.agent_plugins.gateway import GatewayQuotaReconciler, SlashCommandRouterHook
    from tidaltolabs.agent_plugins.hitl_confirm import MultiRoundHitlConfirmHook
    from tidaltolabs.agent_plugins.im import ThrottledCardStreamSink
    from tidaltolabs.agent_plugins.pdf import PdfCapability, PdfRenderClient
    from tidaltolabs.agent_plugins.report import ReportCapability, ReportPipelineConfig
    from tidaltolabs.agent_plugins.safety import SafetyCapability
    from tidaltolabs.agent_plugins.scheduler import SchedulerCapability

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # 通用控制面（6）
    "MultiRoundHitlConfirmHook": ("tidaltolabs.agent_plugins.hitl_confirm", "MultiRoundHitlConfirmHook"),
    "SafetyCapability": ("tidaltolabs.agent_plugins.safety", "SafetyCapability"),
    "GatewayQuotaReconciler": ("tidaltolabs.agent_plugins.gateway", "GatewayQuotaReconciler"),
    "SlashCommandRouterHook": ("tidaltolabs.agent_plugins.gateway", "SlashCommandRouterHook"),
    "SchedulerCapability": ("tidaltolabs.agent_plugins.scheduler", "SchedulerCapability"),
    "EgressCapability": ("tidaltolabs.agent_plugins.egress", "EgressCapability"),
    # 垂直交付与 Config（7）
    "ExcelExportCapability": ("tidaltolabs.agent_plugins.excel", "ExcelExportCapability"),
    "ExcelExportConfig": ("tidaltolabs.agent_plugins.excel", "ExcelExportConfig"),
    "ReportCapability": ("tidaltolabs.agent_plugins.report", "ReportCapability"),
    "ReportPipelineConfig": ("tidaltolabs.agent_plugins.report", "ReportPipelineConfig"),
    "PdfCapability": ("tidaltolabs.agent_plugins.pdf", "PdfCapability"),
    "PdfRenderClient": ("tidaltolabs.agent_plugins.pdf", "PdfRenderClient"),
    "ThrottledCardStreamSink": ("tidaltolabs.agent_plugins.im", "ThrottledCardStreamSink"),
}


def __getattr__(name: str) -> Any:
    """按需惰性加载顶层导出符号，避免导入根包时强制拉起可选依赖。"""
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_path, attr_name = target
    mod = importlib.import_module(mod_path)
    value = getattr(mod, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = [
    # 版本与发现（6）
    "PLUGIN_ENTRY_POINT_GROUP",
    "PluginDescriptor",
    "PluginLayer",
    "__version__",
    "discover_plugins",
    "get_plugin",
    # 通用控制面（6）
    "EgressCapability",
    "GatewayQuotaReconciler",
    "MultiRoundHitlConfirmHook",
    "SafetyCapability",
    "SchedulerCapability",
    "SlashCommandRouterHook",
    # 垂直交付与 Config（7）
    "ExcelExportCapability",
    "ExcelExportConfig",
    "PdfCapability",
    "PdfRenderClient",
    "ReportCapability",
    "ReportPipelineConfig",
    "ThrottledCardStreamSink",
]
