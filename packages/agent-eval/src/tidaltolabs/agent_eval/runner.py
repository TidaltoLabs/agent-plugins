"""通用黄金评测集批量运行器，支持指标/缓存命中统计与失败用例完整证据复盘输出。"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import math
import ssl
import string
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx
from tidaltolabs.agent_core import AgentRuntimeApp, TurnInput
from tidaltolabs.agent_protocol import (
    ChartArtifactPayload,
    ContentDeltaPayload,
    CustomArtifactPayload,
    DonePayload,
    ErrorPayload,
    EvidenceMetaPayload,
    EvidenceTablePayload,
    HitlRequestEventPayload,
    PhaseChangedPayload,
    StepEndPayload,
    StepStartPayload,
    ThinkingDeltaPayload,
    parse_sse_frame,
)

from tidaltolabs.agent_eval.compare import build_eval_baseline
from tidaltolabs.agent_eval.judge import LlmReplyJudge
from tidaltolabs.agent_eval.rules import (
    LEXICAL_PREFIX,
    EvalRuleEngine,
    EvalTraceView,
    EvalUsageSummary,
    RuleTurnResult,
)
from tidaltolabs.agent_eval.trace import DecisionTraceCollector, summarize_trace_events


def _validate_path_template(param_name: str, template: str, allowed_fields: frozenset[str]) -> None:
    """在构造期严格校验 URL 路径模板占位符，仅允许白名单裸变量名，拒绝格式说明符/转换标记与语法错误。"""
    formatter = string.Formatter()
    try:
        parsed = list(formatter.parse(template))
    except ValueError as exc:
        raise ValueError(f"{param_name} 路径模板语法非法: {exc}") from exc
    for _literal, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue
        if format_spec or conversion:
            raise ValueError(
                f"{param_name} 占位符 {{{field_name}}} 不允许使用格式说明符或转换标记"
            )
        if field_name not in allowed_fields:
            if not allowed_fields:
                raise ValueError(f"{param_name} 含非法占位符 {{{field_name}}}，不允许包含占位符")
            allowed = ", ".join(sorted(allowed_fields))
            raise ValueError(
                f"{param_name} 含非法占位符 {{{field_name}}}，仅允许: {allowed}"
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


class GoldenEvalRunner:
    """并发驱动 AgentRuntimeApp.run_turn 执行黄金评测集并生成诊断报告。"""

    def __init__(
        self,
        app: AgentRuntimeApp,
        *,
        concurrency: int = 4,
        rule_engine: EvalRuleEngine | None = None,
        judge: LlmReplyJudge | None = None,
        trace_collector: DecisionTraceCollector | None = None,
        judge_timeout_seconds: float = 30.0,
    ) -> None:
        self._app = app
        self._concurrency = max(1, concurrency)
        self._rule_engine = rule_engine
        self._judge = judge
        self._trace_collector = trace_collector
        self._judge_timeout_seconds = max(0.05, float(judge_timeout_seconds))

        self._collector_lock = asyncio.Lock()
        self._collector_refcounts: dict[int, int] = {}
        self._preexisting_collectors: set[int] = set()

    async def _acquire_collector(self, collector: DecisionTraceCollector, *, managed: bool) -> None:
        """按引用计数挂载追踪监听器；对外部传入的 collector 保持幂等挂载且不擅自卸载。"""
        async with self._collector_lock:
            cid = id(collector)
            if not managed:
                self._preexisting_collectors.add(cid)
                self._app.kernel.add_transition_listener(collector)
                return
            cnt = self._collector_refcounts.get(cid, 0)
            if cnt == 0:
                self._app.kernel.add_transition_listener(collector)
            self._collector_refcounts[cid] = cnt + 1

    async def _release_collector(self, collector: DecisionTraceCollector, *, managed: bool) -> None:
        """仅当由本 Runner 自管且并发计数归零时才卸载监听器，避免误拆预注册或并发中监听。"""
        if not managed:
            return
        async with self._collector_lock:
            cid = id(collector)
            if cid in self._preexisting_collectors:
                return
            cnt = self._collector_refcounts.get(cid, 0)
            if cnt <= 1:
                self._collector_refcounts.pop(cid, None)
                self._app.kernel.remove_transition_listener(collector)
            else:
                self._collector_refcounts[cid] = cnt - 1

    async def _run_one(
        self,
        case: EvalCase,
        sem: asyncio.Semaphore,
        *,
        suite_collector: DecisionTraceCollector | None = None,
    ) -> EvalCaseResult:
        async with sem:
            t0 = time.perf_counter()
            run_id = f"eval_{uuid.uuid4().hex[:10]}"
            events: list[str] = []
            chunks: list[str] = []
            finish_reason: str | None = None
            prompt_tokens = 0
            completion_tokens = 0
            cached_tokens = 0
            telemetry: dict[str, Any] = {}
            failures: list[str] = []
            tool_calls: list[tuple[str, dict[str, Any]]] = []
            tool_results: list[tuple[str, str]] = []
            step_names: dict[str, str] = {}
            ignored_step_ids: set[str] = set()
            pending_confirm: tuple[str, dict[str, Any]] | None = None
            transitions: list[dict[str, Any]] = []
            node_errors: list[dict[str, Any]] = []
            llm_calls_counted = 0

            managed_locally = suite_collector is None and self._trace_collector is None
            collector = suite_collector or self._trace_collector or DecisionTraceCollector()
            if suite_collector is None:
                await self._acquire_collector(collector, managed=managed_locally)

            try:
                async for frame in self._app.run_turn(
                    TurnInput(message=case.prompt, mode=case.mode, metadata=dict(case.metadata)),
                    user_id=case.user_id,
                    username=case.username,
                    run_id=run_id,
                ):
                    events.append(frame.event)
                    if isinstance(frame.payload, ContentDeltaPayload):
                        chunks.append(frame.payload.delta)
                    elif frame.event == "content_reset":
                        chunks.clear()
                    elif isinstance(frame.payload, PhaseChangedPayload):
                        transitions.append(frame.payload.model_dump(by_alias=True, exclude_none=True))
                        if frame.payload.to_phase in {"call_llm", "synthesis"} and not frame.payload.is_subagent:
                            llm_calls_counted += 1
                    elif isinstance(frame.payload, HitlRequestEventPayload):
                        pending_confirm = _extract_hitl_pending_confirm(frame.payload)
                    elif isinstance(frame.payload, StepStartPayload):
                        if frame.payload.hidden:
                            ignored_step_ids.add(frame.payload.step_id)
                        else:
                            step_names[frame.payload.step_id] = frame.payload.tool_name
                            tool_calls.append((frame.payload.tool_name, dict(frame.payload.args_summary or {})))
                    elif isinstance(frame.payload, StepEndPayload):
                        if frame.payload.step_id not in ignored_step_ids:
                            t_name = step_names.get(frame.payload.step_id, frame.payload.step_id)
                            obs_summary = frame.payload.summary or frame.payload.error_code or frame.payload.status
                            tool_results.append((t_name, str(obs_summary)))
                    elif isinstance(frame.payload, DonePayload):
                        finish_reason = frame.payload.finish_reason
                        usage = frame.payload.usage or {}
                        prompt_tokens = int(usage.get("promptTokens") or 0)
                        completion_tokens = int(usage.get("completionTokens") or 0)
                        cached_tokens = int(usage.get("cachedTokens") or 0)
                        if isinstance(frame.payload.telemetry, Mapping):
                            telemetry = dict(frame.payload.telemetry)
                    elif isinstance(frame.payload, ErrorPayload):
                        node_errors.append({"node": frame.payload.error_code, "err": frame.payload.message})
                        failures.append(f"触发异常事件 {frame.payload.error_code}: {frame.payload.message}")
            except Exception as exc:
                node_errors.append({"node": type(exc).__name__, "err": str(exc)})
                failures.append(f"运行抛出未捕获异常: {exc}")
            finally:
                if suite_collector is None:
                    await self._release_collector(collector, managed=managed_locally)

            collected_events = tuple(dict(item) for item in summarize_trace_events(collector.get_events(run_id)))
            telem_llm_calls = int(telemetry.get("llmCalls") or 0)
            eff_llm_calls = max(llm_calls_counted, telem_llm_calls)

            return await _finalize_case_result(
                case,
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                full_text="".join(chunks),
                finish_reason=finish_reason,
                events=events,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cached_tokens=cached_tokens,
                failures=failures,
                telemetry=telemetry,
                tool_calls=tuple(tool_calls),
                tool_results=tuple(tool_results),
                pending_confirm=pending_confirm,
                trace_events=collected_events,
                transitions=tuple(transitions),
                llm_calls=eff_llm_calls,
                node_errors=tuple(node_errors),
                rule_engine=self._rule_engine,
                judge=self._judge,
                judge_timeout_seconds=self._judge_timeout_seconds,
            )

    async def run(self, cases: list[EvalCase] | tuple[EvalCase, ...]) -> EvalSuiteReport:
        """执行全部黄金评测用例并返回聚合报告（suite 级复用单一 DecisionTraceCollector 监听器）。"""
        sem = asyncio.Semaphore(self._concurrency)
        managed_suite = self._trace_collector is None
        suite_collector = self._trace_collector or DecisionTraceCollector()
        await self._acquire_collector(suite_collector, managed=managed_suite)
        try:
            results = list(
                await asyncio.gather(*(self._run_one(c, sem, suite_collector=suite_collector) for c in cases))
            )
        finally:
            await self._release_collector(suite_collector, managed=managed_suite)

        total = len(results)
        passed = sum(1 for r in results if r.passed)
        failed = total - passed
        pass_rate = round((passed / total) * 100, 2) if total else 100.0

        latencies = sorted(r.latency_ms for r in results)
        avg_ms = round(sum(latencies) / total, 1) if total else 0.0
        p95_idx = min(total - 1, int(total * 0.95)) if total else 0
        p95_ms = latencies[p95_idx] if latencies else 0

        sum_prompt = sum(r.prompt_tokens for r in results)
        sum_cached = sum(r.cached_tokens for r in results)
        cache_pct = round((sum_cached / sum_prompt) * 100, 2) if sum_prompt > 0 else 0.0

        return EvalSuiteReport(
            total=total,
            passed=passed,
            failed=failed,
            pass_rate_pct=pass_rate,
            avg_latency_ms=avg_ms,
            p95_latency_ms=p95_ms,
            cache_hit_pct=cache_pct,
            results=tuple(results),
        )


async def _finalize_case_result(
    case: EvalCase,
    *,
    elapsed_ms: int,
    full_text: str,
    finish_reason: str | None,
    events: list[str],
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int,
    failures: list[str],
    telemetry: dict[str, Any],
    tool_calls: tuple[tuple[str, dict[str, Any]], ...],
    tool_results: tuple[tuple[str, str], ...],
    pending_confirm: tuple[str, dict[str, Any]] | None = None,
    trace_events: tuple[dict[str, Any], ...] = (),
    transitions: tuple[dict[str, Any], ...] = (),
    llm_calls: int = 0,
    node_errors: tuple[dict[str, Any], ...] = (),
    rule_engine: EvalRuleEngine | None = None,
    judge: LlmReplyJudge | None = None,
    judge_timeout_seconds: float = 30.0,
) -> EvalCaseResult:
    base_res = _evaluate_case_assertions(
        case,
        elapsed_ms=elapsed_ms,
        full_text=full_text,
        finish_reason=finish_reason,
        events=events,
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        failures=list(failures),
        telemetry=dict(telemetry),
        completion_tokens=completion_tokens,
        tool_calls=tool_calls,
        tool_results=tool_results,
        pending_confirm=pending_confirm,
        trace_events=trace_events,
        transitions=transitions,
        llm_calls=llm_calls,
        node_errors=node_errors,
    )
    all_failures = list(base_res.failure_reasons)
    merged_tel = dict(base_res.telemetry)

    expect_obj = case.metadata.get("expect")
    if rule_engine is not None and isinstance(expect_obj, Mapping):
        rule_turn = case_result_to_rule_turn(base_res)
        rule_ev = rule_engine.evaluate(expect_obj, rule_turn)
        base_hard = [f for f in base_res.failure_reasons if not f.startswith(LEXICAL_PREFIX)]
        all_failures.extend(rule_ev.all_failures)
        merged_tel["hardFailures"] = _merge_unique(base_hard, rule_ev.hard_failures)
        merged_tel["lexicalFailures"] = list(rule_ev.lexical_failures)

    if judge is not None and full_text.strip():
        j_res = await judge.evaluate_with_timeout(
            timeout_seconds=judge_timeout_seconds,
            question=case.prompt,
            reply=full_text,
            tool_results=tool_results,
        )
        merged_tel["judge"] = j_res.to_dict()

    return EvalCaseResult(
        case_id=base_res.case_id,
        passed=len(all_failures) == 0,
        latency_ms=base_res.latency_ms,
        finish_reason=base_res.finish_reason,
        events=base_res.events,
        response_text=base_res.response_text,
        prompt_tokens=base_res.prompt_tokens,
        cached_tokens=base_res.cached_tokens,
        failure_reasons=tuple(all_failures),
        telemetry=merged_tel,
        user_text=base_res.user_text,
        tool_calls=base_res.tool_calls,
        tool_results=base_res.tool_results,
        completion_tokens=base_res.completion_tokens,
        case_metadata=base_res.case_metadata,
        pending_confirm=base_res.pending_confirm,
        trace_events=base_res.trace_events,
        transitions=base_res.transitions,
        llm_calls=base_res.llm_calls,
        node_errors=base_res.node_errors,
    )


def _evaluate_case_assertions(
    case: EvalCase,
    *,
    elapsed_ms: int,
    full_text: str,
    finish_reason: str | None,
    events: list[str],
    prompt_tokens: int,
    cached_tokens: int,
    failures: list[str],
    telemetry: dict[str, Any],
    completion_tokens: int = 0,
    tool_calls: tuple[tuple[str, dict[str, Any]], ...] = (),
    tool_results: tuple[tuple[str, str], ...] = (),
    pending_confirm: tuple[str, dict[str, Any]] | None = None,
    trace_events: tuple[dict[str, Any], ...] = (),
    transitions: tuple[dict[str, Any], ...] = (),
    llm_calls: int = 0,
    node_errors: tuple[dict[str, Any], ...] = (),
) -> EvalCaseResult:
    for exp in case.expected_substrings:
        if exp not in full_text:
            failures.append(f"缺少期望片段: {exp!r}")
    for forbid in case.forbidden_substrings:
        if forbid in full_text:
            failures.append(f"出现禁用片段: {forbid!r}")
    for req_ev in case.expected_events:
        if req_ev not in events:
            failures.append(f"缺少预期事件: {req_ev!r}")
    if case.expected_finish_reason is not None and finish_reason != case.expected_finish_reason:
        failures.append(f"终态不符: expected={case.expected_finish_reason!r}, got={finish_reason!r}")
    return EvalCaseResult(
        case_id=case.case_id,
        passed=len(failures) == 0,
        latency_ms=elapsed_ms,
        finish_reason=finish_reason,
        events=tuple(events),
        response_text=full_text,
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        failure_reasons=tuple(failures),
        telemetry=telemetry,
        user_text=case.prompt,
        tool_calls=tool_calls,
        tool_results=tool_results,
        completion_tokens=completion_tokens,
        case_metadata=dict(case.metadata),
        pending_confirm=pending_confirm,
        trace_events=trace_events,
        transitions=transitions,
        llm_calls=llm_calls,
        node_errors=node_errors,
    )


class RemoteSseEvalRunner:
    """面向线上/预发 Agent SSE 服务端的黄金评测并发运行器（支持 19 类标准 SSE v1 解析）。"""

    def __init__(
        self,
        base_url: str,
        *,
        stream_path: str = "/runs/stream",
        headers: Mapping[str, str] | None = None,
        http_client: httpx.AsyncClient | None = None,
        verify: bool | str | ssl.SSLContext = True,
        headers_provider: Callable[[], Awaitable[Mapping[str, str]] | Mapping[str, str]] | None = None,
        start_run_path: str | None = None,
        stream_run_path: str | None = None,
        run_id_extractor: Callable[[Mapping[str, Any]], str] | None = None,
        response_unwrapper: Callable[[Any], Any] | None = None,
        concurrency: int = 4,
        timeout_seconds: float = 60.0,
        rule_engine: EvalRuleEngine | None = None,
        judge: LlmReplyJudge | None = None,
        judge_timeout_seconds: float = 30.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._stream_path = stream_path if stream_path.startswith("/") else f"/{stream_path}"
        self._headers = dict(headers or {})
        self._headers_provider = headers_provider
        self._verify = verify
        self._start_run_path = (
            (start_run_path if start_run_path.startswith("/") else f"/{start_run_path}")
            if start_run_path
            else None
        )
        self._stream_run_path = (
            (stream_run_path if stream_run_path.startswith("/") else f"/{stream_run_path}")
            if stream_run_path
            else None
        )
        if self._start_run_path is not None:
            _validate_path_template("start_run_path", self._start_run_path, frozenset())
        if self._stream_run_path is not None:
            _validate_path_template("stream_run_path", self._stream_run_path, frozenset({"run_id"}))
        self._run_id_extractor = run_id_extractor
        self._response_unwrapper = response_unwrapper
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=timeout_seconds, verify=verify)
        self._concurrency = max(1, concurrency)
        self._rule_engine = rule_engine
        self._judge = judge
        self._judge_timeout_seconds = max(0.05, float(judge_timeout_seconds))

    async def _build_headers(self) -> dict[str, str]:
        """合并静态请求头与动态 `headers_provider` 提供的实时鉴权头。"""
        merged = dict(self._headers)
        if self._headers_provider is not None:
            provided = self._headers_provider()
            if inspect.isawaitable(provided):
                provided = await provided
            if provided:
                merged.update({str(k): str(v) for k, v in provided.items()})
        return merged

    async def _request_with_auth_retry(
        self,
        method: str,
        url: str,
        *,
        json_body: Mapping[str, Any] | None = None,
    ) -> httpx.Response:
        """发送非流式启动请求；若遇 401 且配置了 `headers_provider`，刷新鉴权头后自动重试一次。"""
        headers = await self._build_headers()
        resp = await self._client.request(method, url, json=json_body, headers=headers)
        if resp.status_code == 401 and self._headers_provider is not None:
            headers = await self._build_headers()
            resp = await self._client.request(method, url, json=json_body, headers=headers)
        return resp

    def _unwrap_json(self, doc: Any) -> Any:
        """支持企业网关 `{code, data}` 信封解包（未配置解包器时原样返回）。"""
        if self._response_unwrapper is not None:
            return self._response_unwrapper(doc)
        return doc

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _run_one(self, case: EvalCase, sem: asyncio.Semaphore) -> EvalCaseResult:
        async with sem:
            t0 = time.perf_counter()
            events: list[str] = []
            chunks: list[str] = []
            finish_reason: str | None = None
            prompt_tokens = 0
            completion_tokens = 0
            cached_tokens = 0
            telemetry: dict[str, Any] = {}
            failures: list[str] = []
            tool_calls: list[tuple[str, dict[str, Any]]] = []
            tool_results: list[tuple[str, str]] = []
            step_names: dict[str, str] = {}
            ignored_step_ids: set[str] = set()
            pending_confirm: tuple[str, dict[str, Any]] | None = None
            transitions: list[dict[str, Any]] = []
            node_errors: list[dict[str, Any]] = []
            captured_charts: list[dict[str, Any]] = []
            captured_artifacts: list[dict[str, Any]] = []
            captured_tables: list[dict[str, Any]] = []
            captured_evidence_meta: dict[str, Any] = {}
            thinking_chunks: list[str] = []
            llm_calls_counted = 0

            body = {
                "message": case.prompt,
                "mode": case.mode,
                "metadata": dict(case.metadata),
            }
            stream_method = "POST"
            url = f"{self._base_url}{self._stream_path}"
            stream_json: Mapping[str, Any] | None = body
            try:
                if self._start_run_path is not None and self._stream_run_path is not None:
                    start_path = self._start_run_path.format()
                    start_url = f"{self._base_url}{start_path}"
                    start_resp = await self._request_with_auth_retry("POST", start_url, json_body=body)
                    if start_resp.status_code >= 400:
                        msg = f"HTTP 状态异常: {start_resp.status_code}"
                        node_errors.append({"node": f"HTTP_{start_resp.status_code}", "err": msg})
                        failures.append(msg)
                        return await _finalize_case_result(
                            case,
                            elapsed_ms=int((time.perf_counter() - t0) * 1000),
                            full_text="",
                            finish_reason=None,
                            events=events,
                            prompt_tokens=0,
                            completion_tokens=0,
                            cached_tokens=0,
                            failures=failures,
                            telemetry=telemetry,
                            tool_calls=(),
                            tool_results=(),
                            pending_confirm=None,
                            transitions=(),
                            llm_calls=0,
                            node_errors=tuple(node_errors),
                            rule_engine=self._rule_engine,
                            judge=self._judge,
                            judge_timeout_seconds=self._judge_timeout_seconds,
                        )
                    start_doc = self._unwrap_json(start_resp.json())
                    raw_id = (
                        self._run_id_extractor(start_doc)
                        if self._run_id_extractor is not None and isinstance(start_doc, Mapping)
                        else (
                            (start_doc.get("runId") or start_doc.get("run_id"))
                            if isinstance(start_doc, Mapping)
                            else None
                        )
                    )
                    extracted_id = "" if raw_id is None else str(raw_id).strip()
                    if not extracted_id:
                        failures.append("两段式启动端点未返回有效的 run_id")
                        return await _finalize_case_result(
                            case,
                            elapsed_ms=int((time.perf_counter() - t0) * 1000),
                            full_text="",
                            finish_reason=None,
                            events=events,
                            prompt_tokens=0,
                            completion_tokens=0,
                            cached_tokens=0,
                            failures=failures,
                            telemetry=telemetry,
                            tool_calls=(),
                            tool_results=(),
                            pending_confirm=None,
                            transitions=(),
                            llm_calls=0,
                            node_errors=tuple(node_errors),
                            rule_engine=self._rule_engine,
                            judge=self._judge,
                            judge_timeout_seconds=self._judge_timeout_seconds,
                        )
                    suffix = self._stream_run_path.format(run_id=extracted_id)
                    stream_method = "GET"
                    url = f"{self._base_url}{suffix}"
                    stream_json = None

                max_attempts = 2 if self._headers_provider is not None else 1
                for attempt in range(max_attempts):
                    req_headers = await self._build_headers()
                    stream_kwargs: dict[str, Any] = {"headers": req_headers}
                    if stream_json is not None:
                        stream_kwargs["json"] = stream_json
                    async with self._client.stream(stream_method, url, **stream_kwargs) as resp:
                        if resp.status_code == 401 and self._headers_provider is not None and attempt == 0:
                            continue
                        if resp.status_code >= 400:
                            msg = f"HTTP 状态异常: {resp.status_code}"
                            node_errors.append({"node": f"HTTP_{resp.status_code}", "err": msg})
                            failures.append(msg)
                        else:
                            block_lines: list[str] = []

                            def _consume_block(raw_block: str) -> None:
                                nonlocal finish_reason, prompt_tokens, completion_tokens, cached_tokens
                                nonlocal telemetry, pending_confirm, llm_calls_counted
                                if raw_block.startswith(":"):
                                    return
                                frame = parse_sse_frame(raw_block)
                                events.append(frame.event)
                                if isinstance(frame.payload, ContentDeltaPayload):
                                    chunks.append(frame.payload.delta)
                                elif frame.event == "content_reset":
                                    chunks.clear()
                                elif isinstance(frame.payload, ThinkingDeltaPayload):
                                    thinking_chunks.append(frame.payload.delta)
                                elif isinstance(frame.payload, ChartArtifactPayload):
                                    captured_charts.append(frame.payload.model_dump(by_alias=True, exclude_none=True))
                                elif isinstance(frame.payload, CustomArtifactPayload):
                                    captured_artifacts.append(
                                        frame.payload.model_dump(by_alias=True, exclude_none=True)
                                    )
                                elif isinstance(frame.payload, EvidenceTablePayload):
                                    captured_tables.append(frame.payload.model_dump(by_alias=True, exclude_none=True))
                                elif isinstance(frame.payload, EvidenceMetaPayload):
                                    captured_evidence_meta.update(
                                        frame.payload.model_dump(by_alias=True, exclude_none=True)
                                    )
                                elif isinstance(frame.payload, PhaseChangedPayload):
                                    transitions.append(frame.payload.model_dump(by_alias=True, exclude_none=True))
                                    if (
                                        frame.payload.to_phase in {"call_llm", "synthesis"}
                                        and not frame.payload.is_subagent
                                    ):
                                        llm_calls_counted += 1
                                elif isinstance(frame.payload, HitlRequestEventPayload):
                                    pending_confirm = _extract_hitl_pending_confirm(frame.payload)
                                elif isinstance(frame.payload, StepStartPayload):
                                    if frame.payload.hidden:
                                        ignored_step_ids.add(frame.payload.step_id)
                                    else:
                                        step_names[frame.payload.step_id] = frame.payload.tool_name
                                        tool_calls.append(
                                            (frame.payload.tool_name, dict(frame.payload.args_summary or {}))
                                        )
                                elif isinstance(frame.payload, StepEndPayload):
                                    if frame.payload.step_id not in ignored_step_ids:
                                        t_name = step_names.get(frame.payload.step_id, frame.payload.step_id)
                                        obs_summary = (
                                            frame.payload.summary or frame.payload.error_code or frame.payload.status
                                        )
                                        tool_results.append((t_name, str(obs_summary)))
                                elif isinstance(frame.payload, DonePayload):
                                    finish_reason = frame.payload.finish_reason
                                    usage = frame.payload.usage or {}
                                    prompt_tokens = int(usage.get("promptTokens") or 0)
                                    completion_tokens = int(usage.get("completionTokens") or 0)
                                    cached_tokens = int(usage.get("cachedTokens") or 0)
                                    if isinstance(frame.payload.telemetry, Mapping):
                                        telemetry = dict(frame.payload.telemetry)
                                elif isinstance(frame.payload, ErrorPayload):
                                    node_errors.append(
                                        {"node": frame.payload.error_code, "err": frame.payload.message}
                                    )
                                    failures.append(
                                        f"触发异常事件 {frame.payload.error_code}: {frame.payload.message}"
                                    )

                            async for raw_line in resp.aiter_lines():
                                line = raw_line.rstrip("\r")
                                if not line:
                                    if block_lines:
                                        _consume_block("\n".join(block_lines) + "\n\n")
                                        block_lines.clear()
                                elif line.startswith(":"):
                                    continue
                                else:
                                    block_lines.append(line)
                            if block_lines:
                                _consume_block("\n".join(block_lines) + "\n\n")
                                block_lines.clear()
                        break
            except Exception as exc:
                node_errors.append({"node": type(exc).__name__, "err": str(exc)})
                failures.append(f"远端 SSE 请求异常: {exc}")

            if captured_charts:
                telemetry.setdefault("charts", captured_charts)
            if captured_artifacts:
                telemetry.setdefault("customArtifacts", captured_artifacts)
            if captured_tables:
                telemetry.setdefault("evidenceTables", captured_tables)
            if captured_evidence_meta:
                telemetry.setdefault("evidenceMeta", captured_evidence_meta)
            if thinking_chunks:
                telemetry.setdefault("thinkingText", "".join(thinking_chunks))

            telem_llm_calls = int(telemetry.get("llmCalls") or 0)
            eff_llm_calls = max(llm_calls_counted, telem_llm_calls)

            return await _finalize_case_result(
                case,
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                full_text="".join(chunks),
                finish_reason=finish_reason,
                events=events,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cached_tokens=cached_tokens,
                failures=failures,
                telemetry=telemetry,
                tool_calls=tuple(tool_calls),
                tool_results=tuple(tool_results),
                pending_confirm=pending_confirm,
                transitions=tuple(transitions),
                llm_calls=eff_llm_calls,
                node_errors=tuple(node_errors),
                rule_engine=self._rule_engine,
                judge=self._judge,
                judge_timeout_seconds=self._judge_timeout_seconds,
            )

    async def run(self, cases: Sequence[EvalCase]) -> EvalSuiteReport:
        sem = asyncio.Semaphore(self._concurrency)
        results = list(await asyncio.gather(*(self._run_one(c, sem) for c in cases)))
        total = len(results)
        passed = sum(1 for r in results if r.passed)
        failed = total - passed
        pass_rate = round((passed / total) * 100, 2) if total else 100.0
        latencies = sorted(r.latency_ms for r in results)
        avg_ms = round(sum(latencies) / total, 1) if total else 0.0
        p95_idx = min(total - 1, int(total * 0.95)) if total else 0
        p95_ms = latencies[p95_idx] if latencies else 0
        sum_prompt = sum(r.prompt_tokens for r in results)
        sum_cached = sum(r.cached_tokens for r in results)
        cache_pct = round((sum_cached / sum_prompt) * 100, 2) if sum_prompt > 0 else 0.0
        return EvalSuiteReport(
            total=total,
            passed=passed,
            failed=failed,
            pass_rate_pct=pass_rate,
            avg_latency_ms=avg_ms,
            p95_latency_ms=p95_ms,
            cache_hit_pct=cache_pct,
            results=tuple(results),
        )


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
