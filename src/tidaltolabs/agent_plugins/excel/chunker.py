"""自适应全量 SQL 分块流式执行器（零 COUNT(*) 探针、惰性首行窥探与防重行重试）。"""

from __future__ import annotations

import asyncio
import inspect
import itertools
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tidaltolabs.agent_core import CoreError
from tidaltolabs.safe_sql import (
    TopLevelLimitScan as TopLevelLimitScan,
)
from tidaltolabs.safe_sql import (
    scan_top_level_order_and_limit as scan_top_level_order_and_limit,
)
from tidaltolabs.safe_sql import (
    strip_trailing_sql_comments as strip_trailing_sql_comments,
)

from tidaltolabs.agent_plugins.excel.dialects import SqlDialectAdapter, resolve_dialect_adapter
from tidaltolabs.agent_plugins.excel.intent import (
    ExportIntentPolicy as ExportIntentPolicy,
)
from tidaltolabs.agent_plugins.excel.intent import (
    ExportLimitResult as ExportLimitResult,
)
from tidaltolabs.agent_plugins.excel.intent import (
    strip_or_preserve_export_limit as strip_or_preserve_export_limit,
)
from tidaltolabs.agent_plugins.excel.sql_parser import (
    PLAIN_SELECT_FORBIDDEN_KEYWORDS as PLAIN_SELECT_FORBIDDEN_KEYWORDS,
)
from tidaltolabs.agent_plugins.excel.sql_parser import (
    PlainSelectContext as PlainSelectContext,
)
from tidaltolabs.agent_plugins.excel.sql_parser import (
    PreparedExportSql as PreparedExportSql,
)
from tidaltolabs.agent_plugins.excel.sql_parser import (
    PreserveDynamicColumnFn as PreserveDynamicColumnFn,
)
from tidaltolabs.agent_plugins.excel.sql_parser import (
    analyze_plain_select as analyze_plain_select,
)
from tidaltolabs.agent_plugins.excel.sql_parser import (
    prepare_export_sql as prepare_export_sql,
)
from tidaltolabs.agent_plugins.excel.strategies import (
    ChainedChunkStrategy as ChainedChunkStrategy,
)
from tidaltolabs.agent_plugins.excel.strategies import (
    ChunkProbePlan as ChunkProbePlan,
)
from tidaltolabs.agent_plugins.excel.strategies import (
    DateRangeChunkStrategy as DateRangeChunkStrategy,
)
from tidaltolabs.agent_plugins.excel.strategies import (
    ExportChunkSpec as ExportChunkSpec,
)
from tidaltolabs.agent_plugins.excel.strategies import (
    ExportChunkStrategy as ExportChunkStrategy,
)
from tidaltolabs.agent_plugins.excel.strategies import (
    KeyPrefixBucketChunkStrategy as KeyPrefixBucketChunkStrategy,
)
from tidaltolabs.agent_plugins.excel.strategies import (
    KeyPrefixChunkConfig as KeyPrefixChunkConfig,
)
from tidaltolabs.agent_plugins.excel.strategies import (
    SimpleProbeFn as SimpleProbeFn,
)
from tidaltolabs.agent_plugins.excel.strategies import _extract_rows_from_probe

CredentialProvider = Callable[[], Any]
ChunkQueryFn = Callable[
    [str, Any],
    Sequence[Mapping[str, Any]] | tuple[Sequence[str], Sequence[Sequence[Any]]] | Awaitable[Any],
]


@dataclass
class ChunkExecutionStats:
    """自适应分块流式执行统计（记录真实截断状态、分块数与回退原因）。"""

    strategy_name: str = ""
    chunked: bool = False
    total_chunks: int = 0
    completed_chunks: int = 0
    total_rows: int = 0
    truncated: bool = False
    fallback_reason: str | None = None


class _TrackedChunkAsyncIterator:
    """附带执行统计 `.stats` 与 `.truncated` 属性的异步行迭代器包装（兼容二元组解包）。"""

    def __init__(self, inner: AsyncIterator[Sequence[Any]], stats: ChunkExecutionStats) -> None:
        self._inner = inner
        self.stats = stats

    @property
    def truncated(self) -> bool:
        return self.stats.truncated

    def __aiter__(self) -> AsyncIterator[Sequence[Any]]:
        return self

    async def __anext__(self) -> Sequence[Any]:
        return await self._inner.__anext__()

    async def aclose(self) -> None:
        """透传异步关闭以释放底层查询游标。"""
        await _close_iterator(self._inner)


async def _maybe_await(res: Any) -> Any:
    if inspect.isawaitable(res):
        return await res
    return res


async def _close_iterator(src: Any) -> None:
    """在提前达到行数上限或探针结束后及时关闭底层异步/同步迭代器以释放连接游标。"""
    aclose_fn = getattr(src, "aclose", None)
    if callable(aclose_fn):
        res = aclose_fn()
        if inspect.isawaitable(res):
            await res
        return
    close_fn = getattr(src, "close", None)
    if callable(close_fn):
        close_fn()


async def _chain_async_first(
    first_row: Sequence[Any],
    rest: AsyncIterator[Sequence[Any]],
) -> AsyncIterator[Sequence[Any]]:
    """惰性链式吐回已窥探首行与剩余异步流（零全量缓冲）。"""
    yield first_row
    async for row in rest:
        yield row


def _build_single_stream_probe_sql(
    prepared: PreparedExportSql,
    limit_cap: int,
    adapter: SqlDialectAdapter,
) -> str:
    """为单流非 Top-N 查询构造 `limit_cap + 1` 行探针 SQL（避免全表 `COUNT(*)`）。"""
    probe_limit = limit_cap + 1
    if prepared.limit_mode == "preserved_top_n":
        return prepared.sql
    if prepared.hard_limit_wrapped:
        source_sql = prepared.base_sql or prepared.raw_sql
        base_sql = strip_trailing_sql_comments(source_sql.strip(), dialect=adapter.safe_sql_dialect).rstrip()
        while base_sql.endswith(";"):
            base_sql = strip_trailing_sql_comments(base_sql[:-1].rstrip(), dialect=adapter.safe_sql_dialect).rstrip()
        return adapter.wrap_hard_limit(base_sql, probe_limit)
    if prepared.plain_context.is_plain_select and prepared.plain_context.outer_limit is None:
        return f"{prepared.plain_context.sql_without_limit} {adapter.limit_clause(probe_limit)}"
    scan = scan_top_level_order_and_limit(prepared.sql, dialect=adapter.safe_sql_dialect)
    if scan.limit_start is not None and scan.limit_count == limit_cap and not prepared.truncated_to_limit:
        prefix = strip_trailing_sql_comments(
            prepared.sql[: scan.limit_start].rstrip(),
            dialect=adapter.safe_sql_dialect,
        ).rstrip()
        return f"{prefix} {adapter.limit_clause(probe_limit, scan.offset)}"
    return prepared.sql


async def stream_chunked_export_rows(
    prepared: PreparedExportSql,
    *,
    strategy: ExportChunkStrategy | None,
    execute_chunk_query: ChunkQueryFn,
    max_rows: int = 1_000_000,
    max_chunk_retries: int = 1,
    credential_provider: CredentialProvider | None = None,
    is_cancelled: Callable[[], Awaitable[bool]] | None = None,
    on_stats: Callable[[ChunkExecutionStats], Awaitable[None] | None] | None = None,
    on_chunk_complete: Callable[[int, int, ExportChunkSpec | None], Awaitable[None] | None] | None = None,
    dialect: str | SqlDialectAdapter | None = None,
    sql_profile: Any = None,
) -> tuple[list[str], AsyncIterator[Sequence[Any]]]:
    """自适应分块流式执行器：探测失败安全退回单流，校验 schema 漂移、零 COUNT(*) 截断探针与惰性首行窥探。"""
    dialect_src = (
        dialect
        if dialect is not None
        else (sql_profile if sql_profile is not None else getattr(strategy, "_dialect", None))
    )
    adapter = resolve_dialect_adapter(dialect_src)

    async def _check_cancel() -> None:
        if is_cancelled is not None and await is_cancelled():
            raise asyncio.CancelledError("分块导出任务已取消")

    async def _get_cred() -> Any:
        if credential_provider is None:
            return None
        return await _maybe_await(credential_provider())

    async def _probe(probe_sql: str) -> Sequence[Mapping[str, Any]] | tuple[Sequence[str], Sequence[Sequence[Any]]]:
        cred = await _get_cred()
        res = await _maybe_await(execute_chunk_query(probe_sql, cred))
        if isinstance(res, tuple):
            return (list(res[0]), list(res[1]))
        return list(res)

    await _check_cancel()

    plan: ChunkProbePlan | None = None
    if strategy is not None and prepared.plain_context.is_plain_select:
        try:
            plan = await strategy.plan_chunks(prepared, probe_query=_probe)
        except Exception:
            plan = ChunkProbePlan(chunks=(), strategy_name=strategy.name, fallback_reason="PROBE_ERROR")

    limit_cap = max(1, int(max_rows))
    if prepared.effective_limit is not None:
        limit_cap = min(limit_cap, max(1, int(prepared.effective_limit)))

    chunk_specs: list[ExportChunkSpec | None]
    if plan is not None and plan.chunks and not plan.probe_truncated:
        chunk_specs = list(plan.chunks)
        exec_sqls = [c.sql for c in plan.chunks]
        stats = ChunkExecutionStats(
            strategy_name=plan.strategy_name or (strategy.name if strategy is not None else "chunked"),
            chunked=True,
            total_chunks=len(exec_sqls),
            truncated=prepared.truncated_to_limit,
        )
    else:
        chunk_specs = [None]
        # P0-13：单流非 Top-N 查询使用 limit_cap + 1 行探测真实截断状态，零全表 COUNT(*)
        single_sql = _build_single_stream_probe_sql(prepared, limit_cap, adapter)
        exec_sqls = [single_sql]
        fallback_strategy_name = (
            plan.strategy_name
            if plan is not None
            else (strategy.name if strategy is not None else "single_stream")
        )
        stats = ChunkExecutionStats(
            strategy_name=fallback_strategy_name,
            chunked=False,
            total_chunks=1,
            truncated=prepared.truncated_to_limit,
            fallback_reason=plan.fallback_reason if plan is not None else None,
        )

    async def _run_single_sql(sql_str: str) -> tuple[list[str], Any]:
        cred = await _get_cred()
        res = await _maybe_await(execute_chunk_query(sql_str, cred))
        if isinstance(res, tuple) and len(res) == 2 and not isinstance(res[0], Mapping):
            cols = [str(c) for c in res[0]]
            return cols, res[1]
        cols, rows = _extract_rows_from_probe(res)
        return cols, rows

    async def _fetch_chunk_with_retry(sql_str: str) -> tuple[list[str], Any]:
        attempt = 0
        while True:
            try:
                return await _run_single_sql(sql_str)
            except CoreError:
                raise
            except Exception:
                if attempt >= max(0, int(max_chunk_retries)):
                    raise
                attempt += 1

    # P0-13：首块无列头时仅惰性窥探 1 行并链式吐回（杜绝全量 buffered_first_rows 内存爆仓）
    start_chunk_idx = 0
    first_cols: list[str] = []
    first_iter: Any = ()
    while start_chunk_idx < len(exec_sqls):
        await _check_cancel()
        cols_candidate, iter_candidate = await _fetch_chunk_with_retry(exec_sqls[start_chunk_idx])
        if cols_candidate:
            first_cols = cols_candidate
            first_iter = iter_candidate
            break
        if hasattr(iter_candidate, "__aiter__"):
            ait = iter_candidate.__aiter__()
            try:
                peeked_row = await ait.__anext__()
            except StopAsyncIteration:
                peeked_row = None
                has_first = False
            else:
                has_first = True
            if has_first:
                first_iter = _chain_async_first(peeked_row, ait)
                break
        else:
            sit = iter(iter_candidate)
            try:
                peeked_row = next(sit)
            except StopIteration:
                has_first = False
            else:
                has_first = True
            if has_first:
                first_iter = itertools.chain((peeked_row,), sit)
                break
        stats.completed_chunks += 1
        if on_chunk_complete is not None:
            await _maybe_await(on_chunk_complete(start_chunk_idx, stats.completed_chunks, chunk_specs[start_chunk_idx]))
        start_chunk_idx += 1

    async def _merged_rows() -> AsyncIterator[Sequence[Any]]:
        emitted_total = 0
        expected_norm = [c.strip() for c in first_cols]

        for chunk_idx in range(start_chunk_idx, len(exec_sqls)):
            chunk_sql = exec_sqls[chunk_idx]
            if emitted_total >= limit_cap:
                # P0-13：满额后使用方言 build_exists_probe_sql（LIMIT 1）探测后续分块是否存在更多数据
                for rem_idx in range(chunk_idx, len(exec_sqls)):
                    await _check_cancel()
                    exists_sql = adapter.build_exists_probe_sql(exec_sqls[rem_idx])
                    _, rem_src = await _fetch_chunk_with_retry(exists_sql)
                    peek_more = False
                    try:
                        if hasattr(rem_src, "__aiter__"):
                            async for _ in rem_src:
                                peek_more = True
                                break
                        else:
                            for _ in rem_src:
                                peek_more = True
                                break
                    finally:
                        await _close_iterator(rem_src)
                    if peek_more:
                        stats.truncated = True
                        break
                break
            await _check_cancel()

            attempt = 0
            while True:
                chunk_wrote_any = False
                try:
                    if chunk_idx == start_chunk_idx and attempt == 0:
                        cols, row_src = first_cols, first_iter
                    else:
                        cols, row_src = await _run_single_sql(chunk_sql)
                        cur_norm = [c.strip() for c in cols]
                        if cur_norm and expected_norm and cur_norm != expected_norm:
                            raise CoreError(
                                "CHUNK_SCHEMA_DRIFT",
                                f"分块 #{chunk_idx} 返回列模式发生漂移：期望 {expected_norm}，实际 {cur_norm}",
                                status_code=500,
                            )

                    if hasattr(row_src, "__aiter__"):
                        async for row in row_src:
                            if emitted_total >= limit_cap:
                                stats.truncated = True
                                await _close_iterator(row_src)
                                if on_stats is not None:
                                    await _maybe_await(on_stats(stats))
                                return
                            chunk_wrote_any = True
                            emitted_total += 1
                            stats.total_rows = emitted_total
                            yield row
                    else:
                        for row in row_src:
                            if emitted_total >= limit_cap:
                                stats.truncated = True
                                await _close_iterator(row_src)
                                if on_stats is not None:
                                    await _maybe_await(on_stats(stats))
                                return
                            chunk_wrote_any = True
                            emitted_total += 1
                            stats.total_rows = emitted_total
                            yield row
                    stats.completed_chunks += 1
                    if on_chunk_complete is not None:
                        await _maybe_await(on_chunk_complete(chunk_idx, stats.completed_chunks, chunk_specs[chunk_idx]))
                    break
                except CoreError:
                    raise
                except Exception:
                    if chunk_wrote_any or attempt >= max(0, int(max_chunk_retries)):
                        raise
                    attempt += 1

        if on_stats is not None:
            await _maybe_await(on_stats(stats))

    return first_cols, _TrackedChunkAsyncIterator(_merged_rows(), stats)


__all__ = [
    "PLAIN_SELECT_FORBIDDEN_KEYWORDS",
    "ChainedChunkStrategy",
    "ChunkExecutionStats",
    "ChunkProbePlan",
    "ChunkQueryFn",
    "CredentialProvider",
    "DateRangeChunkStrategy",
    "ExportChunkSpec",
    "ExportChunkStrategy",
    "ExportIntentPolicy",
    "ExportLimitResult",
    "KeyPrefixBucketChunkStrategy",
    "KeyPrefixChunkConfig",
    "PlainSelectContext",
    "PreparedExportSql",
    "PreserveDynamicColumnFn",
    "SimpleProbeFn",
    "TopLevelLimitScan",
    "analyze_plain_select",
    "prepare_export_sql",
    "scan_top_level_order_and_limit",
    "stream_chunked_export_rows",
    "strip_or_preserve_export_limit",
    "strip_trailing_sql_comments",
]
