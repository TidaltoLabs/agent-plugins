"""通用黄金评测集批量运行器（进程内 `AgentRuntimeApp` 与远端 SSE 并发执行器）。"""

from __future__ import annotations

import asyncio
import ssl
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import httpx
from tidaltolabs.agent_core import AgentRuntimeApp, TurnInput
from tidaltolabs.agent_protocol import (
    ContentDeltaPayload,
    DonePayload,
    ErrorPayload,
    HitlRequestEventPayload,
    PhaseChangedPayload,
    StepEndPayload,
    StepStartPayload,
)

from tidaltolabs.agent_eval._http_sse import (
    HttpSseSession,
    RichTelemetryBuffer,
    normalize_url_path,
    validate_path_template,
)
from tidaltolabs.agent_eval.judge import LlmReplyJudge
from tidaltolabs.agent_eval.metrics import percentile_value
from tidaltolabs.agent_eval.models import (
    DecisionTelemetryProbe,
    EvalCase,
    EvalCaseResult,
    EvalSuiteReport,
    TelemetrySummary,
    _extract_hitl_pending_confirm,
    _merge_unique,
    case_result_to_rule_turn,
    suite_report_to_baseline,
)
from tidaltolabs.agent_eval.rules import LEXICAL_PREFIX, EvalRuleEngine
from tidaltolabs.agent_eval.trace import DecisionTraceCollector, summarize_trace_events

# 保持对历史内部引用路径的兼容别名
_validate_path_template = validate_path_template


def _build_suite_report(results: list[EvalCaseResult]) -> EvalSuiteReport:
    """汇总逐条用例结果；P95 统一采用标准 nearest-rank 算法（`percentile_value(latencies, 95)`）。"""
    total = len(results)
    passed = sum(1 for r in results if r.passed)
    failed = total - passed
    pass_rate = round((passed / total) * 100, 2) if total else 100.0

    latencies = [r.latency_ms for r in results]
    avg_ms = round(sum(latencies) / total, 1) if total else 0.0
    p95_ms = int(round(percentile_value(latencies, 95))) if total else 0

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
    """合并基础断言、规则引擎硬/软失败拆分与可选 LLM 评审结果。"""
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
    """校验用例声明的期望/禁用子串、预期事件与终态原因。"""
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
        """执行全部黄金评测用例并返回聚合报告（P95 按 nearest-rank 规范计算，复用单一监听器）。"""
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
        return _build_suite_report(results)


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
        self._stream_path = normalize_url_path(stream_path)
        self._verify = verify
        self._start_run_path = normalize_url_path(start_run_path) if start_run_path else None
        self._stream_run_path = normalize_url_path(stream_run_path) if stream_run_path else None
        if self._start_run_path is not None:
            validate_path_template("start_run_path", self._start_run_path, frozenset())
        if self._stream_run_path is not None:
            validate_path_template("stream_run_path", self._stream_run_path, frozenset({"run_id"}))
        self._run_id_extractor = run_id_extractor
        self._session = HttpSseSession(
            base_url,
            headers=headers,
            headers_provider=headers_provider,
            http_client=http_client,
            verify=verify,
            timeout_seconds=timeout_seconds,
            response_unwrapper=response_unwrapper,
        )
        self._concurrency = max(1, concurrency)
        self._rule_engine = rule_engine
        self._judge = judge
        self._judge_timeout_seconds = max(0.05, float(judge_timeout_seconds))

    async def aclose(self) -> None:
        """释放内部自建的 HTTP 连接池。"""
        await self._session.aclose()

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
            rich_buf = RichTelemetryBuffer()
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
                    resolved_url, err_status, err_msg = await self._session.start_two_stage_run(
                        self._start_run_path,
                        self._stream_run_path,
                        json_body=body,
                        run_id_extractor=self._run_id_extractor,
                    )
                    if err_msg is not None or resolved_url is None:
                        if err_status is not None:
                            node_errors.append({"node": f"HTTP_{err_status}", "err": err_msg or ""})
                        failures.append(err_msg or "两段式启动失败")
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
                    stream_method = "GET"
                    url = resolved_url
                    stream_json = None

                def _on_frame(frame: Any) -> None:
                    nonlocal finish_reason, prompt_tokens, completion_tokens, cached_tokens
                    nonlocal telemetry, pending_confirm, llm_calls_counted
                    events.append(frame.event)
                    p = frame.payload
                    if isinstance(p, ContentDeltaPayload):
                        chunks.append(p.delta)
                    elif frame.event == "content_reset":
                        chunks.clear()
                    elif rich_buf.observe(p):
                        return
                    elif isinstance(p, PhaseChangedPayload):
                        transitions.append(p.model_dump(by_alias=True, exclude_none=True))
                        if p.to_phase in {"call_llm", "synthesis"} and not p.is_subagent:
                            llm_calls_counted += 1
                    elif isinstance(p, HitlRequestEventPayload):
                        pending_confirm = _extract_hitl_pending_confirm(p)
                    elif isinstance(p, StepStartPayload):
                        if p.hidden:
                            ignored_step_ids.add(p.step_id)
                        else:
                            step_names[p.step_id] = p.tool_name
                            tool_calls.append((p.tool_name, dict(p.args_summary or {})))
                    elif isinstance(p, StepEndPayload):
                        if p.step_id not in ignored_step_ids:
                            t_name = step_names.get(p.step_id, p.step_id)
                            obs_summary = p.summary or p.error_code or p.status
                            tool_results.append((t_name, str(obs_summary)))
                    elif isinstance(p, DonePayload):
                        finish_reason = p.finish_reason
                        usage = p.usage or {}
                        prompt_tokens = int(usage.get("promptTokens") or 0)
                        completion_tokens = int(usage.get("completionTokens") or 0)
                        cached_tokens = int(usage.get("cachedTokens") or 0)
                        if isinstance(p.telemetry, Mapping):
                            telemetry = dict(p.telemetry)
                    elif isinstance(p, ErrorPayload):
                        node_errors.append({"node": p.error_code, "err": p.message})
                        failures.append(f"触发异常事件 {p.error_code}: {p.message}")

                status_code = await self._session.stream_sse(
                    stream_method,
                    url,
                    json_body=stream_json,
                    on_frame=_on_frame,
                )
                if status_code >= 400:
                    msg = f"HTTP 状态异常: {status_code}"
                    node_errors.append({"node": f"HTTP_{status_code}", "err": msg})
                    failures.append(msg)
            except Exception as exc:
                node_errors.append({"node": type(exc).__name__, "err": str(exc)})
                failures.append(f"远端 SSE 请求异常: {exc}")

            rich_buf.apply_defaults(telemetry)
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
        """并发执行远端黄金评测用例并返回聚合报告（P95 按 nearest-rank 规范计算）。"""
        sem = asyncio.Semaphore(self._concurrency)
        results = list(await asyncio.gather(*(self._run_one(c, sem) for c in cases)))
        return _build_suite_report(results)


__all__ = [
    "DecisionTelemetryProbe",
    "EvalCase",
    "EvalCaseResult",
    "EvalSuiteReport",
    "GoldenEvalRunner",
    "RemoteSseEvalRunner",
    "TelemetrySummary",
    "case_result_to_rule_turn",
    "suite_report_to_baseline",
]
