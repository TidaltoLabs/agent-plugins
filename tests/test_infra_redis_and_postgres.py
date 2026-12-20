"""M33e 真实基础设施集成测试：真 Redis 7（Lua 原子配额/HITL 竞态）与真 PostgreSQL 16（方言分块执行）。"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import Sequence
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, cast

import pytest
from tidaltolabs.agent_core import AgentContext, HitlResolution, ModeSpec, TurnInput
from tidaltolabs.agent_core.hooks import RouteDirectAnswer, RouteDispatchAsync
from tidaltolabs.agent_protocol import HitlRequestPayload
from tidaltolabs.agent_runtime.hitl_store import HitlDraft, RedisHitlDraftStore

from tidaltolabs.agent_plugins.excel import KeyPrefixChunkConfig
from tidaltolabs.agent_plugins.excel.chunker import (
    ChainedChunkStrategy,
    ChunkExecutionStats,
    DateRangeChunkStrategy,
    KeyPrefixBucketChunkStrategy,
    prepare_export_sql,
    stream_chunked_export_rows,
)
from tidaltolabs.agent_plugins.excel.dialects import PostgresDialectAdapter
from tidaltolabs.agent_plugins.gateway.admission import DailyTurnQuotaGuard, RedisQuotaStoreAdapter
from tidaltolabs.agent_plugins.hitl_confirm import HitlConfirmConfig, HitlPolicyConfig, MultiRoundHitlConfirmHook

pytestmark = pytest.mark.infra


def _get_redis_url() -> str:
    """读取 `TEST_REDIS_URL`；未配置时跳过真实 Redis 测试。"""
    url = os.environ.get("TEST_REDIS_URL", "").strip()
    if not url:
        pytest.skip("未配置 TEST_REDIS_URL，跳过真 Redis 7 集成测试")
    return url


def _get_postgres_dsn() -> str:
    """读取 `TEST_POSTGRES_URL` 并兼容剥离 `+asyncpg` 驱动前缀；未配置时跳过真实 PG 测试。"""
    raw = os.environ.get("TEST_POSTGRES_URL", "").strip()
    if not raw:
        pytest.skip("未配置 TEST_POSTGRES_URL，跳过真 PostgreSQL 16 集成测试")
    if raw.startswith("postgresql+asyncpg://"):
        return "postgresql://" + raw[len("postgresql+asyncpg://") :]
    if raw.startswith("postgres+asyncpg://"):
        return "postgres://" + raw[len("postgres+asyncpg://") :]
    return raw


async def _cleanup_redis_prefix(client: Any, prefix: str) -> None:
    """清理测试写入的随机前缀 Redis 键，避免污染共享实例。"""
    keys: list[bytes | str] = []
    async for key in client.scan_iter(match=f"{prefix}*"):
        keys.append(key)
    if keys:
        await client.delete(*keys)


class _AsyncBarrier:
    """兼容 Python 3.10 的异步栅栏，用于对齐并发协程起跑时刻。"""

    def __init__(self, parties: int) -> None:
        self._parties = parties
        self._arrived = 0
        self._event = asyncio.Event()

    async def wait(self) -> None:
        self._arrived += 1
        if self._arrived >= self._parties:
            self._event.set()
        await asyncio.wait_for(self._event.wait(), timeout=10.0)


def _make_ctx(user_id: str = "u_owner", conversation_uid: str = "conv_1", mode: str = "data") -> AgentContext:
    """构造最小化 `AgentContext` 供 `MultiRoundHitlConfirmHook` 路由测试使用。"""
    return AgentContext(
        user_id=user_id,
        username=user_id,
        mode=mode,
        principal=None,
        conversation_uid=conversation_uid,
        run_id=f"run_{uuid.uuid4().hex[:8]}",
        llm=cast(Any, None),
    )


@pytest.mark.infra
@pytest.mark.asyncio
async def test_infra_redis_quota_lua_concurrency_idempotency_and_isolation() -> None:
    """验证真 Redis 7 上 `RedisQuotaStoreAdapter` Lua 原子扣减：并发超额拦截、幂等重放不双扣与多用户/日隔离。"""
    url = _get_redis_url()
    import redis.asyncio as aioredis  # type: ignore[import-not-found]

    prefix = f"m33e_quota_{uuid.uuid4().hex[:10]}"
    client = aioredis.from_url(url, decode_responses=False)
    try:
        assert await client.ping() is True
        store = RedisQuotaStoreAdapter(client)
        guard = DailyTurnQuotaGuard(
            store,
            daily_limit=3,
            timezone_name="Asia/Shanghai",
            key_prefix=prefix,
            ttl_seconds=3600,
        )
        day1 = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)
        day2 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)

        # 1. 并发超额拦截：10 并发打配额 3，精确仅 3 个放行、7 个 over=True、1 个 first_over=True
        barrier = _AsyncBarrier(10)

        async def _hit_quota(idx: int) -> Any:
            await barrier.wait()
            return await guard.charge("user_a", charge_id=f"turn_a_{idx}", now=day1)

        decisions = await asyncio.gather(*(_hit_quota(i) for i in range(10)))
        allowed = [d for d in decisions if not d.over]
        blocked = [d for d in decisions if d.over]
        first_over = [d for d in decisions if d.first_over]

        assert len(allowed) == 3
        assert len(blocked) == 7
        assert len(first_over) == 1
        assert first_over[0].count == 4
        assert sorted(d.count for d in decisions) == list(range(1, 11))

        c_key_a = guard.counter_key("user_a", day1)
        assert await client.get(c_key_a) == b"10"
        ttl_a = await client.ttl(c_key_a)
        assert 0 < ttl_a <= 3600

        # 2. 幂等键重放不双扣：同一 charge_id 并发重放 6 次仍仅计 1 次
        first_b = await guard.charge("user_b", charge_id="idem_b_1", now=day1)
        assert first_b.over is False and first_b.count == 1 and first_b.first_over is False

        replay_barrier = _AsyncBarrier(6)

        async def _replay_b() -> Any:
            await replay_barrier.wait()
            return await guard.charge("user_b", charge_id="idem_b_1", now=day1)

        replays = await asyncio.gather(*(_replay_b() for _ in range(6)))
        assert all(not r.over and r.count == 1 and not r.first_over for r in replays)
        assert await client.get(guard.counter_key("user_b", day1)) == b"1"

        # 直接验证 charge_once 首次/重放布尔标记
        cnt1, is_new1 = await store.charge_once(
            guard.counter_key("user_direct", day1),
            guard.marker_key("direct_1", user_id="user_direct"),
            ttl_seconds=120,
        )
        cnt2, is_new2 = await store.charge_once(
            guard.counter_key("user_direct", day1),
            guard.marker_key("direct_1", user_id="user_direct"),
            ttl_seconds=120,
        )
        assert (cnt1, is_new1) == (1, True)
        assert (cnt2, is_new2) == (1, False)

        # 3. 多用户与自然日配额隔离
        dec_c_d1 = await guard.charge("user_c", charge_id="turn_c_1", now=day1)
        dec_b_d2 = await guard.charge("user_b", charge_id="turn_b_d2_1", now=day2)
        assert dec_c_d1.count == 1 and dec_c_d1.over is False
        assert dec_b_d2.count == 1 and dec_b_d2.over is False
        assert await client.get(guard.counter_key("user_a", day1)) == b"10"
        assert await client.get(guard.counter_key("user_b", day1)) == b"1"
    finally:
        await _cleanup_redis_prefix(client, prefix)
        await client.aclose()


@pytest.mark.infra
@pytest.mark.asyncio
async def test_infra_redis_hitl_lua_concurrency_ttl_and_ownership() -> None:
    """验证真 Redis 7 上 `RedisHitlDraftStore` 5-ARGV Lua 与 `MultiRoundHitlConfirmHook` 并发竞态、TTL 与属主隔离。"""
    url = _get_redis_url()
    import redis.asyncio as aioredis

    prefix = f"m33e_hitl_{uuid.uuid4().hex[:10]}:"
    client = aioredis.from_url(url, decode_responses=False)
    try:
        assert await client.ping() is True
        store = RedisHitlDraftStore(client, key_prefix=prefix, use_hash_tag=True)
        hook = MultiRoundHitlConfirmHook(
            HitlConfirmConfig(
                tool_names=("delegate_deep_report",),
                task_kind="deep_report",
                draft_store=store,
                request_builder=lambda d, _c: HitlRequestPayload(
                    request_id=d.draft_id,
                    kind="approval",
                    prompt="请确认执行深度报告",
                ),
                policy=HitlPolicyConfig(max_revisions=2, ttl_seconds=60),
            )
        )
        mode = ModeSpec(name="data", system_prompt="sys")
        owner_ctx = _make_ctx(user_id="u_owner", conversation_uid="conv_1", mode="data")

        # 1. 保存已达 max_revisions=2 的草案，验证 60s TTL 下拒绝修订不丢草案且不续命
        draft_id = f"hitl_deep_report_{uuid.uuid4().hex[:12]}"
        redis_key = f"{prefix}{{{draft_id}}}"
        saved = await store.save(
            HitlDraft(
                draft_id=draft_id,
                task_kind="deep_report",
                tool_name="delegate_deep_report",
                user_id="u_owner",
                conversation_uid="conv_1",
                mode="data",
                round_num=2,
                max_revisions=2,
                title="季度经营报告",
                public_args={"topic": "营收分析"},
                protected_payload={"sql": "SELECT secret_col FROM finance"},
            ),
            ttl_seconds=60,
        )
        assert saved.draft_id == draft_id
        # 显式压低剩余 TTL 为 25s，验证被拒绝的修订绝不会触发回写或续命回 60s
        await client.expire(redis_key, 25)
        ttl_before = await client.ttl(redis_key)
        assert 1 <= ttl_before <= 25

        # 2. 属主隔离：错误 user_id / conversation_uid / mode 均被 5-ARGV Lua 拒绝且不删键
        assert await store.consume(draft_id, user_id="u_other", conversation_uid="conv_1", mode="data") is None
        assert await store.consume(draft_id, user_id="u_owner", conversation_uid="conv_other", mode="data") is None
        assert await store.consume(draft_id, user_id="u_owner", conversation_uid="conv_1", mode="other_mode") is None
        assert await store.get(draft_id) is not None

        intruder_verdict = await hook.route(
            TurnInput(
                message="",
                mode="data",
                hitl_resolution=HitlResolution(request_id=draft_id, action="confirm", approved=True),
            ),
            mode,
            _make_ctx(user_id="u_intruder", conversation_uid="conv_1", mode="data"),
        )
        assert isinstance(intruder_verdict, RouteDirectAnswer)
        assert "无权" in intruder_verdict.content
        assert await store.get(draft_id) is not None

        # 3. 属主撞 max_revisions=2：revise 与带 custom_input 的 confirm 均被拒绝且不续命 60s
        for res in (
            HitlResolution(request_id=draft_id, action="revise", custom_input="再加一章"),
            HitlResolution(request_id=draft_id, action="confirm", approved=True, custom_input="改标题"),
        ):
            v = await hook.route(TurnInput(message="", mode="data", hitl_resolution=res), mode, owner_ctx)
            assert isinstance(v, RouteDirectAnswer)
            assert "最大修订轮次上限" in v.content
        ttl_after_reject = await client.ttl(redis_key)
        assert 1 <= ttl_after_reject <= ttl_before
        assert await store.get(draft_id) is not None

        # 4. 并发 confirm + revise 撞 max_revisions 竞态：精确仅 1 个 confirm 派发成功，0 丢草案
        race_barrier = _AsyncBarrier(10)

        async def _race(idx: int) -> Any:
            await race_barrier.wait()
            if idx % 2 == 0:
                res = HitlResolution(
                    request_id=draft_id,
                    action="confirm",
                    approved=True,
                    payload={"sql": "DROP TABLE hacked"},
                )
            else:
                res = HitlResolution(request_id=draft_id, action="revise", custom_input=f"修改意见-{idx}")
            return await hook.route(TurnInput(message="", mode="data", hitl_resolution=res), mode, owner_ctx)

        verdicts = await asyncio.gather(*(_race(i) for i in range(10)))
        dispatches = [v for v in verdicts if isinstance(v, RouteDispatchAsync)]
        direct_replies = [v for v in verdicts if isinstance(v, RouteDirectAnswer)]
        assert len(dispatches) == 1
        assert len(direct_replies) == 9
        # 受保护字段不被前端篡改且不泄漏至 summary_payload
        assert dispatches[0].payload["sql"] == "SELECT secret_col FROM finance"
        assert "sql" not in (dispatches[0].summary_payload or {})
        assert await client.exists(redis_key) == 0

        # 5. 纯 Redis 5-ARGV Lua 原子一次性 CAS 并发验证 + 墙钟过期即删
        cas_id = f"hitl_deep_report_{uuid.uuid4().hex[:12]}"
        await store.save(
            HitlDraft(
                draft_id=cas_id,
                task_kind="deep_report",
                tool_name="delegate_deep_report",
                user_id="u_owner",
                conversation_uid="conv_1",
                mode="data",
            ),
            ttl_seconds=60,
        )
        cas_barrier = _AsyncBarrier(8)

        async def _cas_consume() -> HitlDraft | None:
            await cas_barrier.wait()
            return await store.consume(cas_id, user_id="u_owner", conversation_uid="conv_1", mode="data")

        cas_results = await asyncio.gather(*(_cas_consume() for _ in range(8)))
        assert sum(1 for r in cas_results if r is not None) == 1

        exp_id = f"hitl_deep_report_{uuid.uuid4().hex[:12]}"
        future_store = RedisHitlDraftStore(
            client,
            key_prefix=prefix,
            use_hash_tag=True,
            clock=lambda: time.time() + 120.0,
        )
        await store.save(
            HitlDraft(
                draft_id=exp_id,
                task_kind="deep_report",
                tool_name="delegate_deep_report",
                user_id="u_owner",
                conversation_uid="conv_1",
                mode="data",
            ),
            ttl_seconds=60,
        )
        assert await future_store.consume(exp_id, user_id="u_owner", conversation_uid="conv_1", mode="data") is None
        assert await client.exists(f"{prefix}{{{exp_id}}}") == 0
    finally:
        await _cleanup_redis_prefix(client, prefix)
        await client.aclose()


@pytest.mark.infra
@pytest.mark.asyncio
async def test_infra_postgres_dialect_chunker_and_exists_probe() -> None:
    """验证真 PostgreSQL 16 上 `PostgresDialectAdapter` 与 `excel/chunker.py` 的全链路分块与探测。"""
    dsn = _get_postgres_dsn()
    import asyncpg  # type: ignore[import-not-found]

    schema = f"m33e_infra_{uuid.uuid4().hex[:10]}"
    table = f"{schema}.sales_orders"
    conn = await asyncpg.connect(dsn=dsn)
    try:
        # 1. 创建隔离临时 Schema 与包含日期/NULL、多前缀/空串/NULL/单引号的测试表
        await conn.execute(f"CREATE SCHEMA {schema}")
        await conn.execute(
            f"""
            CREATE TABLE {table} (
                id INTEGER PRIMARY KEY,
                order_date DATE NULL,
                region_code TEXT NULL,
                amount NUMERIC(12, 2) NOT NULL
            )
            """
        )

        rows_to_insert: list[tuple[int, date | None, str | None, Decimal]] = []
        row_id = 1
        # 4 个日期各 12 行 = 48 行，外加 12 行 NULL 日期 = 总计 60 行
        for d in (date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4), None):
            for idx in range(12):
                if idx < 3:
                    rc: str | None = f"BJ-{idx}"
                elif idx < 6:
                    rc = f"SH-{idx}"
                elif idx < 8:
                    rc = f"A'B-{idx}"
                elif idx < 10:
                    rc = ""
                else:
                    rc = None
                amount = Decimal(f"{((row_id * 17) % 100) + 1}.{row_id % 10}0")
                rows_to_insert.append((row_id, d, rc, amount))
                row_id += 1
        await conn.executemany(
            f"INSERT INTO {table} (id, order_date, region_code, amount) VALUES ($1, $2, $3, $4)",
            rows_to_insert,
        )
        expected_ids = [r[0] for r in rows_to_insert]
        adapter = PostgresDialectAdapter()
        executed_sqls: list[str] = []

        async def _pg_exec(sql_str: str, _cred: Any) -> tuple[list[str], list[tuple[Any, ...]]]:
            executed_sqls.append(sql_str)
            records = await conn.fetch(sql_str)
            if not records:
                return [], []
            cols = list(records[0].keys())
            return cols, [tuple(rec[c] for c in cols) for rec in records]

        # 2. 日期分块（含 NULL 空值分块）真实执行校验
        date_sql = f"SELECT id, order_date, region_code, amount FROM {table}"
        prepared_date = prepare_export_sql(date_sql, max_rows=1000, dialect="postgres")
        date_stats: list[ChunkExecutionStats] = []
        _, date_iter = await stream_chunked_export_rows(
            prepared_date,
            strategy=DateRangeChunkStrategy(
                date_column="order_date",
                bucket="day",
                target_rows_per_chunk=20,
                min_rows_to_chunk=10,
                dialect="postgres",
            ),
            execute_chunk_query=_pg_exec,
            on_stats=date_stats.append,
            dialect="postgres",
        )
        date_rows: list[Sequence[Any]] = [r async for r in date_iter]
        assert len(date_rows) == 60
        assert sorted(int(r[0]) for r in date_rows) == expected_ids
        assert date_stats[-1].chunked is True
        assert date_stats[-1].total_chunks >= 3
        assert date_stats[-1].completed_chunks == date_stats[-1].total_chunks
        assert date_stats[-1].truncated is False

        # 3. 键前缀分块（含 NULL、空串合并隔离与含单引号前缀转义）真实执行校验
        executed_sqls.clear()
        prefix_stats: list[ChunkExecutionStats] = []
        _, prefix_iter = await stream_chunked_export_rows(
            prepared_date,
            strategy=KeyPrefixBucketChunkStrategy(
                column="region_code",
                config=KeyPrefixChunkConfig(
                    prefix_length=2, target_rows_per_chunk=15, min_rows_to_chunk=10, dialect="postgres"
                ),
            ),
            execute_chunk_query=_pg_exec,
            on_stats=prefix_stats.append,
            dialect="postgres",
        )
        prefix_rows: list[Sequence[Any]] = [r async for r in prefix_iter]
        assert len(prefix_rows) == 60
        assert sorted(int(r[0]) for r in prefix_rows) == expected_ids
        assert prefix_stats[-1].chunked is True
        assert prefix_stats[-1].total_chunks >= 3
        assert prefix_stats[-1].truncated is False
        assert any("CAST(region_code AS TEXT)" in s for s in executed_sqls)

        # 4. 含顶层 ORDER BY 降级单流并保持全局排序语义
        order_sql = f"SELECT id, order_date, region_code, amount FROM {table} ORDER BY amount DESC, id ASC"
        prepared_order = prepare_export_sql(order_sql, max_rows=1000, dialect="postgres")
        order_stats: list[ChunkExecutionStats] = []
        _, order_iter = await stream_chunked_export_rows(
            prepared_order,
            strategy=ChainedChunkStrategy(
                [
                    DateRangeChunkStrategy(date_column="order_date", min_rows_to_chunk=10, dialect="postgres"),
                    KeyPrefixBucketChunkStrategy(
                        column="region_code", config=KeyPrefixChunkConfig(min_rows_to_chunk=10, dialect="postgres")
                    ),
                ]
            ),
            execute_chunk_query=_pg_exec,
            on_stats=order_stats.append,
            dialect="postgres",
        )
        order_rows = [r async for r in order_iter]
        assert len(order_rows) == 60
        assert order_stats[-1].chunked is False
        assert order_stats[-1].fallback_reason == "ORDER_BY_REQUIRES_GLOBAL_SORT"
        expected_order_rows = await conn.fetch(order_sql)
        assert [int(r[0]) for r in order_rows] == [int(r["id"]) for r in expected_order_rows]

        # 5. build_exists_probe_sql 直接探测与满额后跨块截断探测
        probe_non_empty = adapter.build_exists_probe_sql(f"{date_sql}; -- 尾注释")
        probe_empty = adapter.build_exists_probe_sql(f"SELECT id FROM {table} WHERE id < 0;")
        assert await conn.fetch(probe_non_empty) == [(1,)]
        assert await conn.fetch(probe_empty) == []

        executed_sqls.clear()
        trunc_stats: list[ChunkExecutionStats] = []
        _, trunc_iter = await stream_chunked_export_rows(
            prepared_date,
            strategy=DateRangeChunkStrategy(
                date_column="order_date",
                bucket="day",
                target_rows_per_chunk=12,
                min_rows_to_chunk=10,
                dialect="postgres",
            ),
            execute_chunk_query=_pg_exec,
            max_rows=24,
            on_stats=trunc_stats.append,
            dialect="postgres",
        )
        trunc_rows = [r async for r in trunc_iter]
        assert len(trunc_rows) == 24
        assert trunc_stats[-1].chunked is True
        assert trunc_stats[-1].truncated is True
        assert trunc_stats[-1].completed_chunks < trunc_stats[-1].total_chunks
        assert any("SELECT 1 FROM (" in s and "LIMIT 1" in s for s in executed_sqls)
    finally:
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await conn.close()
