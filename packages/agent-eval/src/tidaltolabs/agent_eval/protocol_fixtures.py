"""共享 `agent-protocol` 随包 Golden Fixtures 的回放与诊断辅助模块。"""

from __future__ import annotations

import importlib
from collections.abc import Collection, Iterable, Iterator
from typing import Any

from tidaltolabs.agent_protocol import SseEventFrame, parse_sse_frame

from tidaltolabs.agent_eval._eval_accumulator import EvalRunAccumulator
from tidaltolabs.agent_eval._http_sse import RichTelemetryBuffer


def _import_protocol_fixtures() -> tuple[Any, Any]:
    """延迟导入 `tidaltolabs.agent_protocol.fixtures`，兼容 `1.1.0` 并给出明确升级诊断。"""
    try:
        protocol_fixtures = importlib.import_module("tidaltolabs.agent_protocol.fixtures")
        return protocol_fixtures.load_golden_fixtures, protocol_fixtures.load_sse_golden_cases
    except (ImportError, ModuleNotFoundError, AttributeError) as exc:
        raise ImportError(
            "当前环境中的 tidaltolabs-agent-protocol 不包含 `tidaltolabs.agent_protocol.fixtures`；"
            "共享黄金夹具需要 tidaltolabs-agent-protocol>=1.2.0rc1。"
        ) from exc


def load_golden_fixtures(name: str) -> dict[str, Any]:
    """加载随 `agent-protocol` 分发的指定 Golden Fixture 字典。

    参数:
        name: 夹具逻辑名或文件名（如 `"sse-events"`、`"canonical-messages.json"`）。

    返回:
        解析后的 JSON 顶层字典深拷贝。

    异常:
        ImportError: 当前 `agent-protocol` 版本未提供 `fixtures` 模块时抛出。
    """
    loader, _ = _import_protocol_fixtures()
    res: dict[str, Any] = loader(name)
    return res


def load_sse_golden_cases() -> list[dict[str, Any]]:
    """加载随 `agent-protocol` 分发的 SSE v1 黄金契约用例列表。

    返回:
        用例字典列表深拷贝。

    异常:
        ImportError: 当前 `agent-protocol` 版本未提供 `fixtures` 模块时抛出。
    """
    _, loader = _import_protocol_fixtures()
    res: list[dict[str, Any]] = loader()
    return res


def iter_golden_sse_frames(
    event_filter: str | Collection[str] | None = None,
) -> Iterator[SseEventFrame]:
    """逐帧解析并产出 `agent-protocol` 随包 `sse-events` 中的全部合法黄金 SSE 帧。

    参数:
        event_filter: 可选事件名过滤条件；支持单个事件名字符串或事件名集合。

    返回:
        满足过滤条件的 `SseEventFrame` 迭代器（仅包含 `expectValid=True` 的用例）。
    """
    if event_filter is None:
        allowed: frozenset[str] | None = None
    elif isinstance(event_filter, str):
        allowed = frozenset({event_filter})
    else:
        allowed = frozenset(str(ev) for ev in event_filter)

    for case in load_sse_golden_cases():
        if not case.get("expectValid"):
            continue
        raw_frame = case.get("frame")
        if not isinstance(raw_frame, str) or not raw_frame:
            continue
        frame = parse_sse_frame(raw_frame)
        if allowed is not None and frame.event not in allowed:
            continue
        yield frame


def replay_frames_through_accumulator(
    frames: Iterable[SseEventFrame],
    *,
    track_terminal_task_status: bool = True,
) -> tuple[EvalRunAccumulator, RichTelemetryBuffer]:
    """将一组 SSE 帧回放进 `EvalRunAccumulator` 与 `RichTelemetryBuffer` 并自动补齐富遥测。

    参数:
        frames: 待回放的 `SseEventFrame` 序列或迭代器。
        track_terminal_task_status: 是否跟踪异步任务终态更新事件。

    返回:
        `(accumulator, rich_buffer)` 二元组。
    """
    acc = EvalRunAccumulator()
    rich_buf = RichTelemetryBuffer()
    step_names: dict[str, str] = {}
    ignored_steps: set[str] = set()
    for frame in frames:
        acc.observe_frame(
            frame,
            step_names=step_names,
            ignored_steps=ignored_steps,
            rich_buf=rich_buf,
            track_terminal_task_status=track_terminal_task_status,
        )
    rich_buf.apply_defaults(acc.telemetry)
    return acc, rich_buf


__all__ = [
    "iter_golden_sse_frames",
    "load_golden_fixtures",
    "load_sse_golden_cases",
    "replay_frames_through_accumulator",
]
