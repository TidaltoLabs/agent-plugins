"""三集防过拟合门禁（ThreeSetGate）：校验 diag / regression / holdout 三集收敛与过拟合阻断。"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

_EPS = 1e-9

GateStatus = Literal[
    "pass",
    "reject_diag",
    "reject_regression",
    "reject_holdout",
    "reject_small_sample",
    "reject_multiple",
]


@dataclass(frozen=True)
class EvalSetSummary:
    """单个评估集（diag / regression / holdout）的归一化通过率汇总。"""

    name: str
    pass_rate: float
    sample_size: int
    passed_count: int | None = None

    def __post_init__(self) -> None:
        if isinstance(self.pass_rate, bool) or not isinstance(self.pass_rate, (int, float)):
            raise ValueError(f"评估集 {self.name!r} 的 pass_rate 必须为数值：{self.pass_rate!r}")
        rate = float(self.pass_rate)
        if not math.isfinite(rate) or rate < 0.0 or rate > 1.0:
            raise ValueError(f"评估集 {self.name!r} 的 pass_rate 必须在 [0.0, 1.0] 内：{rate!r}")
        if isinstance(self.sample_size, bool) or not isinstance(self.sample_size, int) or self.sample_size < 0:
            raise ValueError(f"评估集 {self.name!r} 的 sample_size 必须为非负整数：{self.sample_size!r}")
        object.__setattr__(self, "pass_rate", rate)

    @classmethod
    def from_suite_report(cls, name: str, report: Any) -> EvalSetSummary:
        """从 `EvalSuiteReport` 或 `AsyncEvalSuiteReport` 构造归一化汇总。"""
        total = int(report.total)
        passed = int(report.passed)
        rate = (passed / total) if total > 0 else 0.0
        return cls(name=name, pass_rate=rate, sample_size=total, passed_count=passed)

    @classmethod
    def from_baseline(cls, name: str, baseline: Mapping[str, Any]) -> EvalSetSummary:
        """从 `build_eval_baseline()` 输出字典构造归一化汇总。"""
        summary = baseline.get("summary") or {}
        cases = int(summary.get("cases") or 0)
        passed = int(summary.get("passed") or 0)
        rate = (passed / cases) if cases > 0 else 0.0
        return cls(name=name, pass_rate=rate, sample_size=cases, passed_count=passed)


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
    """二次校验评估集汇总的得分与样本量合法性（防绕过 `__post_init__` 注入非有限值）。"""
    if isinstance(summary.pass_rate, bool) or not isinstance(summary.pass_rate, (int, float)):
        raise ValueError(f"{role}（{summary.name!r}）的 pass_rate 必须为数值：{summary.pass_rate!r}")
    rate = float(summary.pass_rate)
    if not math.isfinite(rate) or rate < 0.0 or rate > 1.0:
        raise ValueError(f"{role}（{summary.name!r}）的 pass_rate 必须在 [0.0, 1.0] 的有限区间内：{rate!r}")
    if isinstance(summary.sample_size, bool) or not isinstance(summary.sample_size, int) or summary.sample_size < 0:
        raise ValueError(f"{role}（{summary.name!r}）的 sample_size 必须为非负整数：{summary.sample_size!r}")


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
    deltas: dict[str, float]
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
            f"diag `{self.deltas['diag']:+.4f}` ｜ "
            f"regression `{self.deltas['regression']:+.4f}` ｜ "
            f"holdout `{self.deltas['holdout']:+.4f}`",
        ]
        if self.reasons:
            lines.extend(["", "## 阻断/说明原因", ""])
            lines.extend(f"- {r}" for r in self.reasons)
        return "\n".join(lines)


class ThreeSetGate:
    """三集防过拟合门禁：要求 `diag` 提升或达标、`regression` 零退化、`holdout` 不低于基线且样本充足。"""

    def __init__(self, config: ThreeSetGateConfig | None = None) -> None:
        self.config = config or ThreeSetGateConfig()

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
        diag_delta = round(candidate_diag.pass_rate - baseline_diag.pass_rate, 6)
        reg_delta = round(candidate_regression.pass_rate - baseline_regression.pass_rate, 6)
        hold_delta = round(candidate_holdout.pass_rate - baseline_holdout.pass_rate, 6)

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

        # 1) diag：达标或提升
        if cfg.diag_target is not None:
            diag_ok = candidate_diag.pass_rate + _EPS >= cfg.diag_target
            if not diag_ok:
                reasons.append(
                    f"diag 未达目标：candidate={candidate_diag.pass_rate:.4f} < target={cfg.diag_target:.4f}"
                )
        elif cfg.diag_require_improvement:
            min_req = max(0.0, cfg.diag_min_delta)
            diag_ok = (diag_delta > _EPS) if min_req == 0.0 else (diag_delta + _EPS >= min_req)
            if not diag_ok:
                reasons.append(
                    f"diag 未较基线提升：baseline={baseline_diag.pass_rate:.4f}, "
                    f"candidate={candidate_diag.pass_rate:.4f}（Δ={diag_delta:+.4f}）"
                )
        else:
            diag_ok = diag_delta + _EPS >= cfg.diag_min_delta
            if not diag_ok:
                reasons.append(f"diag 低于最小允许变化：Δ={diag_delta:+.4f} < {cfg.diag_min_delta:+.4f}")
        if not diag_ok:
            failed_kinds.append("diag")

        # 2) regression：全量黄金回归集零退化（默认 tolerance=0.0）
        reg_ok = reg_delta + cfg.regression_tolerance + _EPS >= 0.0
        if not reg_ok:
            reasons.append(
                f"regression 出现退化：baseline={baseline_regression.pass_rate:.4f}, "
                f"candidate={candidate_regression.pass_rate:.4f}（Δ={reg_delta:+.4f}，"
                f"容差={cfg.regression_tolerance:.4f}）"
            )
            failed_kinds.append("regression")

        # 3) holdout：隐藏留出集不低于基线
        hold_ok = hold_delta + cfg.holdout_tolerance + _EPS >= 0.0
        if not hold_ok:
            reasons.append(
                f"holdout 低于基线（疑似过拟合）：baseline={baseline_holdout.pass_rate:.4f}, "
                f"candidate={candidate_holdout.pass_rate:.4f}（Δ={hold_delta:+.4f}，"
                f"容差={cfg.holdout_tolerance:.4f}）"
            )
            failed_kinds.append("holdout")

        overfit_suspected = (diag_delta > _EPS) and (reg_delta < -_EPS or hold_delta < -_EPS)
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
    "ThreeSetGate",
    "ThreeSetGateConfig",
    "ThreeSetGateVerdict",
]
