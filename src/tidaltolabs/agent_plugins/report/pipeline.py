"""四阶段无业务硬编码专项报告流水线、图表/Mermaid 围栏保护与单轮去重守卫。"""

from __future__ import annotations

import asyncio
import inspect
import re
import uuid
from collections.abc import Awaitable, Callable, Collection
from typing import Any

from tidaltolabs.agent_core import (
    AfterToolOutcome,
    AgentContext,
    AgentRuntimeApp,
    ArtifactResult,
    CoreError,
    ExitAccept,
    ExitForceContinue,
    ExitVerdict,
    ModeSpec,
    RouteContinue,
    RouteDispatchAsync,
    RouteVerdict,
    ToolCallRequest,
    ToolResult,
    ToolRiskLevel,
    ToolSpec,
    TurnInput,
    local_tool,
)
from tidaltolabs.agent_llm import ChatOptions, LlmMessage

from tidaltolabs.agent_plugins.pdf.client import PdfRenderClient, PdfRenderRequest

EvidenceCollectorFn = Callable[[str, dict[str, Any], AgentContext], Awaitable[str]]

_ECHARTS_FENCE_RE = re.compile(r"```echarts\s*\n([\s\S]*?)```", re.IGNORECASE)
_MERMAID_FENCE_RE = re.compile(r"```mermaid\s*\n([\s\S]*?)```", re.IGNORECASE)

_REPORT_DISPATCHED_KEY = "report_dispatched_in_turn"


def sanitize_report_markdown(markdown_text: str) -> tuple[str, int, int]:
    """校验并净化报告中的 ECharts 与 Mermaid 围栏，返回 `(净化正文, 合法图表数, 合法结构图数)`。"""
    if not markdown_text:
        return "", 0, 0
    try:
        from tidaltolabs.markdown_echarts import (
            EChartsFenceError,
            extract_and_validate_echarts_fences,
            parse_echarts_fence,
        )
        from tidaltolabs.markdown_mermaid import MermaidDiagramError, normalize_mermaid_code
    except ImportError as exc:
        raise CoreError(
            "REPORT_DEPENDENCY_MISSING",
            "缺少报告图表校验依赖，请执行 `pip install tidaltolabs-agent-plugins[report]`。",
            status_code=500,
        ) from exc

    def _clean_echarts(match: re.Match[str]) -> str:
        raw_yaml = match.group(1)
        try:
            parse_echarts_fence(raw_yaml)
            return match.group(0)
        except EChartsFenceError:
            return "\n<!-- [已拦截不合规 ECharts 图表围栏] -->\n"

    def _clean_mermaid(match: re.Match[str]) -> str:
        raw_code = match.group(1)
        try:
            _, normalized = normalize_mermaid_code(raw_code)
            return f"```mermaid\n{normalized}\n```"
        except MermaidDiagramError:
            return "\n<!-- [已拦截不合规 Mermaid 结构图] -->\n"

    step1 = _ECHARTS_FENCE_RE.sub(_clean_echarts, markdown_text)
    cleaned = _MERMAID_FENCE_RE.sub(_clean_mermaid, step1)
    valid_echarts = len(extract_and_validate_echarts_fences(cleaned))
    valid_mermaid = len(_MERMAID_FENCE_RE.findall(cleaned))
    return cleaned.strip(), valid_echarts, valid_mermaid


PlanPromptBuilderFn = Callable[[str, dict[str, Any], AgentContext], tuple[str, str]]
DraftPromptBuilderFn = Callable[[str, str, str, dict[str, Any], AgentContext], tuple[str, str]]
ReportChatOptionsBuilderFn = Callable[[str, dict[str, Any], AgentContext], ChatOptions]


class DeepReportExecutor:
    """四阶段无业务状态专项报告异步执行器（Plan -> Gather -> Draft -> Validate/Export）。"""

    def __init__(
        self,
        *,
        chat_slot: str = "chat.main",
        evidence_collector: EvidenceCollectorFn | None = None,
        pdf_client: PdfRenderClient | None = None,
        default_theme: str = "formal-report",
        plan_prompt_builder: PlanPromptBuilderFn | None = None,
        draft_prompt_builder: DraftPromptBuilderFn | None = None,
        chat_options_builder: ReportChatOptionsBuilderFn | None = None,
        is_cancelled: Callable[[], Awaitable[bool]] | None = None,
        allow_fallback_on_error: bool = False,
    ) -> None:
        self._chat_slot = chat_slot
        self._collector = evidence_collector
        self._pdf_client = pdf_client
        self._default_theme = default_theme
        self._plan_prompt_builder = plan_prompt_builder
        self._draft_prompt_builder = draft_prompt_builder
        self._chat_options_builder = chat_options_builder
        self._is_cancelled = is_cancelled
        self._allow_fallback_on_error = allow_fallback_on_error

    @property
    def task_kind(self) -> str:
        return "deep_report"

    async def _check_cancelled(self, ctx: AgentContext | None = None) -> None:
        cancel_probe = ctx.extras.get("_is_cancelled") if ctx is not None else None
        probe = cancel_probe if callable(cancel_probe) else self._is_cancelled
        if callable(probe):
            res = probe()
            if inspect.isawaitable(res):
                res = await res
            if res:
                raise asyncio.CancelledError("深度报告任务已被取消")

    async def _complete_llm(
        self,
        ctx: AgentContext,
        system_prompt: str,
        user_prompt: str,
        *,
        stage: str,
        payload: dict[str, Any],
    ) -> str | None:
        try:
            client = ctx.llm.chat(self._chat_slot)
            opts = (
                self._chat_options_builder(stage, payload, ctx)
                if self._chat_options_builder is not None
                else ChatOptions(temperature=0.2)
            )
            resp = await client.complete(
                [LlmMessage.text("system", system_prompt), LlmMessage.text("user", user_prompt)],
                options=opts,
            )
            text = resp.content.strip()
            if not text and not self._allow_fallback_on_error:
                raise CoreError("REPORT_EMPTY_LLM_RESPONSE", f"深度报告 {stage} 阶段模型返回空响应", status_code=502)
            return text or None
        except Exception:
            if not self._allow_fallback_on_error:
                raise
            return None

    async def run(
        self,
        task_uid: str,
        payload: dict[str, Any],
        ctx: AgentContext,
        progress: Callable[[str, int, str], Awaitable[None]],
    ) -> ArtifactResult:
        _ = task_uid
        topic = str(payload.get("topic") or payload.get("title") or "专项分析报告").strip()
        output_format = str(payload.get("output_format") or "markdown").lower()
        title = str(payload.get("title") or f"{topic[:24]}专项报告")

        await self._check_cancelled(ctx)
        # 阶段 1：规划分析大纲
        await progress("plan", 15, f"正在规划《{title}》分析提纲")
        plan_sys, plan_usr = (
            self._plan_prompt_builder(topic, payload, ctx)
            if self._plan_prompt_builder is not None
            else (
                "你是严谨的商业与技术研究专家，请给出简洁的3节Markdown报告提纲。",
                f"专题：{topic}",
            )
        )
        outline = await self._complete_llm(ctx, plan_sys, plan_usr, stage="plan", payload=payload)
        if outline is None:
            outline = "1. 背景与核心目标\n2. 关键指标与事实依据\n3. 结论与行动建议"

        await self._check_cancelled(ctx)
        # 阶段 2：外部证据采集（完全通过注入回调解锁特定业务数据）
        await progress("gather", 45, "正在采集并整合多维分析证据")
        if self._collector is not None:
            evidence = await self._collector(topic, payload, ctx)
        else:
            evidence = str(payload.get("evidence_context") or f"围绕「{topic}」的核查上下文与既定事实。")

        await self._check_cancelled(ctx)
        # 阶段 3：成稿生成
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
        # 阶段 4：图表与结构图围栏安全校验及产物导出
        await progress("validate_and_export", 95, "正在校验图表/结构图安全性并封装交付物")
        cleaned_md, chart_cnt, mermaid_cnt = sanitize_report_markdown(draft)
        summary_meta: dict[str, Any] = {
            "title": title,
            "chartCount": chart_cnt,
            "mermaidCount": mermaid_cnt,
            "format": output_format,
        }

        safe_name = re.sub(r'[\\/:*?"<>|\r\n\x00]+', "_", title).replace("..", "_").strip(" ._") or "report"
        if output_format == "pdf" and self._pdf_client is not None:
            pdf_bytes = await self._pdf_client.render_pdf(
                PdfRenderRequest(markdown=cleaned_md, title=title, theme=self._default_theme)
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


class ReportFastRouteHook:
    """可选的 System 0 轮前快车道路由 Hook：匹配专项报告直连词时跳过 ReAct 直接派发任务。"""

    def __init__(
        self,
        *,
        order: int = 20,
        trigger_keywords: tuple[str, ...] = ("生成专项报告", "导出深度报告"),
    ) -> None:
        self.order = order
        self._keywords = trigger_keywords

    async def route(self, turn: TurnInput, mode: ModeSpec, ctx: AgentContext) -> RouteVerdict:
        _ = (mode, ctx)
        if any(kw in turn.message for kw in self._keywords):
            ctx_extras = getattr(ctx, "extras", None)
            if isinstance(ctx_extras, dict):
                ctx_extras[_REPORT_DISPATCHED_KEY] = True
            return RouteDispatchAsync(
                task_kind="deep_report",
                payload={
                    "taskUid": f"rpt_{uuid.uuid4().hex[:10]}",
                    "topic": turn.message,
                    "title": f"{turn.message[:20]}专项报告",
                },
                immediate_reply="已为您发起异步深度专项报告生成任务，完成后卡片将自动呈现在对话中。",
            )
        return RouteContinue()


class SingleReportPerTurnGateHook:
    """记录报告派发状态并在 PreExit 拦截无实物承诺的空口回执，避免单轮重复或空跑。"""

    def __init__(
        self,
        *,
        order: int = 20,
        require_dispatch_when_promised: bool = True,
        tool_names: Collection[str] = ("delegate_deep_report",),
        promise_phrases: tuple[str, ...] = ("报告已加入后台生成",),
    ) -> None:
        self.order = order
        self._require_dispatch = require_dispatch_when_promised
        self._tool_names = frozenset(tool_names)
        self._promise_phrases = tuple(promise_phrases)

    async def after_tool(
        self,
        call: ToolCallRequest,
        result: ToolResult,
        spec: ToolSpec,
        mode: ModeSpec,
        ctx: AgentContext,
    ) -> AfterToolOutcome:
        _ = (spec, mode)
        if call.name in self._tool_names and result.ok:
            ctx.extras[_REPORT_DISPATCHED_KEY] = True
        return AfterToolOutcome(observation_text=result.text)

    async def check_exit(self, draft_text: str, mode: ModeSpec, ctx: AgentContext) -> ExitVerdict:
        _ = mode
        if (
            self._require_dispatch
            and any(phrase in draft_text for phrase in self._promise_phrases)
            and not ctx.extras.get(_REPORT_DISPATCHED_KEY)
        ):
            target_tools = " / ".join(sorted(self._tool_names))
            return ExitForceContinue(
                nudge_message=f"检测到回复宣称已启动报告任务，但尚未调用 {target_tools}；请实际调用工具后再结束。"
            )
        return ExitAccept(final_text=draft_text)


class ReportCapability:
    """专项深度报告标准积木，统一注入工具、System 0 守卫/路由 Hook 与四阶段异步执行器。"""

    def __init__(
        self,
        *,
        chat_slot: str = "chat.main",
        evidence_collector: EvidenceCollectorFn | None = None,
        pdf_client: PdfRenderClient | None = None,
        enable_fast_route: bool = False,
        modes: tuple[str, ...] = (),
    ) -> None:
        self._chat_slot = chat_slot
        self._collector = evidence_collector
        self._pdf_client = pdf_client
        self._enable_fast_route = enable_fast_route
        self._modes = frozenset(modes)

    @property
    def name(self) -> str:
        return "report"

    @property
    def version(self) -> str:
        return "1.0.0b2"

    def install(self, app: AgentRuntimeApp) -> None:
        """向控制平面挂载深度报告异步执行器、委派工具及去重守卫 Hook。"""
        app.register_executor(
            DeepReportExecutor(
                chat_slot=self._chat_slot,
                evidence_collector=self._collector,
                pdf_client=self._pdf_client,
            )
        )
        if self._enable_fast_route:
            app.register_hook(ReportFastRouteHook())
        app.register_hook(SingleReportPerTurnGateHook())

        @local_tool(
            name="delegate_deep_report",
            description="在确认需要长篇深度分析报告时，发起异步四阶段专项报告生成任务（单轮最多调用一次）。",
            parameters_schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "报告标题"},
                    "topic": {"type": "string", "description": "需要深入剖析的业务/技术专题"},
                    "output_format": {
                        "type": "string",
                        "enum": ["markdown", "pdf"],
                        "description": "产出格式，默认 markdown",
                    },
                },
                "required": ["topic"],
            },
            modes=self._modes,
            risk_level=ToolRiskLevel.READ,
            pack="delivery",
            stage="生成报告",
            title="发起深度专项报告",
        )
        async def delegate_deep_report(args: dict[str, Any], ctx: AgentContext) -> ToolResult:
            if ctx.extras.get(_REPORT_DISPATCHED_KEY):
                return ToolResult(
                    ok=False,
                    error_code="REPORT_DUPLICATE_IN_TURN",
                    error_message="同一轮次内已发起过一次深度报告任务，请勿重复派发。",
                )
            ctx.extras[_REPORT_DISPATCHED_KEY] = True
            task_uid = f"rpt_{uuid.uuid4().hex[:10]}"
            title = str(args.get("title") or f"{str(args.get('topic', '专项'))[:20]}报告")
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
                            "summaryPayload": dict(args),
                        },
                    }
                ],
            )

        app.register_tool(delegate_deep_report)
