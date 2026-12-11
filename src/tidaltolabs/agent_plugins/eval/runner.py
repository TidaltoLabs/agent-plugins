"""通用黄金评测集批量运行器，支持指标/缓存命中统计与失败用例完整证据复盘输出。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx
from tidaltolabs.agent_core import AgentRuntimeApp, TurnInput
from tidaltolabs.agent_protocol import (
    ContentDeltaPayload,
    DonePayload,
    ErrorPayload,
    parse_sse_frame,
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
                    "cachedTokens": r.cached_tokens,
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


class GoldenEvalRunner:
    """并发驱动 AgentRuntimeApp.run_turn 执行黄金评测集并生成诊断报告。"""

    def __init__(self, app: AgentRuntimeApp, *, concurrency: int = 4) -> None:
        self._app = app
        self._concurrency = max(1, concurrency)

    async def _run_one(self, case: EvalCase, sem: asyncio.Semaphore) -> EvalCaseResult:
        async with sem:
            t0 = time.perf_counter()
            events: list[str] = []
            chunks: list[str] = []
            finish_reason: str | None = None
            prompt_tokens = 0
            cached_tokens = 0
            failures: list[str] = []

            try:
                async for frame in self._app.run_turn(
                    TurnInput(message=case.prompt, mode=case.mode, metadata=dict(case.metadata)),
                    user_id=case.user_id,
                    username=case.username,
                ):
                    events.append(frame.event)
                    if isinstance(frame.payload, ContentDeltaPayload):
                        chunks.append(frame.payload.delta)
                    elif isinstance(frame.payload, DonePayload):
                        finish_reason = frame.payload.finish_reason
                        usage = frame.payload.usage or {}
                        prompt_tokens = int(usage.get("promptTokens") or usage.get("prompt_tokens") or 0)
                        cached_tokens = int(usage.get("cachedTokens") or usage.get("cached_tokens") or 0)
                    elif isinstance(frame.payload, ErrorPayload):
                        failures.append(f"触发异常事件 {frame.payload.error_code}: {frame.payload.message}")
            except Exception as exc:
                failures.append(f"运行抛出未捕获异常: {exc}")

            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            full_text = "".join(chunks)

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
            )

    async def run(self, cases: list[EvalCase] | tuple[EvalCase, ...]) -> EvalSuiteReport:
        """执行全部黄金评测用例并返回聚合报告。"""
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
    )


class RemoteSseEvalRunner:
    """面向线上/预发 Agent SSE 服务端的黄金评测并发运行器（支持 17 类标准 SSE v1 解析）。"""

    def __init__(
        self,
        base_url: str,
        *,
        stream_path: str = "/chat/stream",
        headers: Mapping[str, str] | None = None,
        http_client: httpx.AsyncClient | None = None,
        concurrency: int = 4,
        timeout_seconds: float = 60.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._stream_path = stream_path if stream_path.startswith("/") else f"/{stream_path}"
        self._headers = dict(headers or {})
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=timeout_seconds)
        self._concurrency = max(1, concurrency)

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
            cached_tokens = 0
            telemetry: dict[str, Any] = {}
            failures: list[str] = []

            body = {
                "message": case.prompt,
                "mode": case.mode,
                "metadata": dict(case.metadata),
            }
            url = f"{self._base_url}{self._stream_path}"
            try:
                async with self._client.stream("POST", url, json=body, headers=self._headers) as resp:
                    if resp.status_code >= 400:
                        failures.append(f"HTTP 状态异常: {resp.status_code}")
                    else:
                        block_lines: list[str] = []
                        async for raw_line in resp.aiter_lines():
                            line = raw_line.rstrip("\r")
                            if not line:
                                if block_lines:
                                    raw_block = "\n".join(block_lines) + "\n\n"
                                    block_lines.clear()
                                    if raw_block.startswith(":"):
                                        continue
                                    frame = parse_sse_frame(raw_block)
                                    events.append(frame.event)
                                    if isinstance(frame.payload, ContentDeltaPayload):
                                        chunks.append(frame.payload.delta)
                                    elif frame.event == "content_reset":
                                        chunks.clear()
                                    elif isinstance(frame.payload, DonePayload):
                                        finish_reason = frame.payload.finish_reason
                                        usage = frame.payload.usage or {}
                                        prompt_tokens = int(
                                            usage.get("promptTokens") or usage.get("prompt_tokens") or 0
                                        )
                                        cached_tokens = int(
                                            usage.get("cachedTokens") or usage.get("cached_tokens") or 0
                                        )
                                        if isinstance(frame.payload.telemetry, Mapping):
                                            telemetry = dict(frame.payload.telemetry)
                                    elif isinstance(frame.payload, ErrorPayload):
                                        failures.append(
                                            f"触发异常事件 {frame.payload.error_code}: {frame.payload.message}"
                                        )
                            elif line.startswith(":"):
                                continue
                            else:
                                block_lines.append(line)
            except Exception as exc:
                failures.append(f"远端 SSE 请求异常: {exc}")

            return _evaluate_case_assertions(
                case,
                elapsed_ms=int((time.perf_counter() - t0) * 1000),
                full_text="".join(chunks),
                finish_reason=finish_reason,
                events=events,
                prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens,
                failures=failures,
                telemetry=telemetry,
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
            if tel.get("system1_ready") or tel.get("system1Ready"):
                ready_cnt += 1
            src = str(tel.get("guard_source") or tel.get("guardSource") or "unknown")
            guard_counts[src] = guard_counts.get(src, 0) + 1
            lat = tel.get("guard_latency_ms") if "guard_latency_ms" in tel else tel.get("guardLatencyMs")
            if isinstance(lat, (int, float)):
                latencies.append(float(lat))

        return TelemetrySummary(
            total_cases=total,
            system1_ready_pct=round((ready_cnt / total) * 100, 2) if total else 0.0,
            guard_source_counts=guard_counts,
            avg_guard_latency_ms=round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
            breaker_tripped_count=breaker_cnt,
            cache_hit_pct=round((sum_cached / sum_prompt) * 100, 2) if sum_prompt > 0 else 0.0,
        )
