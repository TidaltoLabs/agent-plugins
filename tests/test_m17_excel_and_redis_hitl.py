"""M17 Wave 2 全链路验证：Redis HITL 原子存储、MultiRound 钩子扩展、自适应 SQL 分块与 Excel 多 Sheet 落盘。"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from openpyxl import load_workbook
from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    CoreError,
    HitlResolution,
    ModeSpec,
    ToolCallRequest,
    ToolResult,
    TurnInput,
)
from tidaltolabs.agent_core.hooks import (
    RouteContinue,
    RouteHitlPause,
    ToolPauseHitl,
)
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter, ModelSpec, ProviderConfig, RouterOptions, SlotBinding
from tidaltolabs.agent_protocol import HitlFormField, HitlRequestPayload
from tidaltolabs.agent_runtime import (
    AsyncJobManager,
    InMemoryArtifactStore,
    InMemoryConversationStore,
    InMemoryTaskLedgerStore,
)
from tidaltolabs.agent_runtime.hitl_store import (
    HitlDraft,
    InMemoryHitlDraftStore,
    RedisHitlDraftStore,
)

from tidaltolabs.agent_plugins.excel import (
    DateRangeChunkStrategy,
    DefaultExportSqlCapturePolicy,
    ExcelExportCapability,
    ExcelExportExecutor,
    ExcelExportHitlSpec,
    ExcelHitlGranularityInspector,
    ExcelWriteConfig,
    ExportCandidate,
    ExportCandidateCaptureHook,
    GranularityAwareFastlaneGuard,
    KeyPrefixBucketChunkStrategy,
    KeyPrefixChunkConfig,
    StreamingDualSheetWorkbookWriter,
    SummaryTableSection,
    WorkbookStyleConfig,
    analyze_plain_select,
    build_excel_confirm_request,
    build_export_count_sql,
    prepare_export_sql,
    sanitize_sheet_name,
    stream_chunked_export_rows,
)
from tidaltolabs.agent_plugins.hitl_confirm import (
    HitlCallbacks,
    HitlConfirmConfig,
    HitlUiDefaults,
    MultiRoundHitlConfirmHook,
    sanitize_hitl_request_payload,
)


def _dummy_app() -> AgentRuntimeApp:
    cfg = LlmKitConfig(
        providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
        models={"p/c": ModelSpec(id="p/c", provider="p", model_name="c", kind="chat", api="openai-completions")},
        slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/c")},
    )
    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={})))
    return AgentRuntimeApp(llm=LlmRouter(cfg, options=RouterOptions(http_client=mock_http)))


class _FakeRedis:
    """支持 hash-tag 与 5-ARGV Lua 语义的内存模拟 Redis，便于精准校验原子 CAS 与故障注入。"""

    def __init__(self, *, clock_fn: Any = None, with_eval: bool = True, fail_ops: bool = False) -> None:
        self.kv: dict[str, tuple[str, float | None]] = {}
        self.last_eval_args: tuple[Any, ...] | None = None
        self._clock = clock_fn or (lambda: 1_700_000_000.0)
        self._with_eval = with_eval
        self.fail_ops = fail_ops
        self.set_calls: list[str] = []

    async def set(self, key: str, value: str, *, ex: int | None = None) -> bool:
        if self.fail_ops:
            raise ConnectionError("Redis 连接断开")
        self.set_calls.append(key)
        exp = (self._clock() + ex) if ex else None
        self.kv[key] = (value, exp)
        return True

    async def get(self, key: str) -> str | None:
        if self.fail_ops:
            raise ConnectionError("Redis 连接断开")
        entry = self.kv.get(key)
        if entry is None:
            return None
        val, exp = entry
        if exp is not None and self._clock() >= exp:
            self.kv.pop(key, None)
            return None
        return val

    async def delete(self, key: str) -> int:
        if self.fail_ops:
            raise ConnectionError("Redis 连接断开")
        return 1 if self.kv.pop(key, None) is not None else 0

    async def eval(self, script: str, numkeys: int, *args: Any) -> list[Any]:
        if not self._with_eval:
            raise NotImplementedError("eval disabled")
        if self.fail_ops:
            raise ConnectionError("Redis 连接断开")
        _ = (script, numkeys)
        self.last_eval_args = args
        key, exp_uid, exp_conv, mode_specified, exp_mode, now_wall_s = args
        raw = await self.get(key)
        if raw is None:
            return ["ERR", "NOT_FOUND"]
        doc = json.loads(raw)
        now_wall = float(now_wall_s)
        if float(doc.get("expires_at") or 0) > 0 and now_wall >= float(doc["expires_at"]):
            self.kv.pop(key, None)
            return ["ERR", "EXPIRED"]
        if str(doc.get("user_id") or "") != exp_uid or str(doc.get("conversation_uid") or "") != exp_conv:
            return ["ERR", "MISMATCH"]
        dmode = str(doc.get("mode") or "default")
        if mode_specified == "1":
            if dmode != exp_mode:
                return ["ERR", "MISMATCH"]
        else:
            if dmode not in {"", "default"}:
                return ["ERR", "MISMATCH"]
        self.kv.pop(key, None)
        return [b"OK", raw.encode("utf-8")]


async def test_redis_hitl_draft_store_lua_cas_hash_tag_and_fail_policy() -> None:
    """验证 RedisHitlDraftStore：hash-tag、5-ARGV Lua、非 Lua 并发防重、draft_id 拦截与 D16 Fail-Closed。"""
    now = [1_700_000_000.0]
    fake = _FakeRedis(clock_fn=lambda: now[0], with_eval=True)
    store = RedisHitlDraftStore(fake, key_prefix="t:draft:", clock=lambda: now[0])

    # 1. 非法 draft_id 拒绝（防止 hash-tag 逃逸 / 空白注入）
    for bad_id in ("", "bad{id}", "bad}id", "bad id", "bad\nid"):
        with pytest.raises(ValueError, match="非法"):
            await store.save(
                HitlDraft(
                    draft_id=bad_id,
                    task_kind="excel_export",
                    tool_name="delegate_excel_export",
                    user_id="u1",
                    conversation_uid="c1",
                )
            )

    # 2. hash-tag 键与 mode=None/""/"custom" 5-ARGV 精确语义
    d_custom = HitlDraft(
        draft_id="hitl_excel_0123456789ab",
        task_kind="excel_export",
        tool_name="delegate_excel_export",
        user_id="u1",
        conversation_uid="c1",
        mode="analyst",
        protected_payload={"sql": "SELECT * FROM sec"},
    )
    await store.save(d_custom, ttl_seconds=60)
    assert fake.set_calls[-1] == "t:draft:{hitl_excel_0123456789ab}"

    # 错 user / 错 conv / mode=None 传给非 default 模式 -> 拒绝且不删键
    assert await store.consume("hitl_excel_0123456789ab", user_id="u2", conversation_uid="c1", mode="analyst") is None
    assert await store.consume("hitl_excel_0123456789ab", user_id="u1", conversation_uid="", mode="analyst") is None
    assert await store.consume("hitl_excel_0123456789ab", user_id="u1", conversation_uid="c1", mode=None) is None
    assert await store.get("hitl_excel_0123456789ab") is not None

    # 正确消费一次 -> 成功并删键，二次消费返回 None
    got = await store.consume("hitl_excel_0123456789ab", user_id="u1", conversation_uid="c1", mode="analyst")
    assert got is not None and got.protected_payload == {"sql": "SELECT * FROM sec"}
    assert await store.consume("hitl_excel_0123456789ab", user_id="u1", conversation_uid="c1", mode="analyst") is None

    # 3. 过期淘汰（consume 自动删键）
    await store.save(d_custom, ttl_seconds=10)
    now[0] += 20.0
    assert await store.consume("hitl_excel_0123456789ab", user_id="u1", conversation_uid="c1", mode="analyst") is None
    assert "t:draft:{hitl_excel_0123456789ab}" not in fake.kv

    # 4. 非 eval 客户端并发竞争消费：只允许唯一胜出者拿到草案
    no_eval_rds = _FakeRedis(clock_fn=lambda: now[0], with_eval=False)
    store_no_lua = RedisHitlDraftStore(no_eval_rds, clock=lambda: now[0])
    d_def = HitlDraft(
        draft_id="hitl_excel_abcdef012345",
        task_kind="excel_export",
        tool_name="delegate_excel_export",
        user_id="u1",
        conversation_uid="c1",
        mode="default",
    )
    await store_no_lua.save(d_def, ttl_seconds=120)
    r1, r2 = await asyncio.gather(
        store_no_lua.consume("hitl_excel_abcdef012345", user_id="u1", conversation_uid="c1"),
        store_no_lua.consume("hitl_excel_abcdef012345", user_id="u1", conversation_uid="c1"),
    )
    winners = [r for r in (r1, r2) if r is not None]
    assert len(winners) == 1

    # 5. D16 默认 fail_open=False：Redis 故障抛 HITL_DRAFT_STORE_UNAVAILABLE；fail_open=True 降级至本地兜底
    fake.fail_ops = True
    with pytest.raises(CoreError) as exc_info:
        await store.save(d_def)
    assert exc_info.value.error_code == "HITL_DRAFT_STORE_UNAVAILABLE"

    open_store = RedisHitlDraftStore(fake, fail_open=True, fallback_store=InMemoryHitlDraftStore())
    await open_store.save(d_def, ttl_seconds=120)
    assert await open_store.consume("hitl_excel_abcdef012345", user_id="u1", conversation_uid="c1") is not None


async def test_hitl_hook_enricher_zero_llm_revise_sanitize_and_verify() -> None:
    """验证 draft_enricher、0-LLM on_revise、expose_tool_name_in_metadata、verify_resolution 与双形态清洗。"""
    app = _dummy_app()
    ctx = app.create_context(user_id="u1", username="alice", conversation_uid="c1", mode="default")
    mode = ModeSpec(name="default", system_prompt="sys")
    store = InMemoryHitlDraftStore()

    async def _enrich(draft: HitlDraft, _call: ToolCallRequest, _ctx: AgentContext) -> dict[str, Any]:
        return {"protected_payload": {"datasource_id": "ds_42", "spaceCode": "hr_secret"}, "metadata": {"tag": "v2"}}

    async def _on_revise(
        draft: HitlDraft,
        values: dict[str, Any],
        custom_text: str,
        _ctx: AgentContext,
    ) -> RouteHitlPause:
        next_draft = HitlDraft(
            draft_id=f"hitl_excel_{'b' * 12}",
            task_kind=draft.task_kind,
            tool_name=draft.tool_name,
            user_id=draft.user_id,
            conversation_uid=draft.conversation_uid,
            mode=draft.mode,
            round_num=draft.round_num + 1,
            max_revisions=draft.max_revisions,
            title=str(values.get("title") or draft.title),
            public_args={**draft.public_args, **values},
            protected_payload=draft.protected_payload,
        )
        await store.save(next_draft)
        return RouteHitlPause(
            request=HitlRequestPayload(
                request_id=next_draft.draft_id,
                kind="form",
                prompt=f"已按意见「{custom_text}」0-LLM 原地修订",
                allow_custom_input=False,
                initial_values={"title": next_draft.title, "spaceCode": "leak_attempt", "datasource_id": "leak"},
                metadata={"roundNum": next_draft.round_num, "space_code": "leak_meta"},
                fields=[HitlFormField(name="spaceCode", label="非法空间", field_type="text")],
            )
        )

    hook = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_excel_export",),
            task_kind="excel_export",
            draft_store=store,
            request_builder=lambda d, _c: HitlRequestPayload(
                request_id=d.draft_id,
                kind="form",
                prompt="确认导出",
                initial_values={"title": d.title, "space_code": "raw_leak", "datasourceId": 999},
                metadata={"datasource_id": "999", "tag": d.metadata.get("tag")},
                fields=[
                    HitlFormField(name="title", label="标题", field_type="text"),
                    HitlFormField(name="spaceCode", label="空间编码", field_type="text"),
                ],
            ),
            callbacks=HitlCallbacks(draft_enricher=_enrich, on_revise=_on_revise),
            ui=HitlUiDefaults(expose_tool_name_in_metadata=False),
        )
    )

    verdict = await hook.before_tool(
        ToolCallRequest(call_id="c1", name="delegate_excel_export", arguments={"title": "名单", "sql": "SELECT 1"}),
        None,
        mode,
        ctx,
    )
    assert isinstance(verdict, ToolPauseHitl)
    req = verdict.request
    assert "toolName" not in req.metadata
    # sanitize_hitl_request_payload 双向剥离 snake/camel 保护字段
    assert "space_code" not in req.initial_values and "datasourceId" not in req.initial_values
    assert "datasource_id" not in req.metadata
    assert [f.name for f in req.fields] == ["title"]

    # 独立纯函数 sanitize_hitl_request_payload 验证
    raw_req = HitlRequestPayload(
        request_id="r1",
        kind="form",
        prompt="p",
        initial_values={"exportTicket": "t1", "nested": {"export_ticket": "t2", "safe": 1}},
        metadata={"spaceCode": "s1"},
        fields=[HitlFormField(name="sql", label="SQL", field_type="text")],
    )
    cleaned_req = sanitize_hitl_request_payload(raw_req, {"export_ticket", "space_code", "sql"})
    assert cleaned_req.initial_values == {"nested": {"safe": 1}}
    assert cleaned_req.metadata == {}
    assert cleaned_req.fields == []

    # 只读预校验不消费草案
    revise_turn = TurnInput(
        message="改标题",
        hitl_resolution=HitlResolution(
            request_id=req.request_id,
            action="revise",
            custom_input="加一列",
            payload={"title": "新标题", "sql": "DROP TABLE x"},
        ),
    )
    check = await hook.verify_resolution(revise_turn, mode, ctx)
    assert check.matched and check.valid and check.action == "revise"
    assert await store.get(req.request_id) is not None

    # 0-LLM on_revise 触发且强制清理 C17/C18
    r_verdict = await hook.route(revise_turn, mode, ctx)
    assert isinstance(r_verdict, RouteHitlPause)
    assert r_verdict.request.allow_custom_input is True
    assert "spaceCode" not in r_verdict.request.initial_values
    assert "space_code" not in r_verdict.request.metadata
    assert r_verdict.request.fields == []

    # 不匹配时不拦截
    other_verdict = await hook.route(TurnInput(message="hello"), mode, ctx)
    assert isinstance(other_verdict, RouteContinue)


def test_chunker_plain_select_sql_prep_and_date_bucket_boundaries() -> None:
    """验证 PlainSelect 15 关键字、\\' 转义、DATETIME 拒收与 KeyPrefixBucket 参数化。"""
    # \' 与 '' 转义（StarRocks/MySQL 反斜杠转义方言）及注释内的 UNION/LIMIT 不得误杀
    ctx_ok = analyze_plain_select(
        "SELECT id, 'it\\'s LIMIT 10 -- comment' AS note, 'a'' UNION SELECT 1' AS note2 "
        "FROM emp WHERE name = 'x\\' OR 1=1' LIMIT 50;",
        dialect="starrocks",
    )
    assert ctx_ok.is_plain_select is True
    assert ctx_ok.outer_limit == 50
    assert ctx_ok.from_table == "emp"

    # 15 关键字拒绝
    for kw_sql in (
        "WITH c AS (SELECT 1) SELECT * FROM c",
        "SELECT id FROM emp UNION SELECT id FROM emp2",
        "SELECT DISTINCT dept FROM emp",
        "SELECT dept, COUNT(1) FROM emp GROUP BY dept",
        "SELECT id FROM emp LIMIT 10 OFFSET 20 FETCH FIRST 5 ROWS ONLY",
    ):
        assert analyze_plain_select(kw_sql).is_plain_select is False

    # prepare_export_sql 保留隐藏列并按阈值剥离探查小 LIMIT
    prep = prepare_export_sql(
        "SELECT id FROM emp LIMIT 20;",
        max_rows=5000,
        strip_sample_limit=True,
        sample_limit_threshold=100,
        preserve_dynamic_column=lambda s: s.replace("SELECT id FROM", "SELECT id, org_code AS _h FROM"),
    )
    assert prep.limit_stripped is True
    assert "_h" in prep.sql and "LIMIT 5000" in prep.sql
    assert build_export_count_sql("SELECT id FROM emp LIMIT 20") == (
        "SELECT COUNT(1) AS total_cnt FROM (SELECT id FROM emp) AS _export_cnt_q"
    )


async def test_chunker_strategies_streaming_retry_guard_and_schema_drift() -> None:
    """验证 DateRange 严拒 DATETIME、KeyPrefixBucket probe_truncated、CHUNK_SCHEMA_DRIFT、防重行与凭证刷新。"""
    prep = prepare_export_sql("SELECT emp_id, dt FROM emp WHERE status = 'A'", max_rows=100_000)
    unlim_ctx = analyze_plain_select("SELECT emp_id, dt FROM emp WHERE status = 'A'")
    assert unlim_ctx.is_plain_select

    from tidaltolabs.agent_plugins.excel.chunker import PreparedExportSql

    base_prep = PreparedExportSql(
        sql="SELECT emp_id, dt FROM emp WHERE status = 'A'",
        raw_sql="...",
        plain_context=unlim_ctx,
    )

    # 1. DateRangeChunkStrategy 严拒带时分秒的 DATETIME
    ds = DateRangeChunkStrategy("dt", min_rows_to_chunk=10)
    dt_plan = await ds.plan_chunks(
        base_prep,
        probe_query=lambda _sql: asyncio.sleep(
            0,
            result=(("_chunk_dt", "_chunk_cnt"), [("2026-01-01 08:30:00", 5000)]),
        ),
    )
    assert dt_plan.chunks == () and dt_plan.fallback_reason == "DATETIME_WITH_TIME_NOT_SUPPORTED"

    # 纯日期正常按天原表 GROUP BY 分布探测 + 贪心打包（无派生表 _t_probe）
    date_plan = await ds.plan_chunks(
        base_prep,
        probe_query=lambda _sql: asyncio.sleep(
            0,
            result=(
                ("_chunk_dt", "_chunk_cnt"),
                [(date(2026, 1, 1), 1500), (date(2026, 1, 2), 1500), (date(2026, 1, 4), 1000)],
            ),
        ),
    )
    assert len(date_plan.chunks) >= 1 and date_plan.chunks[0].where_predicate.startswith("dt BETWEEN '2026-01-01'")
    assert "2026-01-04 00:00" not in date_plan.chunks[0].sql

    # datetime 对象也应被拒绝
    dt_obj_plan = await ds.plan_chunks(
        base_prep,
        probe_query=lambda _sql: asyncio.sleep(
            0,
            result=(("_chunk_dt", "_chunk_cnt"), [(datetime(2026, 1, 1, 0, 0), 500)]),
        ),
    )
    assert dt_obj_plan.chunks == ()

    # 2. KeyPrefixBucketChunkStrategy probe_truncated -> 回退单流，不丢桶
    ks = KeyPrefixBucketChunkStrategy(
        "emp_id",
        config=KeyPrefixChunkConfig(prefix_length=4, max_buckets=2, min_rows_to_chunk=10, target_rows_per_chunk=100),
    )
    trunc_plan = await ks.plan_chunks(
        base_prep,
        probe_query=lambda _sql: asyncio.sleep(
            0,
            result=(("bucket_key", "cnt"), [("E001", 50), ("E002", 50), ("__NULL__", 20)]),
        ),
    )
    assert trunc_plan.probe_truncated is True and trunc_plan.chunks == ()

    # 3. 完整闭环：探测 -> 贪心打包 -> 跨块凭证刷新 -> 分块流式汇总
    ks3 = KeyPrefixBucketChunkStrategy(
        "emp_id",
        config=KeyPrefixChunkConfig(
            prefix_length=4, max_buckets=5, min_rows_to_chunk=10, target_rows_per_chunk=60, dialect="starrocks"
        ),
    )
    tokens: list[int] = []
    cred_seq = iter([101, 102, 103, 104])

    async def _exec(sql: str, cred: Any) -> tuple[list[str], list[list[Any]]]:
        tokens.append(cred)
        if "GROUP BY bucket_key" in sql:
            return ["bucket_key", "cnt"], [["E001", 40], ["E002", 15], ["__NULL__", 50]]
        if "IS NULL" in sql:
            return ["emp_id", "dt"], [[None, "2026-01-02"]]
        return ["emp_id", "dt"], [["E0011", "2026-01-01"], ["E0021", "2026-01-01"]]

    cols, row_it = await stream_chunked_export_rows(
        base_prep,
        strategy=ks3,
        execute_chunk_query=_exec,
        credential_provider=lambda: next(cred_seq),
    )
    all_rows = [r async for r in row_it]
    assert cols == ["emp_id", "dt"]
    assert len(all_rows) == 3
    assert len(tokens) == 3  # 1 探测 + 2 打包块（E001+E002 合并一块 + NULL 一块）

    # 4. chunk_wrote_any=True 时禁止重试（防止重复行）+ CHUNK_SCHEMA_DRIFT 拦截列漂移
    async def _partial_fail(sql: str, _c: Any) -> tuple[list[str], Any]:
        if "GROUP BY bucket_key" in sql:
            return ["bucket_key", "cnt"], [["A", 100], ["B", 100]]

        async def _gen() -> Any:
            yield ["row1", "2026-01-01"]
            raise RuntimeError("中途断连")

        return ["emp_id", "dt"], _gen()

    with pytest.raises(RuntimeError, match="中途断连"):
        _, bad_it = await stream_chunked_export_rows(
            base_prep,
            strategy=ks3,
            execute_chunk_query=_partial_fail,
            max_chunk_retries=3,
        )
        _ = [r async for r in bad_it]

    async def _schema_drift(sql: str, _c: Any) -> tuple[list[str], list[list[Any]]]:
        if "GROUP BY bucket_key" in sql:
            return ["bucket_key", "cnt"], [["A", 100], ["B", 100]]
        if "'B'" in sql:
            return ["emp_id", "other_col"], [["2", "2026-01-02"]]
        return ["emp_id", "dt"], [["1", "2026-01-01"]]

    with pytest.raises(CoreError) as drift_err:
        _, drift_it = await stream_chunked_export_rows(base_prep, strategy=ks3, execute_chunk_query=_schema_drift)
        _ = [r async for r in drift_it]
    assert drift_err.value.error_code == "CHUNK_SCHEMA_DRIFT"
    _ = prep


async def test_excel_multisheet_sanitization_policies_hitl_and_async_spool(tmp_path: Path) -> None:
    """验证原生多 Sheet 懒切换、\x00-\x1f\x7f 清洗、row_transformer、D18 策略、真实预估 HITL 与异步落盘。"""
    # 1. 表名清洗（含 \x00-\x1f\x7f 与三方防撞）
    used: set[str] = set()
    s1 = sanitize_sheet_name("财务\x00表/月度*总结" + "A" * 30, used_names=used)
    s2 = sanitize_sheet_name(s1.upper(), used_names=used)
    assert len(s1) <= 31 and "\x00" not in s1 and s1.lower() != s2.lower()

    # 2. 写满恰好 sheet_max_rows=3（共 3 行）只建 1 个数据页，写 4 行才懒开第 2 页，且 row_transformer 先于 profiler
    exact_path = tmp_path / "exact.xlsx"
    w_exact = StreamingDualSheetWorkbookWriter(
        exact_path,
        display_headers=["id", "score"],
        raw_headers=["id", "score"],
        write_config=ExcelWriteConfig(sheet_max_rows=3),
        style_config=WorkbookStyleConfig(summary_style="profile"),
    )
    w_exact.write_rows([[1, 10], [2, 20], [3, 30]])
    sum_exact = w_exact.close()
    assert sum_exact["sheetCount"] == 1 and len(sum_exact["sheetPartitions"]) == 1
    assert sum_exact["sheetPartitions"][0]["rowCount"] == 3

    multi_path = tmp_path / "multi.xlsx"
    w_multi = StreamingDualSheetWorkbookWriter(
        multi_path,
        display_headers=["name", "tag"],
        raw_headers=["name", "tag"],
        write_config=ExcelWriteConfig(sheet_max_rows=2),
        style_config=WorkbookStyleConfig(
            data_sheet_name="明细",
            summary_sheet_name="明细_2",
            row_transformer=lambda r: [str(r[0]).upper(), r[1]],
            extra_summary_sections=(
                SummaryTableSection(title="分块说明", headers=("区段", "行数"), rows=(("P1", 2),)),
            ),
            caliber_note_suffix="按部门权限受控",
        ),
    )
    w_multi.write_rows([["alice", "g1"], ["bob", "g2"], ["carol", "g3"]])
    sum_multi = w_multi.close()
    assert sum_multi["sheetCount"] == 2
    assert "按部门权限受控" in sum_multi["caliberNote"]
    assert sum_multi["sheetNames"][0] != sum_multi["sheetNames"][1]
    assert sum_multi["sheetNames"][1] != "明细_2"  # 已与预先占位的摘要页名称避让
    wb_m = load_workbook(multi_path, read_only=True)
    try:
        assert len(wb_m.sheetnames) == 3
        rows_s1 = list(wb_m[sum_multi["sheetNames"][0]].iter_rows(values_only=True))
        assert rows_s1[1][0] == "ALICE"  # row_transformer 在写盘与统计前执行
    finally:
        wb_m.close()

    # 3. D18 DefaultExportSqlCapturePolicy & GranularityAwareFastlaneGuard & ExcelHitlGranularityInspector
    app = _dummy_app()
    ctx = app.create_context(user_id="u1", username="alice", conversation_uid="c_xl")
    pol = DefaultExportSqlCapturePolicy()
    hook = ExportCandidateCaptureHook(policy=pol)

    c_wide = ToolCallRequest(
        call_id="t1",
        name="run_sql",
        arguments={"sql": "SELECT a, b, c FROM fact_sales WHERE dt >= '2026-01-01'"},
    )
    r_wide = ToolResult(ok=True, text="ok", data={"rows": [{"a": 1, "b": 2, "c": 3}] * 15})
    await hook.after_tool(
        c_wide,
        r_wide,
        None,
        ModeSpec(name="default", system_prompt="s"),
        ctx,
    )

    # 单列打包/窄范围探查均不得覆盖宽表有效候选
    c_scalar = ToolCallRequest(
        call_id="t2",
        name="run_sql",
        arguments={"sql": "SELECT COUNT(1) AS cnt FROM fact_sales"},
    )
    r_scalar = ToolResult(ok=True, text="ok", data={"rows": [{"cnt": 999}]})
    await hook.after_tool(
        c_scalar,
        r_scalar,
        None,
        ModeSpec(name="default", system_prompt="s"),
        ctx,
    )
    cand = hook.get_candidate(ctx)
    assert cand is not None and len(cand.columns) == 3

    # 跨空间与 preaggregated_classifier 拦截快车道
    guard = GranularityAwareFastlaneGuard(preaggregated_classifier=lambda c: "fact_agg" in c.sql)
    space_dec = guard.can_reuse(
        "导出全量",
        ExportCandidate(sql="SELECT a FROM t", row_count=50, granularity="detail", space_code="sp_a"),
        ctx,
        allowed_spaces=("sp_b",),
    )
    assert not space_dec.allow and space_dec.reason_code == "SPACE_MISMATCH"
    preagg_dec = guard.can_reuse(
        "导出明细清单",
        ExportCandidate(sql="SELECT a FROM fact_agg", row_count=5, granularity="detail"),
        ctx,
    )
    assert not preagg_dec.allow and preagg_dec.reason_code == "GRANULARITY_MISMATCH"

    # Inspector preaggregated_classifier 升级未知/明细预聚合表
    insp = ExcelHitlGranularityInspector(preaggregated_classifier=lambda sql: "preagg_" in sql)
    insp_res = insp(
        HitlDraft(
            draft_id="d1",
            task_kind="excel_export",
            tool_name="delegate_excel_export",
            user_id="u1",
            conversation_uid="c1",
            title="导出清单",
            protected_payload={"sql": "SELECT k, v FROM preagg_summary", "estimated_rows": 4},
        ),
        ToolCallRequest(call_id="c1", name="delegate_excel_export", arguments={"title": "导出清单"}),
        ctx,
    )
    assert not insp_res.ok and insp_res.error_code == "EXCEL_GRANULARITY_MISMATCH"

    # ExcelExportHitlSpec 真实预估结构化 metadata
    req = build_excel_confirm_request(
        HitlDraft(
            draft_id="hitl_excel_001122334455",
            task_kind="excel_export",
            tool_name="delegate_excel_export",
            user_id="u1",
            conversation_uid="c1",
            title="超大明细",
            metadata={"realTotalEstimated": 2_500_000, "sampleRows": 200},
        ),
        spec=ExcelExportHitlSpec(sheet_max_rows=1_000_000, hard_max_rows=1_000_000),
    )
    assert req.metadata["realTotalEstimated"] == 2_500_000
    assert req.metadata["sampleRows"] == 200
    assert req.metadata["estimatedSheetCount"] == 3
    assert req.metadata["exceedsHardMaxRows"] is True

    # 4. AsyncJobManager + ExcelExportExecutor 默认 spool_to_disk=True 闭环（交付后自动删除临时文件）
    spool_dir = tmp_path / "spool"

    async def _fetcher(_p: dict[str, Any], _c: AgentContext) -> tuple[list[str], list[list[Any]]]:
        return ["id", "name"], [[1, "alice"], [2, "bob"]]

    exec_spool = ExcelExportExecutor(
        _fetcher,
        write=ExcelWriteConfig(max_rows=100, temp_dir=spool_dir),
    )
    ledger = InMemoryTaskLedgerStore()
    convs = InMemoryConversationStore()
    await convs.create_conversation(ctx.conversation_uid or "c_xl", user_id="u1", mode="default")
    artifacts = InMemoryArtifactStore()
    mgr = AsyncJobManager(task_ledger=ledger, conversations=convs, artifacts=artifacts)

    rec = await mgr.submit(
        handler=exec_spool,
        task_type="excel_export",
        title="落盘任务",
        payload={"title": "落盘导出"},
        ctx=ctx,
    )
    final_rec = await mgr.wait_for(rec.task_uid)
    assert final_rec is not None and final_rec.status == "succeeded"
    assert list(spool_dir.glob("*")) == []  # delete_source_after_save=True 已原子删除临时文件
    await app.aclose()
    assert ExcelExportCapability(_fetcher).version == "1.1.0rc3"


async def test_m17_review_regressions_and_uncovered_branches(tmp_path: Path) -> None:
    """回归覆盖 Wave 2 审查 P1/P2 与边界路径：串态隔离、NULL 日期分块、LIMIT 剥离、-- 注释、坏 JSON 与落盘异常清理。"""
    # 1. P1-1 & P2-2: 0-LLM on_revise 返回 RouteHitlPause 后清理 _prev_draft 防串态，且隐藏 toolName/清理摘要
    app = _dummy_app()
    ctx = app.create_context(user_id="u1", username="alice", conversation_uid="c_reg", mode="default")
    mode = ModeSpec(name="default", system_prompt="sys")
    store = InMemoryHitlDraftStore()

    async def _revise_pause(
        draft: HitlDraft,
        _vals: dict[str, Any],
        _txt: str,
        _ctx: AgentContext,
    ) -> RouteHitlPause:
        return RouteHitlPause(
            request=HitlRequestPayload(
                request_id=draft.draft_id,
                kind="form",
                prompt="原地修订",
                allow_custom_input=False,
                metadata={"toolName": "delegate_excel_export", "spaceCode": "secret"},
            )
        )

    hook = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_excel_export",),
            task_kind="excel_export",
            draft_store=store,
            request_builder=lambda d, _c: HitlRequestPayload(request_id=d.draft_id, kind="form", prompt="p"),
            callbacks=HitlCallbacks(on_revise=_revise_pause),
            ui=HitlUiDefaults(expose_tool_name_in_metadata=False),
        )
    )
    first_v = await hook.before_tool(
        ToolCallRequest(
            call_id="c1",
            name="delegate_excel_export",
            arguments={"title": "首单", "sql": "SELECT old_secret FROM t"},
        ),
        None,
        mode,
        ctx,
    )
    assert isinstance(first_v, ToolPauseHitl)
    rev_v = await hook.route(
        TurnInput(
            message="调整",
            hitl_resolution=HitlResolution(
                request_id=first_v.request.request_id,
                action="revise",
                custom_input="改口径",
            ),
        ),
        mode,
        ctx,
    )
    assert isinstance(rev_v, RouteHitlPause)
    assert "toolName" not in rev_v.request.metadata
    assert "spaceCode" not in rev_v.request.metadata

    # 新发起的独立导出不得继承上一单 round_num 或 protected_payload
    second_v = await hook.before_tool(
        ToolCallRequest(call_id="c2", name="delegate_excel_export", arguments={"title": "新单"}),
        None,
        mode,
        ctx,
    )
    assert isinstance(second_v, ToolPauseHitl)
    fresh_draft = await store.consume(
        second_v.request.request_id,
        user_id="u1",
        conversation_uid="c_reg",
        mode="default",
    )
    assert fresh_draft is not None and fresh_draft.round_num == 1 and fresh_draft.protected_payload == {}

    # 2. P1-2 & P1-3 & P2-1 & P2-5: strip_sample_limit=True 允许后续分块、NULL 日期组不丢数、-- 尾注换行防护、重试与回退
    prep_stripped = prepare_export_sql(
        "SELECT id, dt FROM emp WHERE active = 1 -- 末尾注释\nLIMIT 20",
        max_rows=3,
        strip_sample_limit=True,
        sample_limit_threshold=50,
    )
    assert prep_stripped.limit_stripped is True and prep_stripped.plain_context.outer_limit is None

    # 带无换行 -- 注释的 SQL 经 DateRange 原表探测与 WHERE 注入后仍保持语法合法（不使用派生表 _t_probe）
    prep_comment = prepare_export_sql("SELECT id, dt FROM emp WHERE active = 1 -- trailing comment", max_rows=50)
    ds_null = DateRangeChunkStrategy("dt", min_rows_to_chunk=10)
    null_plan = await ds_null.plan_chunks(
        prepare_export_sql(
            "SELECT id, dt FROM emp WHERE active = 1 LIMIT 10",
            max_rows=50,
            strip_sample_limit=True,
        ),
        probe_query=lambda _sql: asyncio.sleep(
            0,
            result=(("_chunk_dt", "_chunk_cnt"), [(date(2026, 2, 1), 3000), (date(2026, 2, 2), 2000), (None, 120)]),
        ),
    )
    assert any(c.chunk_id == "date_null" and "IS NULL" in c.where_predicate for c in null_plan.chunks)
    # 仅含尾随 -- 注释测试：GROUP BY 探测 SQL 与 WHERE AND 注入均不被注释吞掉
    seen_probe: list[str] = []

    async def _capture_probe(sql: str) -> tuple[tuple[str, ...], list[tuple[Any, ...]]]:
        seen_probe.append(sql)
        return ("_chunk_dt", "_chunk_cnt"), [(None, 3000)]

    only_null_plan = await ds_null.plan_chunks(prep_comment, probe_query=_capture_probe)
    assert "_t_probe" not in seen_probe[0]
    assert "WHERE active = 1 GROUP BY dt" in seen_probe[0]
    assert len(only_null_plan.chunks) == 1 and only_null_plan.chunks[0].chunk_id == "date_null"
    assert "WHERE (active = 1) AND (dt IS NULL)" in only_null_plan.chunks[0].sql

    # stream_chunked_export_rows: probe 异常退回单流 + chunk_wrote_any=False 重试成功 + effective_limit 限流
    attempts = [0]

    async def _probe_fail_then_retry_exec(sql: str, _c: Any) -> tuple[list[str], list[list[Any]]]:
        if "GROUP BY bucket_key" in sql:
            raise RuntimeError("模拟方言探测失败")
        attempts[0] += 1
        if attempts[0] == 1:
            raise TimeoutError("首块写前瞬断")
        return ["id", "dt"], [[1, "d1"], [2, "d2"], [3, "d3"], [4, "d4"]]

    _, retry_it = await stream_chunked_export_rows(
        prep_stripped,
        strategy=KeyPrefixBucketChunkStrategy("id", config=KeyPrefixChunkConfig(min_rows_to_chunk=1)),
        execute_chunk_query=_probe_fail_then_retry_exec,
        max_rows=100,
        max_chunk_retries=1,
    )
    got_retry_rows = [r async for r in retry_it]
    assert attempts[0] == 2 and len(got_retry_rows) == 3  # 尊重 prep_stripped.effective_limit == 3

    # 3. P2-4 & P2-6: RedisHitlDraftStore.delete()、损坏 JSON 清理与无 eval 过期/错属主分支
    now = [1_700_000_000.0]
    rds = _FakeRedis(clock_fn=lambda: now[0], with_eval=False)
    rstore = RedisHitlDraftStore(rds, clock=lambda: now[0])
    rds.kv["hitl:draft:{bad_json}"] = ("{corrupt", None)
    assert await rstore.get("bad_json") is None and "hitl:draft:{bad_json}" not in rds.kv
    d_tmp = HitlDraft(
        draft_id="del_draft_1",
        task_kind="excel_export",
        tool_name="delegate_excel_export",
        user_id="u1",
        conversation_uid="c_reg",
    )
    await rstore.save(d_tmp, ttl_seconds=60)
    assert await rstore.consume("del_draft_1", user_id="u2", conversation_uid="c_reg") is None
    assert await rstore.delete("del_draft_1") is True and await rstore.delete("del_draft_1") is False

    # 4. P2-6: DefaultExportSqlCapturePolicy(promote_multicolumn_sample_to_detail=True) + allow_initial_probe_fallback
    pol_promo = DefaultExportSqlCapturePolicy(
        promote_multicolumn_sample_to_detail=True,
        allow_initial_probe_fallback=True,
    )
    h_promo = ExportCandidateCaptureHook(policy=pol_promo)
    await h_promo.after_tool(
        ToolCallRequest(call_id="p1", name="run_sql", arguments={"sql": "SELECT COUNT(1) AS cnt FROM t"}),
        ToolResult(ok=True, text="ok", data={"rows": [{"cnt": 10}]}),
        None,
        mode,
        ctx,
    )
    await h_promo.after_tool(
        ToolCallRequest(call_id="p2", name="run_sql", arguments={"sql": "SELECT c1, c2, c3 FROM emp LIMIT 3"}),
        ToolResult(ok=True, text="ok", data={"rows": [{"c1": 1, "c2": 2, "c3": 3}, {"c1": 4, "c2": 5, "c3": 6}]}),
        None,
        mode,
        ctx,
    )
    promoted = h_promo.get_candidate(ctx)
    assert promoted is not None and promoted.granularity == "detail"

    # 5. P2-6: ExcelExportExecutor spool_to_disk=False 内存模式 & spool_to_disk=True 异常不留临时文件
    mem_exec = ExcelExportExecutor(
        lambda _p, _c: asyncio.sleep(0, result=(["a", "b"], [[1, 2]])),
        write=ExcelWriteConfig(spool_to_disk=False),
    )
    mem_art = await mem_exec.run("m1", {"title": "内存导出"}, ctx, lambda *_a: asyncio.sleep(0))
    assert mem_art.content is not None and mem_art.file_path is None

    err_dir = tmp_path / "err_spool"

    async def _boom_rows() -> Any:
        yield [1, 2]
        raise RuntimeError("写盘流中断")

    err_exec = ExcelExportExecutor(
        lambda _p, _c: asyncio.sleep(0, result=(["a", "b"], _boom_rows())),
        write=ExcelWriteConfig(spool_to_disk=True, temp_dir=err_dir),
    )
    with pytest.raises(RuntimeError, match="写盘流中断"):
        await err_exec.run("e1", {"title": "异常清理"}, ctx, lambda *_a: asyncio.sleep(0))
    assert list(err_dir.glob("*")) == []
    await app.aclose()
