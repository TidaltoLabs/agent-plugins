"""标准轨迹投影器（CanonicalTrajectoryRenderer）：将 TurnSnapshot/EvalTrace 投影为统一 Markdown 语法。"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

MIN_OBS_TRUNC = 10_000
DEFAULT_OBS_TRUNC = 50_000


def _stringify(value: Any) -> str:
    """将任意结构化参数/结果稳定序列化为可读文本。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (Mapping, list, tuple)):
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _get_attr_or_key(obj: Any, *names: str, default: Any = None) -> Any:
    """兼容 Pydantic 模型属性与驼峰/蛇形字典键读取。"""
    for name in names:
        if isinstance(obj, Mapping):
            if name in obj and obj[name] is not None:
                return obj[name]
        elif hasattr(obj, name):
            val = getattr(obj, name)
            if val is not None:
                return val
    return default


class CanonicalTrajectoryRenderer:
    """将 `TurnSnapshot`、`EvalCaseResult` 或 `EvalTrace` 投影为标准 `[ACTION]` / `[OBSERVATION]` / `[ERROR]` 轨迹。"""

    def __init__(self, *, obs_trunc: int = DEFAULT_OBS_TRUNC) -> None:
        if isinstance(obs_trunc, bool) or not isinstance(obs_trunc, int):
            raise ValueError(f"obs_trunc 必须为整数，实际：{obs_trunc!r}")
        if obs_trunc < MIN_OBS_TRUNC:
            raise ValueError(
                f"obs_trunc 必须 >= {MIN_OBS_TRUNC}（防止下游分析器将截断误判为求解器故障），实际：{obs_trunc}"
            )
        self._obs_trunc = obs_trunc

    @property
    def obs_trunc(self) -> int:
        """只读观测截断字符上限（初始化时强制 >= `MIN_OBS_TRUNC`）。"""
        return self._obs_trunc

    def truncate_observation(self, text: str) -> str:
        """按 `obs_trunc` 截断观测文本，并追加显式 render truncation 标记。"""
        if len(text) <= self._obs_trunc:
            return text
        omitted = len(text) - self._obs_trunc
        return f"{text[:self._obs_trunc]}…(+{omitted} chars — render truncation)"

    def render_action(self, name: str, args: Any = None) -> str:
        """渲染标准 `[ACTION]` 块。"""
        rendered_args = _stringify(args)
        if rendered_args:
            return f"[ACTION] {name}({rendered_args})"
        return f"[ACTION] {name}"

    def render_observation(self, observation: Any) -> str:
        """渲染标准 `[OBSERVATION]` 块（超长内容带显式截断标记）。"""
        return f"[OBSERVATION] {self.truncate_observation(_stringify(observation))}"

    def render_error(self, error: Any) -> str:
        """渲染标准 `[ERROR]` 块。"""
        return f"[ERROR] {_stringify(error)}"

    def render(self, source: Any) -> str:
        """将任意受支持的快照或轨迹对象投影为规范 Markdown 文档。"""
        lines: list[str] = ["# Canonical Trajectory"]

        ident = _get_attr_or_key(source, "run_id", "runId", "case_id", "caseId")
        status = _get_attr_or_key(source, "status", "finish_reason", "finishReason")
        mode = _get_attr_or_key(source, "mode")
        meta_parts: list[str] = []
        if ident:
            meta_parts.append(f"id=`{ident}`")
        if mode:
            meta_parts.append(f"mode=`{mode}`")
        if status:
            meta_parts.append(f"status=`{status}`")
        if meta_parts:
            lines.extend(["", " | ".join(meta_parts)])

        user_text = _get_attr_or_key(source, "user_text", "userText")
        if user_text:
            lines.extend(["", f"## User\n\n{user_text}"])

        body_blocks: list[str] = []

        # 1) TurnSnapshot / dict 形态的 steps
        steps = _get_attr_or_key(source, "steps")
        if isinstance(steps, Sequence) and not isinstance(steps, (str, bytes, bytearray)):
            for step in steps:
                tool_name = str(_get_attr_or_key(step, "tool_name", "toolName", "title", default="unknown_tool"))
                args = _get_attr_or_key(step, "args_summary", "argsSummary", "args")
                body_blocks.append(self.render_action(tool_name, args))

                obs = _get_attr_or_key(step, "summary", "result_summary", "resultSummary", "observation")
                if obs is not None and _stringify(obs) != "":
                    body_blocks.append(self.render_observation(obs))

                step_status = _get_attr_or_key(step, "status")
                err_code = _get_attr_or_key(step, "error_code", "errorCode", "error")
                if step_status == "error" or err_code:
                    body_blocks.append(self.render_error(err_code or f"{tool_name} failed"))
        else:
            # 2) EvalCaseResult / RuleTurnResult / EvalTraceView 形态
            tool_calls = _get_attr_or_key(source, "tool_calls", "toolCalls") or ()
            tool_results = _get_attr_or_key(source, "tool_results", "toolResults") or ()
            call_list = (
                list(tool_calls)
                if isinstance(tool_calls, Sequence) and not isinstance(tool_calls, (str, bytes, bytearray))
                else []
            )
            res_list = (
                list(tool_results)
                if isinstance(tool_results, Sequence) and not isinstance(tool_results, (str, bytes, bytearray))
                else []
            )
            max_len = max(len(call_list), len(res_list))
            for idx in range(max_len):
                if idx < len(call_list):
                    c = call_list[idx]
                    if isinstance(c, (tuple, list)) and len(c) == 2:
                        body_blocks.append(self.render_action(str(c[0]), c[1]))
                    elif isinstance(c, Mapping):
                        body_blocks.append(
                            self.render_action(
                                str(c.get("tool") or c.get("name") or "unknown_tool"),
                                c.get("args"),
                            )
                        )
                    else:
                        body_blocks.append(self.render_action(str(c)))
                if idx < len(res_list):
                    r = res_list[idx]
                    if isinstance(r, (tuple, list)) and len(r) == 2:
                        body_blocks.append(self.render_observation(f"{r[0]} => {r[1]}"))
                    elif isinstance(r, Mapping):
                        t_name = r.get("tool") or r.get("name") or ""
                        summary = r.get("summary") or r.get("result") or r.get("content") or ""
                        obs_text = f"{t_name} => {summary}" if t_name else _stringify(summary)
                        body_blocks.append(self.render_observation(obs_text))
                    else:
                        body_blocks.append(self.render_observation(r))

            # 3) 兼容仅含 tool_sequence 的 EvalTraceView
            if not call_list and not res_list:
                tool_seq = _get_attr_or_key(source, "tool_sequence", "toolSequence") or ()
                if isinstance(tool_seq, Sequence) and not isinstance(tool_seq, (str, bytes, bytearray)):
                    for t_name in tool_seq:
                        body_blocks.append(self.render_action(str(t_name)))

        # 4) 节点级或轮次级错误
        node_errors = _get_attr_or_key(source, "node_errors", "nodeErrors") or ()
        if isinstance(node_errors, Sequence) and not isinstance(node_errors, (str, bytes, bytearray)):
            for ne in node_errors:
                body_blocks.append(self.render_error(ne))

        turn_error = _get_attr_or_key(source, "error")
        if turn_error:
            body_blocks.append(self.render_error(turn_error))

        if body_blocks:
            lines.extend(["", "## Steps", ""])
            lines.extend(body_blocks)

        final_content = _get_attr_or_key(
            source,
            "clean_content",
            "cleanContent",
            "content",
            "response_text",
            "responseText",
            "reply",
        )
        if final_content:
            lines.extend(["", f"## Response\n\n{self.truncate_observation(str(final_content))}"])

        return "\n".join(lines)


__all__ = [
    "CanonicalTrajectoryRenderer",
    "DEFAULT_OBS_TRUNC",
    "MIN_OBS_TRUNC",
]
