"""常驻网关可靠性基础件：在途登记簿、单调收尾水位线、自适应去抖批处理与心跳占用管理。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Hashable, Sequence
from dataclasses import dataclass, field
from typing import Any, Generic, Protocol, TypeVar

logger = logging.getLogger(__name__)

ItemT = TypeVar("ItemT")


class _Comparable(Protocol):
    def __ge__(self, other: Any) -> bool: ...


WatermarkT = TypeVar("WatermarkT", bound=_Comparable)


class InFlightRegistry:
    """进程内在途条目登记簿：防止周期性 PEL 认领将仍在正常处理中的长轮次重入分发。"""

    def __init__(
        self,
        *,
        stale_after_seconds: float = 600.0,
        max_entries: int = 10_000,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._stale_after = max(0.0, float(stale_after_seconds))
        self._max_entries = max(1, int(max_entries))
        self._clock = clock or time.monotonic
        self._entries: OrderedDict[str, float] = OrderedDict()

    @property
    def max_entries(self) -> int:
        """返回在途登记簿最大保留条目上限。"""
        return self._max_entries

    @property
    def stale_after_seconds(self) -> float:
        """返回当前配置的在途条目标记陈旧过期秒数。"""
        return self._stale_after

    def configure(
        self,
        *,
        stale_after_seconds: float | None = None,
        max_entries: int | None = None,
    ) -> None:
        """运行期动态调整 `InFlightRegistry` 配置参数。"""
        if stale_after_seconds is not None:
            self._stale_after = max(0.0, float(stale_after_seconds))
        if max_entries is not None:
            self._max_entries = max(1, int(max_entries))
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        """清空全部在途条目标记。"""
        self._entries.clear()

    def snapshot(self) -> dict[str, float]:
        """返回当前在途条目登记时间戳的只读浅拷贝快照。"""
        return dict(self._entries)

    def mark(self, *entry_ids: str, at: float | None = None) -> None:
        """登记一个或多个条目的处理开始时间戳（支持 LRU 有界淘汰并先清理陈旧条目）。"""
        now = float(at) if at is not None else self._clock()
        for entry_id in entry_ids:
            if entry_id in self._entries:
                self._entries.move_to_end(entry_id)
            self._entries[entry_id] = now
        if len(self._entries) > self._max_entries:
            self.prune_stale()
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def release(self, *entry_ids: str) -> None:
        """注销已完成（已 ACK 或确定失败留 PEL 待重试）的条目。"""
        for entry_id in entry_ids:
            self._entries.pop(entry_id, None)

    def is_in_flight(self, entry_id: str) -> bool:
        """判断条目是否仍处于在途窗口内（超过陈旧阈值自动失效不再阻挡重领）。"""
        registered_at = self._entries.get(entry_id)
        if registered_at is None:
            return False
        if (self._clock() - registered_at) >= self._stale_after:
            return False
        return True

    def prune_stale(self) -> int:
        """主动清理超过陈旧阈值的残留条目，返回清理条数。"""
        now = self._clock()
        stale_keys = [k for k, ts in self._entries.items() if (now - ts) >= self._stale_after]
        for key in stale_keys:
            self._entries.pop(key, None)
        return len(stale_keys)

    def active_count(self) -> int:
        """统计当前未过期的活跃在途条目数量。"""
        now = self._clock()
        return sum(1 for ts in self._entries.values() if (now - ts) < self._stale_after)


class MonotonicWatermarkStore(Generic[WatermarkT]):
    """有界 LRU 单调递增收尾水位线存储：防止长回复尾部新消息丢失唤醒且不被并发轮回退。"""

    def __init__(self, *, max_entries: int = 2000) -> None:
        self._max_entries = max(1, int(max_entries))
        self._watermarks: dict[Hashable, WatermarkT] = {}

    @property
    def max_entries(self) -> int:
        """返回当前有界 LRU 水位线存储的最大保留条目数。"""
        return self._max_entries

    def configure(self, *, max_entries: int | None = None) -> None:
        """运行期动态调整容量上限；若缩容则会即时淘汰最早的条目。"""
        if max_entries is not None:
            self._max_entries = max(1, int(max_entries))
            while len(self._watermarks) > self._max_entries:
                self._watermarks.pop(next(iter(self._watermarks)))

    def snapshot(self) -> dict[Hashable, WatermarkT]:
        """返回当前全部会话键与水位线的只读浅拷贝快照。"""
        return dict(self._watermarks)

    def record(
        self,
        key: Hashable,
        watermark: WatermarkT | None,
        *,
        reset_if_unknown: bool = False,
    ) -> None:
        """登记新水位线；严格保持单调不减，`watermark is None` 时按 `reset_if_unknown` 决定是否清空。"""
        if watermark is None:
            if reset_if_unknown:
                self._watermarks.pop(key, None)
            return
        previous = self._watermarks.get(key)
        if previous is not None and previous >= watermark:
            return
        self._watermarks.pop(key, None)
        self._watermarks[key] = watermark
        while len(self._watermarks) > self._max_entries:
            self._watermarks.pop(next(iter(self._watermarks)))

    def get(self, key: Hashable) -> WatermarkT | None:
        """查询会话最近一次有效水位线。"""
        return self._watermarks.get(key)

    def clear(self, key: Hashable | None = None) -> None:
        """清除指定会话或全部会话水位线。"""
        if key is None:
            self._watermarks.clear()
        else:
            self._watermarks.pop(key, None)

    def keys(self) -> list[Hashable]:
        """返回当前存储的全部水位线键列表。"""
        return list(self._watermarks.keys())

    def items(self) -> list[tuple[Hashable, WatermarkT]]:
        """返回当前全部 `(键, 水位线)` 二元组列表。"""
        return list(self._watermarks.items())

    def __contains__(self, key: Hashable) -> bool:
        return key in self._watermarks

    def __len__(self) -> int:
        return len(self._watermarks)


@dataclass
class DebounceBatch(Generic[ItemT]):
    """同一会话去抖窗口聚合后的入站批次。"""

    session_key: str
    items: list[ItemT] = field(default_factory=list)
    entry_ids: list[str] = field(default_factory=list)


@dataclass
class _PendingBatchState(Generic[ItemT]):
    batch: DebounceBatch[ItemT]
    timer: asyncio.Task[None] | None = None


class SessionDebounceBatcher(Generic[ItemT]):
    """支持自适应延迟、虚拟时钟注入、在途登记联动与三步优雅 drain 的会话去抖批处理器。"""

    def __init__(
        self,
        *,
        handler: Callable[[DebounceBatch[ItemT]], Awaitable[None]],
        ack_fn: Callable[[Sequence[str]], Awaitable[None]] | None = None,
        delay_resolver: Callable[[str], Awaitable[float]] | float = 0.0,
        in_flight: InFlightRegistry | None = None,
        sleep_fn: Callable[[float], Awaitable[Any]] | None = None,
    ) -> None:
        self._handler = handler
        self._ack_fn = ack_fn
        self._delay_resolver = delay_resolver
        self._in_flight = in_flight
        self._sleep_fn = sleep_fn or asyncio.sleep

        self._pending: dict[str, _PendingBatchState[ItemT]] = {}
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._meta_lock = threading.Lock()
        self._loop_locks: dict[asyncio.AbstractEventLoop, asyncio.Lock] = {}
        self._draining = False
        self._permanently_drained = False
        self._drain_count = 0

    def _get_lock(self) -> asyncio.Lock:
        """按运行中事件循环隔离异步锁，避免跨事件循环复用抛 RuntimeError。"""
        loop = asyncio.get_running_loop()
        with self._meta_lock:
            lock = self._loop_locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._loop_locks[loop] = lock
            for stale in [lp for lp in list(self._loop_locks) if lp.is_closed()]:
                self._loop_locks.pop(stale, None)
            return lock

    async def _resolve_delay(self, session_key: str) -> float:
        if callable(self._delay_resolver):
            return max(0.0, float(await self._delay_resolver(session_key)))
        return max(0.0, float(self._delay_resolver))

    async def _process_batch(self, batch: DebounceBatch[ItemT]) -> None:
        try:
            try:
                await self._handler(batch)
            except Exception:
                logger.exception(
                    "[gateway_batcher] 会话 %s 批次处理失败，跳过 ACK 保留待重放：%d 条",
                    batch.session_key,
                    len(batch.entry_ids),
                )
                return
            if self._ack_fn is not None and batch.entry_ids:
                try:
                    await self._ack_fn(tuple(batch.entry_ids))
                except Exception:
                    logger.warning(
                        "[gateway_batcher] 会话 %s ACK 确认异常：%d 条",
                        batch.session_key,
                        len(batch.entry_ids),
                        exc_info=True,
                    )
        finally:
            # 必须在 ACK 之后才从在途登记簿注销；失败留 PEL 同样需注销避免阻塞后续重试
            if self._in_flight is not None and batch.entry_ids:
                self._in_flight.release(*batch.entry_ids)

    async def _fire(self, session_key: str, delay: float) -> None:
        try:
            await self._sleep_fn(delay)
        except asyncio.CancelledError:
            return
        current_task = asyncio.current_task()
        async with self._get_lock():
            state = self._pending.get(session_key)
            if state is None or state.timer is not current_task:
                return
            self._pending.pop(session_key, None)
        await self._process_batch(state.batch)

    async def schedule(self, session_key: str, item: ItemT, *, entry_id: str | None = None) -> None:
        """将新消息追加进会话去抖窗口，取消旧计时器并按动态延迟重排。"""
        delay = await self._resolve_delay(session_key)
        async with self._get_lock():
            if self._draining:
                raise RuntimeError("SessionDebounceBatcher 已进入排空状态，拒绝接收新消息。")
            if self._in_flight is not None and entry_id is not None:
                self._in_flight.mark(entry_id)

            state = self._pending.get(session_key)
            if state is None:
                state = _PendingBatchState(batch=DebounceBatch(session_key=session_key))
                self._pending[session_key] = state
            state.batch.items.append(item)
            if entry_id is not None:
                state.batch.entry_ids.append(entry_id)

            if state.timer is not None and not state.timer.done():
                state.timer.cancel()

            task = asyncio.create_task(self._fire(session_key, delay))
            state.timer = task
            self._active_tasks.add(task)
            task.add_done_callback(self._active_tasks.discard)

    def pending_sessions(self) -> int:
        """返回仍在去抖等待窗内的会话数。"""
        return len(self._pending)

    async def drain(
        self,
        *,
        timeout_seconds: float = 25.0,
        cancel_grace_seconds: float = 5.0,
        permanent: bool = False,
    ) -> int:
        """优雅排空：支持并发 drain 计数保护，并将待处理批次纳入 `timeout_seconds` 超时监管。"""
        async with self._get_lock():
            self._drain_count += 1
            self._draining = True
            if permanent:
                self._permanently_drained = True
            pending_items = list(self._pending.items())
            self._pending.clear()
            for _, state in pending_items:
                if state.timer is not None and not state.timer.done():
                    state.timer.cancel()

        try:
            for _, state in pending_items:
                if state.timer is not None:
                    with contextlib.suppress(asyncio.CancelledError):
                        await state.timer

            drain_tasks: list[asyncio.Task[Any]] = []
            for _, state in pending_items:
                t = asyncio.create_task(self._process_batch(state.batch))
                drain_tasks.append(t)
                self._active_tasks.add(t)
                t.add_done_callback(self._active_tasks.discard)

            running = list({t for t in self._active_tasks if not t.done()})
            if running:
                done, timed_out = await asyncio.wait(running, timeout=max(0.0, float(timeout_seconds)))
                if timed_out:
                    for task in timed_out:
                        task.cancel()
                    await asyncio.wait(timed_out, timeout=max(0.0, float(cancel_grace_seconds)))
                    logger.warning("[gateway_batcher] drain 超时强制取消 %d 个在途批次任务", len(timed_out))
                for t in done:
                    if not t.cancelled():
                        _ = t.result()

            return len(drain_tasks)
        finally:
            async with self._get_lock():
                self._drain_count = max(0, self._drain_count - 1)
                if not self._permanently_drained and self._drain_count == 0:
                    self._draining = False


class TurnClaimHeartbeat:
    """长轮次分布式占用的心跳续期与退出兜底交还管理器（强制校验 `stale >= 3 * interval`）。"""

    def __init__(
        self,
        *,
        try_claim_fn: Callable[[str], Awaitable[bool]],
        renew_fn: Callable[[str], Awaitable[None]],
        release_fn: Callable[[str], Awaitable[None]],
        heartbeat_interval_seconds: float = 20.0,
        stale_after_seconds: float = 90.0,
        sleep_fn: Callable[[float], Awaitable[Any]] | None = None,
    ) -> None:
        interval = float(heartbeat_interval_seconds)
        stale = float(stale_after_seconds)
        if interval <= 0:
            raise ValueError("heartbeat_interval_seconds 必须大于 0")
        if stale < 3.0 * interval:
            raise ValueError(
                f"stale_after_seconds ({stale}) 必须 >= 3 * heartbeat_interval_seconds ({interval})，"
                "否则单次抖动即会导致活着的长轮次丢占用"
            )
        self._try_claim_fn = try_claim_fn
        self._renew_fn = renew_fn
        self._release_fn = release_fn
        self._interval = interval
        self._stale_after = stale
        self._sleep_fn = sleep_fn or asyncio.sleep
        self._held: set[str] = set()
        self._claim_tokens: dict[str, object] = {}
        self._hb_tasks: dict[str, asyncio.Task[None]] = {}

    @property
    def held_claims(self) -> frozenset[str]:
        """当前进程内仍持有的全部占用键集合。"""
        return frozenset(self._held)

    async def _heartbeat_loop(self, key: str, owner_token: object) -> None:
        while key in self._held and self._claim_tokens.get(key) is owner_token:
            await self._sleep_fn(self._interval)
            if key not in self._held or self._claim_tokens.get(key) is not owner_token:
                return
            try:
                await self._renew_fn(key)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("[gateway_heartbeat] 占用 %s 续期失败，下周期重试", key, exc_info=True)

    @contextlib.asynccontextmanager
    async def hold(self, session_key: str) -> AsyncIterator[bool]:
        """尝试获取并持有会话占用，期间周期性续期心跳，退出上下文时按属主令牌保证单次安全释放。"""
        claimed = await self._try_claim_fn(session_key)
        if not claimed:
            yield False
            return

        owner_token = object()
        # 若同 key 残留旧心跳任务，先显式取消，避免心跳句柄被覆盖泄漏
        prev_hb = self._hb_tasks.pop(session_key, None)
        if prev_hb is not None and not prev_hb.done():
            prev_hb.cancel()
        self._held.add(session_key)
        self._claim_tokens[session_key] = owner_token
        hb_task = asyncio.create_task(self._heartbeat_loop(session_key, owner_token))
        self._hb_tasks[session_key] = hb_task
        try:
            yield True
        finally:
            is_owner = session_key in self._held and self._claim_tokens.get(session_key) is owner_token
            if is_owner:
                self._held.discard(session_key)
                self._claim_tokens.pop(session_key, None)
            if self._hb_tasks.get(session_key) is hb_task:
                self._hb_tasks.pop(session_key, None)
            if not hb_task.done():
                hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb_task
            if is_owner:
                try:
                    await asyncio.shield(self._release_fn(session_key))
                except Exception:
                    logger.warning("[gateway_heartbeat] 释放占用 %s 失败", session_key, exc_info=True)

    async def release_all(self) -> int:
        """进程优雅退出时取消全部运行中心跳任务并单次兜底交还占用，防双释放与二次取消中断。"""
        keys = list(self._held)
        released = 0
        for key in keys:
            if key not in self._held:
                continue
            self._held.discard(key)
            self._claim_tokens.pop(key, None)
            hb_task = self._hb_tasks.pop(key, None)
            if hb_task is not None:
                if not hb_task.done():
                    hb_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hb_task
            try:
                await asyncio.shield(self._release_fn(key))
                released += 1
            except Exception:
                logger.warning("[gateway_heartbeat] drain 期间交还占用 %s 失败", key, exc_info=True)
        return released
