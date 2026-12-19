"""四阶段无业务硬编码专项报告异步执行器（Plan -> Gather -> Draft -> SinglePass Validate/Export）。"""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import Awaitable, Callable
from typing import Any

from tidaltolabs.agent_core import AgentContext, ArtifactResult, CoreError
from tidaltolabs.agent_llm import ChatOptions, LlmMessage

from tidaltolabs.agent_plugins.report.config import ReportExecutionConfig, ReportPostProcessConfig
from tidaltolabs.agent_plugins.report.postprocess import process_report_markdown_single_pass


class DeepReportExecutor:
    """四阶段无业务状态专项报告异步执行器（接收聚合 Config 对象）。"""

    def __init__(
        self,
        *,
        execution: ReportExecutionConfig | None = None,
        post_process: ReportPostProcessConfig | None = None,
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

    @property
    def task_kind(self) -> str:
        return "deep_report"

    async def _check_cancelled(self, ctx: AgentContext | None = None) -> None:
        if ctx is not None and await ctx.is_cancelled():
            raise asyncio.CancelledError("深度报告任务已被取消")
        if self._is_cancelled is not None and await self._is_cancelled():
            raise asyncio.CancelledError("深度报告任务已被取消")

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
                raise CoreError("REPORT_EMPTY_LLM_RESPONSE", f"深度报告 {stage} 阶段模型返回空响应", status_code=502)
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
        topic = str(payload.get("topic") or payload.get("title") or "专项分析报告").strip()
        output_format = str(payload.get("output_format") or "markdown").lower()
        title = str(payload.get("title") or f"{topic[:24]}专项报告")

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
            await progress("plan", 15, f"已采用确认大纲，跳过大纲规划直奔《{title}》证据采集")
        else:
            await progress("plan", 15, f"正在规划《{title}》分析提纲")
            plan_sys, plan_usr = (
                self._plan_prompt_builder(topic, payload, ctx)
                if self._plan_prompt_builder is not None
                else (
                    "你是严谨的商业与技术研究专家，请给出简洁的3节Markdown报告提纲。",
                    f"专题：{topic}",
                )
            )
            outline_cand = await self._complete_llm(ctx, plan_sys, plan_usr, stage="plan", payload=payload)
            if outline_cand is None:
                custom_fallback = (
                    self._fallback_outline_builder(topic, payload, ctx).strip()
                    if self._fallback_outline_builder is not None
                    else ""
                )
                outline = custom_fallback or "1. 背景与核心目标\n2. 关键指标与事实依据\n3. 结论与行动建议"
            else:
                outline = outline_cand

        await self._check_cancelled(ctx)
        await progress("gather", 45, "正在采集并整合多维分析证据")
        gather_timeout = self._stage_timeouts.get("gather")
        if self._collector is not None:
            gather_coro = self._collector(topic, payload, ctx)
            evidence = (
                await asyncio.wait_for(gather_coro, timeout=gather_timeout)
                if gather_timeout is not None
                else await gather_coro
            )
        else:
            evidence = str(payload.get("evidence_context") or f"围绕「{topic}」的核查上下文与既定事实。")

        await self._check_cancelled(ctx)
        await progress("draft", 75, "正在撰写正文并合成可视化图表")
        draft_sys, draft_usr = (
            self._draft_prompt_builder(title, outline, evidence, payload, ctx)
            if self._draft_prompt_builder is not None
            else (
                "基于大纲与事实证据撰写专业 Markdown 报告；严禁编造未提供的数值。",
                f"标题：{title}\n提纲：\n{outline}\n\n事实证据：\n{evidence}",
            )
        )
        draft = await self._complete_llm(ctx, draft_sys, draft_usr, stage="draft", payload=payload)
        if draft is None:
            draft = f"# {title}\n\n## 一、规划大纲\n{outline}\n\n## 二、事实证据\n{evidence}\n"

        await self._check_cancelled(ctx)
        # 阶段 4：合并为单趟 CommonMark 后处理（split_commonmark_blocks 仅调 1 次）
        await progress("validate_and_export", 95, "正在校验图表/结构图安全性并封装交付物")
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
            if self._pdf_client is not None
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
            summary_meta["fallbackReason"] = "未配置 PDF 渲染客户端，已自动降级为 Markdown"

        safe_name = re.sub(r'[\\/:*?"<>|\r\n\x00]+', "_", title).replace("..", "_").strip(" ._") or "report"
        if effective_format == "pdf" and self._pdf_client is not None:
            from tidaltolabs.agent_plugins.pdf.client import PdfRenderRequest

            render_timeout = self._stage_timeouts.get("render")
            render_coro = self._pdf_client.render_pdf(
                PdfRenderRequest(markdown=cleaned_md, title=title, theme=req_theme)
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
