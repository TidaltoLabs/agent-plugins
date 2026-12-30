"""四阶段无业务硬编码专项报告异步执行器（Plan -> Gather -> Draft -> SinglePass Validate/Export）。"""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import Awaitable, Callable
from typing import Any

from tidaltolabs.agent_core import AgentContext, ArtifactResult, CoreError
from tidaltolabs.agent_llm import ChatOptions, LlmMessage

from tidaltolabs.agent_plugins._i18n import (
    PluginLocale,
    extract_explicit_locale,
    get_plugin_message,
    resolve_plugin_locale,
)
from tidaltolabs.agent_plugins.report.config import ReportExecutionConfig, ReportPostProcessConfig
from tidaltolabs.agent_plugins.report.postprocess import process_report_markdown_single_pass


class DeepReportExecutor:
    """四阶段无业务状态专项报告异步执行器（接收聚合 Config 对象）。"""

    def __init__(
        self,
        *,
        execution: ReportExecutionConfig | None = None,
        post_process: ReportPostProcessConfig | None = None,
        locale: str | None = None,
    ) -> None:
        exec_cfg = execution or ReportExecutionConfig()
        pp_cfg = post_process or ReportPostProcessConfig()
        self._execution = exec_cfg
        self._post_process = pp_cfg
        self._chat_slot = exec_cfg.chat_slot
        self._collector = exec_cfg.evidence_collector
        self._pdf_client = exec_cfg.pdf_client
        cleaned_theme = str(exec_cfg.default_theme).strip() if exec_cfg.default_theme is not None else ""
        self._default_theme: str | None = cleaned_theme or None
        self._plan_prompt_builder = exec_cfg.plan_prompt_builder
        self._draft_prompt_builder = exec_cfg.draft_prompt_builder
        self._chat_options_builder = exec_cfg.chat_options_builder
        self._is_cancelled = exec_cfg.is_cancelled
        self._plan_fallback = True if exec_cfg.plan_fallback_on_error is None else bool(exec_cfg.plan_fallback_on_error)
        self._draft_fallback = (
            False if exec_cfg.draft_fallback_on_error is None else bool(exec_cfg.draft_fallback_on_error)
        )
        self._fallback_outline_builder = exec_cfg.fallback_outline_builder
        self._stage_timeouts = {str(k): max(0.1, float(v)) for k, v in (exec_cfg.stage_timeouts or {}).items()}
        self._post_process_markdown = pp_cfg.post_process_markdown
        self._invalid_fence_policy = pp_cfg.invalid_fence_policy
        self._extra_boilerplate_patterns = tuple(pp_cfg.extra_boilerplate_patterns)
        self._drop_zero_series_echarts = bool(pp_cfg.drop_zero_series_echarts)
        explicit_loc = extract_explicit_locale(locale if locale is not None else exec_cfg.locale)
        self._explicit_catalog: PluginLocale | None = explicit_loc
        self._locale: PluginLocale = explicit_loc or "zh"

    def bind_prompt_catalog(self, catalog: Any) -> None:
        """在未显式指定 `locale` 时自动跟随控制平面的 `PromptCatalog`。"""
        if self._explicit_catalog is None:
            self._locale = resolve_plugin_locale(catalog, default=self._locale)

    @property
    def task_kind(self) -> str:
        return "deep_report"

    async def _check_cancelled(self, ctx: AgentContext | None = None) -> None:
        cancel_msg = get_plugin_message("report.exec.cancelled", self._locale)
        if ctx is not None and await ctx.is_cancelled():
            raise asyncio.CancelledError(cancel_msg)
        if self._is_cancelled is not None and await self._is_cancelled():
            raise asyncio.CancelledError(cancel_msg)

    def _stage_allow_fallback(self, stage: str) -> bool:
        return self._plan_fallback if stage == "plan" else self._draft_fallback

    async def _complete_llm(
        self,
        ctx: AgentContext,
        system_prompt: str,
        user_prompt: str,
        *,
        stage: str,
        payload: dict[str, Any],
    ) -> str | None:
        allow_fallback = self._stage_allow_fallback(stage)
        timeout_sec = self._stage_timeouts.get(stage)
        try:
            client = ctx.llm.chat(self._chat_slot)
            opts = (
                self._chat_options_builder(stage, payload, ctx)
                if self._chat_options_builder is not None
                else ChatOptions(temperature=0.2)
            )
            coro = client.complete(
                [LlmMessage.text("system", system_prompt), LlmMessage.text("user", user_prompt)],
                options=opts,
            )
            resp = await asyncio.wait_for(coro, timeout=timeout_sec) if timeout_sec is not None else await coro
            text = resp.content.strip()
            if not text and not allow_fallback:
                raise CoreError(
                    "REPORT_EMPTY_LLM_RESPONSE",
                    get_plugin_message("report.exec.empty_llm", self._locale, stage=stage),
                    status_code=502,
                )
            return text or None
        except asyncio.CancelledError:
            raise
        except Exception:
            if not allow_fallback:
                raise
            return None

    async def run(
        self,
        task_uid: str,
        payload: dict[str, Any],
        ctx: AgentContext,
        progress: Callable[[str, int, str], Awaitable[None]],
    ) -> ArtifactResult:
        """执行完整四阶段深度报告生成流水线并返回 Markdown 或 PDF 产物。"""
        _ = task_uid
        loc = self._locale
        topic = str(
            payload.get("topic") or payload.get("title") or get_plugin_message("report.exec.default_topic", loc)
        ).strip()
        output_format = str(payload.get("output_format") or "markdown").lower()
        title = str(
            payload.get("title") or f"{topic[:24]}{get_plugin_message('report.exec.default_title_suffix', loc)}"
        )

        await self._check_cancelled(ctx)
        raw_locked = payload.get("locked_outline")
        outline_locked = False
        outline_cand: str | None = None
        if isinstance(raw_locked, str) and raw_locked.strip():
            outline_cand = raw_locked.strip()
            outline_locked = True
        elif isinstance(raw_locked, (list, tuple)):
            joined_locked = "\n".join(str(x).strip() for x in raw_locked if str(x).strip())
            if joined_locked:
                outline_cand = joined_locked
                outline_locked = True

        if outline_locked and outline_cand is not None:
            outline = outline_cand
            await progress("plan", 15, get_plugin_message("report.exec.plan_locked", loc, title=title))
        else:
            await progress("plan", 15, get_plugin_message("report.exec.plan_running", loc, title=title))
            plan_sys, plan_usr = (
                self._plan_prompt_builder(topic, payload, ctx)
                if self._plan_prompt_builder is not None
                else (
                    get_plugin_message("report.exec.plan_sys", loc),
                    get_plugin_message("report.exec.plan_user", loc, topic=topic),
                )
            )
            outline_cand = await self._complete_llm(ctx, plan_sys, plan_usr, stage="plan", payload=payload)
            if outline_cand is None:
                custom_fallback = (
                    self._fallback_outline_builder(topic, payload, ctx).strip()
                    if self._fallback_outline_builder is not None
                    else ""
                )
                outline = custom_fallback or get_plugin_message("report.exec.fallback_outline", loc)
            else:
                outline = outline_cand

        await self._check_cancelled(ctx)
        await progress("gather", 45, get_plugin_message("report.exec.gather_running", loc))
        gather_timeout = self._stage_timeouts.get("gather")
        if self._collector is not None:
            gather_coro = self._collector(topic, payload, ctx)
            evidence = (
                await asyncio.wait_for(gather_coro, timeout=gather_timeout)
                if gather_timeout is not None
                else await gather_coro
            )
        else:
            evidence = str(
                payload.get("evidence_context") or get_plugin_message("report.exec.default_evidence", loc, topic=topic)
            )

        await self._check_cancelled(ctx)
        await progress("draft", 75, get_plugin_message("report.exec.draft_running", loc))
        draft_sys, draft_usr = (
            self._draft_prompt_builder(title, outline, evidence, payload, ctx)
            if self._draft_prompt_builder is not None
            else (
                get_plugin_message("report.exec.draft_sys", loc),
                get_plugin_message(
                    "report.exec.draft_user",
                    loc,
                    title=title,
                    outline=outline,
                    evidence=evidence,
                ),
            )
        )
        draft = await self._complete_llm(ctx, draft_sys, draft_usr, stage="draft", payload=payload)
        if draft is None:
            draft = get_plugin_message(
                "report.exec.fallback_draft",
                loc,
                title=title,
                outline=outline,
                evidence=evidence,
            )

        await self._check_cancelled(ctx)
        # 阶段 4：合并为单趟 CommonMark 后处理（split_commonmark_blocks 仅调 1 次）
        await progress("validate_and_export", 95, get_plugin_message("report.exec.validate_running", loc))
        cleaned_md, chart_cnt, mermaid_cnt = process_report_markdown_single_pass(
            draft,
            extra_boilerplate_patterns=self._extra_boilerplate_patterns,
            drop_zero_series_echarts=self._drop_zero_series_echarts,
            invalid_fence_policy=self._invalid_fence_policy,
            strict_validate_fences=True,
        )
        cleaned_md = cleaned_md.strip("\n")
        if self._post_process_markdown is not None:
            processed = self._post_process_markdown(cleaned_md, payload, ctx)
            if inspect.isawaitable(processed):
                processed = await processed
            if isinstance(processed, str):
                cleaned_md = processed

        pdf_fallback = output_format == "pdf" and self._pdf_client is None
        effective_format = "markdown" if pdf_fallback else output_format
        raw_req_theme = payload.get("theme")
        req_theme = (
            str(raw_req_theme).strip()
            if raw_req_theme is not None and str(raw_req_theme).strip()
            else self._default_theme
        )
        effective_theme = (
            self._pdf_client.resolve_effective_theme(req_theme)
            if self._pdf_client is not None and hasattr(self._pdf_client, "resolve_effective_theme")
            else (req_theme or "formal-report")
        )
        summary_meta: dict[str, Any] = {
            "title": title,
            "chartCount": chart_cnt,
            "mermaidCount": mermaid_cnt,
            "format": effective_format,
            "outlineLocked": outline_locked,
            "theme": effective_theme,
        }
        if pdf_fallback:
            summary_meta["pdfFallback"] = True
            summary_meta["fallbackReason"] = get_plugin_message("report.exec.pdf_fallback_reason", loc)

        safe_name = re.sub(r'[\\/:*?"<>|\r\n\x00]+', "_", title).replace("..", "_").strip(" ._") or "report"
        if effective_format == "pdf" and self._pdf_client is not None:
            from tidaltolabs.agent_plugins.pdf.client import _build_pdf_render_request

            render_timeout = self._stage_timeouts.get("render")
            render_coro = self._pdf_client.render_pdf(
                _build_pdf_render_request(self._pdf_client, markdown=cleaned_md, title=title, theme=req_theme)
            )
            pdf_bytes = (
                await asyncio.wait_for(render_coro, timeout=render_timeout)
                if render_timeout is not None
                else await render_coro
            )
            return ArtifactResult(
                filename=f"{safe_name}.pdf",
                mime_type="application/pdf",
                content=pdf_bytes,
                summary_payload=summary_meta,
            )

        return ArtifactResult(
            filename=f"{safe_name}.md",
            mime_type="text/markdown",
            content=cleaned_md.encode("utf-8"),
            summary_payload=summary_meta,
        )


__all__ = ["DeepReportExecutor"]
