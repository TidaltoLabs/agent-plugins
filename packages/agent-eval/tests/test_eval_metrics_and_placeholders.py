"""Wave 3 `ChartPlaceholderValidator`、通用百分位/TTFT/缓存统计与报告渲染单元测试。"""

from __future__ import annotations

from typing import Any

from tidaltolabs.agent_eval import (
    ChartPlaceholderValidator,
    EvalCaseResult,
    EvalMetricsSummary,
    percentile_value,
    render_eval_metrics_markdown,
    summarize_eval_metrics,
)


def test_chart_placeholder_validator_happy_and_edge_cases() -> None:
    """验证围栏内伪占位符忽略、悬空、重复、未引用与空序列图表检出。"""
    md_ok = (
        "# 月度分析\n\n"
        "[[chart:ch_trend]]\n\n"
        "```markdown\n"
        "[[chart:ignored_in_fence]]\n"
        "```\n"
    )
    charts_ok = [
        {"chartId": "ch_trend", "chartType": "echarts", "option": {"series": [{"type": "line", "data": [1, 2, 3]}]}},
    ]
    v = ChartPlaceholderValidator(require_all_charts_referenced=True)
    rep_ok = v.validate(md_ok, charts_ok)
    assert rep_ok.valid is True
    assert rep_ok.metrics["uniquePlaceholderCount"] == 1
    assert rep_ok.metrics["danglingIds"] == []

    # 测试悬空、重复、未引用、空序列同时存在 + mermaid bypass
    md_bad = "[[chart:ch_trend]]\n[[chart:ch_trend]]\n[[chart:ch_ghost]]\n"
    charts_bad: list[dict[str, Any]] = [
        {"chartId": "ch_trend", "option": {"series": [{"data": []}]}},
        {"chart_id": "ch_unused", "chartType": "echarts", "option": {"series": [{"data": [10]}]}},
        {"chartId": "ch_mermaid", "chartType": "mermaid", "diagramCode": "flowchart LR\nA-->B"},
    ]
    rep_bad = v.validate(md_bad, charts_bad)
    codes = {it.code for it in rep_bad.issues}
    assert rep_bad.valid is False
    assert {
        "CHART_PLACEHOLDER_DUPLICATE",
        "CHART_PLACEHOLDER_DANGLING",
        "CHART_UNREFERENCED",
        "CHART_EMPTY_SERIES",
    }.issubset(codes)
    assert rep_bad.metrics["emptySeriesIds"] == ["ch_trend"]


def test_eval_metrics_summary_percentiles_ttft_cache_delta_and_markdown() -> None:
    """验证 percentile_value、summarize_eval_metrics（分模式与缓存增量）及 Markdown/JSON 输出。"""
    assert percentile_value([], 95) == 0.0
    assert percentile_value([40.0, 10.0, 30.0, 20.0], 0) == 10.0
    assert percentile_value([10.0, 20.0, 30.0, 40.0], 50) == 20.0
    assert percentile_value(list(range(1, 21)), 95) == 19.0

    results = [
        EvalCaseResult(
            case_id="c1",
            passed=True,
            latency_ms=100,
            finish_reason="stop",
            events=("done",),
            response_text="ok",
            prompt_tokens=1000,
            completion_tokens=200,
            cached_tokens=800,
            telemetry={"ttftMs": 45},
            case_metadata={"mode": "sql_qa"},
        ),
        EvalCaseResult(
            case_id="c2",
            passed=False,
            latency_ms=500,
            finish_reason="max_steps",
            events=("error",),
            response_text="err",
            prompt_tokens=1000,
            completion_tokens=100,
            cached_tokens=200,
            telemetry={"ttft_ms": 120},
            case_metadata={"mode": "report"},
        ),
    ]
    summary = summarize_eval_metrics(results, baseline_cache_hit_pct=40.0)
    assert isinstance(summary, EvalMetricsSummary)
    assert summary.total == 2 and summary.passed == 1 and summary.failed == 1
    assert summary.pass_rate_pct == 50.0
    assert summary.avg_latency_ms == 300.0
    assert summary.p50_latency_ms == 100.0
    assert summary.p95_latency_ms == 500.0
    assert summary.avg_ttft_ms == 82.5 and summary.p95_ttft_ms == 120.0
    assert summary.cache_hit_pct == 50.0
    assert summary.vllm_cache_hit_delta_pct == 10.0
    assert set(summary.by_mode.keys()) == {"report", "sql_qa"}

    d = summary.to_dict()
    assert d["vllmCacheHitDeltaPct"] == 10.0 and d["byMode"]["sql_qa"]["passRatePct"] == 100.0
    md = render_eval_metrics_markdown(summary, title="专项评测报告")
    assert "# 专项评测报告" in md and "+10.00%" in md and "`sql_qa`" in md
    assert summary.to_markdown(title="专项评测报告") == md

    empty = summarize_eval_metrics([])
    assert empty.total == 0 and empty.avg_ttft_ms is None and empty.vllm_cache_hit_delta_pct is None

    # 验证 dataset.source 供数、graph nodes/links、ttftMs=None 回退及负零保护
    rep_ds = ChartPlaceholderValidator(
        require_all_charts_referenced=True,
        forbid_duplicate_placeholders=False,
        check_non_empty_series=True,
    ).validate(
        "[[chart:ch_ds]] [[chart:ch_ds]] [[chart:ch_graph]]",
        [
            {
                "chartId": "ch_ds",
                "option": {"dataset": {"source": [["a", 1]]}, "series": {"type": "bar"}},
            },
            {
                "chartId": "ch_graph",
                "option": {"series": [{"type": "graph", "nodes": [{"name": "A"}], "links": []}]},
            },
        ],
    )
    assert rep_ds.valid is True

    neg_delta = summarize_eval_metrics(
        [
            EvalCaseResult(
                case_id="c_neg",
                passed=True,
                latency_ms=50,
                finish_reason="stop",
                events=("done",),
                response_text="ok",
                prompt_tokens=100,
                cached_tokens=0,
                telemetry={"ttftMs": None, "ttft_ms": 20},
            )
        ],
        baseline_cache_hit_pct=10.0,
    )
    assert neg_delta.avg_ttft_ms == 20.0
    assert "-10.00%" in neg_delta.to_markdown()
    zero_summary = EvalMetricsSummary(
        total=1,
        passed=1,
        failed=0,
        pass_rate_pct=100.0,
        avg_latency_ms=10.0,
        p50_latency_ms=10.0,
        p95_latency_ms=10.0,
        p99_latency_ms=10.0,
        vllm_cache_hit_delta_pct=-0.0,
    )
    assert "+0.00%" in zero_summary.to_markdown() and "+-0.00%" not in zero_summary.to_markdown()
