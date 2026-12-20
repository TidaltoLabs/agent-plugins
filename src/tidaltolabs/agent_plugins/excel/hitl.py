"""Excel 导出多轮 HITL 确认卡规格与草案粒度自纠偏预检器。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from tidaltolabs.agent_core import AgentContext, ToolCallRequest
from tidaltolabs.agent_protocol import HitlFormField, HitlOption, HitlRequestPayload
from tidaltolabs.agent_runtime.hitl_store import HitlDraft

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
from tidaltolabs.agent_plugins.hitl_confirm import DraftInspectionResult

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
        wants_detail = detect_detail_intent(
            user_text, detail_keywords=self._detail_keywords
        ) or detect_detail_intent(draft_text, detail_keywords=self._detail_keywords)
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

        if self._block_probe_sql and gran == "probe":
            if self._consume_correction_quota(draft, ctx):
                return DraftInspectionResult(
                    ok=False,
                    error_code="EXCEL_PROBE_SQL_NOT_EXPORTABLE",
                    hint=(
                        "当前待导出 SQL 仅属于探查/计数或小样本窥探口径，不可作为 Excel 导出数据源。"
                        "请先查询完整的目标数据集或明细表后再重新调用导出工具。"
                    ),
                    granularity="probe",
                )
            return DraftInspectionResult(
                ok=True,
                granularity="probe",
                warnings=("当前候选 SQL 疑似探查口径，建议先通过自定义意见调整范围后再确认导出。",),
            )

        if self._block_detail_mismatch and wants_detail and not wants_aggregate and gran == "aggregate":
            if est_rows is None or est_rows <= self._tiny_agg_max_rows:
                if self._consume_correction_quota(draft, ctx):
                    return DraftInspectionResult(
                        ok=False,
                        error_code="EXCEL_GRANULARITY_MISMATCH",
                        hint=(
                            "用户明确需要导出明细清单，但当前候选 SQL 为聚合汇总口径"
                            "（含 GROUP BY / 聚合函数且行数较少）。"
                            "请先切换至明细表或下钻数据空间查询逐条明细数据，再重新调用导出工具。"
                        ),
                        granularity="aggregate",
                    )
                return DraftInspectionResult(
                    ok=True,
                    granularity="aggregate",
                    warnings=("当前候选为聚合汇总口径且行数较少，与明细导出诉求可能存在差异，请核实后确认或修订。",),
                )
            self._clear_correction_quota(draft, ctx)
            return DraftInspectionResult(
                ok=True,
                granularity="aggregate",
                warnings=(
                    "检测到当前待导出数据为聚合汇总口径（非逐条原始明细）；如只需汇总结果可直接确认，如需逐条明细请填写修订意见。",
                ),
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

    prompt_prefix: str = (
        "请确认以下 Excel 导出配置；如需调整时间范围、过滤条件或字段口径，"
        "可直接修改表单或在下方填写自定义意见："
    )
    submit_label: str = "确认并开始导出"
    custom_input_label: str = "其他导出调整意见"
    custom_input_placeholder: str = "例如：仅导出近 7 天、按金额降序排列或补充部门列"
    available_columns: tuple[str, ...] = ()
    extra_fields: tuple[HitlFormField, ...] = field(default_factory=tuple)
    show_granularity_notice: bool = True
    sheet_max_rows: int = 1_000_000
    hard_max_rows: int = 1_000_000
    warning_max_rows: int | None = None
    show_estimate_details: bool = True

    @staticmethod
    def build_export_count_sql(sql: str) -> str:
        """便捷代理：构建剥离外层 LIMIT 的真实总行数探查 SQL。"""
        return build_export_count_sql(sql)


def build_excel_confirm_request(
    draft: HitlDraft,
    *,
    spec: ExcelExportHitlSpec | None = None,
) -> HitlRequestPayload:
    """为 Excel 全量导出草案构造标准多轮 HITL 动态表单确认请求。"""
    eff_spec = spec or ExcelExportHitlSpec()
    pub = draft.public_args
    meta = draft.metadata
    title = str(pub.get("title") or draft.title or "全量明细导出")
    sheet_name = str(pub.get("sheet_name") or "数据明细")
    scope_desc = str(pub.get("scope_desc") or pub.get("scope") or pub.get("space_name") or "").strip()

    real_total_est = _opt_nonneg_int(meta.get("realTotalEstimated"))
    sample_rows = _opt_nonneg_int(meta.get("sampleRows"))
    meta_est_rows = _opt_nonneg_int(meta.get("estimatedRows"))
    pub_est_rows = _opt_nonneg_int(pub.get("estimated_rows"))
    est_rows = (
        real_total_est
        if real_total_est is not None
        else (meta_est_rows if meta_est_rows is not None else pub_est_rows)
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

    prompt_lines = [eff_spec.prompt_prefix]
    if scope_desc:
        prompt_lines.append(f"- 导出范围：{scope_desc}")
    if est_rows is not None:
        if eff_spec.show_estimate_details and real_total_est is not None:
            sheet_note = (
                f"（预计自动分片为 {estimated_sheet_count} 个工作表）"
                if estimated_sheet_count and estimated_sheet_count > 1
                else ""
            )
            prompt_lines.append(f"- 预估量级：真实总计约 {real_total_est:,} 行{sheet_note}")
        else:
            prompt_lines.append(f"- 预估量级：约 {est_rows:,} 行")
    if eff_spec.show_estimate_details and exceeds_hard_max:
        prompt_lines.append(
            f"- ⚠️ 注意：预计总行数已超过单次硬上限（{hard_cap:,} 行），执行时将按上限截断或建议缩小筛选范围。"
        )
    elif (
        eff_spec.show_estimate_details
        and eff_spec.warning_max_rows is not None
        and est_rows is not None
        and est_rows > eff_spec.warning_max_rows
    ):
        prompt_lines.append(
            f"- ⚠️ 注意：预计导出超过 {eff_spec.warning_max_rows:,} 行，耗时可能较长。"
        )
    granularity = str(meta.get("granularity") or "").strip()
    raw_warnings = meta.get("inspectionWarnings")
    warnings: list[str] = (
        [str(w).strip() for w in raw_warnings if str(w).strip()]
        if isinstance(raw_warnings, (list, tuple))
        else []
    )
    if eff_spec.show_granularity_notice:
        gran_label = _GRANULARITY_LABELS.get(granularity)
        if gran_label:
            prompt_lines.append(f"- 数据粒度：{gran_label}")
        for warn_text in warnings:
            prompt_lines.append(f"- ⚠️ 注意：{warn_text}")
    if draft.round_num > 1:
        prompt_lines.append(f"- 当前修订轮次：第 {draft.round_num} / {draft.max_revisions} 轮")

    fields: list[HitlFormField] = [
        HitlFormField(
            name="title",
            label="导出文件标题",
            field_type="text",
            required=True,
            placeholder="请输入导出文件名标题",
        ),
        HitlFormField(
            name="sheet_name",
            label="工作表名称",
            field_type="text",
            required=False,
            placeholder="默认：数据明细",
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
                label="导出字段列（按业务表头勾选）",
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
            HitlOption(id="confirm", label=eff_spec.submit_label, description="按当前配置立即异步生成 Excel"),
            HitlOption(id="revise", label="按意见调整方案", description="携带表单改动或自定义意见继续修订"),
            HitlOption(id="cancel", label="取消导出", description="终止本次导出且不创建任务"),
        ],
        fields=fields,
        initial_values=initial_values,
        submit_label=eff_spec.submit_label,
        allow_custom_input=True,
        custom_input_label=eff_spec.custom_input_label,
        custom_input_placeholder=eff_spec.custom_input_placeholder,
        metadata=out_meta,
    )


__all__ = [
    "ExcelExportHitlSpec",
    "ExcelHitlGranularityInspector",
    "build_excel_confirm_request",
    "build_export_count_sql",
]
