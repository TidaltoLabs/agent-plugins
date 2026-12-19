"""深度专项报告多轮 HITL 确认卡规格与构建工具。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from tidaltolabs.agent_core import AgentContext
from tidaltolabs.agent_protocol import HitlFormField, HitlOption, HitlRequestPayload
from tidaltolabs.agent_runtime.hitl_store import HitlDraft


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


__all__ = [
    "ReportOutlineDraft",
    "ReportOutlinePlannerFn",
    "ReportPlanHitlSpec",
    "build_report_confirm_request",
]
