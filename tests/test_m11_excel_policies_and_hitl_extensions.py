"""M11 (1.0.0b5) agent-plugins Excel ET 捕获/快车道守卫与 HITL LT 自纠偏扩展点单元测试。"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Any

import httpx
from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    HitlResolution,
    ModeSpec,
    SubagentArtifactCollector,
    SubagentSpec,
    ToolCallRequest,
    ToolResult,
    TurnInput,
    local_tool,
)
from tidaltolabs.agent_core.hooks import RouteDirectAnswer
from tidaltolabs.agent_llm import (
    LlmKitConfig,
    LlmRouter,
    ModelSpec,
    ProviderConfig,
    RouterOptions,
    SlotBinding,
)
from tidaltolabs.agent_protocol import HitlRequestEventPayload
from tidaltolabs.agent_runtime.hitl_store import HitlDraft, InMemoryHitlDraftStore

from tidaltolabs.agent_plugins.excel import (
    DefaultExportSqlCapturePolicy,
    ExcelExportCapability,
    ExcelExportConfig,
    ExcelExportHitlSpec,
    ExcelHitlConfig,
    ExcelHitlGranularityInspector,
    ExportCandidate,
    ExportCandidateCaptureHook,
    GranularityAwareFastlaneGuard,
    build_excel_confirm_request,
    classify_sql_granularity,
    detect_detail_intent,
)
from tidaltolabs.agent_plugins.hitl_confirm import (
    DraftInspectionResult,
    HitlCallbacks,
    HitlConfirmConfig,
    MultiRoundHitlConfirmHook,
)


def _sse_response(chunks: list[dict[str, Any]]) -> httpx.Response:
    lines = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks] + ["data: [DONE]\n\n"]
    return httpx.Response(200, text="".join(lines), headers={"content-type": "text/event-stream"})


def _build_router(handler: Any) -> LlmRouter:
    return LlmRouter(
        LlmKitConfig(
            providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
            models={
                "p/main": ModelSpec(id="p/main", provider="p", model_name="main", kind="chat", api="openai-completions")
            },
            slots={
                "chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/main"),
                "chat.subagent": SlotBinding(slot="chat.subagent", kind="chat", primary="p/main"),
            },
        ),
        options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))),
    )


def test_classify_sql_granularity_all_cases() -> None:
    """验证 SQL 粒度分类器精准识别探查/聚合/明细及窗口函数与字面量边界。"""
    assert classify_sql_granularity("SELECT COUNT(*) FROM dwd_weight_inc", row_count=1) == "probe"
    assert classify_sql_granularity("SELECT MIN(dt), MAX(dt) FROM dwd_weight_inc", row_count=1) == "probe"
    assert classify_sql_granularity("SHOW TABLES") == "probe"
    assert classify_sql_granularity("SELECT * FROM dwd_weight_inc LIMIT 5", row_count=5) == "probe"
    assert classify_sql_granularity("SELECT DISTINCT org_code FROM dwd_weight_inc LIMIT 10") == "probe"

    assert (
        classify_sql_granularity(
            "SELECT org_level, COUNT(*) AS cnt FROM ads_weight_org GROUP BY org_level",
            row_count=3,
        )
        == "aggregate"
    )
    assert (
        classify_sql_granularity(
            "SELECT user_id, record_date, weight_kg FROM dwd_weight_inc WHERE record_date >= '2026-12-01' LIMIT 50",
            row_count=50,
        )
        == "detail"
    )
    # 窗口函数不应被误判为聚合汇总
    assert (
        classify_sql_granularity(
            "SELECT user_id, ROW_NUMBER() OVER (PARTITION BY org_code ORDER BY record_date DESC) AS rn "
            "FROM dwd_weight_inc WHERE record_date >= '2026-12-01'",
            row_count=50,
        )
        == "detail"
    )
    # 字符串字面量或注释中的 GROUP BY 不应触发误判
    assert (
        classify_sql_granularity(
            "/* GROUP BY fake */ SELECT user_id, 'GROUP BY literal' AS note FROM dwd_weight_inc",
            row_count=20,
        )
        == "detail"
    )
    assert detect_detail_intent("请导出全员体检明细清单") is True
    assert detect_detail_intent("按部门汇总人数") is False


async def test_export_candidate_capture_hook_protects_detail_from_probe_and_tiny_agg() -> None:
    """验证主循环捕获钩子：后续探查 SQL、0 行查询与 3 行汇总探查不会覆盖已捕获的明细 SQL。"""
    app = AgentRuntimeApp(llm=_build_router(lambda _r: httpx.Response(200, json={})))
    mode = ModeSpec(name="data", system_prompt="sys")
    ctx = app.create_context(user_id=1, username="u1", mode="data")

    hook = ExportCandidateCaptureHook(DefaultExportSqlCapturePolicy())

    # 1. 首条探查 COUNT(*) 被直接忽略
    await hook.after_tool(
        ToolCallRequest(
            call_id="c1",
            name="run_sql",
            arguments={"sql": "SELECT COUNT(*) FROM dwd_weight_inc", "space_code": "org.weight_drilldown"},
        ),
        ToolResult(ok=True, text="1", data={"rows": [[1500]], "columns": ["cnt"]}),
        None,
        mode,
        ctx,
    )
    assert hook.get_candidate(ctx) is None

    # 2. 明细查询（50 行）成功捕获
    detail_sql = "SELECT user_id, org_name, weight_kg FROM dwd_weight_inc WHERE dt >= '2026-12-01' LIMIT 50"
    await hook.after_tool(
        ToolCallRequest(
            call_id="c2",
            name="run_sql",
            arguments={"sql": detail_sql, "space_code": "org.weight_drilldown"},
        ),
        ToolResult(
            ok=True,
            text="ok",
            data={"total_rows": 50, "columns": ["user_id", "org_name", "weight_kg"]},
        ),
        None,
        mode,
        ctx,
    )
    cand = hook.get_candidate(ctx)
    assert cand is not None
    assert cand.granularity == "detail"
    assert cand.sql == detail_sql

    # 3. 尾随 3 行 GROUP BY 汇总探查不得覆盖明细候选
    await hook.after_tool(
        ToolCallRequest(
            call_id="c3",
            name="run_sql",
            arguments={
                "sql": "SELECT org_level, COUNT(*) FROM ads_weight_org GROUP BY org_level",
                "space_code": "org.weight",
            },
        ),
        ToolResult(ok=True, text="ok", data={"total_rows": 3, "columns": ["org_level", "cnt"]}),
        None,
        mode,
        ctx,
    )
    cand_after_agg = hook.get_candidate(ctx)
    assert cand_after_agg is not None
    assert cand_after_agg.sql == detail_sql

    # 4. 0 行明细查询不得覆盖已有非空明细
    await hook.after_tool(
        ToolCallRequest(
            call_id="c4",
            name="run_sql",
            arguments={"sql": "SELECT user_id FROM dwd_weight_inc WHERE 1=0"},
        ),
        ToolResult(ok=True, text="empty", data={"total_rows": 0, "columns": ["user_id"]}),
        None,
        mode,
        ctx,
    )
    assert hook.get_candidate(ctx) == cand

    # 5. 精修后的非空明细查询可正常更新候选
    refined_sql = "SELECT user_id, org_name, weight_kg, bmi FROM dwd_weight_inc WHERE dt >= '2026-12-07'"
    await hook.after_tool(
        ToolCallRequest(
            call_id="c5",
            name="run_sql",
            arguments={"sql": refined_sql, "space_code": "org.weight_drilldown"},
        ),
        ToolResult(
            ok=True,
            text="ok",
            data={"total_rows": 120, "columns": ["user_id", "org_name", "weight_kg", "bmi"]},
        ),
        None,
        mode,
        ctx,
    )
    final_cand = hook.get_candidate(ctx)
    assert final_cand is not None
    assert final_cand.sql == refined_sql
    assert len(hook.get_history(ctx)) == 5


async def test_export_candidate_capture_hook_as_concurrent_subagent_collector() -> None:
    """验证 ExportCandidateCaptureHook 作为 SubagentArtifactCollector 并发隔离收集子代理 SQL 产物。"""

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        user_txt = str(body["messages"][1]["content"])
        has_tool_msg = any(m.get("role") == "tool" for m in body["messages"])
        tag = "weight" if "体重" in user_txt else "exam"
        if not has_tool_msg:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"tc_{tag}",
                                        "function": {
                                            "name": "run_sql",
                                            "arguments": json.dumps(
                                                {
                                                    "sql": (
                                                        f"SELECT user_id, val FROM dwd_{tag}_inc WHERE dt='2026-12-14'"
                                                    ),
                                                    "space_code": f"org.{tag}_drilldown",
                                                }
                                            ),
                                        },
                                    }
                                ],
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": f"{tag} 完成"}}]},
        )

    @local_tool(
        name="run_sql",
        description="执行 SQL",
        parameters_schema={"type": "object", "properties": {"sql": {"type": "string"}}},
        pack="core",
    )
    async def run_sql(args: dict[str, Any], ctx: AgentContext) -> ToolResult:
        _ = ctx
        await asyncio.sleep(0.01)
        return ToolResult(
            ok=True,
            text="ok",
            data={"total_rows": 88, "columns": ["user_id", "val"], "sql": args["sql"]},
        )

    app = AgentRuntimeApp(llm=_build_router(handler))
    mode = ModeSpec(name="data", system_prompt="SYS")
    app.register_mode(mode)
    app.register_tool(run_sql)

    collector = ExportCandidateCaptureHook()
    assert isinstance(collector, SubagentArtifactCollector)
    ctx = app.create_context(user_id=10, username="u10", mode="data")

    res_w, res_e = await asyncio.gather(
        app.subagent_runner.run(
            SubagentSpec(title="体重", goal="查体重明细", artifact_collectors=(collector,)),
            mode,
            ctx,
        ),
        app.subagent_runner.run(
            SubagentSpec(title="体检", goal="查体检明细", artifact_collectors=(collector,)),
            mode,
            ctx,
        ),
    )

    cand_w = res_w.artifacts.get("excel_export_candidate")
    cand_e = res_e.artifacts.get("excel_export_candidate")
    assert isinstance(cand_w, ExportCandidate) and cand_w.space_code == "org.weight_drilldown"
    assert isinstance(cand_e, ExportCandidate) and cand_e.space_code == "org.exam_drilldown"


def test_granularity_aware_fastlane_guard() -> None:
    """验证快车道守卫在明细意图遇聚合/探查/空候选时准确阻断，口径一致时放行。"""
    app = AgentRuntimeApp(llm=_build_router(lambda _r: httpx.Response(200, json={})))
    ctx = app.create_context(user_id=1, username="u1", mode="data")
    guard = GranularityAwareFastlaneGuard()

    agg = ExportCandidate(sql="SELECT org, COUNT(*) FROM t GROUP BY org", row_count=3, granularity="aggregate")
    det = ExportCandidate(sql="SELECT user_id, weight FROM dwd_weight", row_count=500, granularity="detail")
    probe = ExportCandidate(sql="SELECT COUNT(*) FROM dwd_weight", row_count=1, granularity="probe")
    empty = ExportCandidate(sql="SELECT user_id FROM dwd_weight WHERE 1=0", row_count=0, granularity="detail")

    assert guard.can_reuse("导出明细", None, ctx).reason_code == "NO_CANDIDATE"
    assert guard.can_reuse("导出人员明细清单", agg, ctx).reason_code == "GRANULARITY_MISMATCH"
    assert guard.can_reuse("导出上面的汇总统计表", agg, ctx).allow is True
    assert guard.can_reuse("导出人员明细清单", det, ctx).allow is True
    assert guard.can_reuse("导出数据", probe, ctx).reason_code == "PROBE_ONLY_CANDIDATE"
    assert guard.can_reuse("导出数据", empty, ctx).reason_code == "EMPTY_CANDIDATE"


async def test_hitl_draft_inspector_lt_self_correction_and_granularity_notice() -> None:
    """端到端验证 LT draft_inspector：首轮微小汇总被拒并驱使模型自纠偏重查明细，第二轮弹卡含粒度提示。"""
    call_idx = 0
    seen_tool_feedback: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        body = json.loads(req.content.decode("utf-8"))
        for msg in body.get("messages", []):
            if msg.get("role") == "tool":
                seen_tool_feedback.append(str(msg.get("content") or ""))

        if call_idx == 1:
            # 第一次误用 3 行 GROUP BY 汇总 SQL 发起明细导出
            args = {
                "title": "各部门人员明细清单",
                "sheet_name": "人员明细",
                "sql": "SELECT org_level, COUNT(*) AS cnt FROM ads_org GROUP BY org_level",
                "estimated_rows": 3,
                "columns": ["组织层级", "人数"],
            }
        else:
            # 收到自纠偏报错后改为真正明细表 SQL
            args = {
                "title": "各部门人员明细清单",
                "sheet_name": "人员明细",
                "sql": "SELECT user_id, org_name, weight_kg FROM dwd_weight_inc WHERE dt >= '2026-12-01'",
                "estimated_rows": 520,
                "columns": ["人员编号", "部门名称", "体重(kg)"],
            }
        return _sse_response(
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": f"call_exp_{call_idx}",
                                        "function": {
                                            "name": "delegate_excel_export",
                                            "arguments": json.dumps(args, ensure_ascii=False),
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                },
                {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            ]
        )

    async def _fetcher(_payload: dict[str, Any], _ctx: AgentContext) -> tuple[list[str], list[list[Any]]]:
        return ["人员编号", "体重"], [["U001", Decimal("65.5")]]

    draft_store = InMemoryHitlDraftStore()
    app = AgentRuntimeApp(llm=_build_router(handler))
    app.register_mode(ModeSpec(name="data", system_prompt="sys"))
    ExcelExportCapability(
        _fetcher,
        config=ExcelExportConfig(
            hitl=ExcelHitlConfig(
                require_confirmation=True,
                draft_store=draft_store,
                draft_inspector=ExcelHitlGranularityInspector(tiny_aggregate_max_rows=10, max_self_corrections=2),
                confirm_spec=ExcelExportHitlSpec(show_granularity_notice=True),
            )
        ),
    ).install(app)

    frames = [
        f
        async for f in app.run_turn(
            TurnInput(message="帮我导出各部门人员明细清单", mode="data"),
            user_id="u1",
            conversation_uid="c_lt",
        )
    ]

    assert call_idx == 2
    assert any("EXCEL_GRANULARITY_MISMATCH" in fb or "聚合汇总口径" in fb for fb in seen_tool_feedback)
    hitl = next(f.payload for f in frames if isinstance(f.payload, HitlRequestEventPayload))
    assert "数据粒度：逐条明细数据" in hitl.prompt
    assert hitl.metadata.get("granularity") == "detail"


async def test_hitl_inspector_max_self_corrections_fallback_and_on_before_confirm() -> None:
    """验证自纠偏达上限后降级为告警弹卡、修订轮次 prev_draft 不丢失、以及 on_before_confirm 守卫拦截。"""
    app = AgentRuntimeApp(llm=_build_router(lambda _r: httpx.Response(200, json={})))
    mode = ModeSpec(name="data", system_prompt="sys")
    ctx = app.create_context(user_id=9, username="u9", mode="data")

    store = InMemoryHitlDraftStore()
    inspector = ExcelHitlGranularityInspector(tiny_aggregate_max_rows=10, max_self_corrections=1)

    guard_triggered = False

    def _before_confirm(draft: HitlDraft, payload: dict[str, Any], _ctx: AgentContext) -> RouteDirectAnswer | None:
        nonlocal guard_triggered
        if payload.get("title") == "被拦截标题":
            guard_triggered = True
            return RouteDirectAnswer(content=f"已由前置守卫拦截「{draft.title}」派发。")
        return None

    hook = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_excel_export",),
            task_kind="excel_export",
            draft_store=store,
            request_builder=lambda d, _c: build_excel_confirm_request(d),
            callbacks=HitlCallbacks(draft_inspector=inspector, on_before_confirm=_before_confirm),
        )
    )

    # 模拟处于第 2 轮修订态（prev_draft 存在）
    prev = HitlDraft(
        draft_id="hitl_excel_export_000000000001",
        task_kind="excel_export",
        tool_name="delegate_excel_export",
        user_id="9",
        conversation_uid=ctx.conversation_uid,
        mode="data",
        round_num=1,
        protected_payload={"export_ticket": "tk_keep"},
    )
    ctx.extras[hook._prev_draft_extra_key()] = prev

    bad_call = ToolCallRequest(
        call_id="c1",
        name="delegate_excel_export",
        arguments={
            "title": "被拦截标题",
            "scope_desc": "全员明细清单",
            "sql": "SELECT COUNT(*) FROM dwd_x",
            "estimated_rows": 1,
        },
    )
    # 第 1 次被 inspector 拒绝（自纠偏额度 1/1 耗尽），但 prev_draft 必须安全还原
    v1 = await hook.before_tool(bad_call, None, mode, ctx)
    assert v1.kind == "short_circuit_err"
    assert ctx.extras.get(hook._prev_draft_extra_key()) == prev

    # 第 2 次超过 max_self_corrections=1，自动降级为告警弹卡且保留 round_num=2 与 tk_keep
    v2 = await hook.before_tool(bad_call, None, mode, ctx)
    assert v2.kind == "pause_hitl"
    assert "⚠️ 注意" in v2.request.prompt
    assert v2.request.metadata.get("round") == 2

    saved = await store.get(v2.request.request_id)
    assert saved is not None
    assert saved.protected_payload.get("export_ticket") == "tk_keep"

    # 确认时触发 on_before_confirm 守卫接管裁决
    confirm_turn = TurnInput(
        message="",
        mode="data",
        hitl_resolution=HitlResolution(
            request_id=v2.request.request_id,
            action="confirm",
            approved=True,
        ),
    )
    route_v = await hook.route(confirm_turn, mode, ctx)
    assert guard_triggered is True
    assert isinstance(route_v, RouteDirectAnswer)
    assert "前置守卫拦截" in route_v.content


def test_build_excel_confirm_request_respects_show_granularity_notice_flag() -> None:
    """验证 ExcelExportHitlSpec.show_granularity_notice=False 可关闭确认卡粒度提示文案。"""
    draft = HitlDraft(
        draft_id="hitl_excel_export_abcdef123456",
        task_kind="excel_export",
        tool_name="delegate_excel_export",
        user_id="1",
        conversation_uid="c1",
        title="月度统计",
        public_args={"title": "月度统计", "estimated_rows": 50},
        metadata={"granularity": "aggregate", "inspectionWarnings": ["仅含汇总数据"]},
    )
    req_show = build_excel_confirm_request(draft, spec=ExcelExportHitlSpec(show_granularity_notice=True))
    assert "数据粒度：聚合汇总统计" in req_show.prompt
    assert "⚠️ 注意：仅含汇总数据" in req_show.prompt

    req_hide = build_excel_confirm_request(draft, spec=ExcelExportHitlSpec(show_granularity_notice=False))
    assert "数据粒度：" not in req_hide.prompt
    assert "⚠️ 注意" not in req_hide.prompt
    assert req_hide.metadata.get("granularity") == "aggregate"


def test_draft_inspection_result_defaults() -> None:
    """验证 DraftInspectionResult 构造默认值。"""
    res = DraftInspectionResult()
    assert res.ok is True
    assert res.error_code == "HITL_DRAFT_VALIDATION_FAILED"
    assert res.warnings == ()


def test_classify_sql_granularity_subquery_cte_and_nested_window_edges() -> None:
    """回归验证 P1-1/P2-4：CTE、子查询、嵌套窗口聚合、扩展聚合函数与反斜杠转义边界。"""
    # 含 IN 子查询的 COUNT(*) 仍是探查 SQL，绝不可误判为 detail
    assert (
        classify_sql_granularity(
            "SELECT COUNT(*) FROM dwd_weight WHERE org_id IN (SELECT org_id FROM dim_org)",
            row_count=1,
        )
        == "probe"
    )
    # WHERE 含标量子查询取最新日期的明细查询仍是 detail
    assert (
        classify_sql_granularity(
            "SELECT user_id, weight_kg FROM dwd_weight WHERE dt = (SELECT MAX(dt) FROM dwd_weight)",
            row_count=120,
        )
        == "detail"
    )
    # CTE 内含 GROUP BY 但外层主查询为明细 JOIN -> 仍是 detail
    assert (
        classify_sql_granularity(
            "WITH latest AS (SELECT user_id, MAX(dt) AS max_dt FROM dwd GROUP BY user_id) "
            "SELECT d.user_id, d.weight_kg FROM dwd d JOIN latest l ON d.user_id = l.user_id AND d.dt = l.max_dt",
            row_count=80,
        )
        == "detail"
    )
    # 子查询含 LIMIT 3 但外层无 LIMIT -> 仍是 detail
    assert (
        classify_sql_granularity(
            "SELECT user_id, weight_kg FROM dwd_weight WHERE org_id IN (SELECT org_id FROM dim_org LIMIT 3)",
            row_count=60,
        )
        == "detail"
    )
    # 嵌套函数参数窗口聚合 -> 仍是 detail
    assert (
        classify_sql_granularity(
            "SELECT user_id, SUM(COALESCE(CAST(val AS DOUBLE), 0)) OVER (PARTITION BY org_code) AS s FROM dwd_x",
            row_count=40,
        )
        == "detail"
    )
    # CTE 后的 SELECT DISTINCT LIMIT 10 -> probe
    assert (
        classify_sql_granularity(
            "WITH c AS (SELECT * FROM dwd_x) SELECT DISTINCT org_code FROM c LIMIT 10",
            row_count=10,
        )
        == "probe"
    )
    # 扩展聚合函数 + GROUP BY -> aggregate
    assert (
        classify_sql_granularity(
            "SELECT org_code, group_concat(user_name) FROM dwd_x GROUP BY org_code",
            row_count=5,
        )
        == "aggregate"
    )
    # 反斜杠转义单引号内的 GROUP BY 不误判
    assert (
        classify_sql_granularity(
            r"SELECT user_id, 'it\'s GROUP BY note' AS remark FROM dwd_x",
            row_count=20,
        )
        == "detail"
    )


async def test_capture_hook_dual_mounted_no_double_record_and_refined_detail_replaces() -> None:
    """回归验证 P1-2/P1-5：主循环与子代理同挂不重复记录，且同粒度精修少行明细可覆盖旧明细。"""
    sqls = [
        "SELECT user_id, weight_kg FROM dwd_weight_inc WHERE dt >= '2026-12-01'",
        "SELECT user_id, weight_kg FROM v_weight_filtered WHERE org_code = 'A0102'",
    ]
    step = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal step
        _ = req
        step += 1
        if step <= 2:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": f"tc_sql_{step}",
                                        "function": {
                                            "name": "run_sql",
                                            "arguments": json.dumps({"sql": sqls[step - 1]}),
                                        },
                                    }
                                ],
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "完成"}}]},
        )

    @local_tool(
        name="run_sql",
        description="执行 SQL",
        parameters_schema={"type": "object", "properties": {"sql": {"type": "string"}}},
        pack="core",
    )
    async def run_sql(args: dict[str, Any], ctx: AgentContext) -> ToolResult:
        _ = ctx
        rows = 50 if "dwd_weight_inc" in args["sql"] else 6
        return ToolResult(ok=True, text="ok", data={"total_rows": rows, "columns": ["user_id", "weight_kg"]})

    app = AgentRuntimeApp(llm=_build_router(handler))
    mode = ModeSpec(name="data", system_prompt="SYS")
    app.register_mode(mode)
    app.register_tool(run_sql)

    shared_hook = ExportCandidateCaptureHook(modes=("data",))
    # 同时挂在主循环 pipeline 与子代理 artifact_collectors
    app.register_hook(shared_hook)

    ctx = app.create_context(user_id=11, username="u11", mode="data")
    res = await app.subagent_runner.run(
        SubagentSpec(title="精修明细", goal="先广查再精修", artifact_collectors=(shared_hook,)),
        mode,
        ctx,
    )
    assert res.ok is True
    hist = res.artifacts["excel_export_candidate_history"]
    # 2 次 SQL 调用只记录 2 条（无双挂翻倍）
    assert len(hist) == 2
    # 第二次精修明细（仅 6 行且无 dwd_ 前缀）成功覆盖第一次 50 行宽泛明细
    assert res.artifacts["excel_export_candidate"].sql == sqls[1]


async def test_inspector_uses_latest_user_text_calibrates_hallucinated_rows_and_isolates_turns() -> None:
    """回归验证 P0-2/P0-3/P1-3/P2-5：真实 latest_user_text 识别、实测行数校准防虚报、跨轮额度隔离与混合意图放行。"""
    app = AgentRuntimeApp(llm=_build_router(lambda _r: httpx.Response(200, json={})))
    ctx = app.create_context(user_id=12, username="u12", mode="data")
    inspector = ExcelHitlGranularityInspector(tiny_aggregate_max_rows=10, max_self_corrections=1)

    agg_sql = "SELECT org_level, COUNT(*) AS cnt FROM ads_org GROUP BY org_level"
    # 真实查询仅返回 3 行，但模型在工具参数中虚报 estimated_rows=50000 且标题不含“明细”二字
    ctx.extras["_excel_export_candidate"] = ExportCandidate(sql=agg_sql, row_count=3, granularity="aggregate")
    ctx.latest_user_text = "请帮我导出全体异常人员明细"
    ctx.turn_id = "turn_1"

    draft1 = HitlDraft(
        draft_id="hitl_excel_export_111111111111",
        task_kind="excel_export",
        tool_name="delegate_excel_export",
        user_id="12",
        conversation_uid="c12",
        title="各部门异常人数统计",
        public_args={"title": "各部门异常人数统计", "estimated_rows": 50000},
        protected_payload={"sql": agg_sql},
    )
    call = ToolCallRequest(call_id="c1", name="delegate_excel_export", arguments={})

    # 1. 第 1 轮：即便标题不含明细且模型虚报 50000 行，仍被准确拦下自纠偏
    r1 = inspector(draft1, call, ctx)
    assert r1.ok is False and r1.error_code == "EXCEL_GRANULARITY_MISMATCH"
    # 同一轮第 2 次超限降级告警弹卡
    r2 = inspector(draft1, call, ctx)
    assert r2.ok is True and r2.warnings

    # 2. 切入新轮次 turn_id="turn_2" 时，自纠偏额度独立恢复，不被上一轮耗尽
    ctx.turn_id = "turn_2"
    r3 = inspector(draft1, call, ctx)
    assert r3.ok is False and r3.error_code == "EXCEL_GRANULARITY_MISMATCH"

    # 3. 混合意图（“把明细表按部门汇总统计并导出”）尊重聚合诉求，不误拦截
    ctx.turn_id = "turn_3"
    ctx.latest_user_text = "把明细表按部门汇总统计并导出"
    r4 = inspector(draft1, call, ctx)
    assert r4.ok is True and r4.granularity == "aggregate" and not r4.warnings


async def test_hitl_hook_subagent_block_and_on_before_confirm_c17_c18_guards() -> None:
    """回归验证 P1-4/P2-2：子代理阻断不留孤儿草案，且 on_before_confirm 返回值受 C17/C18 强兜底。"""
    from tidaltolabs.agent_core import RouteDispatchAsync, RouteHitlPause
    from tidaltolabs.agent_protocol import HitlRequestPayload

    app = AgentRuntimeApp(llm=_build_router(lambda _r: httpx.Response(200, json={})))
    mode = ModeSpec(name="data", system_prompt="sys")
    store = InMemoryHitlDraftStore()

    # 1. 子代理上下文（depth=1）调用委派工具直接返回 HITL_FORBIDDEN_IN_SUBAGENT，不写 draft_store
    sub_ctx = app.create_context(user_id=20, username="u20", mode="data")
    sub_ctx.depth = 1
    hook_sub = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_excel_export",),
            task_kind="excel_export",
            draft_store=store,
            request_builder=lambda d, _c: build_excel_confirm_request(d),
        )
    )
    sub_v = await hook_sub.before_tool(
        ToolCallRequest(call_id="sub_c1", name="delegate_excel_export", arguments={"title": "导出"}),
        None,
        mode,
        sub_ctx,
    )
    assert sub_v.kind == "short_circuit_err" and sub_v.error_code == "HITL_FORBIDDEN_IN_SUBAGENT"

    # 2. on_before_confirm 返回 RouteDispatchAsync（未填 summary_payload）时自动剥离 sql 受保护字段（C18）
    ctx = app.create_context(user_id=20, username="u20", mode="data")
    hook_c18 = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_excel_export",),
            task_kind="excel_export",
            draft_store=store,
            request_builder=lambda d, _c: build_excel_confirm_request(d),
            callbacks=HitlCallbacks(
                on_before_confirm=lambda _d, payload, _c: RouteDispatchAsync(
                    task_kind="excel_export",
                    payload=payload,
                    immediate_reply="custom dispatch",
                ),
            ),
        )
    )
    v_pause = await hook_c18.before_tool(
        ToolCallRequest(
            call_id="c_ok",
            name="delegate_excel_export",
            arguments={"title": "导出", "sql": "SELECT secret FROM t"},
        ),
        None,
        mode,
        ctx,
    )
    assert v_pause.kind == "pause_hitl"
    v_route = await hook_c18.route(
        TurnInput(
            message="",
            mode="data",
            hitl_resolution=HitlResolution(request_id=v_pause.request.request_id, action="confirm", approved=True),
        ),
        mode,
        ctx,
    )
    assert isinstance(v_route, RouteDispatchAsync)
    assert v_route.summary_payload is not None and "sql" not in v_route.summary_payload
    assert v_route.payload["sql"] == "SELECT secret FROM t"

    # 3. on_before_confirm 返回 RouteHitlPause（allow_custom_input=False）时强兜底开启 C17
    hook_c17 = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_excel_export",),
            task_kind="excel_export",
            draft_store=store,
            request_builder=lambda d, _c: build_excel_confirm_request(d),
            callbacks=HitlCallbacks(
                on_before_confirm=lambda d, _p, _c: RouteHitlPause(
                    request=HitlRequestPayload(
                        request_id=d.draft_id,
                        kind="approval",
                        prompt="二次确认",
                        allow_custom_input=False,
                    )
                ),
            ),
        )
    )
    v_pause2 = await hook_c17.before_tool(
        ToolCallRequest(call_id="c_ok2", name="delegate_excel_export", arguments={"title": "导出2"}),
        None,
        mode,
        ctx,
    )
    assert v_pause2.kind == "pause_hitl"
    v_route2 = await hook_c17.route(
        TurnInput(
            message="",
            mode="data",
            hitl_resolution=HitlResolution(request_id=v_pause2.request.request_id, action="confirm", approved=True),
        ),
        mode,
        ctx,
    )
    assert isinstance(v_route2, RouteHitlPause)
    assert v_route2.request.allow_custom_input is True
