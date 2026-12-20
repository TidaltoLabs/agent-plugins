"""M36b 重构、markdown-kit 跨生态对齐与生产安全加固回归测试。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest
from tidaltolabs.agent_core import (
    AgentContext,
    CoreError,
    HitlResolution,
    ModeSpec,
    RouteDirectAnswer,
    RouteDispatchAsync,
    RouteHitlPause,
    TurnInput,
)
from tidaltolabs.agent_eval.artifacts import ChartPlaceholderValidator
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter
from tidaltolabs.agent_protocol import HitlOption, HitlRequestPayload
from tidaltolabs.agent_runtime.hitl_store import HitlDraft, InMemoryHitlDraftStore

from tidaltolabs.agent_plugins.excel import KeyPrefixChunkConfig
from tidaltolabs.agent_plugins.excel.dialects import (
    AnsiDialectAdapter,
    DorisDialectAdapter,
    DuckDbDialectAdapter,
    MysqlDialectAdapter,
    PostgresDialectAdapter,
    SqlDialectAdapter,
    SqliteDialectAdapter,
    StarRocksDialectAdapter,
    _BaseDialectAdapter,
    _deduplicate_derived_select_columns,
    _has_embedded_semicolon,
)
from tidaltolabs.agent_plugins.excel.granularity import classify_sql_granularity
from tidaltolabs.agent_plugins.excel.profiler import (
    RichCoverageProfiler,
    StreamingCoverageProfiler,
)
from tidaltolabs.agent_plugins.excel.sql_parser import analyze_plain_select, prepare_export_sql
from tidaltolabs.agent_plugins.excel.strategies import KeyPrefixBucketChunkStrategy
from tidaltolabs.agent_plugins.hitl_confirm import HitlCallbacks, HitlConfirmConfig, MultiRoundHitlConfirmHook
from tidaltolabs.agent_plugins.pdf import PdfClientConfig
from tidaltolabs.agent_plugins.pdf.client import MorphdocError, PdfRenderClient, PdfRenderRequest
from tidaltolabs.agent_plugins.report.postprocess import (
    _is_zero_series_echarts_spec,
    normalize_chart_artifact_payload,
    process_report_markdown_single_pass,
)


def _make_ctx() -> AgentContext:
    return AgentContext(
        user_id="u1",
        username="alice",
        mode="default",
        principal=None,
        conversation_uid="c1",
        run_id="r1",
        llm=LlmRouter(LlmKitConfig()),
    )


def test_safe_sql_lexer_dialects_and_derived_dedup() -> None:
    """验证复用 safe_sql.iter_sql_tokens 后各方言词法、派生表重复列名去重与空壳类兼容。"""
    for cls in (
        AnsiDialectAdapter,
        PostgresDialectAdapter,
        MysqlDialectAdapter,
        StarRocksDialectAdapter,
        DorisDialectAdapter,
        SqliteDialectAdapter,
        DuckDbDialectAdapter,
    ):
        inst = cls()
        assert isinstance(inst, SqlDialectAdapter)
        assert isinstance(inst, _BaseDialectAdapter)

    # 方言特性：PG 美元引号/嵌套块注释、MySQL # 行注释、SQLite/TSQL 方括号标识符
    assert _has_embedded_semicolon("SELECT $$a;b$$ FROM t /* /* nested */ */", dialect="postgres") is False
    assert _has_embedded_semicolon("SELECT 1 # ; comment", dialect="mysql", escape_backslash=True) is False
    assert _has_embedded_semicolon("SELECT [a;b] FROM [t;1]", dialect="tsql") is False
    assert _has_embedded_semicolon("SELECT 1; SELECT 2", dialect="ansi") is True

    # sql_parser 复用 iter_sql_tokens：限定列名、未闭合引号、PG 嵌套注释
    ctx_ok = analyze_plain_select(
        "SELECT t.id FROM db.orders /* /* outer */ */ WHERE t.dt = '2026-01-01'",
        dialect="pg",
    )
    assert ctx_ok.is_plain_select is True and ctx_ok.from_table == "db.orders"
    ctx_unclosed = analyze_plain_select("SELECT $$unterminated FROM t", dialect="postgres")
    assert ctx_unclosed.is_plain_select is False and ctx_unclosed.reason == "UNBALANCED_SQL"

    # granularity 方言透传
    assert classify_sql_granularity("SELECT id FROM t # GROUP BY x", dialect="mysql") == "detail"

    # 派生表重复列名去重（保留合法 SELECT * 与 UNION 不变；覆盖 CASE END / IS NULL / 乘法 * / 单引号别名）
    dedup = _deduplicate_derived_select_columns("SELECT a.id, b.id, a.name AS id FROM a JOIN b ON a.id = b.id")
    assert dedup == "SELECT a.id, b.id AS id_dup_2, a.name AS id_dup_3 FROM a JOIN b ON a.id = b.id"

    edge_dedup = _deduplicate_derived_select_columns(
        "SELECT CASE WHEN x = 1 THEN 'a' ELSE 'b' END, CASE WHEN y = 2 THEN 'c' ELSE 'd' END, "
        "a.flag IS NULL, b.flag IS TRUE, a.amt * 2 AS 'dup', b.amt * 3 AS 'dup' FROM t"
    )
    assert "END AS" not in edge_dedup
    assert "NULL AS" not in edge_dedup
    assert "TRUE AS" not in edge_dedup
    assert "AS dup_dup_2" in edge_dedup

    with_dedup = _deduplicate_derived_select_columns("WITH c AS (SELECT 1 AS x) SELECT x, x FROM c")
    assert with_dedup == "WITH c AS (SELECT 1 AS x) SELECT x, x AS x_dup_2 FROM c"

    wrapped = MysqlDialectAdapter().wrap_hard_limit("SELECT a.id, b.id FROM a JOIN b ON a.id = b.id;", 100)
    assert "AS id_dup_2" in wrapped and wrapped.endswith("LIMIT 100")
    assert MysqlDialectAdapter().wrap_hard_limit("SELECT * FROM orders;", 5) == (
        "SELECT * FROM (SELECT * FROM orders) AS _export_cap_q LIMIT 5"
    )
    union_sql = "SELECT id FROM t1 UNION ALL SELECT id FROM t2"
    assert _deduplicate_derived_select_columns(union_sql) == union_sql


async def test_key_prefix_bucket_sargable_ranges_and_fallbacks() -> None:
    """验证 KeyPrefixBucket 默认 auto 走安全 SUBSTR，显式 range 附带 binary/C collation 并合并区间。"""
    prep = prepare_export_sql("SELECT code, amt FROM t", max_rows=10_000, dialect="postgres")

    async def _probe_mixed(_sql: str) -> tuple[tuple[str, str, str], list[tuple[int, str, int]]]:
        return (
            ("_is_empty", "bucket_key", "cnt"),
            [
                (0, "AB", 10),
                (0, "AA1", 15),
                (0, "AA2", 15),
                (0, "中文!", 10),
            ],
        )

    # 1. 默认 auto 模式（安全优先）：绝不生成无修饰范围区间，保证 PG en_US.UTF-8 / MySQL ai_ci 零重漏行
    strat_auto = KeyPrefixBucketChunkStrategy(
        "code",
        config=KeyPrefixChunkConfig(
            prefix_length=3, cast_type=None, target_rows_per_chunk=100, min_rows_to_chunk=10, dialect="postgres"
        ),
    )
    auto_plan = await strat_auto.plan_chunks(prep, probe_query=_probe_mixed)
    assert len(auto_plan.chunks) == 1
    assert "SUBSTR(code, 1, 3) IN ('AA1', 'AA2', 'AB', '中文!')" == auto_plan.chunks[0].where_predicate

    # 2. 显式 predicate_mode="range"：PG/DuckDB/ANSI 附带 COLLATE "C"，合并相邻前缀并对非 ASCII 回退 SUBSTR
    strat_range = KeyPrefixBucketChunkStrategy(
        "code",
        config=KeyPrefixChunkConfig(
            prefix_length=3,
            cast_type=None,
            target_rows_per_chunk=100,
            min_rows_to_chunk=10,
            dialect="postgres",
            predicate_mode="range",
        ),
    )
    plan = await strat_range.plan_chunks(prep, probe_query=_probe_mixed)
    assert len(plan.chunks) == 1
    pred = plan.chunks[0].where_predicate
    assert "code COLLATE \"C\" = 'AB'" in pred
    assert "(code COLLATE \"C\" >= 'AA1' AND code COLLATE \"C\" < 'AA3')" in pred
    assert "SUBSTR(code, 1, 3) IN ('中文!')" in pred

    # 3. 数值列（默认 auto 且带 CAST）安全走 SUBSTR
    strat_num = KeyPrefixBucketChunkStrategy(
        "order_id",
        config=KeyPrefixChunkConfig(
            prefix_length=2, target_rows_per_chunk=100, min_rows_to_chunk=10, dialect="postgres"
        ),
    )

    async def _probe_num(_sql: str) -> tuple[tuple[str, str, str], list[tuple[int, str, int]]]:
        return (("_is_empty", "bucket_key", "cnt"), [(0, "10", 20), (0, "11", 20)])

    num_plan = await strat_num.plan_chunks(prep, probe_query=_probe_num)
    assert "SUBSTR(CAST(order_id AS TEXT), 1, 2) IN ('10', '11')" in num_plan.chunks[0].where_predicate


def test_profiler_wide_table_oom_limits() -> None:
    """验证宽表画像的列数上限与采样行数上限防护。"""
    headers = [f"col_{i}" for i in range(10)]
    rich = RichCoverageProfiler(
        display_headers=headers,
        raw_headers=headers,
        max_profile_columns=4,
        max_dim_sample_rows=2,
    )
    for r in range(5):
        rich.observe_row([f"v{r}_{i}" for i in range(10)])
    summary = rich.build_summary(
        title="宽表",
        space_name="s",
        truncated=False,
        max_rows_limit=100,
    )
    assert summary["profiledColumnCount"] == 4
    assert summary["profileTruncated"] is True
    # 超出 max_profile_columns 的列仍统计非空率，但不做高基数维度统计
    assert summary["columnCompleteness"][9]["nonNull"] == 5
    assert all(d["column"] not in headers[4:] for d in summary["dimensionDistributions"])
    # max_dim_sample_rows=2 -> 前两行采样后停止计入维度频次
    col0_dim = next(d for d in summary["dimensionDistributions"] if d["column"] == "col_0")
    assert col0_dim["distinctCount"] == 2

    stream = StreamingCoverageProfiler(headers, max_profile_columns=3, max_sample_rows=2)
    stream.observe_row([1] * 10)
    stream.observe_row(["a"] * 10)
    stream.observe_row([True] * 10)
    assert stream.profile_truncated is True
    profiles = stream.finalize()
    assert profiles[0].inferred_type == "mixed"
    assert profiles[0].non_null_count == 3
    assert profiles[5].inferred_type == "unprofiled"
    assert profiles[5].non_null_count == 3


async def test_hitl_revise_preserves_old_draft_on_error_and_config_ctor() -> None:
    """验证修订失败/超时不丢旧草案、并发竞争清理孤立新草案、原地修订不误删与 Config 装配。"""
    store = InMemoryHitlDraftStore()
    now = time.time()
    draft = HitlDraft(
        draft_id="hitl_rpt_111122223333",
        task_kind="rpt",
        tool_name="delegate_rpt",
        user_id="u1",
        conversation_uid="c1",
        mode="default",
        round_num=1,
        max_revisions=3,
        title="初稿",
        public_args={"title": "初稿"},
        protected_payload={"sql": "SELECT 1"},
        created_at=now,
        expires_at=now + 60,
    )
    await store.save(draft, ttl_seconds=60)
    mode = ModeSpec(name="default", system_prompt="sys")
    ctx = _make_ctx()

    # 1. on_revise 抛异常/超时 -> 旧草案必须仍完整保留在 draft_store 中
    async def _failing_revise(*_a: Any) -> Any:
        raise asyncio.TimeoutError("llm timeout")

    cfg_fail = HitlConfirmConfig(
        tool_names=("delegate_rpt",),
        task_kind="rpt",
        draft_store=store,
        request_builder=lambda d, _ctx: HitlRequestPayload(
            request_id=d.draft_id,
            kind="form",
            prompt="确认",
            options=[HitlOption(id="confirm", label="确认"), HitlOption(id="revise", label="修改")],
        ),
        callbacks=HitlCallbacks(on_revise=_failing_revise),
    )
    hook_fail = MultiRoundHitlConfirmHook(config=cfg_fail)
    rev_turn = TurnInput(
        message="改",
        hitl_resolution=HitlResolution(request_id=draft.draft_id, action="revise", custom_input="补章节"),
    )
    with pytest.raises(asyncio.TimeoutError):
        await hook_fail.route(rev_turn, mode, ctx)
    assert await store.get(draft.draft_id) is not None

    # 2. 并发 confirm 抢先消费旧草案时，revise 生成的孤立新草案必须被自动清理
    created_new_id = "hitl_rpt_aaaabbbbcccc"

    async def _racing_revise(d: Any, _vals: dict[str, Any], _txt: str, _ctx: AgentContext) -> Any:
        new_draft = HitlDraft(
            draft_id=created_new_id,
            task_kind=d.task_kind,
            tool_name=d.tool_name,
            user_id=d.user_id,
            conversation_uid=d.conversation_uid,
            mode=d.mode,
            round_num=d.round_num + 1,
            max_revisions=d.max_revisions,
            title="新稿",
            public_args=dict(d.public_args),
            protected_payload=dict(d.protected_payload),
        )
        await store.save(new_draft, ttl_seconds=60)
        # 模拟另一并发请求抢先 confirm 消费旧草案
        await store.consume(d.draft_id, user_id="u1", conversation_uid="c1", mode="default")
        return RouteHitlPause(
            request=HitlRequestPayload(
                request_id=created_new_id,
                kind="form",
                prompt="新确认",
                options=[HitlOption(id="confirm", label="确认")],
            )
        )

    hook_race = MultiRoundHitlConfirmHook(
        config=HitlConfirmConfig(
            tool_names=("delegate_rpt",),
            task_kind="rpt",
            draft_store=store,
            request_builder=cfg_fail.request_builder,
            callbacks=HitlCallbacks(on_revise=_racing_revise),
        )
    )
    race_verdict = await hook_race.route(rev_turn, mode, ctx)
    assert isinstance(race_verdict, RouteDirectAnswer)
    assert await store.get(created_new_id) is None

    # 3. on_revise 返回同 request_id 原地更新时，不得调用 consume() 误删更新后草案
    inplace_id = "hitl_rpt_ddddeeeeffff"
    await store.save(
        HitlDraft(
            draft_id=inplace_id,
            task_kind="rpt",
            tool_name="delegate_rpt",
            user_id="u1",
            conversation_uid="c1",
            mode="default",
            round_num=1,
            max_revisions=3,
            title="原地",
            public_args={},
            protected_payload={},
        ),
        ttl_seconds=60,
    )

    async def _inplace_revise(d: Any, _vals: dict[str, Any], _txt: str, _ctx: AgentContext) -> Any:
        return RouteHitlPause(
            request=HitlRequestPayload(
                request_id=d.draft_id,
                kind="form",
                prompt="已原地更新",
                options=[HitlOption(id="confirm", label="确认")],
            )
        )

    hook_inplace = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_rpt",),
            task_kind="rpt",
            draft_store=store,
            request_builder=cfg_fail.request_builder,
            callbacks=HitlCallbacks(on_revise=_inplace_revise),
        )
    )
    res_in = await hook_inplace.route(
        TurnInput(
            message="改",
            hitl_resolution=HitlResolution(request_id=inplace_id, action="revise", custom_input="改"),
        ),
        mode,
        ctx,
    )
    assert isinstance(res_in, RouteHitlPause)
    assert await store.get(inplace_id) is not None
    # confirm 仍能正常直通发车
    res_cfm = await hook_inplace.route(
        TurnInput(
            message="确认",
            hitl_resolution=HitlResolution(request_id=inplace_id, action="confirm", approved=True),
        ),
        mode,
        ctx,
    )
    assert isinstance(res_cfm, RouteDispatchAsync)

    # 4. 并发双 revise 串行化保护（不出现双执行）与同 request_id 回调期间被 confirm/cancel 消费不复活
    serial_id = "hitl_rpt_1234567890ab"
    await store.save(
        HitlDraft(
            draft_id=serial_id,
            task_kind="rpt",
            tool_name="delegate_rpt",
            user_id="u1",
            conversation_uid="c1",
            mode="default",
            round_num=1,
            max_revisions=2,
            title="并发",
            public_args={},
            protected_payload={},
        ),
        ttl_seconds=60,
    )
    in_flight = 0
    max_in_flight = 0
    calls = 0

    async def _serial_revise(d: Any, _vals: dict[str, Any], _txt: str, _ctx: AgentContext) -> Any:
        nonlocal in_flight, max_in_flight, calls
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        calls += 1
        await asyncio.sleep(0.05)
        in_flight -= 1
        # 第一轮修订将草案消费并创建新 ID；第二轮等待锁释放后复核应直接返回已消费提示
        new_id = "hitl_rpt_999988887777"
        await store.save(
            HitlDraft(
                draft_id=new_id,
                task_kind=d.task_kind,
                tool_name=d.tool_name,
                user_id=d.user_id,
                conversation_uid=d.conversation_uid,
                mode=d.mode,
                round_num=d.round_num + 1,
                max_revisions=d.max_revisions,
                title="并发新",
                public_args={},
                protected_payload={},
            ),
            ttl_seconds=60,
        )
        return RouteHitlPause(
            request=HitlRequestPayload(
                request_id=new_id,
                kind="form",
                prompt="新",
                options=[HitlOption(id="confirm", label="确认")],
            )
        )

    hook_serial = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_rpt",),
            task_kind="rpt",
            draft_store=store,
            request_builder=cfg_fail.request_builder,
            callbacks=HitlCallbacks(on_revise=_serial_revise),
        )
    )
    serial_turn = TurnInput(
        message="改",
        hitl_resolution=HitlResolution(request_id=serial_id, action="revise", custom_input="改"),
    )
    r1, r2 = await asyncio.wait_for(
        asyncio.gather(hook_serial.route(serial_turn, mode, ctx), hook_serial.route(serial_turn, mode, ctx)),
        timeout=2.0,
    )
    assert max_in_flight == 1 and calls == 1
    assert sum(1 for r in (r1, r2) if isinstance(r, RouteHitlPause)) == 1
    assert sum(1 for r in (r1, r2) if isinstance(r, RouteDirectAnswer)) == 1

    # 5. 同 request_id 修订回调执行期间被并发 confirm/cancel 消费 -> 拒绝复活已终结草案
    resurrect_id = "hitl_rpt_555566667777"
    await store.save(
        HitlDraft(
            draft_id=resurrect_id,
            task_kind="rpt",
            tool_name="delegate_rpt",
            user_id="u1",
            conversation_uid="c1",
            mode="default",
            round_num=1,
            max_revisions=3,
            title="防复活",
            public_args={},
            protected_payload={},
        ),
        ttl_seconds=60,
    )

    async def _consumed_during_inplace(d: Any, _vals: dict[str, Any], _txt: str, _ctx: AgentContext) -> Any:
        await store.consume(d.draft_id, user_id="u1", conversation_uid="c1", mode="default")
        return RouteHitlPause(
            request=HitlRequestPayload(
                request_id=d.draft_id,
                kind="form",
                prompt="陈旧复活",
                options=[HitlOption(id="confirm", label="确认")],
            )
        )

    hook_no_res = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_rpt",),
            task_kind="rpt",
            draft_store=store,
            request_builder=cfg_fail.request_builder,
            callbacks=HitlCallbacks(on_revise=_consumed_during_inplace),
        )
    )
    verdict_no_res = await hook_no_res.route(
        TurnInput(
            message="改",
            hitl_resolution=HitlResolution(request_id=resurrect_id, action="revise", custom_input="改"),
        ),
        mode,
        ctx,
    )
    assert isinstance(verdict_no_res, RouteDirectAnswer)


async def test_markdown_kit_alignment_echarts_mermaid_stat_and_pdf() -> None:
    """验证 parse_echarts_fence 修复结果直用、stat items 全零识别、Mermaid option.code 与 Pdf 异常转译。"""
    # 1. parse_echarts_fence 自动修复后的 yaml_fence 必须直接回写（含 theme / height / aspectRatio）
    md = (
        "```echarts\n"
        "version: 1\n"
        "theme: document\n"
        "aspectRatio: 1.6\n"
        "option:\n"
        "  xAxis:\n"
        "    type: category\n"
        "    data: [A, B]\n"
        "  yAxis:\n"
        "    type: value\n"
        "  series:\n"
        "    - name: 指标\n"
        "      type: bar\n"
        "      data: [10, 20]\n"
        "```\n"
    )
    cleaned, echarts_cnt, _ = process_report_markdown_single_pass(md, strict_validate_fences=True)
    assert echarts_cnt == 1
    assert "aspectRatio: 1.6" in cleaned

    # 2. stat 块 items 全零识别与纯文本健康状态卡防误丢弃（包含无 markdown_echarts 兜底分支）
    import sys

    assert _is_zero_series_echarts_spec({"items": [{"label": "A", "value": 0}, {"label": "B", "value": 0.0}]}) is True
    assert _is_zero_series_echarts_spec({"items": [{"label": "A", "value": 0}, {"label": "B", "value": 5}]}) is False
    saved_me = sys.modules.get("tidaltolabs.markdown_echarts")
    sys.modules["tidaltolabs.markdown_echarts"] = None  # type: ignore[assignment]
    try:
        assert _is_zero_series_echarts_spec({"items": [{"label": "状态", "value": "健康"}]}) is False
        assert _is_zero_series_echarts_spec({"items": [{"label": "空", "value": None}]}) is True
    finally:
        if saved_me is None:
            sys.modules.pop("tidaltolabs.markdown_echarts", None)
        else:
            sys.modules["tidaltolabs.markdown_echarts"] = saved_me

    # 3. Mermaid option.code -> diagramCode 归一化；echartsTheme 保留不被丢弃
    norm_mermaid = normalize_chart_artifact_payload(
        {
            "chart_id": "m1",
            "chart_type": "mermaid",
            "title": "流程图",
            "option": {"code": "flowchart LR\n  A-->B", "diagramType": "flowchart"},
        }
    )
    assert norm_mermaid["diagramCode"] == "flowchart LR\n  A-->B"

    norm_echarts = normalize_chart_artifact_payload(
        {
            "chart_id": "c1",
            "chart_type": "echarts",
            "title": "柱图",
            "echarts_theme": "dark",
            "height": "360px",
            "aspectRatio": 1.6,
            "option": {"series": [{"type": "bar", "data": [1]}]},
        }
    )
    assert norm_echarts["echartsTheme"] == "dark"
    assert norm_echarts["height"] == "360px"
    assert norm_echarts["aspectRatio"] == 1.6

    # 4. agent-eval ChartPlaceholderValidator 兼容 Mermaid option.code
    rep = ChartPlaceholderValidator(require_all_charts_referenced=True).validate(
        "见 [[chart:m1]]",
        [{"chartId": "m1", "chartType": "mermaid", "option": {"code": "flowchart LR\n  A-->B"}}],
    )
    assert rep.valid is True

    # 5. PdfRenderClient.build_render_payload / health_check / error_code=None 转译
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(200)))
    pdf_client = PdfRenderClient("http://pdf.local", config=PdfClientConfig(http_client=http))

    def _boom(*_a: Any, **_kw: Any) -> dict[str, Any]:
        raise MorphdocError("MORPHDOC_BAD_INPUT", "非法载荷", status_code=400)

    pdf_client._morphdoc.build_render_payload = _boom  # type: ignore[method-assign]
    with pytest.raises(CoreError) as exc_info:
        pdf_client.build_render_payload(PdfRenderRequest(markdown="# test"))
    assert exc_info.value.error_code == "PDF_BAD_INPUT"
    assert exc_info.value.status_code == 400

    # error_code=None 不得产出字符串 "None"
    err_none = PdfRenderClient._to_core_error(type("E", (), {"error_code": None, "message": "boom"})())
    assert err_none.error_code == "PDF_ERROR"

    async def _health_boom() -> bool:
        raise MorphdocError("MORPHDOC_TIMEOUT", "健康检查超时", status_code=504)

    pdf_client._morphdoc.health_check = _health_boom  # type: ignore[method-assign]
    with pytest.raises(CoreError) as exc_hc:
        await pdf_client.health_check()
    assert exc_hc.value.error_code == "PDF_TIMEOUT"


async def test_hitl_draft_locks_confirm_revise_race_and_before_confirm_preserve() -> None:
    """验证 `_draft_locks` 覆盖 confirm/revise/cancel、前置校验抛错保草案与取消清理孤立新草案。"""
    store = InMemoryHitlDraftStore()
    mode = ModeSpec(name="default", system_prompt="sys")
    ctx = _make_ctx()
    req_builder = lambda d, _ctx: HitlRequestPayload(  # noqa: E731
        request_id=d.draft_id,
        kind="form",
        prompt="确认",
        options=[HitlOption(id="confirm", label="确认"), HitlOption(id="revise", label="修改")],
    )

    # 1. confirm 与原地 revise 并发竞态：必须由 `_draft_locks` 严格串行化，confirm 拿到修订后最新草案发车
    race_id = "hitl_rpt_1111aaaabbbb"
    await store.save(
        HitlDraft(
            draft_id=race_id,
            task_kind="rpt",
            tool_name="delegate_rpt",
            user_id="u1",
            conversation_uid="c1",
            mode="default",
            round_num=1,
            max_revisions=3,
            title="v1",
            public_args={"version": "v1"},
            protected_payload={"sql": "SELECT 1"},
        ),
        ttl_seconds=60,
    )
    events: list[str] = []
    revise_entered = asyncio.Event()

    async def _inplace_update_revise(d: Any, _vals: dict[str, Any], _txt: str, _ctx: AgentContext) -> Any:
        events.append("revise_start")
        revise_entered.set()
        await asyncio.sleep(0.05)
        updated = HitlDraft(
            draft_id=d.draft_id,
            task_kind=d.task_kind,
            tool_name=d.tool_name,
            user_id=d.user_id,
            conversation_uid=d.conversation_uid,
            mode=d.mode,
            round_num=d.round_num + 1,
            max_revisions=d.max_revisions,
            title="v2",
            public_args={"version": "v2"},
            protected_payload=dict(d.protected_payload),
        )
        await store.save(updated, ttl_seconds=60)
        events.append("revise_end")
        return RouteHitlPause(
            request=HitlRequestPayload(
                request_id=d.draft_id,
                kind="form",
                prompt="v2确认",
                options=[HitlOption(id="confirm", label="确认")],
            )
        )

    def _record_confirm(d: Any, _payload: dict[str, Any], _ctx: AgentContext) -> Any:
        events.append(f"confirm_{d.public_args.get('version')}")
        return None

    hook_lock = MultiRoundHitlConfirmHook(
        config=HitlConfirmConfig(
            tool_names=("delegate_rpt",),
            task_kind="rpt",
            draft_store=store,
            request_builder=req_builder,
            callbacks=HitlCallbacks(
                on_revise=_inplace_update_revise,
                on_before_confirm=_record_confirm,
            ),
        )
    )
    rev_task = asyncio.create_task(
        hook_lock.route(
            TurnInput(
                message="改",
                hitl_resolution=HitlResolution(request_id=race_id, action="revise", custom_input="升级v2"),
            ),
            mode,
            ctx,
        )
    )
    await revise_entered.wait()
    cfm_task = asyncio.create_task(
        hook_lock.route(
            TurnInput(
                message="确认",
                hitl_resolution=HitlResolution(request_id=race_id, action="confirm", approved=True),
            ),
            mode,
            ctx,
        )
    )
    rev_out, cfm_out = await asyncio.wait_for(asyncio.gather(rev_task, cfm_task), timeout=2.0)
    assert isinstance(rev_out, RouteHitlPause)
    assert isinstance(cfm_out, RouteDispatchAsync)
    assert events == ["revise_start", "revise_end", "confirm_v2"]
    assert cfm_out.payload["version"] == "v2"
    assert await store.get(race_id) is None

    # 2. dispatch_payload_builder / on_before_confirm 抛错或返回拒绝时，草案必须完整保留供用户重试
    keep_id = "hitl_rpt_2222ccccdddd"
    await store.save(
        HitlDraft(
            draft_id=keep_id,
            task_kind="rpt",
            tool_name="delegate_rpt",
            user_id="u1",
            conversation_uid="c1",
            mode="default",
            round_num=1,
            max_revisions=3,
            title="保留",
            public_args={"k": "v"},
            protected_payload={"sql": "SELECT 2"},
        ),
        ttl_seconds=60,
    )
    cfm_turn = TurnInput(
        message="确认",
        hitl_resolution=HitlResolution(request_id=keep_id, action="confirm", approved=True),
    )

    def _boom_builder(*_a: Any) -> dict[str, Any]:
        raise RuntimeError("payload build failed")

    hook_build_err = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_rpt",),
            task_kind="rpt",
            draft_store=store,
            request_builder=req_builder,
            callbacks=HitlCallbacks(dispatch_payload_builder=_boom_builder),
        )
    )
    with pytest.raises(RuntimeError, match="payload build failed"):
        await hook_build_err.route(cfm_turn, mode, ctx)
    assert await store.get(keep_id) is not None

    def _boom_guard(*_a: Any) -> Any:
        raise RuntimeError("guard unavailable")

    hook_guard_err = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_rpt",),
            task_kind="rpt",
            draft_store=store,
            request_builder=req_builder,
            callbacks=HitlCallbacks(on_before_confirm=_boom_guard),
        )
    )
    with pytest.raises(RuntimeError, match="guard unavailable"):
        await hook_guard_err.route(cfm_turn, mode, ctx)
    assert await store.get(keep_id) is not None

    def _reject_guard(*_a: Any) -> Any:
        return RouteDirectAnswer(content="配额暂时不足，请稍后重试")

    hook_guard_reject = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_rpt",),
            task_kind="rpt",
            draft_store=store,
            request_builder=req_builder,
            callbacks=HitlCallbacks(on_before_confirm=_reject_guard),
        )
    )
    rej_out = await hook_guard_reject.route(cfm_turn, mode, ctx)
    assert isinstance(rej_out, RouteDirectAnswer) and "配额" in rej_out.content
    assert await store.get(keep_id) is not None

    # 重试正常放行后草案才被消费
    hook_ok = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(tool_names=("delegate_rpt",), task_kind="rpt", draft_store=store, request_builder=req_builder)
    )
    ok_out = await hook_ok.route(cfm_turn, mode, ctx)
    assert isinstance(ok_out, RouteDispatchAsync)
    assert await store.get(keep_id) is None

    # 3. revise 创建新草案后遇 CancelledError，必须经 asyncio.shield 清理孤立新草案并保留旧草案
    cancel_old_id = "hitl_rpt_3333eeeeffff"
    cancel_new_id = "hitl_rpt_4444aaaabbbb"
    await store.save(
        HitlDraft(
            draft_id=cancel_old_id,
            task_kind="rpt",
            tool_name="delegate_rpt",
            user_id="u1",
            conversation_uid="c1",
            mode="default",
            round_num=1,
            max_revisions=3,
            title="旧草案",
            public_args={},
            protected_payload={},
        ),
        ttl_seconds=60,
    )
    orig_consume = store.consume

    async def _cancel_on_consume(*args: Any, **kwargs: Any) -> Any:
        if args and args[0] == cancel_old_id:
            raise asyncio.CancelledError("client disconnected")
        return await orig_consume(*args, **kwargs)

    async def _create_new_revise(d: Any, _vals: dict[str, Any], _txt: str, _ctx: AgentContext) -> Any:
        await store.save(
            HitlDraft(
                draft_id=cancel_new_id,
                task_kind=d.task_kind,
                tool_name=d.tool_name,
                user_id=d.user_id,
                conversation_uid=d.conversation_uid,
                mode=d.mode,
                round_num=d.round_num + 1,
                max_revisions=d.max_revisions,
                title="新草案",
                public_args={},
                protected_payload={},
            ),
            ttl_seconds=60,
        )
        return RouteHitlPause(
            request=HitlRequestPayload(
                request_id=cancel_new_id,
                kind="form",
                prompt="新",
                options=[HitlOption(id="confirm", label="确认")],
            )
        )

    store.consume = _cancel_on_consume  # type: ignore[method-assign]
    try:
        hook_cancel = MultiRoundHitlConfirmHook(
            HitlConfirmConfig(
                tool_names=("delegate_rpt",),
                task_kind="rpt",
                draft_store=store,
                request_builder=req_builder,
                callbacks=HitlCallbacks(on_revise=_create_new_revise),
            )
        )
        with pytest.raises(asyncio.CancelledError):
            await hook_cancel.route(
                TurnInput(
                    message="改",
                    hitl_resolution=HitlResolution(request_id=cancel_old_id, action="revise", custom_input="改"),
                ),
                mode,
                ctx,
            )
    finally:
        store.consume = orig_consume  # type: ignore[method-assign]
    assert await store.get(cancel_old_id) is not None
    assert await store.get(cancel_new_id) is None

    # 4. on_before_confirm 返回新草案 RouteHitlPause 时遇 consume 返回 None 清理孤立新草案
    guard_old_id = "hitl_rpt_5555aaaabbbb"
    guard_new_id = "hitl_rpt_6666ccccdddd"
    await store.save(
        HitlDraft(
            draft_id=guard_old_id,
            task_kind="rpt",
            tool_name="delegate_rpt",
            user_id="u1",
            conversation_uid="c1",
            mode="default",
            round_num=1,
            max_revisions=3,
            title="旧",
            public_args={},
            protected_payload={},
        ),
        ttl_seconds=60,
    )

    async def _guard_new_pause(d: Any, _payload: dict[str, Any], _ctx: AgentContext) -> Any:
        await store.save(
            HitlDraft(
                draft_id=guard_new_id,
                task_kind=d.task_kind,
                tool_name=d.tool_name,
                user_id=d.user_id,
                conversation_uid=d.conversation_uid,
                mode=d.mode,
                round_num=d.round_num + 1,
                max_revisions=d.max_revisions,
                title="新",
                public_args={},
                protected_payload={},
            ),
            ttl_seconds=60,
        )
        await orig_consume(d.draft_id, user_id="u1", conversation_uid="c1", mode="default")
        return RouteHitlPause(
            request=HitlRequestPayload(
                request_id=guard_new_id,
                kind="form",
                prompt="新确认",
                options=[HitlOption(id="confirm", label="确认")],
            )
        )

    hook_guard_pause = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_rpt",),
            task_kind="rpt",
            draft_store=store,
            request_builder=req_builder,
            callbacks=HitlCallbacks(on_before_confirm=_guard_new_pause),
        )
    )
    gp_out = await hook_guard_pause.route(
        TurnInput(
            message="确认",
            hitl_resolution=HitlResolution(request_id=guard_old_id, action="confirm", approved=True),
        ),
        mode,
        ctx,
    )
    assert isinstance(gp_out, RouteDirectAnswer)
    assert await store.get(guard_new_id) is None


async def test_key_prefix_range_fallback_and_safe_sql_dialect_reuse() -> None:
    """验证 MySQL/StarRocks/Doris 显式 range 强制回退 SUBSTR 及 safe_sql 归一化/closed 复用。"""

    async def _probe_ascii(_sql: str) -> tuple[tuple[str, str, str], list[tuple[int, str, int]]]:
        return (("_is_empty", "bucket_key", "cnt"), [(0, "AA1", 15), (0, "AA2", 15), (0, "AB", 10)])

    for dialect_name in ("mysql", "starrocks", "sr", "doris"):
        prep = prepare_export_sql("SELECT code, amt FROM t", max_rows=10_000, dialect=dialect_name)
        strat = KeyPrefixBucketChunkStrategy(
            "code",
            config=KeyPrefixChunkConfig(
                prefix_length=3,
                cast_type=None,
                target_rows_per_chunk=100,
                min_rows_to_chunk=10,
                dialect=dialect_name,
                predicate_mode="range",
            ),
        )
        plan = await strat.plan_chunks(prep, probe_query=_probe_ascii)
        assert len(plan.chunks) == 1
        pred = plan.chunks[0].where_predicate
        assert pred == "SUBSTR(code, 1, 3) IN ('AA1', 'AA2', 'AB')", f"{dialect_name}: {pred}"

    # SQLite 具备 COLLATE BINARY，仍支持显式 range 合并
    prep_sq = prepare_export_sql("SELECT code, amt FROM t", max_rows=10_000, dialect="sqlite")
    strat_sq = KeyPrefixBucketChunkStrategy(
        "code",
        config=KeyPrefixChunkConfig(
            prefix_length=3,
            cast_type=None,
            target_rows_per_chunk=100,
            min_rows_to_chunk=10,
            dialect="sqlite",
            predicate_mode="range",
        ),
    )
    plan_sq = await strat_sq.plan_chunks(prep_sq, probe_query=_probe_ascii)
    assert "(code COLLATE BINARY >= 'AA1' AND code COLLATE BINARY < 'AA3')" in plan_sq.chunks[0].where_predicate

    # 方言简称归一化（pg -> postgres, sr -> starrocks）与 SqlToken.closed 未闭合块注释拦截
    ctx_pg = analyze_plain_select("SELECT $$a;b$$ AS x FROM t /* /* nested */ */", dialect="pg")
    assert ctx_pg.is_plain_select is True
    ctx_sr = analyze_plain_select(r"SELECT 'it\'s' AS x FROM t # trailing comment", dialect="sr")
    assert ctx_sr.is_plain_select is True
    ctx_unclosed_comment = analyze_plain_select("SELECT id FROM t /* unclosed", dialect="pg")
    assert ctx_unclosed_comment.is_plain_select is False and ctx_unclosed_comment.reason == "UNBALANCED_SQL"

    # granularity 方言简称透传与多 CTE 主查询定位（复用 dialects._skip_leading_ctes）
    assert classify_sql_granularity("SELECT id FROM t # GROUP BY x", dialect="sr") == "detail"
    assert classify_sql_granularity("SELECT $$GROUP BY x$$ AS s FROM t", dialect="pg") == "detail"
    cte_sql = "WITH c1(a) AS (SELECT COUNT(*) AS a FROM t1), c2 AS (SELECT a FROM c1) SELECT a FROM c2"
    assert classify_sql_granularity(cte_sql, dialect="pg") == "detail"
    assert classify_sql_granularity("WITH c AS (SELECT 1", dialect="pg") == "unknown"
