"""三集防过拟合门禁（ThreeSetGate）：校验 diag / regression / holdout 三集收敛与过拟合阻断。"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal, Protocol, runtime_checkable

from tidaltolabs.agent_eval.leakage import sanitize_verdict_markers

_EPS = 1e-9
_MAX_SAMPLE_NOTES = 50
_MAX_SAMPLE_NOTE_REASON_CHARS = 500

GateStatus = Literal[
    "pass",
    "reject_diag",
    "reject_regression",
    "reject_holdout",
    "reject_small_sample",
    "reject_ungraded",
    "reject_multiple",
]


def _normalize_failure_breakdown(
    name: str,
    raw: Mapping[str, int] | None,
) -> Mapping[str, int] | None:
    """校验并冻结失败分类计数（非空字符串键、非负整数且拒 bool，键名中性清洗）。"""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError(f"评估集 {name!r} 的 failure_breakdown 必须为映射或 None：{raw!r}")
    cleaned: dict[str, int] = {}
    for raw_key, raw_val in raw.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise ValueError(f"评估集 {name!r} 的 failure_breakdown 键必须为非空字符串：{raw_key!r}")
        if isinstance(raw_val, bool) or not isinstance(raw_val, int) or raw_val < 0:
            raise ValueError(
                f"评估集 {name!r} 的 failure_breakdown[{raw_key!r}] 必须为非负整数：{raw_val!r}"
            )
        safe_key = sanitize_verdict_markers(raw_key.strip())
        # 若不同原始键经清洗后折叠为同一占位符，累加计数以免丢失失败数量
        cleaned[safe_key] = cleaned.get(safe_key, 0) + raw_val
    return MappingProxyType(cleaned)


def _normalize_sample_notes(
    name: str,
    raw: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any], ...]:
    """归一化、清洗、截断并冻结样本摘要（最多 50 条，先清洗再截断确保 reason <= 500）。"""
    if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Sequence):
        raise ValueError(f"评估集 {name!r} 的 sample_notes 必须为映射序列：{raw!r}")
    normalized: list[Mapping[str, Any]] = []
    for idx, entry in enumerate(raw[:_MAX_SAMPLE_NOTES]):
        if not isinstance(entry, Mapping):
            raise ValueError(f"评估集 {name!r} 的 sample_notes[{idx}] 必须为映射：{entry!r}")
        raw_case_id = entry.get("case_id")
        raw_passed = entry.get("passed")
        raw_stage = entry.get("stage")
        raw_reason = entry.get("reason")
        if raw_passed is not None and not isinstance(raw_passed, bool):
            raise ValueError(
                f"评估集 {name!r} 的 sample_notes[{idx}]['passed'] 必须为布尔值或 None：{raw_passed!r}"
            )
        safe_case_id = "" if raw_case_id is None else sanitize_verdict_markers(str(raw_case_id).strip())
        safe_stage = "" if raw_stage is None else sanitize_verdict_markers(str(raw_stage).strip())
        safe_reason = (
            ""
            if raw_reason is None
            else sanitize_verdict_markers(str(raw_reason).strip())[:_MAX_SAMPLE_NOTE_REASON_CHARS]
        )
        normalized.append(
            MappingProxyType(
                {
                    "case_id": safe_case_id,
                    "passed": raw_passed,
                    "stage": safe_stage,
                    "reason": safe_reason,
                }
            )
        )
    return tuple(normalized)


def _extract_failure_summary(report: Any) -> tuple[dict[str, int] | None, list[dict[str, Any]]]:
    """从包含 `results` 的报告对象提取可选失败分类与失败样本摘要（无失败返回 `(None, [])`）。"""
    try:
        results = report.results
    except AttributeError:
        return None, []
    if not isinstance(results, Sequence) or isinstance(results, (str, bytes, bytearray)):
        return None, []

    breakdown: dict[str, int] = {}
    notes: list[dict[str, Any]] = []
    for item in results:
        try:
            passed = bool(item.passed)
        except AttributeError:
            continue
        if passed:
            continue
        try:
            raw_case_id = item.case_id
        except AttributeError:
            raw_case_id = ""
        try:
            raw_reasons = item.failure_reasons
        except AttributeError:
            raw_reasons = ()
        try:
            raw_telemetry = item.telemetry
        except AttributeError:
            raw_telemetry = None
        try:
            raw_finish_reason = item.finish_reason
        except AttributeError:
            raw_finish_reason = None

        reasons = (
            [str(reason) for reason in raw_reasons if str(reason).strip()]
            if isinstance(raw_reasons, Sequence) and not isinstance(raw_reasons, (str, bytes, bytearray))
            else []
        )
        hard_fails = raw_telemetry.get("hardFailures") if isinstance(raw_telemetry, Mapping) else None
        lexical_fails = raw_telemetry.get("lexicalFailures") if isinstance(raw_telemetry, Mapping) else None
        hard_items = (
            hard_fails
            if isinstance(hard_fails, Sequence) and not isinstance(hard_fails, (str, bytes, bytearray)) and hard_fails
            else None
        )
        lexical_items = (
            lexical_fails
            if isinstance(lexical_fails, Sequence)
            and not isinstance(lexical_fails, (str, bytes, bytearray))
            and lexical_fails
            else None
        )
        if hard_items is not None:
            stage = "hard_failure"
            fallback_reasons = [str(x) for x in hard_items if str(x).strip()]
        elif lexical_items is not None:
            stage = "lexical_failure"
            fallback_reasons = [str(x) for x in lexical_items if str(x).strip()]
        elif reasons:
            stage = "assertion_failure"
            fallback_reasons = []
        elif isinstance(raw_finish_reason, str) and raw_finish_reason.strip():
            stage = raw_finish_reason.strip()
            fallback_reasons = []
        else:
            stage = "failed"
            fallback_reasons = []

        breakdown[stage] = breakdown.get(stage, 0) + 1
        if len(notes) < _MAX_SAMPLE_NOTES:
            merged_reasons = reasons if reasons else fallback_reasons
            notes.append(
                {
                    "case_id": "" if raw_case_id is None else str(raw_case_id),
                    "passed": False,
                    "stage": stage,
                    "reason": "；".join(merged_reasons),
                }
            )

    if not breakdown:
        return None, []
    return breakdown, notes


def _format_rate(value: float | None) -> str:
    """将通过率格式化为四位小数；未评分（None）渲染为 N/A。"""
    return "N/A" if value is None else f"{value:.4f}"


def _format_delta(value: float | None) -> str:
    """将差值格式化为带符号四位小数；未评分（None）渲染为 N/A。"""
    return "N/A" if value is None else f"{value:+.4f}"


def _validate_pass_rate(
    label: str,
    pass_rate: Any,
    sample_size: Any,
    passed_count: Any,
) -> float | None:
    """校验 sample_size、passed_count 与 pass_rate 的合法性（严守 None != 0，拒绝 bool 与非有限值）。"""
    if isinstance(sample_size, bool) or not isinstance(sample_size, int) or sample_size < 0:
        raise ValueError(f"{label} 的 sample_size 必须为非负整数：{sample_size!r}")
    if passed_count is not None and (
        isinstance(passed_count, bool)
        or not isinstance(passed_count, int)
        or passed_count < 0
        or passed_count > sample_size
    ):
        raise ValueError(
            f"{label} 的 passed_count 必须为 [0, sample_size] 内的整数或 None："
            f"passed_count={passed_count!r}, sample_size={sample_size!r}"
        )
    if sample_size == 0 and pass_rate is not None:
        raise ValueError(
            f"{label} 的 sample_size == 0 时 pass_rate 必须为 None：{pass_rate!r}"
        )
    if pass_rate is None:
        if sample_size == 0 or passed_count is None:
            return None
        raise ValueError(
            f"{label} 的 pass_rate 仅在 sample_size == 0 或 passed_count is None 时允许为 None："
            f"sample_size={sample_size!r}, passed_count={passed_count!r}"
        )
    if isinstance(pass_rate, bool) or not isinstance(pass_rate, (int, float)):
        raise ValueError(f"{label} 的 pass_rate 必须为数值或 None：{pass_rate!r}")
    rate = float(pass_rate)
    if not math.isfinite(rate) or rate < 0.0 or rate > 1.0:
        raise ValueError(f"{label} 的 pass_rate 必须在 [0.0, 1.0] 的有限区间内：{rate!r}")
    return rate


@dataclass(frozen=True)
class EvalSetSummary:
    """单个评估集（diag / regression / holdout）的归一化通过率汇总（未评分或空集允许为 None）。"""

    name: str
    pass_rate: float | None
    sample_size: int
    passed_count: int | None = None
    failure_breakdown: Mapping[str, int] | None = None
    sample_notes: tuple[Mapping[str, Any], ...] = ()

    def __post_init__(self) -> None:
        rate = _validate_pass_rate(
            f"评估集 {self.name!r}",
            self.pass_rate,
            self.sample_size,
            self.passed_count,
        )
        object.__setattr__(self, "pass_rate", rate)
        object.__setattr__(
            self,
            "failure_breakdown",
            _normalize_failure_breakdown(self.name, self.failure_breakdown),
        )
        object.__setattr__(
            self,
            "sample_notes",
            _normalize_sample_notes(self.name, self.sample_notes),
        )

    def to_dict(self) -> dict[str, Any]:
        """导出为 JSON 友好字典；未提供可选诊断字段时保持与 v1.3.0 一致的最简结构。"""
        out: dict[str, Any] = {
            "name": self.name,
            "pass_rate": self.pass_rate,
            "sample_size": self.sample_size,
            "passed_count": self.passed_count,
        }
        if self.failure_breakdown is not None:
            out["failure_breakdown"] = dict(self.failure_breakdown)
        if self.sample_notes:
            out["sample_notes"] = [dict(note) for note in self.sample_notes]
        return out

    @classmethod
    def from_suite_report(cls, name: str, report: Any) -> EvalSetSummary:
        """从 `EvalSuiteReport` 或 `AsyncEvalSuiteReport` 构造归一化汇总（空集返回 None，严守 None != 0）。"""
        total = int(report.total)
        raw_passed = int(report.passed)
        if total == 0:
            rate: float | None = None
            passed: int | None = None
        else:
            rate = raw_passed / total
            passed = raw_passed
        breakdown, notes = _extract_failure_summary(report)
        return cls(
            name=name,
            pass_rate=rate,
            sample_size=total,
            passed_count=passed,
            failure_breakdown=breakdown,
            sample_notes=tuple(notes),
        )

    @classmethod
    def from_baseline(cls, name: str, baseline: Mapping[str, Any]) -> EvalSetSummary:
        """从 `build_eval_baseline()` 输出字典构造归一化汇总（空集返回 None，严守 None != 0）。"""
        summary = baseline.get("summary") or {}
        cases = int(summary.get("cases") or 0)
        raw_passed = int(summary.get("passed") or 0)
        if cases == 0:
            return cls(name=name, pass_rate=None, sample_size=0, passed_count=None)
        return cls(name=name, pass_rate=raw_passed / cases, sample_size=cases, passed_count=raw_passed)


def _validate_finite_number(name: str, value: Any, *, non_negative: bool = False) -> float:
    """校验配置数值非布尔、为有限实数（可选要求非负）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须为有限实数：{value!r}")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} 必须为有限数值：{value!r}")
    if non_negative and num < 0.0:
        raise ValueError(f"{name} 不得为负数：{value!r}")
    return num


def _validate_positive_int(name: str, value: Any) -> int:
    """校验样本量下限非布尔且为 >= 1 的整数。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} 必须为 >= 1 的整数：{value!r}")
    return value


def _validate_eval_summary(role: str, summary: EvalSetSummary) -> None:
    """二次校验评估集汇总的得分与样本量合法性（防绕过 `__post_init__` 注入非有限值或非法 None）。"""
    _validate_pass_rate(
        f"{role}（{summary.name!r}）",
        summary.pass_rate,
        summary.sample_size,
        summary.passed_count,
    )


@dataclass(frozen=True)
class ThreeSetGateConfig:
    """三集防过拟合门禁阈值与样本量下限配置。"""

    diag_target: float | None = None
    diag_min_delta: float = 0.0
    diag_require_improvement: bool = True
    regression_tolerance: float = 0.0
    holdout_tolerance: float = 0.0
    min_diag_samples: int = 1
    min_regression_samples: int = 1
    min_holdout_samples: int = 10
    allow_regression_subset: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "regression_tolerance",
            _validate_finite_number("regression_tolerance", self.regression_tolerance, non_negative=True),
        )
        object.__setattr__(
            self,
            "holdout_tolerance",
            _validate_finite_number("holdout_tolerance", self.holdout_tolerance, non_negative=True),
        )
        object.__setattr__(
            self,
            "diag_min_delta",
            _validate_finite_number("diag_min_delta", self.diag_min_delta, non_negative=False),
        )
        if self.diag_target is not None:
            target = _validate_finite_number("diag_target", self.diag_target, non_negative=True)
            if target > 1.0:
                raise ValueError("diag_target 必须在 [0.0, 1.0] 内")
            object.__setattr__(self, "diag_target", target)
        _validate_positive_int("min_diag_samples", self.min_diag_samples)
        _validate_positive_int("min_regression_samples", self.min_regression_samples)
        _validate_positive_int("min_holdout_samples", self.min_holdout_samples)
        if not isinstance(self.allow_regression_subset, bool):
            raise ValueError(f"allow_regression_subset 必须为布尔值：{self.allow_regression_subset!r}")


@dataclass(frozen=True)
class ThreeSetGateVerdict:
    """三集门禁结构化裁决结果（含分项通过标记、差值与过拟合嫌疑）。"""

    passed: bool
    status: GateStatus
    checks: dict[str, bool]
    deltas: Mapping[str, float | None]
    reasons: tuple[str, ...]
    overfit_suspected: bool = False

    def to_dict(self) -> dict[str, Any]:
        """导出为 JSON 友好字典结构。"""
        return {
            "passed": self.passed,
            "status": self.status,
            "checks": dict(self.checks),
            "deltas": dict(self.deltas),
            "reasons": list(self.reasons),
            "overfit_suspected": self.overfit_suspected,
        }

    def to_markdown(self) -> str:
        """渲染面向人工签署与 CI 报告的中文 Markdown 裁决摘要。"""
        flag = "PASS（通过）" if self.passed else "REJECT（阻断）"
        lines = [
            f"# 三集防过拟合门禁裁决：{flag}",
            "",
            f"- 状态码：`{self.status}`",
            f"- 过拟合嫌疑：{'是' if self.overfit_suspected else '否'}",
            f"- 差值（candidate - baseline）："
            f"diag `{_format_delta(self.deltas['diag'])}` ｜ "
            f"regression `{_format_delta(self.deltas['regression'])}` ｜ "
            f"holdout `{_format_delta(self.deltas['holdout'])}`",
        ]
        if self.reasons:
            lines.extend(["", "## 阻断/说明原因", ""])
            lines.extend(f"- {r}" for r in self.reasons)
        return "\n".join(lines)


@runtime_checkable
class HasThreeSetSummaries(Protocol):
    """提供 `diag` / `regression` / `holdout` 三集 `EvalSetSummary` 汇总的结构化协议。"""

    @property
    def diag(self) -> EvalSetSummary:
        """诊断集汇总。"""
        ...

    @property
    def regression(self) -> EvalSetSummary:
        """回归集汇总。"""
        ...

    @property
    def holdout(self) -> EvalSetSummary:
        """留出集汇总。"""
        ...


class ThreeSetGate:
    """三集防过拟合门禁：要求 `diag` 提升或达标、`regression` 零退化、`holdout` 不低于基线且样本充足。"""

    def __init__(self, config: ThreeSetGateConfig | None = None) -> None:
        self.config = config or ThreeSetGateConfig()

    def evaluate_three_sets(
        self,
        baseline: HasThreeSetSummaries,
        candidate: HasThreeSetSummaries,
    ) -> ThreeSetGateVerdict:
        """基于实现 `HasThreeSetSummaries` 协议的对象便捷执行三集门禁评估。"""
        if not isinstance(baseline, HasThreeSetSummaries):
            raise TypeError(
                "baseline 必须满足 HasThreeSetSummaries 协议"
                f"（需具备 diag / regression / holdout 属性）：{type(baseline).__name__}"
            )
        if not isinstance(candidate, HasThreeSetSummaries):
            raise TypeError(
                "candidate 必须满足 HasThreeSetSummaries 协议"
                f"（需具备 diag / regression / holdout 属性）：{type(candidate).__name__}"
            )
        return self.evaluate(
            baseline_diag=baseline.diag,
            candidate_diag=candidate.diag,
            baseline_regression=baseline.regression,
            candidate_regression=candidate.regression,
            baseline_holdout=baseline.holdout,
            candidate_holdout=candidate.holdout,
        )

    def evaluate(
        self,
        *,
        baseline_diag: EvalSetSummary,
        candidate_diag: EvalSetSummary,
        baseline_regression: EvalSetSummary,
        candidate_regression: EvalSetSummary,
        baseline_holdout: EvalSetSummary,
        candidate_holdout: EvalSetSummary,
    ) -> ThreeSetGateVerdict:
        """综合对比基线与候选在三集上的表现并返回结构化 `ThreeSetGateVerdict`。"""
        for role, item in (
            ("baseline_diag", baseline_diag),
            ("candidate_diag", candidate_diag),
            ("baseline_regression", baseline_regression),
            ("candidate_regression", candidate_regression),
            ("baseline_holdout", baseline_holdout),
            ("candidate_holdout", candidate_holdout),
        ):
            _validate_eval_summary(role, item)

        cfg = self.config
        diag_base, diag_cand = baseline_diag.pass_rate, candidate_diag.pass_rate
        reg_base, reg_cand = baseline_regression.pass_rate, candidate_regression.pass_rate
        hold_base, hold_cand = baseline_holdout.pass_rate, candidate_holdout.pass_rate

        diag_delta: float | None = (
            round(diag_cand - diag_base, 6)
            if diag_base is not None and diag_cand is not None
            else None
        )
        reg_delta: float | None = (
            round(reg_cand - reg_base, 6)
            if reg_base is not None and reg_cand is not None
            else None
        )
        hold_delta: float | None = (
            round(hold_cand - hold_base, 6)
            if hold_base is not None and hold_cand is not None
            else None
        )

        reasons: list[str] = []
        failed_kinds: list[str] = []

        # 样本量下限校验（防小样本噪声与空基线绕过）
        diag_sample_ok = (
            baseline_diag.sample_size >= cfg.min_diag_samples
            and candidate_diag.sample_size >= cfg.min_diag_samples
        )
        reg_sample_ok = (
            baseline_regression.sample_size >= cfg.min_regression_samples
            and candidate_regression.sample_size >= cfg.min_regression_samples
        )
        hold_sample_ok = (
            candidate_holdout.sample_size >= cfg.min_holdout_samples
            and baseline_holdout.sample_size >= cfg.min_holdout_samples
        )
        if not diag_sample_ok:
            reasons.append(
                f"diag 样本量不足：baseline={baseline_diag.sample_size}, "
                f"candidate={candidate_diag.sample_size}, 下限={cfg.min_diag_samples}"
            )
            failed_kinds.append("small_sample")
        if not reg_sample_ok:
            reasons.append(
                f"regression 样本量不足：baseline={baseline_regression.sample_size}, "
                f"candidate={candidate_regression.sample_size}, 下限={cfg.min_regression_samples}"
            )
            failed_kinds.append("small_sample")
        if not hold_sample_ok:
            reasons.append(
                f"holdout 样本量不足以抑制小样本噪声："
                f"baseline={baseline_holdout.sample_size}, candidate={candidate_holdout.sample_size}, "
                f"下限={cfg.min_holdout_samples}"
            )
            failed_kinds.append("small_sample")

        # 回归集防缩水校验（默认禁止子集对比绕过全量回归）
        reg_coverage_ok = cfg.allow_regression_subset or (
            candidate_regression.sample_size >= baseline_regression.sample_size
        )
        if not reg_coverage_ok:
            reasons.append(
                f"regression 样本量较基线缩水：baseline={baseline_regression.sample_size}, "
                f"candidate={candidate_regression.sample_size}"
                "（如确需子集对比请显式开启 allow_regression_subset=True）"
            )
            failed_kinds.append("regression")

        # 1) diag：未评分 Fail-Closed 阻断，否则要求达标或提升
        if diag_base is None or diag_cand is None or diag_delta is None:
            diag_ok = False
            reasons.append(
                f"diag 存在未评分结果（pass_rate=None）：baseline={_format_rate(diag_base)}, "
                f"candidate={_format_rate(diag_cand)}"
            )
            failed_kinds.append("ungraded")
        else:
            if cfg.diag_target is not None:
                diag_ok = diag_cand + _EPS >= cfg.diag_target
                if not diag_ok:
                    reasons.append(
                        f"diag 未达目标：candidate={diag_cand:.4f} < target={cfg.diag_target:.4f}"
                    )
            elif cfg.diag_require_improvement:
                min_req = max(0.0, cfg.diag_min_delta)
                diag_ok = (diag_delta > _EPS) if min_req == 0.0 else (diag_delta + _EPS >= min_req)
                if not diag_ok:
                    reasons.append(
                        f"diag 未较基线提升：baseline={diag_base:.4f}, "
                        f"candidate={diag_cand:.4f}（Δ={diag_delta:+.4f}）"
                    )
            else:
                diag_ok = diag_delta + _EPS >= cfg.diag_min_delta
                if not diag_ok:
                    reasons.append(f"diag 低于最小允许变化：Δ={diag_delta:+.4f} < {cfg.diag_min_delta:+.4f}")
            if not diag_ok:
                failed_kinds.append("diag")

        # 2) regression：未评分 Fail-Closed 阻断，否则要求全量黄金回归集零退化（默认 tolerance=0.0）
        if reg_base is None or reg_cand is None or reg_delta is None:
            reg_ok = False
            reasons.append(
                f"regression 存在未评分结果（pass_rate=None）：baseline={_format_rate(reg_base)}, "
                f"candidate={_format_rate(reg_cand)}"
            )
            failed_kinds.append("ungraded")
        else:
            reg_ok = reg_delta + cfg.regression_tolerance + _EPS >= 0.0
            if not reg_ok:
                reasons.append(
                    f"regression 出现退化：baseline={reg_base:.4f}, "
                    f"candidate={reg_cand:.4f}（Δ={reg_delta:+.4f}，"
                    f"容差={cfg.regression_tolerance:.4f}）"
                )
                failed_kinds.append("regression")

        # 3) holdout：未评分 Fail-Closed 阻断，否则要求隐藏留出集不低于基线
        if hold_base is None or hold_cand is None or hold_delta is None:
            hold_ok = False
            reasons.append(
                f"holdout 存在未评分结果（pass_rate=None）：baseline={_format_rate(hold_base)}, "
                f"candidate={_format_rate(hold_cand)}"
            )
            failed_kinds.append("ungraded")
        else:
            hold_ok = hold_delta + cfg.holdout_tolerance + _EPS >= 0.0
            if not hold_ok:
                reasons.append(
                    f"holdout 低于基线（疑似过拟合）：baseline={hold_base:.4f}, "
                    f"candidate={hold_cand:.4f}（Δ={hold_delta:+.4f}，"
                    f"容差={cfg.holdout_tolerance:.4f}）"
                )
                failed_kinds.append("holdout")

        overfit_suspected = (diag_delta is not None and diag_delta > _EPS) and (
            (reg_delta is not None and reg_delta < -_EPS)
            or (hold_delta is not None and hold_delta < -_EPS)
        )
        all_passed = not failed_kinds
        unique_kinds = sorted(set(failed_kinds))
        if all_passed:
            status: GateStatus = "pass"
        elif len(unique_kinds) == 1:
            only = unique_kinds[0]
            if only == "diag":
                status = "reject_diag"
            elif only == "regression":
                status = "reject_regression"
            elif only == "holdout":
                status = "reject_holdout"
            elif only == "ungraded":
                status = "reject_ungraded"
            else:
                status = "reject_small_sample"
        else:
            status = "reject_multiple"

        return ThreeSetGateVerdict(
            passed=all_passed,
            status=status,
            checks={
                "diag": diag_ok,
                "regression": reg_ok,
                "holdout": hold_ok,
                "diag_sample_size": diag_sample_ok,
                "regression_sample_size": reg_sample_ok,
                "regression_coverage": reg_coverage_ok,
                "holdout_sample_size": hold_sample_ok,
            },
            deltas={
                "diag": diag_delta,
                "regression": reg_delta,
                "holdout": hold_delta,
            },
            reasons=tuple(reasons),
            overfit_suspected=overfit_suspected,
        )


__all__ = [
    "EvalSetSummary",
    "GateStatus",
    "HasThreeSetSummaries",
    "ThreeSetGate",
    "ThreeSetGateConfig",
    "ThreeSetGateVerdict",
]
