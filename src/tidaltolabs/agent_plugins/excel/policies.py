"""Excel 导出候选 SQL 捕获策略与快车道粒度守卫（ET 通用扩展点）。"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from tidaltolabs.agent_core import AgentContext, ModeSpec, ToolCallRequest, ToolResult, ToolSpec
from tidaltolabs.agent_core.hooks import AfterToolOutcome, FailurePolicy

from tidaltolabs.agent_plugins.excel.granularity import (
    _AGG_FUNC_RE,
    _FROM_WORD_RE,
    _GROUP_BY_RE,
    _HAVING_RE,
    _META_PROBE_RE,
    _SELECT_WORD_RE,
    DEFAULT_AGGREGATE_INTENT_KEYWORDS,
    DEFAULT_AGGREGATE_TABLE_HINTS,
    DEFAULT_DETAIL_INTENT_KEYWORDS,
    DEFAULT_DETAIL_TABLE_HINTS,
    DEFAULT_SQL_TOOL_NAMES,
    ExportGranularity,
    _extract_main_query,
    _extract_table_names,
    _mask_nested_parens,
    _strip_sql_comments_and_literals,
    _strip_window_aggregates_and_subqueries,
    classify_sql_granularity,
    detect_aggregate_intent,
    detect_detail_intent,
)


@dataclass(frozen=True)
class ExportCandidate:
    """单条可导出 SQL 候选快照（附带粒度分类、质量评分与上下文元信息）。"""

    sql: str
    row_count: int = 0
    granularity: ExportGranularity = "unknown"
    score: int = 0
    tool_name: str = ""
    space_code: str = ""
    datasource_id: str | int | None = None
    columns: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ExportSqlCapturePolicy(Protocol):
    """导出候选 SQL 捕获与覆盖仲裁策略扩展点（ET 策略协议）。"""

    def evaluate(
        self,
        call: ToolCallRequest,
        result: ToolResult,
        ctx: AgentContext,
        current: ExportCandidate | None,
    ) -> ExportCandidate | None:
        """从单次工具调用与结果中抽取并评估候选；不适用时返回 None。"""
        ...

    def should_replace(
        self,
        current: ExportCandidate | None,
        candidate: ExportCandidate,
    ) -> bool:
        """判断新候选是否应当替换当前最佳候选，防探查/小汇总覆盖明细 SQL。"""
        ...


def _extract_first_str(mapping: Mapping[str, Any] | None, keys: Sequence[str]) -> str:
    if not isinstance(mapping, Mapping):
        return ""
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_row_count(data: Any) -> int:
    if not isinstance(data, Mapping):
        return 0
    for key in ("total_rows", "totalRows", "row_count", "rowCount", "count"):
        raw = data.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return max(0, int(raw))
    rows = data.get("rows")
    if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
        return len(rows)
    return 0


def _extract_columns(data: Any) -> tuple[str, ...]:
    if not isinstance(data, Mapping):
        return ()
    for key in ("columns", "headers", "columnNames", "column_names"):
        raw = data.get(key)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            cols = [str(c).strip() for c in raw if str(c).strip()]
            if cols:
                return tuple(cols)
    rows = data.get("rows")
    if isinstance(rows, Sequence) and rows and isinstance(rows[0], Mapping):
        return tuple(str(k) for k in rows[0].keys())
    return ()


def _looks_like_packed_single_column(data: Mapping[str, Any], columns: Sequence[str], row_count: int) -> bool:
    """识别单列打包 JSON/数组或有效标量 1 行窥探响应（最多抽检前 3 条非空行）。"""
    if len(columns) != 1:
        return False
    rows = data.get("rows")
    if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)) and rows:
        checked = 0
        for row in rows:
            val: Any = None
            if isinstance(row, Mapping):
                val = next(iter(row.values()), None)
            elif isinstance(row, Sequence) and not isinstance(row, (str, bytes)):
                val = row[0] if row else None
            if val is None:
                continue
            checked += 1
            if isinstance(val, (Mapping, Sequence)) and not isinstance(val, (str, bytes, bytearray)):
                return True
            if isinstance(val, str):
                s = val.strip()
                if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")):
                    return True
            if checked >= 3:
                break
        if row_count == 1:
            return True
    return row_count == 1


@dataclass(frozen=True, kw_only=True)
class DefaultExportSqlCapturePolicy:
    """默认导出候选捕获策略：区分探查/聚合/明细，并按 D18 防污染开关拦截探针覆盖。"""

    tool_names: Collection[str] = DEFAULT_SQL_TOOL_NAMES
    sql_arg_keys: Sequence[str] = ("sql", "query")
    space_arg_keys: Sequence[str] = ("space_code", "spaceCode")
    datasource_arg_keys: Sequence[str] = ("datasource_id", "datasourceId")
    detail_table_hints: Sequence[str] = DEFAULT_DETAIL_TABLE_HINTS
    aggregate_table_hints: Sequence[str] = DEFAULT_AGGREGATE_TABLE_HINTS
    tiny_aggregate_max_rows: int = 10
    reject_packed_single_column: bool = True
    protect_range_against_narrow_probe: bool = True
    protect_multicolumn_against_scalar: bool = True
    promote_multicolumn_sample_to_detail: bool = False
    allow_initial_probe_fallback: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "_tool_names", frozenset(str(n) for n in self.tool_names if str(n)))
        object.__setattr__(self, "_sql_arg_keys", tuple(self.sql_arg_keys))
        object.__setattr__(self, "_space_arg_keys", tuple(self.space_arg_keys))
        object.__setattr__(self, "_datasource_arg_keys", tuple(self.datasource_arg_keys))
        object.__setattr__(self, "_detail_hints", tuple(str(h).lower() for h in self.detail_table_hints if str(h)))
        object.__setattr__(self, "_agg_hints", tuple(str(h).lower() for h in self.aggregate_table_hints if str(h)))
        object.__setattr__(self, "_tiny_agg_max_rows", max(1, int(self.tiny_aggregate_max_rows)))
        object.__setattr__(self, "_reject_packed_single_column", bool(self.reject_packed_single_column))
        object.__setattr__(
            self, "_protect_range_against_narrow_probe", bool(self.protect_range_against_narrow_probe)
        )
        object.__setattr__(
            self, "_protect_multicolumn_against_scalar", bool(self.protect_multicolumn_against_scalar)
        )
        object.__setattr__(
            self, "_promote_multicolumn_sample_to_detail", bool(self.promote_multicolumn_sample_to_detail)
        )
        object.__setattr__(self, "_allow_initial_probe_fallback", bool(self.allow_initial_probe_fallback))

    _tool_names: frozenset[str] = field(init=False, repr=False)
    _sql_arg_keys: tuple[str, ...] = field(init=False, repr=False)
    _space_arg_keys: tuple[str, ...] = field(init=False, repr=False)
    _datasource_arg_keys: tuple[str, ...] = field(init=False, repr=False)
    _detail_hints: tuple[str, ...] = field(init=False, repr=False)
    _agg_hints: tuple[str, ...] = field(init=False, repr=False)
    _tiny_agg_max_rows: int = field(init=False, repr=False)
    _reject_packed_single_column: bool = field(init=False, repr=False)
    _protect_range_against_narrow_probe: bool = field(init=False, repr=False)
    _protect_multicolumn_against_scalar: bool = field(init=False, repr=False)
    _promote_multicolumn_sample_to_detail: bool = field(init=False, repr=False)
    _allow_initial_probe_fallback: bool = field(init=False, repr=False)

    def _score_candidate(
        self,
        *,
        sql: str,
        granularity: ExportGranularity,
        row_count: int,
    ) -> int:
        base_map: dict[ExportGranularity, int] = {
            "detail": 100,
            "aggregate": 50,
            "unknown": 30,
            "probe": 10,
        }
        score = base_map[granularity]
        cleaned = _strip_sql_comments_and_literals(sql)
        tables = _extract_table_names(cleaned)
        if granularity == "detail" and any(any(h in t for h in self._detail_hints) for t in tables):
            score += 15
        if granularity == "aggregate" and any(any(h in t for h in self._agg_hints) for t in tables):
            score += 5
        if row_count <= 0:
            score -= 25
        elif row_count > 10:
            score += 20
        elif row_count > 1:
            score += 10
        return score

    def evaluate(
        self,
        call: ToolCallRequest,
        result: ToolResult,
        ctx: AgentContext,
        current: ExportCandidate | None,
    ) -> ExportCandidate | None:
        """从工具调用与结果中评估导出候选 SQL。"""
        _ = ctx, current
        if not result.ok or call.name not in self._tool_names:
            return None

        args = call.arguments if isinstance(call.arguments, Mapping) else {}
        data = result.data if isinstance(result.data, Mapping) else {}
        sql = _extract_first_str(args, self._sql_arg_keys) or _extract_first_str(data, self._sql_arg_keys)
        if not sql:
            return None

        row_count = _extract_row_count(data)
        columns = _extract_columns(data)
        granularity = classify_sql_granularity(sql, row_count=row_count, columns=columns)
        is_packed_single = (
            len(columns) == 1 and row_count > 0 and _looks_like_packed_single_column(data, columns, row_count)
        )
        if self._reject_packed_single_column and is_packed_single:
            granularity = "probe"
        if self._promote_multicolumn_sample_to_detail and granularity == "probe":
            cleaned_sql = _strip_sql_comments_and_literals(sql)
            main_sql = _extract_main_query(cleaned_sql)
            depth0_sql = _mask_nested_parens(main_sql)
            sel_match = _SELECT_WORD_RE.search(depth0_sql)
            from_match = _FROM_WORD_RE.search(depth0_sql, sel_match.end()) if sel_match else None
            raw_head = main_sql[sel_match.end() : from_match.start()] if (sel_match and from_match) else ""
            clean_head = _strip_window_aggregates_and_subqueries(raw_head)
            has_agg = bool(_AGG_FUNC_RE.search(clean_head))
            has_grp = bool(_GROUP_BY_RE.search(depth0_sql) or _HAVING_RE.search(depth0_sql))
            if (
                not _META_PROBE_RE.match(cleaned_sql)
                and not has_agg
                and not has_grp
                and from_match is not None
                and len(columns) >= 3
                and row_count >= 2
            ):
                granularity = "detail"
        score = self._score_candidate(sql=sql, granularity=granularity, row_count=row_count)

        space_code = _extract_first_str(args, self._space_arg_keys) or _extract_first_str(
            data, self._space_arg_keys
        )
        ds_id: str | int | None = None
        for k in self._datasource_arg_keys:
            if k in args and args[k] is not None:
                ds_id = args[k]
                break
            if k in data and data[k] is not None:
                ds_id = data[k]
                break

        meta: dict[str, Any] = {"callId": call.call_id}
        if is_packed_single:
            meta["packedSingleColumn"] = True
        return ExportCandidate(
            sql=sql,
            row_count=row_count,
            granularity=granularity,
            score=score,
            tool_name=call.name,
            space_code=space_code,
            datasource_id=ds_id,
            columns=columns,
            metadata=meta,
        )

    def should_replace(
        self,
        current: ExportCandidate | None,
        candidate: ExportCandidate,
    ) -> bool:
        """仲裁新候选是否允许覆盖当前最佳导出候选。"""
        if candidate.granularity == "probe":
            if self._reject_packed_single_column and (
                bool(candidate.metadata.get("packedSingleColumn"))
                or (len(candidate.columns) == 1 and candidate.row_count <= 1)
            ):
                return False
            return bool(self._allow_initial_probe_fallback and current is None and candidate.row_count > 0)

        if current is None:
            return True
        if candidate.row_count <= 0 and current.row_count > 0:
            return False
        if (
            self._protect_multicolumn_against_scalar
            and len(current.columns) >= 3
            and current.row_count > 1
            and (len(candidate.columns) <= 1 or candidate.row_count <= 1)
        ):
            return False
        if (
            self._protect_range_against_narrow_probe
            and current.granularity != "probe"
            and current.row_count > self._tiny_agg_max_rows
            and candidate.row_count <= self._tiny_agg_max_rows
            and candidate.granularity != "detail"
        ):
            return False
        if candidate.granularity == "detail" and current.granularity != "detail" and candidate.row_count > 0:
            return True
        if current.granularity == "detail" and current.row_count > 0 and candidate.granularity != "detail":
            if candidate.row_count <= self._tiny_agg_max_rows:
                return False
            return candidate.score > current.score
        if candidate.granularity == current.granularity:
            if candidate.row_count > 0:
                return True
            return candidate.score >= current.score
        return candidate.score >= current.score


class ExportCandidateCaptureHook:
    """导出候选 SQL 捕获钩子（同时实现主循环 `AfterToolHook` 与子代理 `SubagentArtifactCollector`）。"""

    def __init__(
        self,
        policy: ExportSqlCapturePolicy | None = None,
        *,
        state_key: str = "_excel_export_candidate",
        artifact_key: str = "excel_export_candidate",
        order: int = 85,
        failure_policy: FailurePolicy = "fail_open",
        modes: Collection[str] | None = None,
    ) -> None:
        self._policy: ExportSqlCapturePolicy = policy or DefaultExportSqlCapturePolicy()
        self._state_key = str(state_key)
        self._artifact_key = str(artifact_key)
        self.order = int(order)
        self.failure_policy: FailurePolicy = failure_policy
        self._modes = frozenset(str(m) for m in modes) if modes is not None else None

    def _ctx_keys(self, ctx: AgentContext) -> tuple[str, str, str]:
        suffix = f"::{ctx.subagent_id}" if ctx.subagent_id else ""
        return (
            f"{self._state_key}{suffix}",
            f"{self._state_key}_history{suffix}",
            f"{self._state_key}_seen_calls{suffix}",
        )

    def _mode_matches(self, mode_name: str) -> bool:
        return self._modes is None or mode_name in self._modes

    def get_candidate(self, ctx: AgentContext) -> ExportCandidate | None:
        """读取当前上下文（主循环或当前子代理）捕获到的最佳导出候选。"""
        best_key, _, _ = self._ctx_keys(ctx)
        val = ctx.extras.get(best_key)
        return val if isinstance(val, ExportCandidate) else None

    def get_history(self, ctx: AgentContext) -> tuple[ExportCandidate, ...]:
        """读取当前上下文评估过的全部候选历史记录。"""
        _, hist_key, _ = self._ctx_keys(ctx)
        raw = ctx.extras.get(hist_key)
        if isinstance(raw, list):
            return tuple(x for x in raw if isinstance(x, ExportCandidate))
        return ()

    def _record(self, call: ToolCallRequest, result: ToolResult, ctx: AgentContext) -> None:
        best_key, hist_key, seen_key = self._ctx_keys(ctx)
        if call.call_id:
            seen_calls = ctx.extras.get(seen_key)
            if not isinstance(seen_calls, set):
                seen_calls = set()
                ctx.extras[seen_key] = seen_calls
            if call.call_id in seen_calls:
                return
            seen_calls.add(call.call_id)

        current = ctx.extras.get(best_key)
        cur_cand = current if isinstance(current, ExportCandidate) else None
        evaluated = self._policy.evaluate(call, result, ctx, cur_cand)
        if evaluated is None:
            return
        hist = ctx.extras.get(hist_key)
        if not isinstance(hist, list):
            hist = []
            ctx.extras[hist_key] = hist
        hist.append(evaluated)
        if self._policy.should_replace(cur_cand, evaluated):
            ctx.extras[best_key] = evaluated

    async def after_tool(
        self,
        call: ToolCallRequest,
        result: ToolResult,
        spec: ToolSpec | None,
        mode: ModeSpec,
        ctx: AgentContext,
    ) -> AfterToolOutcome:
        """作为 `AfterToolHook` 在主循环工具执行后自动捕获并仲裁最佳导出候选。"""
        _ = spec
        if not ctx.subagent_id and ctx.depth == 0 and self._mode_matches(mode.name):
            self._record(call, result, ctx)
        return AfterToolOutcome(observation_text=result.text)

    def on_tool_result(
        self,
        call: ToolCallRequest,
        result: ToolResult,
        ctx: AgentContext,
    ) -> None:
        """作为 `SubagentArtifactCollector` 在子代理每步工具返回后捕获导出候选。"""
        if self._mode_matches(ctx.mode):
            self._record(call, result, ctx)

    def finalize(self, ctx: AgentContext) -> Mapping[str, Any]:
        """作为 `SubagentArtifactCollector` 在子代理收口时输出结构化产物映射。"""
        best = self.get_candidate(ctx)
        if best is None:
            return {}
        return {
            self._artifact_key: best,
            f"{self._artifact_key}_history": self.get_history(ctx),
        }


@dataclass(frozen=True)
class FastlaneReuseDecision:
    """导出快车道前序票据复用裁决结果。"""

    allow: bool
    reason_code: str = "OK"
    message: str = ""


@runtime_checkable
class ExportFastlaneGuard(Protocol):
    """导出快车道（路径 A）复用守卫扩展点协议。"""

    def can_reuse(
        self,
        turn_message: str,
        candidate: ExportCandidate | None,
        ctx: AgentContext,
    ) -> FastlaneReuseDecision:
        """判断当前用户轮次是否允许直接复用前序导出候选。"""
        ...


class GranularityAwareFastlaneGuard:
    """粒度感知快车道守卫：阻止「明细导出意图」短路复用「聚合/探查前序票据」及跨空间越权复用。"""

    def __init__(
        self,
        *,
        detail_keywords: Sequence[str] = DEFAULT_DETAIL_INTENT_KEYWORDS,
        reject_zero_rows: bool = True,
        preaggregated_classifier: Callable[[ExportCandidate], bool] | None = None,
        allowed_spaces_resolver: Callable[[AgentContext], Collection[str] | None] | None = None,
    ) -> None:
        self._detail_keywords = tuple(detail_keywords)
        self._reject_zero_rows = bool(reject_zero_rows)
        self._preaggregated_classifier = preaggregated_classifier
        self._allowed_spaces_resolver = allowed_spaces_resolver

    def can_reuse(
        self,
        turn_message: str,
        candidate: ExportCandidate | None,
        ctx: AgentContext,
        *,
        allowed_spaces: Collection[str] | None = None,
    ) -> FastlaneReuseDecision:
        """裁决快车道是否可安全复用前序导出候选。"""
        if candidate is None:
            return FastlaneReuseDecision(
                allow=False,
                reason_code="NO_CANDIDATE",
                message="当前会话不存在可复用的前序导出候选。",
            )
        if candidate.granularity == "probe":
            return FastlaneReuseDecision(
                allow=False,
                reason_code="PROBE_ONLY_CANDIDATE",
                message="前序候选为探查/样本 SQL，禁止快车道直接导出。",
            )
        if self._reject_zero_rows and candidate.row_count <= 0:
            return FastlaneReuseDecision(
                allow=False,
                reason_code="EMPTY_CANDIDATE",
                message="前序候选返回 0 行数据，禁止快车道直接导出。",
            )
        eff_spaces = (
            allowed_spaces
            if allowed_spaces is not None
            else (self._allowed_spaces_resolver(ctx) if self._allowed_spaces_resolver is not None else None)
        )
        if eff_spaces is not None:
            allowed_norm = {str(s).strip().lower() for s in eff_spaces if str(s).strip()}
            cand_space = str(candidate.space_code or "").strip().lower()
            if not cand_space or cand_space not in allowed_norm:
                return FastlaneReuseDecision(
                    allow=False,
                    reason_code="SPACE_MISMATCH",
                    message="前序导出候选归属数据空间与当前授权上下文不匹配，禁止快车道直接复用。",
                )
        is_agg = candidate.granularity == "aggregate" or (
            self._preaggregated_classifier is not None and bool(self._preaggregated_classifier(candidate))
        )
        if detect_detail_intent(turn_message, detail_keywords=self._detail_keywords) and is_agg:
            return FastlaneReuseDecision(
                allow=False,
                reason_code="GRANULARITY_MISMATCH",
                message="用户请求导出明细数据，但前序候选为聚合汇总口径，需回流主循环查询明细表。",
            )
        return FastlaneReuseDecision(allow=True, reason_code="OK")


__all__ = [
    "DEFAULT_AGGREGATE_INTENT_KEYWORDS",
    "DEFAULT_AGGREGATE_TABLE_HINTS",
    "DEFAULT_DETAIL_INTENT_KEYWORDS",
    "DEFAULT_DETAIL_TABLE_HINTS",
    "DEFAULT_SQL_TOOL_NAMES",
    "DefaultExportSqlCapturePolicy",
    "ExportCandidate",
    "ExportCandidateCaptureHook",
    "ExportFastlaneGuard",
    "ExportGranularity",
    "ExportSqlCapturePolicy",
    "FastlaneReuseDecision",
    "GranularityAwareFastlaneGuard",
    "classify_sql_granularity",
    "detect_aggregate_intent",
    "detect_detail_intent",
]
