"""常驻网关准入控制：双池 LRU 幂等用户级自然日配额闸与跨事件循环安全全局并发闸。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_DEFAULT_COUNTER_TTL_SECONDS = 2 * 24 * 3600

_LUA_CHARGE_ONCE = """
local existing = redis.call('GET', KEYS[2])
if existing then
  local num = tonumber(existing)
  if num and num > 0 then
    return {num, 0}
  end
  return {tonumber(redis.call('GET', KEYS[1]) or '0') or 0, 0}
end
local count = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
redis.call('SET', KEYS[2], tostring(count), 'EX', tonumber(ARGV[1]))
return {count, 1}
"""


@dataclass(frozen=True)
class QuotaDecision:
    """单次对话批次扣减判定结果；`first_over` 仅在首次越限时为真，用于防止超限提示重复轰炸。"""

    over: bool
    count: int
    limit: int
    first_over: bool


class AsyncQuotaStore(Protocol):
    """异步配额计数器与幂等标记存储协议（兼容 Redis 或单机内存实现）。"""

    async def set_if_absent(self, key: str, value: str, *, ttl_seconds: int) -> bool:
        """仅当键不存在时写入并返回 `True`；若已存在则不覆盖并返回 `False`。"""
        ...

    async def set_value(self, key: str, value: str, *, ttl_seconds: int) -> None:
        """写入键值并设置 TTL。"""
        ...

    async def get_value(self, key: str) -> str | None:
        """读取字符串值；不存在或已过期返回 `None`。"""
        ...

    async def incr_with_ttl(self, key: str, *, ttl_seconds: int) -> int:
        """对计数器执行原子自增并刷新过期时间，返回自增后整型值。"""
        ...

    async def charge_once(self, counter_key: str, marker_key: str, *, ttl_seconds: int) -> tuple[int, bool]:
        """原子完成幂等判重与单次扣减，返回 `(最新计数值, 是否首次扣减)`。"""
        ...


class InMemoryQuotaStore:
    """零依赖异步内存配额存储：分离 `_counters`/`_markers` 双 LRU 池并按事件循环隔离锁。"""

    def __init__(
        self,
        *,
        max_entries: int = 10_000,
        max_counters: int | None = None,
        max_markers: int | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        base_cap = max(1, int(max_entries))
        self._max_counters = max(1, int(max_counters)) if max_counters is not None else base_cap
        self._max_markers = max(1, int(max_markers)) if max_markers is not None else base_cap
        self._clock = clock or time.monotonic
        self._meta_lock = threading.Lock()
        self._loop_locks: dict[asyncio.AbstractEventLoop, asyncio.Lock] = {}
        self._counters: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._markers: OrderedDict[str, tuple[str, float]] = OrderedDict()

    def _get_lock(self) -> asyncio.Lock:
        """按当前运行中事件循环获取专属异步锁，并自动清理已关闭循环的旧锁。"""
        loop = asyncio.get_running_loop()
        with self._meta_lock:
            lock = self._loop_locks.get(loop)
            if lock is None:
                lock = asyncio.Lock()
                self._loop_locks[loop] = lock
            for stale in [lp for lp in list(self._loop_locks) if lp.is_closed()]:
                self._loop_locks.pop(stale, None)
            return lock

    @staticmethod
    def _is_marker_key(key: str) -> bool:
        return ":turn_charged:" in key

    def _pool_for_key(self, key: str) -> tuple[OrderedDict[str, tuple[str, float]], int]:
        if self._is_marker_key(key):
            return self._markers, self._max_markers
        return self._counters, self._max_counters

    def _get_from_pool(self, pool: OrderedDict[str, tuple[str, float]], key: str) -> str | None:
        entry = pool.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if self._clock() >= expires_at:
            pool.pop(key, None)
            return None
        pool.move_to_end(key)
        return value

    def _put_in_pool(
        self,
        pool: OrderedDict[str, tuple[str, float]],
        max_cap: int,
        key: str,
        value: str,
        *,
        ttl_seconds: int,
    ) -> None:
        pool[key] = (value, self._clock() + max(1, int(ttl_seconds)))
        pool.move_to_end(key)
        while len(pool) > max_cap:
            pool.popitem(last=False)

    async def set_if_absent(self, key: str, value: str, *, ttl_seconds: int) -> bool:
        pool, max_cap = self._pool_for_key(key)
        async with self._get_lock():
            if self._get_from_pool(pool, key) is not None:
                return False
            self._put_in_pool(pool, max_cap, key, value, ttl_seconds=ttl_seconds)
            return True

    async def set_value(self, key: str, value: str, *, ttl_seconds: int) -> None:
        pool, max_cap = self._pool_for_key(key)
        async with self._get_lock():
            self._put_in_pool(pool, max_cap, key, value, ttl_seconds=ttl_seconds)

    async def get_value(self, key: str) -> str | None:
        pool, _ = self._pool_for_key(key)
        async with self._get_lock():
            return self._get_from_pool(pool, key)

    async def incr_with_ttl(self, key: str, *, ttl_seconds: int) -> int:
        async with self._get_lock():
            raw = self._get_from_pool(self._counters, key)
            next_val = (int(raw) if raw is not None else 0) + 1
            self._put_in_pool(self._counters, self._max_counters, key, str(next_val), ttl_seconds=ttl_seconds)
            return next_val

    async def charge_once(self, counter_key: str, marker_key: str, *, ttl_seconds: int) -> tuple[int, bool]:
        """在当前事件循环异步锁内完成幂等判重 + 计数器递增 + 标记写入（双池互不挤出）。"""
        async with self._get_lock():
            existing = self._get_from_pool(self._markers, marker_key)
            if existing is not None:
                if existing in ("", "0"):
                    cur = self._get_from_pool(self._counters, counter_key)
                    return (int(cur) if cur is not None else 0), False
                return int(existing), False
            raw_cnt = self._get_from_pool(self._counters, counter_key)
            next_val = (int(raw_cnt) if raw_cnt is not None else 0) + 1
            self._put_in_pool(self._counters, self._max_counters, counter_key, str(next_val), ttl_seconds=ttl_seconds)
            self._put_in_pool(self._markers, self._max_markers, marker_key, str(next_val), ttl_seconds=ttl_seconds)
            return next_val, True


class RedisQuotaStoreAdapter:
    """`redis.asyncio.Redis` 兼容对象的薄适配器，支持单步 Lua 原子扣减，不直接引入强依赖。"""

    def __init__(self, redis_client: Any) -> None:
        self._redis = redis_client

    async def set_if_absent(self, key: str, value: str, *, ttl_seconds: int) -> bool:
        ok = await self._redis.set(key, value, nx=True, ex=max(1, int(ttl_seconds)))
        return bool(ok)

    async def set_value(self, key: str, value: str, *, ttl_seconds: int) -> None:
        await self._redis.set(key, value, ex=max(1, int(ttl_seconds)))

    async def get_value(self, key: str) -> str | None:
        raw = await self._redis.get(key)
        if raw is None:
            return None
        if isinstance(raw, bytes):
            return raw.decode("utf-8")
        return str(raw)

    async def incr_with_ttl(self, key: str, *, ttl_seconds: int) -> int:
        pipe = self._redis.pipeline(transaction=True)
        pipe.incr(key)
        pipe.expire(key, max(1, int(ttl_seconds)))
        results = await pipe.execute()
        return int(results[0])

    async def charge_once(self, counter_key: str, marker_key: str, *, ttl_seconds: int) -> tuple[int, bool]:
        """通过单条 Lua 脚本执行原子幂等配额扣减。"""
        eff_ttl = max(1, int(ttl_seconds))
        eval_fn = getattr(self._redis, "eval", None)
        if callable(eval_fn):
            res = await eval_fn(_LUA_CHARGE_ONCE, 2, counter_key, marker_key, str(eff_ttl))
            if isinstance(res, (list, tuple)) and len(res) >= 2:
                return int(res[0]), bool(int(res[1]))
        first_time = await self.set_if_absent(marker_key, "0", ttl_seconds=eff_ttl)
        if not first_time:
            stored = await self.get_value(marker_key)
            cnt = int(stored) if stored not in (None, "", "0") else 0
            if cnt == 0:
                cur = await self.get_value(counter_key)
                cnt = int(cur) if cur is not None else 0
            return cnt, False
        cnt = await self.incr_with_ttl(counter_key, ttl_seconds=eff_ttl)
        await self.set_value(marker_key, str(cnt), ttl_seconds=eff_ttl)
        return cnt, True


class DailyTurnQuotaGuard:
    """按「用户 × 指定时区自然日」执行幂等批次配额拦截；支持 `fail_open`/`fail_closed` 故障策略。"""

    def __init__(
        self,
        store: AsyncQuotaStore,
        *,
        daily_limit: int,
        timezone_name: str = "Asia/Shanghai",
        key_prefix: str = "agent",
        ttl_seconds: int = _DEFAULT_COUNTER_TTL_SECONDS,
        preserve_first_over_on_replay: bool = False,
        failure_policy: Literal["fail_open", "fail_closed"] = "fail_open",
    ) -> None:
        self._store = store
        self._daily_limit = int(daily_limit)
        self._tz = ZoneInfo(timezone_name)
        self._key_prefix = key_prefix.strip(":") or "agent"
        self._ttl_seconds = max(60, int(ttl_seconds))
        self._preserve_first_over_on_replay = bool(preserve_first_over_on_replay)
        self.failure_policy: Literal["fail_open", "fail_closed"] = failure_policy

    def counter_key(self, user_id: str, now: datetime | None = None) -> str:
        """生成自然日计数键（含 Redis Cluster `{user_id}` hash tag）。"""
        current = now.astimezone(self._tz) if now is not None else datetime.now(self._tz)
        return f"{self._key_prefix}:daily_turns:{{{user_id}}}:{current.date().isoformat()}"

    def marker_key(self, charge_id: str, *, user_id: str | None = None) -> str:
        """生成幂等去重标记键；提供 `user_id` 时使用 `{user_id}` hash tag 与计数键同槽。"""
        if user_id is not None:
            return f"{self._key_prefix}:turn_charged:{{{user_id}}}:{charge_id}"
        return f"{self._key_prefix}:turn_charged:{charge_id}"

    async def charge(
        self,
        user_id: str,
        *,
        charge_id: str | None = None,
        now: datetime | None = None,
        failure_policy: Literal["fail_open", "fail_closed"] | None = None,
    ) -> QuotaDecision:
        """对单次受理工单批次扣减配额；`fail_closed` 时存储异常向上抛出供上层真实阻断。"""
        limit = self._daily_limit
        if limit <= 0:
            return QuotaDecision(over=False, count=0, limit=0, first_over=False)

        eff_policy: Literal["fail_open", "fail_closed"] = (
            failure_policy if failure_policy is not None else self.failure_policy
        )
        uid = str(user_id)
        c_key = self.counter_key(uid, now)
        try:
            if charge_id is not None:
                m_key = self.marker_key(charge_id, user_id=uid)
                count, is_new = await self._store.charge_once(c_key, m_key, ttl_seconds=self._ttl_seconds)
                return QuotaDecision(
                    over=count > limit,
                    count=count,
                    limit=limit,
                    first_over=bool((is_new or self._preserve_first_over_on_replay) and count == limit + 1),
                )
            count = await self._store.incr_with_ttl(c_key, ttl_seconds=self._ttl_seconds)
        except Exception:
            if eff_policy == "fail_closed":
                logger.warning("[gateway_admission] 每日对话配额存储异常，按 fail_closed 向上抛出", exc_info=True)
                raise
            logger.warning("[gateway_admission] 每日对话配额存储异常，Fail-Open 放行", exc_info=True)
            return QuotaDecision(over=False, count=0, limit=limit, first_over=False)

        return QuotaDecision(
            over=count > limit,
            count=count,
            limit=limit,
            first_over=(count == limit + 1),
        )


class LoopAwareConcurrencyGate:
    """跨事件循环安全的进程级并发轮次闸：满额排队可取消，测试切换循环不会报 loop 不一致。"""

    def __init__(self, *, max_concurrent: int) -> None:
        self._max_concurrent = int(max_concurrent)
        self._lock = threading.Lock()
        self._semaphores: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        with self._lock:
            sem = self._semaphores.get(loop)
            if sem is None:
                sem = asyncio.Semaphore(self._max_concurrent)
                self._semaphores[loop] = sem
            for stale in [lp for lp in list(self._semaphores) if lp.is_closed()]:
                self._semaphores.pop(stale, None)
            return sem

    @contextlib.asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        """获取一个并发执行名额；`max_concurrent <= 0` 时直接放行不限制。"""
        if self._max_concurrent <= 0:
            yield
            return
        sem = self._get_semaphore()
        if sem.locked():
            logger.info("[gateway_admission] 全局并发轮次已达上限 %d，排队等待名额", self._max_concurrent)
        async with sem:
            yield
