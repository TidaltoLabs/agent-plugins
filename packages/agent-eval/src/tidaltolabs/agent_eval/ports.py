"""单轮评测传输与回复评审器窄端口协议、远端 SSE 适配器及内存参考桩。"""

from __future__ import annotations

import inspect
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from tidaltolabs.agent_protocol import (
    ContentDeltaPayload,
    DonePayload,
    ErrorPayload,
    HitlRequestEventPayload,
    PhaseChangedPayload,
    StepEndPayload,
    StepStartPayload,
)

from tidaltolabs.agent_eval._http_sse import RichTelemetryBuffer
from tidaltolabs.agent_eval.judge import (
    DEFAULT_JUDGE_SYSTEM_PROMPT,
    JUDGE_PROMPT_VERSION,
    JudgeResult,
    ReplyJudgeProtocol,
    judge_prompt_sha,
)
from tidaltolabs.agent_eval.models import EvalCase, _extract_hitl_pending_confirm


@dataclass(frozen=True)
class SingleTurnEvalOutcome:
    """单轮评测传输层返回的标准化采集结果（隔离具体 HTTP/SSE 细节）。"""

    elapsed_ms: int = 0
    full_text: str = ""
    finish_reason: str | None = None
    events: tuple[str, ...] = ()
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    failures: tuple[str, ...] = ()
    telemetry: Mapping[str, Any] = field(default_factory=dict)
    tool_calls: tuple[tuple[str, dict[str, Any]], ...] = ()
    tool_results: tuple[tuple[str, str], ...] = ()
    pending_confirm: tuple[str, dict[str, Any]] | None = None
    trace_events: tuple[dict[str, Any], ...] = ()
    transitions: tuple[dict[str, Any], ...] = ()
    llm_calls: int = 0
    node_errors: tuple[dict[str, Any], ...] = ()


@runtime_checkable
class SingleTurnEvalTransport(Protocol):
    """单轮黄金评测传输窄端口（便于替换远端 SSE 与内存桩）。"""

    async def run_case(self, case: EvalCase) -> SingleTurnEvalOutcome: ...

    async def aclose(self) -> None: ...


class RemoteSseSingleTurnTransport:
    """封装 `RemoteHttpSseEvalTransport` 执行单轮 SSE 采集（消除 Runner 对私有属性的穿透）。"""

    def __init__(self, transport: Any) -> None:
        self._transport = transport

    def _attr(self, public: str, legacy_private: str) -> Any:
        """优先读取 `RemoteHttpSseEvalTransport` 公开窄属性，兼容旧版鸭子类型桩。"""
        if hasattr(self._transport, public):
            return getattr(self._transport, public)
        return getattr(self._transport, legacy_private, None)

    @property
    def stream_path(self) -> str | None:
        """返回底层远端 SSE 传输配置的流式端点路径（兼容旧调用方只读探测）。"""
        val = self._attr("stream_path", "_stream_path")
        return str(val) if isinstance(val, str) else None

    async def run_case(self, case: EvalCase) -> SingleTurnEvalOutcome:
        """向远端 SSE 服务发起单轮评测请求并采集事件帧与遥测。"""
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

        base_url: str = self._attr("base_url", "_base_url")
        stream_path: str = self._attr("stream_path", "_stream_path")
        start_run_path: str | None = self._attr("start_run_path", "_start_run_path")
        stream_run_path: str | None = self._attr("stream_run_path", "_stream_run_path")
        run_id_extractor = self._attr("run_id_extractor", "_run_id_extractor")
        session = self._attr("session", "_session")

        body = {
            "message": case.prompt,
            "mode": case.mode,
            "metadata": dict(case.metadata),
        }
        stream_method = "POST"
        url = f"{base_url}{stream_path}"
        stream_json: Mapping[str, Any] | None = body
        try:
            if start_run_path is not None and stream_run_path is not None:
                resolved_url, err_status, err_msg = await session.start_two_stage_run(
                    start_run_path,
                    stream_run_path,
                    json_body=body,
                    run_id_extractor=run_id_extractor,
                )
                if err_msg is not None or resolved_url is None:
                    if err_status is not None:
                        node_errors.append({"node": f"HTTP_{err_status}", "err": err_msg or ""})
                    failures.append(err_msg or "两段式启动失败")
                    return SingleTurnEvalOutcome(
                        elapsed_ms=int((time.perf_counter() - t0) * 1000),
                        failures=tuple(failures),
                        events=tuple(events),
                        telemetry=telemetry,
                        node_errors=tuple(node_errors),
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

            status_code = await session.stream_sse(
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

        return SingleTurnEvalOutcome(
            elapsed_ms=int((time.perf_counter() - t0) * 1000),
            full_text="".join(chunks),
            finish_reason=finish_reason,
            events=tuple(events),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
            failures=tuple(failures),
            telemetry=telemetry,
            tool_calls=tuple(tool_calls),
            tool_results=tuple(tool_results),
            pending_confirm=pending_confirm,
            transitions=tuple(transitions),
            llm_calls=eff_llm_calls,
            node_errors=tuple(node_errors),
        )

    async def aclose(self) -> None:
        """委托关闭底层远端 HTTP/SSE 传输连接池。"""
        await self._transport.aclose()


@dataclass
class InMemorySingleTurnEvalTransport:
    """内存级 `SingleTurnEvalTransport` 参考桩（支持按用例映射、默认结果与动态回调）。"""

    outcomes: Mapping[str, SingleTurnEvalOutcome] = field(default_factory=dict)
    default_outcome: SingleTurnEvalOutcome | None = None
    handler: Callable[[EvalCase], SingleTurnEvalOutcome | Awaitable[SingleTurnEvalOutcome]] | None = None
    seen_cases: list[EvalCase] = field(default_factory=list)
    closed: bool = False

    async def run_case(self, case: EvalCase) -> SingleTurnEvalOutcome:
        """记录用例并返回预设或回调生成的单轮评测采集结果。"""
        self.seen_cases.append(case)
        if self.handler is not None:
            res = self.handler(case)
            if inspect.isawaitable(res):
                return await res
            return res
        if case.case_id in self.outcomes:
            return self.outcomes[case.case_id]
        if self.default_outcome is not None:
            return self.default_outcome
        return SingleTurnEvalOutcome(finish_reason="stop", events=("done",))

    async def aclose(self) -> None:
        """标记内存传输桩已关闭。"""
        self.closed = True


@dataclass
class StubReplyJudge:
    """内存级 `ReplyJudgeProtocol` 参考桩（严格遵循 `None != 0` 未评语义）。"""

    model: str = "stub-judge"
    prompt_version: str = JUDGE_PROMPT_VERSION
    prompt_sha: str = field(
        default_factory=lambda: judge_prompt_sha(JUDGE_PROMPT_VERSION, DEFAULT_JUDGE_SYSTEM_PROMPT)
    )
    scores: dict[str, int] | None = field(
        default_factory=lambda: {"relevance": 5, "groundedness": 5, "clarity": 5}
    )
    reason: str = "内存桩评审通过"
    error: str | None = None
    graded: bool = True
    handler: Callable[..., JudgeResult | Awaitable[JudgeResult]] | None = None
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def evaluate_with_timeout(
        self,
        *,
        timeout_seconds: float,
        question: str,
        reply: str,
        tool_results: Sequence[tuple[str, str]] = (),
        eval_model: str | None = None,
    ) -> JudgeResult:
        """记录调用并返回预设或回调生成的 `JudgeResult`（未评/异常强制 `scores=None, graded=False`）。"""
        self.calls.append(
            {
                "timeout_seconds": timeout_seconds,
                "question": question,
                "reply": reply,
                "tool_results": tuple(tool_results),
                "eval_model": eval_model,
            }
        )
        if self.handler is not None:
            res = self.handler(
                timeout_seconds=timeout_seconds,
                question=question,
                reply=reply,
                tool_results=tool_results,
                eval_model=eval_model,
            )
            if inspect.isawaitable(res):
                return await res
            return res
        self_judged = bool(eval_model) and (self.model == eval_model)
        if not self.graded or self.error is not None or not self.scores:
            return JudgeResult(
                model=self.model,
                prompt_version=self.prompt_version,
                prompt_sha=self.prompt_sha,
                self_judged=self_judged,
                scores=None,
                reason=self.reason,
                error=self.error,
                graded=False,
            )
        return JudgeResult(
            model=self.model,
            prompt_version=self.prompt_version,
            prompt_sha=self.prompt_sha,
            self_judged=self_judged,
            scores=dict(self.scores),
            reason=self.reason,
            error=None,
            graded=True,
        )


__all__ = [
    "InMemorySingleTurnEvalTransport",
    "RemoteSseSingleTurnTransport",
    "ReplyJudgeProtocol",
    "SingleTurnEvalOutcome",
    "SingleTurnEvalTransport",
    "StubReplyJudge",
]
