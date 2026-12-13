"""常驻网关准入控制：幂等用户级自然日配额闸与跨事件循环安全全局并发闸。"""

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
from typing import Any, Protocol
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


class InMemoryQuotaStore:
    """零依赖异步内存配额存储，支持单调时钟 TTL、LRU 有界淘汰与并发安全原子扣减。"""

    def __init__(
        self,
        *,
        max_entries: int = 10_000,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._clock = clock or time.monotonic
        self._lock = asyncio.Lock()
        self._data: OrderedDict[str, tuple[str, float]] = OrderedDict()

    def _get_live(self, key: str) -> str | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if self._clock() >= expires_at:
            self._data.pop(key, None)
            return None
        self._data.move_to_end(key)
        return value

    def _put_live(self, key: str, value: str, *, ttl_seconds: int) -> None:
        self._data[key] = (value, self._clock() + max(1, int(ttl_seconds)))
        self._data.move_to_end(key)
        while len(self._data) > self._max_entries:
            self._data.popitem(last=False)

    async def set_if_absent(self, key: str, value: str, *, ttl_seconds: int) -> bool:
        async with self._lock:
            if self._get_live(key) is not None:
                return False
            self._put_live(key, value, ttl_seconds=ttl_seconds)
            return True

    async def set_value(self, key: str, value: str, *, ttl_seconds: int) -> None:
        async with self._lock:
            self._put_live(key, value, ttl_seconds=ttl_seconds)

    async def get_value(self, key: str) -> str | None:
        async with self._lock:
            return self._get_live(key)

    async def incr_with_ttl(self, key: str, *, ttl_seconds: int) -> int:
        async with self._lock:
            raw = self._get_live(key)
            next_val = (int(raw) if raw is not None else 0) + 1
            self._put_live(key, str(next_val), ttl_seconds=ttl_seconds)
            return next_val

    async def charge_once(self, counter_key: str, marker_key: str, *, ttl_seconds: int) -> tuple[int, bool]:
        """在单把异步锁内完成幂等判重 + 递增 + 标记写入，消除并发双计。"""
        async with self._lock:
            existing = self._get_live(marker_key)
            if existing is not None:
                if existing in ("", "0"):
                    cur = self._get_live(counter_key)
                    return (int(cur) if cur is not None else 0), False
                return int(existing), False
            raw_cnt = self._get_live(counter_key)
            next_val = (int(raw_cnt) if raw_cnt is not None else 0) + 1
            self._put_live(counter_key, str(next_val), ttl_seconds=ttl_seconds)
            self._put_live(marker_key, str(next_val), ttl_seconds=ttl_seconds)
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
    """按「用户 × 指定时区自然日」执行幂等批次配额拦截；存储故障时 100% Fail-Open 放行。"""

    def __init__(
        self,
        store: AsyncQuotaStore,
        *,
        daily_limit: int,
        timezone_name: str = "Asia/Shanghai",
        key_prefix: str = "agent",
        ttl_seconds: int = _DEFAULT_COUNTER_TTL_SECONDS,
    ) -> None:
        self._store = store
        self._daily_limit = int(daily_limit)
        self._tz = ZoneInfo(timezone_name)
        self._key_prefix = key_prefix.strip(":") or "agent"
        self._ttl_seconds = max(60, int(ttl_seconds))

    def counter_key(self, user_id: str, now: datetime | None = None) -> str:
        """生成自然日计数键。"""
        current = now.astimezone(self._tz) if now is not None else datetime.now(self._tz)
        return f"{self._key_prefix}:daily_turns:{user_id}:{current.date().isoformat()}"

    def marker_key(self, charge_id: str) -> str:
        """生成幂等去重标记键。"""
        return f"{self._key_prefix}:turn_charged:{charge_id}"

    async def charge(
        self,
        user_id: str,
        *,
        charge_id: str | None = None,
        now: datetime | None = None,
    ) -> QuotaDecision:
        """对单次受理工单批次扣减配额；`daily_limit <= 0` 不限流；`charge_id` 幂等防重放多扣。"""
        limit = self._daily_limit
        if limit <= 0:
            return QuotaDecision(over=False, count=0, limit=0, first_over=False)

        c_key = self.counter_key(str(user_id), now)
        try:
            if charge_id is not None:
                m_key = self.marker_key(charge_id)
                charge_once_fn = getattr(self._store, "charge_once", None)
                if callable(charge_once_fn):
                    count, is_new = await charge_once_fn(c_key, m_key, ttl_seconds=self._ttl_seconds)
                    return QuotaDecision(
                        over=count > limit,
                        count=count,
                        limit=limit,
                        first_over=bool(is_new and count == limit + 1),
                    )
                first_time = await self._store.set_if_absent(m_key, "0", ttl_seconds=self._ttl_seconds)
                if not first_time:
                    stored = await self._store.get_value(m_key)
                    count = int(stored) if stored not in (None, "", "0") else 0
                    if count == 0:
                        current = await self._store.get_value(c_key)
                        count = int(current) if current is not None else 0
                    return QuotaDecision(
                        over=count > limit,
                        count=count,
                        limit=limit,
                        first_over=False,
                    )
            count = await self._store.incr_with_ttl(c_key, ttl_seconds=self._ttl_seconds)
            if charge_id is not None:
                await self._store.set_value(self.marker_key(charge_id), str(count), ttl_seconds=self._ttl_seconds)
        except Exception:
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
            # 仅清理已关闭的历史事件循环，绝不误删其他存活事件循环正在使用的信号量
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
