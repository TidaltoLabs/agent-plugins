"""通用 IM 过程卡片流式投影状态机：消费 `SseEventFrame`，支持延迟建卡、节流 PATCH 与 100% Fail-Open。"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol, TypeVar

from tidaltolabs.agent_protocol import (
    ContentDeltaPayload,
    DonePayload,
    ErrorPayload,
    SseEventFrame,
    SseEventPayload,
    StepEndPayload,
    StepStartPayload,
)

from tidaltolabs.agent_plugins._i18n import (
    PluginLocale,
    extract_explicit_locale,
    get_plugin_message,
    resolve_plugin_locale,
)

logger = logging.getLogger(__name__)

_STEP_STATUS_SEVERITY: dict[str, int] = {"error": 4, "blocked": 3, "warn": 2, "ok": 1, "running": 0}

CardT_co = TypeVar("CardT_co", covariant=True)

SendCardFn = Callable[[Any], Awaitable[str | None]]
PatchCardFn = Callable[[str, Any], Awaitable[bool]]
StepVisibilityResolver = Callable[[str, Any], bool]
StepTitleResolver = Callable[[str, Any], str | None]


@dataclass
class ProcessStepView:
    """过程卡片中的单条目的聚合展示视图。"""

    step_id: str
    tool_name: str
    title: str
    status: str = "running"
    count: int = 1
    summary: str | None = None


@dataclass(frozen=True)
class ProcessCardState:
    """传递给渲染器的不可变过程卡片快照。"""

    phase: Literal["running", "waiting_hitl", "error", "completed"]
    steps: tuple[ProcessStepView, ...]
    status_line: str
    preview_text: str | None = None
    error_text: str | None = None
    header_title: str = "正在处理"
    header_template: str = "blue"


class ProcessCardRenderer(Protocol[CardT_co]):
    """IM 过程卡片渲染器协议（飞书/钉钉/企微只需实现该单方法即可复用整套流式状态机）。"""

    def render(self, state: ProcessCardState) -> CardT_co:
        """将当前过程状态渲染为目标 IM 渠道可直接发送的卡片负载。"""
        ...


_DEFAULT_PREVIEW_BUFFER_MAX_CHARS = 3000
_DEFAULT_CIRCUIT_BREAKER_ERROR_TEXT = "处理因熔断机制已中止，请稍后重试。"


@dataclass(frozen=True, kw_only=True)
class CardStreamConfig:
    """`ThrottledCardStreamSink` 延迟建卡、节流刷新、展示裁剪、语种与熔断文案配置。"""

    existing_card_message_id: str | None = None
    initial_delay_seconds: float = 2.5
    min_patch_interval_seconds: float = 0.6
    max_visible_steps: int = 6
    max_preview_chars: int = _DEFAULT_PREVIEW_BUFFER_MAX_CHARS
    include_content_preview: bool = True
    step_visibility_resolver: StepVisibilityResolver | None = None
    step_title_resolver: StepTitleResolver | None = None
    clock: Callable[[], float] | None = None
    locale: str | None = None
    circuit_breaker_error_text: str | None = None


class ThrottledCardStreamSink:
    """消费 `agent-protocol` SSE v1 帧流，延迟懒建卡并按节流间隔原地刷新过程卡片。"""

    def __init__(
        self,
        renderer: ProcessCardRenderer[Any],
        send_card_fn: SendCardFn,
        patch_card_fn: PatchCardFn,
        *,
        config: CardStreamConfig | None = None,
    ) -> None:
        cfg = config or CardStreamConfig()
        self.config = cfg
        self._renderer = renderer
        self._send_card_fn = send_card_fn
        self._patch_card_fn = patch_card_fn
        self._initial_delay = max(0.0, float(cfg.initial_delay_seconds))
        self._min_patch_interval = max(0.0, float(cfg.min_patch_interval_seconds))
        self._max_visible_steps = max(1, int(cfg.max_visible_steps))
        self._max_preview_chars = max(1, int(cfg.max_preview_chars))
        self._include_content_preview = bool(cfg.include_content_preview)
        self._step_visibility_resolver = cfg.step_visibility_resolver
        self._step_title_resolver = cfg.step_title_resolver
        self._clock = cfg.clock or time.monotonic
        explicit_loc = extract_explicit_locale(cfg.locale)
        self._explicit_catalog: PluginLocale | None = explicit_loc
        self._locale: PluginLocale = explicit_loc or "zh"
        self._explicit_cb_error_text: str | None = cfg.circuit_breaker_error_text
        self._circuit_breaker_error_text = (
            str(cfg.circuit_breaker_error_text)
            if cfg.circuit_breaker_error_text is not None
            else get_plugin_message("im.circuit_breaker_error", self._locale)
        )

        self.card_message_id: str | None = cfg.existing_card_message_id or None
        self._lock = asyncio.Lock()
        self._closed = False
        self._failed = False
        self._paused_for_hitl = False
        self._error_text: str | None = None
        self._lazy_timer: asyncio.Task[None] | None = None
        self._inflight_create: asyncio.Task[bool] | None = None
        self._last_patch_at: float = 0.0

        self._steps: list[ProcessStepView] = []
        self._goal_index_by_title: dict[str, int] = {}
        self._step_to_goal_index: dict[str, int] = {}
        self._active_step_ids_by_goal: dict[int, set[str]] = {}
        self._worst_status_by_goal: dict[int, str] = {}
        self._hidden_step_ids: set[str] = set()
        self._preview_parts: list[str] = []
        self._preview_len: int = 0

    def bind_prompt_catalog(self, catalog: Any) -> None:
        """在未显式指定 `config.locale` 时自动跟随控制平面的 `PromptCatalog`（浅拷贝 renderer 防污染）。"""
        if self._explicit_catalog is not None:
            return
        eff_locale = resolve_plugin_locale(catalog, default=self._locale)
        self._locale = eff_locale
        if self._explicit_cb_error_text is None:
            self._circuit_breaker_error_text = get_plugin_message("im.circuit_breaker_error", eff_locale)
        if (
            hasattr(self._renderer, "bind_prompt_catalog")
            and getattr(self._renderer, "_explicit_catalog", None) is None
        ):
            try:
                cloned_renderer = copy.copy(self._renderer)
            except Exception:
                logger.warning("[im_sink] 浅拷贝共享 renderer 失败，跳过语种传播", exc_info=True)
            else:
                cloned_renderer.bind_prompt_catalog(catalog)
                self._renderer = cloned_renderer

    def _cancel_timer(self) -> None:
        # 仅在延迟等待阶段取消定时器；已启动的 HTTP 建卡任务通过 `_await_inflight_create` 保护不拦腰打断
        if self._lazy_timer is not None and not self._lazy_timer.done():
            self._lazy_timer.cancel()

    async def _await_inflight_create(self) -> None:
        task = self._inflight_create
        if task is not None and not task.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(task)

    @property
    def steps(self) -> tuple[ProcessStepView, ...]:
        """返回当前已记录步骤视图的只读拷贝元组。"""
        return tuple(
            ProcessStepView(
                step_id=s.step_id,
                tool_name=s.tool_name,
                title=s.title,
                status=s.status,
                count=s.count,
                summary=s.summary,
            )
            for s in self._steps
        )

    @property
    def paused_for_hitl(self) -> bool:
        """返回当前过程卡片是否处于等待人工审批状态。"""
        return self._paused_for_hitl

    @property
    def failed(self) -> bool:
        """返回卡片建卡链路是否已触发 Fail-Open 熔断失败标志。"""
        return self._failed

    @property
    def closed(self) -> bool:
        """返回状态机是否已收口关闭。"""
        return self._closed

    @property
    def error_text(self) -> str | None:
        """返回当前记录的异常提示文案；未异常时返回 `None`。"""
        return self._error_text

    def snapshot(self) -> ProcessCardState:
        """构建当前过程卡片的不可变状态快照。"""
        visible = tuple(
            ProcessStepView(
                step_id=s.step_id,
                tool_name=s.tool_name,
                title=s.title,
                status=s.status,
                count=s.count,
                summary=s.summary,
            )
            for s in self._steps[-self._max_visible_steps :]
        )
        loc = self._locale
        if self._error_text:
            return ProcessCardState(
                phase="error",
                steps=visible,
                status_line=f"⚠️ {self._error_text}",
                preview_text=None,
                error_text=self._error_text,
                header_title=get_plugin_message("im.header.error", loc),
                header_template="red",
            )
        if self._paused_for_hitl:
            return ProcessCardState(
                phase="waiting_hitl",
                steps=visible,
                status_line=get_plugin_message("im.status.waiting_hitl", loc),
                preview_text=None,
                header_title=get_plugin_message("im.header.waiting_hitl", loc),
                header_template="orange",
            )
        running_steps = [s for s in self._steps if s.status == "running"]
        if running_steps:
            status_line = get_plugin_message("im.status.running", loc)
            phase: Literal["running", "waiting_hitl", "error", "completed"] = "running"
        elif self._steps:
            status_line = get_plugin_message("im.status.summarizing", loc)
            phase = "completed" if self._closed else "running"
        else:
            status_line = get_plugin_message("im.status.understanding", loc)
            phase = "completed" if self._closed else "running"
        preview = ("".join(self._preview_parts).strip() or None) if self._include_content_preview else None
        return ProcessCardState(
            phase=phase,
            steps=visible,
            status_line=status_line,
            preview_text=preview,
            header_title=get_plugin_message("im.header.running", loc),
        )

    def _snapshot_state(self) -> ProcessCardState:
        return self.snapshot()

    async def _ensure_card_created(self) -> bool:
        """加锁惰性建卡；返回本次调用是否真实发出新卡片。"""
        async with self._lock:
            if self._closed or self._failed or self.card_message_id is not None:
                return False
            try:
                card = self._renderer.render(self.snapshot())
                msg_id = await self._send_card_fn(card)
            except Exception:
                logger.warning("[im_sink] 过程卡片渲染/创建失败（Fail-Open 熔断过程展示）", exc_info=True)
                self._failed = True
                return False
            if msg_id:
                self.card_message_id = msg_id
                self._last_patch_at = self._clock()
                return True
            self._failed = True
            return False

    async def _maybe_patch(self, *, force: bool = False) -> bool:
        """若过程卡已存在且满足节流窗口（或 `force=True`），原地刷新卡片内容。"""
        async with self._lock:
            if self._failed or not self.card_message_id:
                return False
            if self._closed and not force:
                return False
            now = self._clock()
            if not force and (now - self._last_patch_at) < self._min_patch_interval:
                return False
            try:
                card = self._renderer.render(self.snapshot())
                ok = await self._patch_card_fn(self.card_message_id, card)
            except Exception:
                logger.warning(
                    "[im_sink] 过程卡片渲染/PATCH 失败（Fail-Open）：message_id=%s",
                    self.card_message_id,
                    exc_info=True,
                )
                return False
            self._last_patch_at = self._clock()
            return bool(ok)

    async def _lazy_create_after_delay(self) -> None:
        try:
            await asyncio.sleep(self._initial_delay)
        except asyncio.CancelledError:
            return
        if self._closed or self._failed or self.card_message_id is not None:
            return
        if self._inflight_create is None:
            self._inflight_create = asyncio.create_task(self._ensure_card_created())
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.shield(self._inflight_create)

    def _is_step_hidden(self, tool_name: str, payload: StepStartPayload) -> bool:
        if payload.hidden or payload.is_meta:
            return True
        if self._step_visibility_resolver is not None:
            try:
                return not bool(self._step_visibility_resolver(tool_name, payload))
            except Exception:
                logger.warning("[im_sink] step_visibility_resolver 执行异常，默认按可见处理", exc_info=True)
        return False

    def _resolve_step_title(self, tool_name: str, payload: StepStartPayload) -> str:
        raw_title = payload.title
        if isinstance(raw_title, str) and raw_title.strip():
            # 若宿主注册了自定义展示标题解析器且 payload.title 只是退化回工具名，允许覆盖（异常隔离）
            if self._step_title_resolver is not None and raw_title.strip() == tool_name:
                try:
                    custom = self._step_title_resolver(tool_name, payload)
                    if custom:
                        return custom
                except Exception:
                    logger.warning("[im_sink] step_title_resolver 执行异常，回退默认标题", exc_info=True)
            return raw_title.strip()
        if self._step_title_resolver is not None:
            try:
                custom = self._step_title_resolver(tool_name, payload)
                if custom:
                    return custom
            except Exception:
                logger.warning("[im_sink] step_title_resolver 执行异常，回退默认标题", exc_info=True)
        return tool_name or get_plugin_message("im.step_fallback", self._locale)

    async def on_frame(self, frame: SseEventFrame) -> None:
        """消费单条 SSE v1 事件帧并推进过程卡片状态机。"""
        ev = frame.event
        payload: SseEventPayload = frame.payload

        if ev == "run_started":
            if (
                not self._closed
                and self.card_message_id is None
                and self._lazy_timer is None
                and self._inflight_create is None
            ):
                self._lazy_timer = asyncio.create_task(self._lazy_create_after_delay())
            return

        if isinstance(payload, StepStartPayload):
            step_id = payload.step_id or f"step_{len(self._steps) + 1}"
            tool_name = payload.tool_name
            if self._is_step_hidden(tool_name, payload):
                self._hidden_step_ids.add(step_id)
                return

            self._cancel_timer()
            await self._await_inflight_create()
            title = self._resolve_step_title(tool_name, payload)
            if title in self._goal_index_by_title:
                goal_idx = self._goal_index_by_title[title]
                entry = self._steps[goal_idx]
                entry.count += 1
                # 若此前已有 error/blocked/warn，不让二次重试的 running 抹掉最严重告警
                worst = self._worst_status_by_goal.get(goal_idx, "running")
                if _STEP_STATUS_SEVERITY.get(worst, 0) < 2:
                    entry.status = "running"
            else:
                goal_idx = len(self._steps)
                self._goal_index_by_title[title] = goal_idx
                self._steps.append(
                    ProcessStepView(
                        step_id=step_id,
                        tool_name=tool_name,
                        title=title,
                        status="running",
                        count=1,
                    )
                )
            self._step_to_goal_index[step_id] = goal_idx
            self._active_step_ids_by_goal.setdefault(goal_idx, set()).add(step_id)

            created_now = await self._ensure_card_created()
            if not created_now:
                await self._maybe_patch()
            return

        if isinstance(payload, StepEndPayload):
            step_id = payload.step_id
            if step_id in self._hidden_step_ids:
                self._hidden_step_ids.discard(step_id)
                return
            status = "ok" if payload.status == "cached" else payload.status
            end_goal_idx = self._step_to_goal_index.get(step_id)
            if end_goal_idx is not None:
                active_ids = self._active_step_ids_by_goal.get(end_goal_idx)
                if active_ids is not None:
                    active_ids.discard(step_id)
                step_view = self._steps[end_goal_idx]
                if payload.summary:
                    step_view.summary = payload.summary
                # 并发步骤归并状态：通过 _worst_status_by_goal 永久保留最严重等级（error > blocked > warn > ok）
                prev_worst = self._worst_status_by_goal.get(end_goal_idx, "running")
                prev_sev = _STEP_STATUS_SEVERITY.get(prev_worst, 0)
                curr_sev = _STEP_STATUS_SEVERITY.get(status, 0)
                if curr_sev >= prev_sev:
                    self._worst_status_by_goal[end_goal_idx] = status
                eff_worst = self._worst_status_by_goal.get(end_goal_idx, status)
                eff_sev = _STEP_STATUS_SEVERITY.get(eff_worst, 0)
                if eff_sev >= 2 or not active_ids:
                    step_view.status = eff_worst
            await self._maybe_patch()
            return

        if isinstance(payload, ContentDeltaPayload):
            if not self._include_content_preview:
                return
            delta = payload.delta
            if delta and self._preview_len < self._max_preview_chars:
                remain = self._max_preview_chars - self._preview_len
                accepted = delta[:remain]
                self._preview_parts.append(accepted)
                self._preview_len += len(accepted)
                if self.card_message_id is not None:
                    await self._maybe_patch()
            return

        if ev == "content_reset":
            if not self._include_content_preview:
                return
            self._preview_parts.clear()
            self._preview_len = 0
            if self.card_message_id is not None:
                await self._maybe_patch(force=True)
            return

        if ev == "hitl_request":
            self._cancel_timer()
            await self._await_inflight_create()
            self._paused_for_hitl = True
            await self._maybe_patch(force=True)
            return

        if isinstance(payload, ErrorPayload):
            self._cancel_timer()
            await self._await_inflight_create()
            self._error_text = payload.message or get_plugin_message("im.error_fallback", self._locale)
            self._closed = True
            if self.card_message_id is not None:
                await self._maybe_patch(force=True)
            return

        if ev == "done":
            self._cancel_timer()
            await self._await_inflight_create()
            if isinstance(payload, DonePayload) and payload.finish_reason == "circuit_breaker" and not self._error_text:
                self._error_text = payload.reason_detail or self._circuit_breaker_error_text
            self._closed = True
            if self.card_message_id is not None:
                await self._maybe_patch(force=True)
            return

    async def aclose(self, *, error_text: str | None = None) -> None:
        """轮次结束或异常退出时收尾定时器、等待在途建卡，并在需要时更新异常状态。"""
        self._closed = True
        if self._lazy_timer is not None and not self._lazy_timer.done():
            self._lazy_timer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._lazy_timer
        await self._await_inflight_create()
        if error_text and self.card_message_id and not self._paused_for_hitl:
            self._error_text = error_text
            await self._maybe_patch(force=True)
