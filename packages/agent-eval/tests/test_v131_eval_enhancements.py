"""v1.3.1 单测：`sanitize_verdict_markers` 清洗原语与 `EvalSetSummary` 诊断字段增强。"""

from __future__ import annotations

import json
from types import MappingProxyType
from typing import Any

import pytest

from tidaltolabs.agent_eval import (
    DEFAULT_VERDICT_MARKERS,
    AsyncEvalResult,
    AsyncEvalSuiteReport,
    EvalCaseResult,
    EvalSetSummary,
    EvalSuiteReport,
    LeakageTripwire,
    sanitize_verdict_markers,
)


def test_sanitize_verdict_markers_variants_idempotent_and_leakage_clean() -> None:
    """验证默认标记词全形态清洗、幂等性、不截断长词、不误伤普通词且过 LeakageTripwire。"""
    samples = [
        "expected_answer",
        "EXPECTED_ANSWER",
        "expectedAnswer",
        "ExpectedAnswer",
        "expected-answer",
        "expected_answers",
        "EXPECTED_ANSWERS",
        "rubric",
        "RUBRICS",
        "rubric_score",
        "deterministic_eval_summary",
        "deterministicEvalSummary",
        "passed_count",
        "PASSED_COUNT",
        "pass_rate",
        "PASS_RATE",
        "passRate",
        "pass-rate",
        "golden_answer",
        "goldenAnswer",
        "ground_truth",
        "my_ground_truth_v2",
        "查看expected_answer与passRate结果，rubrics=3，EXPECTED_ANSWERS泄露",
    ]
    for raw in samples:
        once = sanitize_verdict_markers(raw)
        twice = sanitize_verdict_markers(once)
        assert once == twice, f"非幂等：{raw!r} -> {once!r} -> {twice!r}"
        assert "[verdict_term]" in once, f"未替换：{raw!r} -> {once!r}"
        LeakageTripwire.assert_no_verdict_markers({"text": once})

    # 长词不被短词截断，重叠自定义词合并为单次替换
    assert sanitize_verdict_markers("expected_answers") == "[verdict_term]"
    assert sanitize_verdict_markers("foo_bar_baz", markers=("foo_bar", "bar_baz")) == "[verdict_term]"
    assert sanitize_verdict_markers("foo_bar", markers=("foo", "foo_bar")) == "[verdict_term]"

    # 保持与 LeakageTripwire 一致的词元边界语义，不误伤普通英文单词
    assert sanitize_verdict_markers("unrubricated summary passed") == "unrubricated summary passed"
    assert sanitize_verdict_markers("") == ""
    assert sanitize_verdict_markers("keep text", markers=("", "   ")) == "keep text"

    # 默认占位符本身不命中默认裁决标记词
    LeakageTripwire.assert_no_verdict_markers({"placeholder": "[verdict_term]"})

    # 非标识符自定义标记词大小写不敏感替换
    cleaned_lit = sanitize_verdict_markers(
        "检查 Secret Token 与 FOO.BAR",
        markers=("secret token", "foo.bar"),
        replacement="[redacted]",
    )
    assert cleaned_lit == "检查 [redacted] 与 [redacted]"
    assert sanitize_verdict_markers(cleaned_lit, markers=("secret token", "foo.bar"), replacement="[redacted]") == (
        cleaned_lit
    )

    # replacement 命中待清洗标记词时硬报错，防止自锁或非幂等
    for bad_replacement in ("pass_rate", "[EXPECTED_ANSWER]", "myRubric"):
        with pytest.raises(ValueError, match="replacement"):
            sanitize_verdict_markers("safe", replacement=bad_replacement)

    # 确认 DEFAULT_VERDICT_MARKERS 全量被覆盖
    joined = " | ".join(m.upper() for m in DEFAULT_VERDICT_MARKERS)
    sanitized_joined = sanitize_verdict_markers(joined)
    LeakageTripwire.assert_no_verdict_markers({"all_markers": sanitized_joined})


def test_eval_set_summary_to_dict_backward_compat() -> None:
    """不传可选诊断字段时，`to_dict()` 保持与 v1.3.0 一致的最简 4 字段结构。"""
    s = EvalSetSummary("diag", 0.75, 8, passed_count=6)
    assert s.failure_breakdown is None
    assert s.sample_notes == ()
    assert s.to_dict() == {
        "name": "diag",
        "pass_rate": 0.75,
        "sample_size": 8,
        "passed_count": 6,
    }

    # 空 dict failure_breakdown 显式保留；空 sample_notes 不输出
    s_empty_bd = EvalSetSummary("diag", 1.0, 4, passed_count=4, failure_breakdown={})
    assert isinstance(s_empty_bd.failure_breakdown, MappingProxyType)
    assert s_empty_bd.to_dict() == {
        "name": "diag",
        "pass_rate": 1.0,
        "sample_size": 4,
        "passed_count": 4,
        "failure_breakdown": {},
    }


def test_eval_set_summary_failure_breakdown_validation_and_sanitization() -> None:
    """验证 `failure_breakdown` 键/值校验、不可变冻结、泄密词清洗及折叠累加。"""
    raw_bd = {
        "pass_rate": 2,
        "EXPECTED_ANSWER": 3,
        "timeout": 1,
    }
    summary = EvalSetSummary("diag", 0.5, 12, passed_count=6, failure_breakdown=raw_bd)
    raw_bd["timeout"] = 999  # 原字典突变不应影响 summary

    assert isinstance(summary.failure_breakdown, MappingProxyType)
    assert dict(summary.failure_breakdown) == {"[verdict_term]": 5, "timeout": 1}
    with pytest.raises(TypeError):
        summary.failure_breakdown["new_key"] = 1  # type: ignore[index]

    exported = summary.to_dict()
    assert exported["failure_breakdown"] == {"[verdict_term]": 5, "timeout": 1}
    assert json.loads(json.dumps(exported))["failure_breakdown"] == {"[verdict_term]": 5, "timeout": 1}
    LeakageTripwire.assert_no_verdict_markers(exported, ignore_fields=("pass_rate", "passed_count"))

    for bad_bd in (
        "not-a-mapping",
        {"": 1},
        {"   ": 1},
        {123: 1},
        {"timeout": -1},
        {"timeout": True},
        {"timeout": False},
        {"timeout": 1.5},
        {"timeout": "1"},
    ):
        with pytest.raises(ValueError):
            EvalSetSummary("diag", 0.5, 10, failure_breakdown=bad_bd)  # type: ignore[arg-type]


def test_eval_set_summary_sample_notes_cap_truncation_and_sanitization() -> None:
    """验证 `sample_notes` 最多保留 50 条、受控 4 键归一化、reason<=500 且清洗后过绊线。"""
    # 构造 65 条含泄密词与超长 reason 的样本（故意在 495 附近放置短词 rubric 测试先清洗再截断不越界）
    long_reason = ("x" * 492) + " rubric EXPECTED_ANSWER pass_rate " + ("y" * 200)
    raw_notes: list[dict[str, Any]] = [
        {
            "case_id": f"case_pass_rate_{idx}",
            "passed": idx % 2 == 0,
            "stage": "rubric_check",
            "reason": long_reason if idx == 0 else f"EXPECTED_ANSWER mismatch #{idx}",
            "extra_ignored": "SHOULD_NOT_APPEAR",
        }
        for idx in range(65)
    ]
    # 附加一条缺失全部可选字段的条目放进前 50 之外前测试一条放在第 2 位
    raw_notes[1] = {}

    summary = EvalSetSummary("holdout", 0.6, 65, passed_count=39, sample_notes=tuple(raw_notes))
    assert len(summary.sample_notes) == 50
    assert isinstance(summary.sample_notes[0], MappingProxyType)
    assert set(summary.sample_notes[0].keys()) == {"case_id", "passed", "stage", "reason"}
    assert len(summary.sample_notes[0]["reason"]) <= 500
    assert summary.sample_notes[1] == {"case_id": "", "passed": None, "stage": "", "reason": ""}

    exported = summary.to_dict()
    assert len(exported["sample_notes"]) == 50
    assert isinstance(exported["sample_notes"][0], dict)
    assert "extra_ignored" not in exported["sample_notes"][0]
    assert json.loads(json.dumps(exported))["sample_notes"][0]["case_id"] == "case_[verdict_term]_0"
    LeakageTripwire.assert_no_verdict_markers(exported, ignore_fields=("pass_rate", "passed_count"))

    for bad_notes in (
        "not-a-seq",
        b"bytes",
        ("not-a-mapping",),
        ({"case_id": "c1", "passed": "true"},),
    ):
        with pytest.raises(ValueError):
            EvalSetSummary("diag", 0.5, 10, sample_notes=bad_notes)  # type: ignore[arg-type]


def test_eval_set_summary_from_suite_report_aggregates_failures_safely() -> None:
    """验证 `from_suite_report` 支持桩对象、全通过、失败分类聚合（含 AsyncEvalSuiteReport）。"""

    class _MinimalReport:
        total = 5
        passed = 4

    stub = EvalSetSummary.from_suite_report("diag", _MinimalReport())
    assert stub.failure_breakdown is None and stub.sample_notes == ()
    assert stub.pass_rate == 0.8 and stub.passed_count == 4

    # 全通过 -> 无失败分类/样本摘要
    all_pass = EvalSuiteReport(
        total=1,
        passed=1,
        failed=0,
        pass_rate_pct=100.0,
        avg_latency_ms=10.0,
        p95_latency_ms=10,
        cache_hit_pct=0.0,
        results=(
            EvalCaseResult(
                case_id="ok_1",
                passed=True,
                latency_ms=10,
                finish_reason="stop",
                events=("done",),
                response_text="ok",
            ),
        ),
    )
    s_pass = EvalSetSummary.from_suite_report("regression", all_pass)
    assert s_pass.failure_breakdown is None and s_pass.sample_notes == ()
    assert set(s_pass.to_dict().keys()) == {"name", "pass_rate", "sample_size", "passed_count"}

    # 混合失败分类 + 超 50 条失败样本截断 + 泄密词自动清洗
    mixed_results: list[EvalCaseResult] = [
        EvalCaseResult(
            case_id="h1",
            passed=False,
            latency_ms=10,
            finish_reason="stop",
            events=("done",),
            response_text="",
            failure_reasons=(),
            telemetry={"hardFailures": ["MISSING_TOOL rubric"]},
        ),
        EvalCaseResult(
            case_id="l1",
            passed=False,
            latency_ms=10,
            finish_reason="stop",
            events=("done",),
            response_text="",
            failure_reasons=("LEXICAL: pass_rate mismatch",),
            telemetry={"lexicalFailures": ["LEXICAL: pass_rate mismatch"]},
        ),
        EvalCaseResult(
            case_id="f1",
            passed=False,
            latency_ms=10,
            finish_reason="circuit_breaker",
            events=(),
            response_text="",
            failure_reasons=(),
        ),
    ]
    for i in range(52):
        mixed_results.append(
            EvalCaseResult(
                case_id=f"a{i}",
                passed=False,
                latency_ms=10,
                finish_reason="stop",
                events=(),
                response_text="",
                failure_reasons=(f"EXPECTED_ANSWER missing #{i}",),
            )
        )
    mixed_report = EvalSuiteReport(
        total=len(mixed_results),
        passed=0,
        failed=len(mixed_results),
        pass_rate_pct=0.0,
        avg_latency_ms=10.0,
        p95_latency_ms=10,
        cache_hit_pct=0.0,
        results=tuple(mixed_results),
    )
    s_mixed = EvalSetSummary.from_suite_report("diag", mixed_report)
    assert dict(s_mixed.failure_breakdown or {}) == {
        "hard_failure": 1,
        "lexical_failure": 1,
        "circuit_breaker": 1,
        "assertion_failure": 52,
    }
    assert len(s_mixed.sample_notes) == 50
    assert s_mixed.sample_notes[0]["reason"] == "MISSING_TOOL [verdict_term]"
    LeakageTripwire.assert_no_verdict_markers(s_mixed.to_dict(), ignore_fields=("pass_rate", "passed_count"))

    # AsyncEvalSuiteReport 兼容验证
    async_rep = AsyncEvalSuiteReport(
        total=1,
        passed=0,
        failed=1,
        pass_rate_pct=0.0,
        avg_latency_ms=15.0,
        p95_latency_ms=15,
        cache_hit_pct=0.0,
        results=(
            AsyncEvalResult(
                case_id="as_1",
                passed=False,
                latency_ms=15,
                turns_executed=1,
                hitl_rounds=0,
                events=(),
                response_text="",
                failure_reasons=("ASYNC_TASK_TIMEOUT",),
            ),
        ),
    )
    s_async = EvalSetSummary.from_suite_report("holdout", async_rep)
    assert dict(s_async.failure_breakdown or {}) == {"assertion_failure": 1}
    assert len(s_async.sample_notes) == 1
