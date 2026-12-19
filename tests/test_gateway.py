"""[gateway] 准入配额、并发闸、在途登记、单调水位线、去抖批处理与心跳测试。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any

import pytest

from tidaltolabs.agent_plugins.gateway import (
    DailyTurnQuotaGuard,
    DebounceBatch,
    InFlightRegistry,
    InMemoryQuotaStore,
    LoopAwareConcurrencyGate,
    MonotonicWatermarkStore,
    RedisQuotaStoreAdapter,
    SessionDebounceBatcher,
    TurnClaimHeartbeat,
)


class _BrokenStore:
    async def set_if_absent(self, key: str, value: str, *, ttl_seconds: int) -> bool:
        raise ConnectionError("redis down")

    async def set_value(self, key: str, value: str, *, ttl_seconds: int) -> None:
        raise ConnectionError("redis down")

    async def get_value(self, key: str) -> str | None:
        raise ConnectionError("redis down")

    async def incr_with_ttl(self, key: str, *, ttl_seconds: int) -> int:
        raise ConnectionError("redis down")

    async def charge_once(self, counter_key: str, marker_key: str, *, ttl_seconds: int) -> tuple[int, bool]:
        raise ConnectionError("redis down")


class _FakePipeline:
    def __init__(self, backend: dict[str, str]) -> None:
        self._backend = backend
        self._ops: list[tuple[str, str]] = []

    def incr(self, key: str) -> None:
        self._ops.append(("incr", key))

    def expire(self, key: str, _ttl: int) -> None:
        self._ops.append(("expire", key))

    async def execute(self) -> list[Any]:
        out: list[Any] = []
        for op, key in self._ops:
            if op == "incr":
                val = int(self._backend.get(key, "0")) + 1
                self._backend[key] = str(val)
                out.append(val)
            else:
                out.append(True)
        return out


class _FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value.encode("utf-8") if value == "bytes" else value
        return True

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    def pipeline(self, *, transaction: bool = True) -> _FakePipeline:
        assert transaction
        return _FakePipeline(self.data)


@pytest.mark.asyncio
async def test_daily_quota_idempotent_first_over_cross_day_and_fail_open() -> None:
    store = InMemoryQuotaStore()
    guard = DailyTurnQuotaGuard(store, daily_limit=2)
    day1 = datetime(2026, 12, 13, 15, 0, tzinfo=timezone.utc)
    day2 = datetime(2026, 12, 13, 16, 1, tzinfo=timezone.utc)  # 北京时间跨日

    d1 = await guard.charge("u1", charge_id="m1", now=day1)
    assert (d1.over, d1.count, d1.first_over) == (False, 1, False)
    # 同 charge_id 重放不扣第二次
    d1_replay = await guard.charge("u1", charge_id="m1", now=day1)
    assert (d1_replay.over, d1_replay.count, d1_replay.first_over) == (False, 1, False)

    d2 = await guard.charge("u1", charge_id="m2", now=day1)
    assert (d2.over, d2.count, d2.first_over) == (False, 2, False)

    # 第三次首次超限：first_over=True；同 charge_id 幂等重放不再误报 first_over=True 防重复轰炸
    d3 = await guard.charge("u1", charge_id="m3", now=day1)
    assert (d3.over, d3.count, d3.first_over) == (True, 3, True)
    d3_replay = await guard.charge("u1", charge_id="m3", now=day1)
    assert (d3_replay.over, d3_replay.count, d3_replay.first_over) == (True, 3, False)

    # 第四次超限：first_over=False
    d4 = await guard.charge("u1", charge_id="m4", now=day1)
    assert (d4.over, d4.count, d4.first_over) == (True, 4, False)

    # 北京时间跨自然日清零
    d_next = await guard.charge("u1", charge_id="m5", now=day2)
    assert (d_next.over, d_next.count, d_next.first_over) == (False, 1, False)

    # Redis Cluster 同槽 hash tag 校验与占位 "0"（并发写入尚未回写）降级读取计数器而不重扣
    assert "{u1}" in guard.counter_key("u1", day2)
    assert "{u1}" in guard.marker_key("m_crash", user_id="u1")
    await store.set_if_absent(guard.marker_key("m_crash", user_id="u1"), "0", ttl_seconds=60)
    d_crash = await guard.charge("u1", charge_id="m_crash", now=day2)
    assert d_crash.count == 1

    # limit <= 0 不限制
    unlimited = DailyTurnQuotaGuard(store, daily_limit=0)
    assert (await unlimited.charge("u1")).over is False

    # Fail-Open
    broken = DailyTurnQuotaGuard(_BrokenStore(), daily_limit=1)
    res_broken = await broken.charge("u1", charge_id="x")
    assert res_broken.over is False

    # Redis 适配器兼容路径
    redis_adapter = RedisQuotaStoreAdapter(_FakeRedis())
    redis_guard = DailyTurnQuotaGuard(redis_adapter, daily_limit=1)
    assert (await redis_guard.charge("u2", charge_id="r1")).count == 1
    assert await redis_adapter.set_if_absent("k", "v", ttl_seconds=10) is True
    assert await redis_adapter.set_if_absent("k", "v", ttl_seconds=10) is False
    await redis_adapter.set_value("k2", "bytes", ttl_seconds=10)
    assert await redis_adapter.get_value("k2") == "bytes"


@pytest.mark.asyncio
async def test_loop_aware_concurrency_gate() -> None:
    gate = LoopAwareConcurrencyGate(max_concurrent=1)
    timeline: list[str] = []

    async def worker(name: str, hold: float) -> None:
        async with gate.slot():
            timeline.append(f"enter:{name}")
            await asyncio.sleep(hold)
            timeline.append(f"exit:{name}")

    await asyncio.gather(worker("a", 0.03), worker("b", 0.01))
    assert timeline[:2] == ["enter:a", "exit:a"]
    assert timeline[2:] == ["enter:b", "exit:b"]

    gate_unbounded = LoopAwareConcurrencyGate(max_concurrent=0)
    async with gate_unbounded.slot():
        pass


def test_in_flight_registry_and_monotonic_watermarks() -> None:
    now = 10.0
    reg = InFlightRegistry(stale_after_seconds=5.0, clock=lambda: now)
    reg.mark("e1", "e2")
    assert reg.is_in_flight("e1") is True
    assert reg.active_count() == 2

    reg.release("e1")
    assert reg.is_in_flight("e1") is False

    now += 6.0
    assert reg.is_in_flight("e2") is False
    assert reg.prune_stale() == 1

    wm: MonotonicWatermarkStore[int] = MonotonicWatermarkStore(max_entries=2)
    wm.record("s1", 10)
    wm.record("s1", 5)  # 不回退
    assert wm.get("s1") == 10
    wm.record("s1", 20)
    assert wm.get("s1") == 20
    wm.record("s2", 1)
    wm.record("s1", 25)  # 刷新 s1 顺序，使 s2 成为最久未使用的条目
    wm.record("s3", 1)
    assert len(wm) == 2
    assert wm.get("s2") is None
    assert wm.get("s1") == 25
    wm.record("s1", None, reset_if_unknown=True)
    assert wm.get("s1") is None
    wm.clear()
    assert len(wm) == 0


@pytest.mark.asyncio
async def test_session_debounce_batcher_and_drain() -> None:
    handled: list[DebounceBatch[str]] = []
    acked: list[tuple[str, ...]] = []
    in_flight = InFlightRegistry()
    fail_next = False

    async def handle(batch: DebounceBatch[str]) -> None:
        if fail_next:
            raise RuntimeError("boom")
        handled.append(batch)

    async def ack(entry_ids: Any) -> None:
        acked.append(tuple(entry_ids))

    batcher: SessionDebounceBatcher[str] = SessionDebounceBatcher(
        handler=handle,
        ack_fn=ack,
        delay_resolver=lambda s: asyncio.sleep(0, result=0.05 if s == "slow" else 0.0),
        in_flight=in_flight,
    )
    await batcher.schedule("fast", "m1", entry_id="e1")
    await asyncio.sleep(0.02)
    assert len(handled) == 1
    assert handled[0].items == ["m1"]
    assert acked == [("e1",)]
    assert in_flight.is_in_flight("e1") is False

    # 同会话合并两条后 drain 立即消化不等完整窗口
    await batcher.schedule("slow", "m2", entry_id="e2")
    await batcher.schedule("slow", "m3", entry_id="e3")
    assert batcher.pending_sessions() == 1
    drained = await batcher.drain(timeout_seconds=1.0)
    assert drained == 1
    assert handled[-1].items == ["m2", "m3"]
    assert acked[-1] == ("e2", "e3")
    assert in_flight.is_in_flight("e2") is False

    # 失败路径绝不 ACK 但仍释放 in_flight
    fail_next = True
    await batcher.schedule("slow", "m4", entry_id="e4")
    await batcher.drain(timeout_seconds=1.0)
    assert acked[-1] == ("e2", "e3")
    assert in_flight.is_in_flight("e4") is False


@pytest.mark.asyncio
async def test_turn_claim_heartbeat() -> None:
    with pytest.raises(ValueError):
        TurnClaimHeartbeat(
            try_claim_fn=lambda _: asyncio.sleep(0, result=True),
            renew_fn=lambda _: asyncio.sleep(0),
            release_fn=lambda _: asyncio.sleep(0),
            heartbeat_interval_seconds=10.0,
            stale_after_seconds=25.0,
        )

    claimed_keys: set[str] = set()
    renews = 0

    async def try_claim(k: str) -> bool:
        if k in claimed_keys:
            return False
        claimed_keys.add(k)
        return True

    async def renew(_k: str) -> None:
        nonlocal renews
        renews += 1
        if renews == 1:
            raise RuntimeError("transient db hiccup")

    async def release(k: str) -> None:
        claimed_keys.discard(k)

    hb = TurnClaimHeartbeat(
        try_claim_fn=try_claim,
        renew_fn=renew,
        release_fn=release,
        heartbeat_interval_seconds=0.015,
        stale_after_seconds=0.06,
    )
    async with hb.hold("conv1") as ok:
        assert ok is True
        assert "conv1" in hb.held_claims
        async with hb.hold("conv1") as ok2:
            assert ok2 is False
        await asyncio.sleep(0.05)
    assert renews >= 2
    assert "conv1" not in claimed_keys
    assert hb.held_claims == frozenset()

    # 测试 release_all 兜底交还
    await try_claim("conv2")
    hb._held.add("conv2")
    assert await hb.release_all() == 1
    assert "conv2" not in claimed_keys


def test_in_flight_registry_mark_at_and_watermark_helpers() -> None:
    """校验 InFlightRegistry.mark(at=...) 确定性陈旧检测与 MonotonicWatermarkStore 键视图助手。"""
    reg = InFlightRegistry(stale_after_seconds=10.0, clock=lambda: 100.0)
    reg.mark("e_old", at=80.0)
    reg.mark("e_fresh", at=95.0)
    assert reg.is_in_flight("e_old") is False
    assert reg.is_in_flight("e_fresh") is True
    assert reg.prune_stale() == 1
    assert reg.snapshot() == {"e_fresh": 95.0}

    uid1 = uuid.uuid4()
    wm: MonotonicWatermarkStore[int] = MonotonicWatermarkStore()
    wm.record(uid1, 10)
    assert uid1 in wm
    assert wm.keys() == [uid1]
    assert wm.items() == [(uid1, 10)]


def test_bounded_ttl_cache_control_plane_rc2() -> None:
    """验证 BoundedTtlCache 热配置、_UNSET 区分 None、显式过期清理、高压保护热会话驱逐与统计快照。"""
    from tidaltolabs.agent_plugins.gateway.cache import BoundedTtlCache

    now = 100.0
    ratio_val: float | None = 0.92
    cache: BoundedTtlCache[str, int] = BoundedTtlCache(
        max_entries=5,
        ttl_seconds=10.0,
        high_memory_ratio=0.85,
        memory_ratio_reader=lambda: ratio_val,
        clock=lambda: now,
    )
    assert cache.max_entries == 5
    assert cache.ttl_seconds == 10.0
    assert cache.high_memory_ratio == 0.85
    assert cache.memory_check_interval_seconds == 0.0

    # 先禁用压力检测插入 5 条
    cache.configure(high_memory_ratio=None)
    assert cache.high_memory_ratio is None
    for i in range(5):
        cache.set(f"k{i}", i)
    assert "k0" in cache
    assert cache.stats() == {"size": 5, "max_entries": 5}

    # 未传 high_memory_ratio 时应保留 None（不被重置）
    cache.configure(max_entries=4, ttl_seconds=20.0)
    assert cache.high_memory_ratio is None
    assert cache.max_entries == 4
    assert cache.ttl_seconds == 20.0
    assert "k0" not in cache
    assert cache.snapshot() == {"k1": 1, "k2": 2, "k3": 3, "k4": 4}

    # 重新开启高压检测，保护最近访问的 2 个热会话
    cache.configure(high_memory_ratio=0.85)
    evicted = cache.evict_under_pressure(ratio=0.9, batch_size=3, protect_recent=2)
    assert evicted == 2
    assert list(cache.snapshot().keys()) == ["k3", "k4"]

    # 显式过期清理
    now = 125.0
    assert cache.evict_expired() == 2
    assert cache.stats()["size"] == 0

    # 验证 sliding_ttl 命中自动续期与 include_expired / threshold_ratio
    t = 200.0
    sc: BoundedTtlCache[str, int] = BoundedTtlCache(
        max_entries=5,
        ttl_seconds=10.0,
        high_memory_ratio=0.95,
        sliding_ttl=True,
        clock=lambda: t,
    )
    assert sc.sliding_ttl is True
    sc.set("a", 1)
    t = 208.0
    assert sc.get("a") == 1  # 续期至 218.0
    t = 215.0
    assert sc.get("a") == 1  # 仍有效并续期至 225.0
    sc.configure(sliding_ttl=False)
    assert sc.sliding_ttl is False
    sc.set("b", 2, ttl_seconds=1.0)
    sc.set("c", 3, ttl_seconds=50.0)
    t = 217.0
    # include_expired=False 时仅计入高压 LRU 驱逐数（不触发过期清理），且 threshold_ratio 覆盖默认 0.95
    # 当前 LRU 序为 ["a"(未过期), "b"(已过期), "c"(未过期)]，故弹出最旧活跃 "a"，保留 "b" 与 "c"
    assert sc.evict_under_pressure(ratio=0.8, threshold_ratio=0.75, batch_size=1, include_expired=False) == 1
    assert "a" not in sc._entries and "b" in sc._entries and "c" in sc._entries
    # 低于 threshold_ratio 时不触发驱逐且不清理已过期条目
    assert sc.evict_under_pressure(ratio=0.5, threshold_ratio=0.75, include_expired=False) == 0
    assert "b" in sc._entries
    # protect_recent 保护最近条目
    assert (
        sc.evict_under_pressure(
            ratio=0.99,
            threshold_ratio=0.75,
            protect_recent=1,
            batch_size=5,
            include_expired=False,
        )
        == 1
    )
    assert "c" in sc._entries and "b" not in sc._entries
    # sliding_ttl=False 后命中不再续期
    sc.set("d", 4)
    t = 223.0
    assert sc.get("d") == 4
    t = 228.0
    assert sc.get("d") is None
    # ttl_seconds == 0 时 sliding_ttl=True 不应把永不过期条目改为立即过期
    sc_zero: BoundedTtlCache[str, int] = BoundedTtlCache(
        max_entries=5,
        ttl_seconds=0.0,
        sliding_ttl=True,
        clock=lambda: t,
    )
    sc_zero.set("z", 99)
    t = 9999.0
    assert sc_zero.get("z") == 99
