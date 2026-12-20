"""黄金评测数据模型、结果转换桥接与遥测摘要画像。"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from tidaltolabs.agent_protocol import HitlRequestEventPayload

from tidaltolabs.agent_eval.compare import build_eval_baseline
from tidaltolabs.agent_eval.rules import (
    LEXICAL_PREFIX,
    EvalRuleEngine,
    EvalTraceView,
    EvalUsageSummary,
    RuleTurnResult,
)


@dataclass(frozen=True)
class EvalCase:
    """单个黄金评测用例定义。"""

    case_id: str
    prompt: str
    mode: str = "default"
    user_id: str | int = "eval_runner"
    username: str = "eval_runner"
    expected_substrings: tuple[str, ...] = ()
    forbidden_substrings: tuple[str, ...] = ()
    expected_events: tuple[str, ...] = ()
    expected_finish_reason: str | None = "stop"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EvalCaseResult:
    """单个用例的执行证据与判定结果。"""

    case_id: str
    passed: bool
    latency_ms: int
    finish_reason: str | None
    events: tuple[str, ...]
    response_text: str
    prompt_tokens: int = 0
    cached_tokens: int = 0
    failure_reasons: tuple[str, ...] = ()
    telemetry: dict[str, Any] = field(default_factory=dict)
    user_text: str = ""
    tool_calls: tuple[tuple[str, dict[str, Any]], ...] = ()
    tool_results: tuple[tuple[str, str], ...] = ()
    completion_tokens: int = 0
    case_metadata: dict[str, Any] = field(default_factory=dict)
    pending_confirm: tuple[str, dict[str, Any]] | None = None
    trace_events: tuple[dict[str, Any], ...] = ()
    transitions: tuple[dict[str, Any], ...] = ()
    llm_calls: int = 0
    node_errors: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class EvalSuiteReport:
    """黄金评测套件聚合统计与逐条证据。"""

    total: int
    passed: int
    failed: int
    pass_rate_pct: float
    avg_latency_ms: float
    p95_latency_ms: int
    cache_hit_pct: float
    results: tuple[EvalCaseResult, ...]

    def to_dict(self) -> dict[str, Any]:
        """转换为纯 JSON 友好字典结构。"""
        return {
            "total": self.total,
            "passed": self.passed,
            "failed": self.failed,
            "passRatePct": self.pass_rate_pct,
            "avgLatencyMs": self.avg_latency_ms,
            "p95LatencyMs": self.p95_latency_ms,
            "cacheHitPct": self.cache_hit_pct,
            "results": [
                {
                    "caseId": r.case_id,
                    "passed": r.passed,
                    "latencyMs": r.latency_ms,
                    "finishReason": r.finish_reason,
                    "events": list(r.events),
                    "responseText": r.response_text,
                    "promptTokens": r.prompt_tokens,
                    "completionTokens": r.completion_tokens,
                    "cachedTokens": r.cached_tokens,
                    "llmCalls": r.llm_calls,
                    "telemetry": dict(r.telemetry),
                    "toolCalls": [{"tool": n, "args": dict(a)} for n, a in r.tool_calls],
                    "toolResults": [{"tool": n, "summary": s} for n, s in r.tool_results],
                    "transitions": [dict(t) for t in r.transitions],
                    "nodeErrors": [dict(e) for e in r.node_errors],
                    "failureReasons": list(r.failure_reasons),
                }
                for r in self.results
            ],
        }

    def to_markdown(self) -> str:
        """生成面向人工与自动化复盘的 Markdown 报告（强制保留全部未通过用例完整证据）。"""
        lines = [
            "# 黄金评测套件执行报告",
            "",
            f"- 总用例数：**{self.total}** ｜ 通过：**{self.passed}** ｜ 未通过：**{self.failed}**",
            f"- 通过率：**{self.pass_rate_pct:.2f}%**",
            f"- 延时分布：均值 **{self.avg_latency_ms:.1f} ms** ｜ P95 **{self.p95_latency_ms} ms**",
            f"- 前缀缓存命中率：**{self.cache_hit_pct:.2f}%**",
            "",
            "| 用例 ID | 结果 | 耗时 (ms) | 终态 | 失败原因 |",
            "| --- | --- | ---: | --- | --- |",
        ]
        for r in self.results:
            flag = "通过" if r.passed else "未通过"
            reason = "；".join(r.failure_reasons) if r.failure_reasons else "—"
            lines.append(f"| `{r.case_id}` | {flag} | {r.latency_ms} | `{r.finish_reason or '-'}` | {reason} |")

        failed_cases = [r for r in self.results if not r.passed]
        if failed_cases:
            lines.extend(["", "## 未通过用例证据复盘", ""])
            for r in failed_cases:
                lines.extend(
                    [
                        f"### `{r.case_id}`",
                        f"- 失败原因：{'；'.join(r.failure_reasons)}",
                        f"- 观测事件序列：`{', '.join(r.events)}`",
                        f"- 实机回复：\n\n```\n{r.response_text}\n```\n",
                    ]
                )
        return "\n".join(lines)


def case_result_to_rule_turn(
    result: EvalCaseResult,
    *,
    user_text: str | None = None,
) -> RuleTurnResult:
    """将 EvalCaseResult 无损转换为 EvalRuleEngine 所需的 RuleTurnResult 载体。"""
    telem = result.telemetry or {}
    llm_calls = result.llm_calls or int(telem.get("llmCalls") or 0)
    trace_list: list[dict[str, Any]] = [dict(ev) for ev in result.trace_events]
    seen_event_names = {str(ev.get("event") or "") for ev in trace_list}
    for ev_name in result.events:
        if ev_name not in seen_event_names:
            trace_list.append({"event": ev_name})
            seen_event_names.add(ev_name)
    for tr in result.transitions:
        trace_list.append({"event": "phase_changed", **tr})

    # 追踪事件为空且无节点错误时不得传入空 EvalTraceView，避免 EvalRuleEngine 误判追踪缺失
    trace = (
        EvalTraceView(
            events=tuple(trace_list),
            tool_sequence=tuple(name for name, _ in result.tool_calls),
            model_calls=llm_calls,
            node_errors=result.node_errors,
        )
        if (trace_list or result.node_errors)
        else None
    )
    usage = EvalUsageSummary(
        input_tokens=result.prompt_tokens,
        output_tokens=result.completion_tokens,
        llm_calls=llm_calls,
    )
    return RuleTurnResult(
        reply=result.response_text,
        user_text=result.user_text if user_text is None else user_text,
        tool_calls=result.tool_calls,
        pending_confirm=result.pending_confirm,
        seconds=result.latency_ms / 1000.0,
        tool_results=result.tool_results,
        trace=trace,
        usage=usage,
        telemetry=dict(result.telemetry) if result.telemetry is not None else None,
    )


def _merge_unique(first: Sequence[str], second: Sequence[str]) -> list[str]:
    """按出现顺序去重合并两段失败原因列表。"""
    seen: set[str] = set()
    out: list[str] = []
    for item in (*first, *second):
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def suite_report_to_baseline(
    report: EvalSuiteReport,
    *,
    suite: str,
    model: str,
    world: str = "remote",
    note: str = "",
    harness_sha: str | None = None,
    prompt_sha256: str = "unknown",
    gateway_host: str = "unknown",
    run_origin: str = "runner",
    orchestrator: str = "agent_core",
    rule_engine: EvalRuleEngine | None = None,
    case_expectations: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """将 EvalSuiteReport 桥接转换为 build_eval_baseline() 零原文脱敏基线（可直接传给 diff_eval_baselines）。"""
    runs: list[dict[str, Any]] = []
    for r in report.results:
        hard_failures: list[str]
        passed_flag = r.passed
        base_hard = [f for f in r.failure_reasons if not f.startswith(LEXICAL_PREFIX)]
        if rule_engine is not None and case_expectations and r.case_id in case_expectations:
            raw_exp = case_expectations[r.case_id]
            expect_map = raw_exp["expect"] if isinstance(raw_exp.get("expect"), Mapping) else raw_exp
            rule_ev = rule_engine.evaluate(
                expect_map,
                case_result_to_rule_turn(r),
            )
            hard_failures = _merge_unique(base_hard, rule_ev.hard_failures)
            passed_flag = r.passed and rule_ev.passed
        else:
            stored_hard = (r.telemetry or {}).get("hardFailures")
            if isinstance(stored_hard, Sequence) and not isinstance(stored_hard, str):
                hard_failures = _merge_unique([str(x) for x in stored_hard], base_hard)
            else:
                hard_failures = base_hard

        crash_prefixes = ("触发异常事件", "运行抛出未捕获异常", "远端 SSE 请求异常")
        crashes = [f for f in r.failure_reasons if f.startswith(crash_prefixes)]
        case_sha = r.case_metadata.get("case_sha") or hashlib.sha256(
            f"{r.case_id}:{r.user_text}".encode()
        ).hexdigest()[:16]
        telem = r.telemetry or {}
        llm_calls = int(r.llm_calls or telem.get("llmCalls") or 0)
        judge_obj = telem.get("judge")

        reply_sha256 = (
            hashlib.sha256(r.response_text.encode("utf-8")).hexdigest()
            if r.response_text
            else ""
        )
        run_entry: dict[str, Any] = {
            "id": r.case_id,
            "model": model,
            "world": world,
            "prompt_sha256": prompt_sha256,
            "gateway_host": gateway_host,
            "run_origin": run_origin,
            "orchestrator": orchestrator,
            "case_sha": str(case_sha),
            "reply_sha256": reply_sha256,
            "category": r.case_metadata.get("category"),
            "severity": r.case_metadata.get("severity", "normal"),
            "passed": passed_flag,
            "hard_failures": hard_failures,
            "crashes": crashes,
            "seconds": round(r.latency_ms / 1000.0, 4),
            "usage": {
                "input_tokens": r.prompt_tokens,
                "output_tokens": r.completion_tokens,
                "llm_calls": llm_calls,
            },
        }
        if isinstance(judge_obj, Mapping) and judge_obj.get("scores"):
            run_entry["judge"] = dict(judge_obj)
        runs.append(run_entry)

    return build_eval_baseline(runs, suite=suite, note=note, harness_sha=harness_sha)


def _extract_hitl_pending_confirm(payload: HitlRequestEventPayload) -> tuple[str, dict[str, Any]]:
    """从 HITL 请求流式事件提取 `(tool_name, args_map)` 用于规则引擎 `pending_confirm` 核验。"""
    hitl_meta = dict(payload.metadata or {})
    tool_name = str(hitl_meta.get("toolName") or payload.kind)
    raw_args = hitl_meta.get("args") or hitl_meta.get("arguments")
    if isinstance(raw_args, Mapping):
        args_map = dict(raw_args)
    elif isinstance(payload.initial_values, Mapping) and payload.initial_values:
        args_map = dict(payload.initial_values)
    else:
        args_map = hitl_meta
    return tool_name, args_map


@dataclass(frozen=True)
class TelemetrySummary:
    """决策模型（System 1）与执行熔断遥测聚合画像。"""

    total_cases: int
    system1_ready_pct: float
    guard_source_counts: dict[str, int]
    avg_guard_latency_ms: float
    breaker_tripped_count: int
    cache_hit_pct: float

    def compare(self, baseline: TelemetrySummary) -> dict[str, Any]:
        """对比当前遥测快照与基线快照的关键指标差值。"""
        return {
            "system1ReadyPctDelta": round(self.system1_ready_pct - baseline.system1_ready_pct, 2),
            "avgGuardLatencyMsDelta": round(self.avg_guard_latency_ms - baseline.avg_guard_latency_ms, 2),
            "breakerTrippedDelta": self.breaker_tripped_count - baseline.breaker_tripped_count,
            "cacheHitPctDelta": round(self.cache_hit_pct - baseline.cache_hit_pct, 2),
        }

    def to_markdown(self) -> str:
        """渲染便于人工审阅的决策遥测摘要 Markdown。"""
        dist = "、".join(f"`{k}`={v}" for k, v in sorted(self.guard_source_counts.items())) or "无"
        return "\n".join(
            [
                "# 决策与运行遥测画像",
                f"- 样本总量：**{self.total_cases}**",
                f"- System 1 就绪率：**{self.system1_ready_pct:.2f}%**",
                f"- Guard 均值延时：**{self.avg_guard_latency_ms:.1f} ms**",
                f"- 触发熔断终态数：**{self.breaker_tripped_count}**",
                f"- 前缀缓存命中率：**{self.cache_hit_pct:.2f}%**",
                f"- 护栏来源分布：{dist}",
            ]
        )


class DecisionTelemetryProbe:
    """从评测结果或遥测记录中聚合 System 1 决策画像与熔断统计。"""

    @staticmethod
    def summarize_results(results: Sequence[EvalCaseResult]) -> TelemetrySummary:
        """汇总单批评测结果中的 System 1 就绪率、护栏延时、熔断次数与前缀缓存命中率。"""
        total = len(results)
        ready_cnt = 0
        guard_counts: dict[str, int] = {}
        latencies: list[float] = []
        breaker_cnt = 0
        sum_prompt = 0
        sum_cached = 0

        for r in results:
            sum_prompt += r.prompt_tokens
            sum_cached += r.cached_tokens
            if r.finish_reason == "circuit_breaker":
                breaker_cnt += 1
            tel = r.telemetry or {}
            if tel.get("system1Ready"):
                ready_cnt += 1
            src = str(tel.get("guardSource") or "unknown")
            guard_counts[src] = guard_counts.get(src, 0) + 1
            lat = tel.get("guardLatencyMs")
            if isinstance(lat, (int, float)) and not isinstance(lat, bool) and math.isfinite(float(lat)):
                latencies.append(float(lat))

        return TelemetrySummary(
            total_cases=total,
            system1_ready_pct=round((ready_cnt / total) * 100, 2) if total else 0.0,
            guard_source_counts=guard_counts,
            avg_guard_latency_ms=round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
            breaker_tripped_count=breaker_cnt,
            cache_hit_pct=round((sum_cached / sum_prompt) * 100, 2) if sum_prompt > 0 else 0.0,
        )


__all__ = [
    "DecisionTelemetryProbe",
    "EvalCase",
    "EvalCaseResult",
    "EvalSuiteReport",
    "TelemetrySummary",
    "case_result_to_rule_turn",
    "suite_report_to_baseline",
]
