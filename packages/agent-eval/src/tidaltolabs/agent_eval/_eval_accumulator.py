"""多轮异步评测 SSE 事件帧归约状态机（供进程内与远端 HTTP/SSE 传输共享）。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from tidaltolabs.agent_protocol import (
    AsyncTaskCreatedPayload,
    AsyncTaskUpdatedPayload,
    ContentDeltaPayload,
    DonePayload,
    ErrorPayload,
    HitlRequestEventPayload,
    PhaseChangedPayload,
    StepEndPayload,
    StepStartPayload,
)

_TERMINAL_TASK_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "failed", "cancelled", "interrupted", "expired"}
)


@dataclass
class EvalRunAccumulator:
    """跨多轮对话与多段 HITL 审批累计的 SSE 评测观测状态。"""

    events: list[str] = field(default_factory=list)
    chunks: list[str] = field(default_factory=list)
    tool_calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    tool_results: list[tuple[str, str]] = field(default_factory=list)
    transitions: list[dict[str, Any]] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    telemetry: dict[str, Any] = field(default_factory=dict)
    finish_reason: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    llm_calls_counted: int = 0
    task_uid: str | None = None
    task_type: str | None = None
    task_status: str | None = None

    def observe_frame(
        self,
        frame: Any,
        *,
        step_names: dict[str, str],
        ignored_steps: set[str],
        rich_buf: Any | None = None,
        track_terminal_task_status: bool = False,
    ) -> tuple[str | None, AsyncTaskCreatedPayload | None]:
        """消费单个 SSE 帧并返回 `(可选命中 HITL request_id, 可选新建异步任务载荷)`。"""
        self.events.append(frame.event)
        p = frame.payload
        pending_id: str | None = None
        created_task: AsyncTaskCreatedPayload | None = None

        if isinstance(p, ContentDeltaPayload):
            self.chunks.append(p.delta)
        elif frame.event == "content_reset":
            self.chunks.clear()
        elif rich_buf is not None and rich_buf.observe(p):
            return None, None
        elif isinstance(p, PhaseChangedPayload):
            self.transitions.append(p.model_dump(by_alias=True, exclude_none=True))
            if p.to_phase in {"call_llm", "synthesis"} and not p.is_subagent:
                self.llm_calls_counted += 1
        elif isinstance(p, HitlRequestEventPayload):
            pending_id = p.request_id
        elif isinstance(p, StepStartPayload):
            if p.hidden:
                ignored_steps.add(p.step_id)
            else:
                step_names[p.step_id] = p.tool_name
                self.tool_calls.append((p.tool_name, dict(p.args_summary or {})))
        elif isinstance(p, StepEndPayload):
            if p.step_id not in ignored_steps:
                tname = step_names.get(p.step_id, p.step_id)
                obs = str(p.summary or p.error_code or ("ok" if p.ok else "err"))
                self.tool_results.append((tname, obs))
        elif isinstance(p, AsyncTaskCreatedPayload):
            self.task_uid = p.task_uid
            self.task_type = p.task_type
            created_task = p
        elif track_terminal_task_status and isinstance(p, AsyncTaskUpdatedPayload):
            if p.task_uid == self.task_uid and p.status in _TERMINAL_TASK_STATUSES:
                self.task_status = p.status
        elif isinstance(p, ErrorPayload):
            self.failures.append(f"[{p.error_code}] {p.message}")
        elif isinstance(p, DonePayload):
            self.finish_reason = p.finish_reason
            self.telemetry = dict(p.telemetry or {})
            usage = p.usage if isinstance(p.usage, Mapping) else {}
            self.prompt_tokens += int(usage.get("promptTokens") or 0)
            self.completion_tokens += int(usage.get("completionTokens") or 0)
            self.cached_tokens += int(usage.get("cachedTokens") or 0)

        return pending_id, created_task

    def response_text(self) -> str:
        """拼接当前累计正文输出。"""
        return "".join(self.chunks)

    def effective_llm_calls(self) -> int:
        """返回实测与遥测上报模型调用数的较大值。"""
        return max(self.llm_calls_counted, int(self.telemetry.get("llmCalls") or 0))


__all__ = ["EvalRunAccumulator", "_TERMINAL_TASK_STATUSES"]
