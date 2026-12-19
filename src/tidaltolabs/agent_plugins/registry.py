"""官方插件发现注册表与入口点描述器（零可选依赖预加载）。"""

from __future__ import annotations

import importlib
import importlib.metadata
import logging
from dataclasses import dataclass
from typing import Any, Literal

logger = logging.getLogger(__name__)

PLUGIN_ENTRY_POINT_GROUP = "tidaltolabs.agent_plugins"

PluginLayer = Literal["control_plane", "delivery"]


@dataclass(frozen=True, slots=True)
class PluginDescriptor:
    """单个官方插件的能力描述元数据（支持惰性按需加载，不提前导入可选依赖）。"""

    name: str
    layer: PluginLayer
    module: str
    description: str
    requires_extra: str | None = None
    entry_object: str = ""

    def load(self) -> Any:
        """惰性导入插件模块；若配置了 `entry_object`，则返回对应入口对象。"""
        mod = importlib.import_module(self.module)
        if self.entry_object:
            return getattr(mod, self.entry_object)
        return mod


HITL_PLUGIN = PluginDescriptor(
    name="hitl",
    layer="control_plane",
    module="tidaltolabs.agent_plugins.hitl_confirm",
    description="通用多轮 HITL 确认、修订与签批直通 Hook",
    requires_extra="scheduler",
    entry_object="MultiRoundHitlConfirmHook",
)
SAFETY_PLUGIN = PluginDescriptor(
    name="safety",
    layer="control_plane",
    module="tidaltolabs.agent_plugins.safety",
    description="两阶段入站内容安全闸（Aho-Corasick 词库 + 语义复核）",
    requires_extra=None,
    entry_object="SafetyCapability",
)
GATEWAY_PLUGIN = PluginDescriptor(
    name="gateway",
    layer="control_plane",
    module="tidaltolabs.agent_plugins.gateway",
    description="常驻网关准入配额、可靠性组件、斜杠命令与容器感知缓存",
    requires_extra=None,
    entry_object="GatewayQuotaReconciler",
)
SCHEDULER_PLUGIN = PluginDescriptor(
    name="scheduler",
    layer="control_plane",
    module="tidaltolabs.agent_plugins.scheduler",
    description="受 HITL 审批保护的定时任务管理与无头触发器",
    requires_extra="scheduler",
    entry_object="SchedulerCapability",
)
EGRESS_PLUGIN = PluginDescriptor(
    name="egress",
    layer="control_plane",
    module="tidaltolabs.agent_plugins.egress",
    description="中文语种强约束、未完成将来时出口守卫与默认中文兜底画像",
    requires_extra=None,
    entry_object="EgressCapability",
)
EXCEL_PLUGIN = PluginDescriptor(
    name="excel",
    layer="delivery",
    module="tidaltolabs.agent_plugins.excel",
    description="流式多 Sheet Excel 导出、7 方言自适应分块探测与粒度防污染策略",
    requires_extra="excel",
    entry_object="ExcelExportCapability",
)
REPORT_PLUGIN = PluginDescriptor(
    name="report",
    layer="delivery",
    module="tidaltolabs.agent_plugins.report",
    description="四阶段专项深度报告流水线、单趟 CommonMark 后处理与 HITL 大纲确认",
    requires_extra="report",
    entry_object="ReportCapability",
)
PDF_PLUGIN = PluginDescriptor(
    name="pdf",
    layer="delivery",
    module="tidaltolabs.agent_plugins.pdf",
    description="同源分页 PDF 渲染客户端薄桥接与异步导出积木",
    requires_extra="pdf",
    entry_object="PdfCapability",
)
IM_PLUGIN = PluginDescriptor(
    name="im",
    layer="delivery",
    module="tidaltolabs.agent_plugins.im",
    description="通用 IM 过程卡片流式投影状态机与飞书卡片渲染/分块",
    requires_extra=None,
    entry_object="ThrottledCardStreamSink",
)

_BUILTIN_PLUGINS: tuple[PluginDescriptor, ...] = (
    HITL_PLUGIN,
    SAFETY_PLUGIN,
    GATEWAY_PLUGIN,
    SCHEDULER_PLUGIN,
    EGRESS_PLUGIN,
    EXCEL_PLUGIN,
    REPORT_PLUGIN,
    PDF_PLUGIN,
    IM_PLUGIN,
)


def _iter_entry_point_descriptors(group: str) -> list[PluginDescriptor]:
    """从 `importlib.metadata.entry_points` 惰性加载插件描述器（异常隔离与重名去重）。"""
    eps = importlib.metadata.entry_points(group=group)
    found: list[PluginDescriptor] = []
    seen_names: set[str] = set()
    for ep in eps:
        try:
            loaded = ep.load()
        except Exception:
            logger.warning(
                "[agent_plugins.registry] 插件入口点加载失败（已隔离跳过）: group=%s name=%s",
                group,
                getattr(ep, "name", "?"),
                exc_info=True,
            )
            continue
        if not isinstance(loaded, PluginDescriptor):
            continue
        key = loaded.name.strip().lower()
        if key in seen_names:
            logger.warning(
                "[agent_plugins.registry] 检测到重复插件名（保留首次注册并跳过重复项）: group=%s name=%s",
                group,
                loaded.name,
            )
            continue
        seen_names.add(key)
        found.append(loaded)
    return found


def discover_plugins(
    *,
    group: str = PLUGIN_ENTRY_POINT_GROUP,
    layer: PluginLayer | None = None,
) -> tuple[PluginDescriptor, ...]:
    """发现已注册插件描述器（按名称排序，可选按 `control_plane`/`delivery` 分层过滤）。

    若当前环境元数据尚未刷新内置 `entry_points`，在默认分组下自动回退至内置 9 插件清单。
    """
    descriptors = _iter_entry_point_descriptors(group)
    if not descriptors and group == PLUGIN_ENTRY_POINT_GROUP:
        descriptors = list(_BUILTIN_PLUGINS)
    if layer is not None:
        descriptors = [d for d in descriptors if d.layer == layer]
    descriptors.sort(key=lambda d: d.name)
    return tuple(descriptors)


def get_plugin(name: str, *, group: str = PLUGIN_ENTRY_POINT_GROUP) -> PluginDescriptor:
    """按插件名获取描述器（惰性发现，不提前加载可选依赖）；未找到时抛出 `KeyError`。"""
    target = str(name or "").strip().lower()
    for desc in discover_plugins(group=group):
        if desc.name.lower() == target:
            return desc
    raise KeyError(f"未在分组 {group!r} 中发现插件：{name!r}")


__all__ = [
    "EGRESS_PLUGIN",
    "EXCEL_PLUGIN",
    "GATEWAY_PLUGIN",
    "HITL_PLUGIN",
    "IM_PLUGIN",
    "PDF_PLUGIN",
    "PLUGIN_ENTRY_POINT_GROUP",
    "PluginDescriptor",
    "PluginLayer",
    "REPORT_PLUGIN",
    "SAFETY_PLUGIN",
    "SCHEDULER_PLUGIN",
    "discover_plugins",
    "get_plugin",
]
