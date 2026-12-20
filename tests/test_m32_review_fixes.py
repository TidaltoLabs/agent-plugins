"""M32 独立审查（NEEDS_FIX）5 项 P1 与高价值 P2 确定性回归测试。"""

from __future__ import annotations

import asyncio
import importlib.metadata
from collections.abc import AsyncIterator, Sequence
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from tidaltolabs.agent_core import AgentRuntimeApp, ModeSpec
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter, ModelSpec, ProviderConfig, RouterOptions, SlotBinding
from tidaltolabs.agent_protocol import HitlOption, HitlRequestPayload
from tidaltolabs.agent_runtime import InMemoryScheduleStore, ScheduledJobRecord
from tidaltolabs.agent_runtime.hitl_store import InMemoryHitlDraftStore

from tidaltolabs.agent_plugins.excel.cells import sanitize_spreadsheet_cell
from tidaltolabs.agent_plugins.excel.chunker import (
    _build_single_stream_probe_sql,
    stream_chunked_export_rows,
)
from tidaltolabs.agent_plugins.excel.dialects import AnsiDialectAdapter, MysqlDialectAdapter
from tidaltolabs.agent_plugins.excel.sql_parser import (
    _inject_where_predicate,
    analyze_plain_select,
    prepare_export_sql,
)
from tidaltolabs.agent_plugins.hitl_confirm import (
    HitlCallbacks,
    HitlConfirmConfig,
    HitlPolicyConfig,
    MultiRoundHitlConfirmHook,
    strip_protected_dict_keys,
)
from tidaltolabs.agent_plugins.pdf import PdfClientConfig
from tidaltolabs.agent_plugins.pdf.client import PdfCapability, PdfRenderClient
from tidaltolabs.agent_plugins.registry import (
    PLUGIN_ENTRY_POINT_GROUP,
    PluginDescriptor,
    discover_plugins,
)
from tidaltolabs.agent_plugins.report.postprocess import repair_markdown_tables_outside_fences
from tidaltolabs.agent_plugins.safety.guard import SemanticSafetyRechecker, extract_window_batches
from tidaltolabs.agent_plugins.scheduler.capability import (
    SchedulerCapability,
    build_headless_schedule_trigger,
)


def _mock_router(handler: Any) -> LlmRouter:
    return LlmRouter(
        LlmKitConfig(
            providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
            models={"p/m": ModelSpec(id="p/m", provider="p", model_name="m", kind="chat", api="openai-completions")},
            slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/m")},
        ),
        options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))),
    )


def test_p1_1_single_stream_probe_preserves_dynamic_column() -> None:
    """P1-1：非 PlainSelect 经 preserve_dynamic_column 改写后，单流探针 SQL 必须保留动态列注入。"""
    raw = "WITH c AS (SELECT 1 AS a) SELECT a FROM c"
    prepared = prepare_export_sql(
        raw,
        max_rows=10,
        preserve_dynamic_column=lambda s: s.replace("SELECT a FROM c", "SELECT a, 1 AS _dyn FROM c"),
        dialect="ansi",
    )
    assert prepared.hard_limit_wrapped is True
    assert "_dyn" in prepared.base_sql
    probe_sql = _build_single_stream_probe_sql(prepared, 10, AnsiDialectAdapter())
    assert "_dyn" in probe_sql
    assert "LIMIT 11" in probe_sql


def test_p1_2_and_p1_3_hitl_case_insensitive_and_cycle_safe_sanitize() -> None:
    """P1-2 & P1-3：受保护键大小写无关剥离，自引用环与超深嵌套不抛 RecursionError 且允许 DAG 共享引用。"""
    cleaned = strip_protected_dict_keys(
        {
            "SQL": "SELECT *",
            "Ticket_Id": "t1",
            "ticketId": "t2",
            "sql": "hidden",
            "SafeTitle": "订单明细",
            "nested": {"EXPORT_TICKET": "secret", "ok": 1},
        },
        ("sql", "ticket_id", "export_ticket"),
    )
    assert cleaned == {"SafeTitle": "订单明细", "nested": {"ok": 1}}

    # 循环引用映射不崩溃
    cyclic: dict[str, Any] = {"ok": 1, "SQL": "secret"}
    cyclic["self"] = cyclic
    res_cyclic = strip_protected_dict_keys(cyclic, ("sql",))
    assert res_cyclic["ok"] == 1
    assert "SQL" not in res_cyclic
    assert res_cyclic["self"] == "[REDACTED_CYCLE]"

    # DAG 共享非环引用不被误判为循环
    shared = {"label": "ok", "sql": "drop"}
    dag = {"left": shared, "right": shared}
    res_dag = strip_protected_dict_keys(dag, ("sql",))
    assert res_dag == {"left": {"label": "ok"}, "right": {"label": "ok"}}

    # 超深嵌套安全截断
    deep: dict[str, Any] = {"sql": "secret"}
    cur = deep
    for _ in range(80):
        nxt: dict[str, Any] = {"sql": "secret"}
        cur["child"] = nxt
        cur = nxt
    res_deep = strip_protected_dict_keys(deep, ("sql",))
    assert "secret" not in str(res_deep)
    assert "[REDACTED_DEPTH]" in str(res_deep)


async def test_p1_4_safety_fail_open_does_not_cancel_violating_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-4：fail_open 多批并发复核时，第 1 批超时不得取消第 2 批并放行明确违规。"""
    rechecker = SemanticSafetyRechecker(
        timeout_seconds=0.5,
        max_excerpt_chars=500,
        window_radius=120,
        max_concurrency=2,
        failure_policy="fail_open",
    )
    call_idx = 0

    async def _fake_judgment(*_a: Any, **_kw: Any) -> Any:
        nonlocal call_idx
        call_idx += 1
        my_idx = call_idx
        if my_idx == 1:
            return SimpleNamespace(outcome="error", value=None, error="timeout")
        await asyncio.sleep(0.05)
        return SimpleNamespace(outcome="ok", value={"is_violation": True, "reason": "确认违规"}, error=None)

    monkeypatch.setattr("tidaltolabs.agent_plugins.safety.guard.run_judgment", _fake_judgment)
    router = _mock_router(lambda _r: httpx.Response(200, json={}))
    res = await asyncio.wait_for(
        rechecker.recheck(
            "x" * 2200,
            ("触发",),
            router=router,
            spans=[(10, 12, "触发"), (1500, 1502, "触发")],
        ),
        timeout=2.0,
    )
    assert res.blocked is True
    assert res.stage == "semantic"
    assert res.reason == "确认违规"


def test_p1_5_sql_parser_escape_backslash_and_trailing_comment_semicolon() -> None:
    """P1-5：ANSI 反斜杠不转义与尾随注释前分号均不应误判。"""
    ctx_bs = analyze_plain_select(r"SELECT a FROM t WHERE p = 'C:\' ORDER BY a")
    assert ctx_bs.is_plain_select is True
    assert ctx_bs.has_order_by is True

    ctx_mysql = analyze_plain_select(r"SELECT a FROM t WHERE p = 'C:\' ORDER BY a", dialect="mysql")
    assert ctx_mysql.is_plain_select is False
    assert ctx_mysql.reason == "UNBALANCED_SQL"

    ctx_comment = analyze_plain_select("SELECT a FROM t WHERE x = 1; -- trailing comment")
    assert ctx_comment.is_plain_select is True
    assert ctx_comment.reason == "OK"


def test_p2_cells_dialects_extract_batches_and_tables() -> None:
    """P2：全角/BOM/零宽公式前缀转义、方言内嵌分号拒绝、滑窗批长不超预算与 2 列表格不吞正文。"""
    for prefix in ("\u3000", "\ufeff", "\u200b"):
        assert str(sanitize_spreadsheet_cell(f"{prefix}=SUM(A1:A2)")).startswith("'")

    # 方言包裹拒绝顶层内嵌分号，但允许字符串内分号
    ansi = AnsiDialectAdapter()
    assert "LIMIT 10" in ansi.wrap_hard_limit("SELECT ';' AS s FROM t", 10)
    with pytest.raises(ValueError, match="内嵌分号"):
        ansi.wrap_hard_limit("SELECT 1; DROP TABLE t", 10)
    mysql = MysqlDialectAdapter()
    assert "LIMIT 1" in mysql.build_exists_probe_sql(r"SELECT '\';' AS s FROM t")

    # extract_window_batches 计入 prefix 后每批严格不超过 max_excerpt_chars
    batches, _overflow = extract_window_batches(
        "a" * 3000,
        ("a",),
        spans=[(10, 12, "a"), (1500, 1502, "a"), (2900, 2902, "a")],
        window_radius=300,
        max_excerpt_chars=500,
        max_batches=10,
    )
    assert all(len(b) <= 500 for b in batches)

    # 2 列表格下方空 1 行接普通含单 `|` 正文不被误吞为表格行
    md = "列A | 列B\n---|---\n1 | 2\n\n请对比 A | B 两个方案。"
    repaired = repair_markdown_tables_outside_fences(md)
    assert "\n\n请对比 A | B 两个方案。" in repaired


async def test_p2_chunker_aclose_and_hitl_max_rev_zero_and_enricher() -> None:
    """P2：分块提前达上限调用 aclose()，max_revisions=0 禁自定义输入，draft_enricher 递归脱敏 metadata。"""
    closed = False

    async def _gen() -> AsyncIterator[Sequence[Any]]:
        nonlocal closed
        try:
            for i in range(100):
                yield [i]
        finally:
            closed = True

    async def _exec_chunk(_s: str, _c: Any) -> tuple[list[str], AsyncIterator[Sequence[Any]]]:
        return (["id"], _gen())

    prepared = prepare_export_sql("SELECT id FROM t", max_rows=2, dialect="ansi")
    _cols, rows_it = await stream_chunked_export_rows(
        prepared,
        strategy=None,
        execute_chunk_query=_exec_chunk,
        max_rows=2,
        dialect="ansi",
    )
    out = [r async for r in rows_it]
    assert len(out) == 2
    assert closed is True

    # max_revisions=0 => allow_custom_input=False 且 draft_enricher metadata 递归脱敏
    store = InMemoryHitlDraftStore()
    hook = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("export_x",),
            task_kind="test_p2",
            draft_store=store,
            request_builder=lambda d, _ctx: HitlRequestPayload(
                request_id=d.draft_id,
                kind="approval",
                prompt="确认",
                options=[HitlOption(id="confirm", label="确认"), HitlOption(id="revise", label="修改")],
                metadata=d.metadata,
            ),
            policy=HitlPolicyConfig(max_revisions=0),
            callbacks=HitlCallbacks(
                draft_enricher=lambda _d, _c, _ctx: {
                    "metadata": {"safe": 1, "nested": {"SQL": "SELECT secret", "ok": True}}
                },
            ),
        )
    )
    router = _mock_router(lambda _r: httpx.Response(200, json={}))
    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="data", system_prompt="sys"))
    ctx = app.create_context(user_id="u1", username="alice", mode="data")
    verdict = await hook.before_tool(
        SimpleNamespace(call_id="c1", name="export_x", arguments={"title": "报表", "sql": "SELECT 1"}),  # type: ignore[arg-type]
        None,
        app.get_mode("data"),
        ctx,
    )
    assert verdict.kind == "pause_hitl"
    assert verdict.request.allow_custom_input is False
    assert all(opt.id != "revise" for opt in verdict.request.options)
    assert verdict.request.metadata["nested"] == {"ok": True}
    assert "SQL" not in str(verdict.request.metadata)
    await app.aclose()


async def test_final_review_top_level_casefold_and_mysql_escape_regressions() -> None:
    """终审回归：顶层受保护键大小写隔离、MySQL preserve_top_n/WHERE 注入/wrap_hard_limit 反斜杠转义。"""
    # 1. hitl_confirm before_tool 顶层受保护键大小写无关分流（含 SQL + sql 混传）
    store = InMemoryHitlDraftStore()
    hook = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("export_x",),
            task_kind="test_top_case",
            draft_store=store,
            request_builder=lambda d, _ctx: HitlRequestPayload(
                request_id=d.draft_id,
                kind="approval",
                prompt="确认",
                options=[HitlOption(id="confirm", label="确认")],
            ),
        )
    )
    router = _mock_router(lambda _r: httpx.Response(200, json={}))
    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="data", system_prompt="sys"))
    ctx = app.create_context(user_id="u1", username="alice", mode="data")
    verdict = await hook.before_tool(
        SimpleNamespace(
            call_id="c_top",
            name="export_x",
            arguments={
                "SQL": "SELECT secret",
                "Ticket_Id": "t1",
                "ticketId": "t2",
                "title": "x",
            },
        ),  # type: ignore[arg-type]
        None,
        app.get_mode("data"),
        ctx,
    )
    assert verdict.kind == "pause_hitl"
    saved = await store.get(verdict.request.request_id)
    assert saved is not None
    assert saved.public_args == {"title": "x"}
    assert saved.protected_payload == {"SQL": "SELECT secret", "Ticket_Id": "t1", "ticketId": "t2"}

    v_mix = await hook.before_tool(
        SimpleNamespace(
            call_id="c_mix",
            name="export_x",
            arguments={"SQL": "SELECT upper", "sql": "SELECT lower", "title": "y"},
        ),  # type: ignore[arg-type]
        None,
        app.get_mode("data"),
        ctx,
    )
    assert v_mix.kind == "pause_hitl"
    saved_mix = await store.get(v_mix.request.request_id)
    assert saved_mix is not None and saved_mix.public_args == {"title": "y"}
    assert saved_mix.protected_payload == {"SQL": "SELECT upper", "sql": "SELECT lower"}
    await app.aclose()

    # 2. MySQL preserve_top_n 与 _inject_where_predicate 反斜杠转义边界
    prep_top = prepare_export_sql(
        r"SELECT a FROM t WHERE s = 'foo\' -- still' ORDER BY a LIMIT 5; -- trail",
        max_rows=100,
        preserve_top_n=True,
        user_goal="前5条",
        dialect="mysql",
    )
    assert "ORDER BY a LIMIT 5" in prep_top.sql and "foo\\' -- still" in prep_top.sql

    p_ctx = analyze_plain_select(r"SELECT a FROM t WHERE s = 'a\' ORDER BY x' AND y = 1", dialect="mysql")
    injected = _inject_where_predicate(
        r"SELECT a FROM t WHERE s = 'a\' ORDER BY x' AND y = 1",
        "z = 2",
        ctx=p_ctx,
        escape_backslash=True,
    )
    assert injected == r"SELECT a FROM t WHERE (s = 'a\' ORDER BY x' AND y = 1) AND (z = 2)"

    # 3. MysqlDialectAdapter.wrap_hard_limit / build_exists_probe_sql 透传 dialect
    wrapped = MysqlDialectAdapter().wrap_hard_limit(r"SELECT 'foo\'' AS s FROM t; -- trail", 10)
    assert r"SELECT 'foo\'' AS s FROM t" in wrapped and wrapped.endswith("LIMIT 10")
    exists_sql = MysqlDialectAdapter().build_exists_probe_sql(r"SELECT 'foo\'' AS s FROM t; -- trail")
    assert r"SELECT 'foo\'' AS s FROM t" in exists_sql and exists_sql.endswith("LIMIT 1")

    # 4. _safe_subquery_fragment 透传 escape_backslash=True 不误判字符串内 --
    from tidaltolabs.agent_plugins.excel.sql_parser import _safe_subquery_fragment

    frag = _safe_subquery_fragment(r"s = 'foo\' -- still'", escape_backslash=True)
    assert frag == r"s = 'foo\' -- still'"


async def test_p2_pdf_recursive_sanitize_registry_isolation_and_scheduler() -> None:
    """P2：PDF 摘要递归脱敏、registry 重名/坏入口隔离、scheduler 空串 prompt 拒改与取消占位。"""
    router = _mock_router(lambda _r: httpx.Response(200, json={}))
    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="data", system_prompt="sys"))
    ctx = app.create_context(user_id="u1", username="alice", mode="data")

    pdf_client = PdfRenderClient(
        "http://pdf.local",
        config=PdfClientConfig(
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))
        ),
    )
    PdfCapability(pdf_client).install(app)
    pdf_tool = app.registry.get("delegate_pdf_export")
    assert pdf_tool is not None
    res_pdf = await pdf_tool.handler(
        {"title": "文档", "markdown": "# secret", "nested": {"markdown": "# inner", "SQL": "SELECT 1", "keep": "yes"}},
        ctx,
    )
    sp = res_pdf.extra_events[0]["data"]["summaryPayload"]
    assert "markdown" not in sp and "markdown" not in sp["nested"] and "SQL" not in sp["nested"]
    assert sp["nested"]["keep"] == "yes" and sp["markdownLength"] == len("# secret")
    await pdf_client.aclose()

    # registry：损坏 entry point 隔离 + 同名去重
    good_1 = PluginDescriptor(name="dup_p", layer="control_plane", module="m1", description="first")
    good_2 = PluginDescriptor(name="dup_p", layer="control_plane", module="m2", description="second")

    class _FakeEp:
        def __init__(self, name: str, val: Any = None, err: Exception | None = None) -> None:
            self.name = name
            self._val = val
            self._err = err

        def load(self) -> Any:
            if self._err is not None:
                raise self._err
            return self._val

    orig_eps = importlib.metadata.entry_points
    try:
        importlib.metadata.entry_points = lambda *, group="": [  # type: ignore[assignment]
            _FakeEp("broken", err=RuntimeError("boom")),
            _FakeEp("d1", val=good_1),
            _FakeEp("d2", val=good_2),
        ]
        found = discover_plugins(group=PLUGIN_ENTRY_POINT_GROUP)
        assert len(found) == 1 and found[0].description == "first"
    finally:
        importlib.metadata.entry_points = orig_eps

    # scheduler：显式 prompt="" 返回 INVALID_SCHEDULE；CancelledError 写入取消占位
    from datetime import datetime, timezone

    s_store = InMemoryScheduleStore()
    rec = ScheduledJobRecord(
        job_uid="j1",
        name="日报",
        interval_seconds=60,
        next_run_at=datetime.now(timezone.utc),
        prompt="原指令",
        owner_id="u1",
    )
    await s_store.upsert_job(rec)
    SchedulerCapability(s_store).install(app)
    upd_tool = app.registry.get("schedule_update_job")
    assert upd_tool is not None
    upd_res = await upd_tool.handler({"job_uid": "j1", "prompt": ""}, ctx)
    assert upd_res.ok is False and upd_res.error_code == "INVALID_SCHEDULE"

    appended: list[str] = []

    class _FakeConvs:
        async def get_conversation(self, _cid: str) -> Any:
            return None

        async def create_conversation(self, _cid: str, **_kw: Any) -> Any:
            return SimpleNamespace(conversation_uid="conv_cancel")

        async def append_messages(self, _cid: str, msgs: list[Any]) -> None:
            for m in msgs:
                for b in m.blocks:
                    appended.append(b.text)

    class _CancelApp:
        async def run_turn(self, *_a: Any, **_kw: Any) -> AsyncIterator[Any]:
            raise asyncio.CancelledError("user cancelled")
            yield  # pragma: no cover

    trig = build_headless_schedule_trigger(_CancelApp(), conversations=_FakeConvs())  # type: ignore[arg-type]
    with pytest.raises(asyncio.CancelledError):
        await trig(rec)
    assert any("已取消" in txt for txt in appended)
    await app.aclose()
