"""声明式斜杠命令路由 Hook（TurnRouterHook，零业务指令硬编码）。"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Literal

from tidaltolabs.agent_core import AgentContext, ModeSpec, TurnInput
from tidaltolabs.agent_core.hooks import RouteContinue, RouteDirectAnswer, RouteVerdict

CommandHandler = Callable[[str, TurnInput, ModeSpec, AgentContext], str | Awaitable[str]]


@dataclass(frozen=True)
class CommandSpec:
    """单个斜杠指令定义契约（含主名、别名与异步/同步处理器）。"""

    name: str
    handler: CommandHandler
    aliases: tuple[str, ...] = ()
    description: str = ""


class SlashCommandRouterHook:
    """可插拔 `TurnRouterHook`：识别 `/cmd [args]` 指令并直接返回应答，未命中则放行。"""

    def __init__(
        self,
        commands: Iterable[CommandSpec] = (),
        *,
        order: int = 5,
        failure_policy: Literal["fail_open", "fail_closed"] = "fail_open",
        case_sensitive: bool = False,
    ) -> None:
        self.order = order
        self.failure_policy = failure_policy
        self._case_sensitive = case_sensitive
        self._specs: dict[str, CommandSpec] = {}
        for spec in commands:
            self.register(spec)

    def _norm(self, raw_name: str) -> str:
        cleaned = raw_name.strip().lstrip("/")
        return cleaned if self._case_sensitive else cleaned.lower()

    def register(self, spec: CommandSpec) -> None:
        """注册斜杠指令及其别名；重名或冲突立即报错。"""
        primary_key = self._norm(spec.name)
        if not primary_key:
            raise ValueError("斜杠命令名称不可为空")
        for key in (primary_key, *(self._norm(a) for a in spec.aliases if a.strip())):
            if key in self._specs:
                raise ValueError(f"斜杠命令标识重复：/{key}")
            self._specs[key] = spec

    def list_commands(self) -> list[CommandSpec]:
        """按去重主定义顺序返回全部已注册斜杠指令。"""
        seen: set[int] = set()
        out: list[CommandSpec] = []
        for spec in self._specs.values():
            ident = id(spec)
            if ident not in seen:
                seen.add(ident)
                out.append(spec)
        return out

    async def route(self, turn: TurnInput, mode: ModeSpec, ctx: AgentContext) -> RouteVerdict:
        """实现 `TurnRouterHook` 契约：命中已注册命令时短路返回 `RouteDirectAnswer`；HITL 续跑不拦截。"""
        if turn.hitl_resolution is not None:
            return RouteContinue()
        text = (turn.message or "").strip()
        if not text.startswith("/"):
            return RouteContinue()

        parts = text.split(None, 1)
        cmd_key = self._norm(parts[0])
        spec = self._specs.get(cmd_key)
        if spec is None:
            return RouteContinue()

        args_text = parts[1].strip() if len(parts) > 1 else ""
        res = spec.handler(args_text, turn, mode, ctx)
        if inspect.isawaitable(res):
            reply = await res
        else:
            reply = res
        return RouteDirectAnswer(content=str(reply))
