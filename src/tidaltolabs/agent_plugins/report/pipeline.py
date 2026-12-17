"""四阶段无业务硬编码专项报告流水线、图表/Mermaid 围栏保护与单轮去重守卫。"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from tidaltolabs.agent_plugins.pdf.client import PdfRenderClient

from tidaltolabs.agent_core import (
    AfterToolOutcome,
    AgentContext,
    AgentRuntimeApp,
    ArtifactResult,
    CoreError,
    ExitAccept,
    ExitForceContinue,
    ExitVerdict,
    FailurePolicy,
    ModeSpec,
    RouteContinue,
    RouteDispatchAsync,
    RouteHitlPause,
    RouteVerdict,
    ToolCallRequest,
    ToolResult,
    ToolRiskLevel,
    ToolSpec,
    TurnInput,
    local_tool,
)
from tidaltolabs.agent_llm import ChatOptions, LlmMessage
from tidaltolabs.agent_protocol import HitlFormField, HitlOption, HitlRequestPayload

from tidaltolabs.agent_plugins._version import __version__
from tidaltolabs.agent_plugins.hitl_confirm import (
    DEFAULT_PROTECTED_ARG_KEYS,
    AmbiguityDetectorFn,
    DraftDispatchPayloadFn,
    DraftEnricherFn,
    HitlDraft,
    HitlDraftStore,
    InMemoryHitlDraftStore,
    MultiRoundHitlConfirmHook,
    ReviseHandlerFn,
)
from tidaltolabs.agent_plugins.report.postprocess import (
    audit_and_filter_echarts_fences,
    post_process_report_markdown,
)

logger = logging.getLogger(__name__)

EvidenceCollectorFn = Callable[[str, dict[str, Any], AgentContext], Awaitable[str]]
FallbackOutlineBuilderFn = Callable[[str, dict[str, Any], AgentContext], str]
PostProcessMarkdownFn = Callable[[str, dict[str, Any], AgentContext], str | Awaitable[str]]

_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})([^\r\n]*)$")
_REPORT_DISPATCHED_KEY = "report_dispatched_in_turn"


def sanitize_report_markdown(
    markdown_text: str,
    *,
    invalid_fence_policy: Literal["comment", "drop"] = "comment",
) -> tuple[str, int, int]:
    """按 CommonMark 围栏状态机校验并净化 ECharts/Mermaid 围栏，返回 `(净化正文, 合法图表数, 合法结构图数)`。"""
    if not markdown_text:
        return "", 0, 0
    try:
        from tidaltolabs.markdown_echarts import EChartsFenceError, parse_echarts_fence
        from tidaltolabs.markdown_mermaid import MermaidDiagramError, normalize_mermaid_code
    except ImportError as exc:
        raise CoreError(
            "REPORT_DEPENDENCY_MISSING",
            "缺少报告图表校验依赖，请执行 `pip install tidaltolabs-agent-plugins[report]`。",
            status_code=500,
        ) from exc

    lines = markdown_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out_lines: list[str] = []
    valid_echarts = 0
    valid_mermaid = 0

    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_lang = ""
    fence_indent = ""
    fence_open_line = ""
    fence_body: list[str] = []

    def _emit_fence(closed_line: str | None) -> None:
        nonlocal valid_echarts, valid_mermaid
        raw_body = "\n".join(fence_body)
        lang_low = fence_lang.lower()
        fallback_close = f"{fence_indent}{fence_char * fence_len}"
        if lang_low == "echarts":
            try:
                parse_echarts_fence(raw_body)
                valid_echarts += 1
                out_lines.append(fence_open_line)
                out_lines.extend(fence_body)
                out_lines.append(closed_line if closed_line is not None else fallback_close)
            except EChartsFenceError:
                if invalid_fence_policy == "comment":
                    out_lines.append("<!-- [已拦截不合规 ECharts 图表围栏] -->")
            return
        if lang_low == "mermaid":
            try:
                _, normalized = normalize_mermaid_code(raw_body)
                valid_mermaid += 1
                out_lines.append(f"{fence_indent}{fence_char * fence_len}mermaid")
                out_lines.extend(normalized.split("\n"))
                out_lines.append(closed_line if closed_line is not None else fallback_close)
            except MermaidDiagramError:
                if invalid_fence_policy == "comment":
                    out_lines.append("<!-- [已拦截不合规 Mermaid 结构图] -->")
            return
        out_lines.append(fence_open_line)
        out_lines.extend(fence_body)
        if closed_line is not None:
            out_lines.append(closed_line)

    for line in lines:
        if not in_fence:
            m = _FENCE_OPEN_RE.match(line)
            if m:
                marker, info = m.group(1), m.group(2).strip()
                # CommonMark 规范：反引号围栏 info string 中不能包含反引号
                if marker[0] == "`" and "`" in info:
                    out_lines.append(line)
                    continue
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                fence_lang = info.split()[0] if info else ""
                fence_indent = line[: len(line) - len(line.lstrip(" "))]
                fence_open_line = line
                fence_body = []
                continue
            out_lines.append(line)
        else:
            stripped = line.lstrip(" ")
            indent = len(line) - len(stripped)
            is_closing = (
                indent <= 3
                and len(stripped.rstrip(" \t")) >= fence_len
                and set(stripped.rstrip(" \t")) == {fence_char}
            )
            if is_closing:
                _emit_fence(line)
                in_fence = False
                fence_char = ""
                fence_len = 0
                fence_lang = ""
                fence_indent = ""
                fence_open_line = ""
                fence_body = []
            else:
                fence_body.append(line)

    if in_fence:
        _emit_fence(None)

    return "\n".join(out_lines).strip("\n"), valid_echarts, valid_mermaid


@dataclass(frozen=True)
class ReportOutlineDraft:
    """带自定义修订意见重规划产出的结构化报告大纲草案。"""

    outline: str
    title: str | None = None
    theme: str | None = None
    output_format: Literal["markdown", "pdf"] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


ReportOutlinePlannerFn = Callable[
    [str, dict[str, Any], str, AgentContext],
    ReportOutlineDraft | str | Awaitable[ReportOutlineDraft | str],
]


@dataclass(frozen=True)
class ReportPlanHitlSpec:
    """深度专项报告多轮 HITL 确认卡表单配置规格（强制标配自定义输入出口与可配置锁定项）。"""

    prompt_prefix: str = "请确认以下深度报告规划大纲与参数；您可直接编辑章节大纲，或在下方填写自定义调整意见："
    submit_label: str = "确认大纲并生成报告"
    custom_input_label: str = "其他大纲或口径调整意见"
    custom_input_placeholder: str = "例如：增加同比趋势章节、聚焦华东区域或精简为 3 节"
    default_theme: str = "formal-report"
    theme_options: tuple[tuple[str, str], ...] = (
        ("formal-report", "正式公文风（formal-report）"),
        ("business-brief", "商务简报风（business-brief）"),
        ("tech-spec", "技术评审风（tech-spec）"),
    )
    extra_fields: tuple[HitlFormField, ...] = field(default_factory=tuple)
    allow_theme_selection: bool = True
    allow_output_format_selection: bool = True
    locked_theme: str | None = None
    locked_output_format: Literal["markdown", "pdf"] | None = None
    default_output_format: Literal["markdown", "pdf"] = "markdown"


def build_report_confirm_request(
    draft: HitlDraft,
    *,
    spec: ReportPlanHitlSpec | None = None,
) -> HitlRequestPayload:
    """为深度专项报告草案构造标准多轮 HITL 确认请求（支持大纲可编辑、表单项隐藏与主题锁定）。"""
    eff_spec = spec or ReportPlanHitlSpec()
    pub = draft.public_args
    topic = str(pub.get("topic") or draft.title or "专项分析报告").strip()
    title = str(pub.get("title") or f"{topic[:24]}专项报告")
    raw_outline = pub.get("locked_outline") or pub.get("outline")
    if isinstance(raw_outline, (list, tuple)):
        outline_text = "\n".join(str(x) for x in raw_outline if str(x).strip())
    elif isinstance(raw_outline, str) and raw_outline.strip():
        outline_text = raw_outline.strip()
    else:
        outline_text = "1. 背景与核心目标\n2. 关键指标与事实依据\n3. 问题诊断与行动建议"
    theme = str(eff_spec.locked_theme or pub.get("theme") or eff_spec.default_theme)
    output_format = str(
        eff_spec.locked_output_format or pub.get("output_format") or eff_spec.default_output_format
    ).lower()

    prompt_lines = [eff_spec.prompt_prefix]
    if draft.round_num > 1:
        prompt_lines.append(f"- 当前修订轮次：第 {draft.round_num} / {draft.max_revisions} 轮")

    fields: list[HitlFormField] = [
        HitlFormField(
            name="title",
            label="报告标题",
            field_type="text",
            required=True,
            placeholder="请输入报告标题",
        ),
        HitlFormField(
            name="topic",
            label="分析对象与周期",
            field_type="text",
            required=True,
            placeholder="请输入分析主题、范围与时间周期",
        ),
        HitlFormField(
            name="locked_outline",
            label="章节大纲（可直接编辑，确认后严格按此大纲生成）",
            field_type="textarea",
            required=True,
            placeholder="每行一个章节标题",
        ),
    ]
    initial_values: dict[str, Any] = {
        "title": title,
        "topic": topic,
        "locked_outline": outline_text,
    }
    if eff_spec.allow_theme_selection and eff_spec.locked_theme is None:
        fields.append(
            HitlFormField(
                name="theme",
                label="排版主题",
                field_type="select",
                required=False,
                allow_custom=False,
                options=[HitlOption(id=tid, label=tlabel) for tid, tlabel in eff_spec.theme_options],
            )
        )
        initial_values["theme"] = theme
    if eff_spec.allow_output_format_selection and eff_spec.locked_output_format is None:
        fields.append(
            HitlFormField(
                name="output_format",
                label="产出格式",
                field_type="select",
                required=False,
                allow_custom=False,
                options=[
                    HitlOption(id="markdown", label="Markdown（含图表）"),
                    HitlOption(id="pdf", label="PDF 分页报告"),
                ],
            )
        )
        initial_values["output_format"] = output_format
    if eff_spec.extra_fields:
        fields.extend(eff_spec.extra_fields)
        for extra_fld in eff_spec.extra_fields:
            if (
                extra_fld.name not in initial_values
                and extra_fld.name in pub
                and pub[extra_fld.name] is not None
            ):
                initial_values[extra_fld.name] = pub[extra_fld.name]

    req_meta: dict[str, Any] = {
        "taskKind": "deep_report",
        "round": draft.round_num,
        "maxRevisions": draft.max_revisions,
    }
    if eff_spec.locked_theme is not None:
        req_meta["lockedTheme"] = eff_spec.locked_theme
    if eff_spec.locked_output_format is not None:
        req_meta["lockedOutputFormat"] = eff_spec.locked_output_format

    return HitlRequestPayload(
        request_id=draft.draft_id,
        kind="form",
        prompt="\n".join(prompt_lines),
        entity_type="deep_report",
        options=[
            HitlOption(id="confirm", label=eff_spec.submit_label, description="锁定大纲并直接启动异步报告生成"),
            HitlOption(id="revise", label="按意见修订大纲", description="携带编辑结果或自定义意见继续完善大纲"),
            HitlOption(id="cancel", label="取消生成", description="取消本次报告任务"),
        ],
        fields=fields,
        initial_values=initial_values,
        submit_label=eff_spec.submit_label,
        allow_custom_input=True,
        custom_input_label=eff_spec.custom_input_label,
        custom_input_placeholder=eff_spec.custom_input_placeholder,
        metadata=req_meta,
    )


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
        default_theme: str | None = None,
        plan_prompt_builder: PlanPromptBuilderFn | None = None,
        draft_prompt_builder: DraftPromptBuilderFn | None = None,
        chat_options_builder: ReportChatOptionsBuilderFn | None = None,
        is_cancelled: Callable[[], Awaitable[bool]] | None = None,
        plan_fallback_on_error: bool | None = None,
        draft_fallback_on_error: bool | None = None,
        fallback_outline_builder: FallbackOutlineBuilderFn | None = None,
        stage_timeouts: Mapping[str, float] | None = None,
        post_process_markdown: PostProcessMarkdownFn | None = None,
        invalid_fence_policy: Literal["comment", "drop"] = "comment",
    ) -> None:
        self._chat_slot = chat_slot
        self._collector = evidence_collector
        self._pdf_client = pdf_client
        cleaned_theme = str(default_theme).strip() if default_theme is not None else ""
        self._default_theme: str | None = cleaned_theme or None
        self._plan_prompt_builder = plan_prompt_builder
        self._draft_prompt_builder = draft_prompt_builder
        self._chat_options_builder = chat_options_builder
        self._is_cancelled = is_cancelled
        self._plan_fallback = True if plan_fallback_on_error is None else bool(plan_fallback_on_error)
        self._draft_fallback = False if draft_fallback_on_error is None else bool(draft_fallback_on_error)
        self._fallback_outline_builder = fallback_outline_builder
        self._stage_timeouts = {str(k): max(0.1, float(v)) for k, v in (stage_timeouts or {}).items()}
        self._post_process_markdown = post_process_markdown
        self._invalid_fence_policy: Literal["comment", "drop"] = invalid_fence_policy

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
        _ = task_uid
        topic = str(payload.get("topic") or payload.get("title") or "专项分析报告").strip()
        output_format = str(payload.get("output_format") or "markdown").lower()
        title = str(payload.get("title") or f"{topic[:24]}专项报告")

        await self._check_cancelled(ctx)
        # 阶段 1：规划分析大纲（若已由用户多轮 HITL 锁定 locked_outline，跳过 Stage A 直奔 Stage B）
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
        # 阶段 2：外部证据采集（完全通过注入回调解锁特定业务数据）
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
        # 阶段 4：严格固定顺序：围栏安全校验 -> CommonMark 后处理（含全零图拦截）-> 宿主回调 -> 导出
        await progress("validate_and_export", 95, "正在校验图表/结构图安全性并封装交付物")
        cleaned_md, _, mermaid_cnt = sanitize_report_markdown(
            draft,
            invalid_fence_policy=self._invalid_fence_policy,
        )
        cleaned_md = post_process_report_markdown(
            cleaned_md,
            invalid_fence_policy=self._invalid_fence_policy,
        )
        cleaned_md, chart_cnt = audit_and_filter_echarts_fences(
            cleaned_md,
            drop_zero_series=True,
            policy=self._invalid_fence_policy,
        )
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


class ReportFastRouteHook:
    """可选的 System 0 轮前快车道路由 Hook：匹配专项报告直连词时跳过 ReAct 直接派发任务。"""

    def __init__(
        self,
        *,
        order: int = 20,
        failure_policy: FailurePolicy = "fail_open",
        trigger_keywords: tuple[str, ...] = ("生成专项报告", "导出深度报告"),
        modes: Collection[str] | None = None,
    ) -> None:
        self.order = order
        self.failure_policy: FailurePolicy = failure_policy
        self._keywords = trigger_keywords
        self._modes = frozenset(str(m) for m in modes) if modes is not None else None

    async def route(self, turn: TurnInput, mode: ModeSpec, ctx: AgentContext) -> RouteVerdict:
        if self._modes is not None and mode.name not in self._modes:
            return RouteContinue()
        # HITL 确认/修订回执绝不可被快车道劫持直发
        if turn.hitl_resolution is not None:
            return RouteContinue()
        if any(kw in turn.message for kw in self._keywords):
            ctx.extras[_REPORT_DISPATCHED_KEY] = True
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
        failure_policy: FailurePolicy = "fail_open",
        require_dispatch_when_promised: bool = True,
        tool_names: Collection[str] = ("delegate_deep_report",),
        promise_phrases: tuple[str, ...] = ("报告已加入后台生成",),
        modes: Collection[str] | None = None,
    ) -> None:
        self.order = order
        self.failure_policy: FailurePolicy = failure_policy
        self._require_dispatch = require_dispatch_when_promised
        self._tool_names = frozenset(tool_names)
        self._promise_phrases = tuple(promise_phrases)
        self._modes = frozenset(str(m) for m in modes) if modes is not None else None

    async def after_tool(
        self,
        call: ToolCallRequest,
        result: ToolResult,
        spec: ToolSpec | None,
        mode: ModeSpec,
        ctx: AgentContext,
    ) -> AfterToolOutcome:
        _ = spec
        if self._modes is not None and mode.name not in self._modes:
            return AfterToolOutcome(observation_text=result.text)
        if call.name in self._tool_names and result.ok:
            ctx.extras[_REPORT_DISPATCHED_KEY] = True
        return AfterToolOutcome(observation_text=result.text)

    async def check_exit(self, draft_text: str, mode: ModeSpec, ctx: AgentContext) -> ExitVerdict:
        if self._modes is not None and mode.name not in self._modes:
            return ExitAccept(final_text=draft_text)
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
    """专项深度报告标准积木，统一注入工具、System 0 守卫/路由 Hook、四阶段异步执行器与可选多轮 HITL 确认。"""

    def __init__(
        self,
        *,
        chat_slot: str = "chat.main",
        evidence_collector: EvidenceCollectorFn | None = None,
        pdf_client: PdfRenderClient | None = None,
        default_theme: str | None = None,
        plan_prompt_builder: PlanPromptBuilderFn | None = None,
        draft_prompt_builder: DraftPromptBuilderFn | None = None,
        chat_options_builder: ReportChatOptionsBuilderFn | None = None,
        plan_fallback_on_error: bool | None = None,
        draft_fallback_on_error: bool | None = None,
        fallback_outline_builder: FallbackOutlineBuilderFn | None = None,
        stage_timeouts: Mapping[str, float] | None = None,
        post_process_markdown: PostProcessMarkdownFn | None = None,
        invalid_fence_policy: Literal["comment", "drop"] = "comment",
        is_cancelled: Callable[[], Awaitable[bool]] | None = None,
        executor: DeepReportExecutor | None = None,
        enable_fast_route: bool = False,
        modes: tuple[str, ...] = (),
        require_confirmation: bool = False,
        draft_store: HitlDraftStore | None = None,
        confirm_policy: Literal["always", "when_ambiguous", "never"] = "always",
        ambiguity_detector: AmbiguityDetectorFn | None = None,
        protected_arg_keys: Collection[str] = DEFAULT_PROTECTED_ARG_KEYS,
        dispatch_payload_builder: DraftDispatchPayloadFn | None = None,
        max_revisions: int = 3,
        confirm_spec: ReportPlanHitlSpec | None = None,
        outline_planner: ReportOutlinePlannerFn | None = None,
        on_revise: ReviseHandlerFn | None = None,
        draft_enricher: DraftEnricherFn | None = None,
        expose_tool_name_in_metadata: bool | Callable[[AgentContext], bool] = True,
    ) -> None:
        self._executor = executor
        self._chat_slot = chat_slot
        self._collector = evidence_collector
        self._pdf_client = pdf_client
        cleaned_cap_theme = str(default_theme).strip() if default_theme is not None else ""
        self._default_theme: str | None = cleaned_cap_theme or None
        self._plan_prompt_builder = plan_prompt_builder
        self._draft_prompt_builder = draft_prompt_builder
        self._chat_options_builder = chat_options_builder
        self._plan_fallback_on_error = plan_fallback_on_error
        self._draft_fallback_on_error = draft_fallback_on_error
        self._fallback_outline_builder = fallback_outline_builder
        self._stage_timeouts = stage_timeouts
        self._post_process_markdown = post_process_markdown
        self._invalid_fence_policy: Literal["comment", "drop"] = invalid_fence_policy
        self._is_cancelled = is_cancelled
        self._enable_fast_route = enable_fast_route
        self._modes = frozenset(modes)
        self._require_confirmation = bool(require_confirmation)
        self._draft_store = draft_store
        self._confirm_policy = confirm_policy
        self._ambiguity_detector = ambiguity_detector
        self._protected_arg_keys = tuple(protected_arg_keys)
        self._dispatch_payload_builder = dispatch_payload_builder
        self._max_revisions = max(1, int(max_revisions))
        self._confirm_spec = confirm_spec
        self._outline_planner = outline_planner
        self._on_revise = on_revise
        self._draft_enricher = draft_enricher
        self._expose_tool_name_in_metadata = expose_tool_name_in_metadata

    @property
    def name(self) -> str:
        return "report"

    @property
    def version(self) -> str:
        return __version__

    def install(self, app: AgentRuntimeApp) -> None:
        """向控制平面挂载深度报告异步执行器、委派工具、去重守卫 Hook 及可选多轮 HITL 确认 Hook。"""
        eff_executor = self._executor or DeepReportExecutor(
            chat_slot=self._chat_slot,
            evidence_collector=self._collector,
            pdf_client=self._pdf_client,
            default_theme=self._default_theme,
            plan_prompt_builder=self._plan_prompt_builder,
            draft_prompt_builder=self._draft_prompt_builder,
            chat_options_builder=self._chat_options_builder,
            plan_fallback_on_error=self._plan_fallback_on_error,
            draft_fallback_on_error=self._draft_fallback_on_error,
            fallback_outline_builder=self._fallback_outline_builder,
            stage_timeouts=self._stage_timeouts,
            post_process_markdown=self._post_process_markdown,
            invalid_fence_policy=self._invalid_fence_policy,
            is_cancelled=self._is_cancelled,
        )
        app.register_executor(eff_executor)
        if self._enable_fast_route:
            if self._require_confirmation:
                logger.warning(
                    "[agent_plugins.report] 同时开启 enable_fast_route 与 require_confirmation "
                    "时自动跳过快车道直发，防止绕过多轮 HITL 确认"
                )
            else:
                app.register_hook(ReportFastRouteHook(modes=self._modes or None))
        if self._require_confirmation:
            store = self._draft_store or InMemoryHitlDraftStore()
            inferred_theme = self._default_theme or (
                self._pdf_client.resolve_effective_theme(None) if self._pdf_client is not None else None
            )
            eff_confirm_spec = self._confirm_spec or (
                ReportPlanHitlSpec(default_theme=inferred_theme) if inferred_theme is not None else None
            )

            def _mark_dispatched(_draft: HitlDraft, _payload: dict[str, Any], ctx: AgentContext) -> None:
                ctx.extras[_REPORT_DISPATCHED_KEY] = True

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
                        merged["locked_outline"] = (
                            "1. 背景与核心目标\n2. 关键指标与事实依据\n3. 问题诊断与行动建议"
                        )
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
                    if self._outline_planner is None:
                        return None
                    topic = str(merged_pub.get("topic") or draft.title or "专项分析报告")
                    planned = self._outline_planner(topic, merged_pub, custom_text, ctx)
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
                saved_next = await store.save(next_draft)
                try:
                    req = build_report_confirm_request(saved_next, spec=eff_confirm_spec)
                except Exception:
                    await store.delete(saved_next.draft_id)
                    raise
                next_meta = dict(req.metadata or {})
                next_meta["taskKind"] = saved_next.task_kind
                expose = (
                    self._expose_tool_name_in_metadata(ctx)
                    if callable(self._expose_tool_name_in_metadata)
                    else self._expose_tool_name_in_metadata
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
                        }
                    )
                )

            app.register_hook(
                MultiRoundHitlConfirmHook(
                    tool_names=("delegate_deep_report",),
                    task_kind="deep_report",
                    draft_store=store,
                    request_builder=lambda draft, _ctx: build_report_confirm_request(
                        draft,
                        spec=eff_confirm_spec,
                    ),
                    confirm_policy=self._confirm_policy,
                    ambiguity_detector=self._ambiguity_detector,
                    protected_arg_keys=self._protected_arg_keys,
                    dispatch_payload_builder=self._dispatch_payload_builder or _default_dispatch_builder,
                    draft_enricher=self._draft_enricher,
                    on_revise=self._on_revise or _default_outline_revise,
                    max_revisions=self._max_revisions,
                    modes=self._modes or None,
                    expose_tool_name_in_metadata=self._expose_tool_name_in_metadata,
                    on_confirmed_dispatch=_mark_dispatched,
                    immediate_reply_builder=lambda _d, payload: (
                        f"已按您确认的大纲提交深度报告任务「{payload.get('title', '专项分析报告')}」，"
                        "完成后报告卡片将自动呈现在会话中。"
                    ),
                )
            )
        app.register_hook(SingleReportPerTurnGateHook(modes=self._modes or None))

        report_props: dict[str, Any] = {
            "title": {"type": "string", "description": "报告标题"},
            "topic": {"type": "string", "description": "需要深入剖析的业务/技术专题"},
            "output_format": {
                "type": "string",
                "enum": ["markdown", "pdf"],
                "description": "产出格式，默认 markdown",
            },
        }
        if self._require_confirmation:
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
            exec_payload = {**dict(args), "taskUid": task_uid, "title": title}
            if ctx.dispatch_payload_store is not None:
                await ctx.dispatch_payload_store.stash(task_uid, exec_payload)
                summary_payload = {
                    k: v for k, v in exec_payload.items() if k not in self._protected_arg_keys
                }
            else:
                summary_payload = exec_payload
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
