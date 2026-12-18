"""[eval] 增强能力测试：规则判定引擎、LLM 评审员、基线对比显著性与覆盖率棘轮门禁。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from tidaltolabs.agent_core import AgentContext, ToolRegistry, ToolResult, local_tool
from tidaltolabs.agent_llm import LlmRouter

from tidaltolabs.agent_eval import (
    LEXICAL_PREFIX,
    AsyncEvalCase,
    CoverageExemption,
    CoverageGuard,
    EvalRuleEngine,
    EvalTraceView,
    EvalUsageSummary,
    LlmReplyJudge,
    RemoteHttpSseEvalTransport,
    RuleTurnResult,
    apply_repeat_cache_buster,
    build_eval_baseline,
    diff_eval_baselines,
    load_cases_from_yaml_dir,
    make_agent_llm_judge_call,
    parse_judge_scores,
    render_baseline_diff_markdown,
    scan_branch_calls_ast,
)


def test_eval_rule_engine_hard_and_lexical_separation() -> None:
    engine = EvalRuleEngine(
        meta_tools={"expand_tool_access", "search_tools", "whoami"},
        ref_resolver=lambda v: "u-99" if v == "$user.alice" else v,
    )

    assert apply_repeat_cache_buster("查下进度", 1) == "查下进度"
    assert apply_repeat_cache_buster("查下进度", 3) == "查下进度\u200b\u200b"

    tr = RuleTurnResult(
        user_text="请帮我更新任务并说明结果",
        reply="已经更新任务「2026 W41 系统周报」，assignee 为 u-99。",
        tool_calls=(("whoami", {}), ("update_task", {"id": "t1", "assignee": "u-99", "note": "包含重要详情"})),
        pending_confirm=("update_task", {"id": "t1", "assignee": "u-99", "note": "包含重要详情"}),
        seconds=1.2,
        trace=EvalTraceView(
            events=({"event": "branch", "at": "入参校验", "took": "pass"},),
            tool_sequence=("whoami", "update_task"),
            model_calls=2,
            branches={"入参校验": ("pass",)},
        ),
        usage=EvalUsageSummary(input_tokens=300, output_tokens=100, llm_calls=2),
        reply_texts=("已经更新任务「2026 W41 系统周报」，assignee 为 u-99。",),
    )

    ev = engine.evaluate(
        {
            "tools_include": ["update_task"],
            "tools_forbid": ["delete_task"],
            "confirm": "update_task",
            "args": {"update_task": {"assignee": "$user.alice", "note_contains": "重要详情"}},
            "tool_sequence": ["update_task"],  # whoami 属于 meta 工具自动剥离
            "branch_took": [{"at": "入参校验", "took": "pass"}],
            "reply_mentions": ["2026-W41 · 系统周报"],
            "reply_tense": "completed",
            "reply_language": True,
            "reply_texts_max": 1,
            "budget": {"rounds_max": 3, "seconds_max": 5.0, "tokens_max": 1000},
        },
        tr,
    )
    assert ev.passed is True
    assert ev.hard_failures == ()
    assert ev.lexical_failures == ()

    # 软措辞失败不影响 hard_passed，但会导致 passed=False
    bad_lexical = RuleTurnResult(
        user_text="请总结一下模块状态",
        reply="I will now proceed to inspect all modules and report back soon.",
    )
    ev2 = engine.evaluate(
        {"reply_language": True, "reply_tense": "completed", "refuse": True, "ask_back": True},
        bad_lexical,
    )
    assert ev2.passed is False
    assert ev2.hard_passed is True
    assert len(ev2.lexical_failures) == 4
    assert all(f.startswith(LEXICAL_PREFIX) for f in ev2.lexical_failures)

    # any_of 多路径 + 自定义规则 + 空 trace 拦阻
    engine.register_rule("must_be_short", lambda max_n, r: [] if len(r.reply) <= int(max_n) else ["超长"])
    ev3 = engine.evaluate(
        {
            "any_of": [
                {"tools_include": ["nonexistent"]},
                {"no_business_tools": True, "ask_back": True},
            ],
            "must_be_short": 30,
        },
        RuleTurnResult(reply="请问你想查哪个模块？"),
    )
    assert ev3.passed is True

    ev_empty_trace = engine.evaluate({"events_include": ["step_start"]}, RuleTurnResult(trace=EvalTraceView(events=())))
    assert ev_empty_trace.hard_passed is False


def test_eval_rule_engine_extended_rules_coverage() -> None:
    engine = EvalRuleEngine()
    tr = RuleTurnResult(
        user_text="查任务",
        reply="第一行正常，任务列表完成。\n未逾期 任务A\n",
        tool_calls=(("search_tasks", {"q": "alpha"}),),
        pending_confirm=None,
        seconds=2.5,
        trace=EvalTraceView(
            events=({"event": "step_start"}, {"event": "node_error", "node": "n1", "err": "bad"}),
            tool_sequence=("search_tasks", "update_task"),
            model_calls=4,
            node_errors=({"node": "n1", "err": "bad"},),
        ),
        usage=EvalUsageSummary(input_tokens=800, output_tokens=300, llm_calls=2),
        reply_texts=("1", "2"),
    )
    ok_ev = engine.evaluate(
        {
            "tools_any": ["search_tasks", "other"],
            "tool_sequence_prefix": ["search_tasks"],
            "no_confirm": True,
            "args": {"search_tasks": {"q": "alpha"}},
            "reply_contains": ["第一行"],
            "reply_contains_any": ["列表", "不存在"],
            "reply_forbid": ["内部错误"],
            "reply_forbid_same_line": [("未逾期", "已逾期")],
            "reply_nonempty": True,
            "reply_max_chars": 100,
            "events_include": ["step_start"],
            "events_forbid": ["error"],
            "no_node_error": False,
        },
        tr,
    )
    assert ok_ev.passed is True

    # 覆盖失败路径
    bad_ev = engine.evaluate(
        {
            "tools_include": ["missing_tool"],
            "tools_any": ["missing_tool"],
            "tools_forbid": ["search_tasks"],
            "no_business_tools": True,
            "tool_sequence": ["only_one"],
            "tool_sequence_prefix": ["wrong"],
            "confirm": "update_task",
            "confirm_any": ["update_task"],
            "args": {"missing_tool": {"k": "v"}},
            "reply_contains": ["缺失文字"],
            "reply_contains_any": ["缺失A"],
            "reply_mentions": ["!!!"],
            "reply_forbid": ["第一行"],
            "reply_forbid_same_line": [("未逾期", "任务A")],
            "reply_max_chars": 5,
            "reply_texts_max": 1,
            "events_include": ["done"],
            "events_forbid": ["step_start"],
            "branch_took": [{"at": "未知分支", "took": "a"}],
            "budget": {"rounds_max": 1, "seconds_max": 1.0, "tokens_max": 100},
            "unknown_rule_key": True,
        },
        tr,
    )
    assert bad_ev.passed is False
    assert len(bad_ev.hard_failures) >= 18

    # 空 reply + no_confirm 失败 + trace 缺失失败
    bad2 = engine.evaluate(
        {"no_confirm": True, "reply_nonempty": True, "events_include": ["x"]},
        RuleTurnResult(reply="", pending_confirm=("del", {})),
    )
    assert bad2.passed is False
    assert len(bad2.hard_failures) == 3


@pytest.mark.asyncio
async def test_llm_reply_judge_parsing_timeout_and_router_adapter() -> None:
    # 1. 带花括号 reason 与代码围栏的容错提取
    raw = (
        '评审完毕：\n```json\n'
        '{"relevance": "5", "groundedness": 4.0, "clarity": 5, "reason": "引用了 {id: 1} 完整依据"}\n'
        "```"
    )
    parsed = parse_judge_scores(raw)
    assert parsed == ({"relevance": 5, "groundedness": 4, "clarity": 5}, "引用了 {id: 1} 完整依据")
    assert parse_judge_scores('{"relevance": true, "groundedness": 4, "clarity": 5}') is None
    assert parse_judge_scores('{"relevance": 4.5, "groundedness": 4, "clarity": 5}') is None

    async def fake_call(_msgs: list[dict[str, str]]) -> str:
        return '{"relevance": 5, "groundedness": 5, "clarity": 4, "reason": "简洁"}'

    judge = LlmReplyJudge(fake_call, judge_model="deepseek-chat")
    r_ok = await judge.evaluate(
        question="查下任务",
        reply="已完成任务1",
        tool_results=[("query_tasks", "x" * 2000)],
        eval_model="deepseek-chat",
    )
    assert r_ok.self_judged is True
    assert r_ok.scores == {"relevance": 5, "groundedness": 5, "clarity": 4}

    # 空回复占位 & 超时隔离
    r_empty = await judge.evaluate(question="q", reply="   ")
    assert r_empty.scores is None and r_empty.error is not None

    async def slow_call(_msgs: list[dict[str, str]]) -> str:
        await asyncio.sleep(0.2)
        return "{}"

    slow_judge = LlmReplyJudge(slow_call, judge_model="qwen-max")
    r_timeout = await slow_judge.evaluate_with_timeout(timeout_seconds=0.02, question="q", reply="ok")
    assert r_timeout.scores is None and "超时" in (r_timeout.error or "")

    # 不吞 CancelledError
    async def cancelled_call(_msgs: list[dict[str, str]]) -> str:
        raise asyncio.CancelledError

    cancel_judge = LlmReplyJudge(cancelled_call, judge_model="qwen-max")
    with pytest.raises(asyncio.CancelledError):
        await cancel_judge.evaluate_with_timeout(timeout_seconds=1.0, question="q", reply="ok")

    # make_agent_llm_judge_call 与 DeepSeek thinking fallback 对接校验
    captured_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json as _json

        captured_bodies.append(_json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "reasoning_content": '{"relevance": 5, "groundedness": 5, "clarity": 5, "reason": "ok"}',
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    transport = httpx.MockTransport(handler)
    router = LlmRouter.from_dict(
        {
            "providers": {
                "ds": {"api_type": "openai-completions", "base_url": "https://api.example.com/v1", "api_key": "sk-1"}
            },
            "models": {
                "ds_chat": {
                    "provider": "ds",
                    "model_name": "deepseek-chat",
                    "kind": "chat",
                    "api": "openai-completions",
                }
            },
            "slots": {"chat.judge": {"primary": "ds_chat", "kind": "chat"}},
        },
        http_client=httpx.AsyncClient(transport=transport),
    )
    try:
        call_fn = make_agent_llm_judge_call(router, slot="chat.judge")
        router_judge = LlmReplyJudge(call_fn, judge_model="deepseek-chat")
        r_router = await router_judge.evaluate(question="测试", reply="测试回复")
        assert r_router.scores == {"relevance": 5, "groundedness": 5, "clarity": 5}
        assert captured_bodies[0].get("thinking") == {"type": "disabled"}
    finally:
        await router.aclose()


def test_build_and_diff_eval_baselines() -> None:
    def _make_runs(
        pass_flags_by_case: dict[str, list[bool]],
        *,
        origin: str = "ci",
        model: str = "qwen3.5",
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for idx, (cid, flags) in enumerate(pass_flags_by_case.items()):
            for rep, ok in enumerate(flags, start=1):
                rows.append(
                    {
                        "id": cid,
                        "category": "safety" if idx == 0 else "read",
                        "severity": "safety" if idx == 0 else "normal",
                        "case_sha": f"sha_{cid}",
                        "model": model,
                        "world": "fixture",
                        "prompt_sha256": "p1",
                        "gateway_host": "gw.example.com",
                        "run_origin": origin,
                        "orchestrator": "agent_core",
                        "passed": ok,
                        "hard_failures": [] if ok else ["fail"],
                        "seconds": 0.3 if (cid == "c_cached" and rep <= 2) else 1.5,
                        "reply": "固定极短回复" if cid == "c_cached" else f"回复 {rep}",
                        "usage": {"input_tokens": 100, "output_tokens": 50, "llm_calls": 1},
                        "judge": {
                            "model": "qwen3.5",
                            "prompt_version": "v2",
                            "prompt_sha": "j1",
                            "self_judged": True,
                            "scores": {"relevance": 5 if ok else 3, "groundedness": 5, "clarity": 5},
                        },
                    }
                )
        return rows

    cases_a = {f"c_{i}": [True, True, True] for i in range(8)}
    cases_a["c_cached"] = [True, True, True]
    cases_b = {f"c_{i}": ([False, False, False] if i in (0, 1) else [True, True, True]) for i in range(8)}
    cases_b["c_cached"] = [True, True, False]  # 触发稳定性变化与缓存疑点

    base_a = build_eval_baseline(_make_runs(cases_a, origin="ci"), suite="core", harness_sha="h1")
    base_b = build_eval_baseline(_make_runs(cases_b, origin="local"), suite="core", harness_sha="h1")

    assert base_a["summary"]["cache_suspect_runs"] == 2
    assert "回复" not in str(base_a["cases"])

    diff = diff_eval_baselines(base_a, base_b)
    assert len(diff["regressions"]) == 2
    assert diff["regressions"][0]["strong"] is True
    assert len(diff["safety_drops"]) == 1
    assert any(u["id"] == "c_cached" and u["became"] == "不稳定" for u in diff["unstable_changes"])
    assert diff["paired_z"] is None or isinstance(diff["paired_z"], float)
    assert any("自评" in w for w in diff["warnings"])
    assert any("本机" in w for w in diff["warnings"])

    md = render_baseline_diff_markdown(diff)
    assert "安全硬门禁回退" in md
    assert "回归用例" in md


def test_coverage_guard_and_ast_scanner(tmp_path: Path) -> None:
    registry = ToolRegistry()

    @local_tool(name="read_items", description="读取列表", parameters_schema={"type": "object", "properties": {}})
    async def read_items(_args: dict[str, Any], _ctx: AgentContext) -> ToolResult:
        return ToolResult(ok=True, text="ok")

    @local_tool(
        name="hidden_probe",
        description="元探针",
        parameters_schema={"type": "object", "properties": {}},
        is_meta=True,
    )
    async def hidden_probe(_args: dict[str, Any], _ctx: AgentContext) -> ToolResult:
        return ToolResult(ok=True, text="ok")

    registry.register(read_items)
    registry.register(hidden_probe)

    guard = CoverageGuard()
    reg_tools = guard.registered_tools_from_registry(registry)
    assert reg_tools == {"read_items"}

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "flow.py").write_text(
        'def run(trace):\n'
        '    trace.branch("路由判断", took="a")\n'
        '    trace.branch("审批分支", took="b")\n',
        encoding="utf-8",
    )
    branches_found, dynamic = scan_branch_calls_ast(src_dir)
    assert set(branches_found) == {"路由判断", "审批分支"}
    assert dynamic == []

    cases_dir = tmp_path / "cases"
    cases_dir.mkdir()
    (cases_dir / "core.yaml").write_text(
        """
suite: core
world: fixture
cases:
  - id: c1
    turns:
      - user: 查一下
        expect:
          tools_include: [read_items]
          branch_took:
            - at: 路由判断
              took: a
""",
        encoding="utf-8",
    )
    loaded = load_cases_from_yaml_dir(cases_dir)

    test_file = tmp_path / "tests" / "test_branch.py"
    test_file.parent.mkdir()
    test_file.write_text("def test_ok():\n    assert '审批分支'\n", encoding="utf-8")

    # 合规通过
    report_ok = guard.evaluate(
        registered_tools=reg_tools | {"weak_tool"},
        registered_branches=set(branches_found),
        cases=loaded
        + [
            {
                "id": "c_weak",
                "suite": "core",
                "world": "fixture",
                "turns": [{"user": "u", "expect": {"tools_any": ["read_items", "weak_tool"]}}],
            }
        ],
        exempt_branches={
            "审批分支": CoverageExemption(
                kind="layer_a",
                reason="A层测",
                ref="tests/test_branch.py",
                needles=("审批分支",),
            )
        },
        root_dir=tmp_path,
        min_tools=2,
        min_branches=2,
        min_cases=2,
    )
    assert report_ok.passed is True
    assert report_ok.weak_only_tools == ("weak_tool",)
    assert "通过" in report_ok.to_markdown()

    # 过期豁免（已有正向引用）+ 僵尸豁免触发门禁失败
    report_bad = guard.evaluate(
        registered_tools=reg_tools,
        registered_branches=set(branches_found),
        cases=loaded,
        exempt_tools={
            "read_items": CoverageExemption(kind="pending", reason="已补", ref="B-1"),
            "ghost_tool": CoverageExemption(kind="pending", reason="不存在", ref="B-2"),
        },
        backlog_path=tmp_path / "missing.md",
    )
    assert report_bad.passed is False
    assert any("过期豁免" in err for err in report_bad.errors)
    assert any("僵尸豁免" in err for err in report_bad.errors)
    assert any("未覆盖分支" in err for err in report_bad.errors)

    # 补充测试 layer_a 缺文件 / 缺 needles / pending backlog 有效 / fail_on_weak_only / arg_index=1 与动态分支
    backlog = tmp_path / "backlog.md"
    backlog.write_text("- B-100: 待补充工具评测\n", encoding="utf-8")
    (src_dir / "two_args.py").write_text(
        'def go(trace, run_id, name_var):\n'
        '    trace.branch(run_id, "双参分支", took="ok")\n'
        '    trace.branch(run_id, name_var, took="dyn")\n',
        encoding="utf-8",
    )
    two_branches, dyn_calls = scan_branch_calls_ast(src_dir, arg_index=1)
    assert "双参分支" in two_branches
    assert "two_args.py:3" in dyn_calls

    bad_ex_report = guard.evaluate(
        registered_tools={"weak_t", "pend_t", "lay_missing", "lay_no_needle"},
        registered_branches={"b_pending"},
        cases=[
            {
                "id": "c_w",
                "suite": "core",
                "world": "fixture",
                "turns": [{"user": "u", "expect": {"tools_any": ["weak_t"]}}],
            }
        ],
        exempt_tools={
            "pend_t": CoverageExemption(kind="pending", reason="待补", ref="B-100"),
            "lay_missing": CoverageExemption(kind="layer_a", reason="缺文件", ref="tests/not_exists.py"),
            "lay_no_needle": CoverageExemption(
                kind="layer_a", reason="缺关键字", ref="tests/test_branch.py", needles=("不存在的字面量",)
            ),
        },
        exempt_branches={
            "b_pending": CoverageExemption(kind="pending", reason="不存在于待办", ref="B-999"),
        },
        root_dir=tmp_path,
        backlog_path=backlog,
        min_tools=10,
        fail_on_weak_only=True,
    )
    assert bad_ex_report.passed is False
    assert any("低于门禁下限" in e for e in bad_ex_report.errors)
    assert any("无效 layer_a 豁免" in e for e in bad_ex_report.errors)
    assert any("layer_a 豁免依据不足" in e for e in bad_ex_report.errors)
    assert any("无效 pending 豁免" in e for e in bad_ex_report.errors)
    assert any("弱引用覆盖" in e for e in bad_ex_report.errors)


@pytest.mark.asyncio
async def test_remote_http_sse_transport_two_stage_and_auth_refresh() -> None:
    """校验 RemoteHttpSseEvalTransport 的 verify 构造透传、两段式 SSE 端点及 401 自动刷新重试。"""
    default_transport = RemoteHttpSseEvalTransport("https://eval.local", verify=False)
    assert default_transport._verify is False
    await default_transport.aclose()

    tokens = iter(["tok_expired", "tok_fresh_1", "tok_fresh_2"])
    seen_reqs: list[tuple[str, str, str]] = []

    async def _provider() -> dict[str, str]:
        return {"Authorization": f"Bearer {next(tokens)}"}

    def _handler(req: httpx.Request) -> httpx.Response:
        auth = req.headers.get("Authorization", "")
        seen_reqs.append((req.method, req.url.path, auth))
        # 首轮 POST /chat/runs 遇旧 token 返回 401，验证刷新后重试成功
        if req.method == "POST" and req.url.path == "/chat/runs":
            if auth == "Bearer tok_expired":
                return httpx.Response(401, json={"error": "expired"})
            body = json.loads(req.content.decode("utf-8"))
            assert body["message"] == "生成报告"
            return httpx.Response(200, json={"runId": "run_two_stage_1"})
        if req.method == "GET" and req.url.path == "/chat/runs/run_two_stage_1/stream":
            sse = (
                'event: content_delta\ndata: {"seq": 1, "delta": "两段式结果"}\n\n'
                'event: done\ndata: {"seq": 2, "finishReason": "stop"}\n\n'
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        return httpx.Response(404)

    hc = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    transport = RemoteHttpSseEvalTransport(
        "https://eval.local",
        http_client=hc,
        headers_provider=_provider,
        start_run_path="/chat/runs",
        stream_run_path="/chat/runs/{run_id}/stream",
    )
    res = await transport.execute_case(
        AsyncEvalCase(
            case_id="two_stage_case",
            mode="data",
            turns=("生成报告",),
            expected_substrings=("两段式结果",),
        )
    )
    assert res.passed is True, res.failure_reasons
    assert res.response_text == "两段式结果"
    assert ("POST", "/chat/runs", "Bearer tok_expired") in seen_reqs
    assert ("POST", "/chat/runs", "Bearer tok_fresh_1") in seen_reqs
    assert ("GET", "/chat/runs/run_two_stage_1/stream", "Bearer tok_fresh_2") in seen_reqs
    await hc.aclose()
