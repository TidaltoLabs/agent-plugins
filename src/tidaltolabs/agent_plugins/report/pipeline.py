"""专项深度报告能力门面（聚合 Config 装配、执行器、快车道/去重 Hook 与多轮 HITL 确认）。"""

from __future__ import annotations

import inspect
import logging
import uuid
from collections.abc import Mapping
from typing import Any, Literal

from tidaltolabs.agent_core import AgentContext, AgentRuntimeApp, ToolResult, ToolRiskLevel, local_tool
from tidaltolabs.agent_core.hooks import RouteHitlPause, RouteVerdict
from tidaltolabs.agent_runtime.hitl_store import HitlDraft, InMemoryHitlDraftStore

from tidaltolabs.agent_plugins._i18n import get_plugin_message, resolve_app_locale
from tidaltolabs.agent_plugins._version import __version__
from tidaltolabs.agent_plugins.hitl_confirm import (
    HitlCallbacks,
    HitlConfirmConfig,
    HitlPolicyConfig,
    HitlUiDefaults,
    MultiRoundHitlConfirmHook,
    strip_protected_dict_keys,
)
from tidaltolabs.agent_plugins.report.config import ReportPipelineConfig
from tidaltolabs.agent_plugins.report.executor import DeepReportExecutor
from tidaltolabs.agent_plugins.report.hitl import (
    ReportOutlineDraft,
    ReportPlanHitlSpec,
    build_report_confirm_request,
)
from tidaltolabs.agent_plugins.report.hooks import (
    REPORT_DISPATCHED_KEY,
    ReportFastRouteHook,
    SingleReportPerTurnGateHook,
)
from tidaltolabs.agent_plugins.report.postprocess import process_report_markdown_single_pass

logger = logging.getLogger(__name__)


def sanitize_report_markdown(
    markdown_text: str,
    *,
    invalid_fence_policy: Literal["comment", "drop", "keep"] = "comment",
) -> tuple[str, int, int]:
    """按严格 CommonMark 围栏状态机单趟校验并净化 ECharts/Mermaid 围栏。"""
    cleaned, chart_cnt, mermaid_cnt = process_report_markdown_single_pass(
        markdown_text,
        drop_zero_series_echarts=False,
        invalid_fence_policy=invalid_fence_policy,
        strict_validate_fences=True,
    )
    return cleaned.strip("\n"), chart_cnt, mermaid_cnt


class ReportCapability:
    """专项深度报告标准积木，统一通过 `ReportPipelineConfig` 装配执行器、工具与多轮 HITL。"""

    def __init__(
        self,
        *,
        config: ReportPipelineConfig | None = None,
        executor: DeepReportExecutor | None = None,
    ) -> None:
        self._config = config or ReportPipelineConfig()
        self._executor = executor

    @property
    def name(self) -> str:
        return "report"

    @property
    def version(self) -> str:
        return __version__

    @property
    def config(self) -> ReportPipelineConfig:
        """返回当前报告能力流水线配置对象。"""
        return self._config

    def install(self, app: AgentRuntimeApp) -> None:
        """向控制平面挂载深度报告异步执行器、委派工具、去重守卫 Hook 及可选多轮 HITL 确认 Hook。"""
        exec_cfg = self._config.execution
        pp_cfg = self._config.post_process
        hitl_cfg = self._config.hitl
        modes = frozenset(self._config.modes)
        protected_keys = tuple(hitl_cfg.protected_arg_keys)
        max_revisions = max(0, int(hitl_cfg.max_revisions))

        app_locale = resolve_app_locale(app)
        eff_locale = exec_cfg.locale if exec_cfg.locale is not None else (app_locale or "zh")
        if self._executor is not None:
            eff_executor = self._executor
        else:
            eff_executor = DeepReportExecutor(
                execution=exec_cfg,
                post_process=pp_cfg,
                locale=exec_cfg.locale if exec_cfg.locale is not None else app_locale,
            )
        app.register_executor(eff_executor)
        if self._config.enable_fast_route:
            if hitl_cfg.require_confirmation:
                logger.warning(
                    "[agent_plugins.report] 同时开启 enable_fast_route 与 require_confirmation "
                    "时自动跳过快车道直发，防止绕过多轮 HITL 确认"
                )
            else:
                app.register_hook(ReportFastRouteHook(modes=modes or None))

        if hitl_cfg.require_confirmation:
            store = hitl_cfg.draft_store or InMemoryHitlDraftStore()
            draft_ttl_seconds = 1800
            default_theme = str(exec_cfg.default_theme).strip() if exec_cfg.default_theme else None
            inferred_theme = default_theme or (
                exec_cfg.pdf_client.resolve_effective_theme(None)
                if exec_cfg.pdf_client is not None and hasattr(exec_cfg.pdf_client, "resolve_effective_theme")
                else None
            )
            eff_confirm_spec = hitl_cfg.confirm_spec or (
                ReportPlanHitlSpec(default_theme=inferred_theme) if inferred_theme is not None else None
            )

            def _mark_dispatched(_draft: HitlDraft, _payload: dict[str, Any], ctx: AgentContext) -> None:
                ctx.extras[REPORT_DISPATCHED_KEY] = True

            def _default_dispatch_builder(
                draft: HitlDraft,
                user_values: Mapping[str, Any],
                _ctx: AgentContext,
            ) -> dict[str, Any]:
                """在空表单确认时也完整保留草案大纲（`locked_outline` / `outline`）与受保护载荷。"""
                merged = {
                    **draft.public_args,
                    **dict(user_values),
                    **draft.protected_payload,
                }
                if not merged.get("locked_outline"):
                    fallback_outline = (
                        merged.get("outline")
                        or draft.public_args.get("locked_outline")
                        or draft.public_args.get("outline")
                    )
                    if isinstance(fallback_outline, (list, tuple)):
                        joined = "\n".join(str(x).strip() for x in fallback_outline if str(x).strip())
                        if joined:
                            merged["locked_outline"] = joined
                    elif isinstance(fallback_outline, str) and fallback_outline.strip():
                        merged["locked_outline"] = fallback_outline.strip()
                    else:
                        merged["locked_outline"] = "1. 背景与核心目标\n2. 关键指标与事实依据\n3. 问题诊断与行动建议"
                if eff_confirm_spec is not None:
                    if eff_confirm_spec.locked_theme is not None:
                        merged["theme"] = eff_confirm_spec.locked_theme
                    elif not merged.get("theme"):
                        merged["theme"] = eff_confirm_spec.default_theme
                    if eff_confirm_spec.locked_output_format is not None:
                        merged["output_format"] = eff_confirm_spec.locked_output_format
                return merged

            async def _default_outline_revise(
                draft: HitlDraft,
                user_values: dict[str, Any],
                custom_text: str,
                ctx: AgentContext,
            ) -> RouteVerdict | None:
                """无自定义意见时 0-LLM 原地更新草案重发确认卡；有意见时交由 outline_planner 或回流主循环。"""
                merged_pub = {**draft.public_args, **user_values}
                if custom_text:
                    if hitl_cfg.outline_planner is None:
                        return None
                    topic = str(merged_pub.get("topic") or draft.title or "专项分析报告")
                    planned = hitl_cfg.outline_planner(topic, merged_pub, custom_text, ctx)
                    if inspect.isawaitable(planned):
                        planned = await planned
                    if isinstance(planned, ReportOutlineDraft):
                        planned_outline = str(planned.outline or "").strip()
                        if planned_outline:
                            merged_pub["locked_outline"] = planned_outline
                        if planned.title:
                            merged_pub["title"] = planned.title
                        if planned.theme:
                            merged_pub["theme"] = planned.theme
                        if planned.output_format:
                            merged_pub["output_format"] = planned.output_format
                    else:
                        planned_text = str(planned or "").strip()
                        if planned_text:
                            merged_pub["locked_outline"] = planned_text

                next_draft_id = f"hitl_{draft.task_kind}_{uuid.uuid4().hex[:12]}"
                next_draft = HitlDraft(
                    draft_id=next_draft_id,
                    task_kind=draft.task_kind,
                    tool_name=draft.tool_name,
                    user_id=draft.user_id,
                    conversation_uid=draft.conversation_uid,
                    mode=draft.mode,
                    round_num=draft.round_num + 1,
                    max_revisions=draft.max_revisions,
                    title=str(merged_pub.get("title") or draft.title),
                    public_args=merged_pub,
                    protected_payload=dict(draft.protected_payload),
                    metadata=dict(draft.metadata),
                )
                saved_next = await store.save(next_draft, ttl_seconds=draft_ttl_seconds)
                try:
                    req = build_report_confirm_request(
                        saved_next,
                        spec=eff_confirm_spec,
                        locale=app_locale,
                    )
                except Exception:
                    await store.delete(saved_next.draft_id)
                    raise
                next_meta = dict(req.metadata or {})
                next_meta["taskKind"] = saved_next.task_kind
                expose = (
                    hitl_cfg.expose_tool_name_in_metadata(ctx)
                    if callable(hitl_cfg.expose_tool_name_in_metadata)
                    else hitl_cfg.expose_tool_name_in_metadata
                )
                if expose:
                    next_meta.setdefault("toolName", saved_next.tool_name)
                next_meta["round"] = saved_next.round_num
                next_meta["maxRevisions"] = saved_next.max_revisions
                next_meta["revisionsExhausted"] = saved_next.round_num >= saved_next.max_revisions
                eff_opts = (
                    [opt for opt in req.options if opt.id != "revise"]
                    if next_meta["revisionsExhausted"]
                    else list(req.options)
                )
                return RouteHitlPause(
                    request=req.model_copy(
                        update={
                            "request_id": saved_next.draft_id,
                            "options": eff_opts,
                            "metadata": next_meta,
                            "allow_custom_input": not bool(next_meta["revisionsExhausted"]),
                        }
                    )
                )

            app.register_hook(
                MultiRoundHitlConfirmHook(
                    HitlConfirmConfig(
                        tool_names=("delegate_deep_report",),
                        task_kind="deep_report",
                        draft_store=store,
                        request_builder=lambda draft, _ctx: build_report_confirm_request(
                            draft,
                            spec=eff_confirm_spec,
                            locale=app_locale,
                        ),
                        policy=HitlPolicyConfig(
                            confirm_policy=hitl_cfg.confirm_policy,
                            protected_arg_keys=protected_keys,
                            max_revisions=max_revisions,
                            ttl_seconds=draft_ttl_seconds,
                            modes=modes or None,
                        ),
                        callbacks=HitlCallbacks(
                            ambiguity_detector=hitl_cfg.ambiguity_detector,
                            dispatch_payload_builder=hitl_cfg.dispatch_payload_builder or _default_dispatch_builder,
                            draft_enricher=hitl_cfg.draft_enricher,
                            on_revise=hitl_cfg.on_revise or _default_outline_revise,
                            on_confirmed_dispatch=_mark_dispatched,
                            immediate_reply_builder=lambda _d, payload: get_plugin_message(
                                "report.hitl.immediate_reply",
                                eff_locale,
                                title=payload.get("title", get_plugin_message("report.hitl.default_topic", eff_locale)),
                            ),
                        ),
                        ui=HitlUiDefaults(
                            expose_tool_name_in_metadata=hitl_cfg.expose_tool_name_in_metadata,
                            locale=app_locale,
                        ),
                    )
                )
            )
        app.register_hook(SingleReportPerTurnGateHook(modes=modes or None))

        report_props: dict[str, Any] = {
            "title": {"type": "string", "description": "报告标题"},
            "topic": {"type": "string", "description": "需要深入剖析的业务/技术专题"},
            "output_format": {
                "type": "string",
                "enum": ["markdown", "pdf"],
                "description": "产出格式，默认 markdown",
            },
        }
        if hitl_cfg.require_confirmation:
            report_props["outline"] = {"type": "string", "description": "可选：拟定或修订后的报告章节大纲（多行文本）"}
            report_props["theme"] = {"type": "string", "description": "可选：排版主题标识"}

        @local_tool(
            name="delegate_deep_report",
            description="在确认需要长篇深度分析报告时，发起异步四阶段专项报告生成任务（单轮最多调用一次）。",
            parameters_schema={
                "type": "object",
                "properties": report_props,
                "required": ["topic"],
            },
            modes=modes,
            risk_level=ToolRiskLevel.READ,
            pack="delivery",
            stage="生成报告",
            title="发起深度专项报告",
        )
        async def delegate_deep_report(args: dict[str, Any], ctx: AgentContext) -> ToolResult:
            if ctx.extras.get(REPORT_DISPATCHED_KEY):
                return ToolResult(
                    ok=False,
                    error_code="REPORT_DUPLICATE_IN_TURN",
                    error_message="同一轮次内已发起过一次深度报告任务，请勿重复派发。",
                )
            ctx.extras[REPORT_DISPATCHED_KEY] = True
            task_uid = f"rpt_{uuid.uuid4().hex[:10]}"
            title = str(args.get("title") or f"{str(args.get('topic', '专项'))[:20]}报告")
            exec_payload = {**dict(args), "taskUid": task_uid, "title": title}
            if ctx.dispatch_payload_store is not None:
                await ctx.dispatch_payload_store.stash(task_uid, exec_payload)
            # P0-14：无论有无 stash store，公开摘要均执行递归脱敏
            summary_payload = strip_protected_dict_keys(exec_payload, protected_keys)
            return ToolResult(
                ok=True,
                text=f"报告任务「{title}」已提交（{task_uid}），完成后将交付到会话中。",
                data={"taskUid": task_uid, "title": title},
                extra_events=[
                    {
                        "event": "async_task_created",
                        "data": {
                            "taskUid": task_uid,
                            "taskType": "deep_report",
                            "title": title,
                            "status": "queued",
                            "summaryPayload": summary_payload,
                        },
                    }
                ],
            )

        app.register_tool(delegate_deep_report)


__all__ = [
    "DeepReportExecutor",
    "ReportCapability",
    "ReportFastRouteHook",
    "SingleReportPerTurnGateHook",
    "sanitize_report_markdown",
]
