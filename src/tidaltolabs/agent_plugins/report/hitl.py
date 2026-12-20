"""深度专项报告多轮 HITL 确认卡规格与构建工具（支持中英双语及 `bind_prompt_catalog`）。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from tidaltolabs.agent_core import AgentContext
from tidaltolabs.agent_protocol import HitlFormField, HitlOption, HitlRequestPayload

from tidaltolabs.agent_plugins._i18n import (
    PluginLocale,
    extract_explicit_locale,
    get_plugin_message,
    resolve_plugin_locale,
)

if TYPE_CHECKING:
    from tidaltolabs.agent_runtime.hitl_store import HitlDraft


def _default_theme_options(locale: PluginLocale) -> tuple[tuple[str, str], ...]:
    return (
        ("formal-report", get_plugin_message("report.hitl.theme.formal", locale)),
        ("business-brief", get_plugin_message("report.hitl.theme.business", locale)),
        ("tech-spec", get_plugin_message("report.hitl.theme.tech", locale)),
    )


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

    prompt_prefix: str | None = None
    submit_label: str | None = None
    custom_input_label: str | None = None
    custom_input_placeholder: str | None = None
    default_theme: str = "formal-report"
    theme_options: tuple[tuple[str, str], ...] | None = None
    extra_fields: tuple[HitlFormField, ...] = field(default_factory=tuple)
    allow_theme_selection: bool = True
    allow_output_format_selection: bool = True
    locked_theme: str | None = None
    locked_output_format: Literal["markdown", "pdf"] | None = None
    default_output_format: Literal["markdown", "pdf"] = "markdown"
    locale: str | None = None

    _explicit_catalog: PluginLocale | None = field(init=False, repr=False, default=None)
    _locale: PluginLocale = field(init=False, repr=False, default="zh")
    _explicit_fields: frozenset[str] = field(init=False, repr=False, default=frozenset())

    def __post_init__(self) -> None:
        explicit_loc = extract_explicit_locale(self.locale)
        eff_loc: PluginLocale = explicit_loc or "zh"
        defaults_map = {
            "prompt_prefix": "report.hitl.prompt_prefix",
            "submit_label": "report.hitl.submit_label",
            "custom_input_label": "report.hitl.custom_input_label",
            "custom_input_placeholder": "report.hitl.custom_input_placeholder",
        }
        explicit_names: set[str] = set()
        for attr, msg_key in defaults_map.items():
            if getattr(self, attr) is not None:
                explicit_names.add(attr)
            else:
                object.__setattr__(self, attr, get_plugin_message(msg_key, eff_loc))
        if self.theme_options is not None:
            explicit_names.add("theme_options")
        else:
            object.__setattr__(self, "theme_options", _default_theme_options(eff_loc))
        object.__setattr__(self, "_explicit_catalog", explicit_loc)
        object.__setattr__(self, "_locale", eff_loc)
        object.__setattr__(self, "_explicit_fields", frozenset(explicit_names))

    def bind_prompt_catalog(self, catalog: Any) -> None:
        """在未显式指定 `locale` 时自动切换未显式覆盖的默认报告确认卡文案。"""
        if self._explicit_catalog is not None:
            return
        eff_loc = resolve_plugin_locale(catalog, default=self._locale)
        object.__setattr__(self, "_locale", eff_loc)
        defaults_map = {
            "prompt_prefix": "report.hitl.prompt_prefix",
            "submit_label": "report.hitl.submit_label",
            "custom_input_label": "report.hitl.custom_input_label",
            "custom_input_placeholder": "report.hitl.custom_input_placeholder",
        }
        for attr, msg_key in defaults_map.items():
            if attr not in self._explicit_fields:
                object.__setattr__(self, attr, get_plugin_message(msg_key, eff_loc))
        if "theme_options" not in self._explicit_fields:
            object.__setattr__(self, "theme_options", _default_theme_options(eff_loc))


def build_report_confirm_request(
    draft: HitlDraft,
    *,
    spec: ReportPlanHitlSpec | None = None,
    locale: str | None = None,
) -> HitlRequestPayload:
    """为深度专项报告草案构造标准多轮 HITL 确认请求（支持大纲可编辑、表单项隐藏、主题锁定与双语）。"""
    eff_spec = spec or ReportPlanHitlSpec()
    explicit_arg_loc = extract_explicit_locale(locale)
    eff_loc: PluginLocale = (
        eff_spec._explicit_catalog
        if eff_spec._explicit_catalog is not None
        else (explicit_arg_loc if explicit_arg_loc is not None else eff_spec._locale)
    )

    def _spec_text(attr: str, msg_key: str) -> str:
        if attr in eff_spec._explicit_fields:
            return str(getattr(eff_spec, attr))
        return get_plugin_message(msg_key, eff_loc)

    prompt_prefix = _spec_text("prompt_prefix", "report.hitl.prompt_prefix")
    submit_label = _spec_text("submit_label", "report.hitl.submit_label")
    custom_input_label = _spec_text("custom_input_label", "report.hitl.custom_input_label")
    custom_input_placeholder = _spec_text("custom_input_placeholder", "report.hitl.custom_input_placeholder")
    theme_options = (
        eff_spec.theme_options
        if ("theme_options" in eff_spec._explicit_fields and eff_spec.theme_options is not None)
        else _default_theme_options(eff_loc)
    )

    pub = draft.public_args
    default_topic = get_plugin_message("report.hitl.default_topic", eff_loc)
    title_suffix = get_plugin_message("report.hitl.default_title_suffix", eff_loc)
    topic = str(pub.get("topic") or draft.title or default_topic).strip()
    title = str(pub.get("title") or f"{topic[:24]}{title_suffix}")
    raw_outline = pub.get("locked_outline") or pub.get("outline")
    if isinstance(raw_outline, (list, tuple)):
        outline_text = "\n".join(str(x) for x in raw_outline if str(x).strip())
    elif isinstance(raw_outline, str) and raw_outline.strip():
        outline_text = raw_outline.strip()
    else:
        outline_text = get_plugin_message("report.hitl.default_outline", eff_loc)
    theme = str(eff_spec.locked_theme or pub.get("theme") or eff_spec.default_theme)
    output_format = str(
        eff_spec.locked_output_format or pub.get("output_format") or eff_spec.default_output_format
    ).lower()

    prompt_lines = [prompt_prefix]
    if draft.round_num > 1:
        prompt_lines.append(
            get_plugin_message(
                "report.hitl.round_line",
                eff_loc,
                round_num=draft.round_num,
                max_revisions=draft.max_revisions,
            )
        )

    fields: list[HitlFormField] = [
        HitlFormField(
            name="title",
            label=get_plugin_message("report.hitl.field_title_label", eff_loc),
            field_type="text",
            required=True,
            placeholder=get_plugin_message("report.hitl.field_title_placeholder", eff_loc),
        ),
        HitlFormField(
            name="topic",
            label=get_plugin_message("report.hitl.field_topic_label", eff_loc),
            field_type="text",
            required=True,
            placeholder=get_plugin_message("report.hitl.field_topic_placeholder", eff_loc),
        ),
        HitlFormField(
            name="locked_outline",
            label=get_plugin_message("report.hitl.field_outline_label", eff_loc),
            field_type="textarea",
            required=True,
            placeholder=get_plugin_message("report.hitl.field_outline_placeholder", eff_loc),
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
                label=get_plugin_message("report.hitl.field_theme_label", eff_loc),
                field_type="select",
                required=False,
                allow_custom=False,
                options=[HitlOption(id=tid, label=tlabel) for tid, tlabel in theme_options],
            )
        )
        initial_values["theme"] = theme
    if eff_spec.allow_output_format_selection and eff_spec.locked_output_format is None:
        fields.append(
            HitlFormField(
                name="output_format",
                label=get_plugin_message("report.hitl.field_format_label", eff_loc),
                field_type="select",
                required=False,
                allow_custom=False,
                options=[
                    HitlOption(id="markdown", label=get_plugin_message("report.hitl.format_md", eff_loc)),
                    HitlOption(id="pdf", label=get_plugin_message("report.hitl.format_pdf", eff_loc)),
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
            HitlOption(
                id="confirm",
                label=submit_label,
                description=get_plugin_message("report.hitl.confirm_desc", eff_loc),
            ),
            HitlOption(
                id="revise",
                label=get_plugin_message("report.hitl.revise_label", eff_loc),
                description=get_plugin_message("report.hitl.revise_desc", eff_loc),
            ),
            HitlOption(
                id="cancel",
                label=get_plugin_message("report.hitl.cancel_label", eff_loc),
                description=get_plugin_message("report.hitl.cancel_desc", eff_loc),
            ),
        ],
        fields=fields,
        initial_values=initial_values,
        submit_label=submit_label,
        allow_custom_input=True,
        custom_input_label=custom_input_label,
        custom_input_placeholder=custom_input_placeholder,
        metadata=req_meta,
    )


__all__ = [
    "ReportOutlineDraft",
    "ReportOutlinePlannerFn",
    "ReportPlanHitlSpec",
    "build_report_confirm_request",
]
