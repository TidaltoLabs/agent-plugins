"""轻量分支决策追踪收集器（实现 `agent_core.TransitionListener` 并支持相邻重复事件折叠）。"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from tidaltolabs.agent_core import TurnState
from tidaltolabs.agent_protocol import TransitionRecord


@dataclass
class TraceEvent:
    """单条运行时决策追踪记录（支持相邻同签名折叠计数）。"""

    event: str
    fields: dict[str, Any] = field(default_factory=dict)
    count: int = 1
    timestamp_ms: int = 0


class DecisionTraceCollector:
    """实现 `TransitionListener` 的轮内有界追踪缓冲器，支持直接打点分支决策并折叠连续重复事件。"""

    def __init__(
        self,
        *,
        max_runs: int = 256,
        max_events_per_run: int = 200,
    ) -> None:
        self._max_runs = max(1, int(max_runs))
        self._max_events = max(1, int(max_events_per_run))
        self._runs: OrderedDict[str, list[TraceEvent]] = OrderedDict()

    def _ensure_run_list(self, run_id: str) -> list[TraceEvent]:
        buf = self._runs.get(run_id)
        if buf is None:
            buf = []
            self._runs[run_id] = buf
            while len(self._runs) > self._max_runs:
                self._runs.popitem(last=False)
        else:
            self._runs.move_to_end(run_id)
        return buf

    def emit(self, run_id: str, event: str, **fields: Any) -> TraceEvent:
        """记录一条任意追踪事件；若与上一条 `(event, fields)` 完全一致则原地递增计数。"""
        buf = self._ensure_run_list(run_id)
        clean_fields = dict(fields)
        now_ms = int(time.time() * 1000)
        if buf and buf[-1].event == event and buf[-1].fields == clean_fields:
            buf[-1].count += 1
            buf[-1].timestamp_ms = now_ms
            return buf[-1]

        entry = TraceEvent(event=event, fields=clean_fields, count=1, timestamp_ms=now_ms)
        buf.append(entry)
        if len(buf) > self._max_events:
            del buf[: len(buf) - self._max_events]
        return entry

    def branch(self, run_id: str, at: str, took: str, **fields: Any) -> TraceEvent:
        """记录结构化分支选择（如 `branch(run_id, "工具范围扩展", "project")`），可与覆盖率门禁打通。"""
        return self.emit(run_id, "branch", at=at, took=took, **fields)

    async def on_transition(self, record: TransitionRecord, state: TurnState) -> None:
        """实现 `agent_core.TransitionListener` 契约：自动采集内核阶段跃迁。"""
        self.emit(
            state.ctx.run_id,
            "phase_transition",
            from_phase=record.from_phase,
            to_phase=record.to_phase,
            reason=record.reason,
            step=record.step,
            is_subagent=state.spec.is_subagent,
        )

    def get_events(self, run_id: str) -> list[TraceEvent]:
        """返回指定 `run_id` 当前采集到的追踪事件副本。"""
        buf = self._runs.get(run_id)
        if not buf:
            return []
        return [
            TraceEvent(event=e.event, fields=dict(e.fields), count=e.count, timestamp_ms=e.timestamp_ms)
            for e in buf
        ]

    def get_branch_hits(self, run_id: str) -> dict[str, set[str]]:
        """聚合指定 `run_id` 命中过的 `{branch_point: {outcomes}}`，便于对接评测覆盖核验。"""
        hits: dict[str, set[str]] = {}
        for ev in self._runs.get(run_id, ()):
            if ev.event == "branch":
                at = str(ev.fields.get("at") or "")
                took = str(ev.fields.get("took") or "")
                if at and took:
                    hits.setdefault(at, set()).add(took)
        return hits

    def clear(self, run_id: str | None = None) -> None:
        """清理指定 `run_id` 或全部运行缓存。"""
        if run_id is None:
            self._runs.clear()
        else:
            self._runs.pop(run_id, None)


def summarize_trace_events(events: list[TraceEvent] | tuple[TraceEvent, ...]) -> list[Mapping[str, Any]]:
    """序列化追踪事件列表为字典序列（适合写入评测报告或审计附表）。"""
    return [
        {"event": e.event, "fields": dict(e.fields), "count": e.count, "timestampMs": e.timestamp_ms}
        for e in events
    ]
