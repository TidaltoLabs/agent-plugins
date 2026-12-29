"""通用评测指标统计聚合（P50/P95/P99、TTFT、缓存命中增量）与 Markdown/JSON 报告渲染器。"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from tidaltolabs.agent_eval.models import EvalCaseResult


def percentile_value(values: Sequence[int | float], pct: float) -> float:
    """按标准最近秩（nearest-rank，`ceil(p/100 * N) - 1`）算法计算百分位数（空序列返回 `0.0`）。"""
    clean = sorted(
        float(v)
        for v in values
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
    )
    if not clean:
        return 0.0
    clamped = max(0.0, min(100.0, float(pct)))
    if clamped == 0.0:
        return clean[0]
    idx = max(0, min(len(clean) - 1, math.ceil((clamped / 100.0) * len(clean)) - 1))
    return clean[idx]


def _extract_ttft_ms(result: EvalCaseResult) -> float | None:
    tel = result.telemetry or {}
    raw = tel["ttftMs"] if tel.get("ttftMs") is not None else tel.get("ttft_ms")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if math.isfinite(val) and val >= 0:
            return val
    return None


def _extract_case_mode(result: EvalCaseResult) -> str:
    meta = result.case_metadata or {}
    tel = result.telemetry or {}
    raw = meta.get("mode") or tel.get("mode")
    text = str(raw).strip() if raw is not None else ""
    return text or "default"


@dataclass(frozen=True)
class EvalMetricsSummary:
    """黄金评测通用统计与缓存增量聚合画像（支持 JSON 序列化与 Markdown 报告渲染）。"""

    total: int
    passed: int
    failed: int
    pass_rate_pct: float
    avg_latency_ms: float
    p50_latency_ms: float
    p95_latency_ms: float
    p99_latency_ms: float
    avg_ttft_ms: float | None = None
    p95_ttft_ms: float | None = None
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_cached_tokens: int = 0
    cache_hit_pct: float = 0.0
    vllm_cache_hit_delta_pct: float | None = None
    graded_count: int = 0
    ungraded_count: int = 0
    judge_denominator: int = 0
    judge_mean_scores: dict[str, float] = field(default_factory=dict)
    by_mode: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """导出为 CamelCase JSON 友好字典结构。"""
        return {
            "total": self.total,
            "passed": self.passed,
            "failed": self.failed,
            "passRatePct": self.pass_rate_pct,
            "avgLatencyMs": self.avg_latency_ms,
            "p50LatencyMs": self.p50_latency_ms,
            "p95LatencyMs": self.p95_latency_ms,
            "p99LatencyMs": self.p99_latency_ms,
            "avgTtftMs": self.avg_ttft_ms,
            "p95TtftMs": self.p95_ttft_ms,
            "totalPromptTokens": self.total_prompt_tokens,
            "totalCompletionTokens": self.total_completion_tokens,
            "totalCachedTokens": self.total_cached_tokens,
            "cacheHitPct": self.cache_hit_pct,
            "vllmCacheHitDeltaPct": self.vllm_cache_hit_delta_pct,
            "gradedCount": self.graded_count,
            "ungradedCount": self.ungraded_count,
            "judgeDenominator": self.judge_denominator,
            "judgeMeanScores": dict(self.judge_mean_scores),
            "byMode": {k: dict(v) for k, v in self.by_mode.items()},
        }

    def to_markdown(self, *, title: str = "评测指标汇总报告") -> str:
        """生成面向人工或 CI 审阅的中文 Markdown 汇总报告。"""
        return render_eval_metrics_markdown(self, title=title)


def summarize_eval_metrics(
    results: Sequence[EvalCaseResult],
    *,
    baseline_cache_hit_pct: float | None = None,
) -> EvalMetricsSummary:
    """从逐条 `EvalCaseResult` 聚合延时百分位、TTFT、Token 用量、前缀缓存命中率与分模式统计。"""
    total = len(results)
    passed = sum(1 for r in results if r.passed)
    failed = total - passed
    pass_rate = round((passed / total) * 100, 2) if total else 100.0

    latencies = [float(r.latency_ms) for r in results]
    avg_latency = round(sum(latencies) / total, 1) if total else 0.0
    p50_latency = round(percentile_value(latencies, 50), 1)
    p95_latency = round(percentile_value(latencies, 95), 1)
    p99_latency = round(percentile_value(latencies, 99), 1)

    ttfts = [v for v in (_extract_ttft_ms(r) for r in results) if v is not None]
    avg_ttft = round(sum(ttfts) / len(ttfts), 1) if ttfts else None
    p95_ttft = round(percentile_value(ttfts, 95), 1) if ttfts else None

    sum_prompt = sum(max(0, int(r.prompt_tokens)) for r in results)
    sum_completion = sum(max(0, int(r.completion_tokens)) for r in results)
    sum_cached = sum(max(0, int(r.cached_tokens)) for r in results)
    cache_pct = round((sum_cached / sum_prompt) * 100, 2) if sum_prompt > 0 else 0.0
    if baseline_cache_hit_pct is not None:
        raw_delta = round(cache_pct - float(baseline_cache_hit_pct), 2)
        delta_pct: float | None = 0.0 if abs(raw_delta) < 1e-9 else raw_delta
    else:
        delta_pct = None

    grouped: dict[str, list[EvalCaseResult]] = {}
    for r in results:
        grouped.setdefault(_extract_case_mode(r), []).append(r)

    by_mode: dict[str, dict[str, Any]] = {}
    for mode, items in sorted(grouped.items()):
        m_total = len(items)
        m_passed = sum(1 for item in items if item.passed)
        m_lat = [float(item.latency_ms) for item in items]
        m_prompt = sum(max(0, int(item.prompt_tokens)) for item in items)
        m_cached = sum(max(0, int(item.cached_tokens)) for item in items)
        by_mode[mode] = {
            "total": m_total,
            "passed": m_passed,
            "failed": m_total - m_passed,
            "passRatePct": round((m_passed / m_total) * 100, 2) if m_total else 100.0,
            "avgLatencyMs": round(sum(m_lat) / m_total, 1) if m_total else 0.0,
            "p95LatencyMs": round(percentile_value(m_lat, 95), 1),
            "cacheHitPct": round((m_cached / m_prompt) * 100, 2) if m_prompt > 0 else 0.0,
        }

    # 严守 None != 0 失败隔离语义：未评/异常/超时样本绝不计入均值分母
    graded_count = 0
    ungraded_count = 0
    judge_dim_values: dict[str, list[float]] = {}
    for r in results:
        j_obj = (r.telemetry or {}).get("judge")
        if not isinstance(j_obj, Mapping):
            continue
        scores_obj = j_obj.get("scores")
        is_valid = (
            j_obj.get("graded") is not False
            and j_obj.get("error") is None
            and isinstance(scores_obj, Mapping)
            and len(scores_obj) > 0
        )
        if not is_valid:
            ungraded_count += 1
            continue
        assert isinstance(scores_obj, Mapping)
        has_valid_dim = False
        for dim, raw_score in scores_obj.items():
            if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                continue
            val = float(raw_score)
            if math.isfinite(val):
                judge_dim_values.setdefault(str(dim), []).append(val)
                has_valid_dim = True
        if has_valid_dim:
            graded_count += 1
        else:
            ungraded_count += 1
    judge_mean_scores = {
        dim: round(sum(vals) / len(vals), 2)
        for dim, vals in sorted(judge_dim_values.items())
        if vals
    }

    return EvalMetricsSummary(
        total=total,
        passed=passed,
        failed=failed,
        pass_rate_pct=pass_rate,
        avg_latency_ms=avg_latency,
        p50_latency_ms=p50_latency,
        p95_latency_ms=p95_latency,
        p99_latency_ms=p99_latency,
        avg_ttft_ms=avg_ttft,
        p95_ttft_ms=p95_ttft,
        total_prompt_tokens=sum_prompt,
        total_completion_tokens=sum_completion,
        total_cached_tokens=sum_cached,
        cache_hit_pct=cache_pct,
        vllm_cache_hit_delta_pct=delta_pct,
        graded_count=graded_count,
        ungraded_count=ungraded_count,
        judge_denominator=graded_count,
        judge_mean_scores=judge_mean_scores,
        by_mode=by_mode,
    )


def render_eval_metrics_markdown(
    summary: EvalMetricsSummary,
    *,
    title: str = "评测指标汇总报告",
) -> str:
    """将 `EvalMetricsSummary` 渲染为结构化 Markdown 指标汇总文档。"""
    lines = [
        f"# {title}",
        "",
        f"- 总用例：**{summary.total}** ｜ 通过：**{summary.passed}** ｜ 失败：**{summary.failed}**"
        f" ｜ 通过率：**{summary.pass_rate_pct:.2f}%**",
        f"- 端到端延时：均值 **{summary.avg_latency_ms:.1f} ms** ｜ P50 **{summary.p50_latency_ms:.1f} ms**"
        f" ｜ P95 **{summary.p95_latency_ms:.1f} ms** ｜ P99 **{summary.p99_latency_ms:.1f} ms**",
    ]
    if summary.avg_ttft_ms is not None and summary.p95_ttft_ms is not None:
        lines.append(
            f"- 首字延时（TTFT）：均值 **{summary.avg_ttft_ms:.1f} ms** ｜ P95 **{summary.p95_ttft_ms:.1f} ms**"
        )
    cache_line = (
        f"- Token 与缓存：Prompt **{summary.total_prompt_tokens}** / Completion **{summary.total_completion_tokens}**"
        f" / Cached **{summary.total_cached_tokens}**（命中率 **{summary.cache_hit_pct:.2f}%**）"
    )
    if summary.vllm_cache_hit_delta_pct is not None:
        delta = 0.0 if abs(summary.vllm_cache_hit_delta_pct) < 1e-9 else summary.vllm_cache_hit_delta_pct
        sign = "+" if delta >= 0 else ""
        cache_line += f" ｜ 相对基线变化 **{sign}{delta:.2f}%**"
    lines.append(cache_line)

    if summary.graded_count > 0 or summary.ungraded_count > 0:
        scores_str = (
            "、".join(f"{k}={v:.2f}" for k, v in sorted(summary.judge_mean_scores.items()))
            if summary.judge_mean_scores
            else "无有效分数"
        )
        lines.append(
            f"- LLM 评审软指标：有效样本分母 **{summary.judge_denominator}** ｜ 未评/隔离 **{summary.ungraded_count}**"
            f" ｜ 均值（{scores_str}）"
        )

    if summary.by_mode:
        lines.extend(
            [
                "",
                "## 分模式统计",
                "",
                "| 模式 | 用例数 | 通过率 | 均值延时 (ms) | P95 延时 (ms) | 缓存命中率 |",
                "| --- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for mode, m in summary.by_mode.items():
            lines.append(
                f"| `{mode}` | {m['total']} | {m['passRatePct']:.2f}% | "
                f"{m['avgLatencyMs']:.1f} | {m['p95LatencyMs']:.1f} | {m['cacheHitPct']:.2f}% |"
            )
    return "\n".join(lines)


__all__ = [
    "EvalMetricsSummary",
    "percentile_value",
    "render_eval_metrics_markdown",
    "summarize_eval_metrics",
]
