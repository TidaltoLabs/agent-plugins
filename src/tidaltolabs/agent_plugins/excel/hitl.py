"""Excel 导出多轮 HITL 确认卡规格与草案粒度自纠偏预检器。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from tidaltolabs.agent_core import AgentContext, ToolCallRequest
from tidaltolabs.agent_protocol import HitlFormField, HitlOption, HitlRequestPayload

from tidaltolabs.agent_plugins._i18n import (
    PluginLocale,
    extract_explicit_locale,
    get_plugin_message,
    resolve_plugin_locale,
)
from tidaltolabs.agent_plugins.excel.policies import (
    DEFAULT_AGGREGATE_INTENT_KEYWORDS,
    DEFAULT_DETAIL_INTENT_KEYWORDS,
    ExportCandidate,
    ExportGranularity,
    classify_sql_granularity,
    detect_aggregate_intent,
    detect_detail_intent,
)
from tidaltolabs.agent_plugins.excel.sql_parser import analyze_plain_select
from tidaltolabs.agent_plugins.hitl_config import DraftInspectionResult

if TYPE_CHECKING:
    from tidaltolabs.agent_runtime.hitl_store import HitlDraft

_GRANULARITY_LABELS: dict[str, str] = {
    "detail": "逐条明细数据",
    "aggregate": "聚合汇总统计",
    "probe": "探查样本（建议核实）",
}


@dataclass(frozen=True, kw_only=True)
class ExcelHitlGranularityInspector:
    """Excel HITL 草案粒度预检器（LT 自纠偏扩展点实现）。"""

    tiny_aggregate_max_rows: int = 10
    detail_keywords: Sequence[str] = DEFAULT_DETAIL_INTENT_KEYWORDS
    aggregate_keywords: Sequence[str] = DEFAULT_AGGREGATE_INTENT_KEYWORDS
    respect_aggregate_intent: bool = True
    block_probe_sql: bool = True
    block_detail_mismatch: bool = True
    max_self_corrections: int = 2
    candidate_state_key: str = "_excel_export_candidate"
    intent_resolver: Callable[[HitlDraft, AgentContext], str] | None = None
    preaggregated_classifier: Callable[[str], bool] | None = None
    locale: str | None = None

    _tiny_agg_max_rows: int = field(init=False, repr=False)
    _detail_keywords: tuple[str, ...] = field(init=False, repr=False)
    _aggregate_keywords: tuple[str, ...] = field(init=False, repr=False)
    _respect_aggregate_intent: bool = field(init=False, repr=False)
    _block_probe_sql: bool = field(init=False, repr=False)
    _block_detail_mismatch: bool = field(init=False, repr=False)
    _max_self_corrections: int = field(init=False, repr=False)
    _candidate_state_key: str = field(init=False, repr=False)
    _intent_resolver: Callable[[HitlDraft, AgentContext], str] | None = field(init=False, repr=False)
    _preaggregated_classifier: Callable[[str], bool] | None = field(init=False, repr=False)
    _explicit_catalog: PluginLocale | None = field(init=False, repr=False, default=None)
    _locale: PluginLocale = field(init=False, repr=False, default="zh")

    def __post_init__(self) -> None:
        object.__setattr__(self, "_tiny_agg_max_rows", max(1, int(self.tiny_aggregate_max_rows)))
        object.__setattr__(self, "_detail_keywords", tuple(self.detail_keywords))
        object.__setattr__(self, "_aggregate_keywords", tuple(self.aggregate_keywords))
        object.__setattr__(self, "_respect_aggregate_intent", bool(self.respect_aggregate_intent))
        object.__setattr__(self, "_block_probe_sql", bool(self.block_probe_sql))
        object.__setattr__(self, "_block_detail_mismatch", bool(self.block_detail_mismatch))
        object.__setattr__(self, "_max_self_corrections", max(0, int(self.max_self_corrections)))
        object.__setattr__(self, "_candidate_state_key", str(self.candidate_state_key))
        object.__setattr__(self, "_intent_resolver", self.intent_resolver)
        object.__setattr__(self, "_preaggregated_classifier", self.preaggregated_classifier)
        explicit_loc = extract_explicit_locale(self.locale)
        object.__setattr__(self, "_explicit_catalog", explicit_loc)
        object.__setattr__(self, "_locale", explicit_loc or "zh")

    def bind_prompt_catalog(self, catalog: Any) -> None:
        """在未显式指定 `locale` 时自动跟随控制平面的 `PromptCatalog`。"""
        if self._explicit_catalog is None:
            object.__setattr__(self, "_locale", resolve_plugin_locale(catalog, default=self._locale))

    @staticmethod
    def _normalize_sql_ws(sql: str) -> str:
        return " ".join(str(sql or "").strip().split()).lower()

    def _resolve_user_text(self, ctx: AgentContext) -> str:
        hitl_custom = ctx.hitl_resolution.custom_input if ctx.hitl_resolution is not None else None
        parts: list[str] = []
        for raw in (ctx.latest_user_text, hitl_custom):
            if isinstance(raw, str) and raw.strip():
                parts.append(raw.strip())
        return " ".join(parts)

    def _resolve_draft_text(self, draft: HitlDraft) -> str:
        parts: list[str] = []
        for raw in (
            draft.title,
            draft.public_args.get("title"),
            draft.public_args.get("scope_desc"),
            draft.public_args.get("scope"),
            draft.public_args.get("sheet_name"),
        ):
            if isinstance(raw, str) and raw.strip():
                parts.append(raw.strip())
        return " ".join(parts)

    def _resolve_intent_flags(self, draft: HitlDraft, ctx: AgentContext) -> tuple[bool, bool]:
        if self._intent_resolver is not None:
            resolved = str(self._intent_resolver(draft, ctx) or "")
            return (
                detect_detail_intent(resolved, detail_keywords=self._detail_keywords),
                self._respect_aggregate_intent
                and detect_aggregate_intent(resolved, aggregate_keywords=self._aggregate_keywords),
            )
        user_text = self._resolve_user_text(ctx)
        draft_text = self._resolve_draft_text(draft)
        wants_detail = detect_detail_intent(user_text, detail_keywords=self._detail_keywords) or detect_detail_intent(
            draft_text, detail_keywords=self._detail_keywords
        )
        agg_source = user_text if user_text else draft_text
        wants_aggregate = self._respect_aggregate_intent and detect_aggregate_intent(
            agg_source, aggregate_keywords=self._aggregate_keywords
        )
        return wants_detail, wants_aggregate

    def _resolve_sql_and_rows(
        self,
        draft: HitlDraft,
        ctx: AgentContext,
    ) -> tuple[str, int | None, ExportGranularity]:
        sql = str(draft.protected_payload.get("sql") or draft.public_args.get("sql") or "").strip()
        raw_est = draft.public_args.get("estimated_rows")
        if raw_est is None:
            raw_est = draft.protected_payload.get("estimated_rows")
        est_rows: int | None = None
        if isinstance(raw_est, (int, float)) and not isinstance(raw_est, bool):
            est_rows = max(0, int(raw_est))

        cand = ctx.extras.get(self._candidate_state_key)
        if cand is not None and isinstance(cand, ExportCandidate):
            if not sql:
                sql = cand.sql
                eff_rows = (
                    min(est_rows, cand.row_count)
                    if (est_rows is not None and cand.row_count > 0)
                    else (cand.row_count if cand.row_count > 0 else est_rows)
                )
                gran: ExportGranularity = cand.granularity
                if self._preaggregated_classifier is not None and sql and self._preaggregated_classifier(sql):
                    if gran in {"detail", "unknown"}:
                        gran = "aggregate"
                return sql, eff_rows, gran
            if self._normalize_sql_ws(sql) == self._normalize_sql_ws(cand.sql) and cand.row_count > 0:
                eff_rows = min(est_rows, cand.row_count) if est_rows is not None else cand.row_count
                gran = classify_sql_granularity(sql, row_count=eff_rows)
                if self._preaggregated_classifier is not None and self._preaggregated_classifier(sql):
                    if gran in {"detail", "unknown"}:
                        gran = "aggregate"
                return sql, eff_rows, gran

        if sql:
            gran = classify_sql_granularity(sql, row_count=est_rows)
            if self._preaggregated_classifier is not None and self._preaggregated_classifier(sql):
                if gran in {"detail", "unknown"}:
                    gran = "aggregate"
            return sql, est_rows, gran
        return "", est_rows, "unknown"

    _REJECT_BUCKETS_KEY = "_excel_hitl_inspector_reject_buckets"

    @staticmethod
    def _quota_bucket_key(draft: HitlDraft, ctx: AgentContext) -> str:
        turn_token = ctx.turn_id or ctx.run_id or ""
        user_text = (ctx.latest_user_text or "")[:64]
        return f"{turn_token}:{draft.round_num}:{user_text}"

    def _consume_correction_quota(self, draft: HitlDraft, ctx: AgentContext) -> bool:
        buckets = ctx.extras.get(self._REJECT_BUCKETS_KEY)
        if not isinstance(buckets, dict):
            buckets = {}
            ctx.extras[self._REJECT_BUCKETS_KEY] = buckets
        bkey = self._quota_bucket_key(draft, ctx)
        used = int(buckets.get(bkey) or 0)
        if used >= self._max_self_corrections:
            return False
        buckets[bkey] = used + 1
        if len(buckets) > 32:
            oldest = next(iter(buckets))
            if oldest != bkey:
                buckets.pop(oldest, None)
        return True

    def _clear_correction_quota(self, draft: HitlDraft, ctx: AgentContext) -> None:
        buckets = ctx.extras.get(self._REJECT_BUCKETS_KEY)
        if isinstance(buckets, dict):
            buckets.pop(self._quota_bucket_key(draft, ctx), None)

    def __call__(
        self,
        draft: HitlDraft,
        call: ToolCallRequest,
        ctx: AgentContext,
    ) -> DraftInspectionResult:
        """执行草案粒度预检；不通过时返回 `ToolShortCircuitErr` 纠偏提示。"""
        _ = call
        sql, est_rows, gran = self._resolve_sql_and_rows(draft, ctx)
        if not sql and gran == "unknown":
            self._clear_correction_quota(draft, ctx)
            return DraftInspectionResult(ok=True)

        wants_detail, wants_aggregate = self._resolve_intent_flags(draft, ctx)

        loc = self._locale
        if self._block_probe_sql and gran == "probe":
            if self._consume_correction_quota(draft, ctx):
                return DraftInspectionResult(
                    ok=False,
                    error_code="EXCEL_PROBE_SQL_NOT_EXPORTABLE",
                    hint=get_plugin_message("excel.hitl.probe_hint", loc),
                    granularity="probe",
                )
            return DraftInspectionResult(
                ok=True,
                granularity="probe",
                warnings=(get_plugin_message("excel.hitl.probe_warn", loc),),
            )

        if self._block_detail_mismatch and wants_detail and not wants_aggregate and gran == "aggregate":
            if est_rows is None or est_rows <= self._tiny_agg_max_rows:
                if self._consume_correction_quota(draft, ctx):
                    return DraftInspectionResult(
                        ok=False,
                        error_code="EXCEL_GRANULARITY_MISMATCH",
                        hint=get_plugin_message("excel.hitl.agg_hint", loc),
                        granularity="aggregate",
                    )
                return DraftInspectionResult(
                    ok=True,
                    granularity="aggregate",
                    warnings=(get_plugin_message("excel.hitl.agg_warn_small", loc),),
                )
            self._clear_correction_quota(draft, ctx)
            return DraftInspectionResult(
                ok=True,
                granularity="aggregate",
                warnings=(get_plugin_message("excel.hitl.agg_warn_large", loc),),
            )

        self._clear_correction_quota(draft, ctx)
        return DraftInspectionResult(ok=True, granularity=gran if gran != "unknown" else None)


def build_export_count_sql(sql: str) -> str:
    """将安全导出 SELECT SQL 包装为真实总行数探查 SQL（去除外层尾部 LIMIT/OFFSET；非纯 SELECT 返回空串）。"""
    ctx = analyze_plain_select(sql)
    if not ctx.is_plain_select or not ctx.sql_without_limit:
        return ""
    return f"SELECT COUNT(1) AS total_cnt FROM ({ctx.sql_without_limit}) AS _export_cnt_q"


def _opt_nonneg_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return max(0, int(val))
    return None


@dataclass(frozen=True)
class ExcelExportHitlSpec:
    """Excel 导出多轮 HITL 确认卡表单配置规格（强制标配自定义输入出口与真实量级预估提示）。"""

    prompt_prefix: str | None = None
    submit_label: str | None = None
    custom_input_label: str | None = None
    custom_input_placeholder: str | None = None
    available_columns: tuple[str, ...] = ()
    extra_fields: tuple[HitlFormField, ...] = field(default_factory=tuple)
    show_granularity_notice: bool = True
    sheet_max_rows: int = 1_000_000
    hard_max_rows: int = 1_000_000
    warning_max_rows: int | None = None
    show_estimate_details: bool = True
    locale: str | None = None

    _explicit_catalog: PluginLocale | None = field(init=False, repr=False, default=None)
    _locale: PluginLocale = field(init=False, repr=False, default="zh")
    _explicit_fields: frozenset[str] = field(init=False, repr=False, default=frozenset())

    def __post_init__(self) -> None:
        explicit_loc = extract_explicit_locale(self.locale)
        eff_loc: PluginLocale = explicit_loc or "zh"
        defaults_map = {
            "prompt_prefix": "excel.hitl.prompt_prefix",
            "submit_label": "excel.hitl.submit_label",
            "custom_input_label": "excel.hitl.custom_input_label",
            "custom_input_placeholder": "excel.hitl.custom_input_placeholder",
        }
        explicit_names: set[str] = set()
        for attr, msg_key in defaults_map.items():
            if getattr(self, attr) is not None:
                explicit_names.add(attr)
            else:
                object.__setattr__(self, attr, get_plugin_message(msg_key, eff_loc))
        object.__setattr__(self, "_explicit_catalog", explicit_loc)
        object.__setattr__(self, "_locale", eff_loc)
        object.__setattr__(self, "_explicit_fields", frozenset(explicit_names))

    def bind_prompt_catalog(self, catalog: Any) -> None:
        """在未显式指定 `locale` 时自动切换未显式覆盖的默认表单文案。"""
        if self._explicit_catalog is not None:
            return
        eff_loc = resolve_plugin_locale(catalog, default=self._locale)
        object.__setattr__(self, "_locale", eff_loc)
        defaults_map = {
            "prompt_prefix": "excel.hitl.prompt_prefix",
            "submit_label": "excel.hitl.submit_label",
            "custom_input_label": "excel.hitl.custom_input_label",
            "custom_input_placeholder": "excel.hitl.custom_input_placeholder",
        }
        for attr, msg_key in defaults_map.items():
            if attr not in self._explicit_fields:
                object.__setattr__(self, attr, get_plugin_message(msg_key, eff_loc))

    @staticmethod
    def build_export_count_sql(sql: str) -> str:
        """便捷代理：构建剥离外层 LIMIT 的真实总行数探查 SQL。"""
        return build_export_count_sql(sql)


def build_excel_confirm_request(
    draft: HitlDraft,
    *,
    spec: ExcelExportHitlSpec | None = None,
    locale: str | None = None,
) -> HitlRequestPayload:
    """为 Excel 全量导出草案构造标准多轮 HITL 动态表单确认请求（支持中英双语）。"""
    eff_spec = spec or ExcelExportHitlSpec()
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

    prompt_prefix = _spec_text("prompt_prefix", "excel.hitl.prompt_prefix")
    submit_label = _spec_text("submit_label", "excel.hitl.submit_label")
    custom_input_label = _spec_text("custom_input_label", "excel.hitl.custom_input_label")
    custom_input_placeholder = _spec_text("custom_input_placeholder", "excel.hitl.custom_input_placeholder")

    pub = draft.public_args
    meta = draft.metadata
    default_title = get_plugin_message("excel.hitl.default_title", eff_loc)
    default_sheet = get_plugin_message("excel.hitl.default_sheet", eff_loc)
    title = str(pub.get("title") or draft.title or default_title)
    sheet_name = str(pub.get("sheet_name") or default_sheet)
    scope_desc = str(pub.get("scope_desc") or pub.get("scope") or pub.get("space_name") or "").strip()

    real_total_est = _opt_nonneg_int(meta.get("realTotalEstimated"))
    sample_rows = _opt_nonneg_int(meta.get("sampleRows"))
    meta_est_rows = _opt_nonneg_int(meta.get("estimatedRows"))
    pub_est_rows = _opt_nonneg_int(pub.get("estimated_rows"))
    est_rows = (
        real_total_est if real_total_est is not None else (meta_est_rows if meta_est_rows is not None else pub_est_rows)
    )
    sheet_cap = max(1, int(eff_spec.sheet_max_rows))
    hard_cap = max(1, int(eff_spec.hard_max_rows))
    estimated_sheet_count = max(1, (est_rows + sheet_cap - 1) // sheet_cap) if est_rows and est_rows > 0 else None
    exceeds_hard_max = bool(est_rows is not None and est_rows > hard_cap)

    raw_cols = pub.get("columns")
    col_list = (
        [str(c) for c in raw_cols]
        if isinstance(raw_cols, (list, tuple)) and raw_cols
        else list(eff_spec.available_columns)
    )

    prompt_lines = [prompt_prefix]
    if scope_desc:
        prompt_lines.append(get_plugin_message("excel.hitl.scope_line", eff_loc, scope=scope_desc))
    if est_rows is not None:
        if eff_spec.show_estimate_details and real_total_est is not None:
            sheet_note = (
                get_plugin_message("excel.hitl.sheet_note", eff_loc, count=estimated_sheet_count)
                if estimated_sheet_count and estimated_sheet_count > 1
                else ""
            )
            prompt_lines.append(
                get_plugin_message("excel.hitl.real_total_line", eff_loc, rows=real_total_est, sheet_note=sheet_note)
            )
        else:
            prompt_lines.append(get_plugin_message("excel.hitl.est_rows_line", eff_loc, rows=est_rows))
    if eff_spec.show_estimate_details and exceeds_hard_max:
        prompt_lines.append(get_plugin_message("excel.hitl.exceeds_hard_max", eff_loc, cap=hard_cap))
    elif (
        eff_spec.show_estimate_details
        and eff_spec.warning_max_rows is not None
        and est_rows is not None
        and est_rows > eff_spec.warning_max_rows
    ):
        prompt_lines.append(get_plugin_message("excel.hitl.warning_max_rows", eff_loc, cap=eff_spec.warning_max_rows))
    granularity = str(meta.get("granularity") or "").strip()
    raw_warnings = meta.get("inspectionWarnings")
    warnings: list[str] = (
        [str(w).strip() for w in raw_warnings if str(w).strip()] if isinstance(raw_warnings, (list, tuple)) else []
    )
    if eff_spec.show_granularity_notice:
        if granularity in _GRANULARITY_LABELS:
            gran_label = get_plugin_message(f"excel.hitl.gran.{granularity}", eff_loc)
            prompt_lines.append(get_plugin_message("excel.hitl.gran_line", eff_loc, label=gran_label))
        for warn_text in warnings:
            prompt_lines.append(get_plugin_message("excel.hitl.warn_line", eff_loc, text=warn_text))
    if draft.round_num > 1:
        prompt_lines.append(
            get_plugin_message(
                "excel.hitl.round_line", eff_loc, round_num=draft.round_num, max_revisions=draft.max_revisions
            )
        )

    fields: list[HitlFormField] = [
        HitlFormField(
            name="title",
            label=get_plugin_message("excel.hitl.field_title_label", eff_loc),
            field_type="text",
            required=True,
            placeholder=get_plugin_message("excel.hitl.field_title_placeholder", eff_loc),
        ),
        HitlFormField(
            name="sheet_name",
            label=get_plugin_message("excel.hitl.field_sheet_label", eff_loc),
            field_type="text",
            required=False,
            placeholder=get_plugin_message("excel.hitl.field_sheet_placeholder", eff_loc),
        ),
    ]
    initial_values: dict[str, Any] = {
        "title": title,
        "sheet_name": sheet_name,
    }
    if col_list:
        fields.append(
            HitlFormField(
                name="columns",
                label=get_plugin_message("excel.hitl.field_columns_label", eff_loc),
                field_type="multiselect",
                required=False,
                allow_custom=False,
                options=[HitlOption(id=c, label=c) for c in col_list],
            )
        )
        initial_values["columns"] = list(col_list)
    if eff_spec.extra_fields:
        fields.extend(eff_spec.extra_fields)

    out_meta: dict[str, Any] = {
        "taskKind": "excel_export",
        "scopeDesc": scope_desc,
        "estimatedRows": est_rows,
        "exceedsHardMaxRows": exceeds_hard_max,
        "round": draft.round_num,
        "maxRevisions": draft.max_revisions,
    }
    if real_total_est is not None:
        out_meta["realTotalEstimated"] = real_total_est
    if sample_rows is not None:
        out_meta["sampleRows"] = sample_rows
    if estimated_sheet_count is not None:
        out_meta["estimatedSheetCount"] = estimated_sheet_count
    if granularity:
        out_meta["granularity"] = granularity
    if warnings:
        out_meta["inspectionWarnings"] = warnings

    return HitlRequestPayload(
        request_id=draft.draft_id,
        kind="form",
        prompt="\n".join(prompt_lines),
        entity_type="excel_export",
        options=[
            HitlOption(
                id="confirm",
                label=submit_label,
                description=get_plugin_message("excel.hitl.confirm_desc", eff_loc),
            ),
            HitlOption(
                id="revise",
                label=get_plugin_message("excel.hitl.revise_label", eff_loc),
                description=get_plugin_message("excel.hitl.revise_desc", eff_loc),
            ),
            HitlOption(
                id="cancel",
                label=get_plugin_message("excel.hitl.cancel_label", eff_loc),
                description=get_plugin_message("excel.hitl.cancel_desc", eff_loc),
            ),
        ],
        fields=fields,
        initial_values=initial_values,
        submit_label=submit_label,
        allow_custom_input=True,
        custom_input_label=custom_input_label,
        custom_input_placeholder=custom_input_placeholder,
        metadata=out_meta,
    )


__all__ = [
    "ExcelExportHitlSpec",
    "ExcelHitlGranularityInspector",
    "build_excel_confirm_request",
    "build_export_count_sql",
]
