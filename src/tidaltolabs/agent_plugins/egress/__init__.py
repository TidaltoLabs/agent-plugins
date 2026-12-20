"""出口守卫与中文回退画像能力包（`tidaltolabs.agent_plugins.egress`）。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from tidaltolabs.agent_core import AgentRuntimeApp

from tidaltolabs.agent_plugins._version import __version__
from tidaltolabs.agent_plugins.egress.fallback_profiles import (
    DEFAULT_BUSINESS_FALLBACK_PROFILE,
    DEFAULT_TECHNICAL_FALLBACK_PROFILE,
    DEFAULT_ZH_FALLBACK_PROFILES,
    build_bi_ops_fallback_profiles,
)
from tidaltolabs.agent_plugins.egress.guards import (
    DEFAULT_LANGUAGE_FALLBACK_REPLY,
    UNFINISHED_OPENING,
    LanguageEnforcedCallback,
    ReplyLanguageConfig,
    ReplyLanguageExitGateHook,
    UnfinishedTenseExitGateHook,
    UserTextResolverFn,
    is_english_dominant,
    language_ratio,
    looks_unfinished,
)

if TYPE_CHECKING:
    from tidaltolabs.agent_core.output_guard import ModeFallbackProfile


class EgressCapability:
    """`agent-plugins` 出口守卫标准积木：统一挂载语种约束与未完成将来时出口 Hook。"""

    name: str = "egress"
    version: str = __version__

    def __init__(
        self,
        *,
        language_hook: ReplyLanguageExitGateHook | None = None,
        unfinished_hook: UnfinishedTenseExitGateHook | None = None,
        enable_language_guard: bool = True,
        enable_unfinished_guard: bool = True,
        fallback_profiles: Mapping[str, ModeFallbackProfile] | None = None,
    ) -> None:
        self.language_hook = (
            language_hook
            if language_hook is not None
            else (ReplyLanguageExitGateHook() if enable_language_guard else None)
        )
        self.unfinished_hook = (
            unfinished_hook
            if unfinished_hook is not None
            else (UnfinishedTenseExitGateHook() if enable_unfinished_guard else None)
        )
        self.fallback_profiles: dict[str, ModeFallbackProfile] = (
            dict(fallback_profiles)
            if fallback_profiles is not None
            else build_bi_ops_fallback_profiles()
        )

    def install(self, app: AgentRuntimeApp) -> None:
        """向控制平面挂载已启用的出口守卫 Hook。"""
        if self.unfinished_hook is not None:
            app.register_hook(self.unfinished_hook)
        if self.language_hook is not None:
            app.register_hook(self.language_hook)


__all__ = [
    "DEFAULT_BUSINESS_FALLBACK_PROFILE",
    "DEFAULT_LANGUAGE_FALLBACK_REPLY",
    "DEFAULT_TECHNICAL_FALLBACK_PROFILE",
    "DEFAULT_ZH_FALLBACK_PROFILES",
    "EgressCapability",
    "LanguageEnforcedCallback",
    "ReplyLanguageConfig",
    "ReplyLanguageExitGateHook",
    "UNFINISHED_OPENING",
    "UnfinishedTenseExitGateHook",
    "UserTextResolverFn",
    "build_bi_ops_fallback_profiles",
    "is_english_dominant",
    "language_ratio",
    "looks_unfinished",
]
