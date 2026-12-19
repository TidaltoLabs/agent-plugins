"""轻量分支决策追踪收集器（实现 `agent_core.TransitionListener` 并支持相邻重复事件折叠）。"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from tidaltolabs.agent_core import TurnState
from tidaltolabs.agent_protocol import TERMINAL_TURN_PHASES, TransitionRecord

from tidaltolabs.agent_eval.rules import EvalTraceView

logger = logging.getLogger(__name__)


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
        # 已进入终态或显式标记完成的 run 集合，容量超限时优先淘汰它们以避免误杀并发在途 run
        self._completed_runs: set[str] = set()

    def mark_completed(self, run_id: str) -> None:
        """显式将指定 `run_id` 标记为已完成，使其在缓冲超限时可被优先淘汰。"""
        if run_id in self._runs:
            self._completed_runs.add(run_id)

    def _evict_if_needed(self, protect_run_id: str) -> None:
        """当缓冲 run 数超过上限时，优先淘汰最旧已完成 run；若全为在途活跃 run 再兜底淘汰最旧非当前 run。"""
        while len(self._runs) > self._max_runs:
            evict_id = next(
                (rid for rid in self._runs if rid != protect_run_id and rid in self._completed_runs),
                None,
            )
            if evict_id is None:
                evict_id = next((rid for rid in self._runs if rid != protect_run_id), None)
                if evict_id is not None:
                    logger.warning(
                        "[agent-eval] 追踪缓冲已满且全为在途 run（max_runs=%d），被迫淘汰最旧在途 run_id=%s",
                        self._max_runs,
                        evict_id,
                    )
            if evict_id is None:
                break
            self._runs.pop(evict_id, None)
            self._completed_runs.discard(evict_id)

    def _ensure_run_list(self, run_id: str) -> list[TraceEvent]:
        buf = self._runs.get(run_id)
        if buf is None:
            buf = []
            self._runs[run_id] = buf
            self._evict_if_needed(run_id)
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
        """实现 `agent_core.TransitionListener` 契约：自动采集内核阶段跃迁及子代理标识。"""
        subagent_id = state.ctx.subagent_id or None
        run_id = state.ctx.run_id
        self.emit(
            run_id,
            "phase_transition",
            fromPhase=record.from_phase,
            toPhase=record.to_phase,
            reason=record.reason,
            step=record.step,
            isSubagent=state.spec.profile.is_subagent,
            subagentId=subagent_id,
        )
        if record.to_phase in TERMINAL_TURN_PHASES:
            self.mark_completed(run_id)

    def get_events(
        self,
        run_id: str,
        *,
        subagent_id: str | None = None,
        main_only: bool = False,
    ) -> list[TraceEvent]:
        """返回指定 `run_id` 采集到的追踪事件副本，支持按 `subagent_id` 或 `main_only` 过滤隔离。"""
        buf = self._runs.get(run_id)
        if not buf:
            return []
        out: list[TraceEvent] = []
        for e in buf:
            ev_is_sub = e.fields.get("isSubagent") is True or e.fields.get("is_subagent") is True
            ev_sub_id = e.fields.get("subagentId") if "subagentId" in e.fields else e.fields.get("subagent_id")
            if main_only and (ev_is_sub or bool(ev_sub_id)):
                continue
            if subagent_id is not None and ev_sub_id != subagent_id:
                continue
            out.append(TraceEvent(event=e.event, fields=dict(e.fields), count=e.count, timestamp_ms=e.timestamp_ms))
        return out

    def to_trace_view(
        self,
        run_id: str,
        *,
        tool_sequence: Sequence[str] = (),
        model_calls: int = 0,
        node_errors: Sequence[dict[str, Any]] = (),
        subagent_id: str | None = None,
        main_only: bool = False,
    ) -> EvalTraceView:
        """将采集到的追踪事件转换为 `EvalRuleEngine` 可直接消费的 `EvalTraceView`。"""
        raw_events = self.get_events(run_id, subagent_id=subagent_id, main_only=main_only)
        summarized = tuple(dict(item) for item in summarize_trace_events(raw_events))
        branches: dict[str, tuple[str, ...]] = {
            k: tuple(sorted(v))
            for k, v in self.get_branch_hits(run_id, subagent_id=subagent_id, main_only=main_only).items()
        }
        return EvalTraceView(
            events=summarized,
            tool_sequence=tuple(tool_sequence),
            model_calls=model_calls,
            node_errors=tuple(node_errors),
            branches=branches,
        )

    def get_branch_hits(
        self,
        run_id: str,
        *,
        subagent_id: str | None = None,
        main_only: bool = False,
    ) -> dict[str, set[str]]:
        """聚合指定 `run_id`（支持 `subagent_id` / `main_only` 隔离）命中过的 `{branch_point: {outcomes}}`。"""
        hits: dict[str, set[str]] = {}
        for ev in self._runs.get(run_id, ()):
            ev_is_sub = ev.fields.get("isSubagent") is True or ev.fields.get("is_subagent") is True
            ev_sub_id = ev.fields.get("subagentId") if "subagentId" in ev.fields else ev.fields.get("subagent_id")
            if main_only and (ev_is_sub or bool(ev_sub_id)):
                continue
            if subagent_id is not None and ev_sub_id != subagent_id:
                continue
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
            self._completed_runs.clear()
        else:
            self._runs.pop(run_id, None)
            self._completed_runs.discard(run_id)


_RESERVED_TRACE_KEYS = frozenset({"event", "fields", "count", "timestampMs"})


def summarize_trace_events(events: list[TraceEvent] | tuple[TraceEvent, ...]) -> list[dict[str, Any]]:
    """序列化追踪事件列表为字典序列，并将 `fields`（含 `at`/`took`）平铺至顶层兼容 `EvalTraceView`。"""
    out: list[dict[str, Any]] = []
    for e in events:
        entry: dict[str, Any] = {
            "event": e.event,
            "fields": dict(e.fields),
            "count": e.count,
            "timestampMs": e.timestamp_ms,
        }
        for k, v in e.fields.items():
            if k not in _RESERVED_TRACE_KEYS:
                entry[k] = v
        out.append(entry)
    return out
