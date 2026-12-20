"""v0.7.0 [eval] 套件↔规则/评审/基线桥接及 [report] 可扩展回调单元测试。"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    ModeSpec,
    ToolCallRequest,
    ToolResult,
    ToolSpec,
)
from tidaltolabs.agent_core.hooks import ExitForceContinue
from tidaltolabs.agent_eval import RemoteEvalConfig, RemoteSseTransportConfig
from tidaltolabs.agent_llm import (
    ChatOptions,
    LlmKitConfig,
    LlmRouter,
    ModelSpec,
    ProviderConfig,
    RouterOptions,
    SlotBinding,
)
from tidaltolabs.agent_protocol import format_sse_frame

from tidaltolabs.agent_plugins.report import (
    DeepReportExecutor,
    ReportExecutionConfig,
    SingleReportPerTurnGateHook,
)


def _make_dummy_router() -> LlmRouter:
    cfg = LlmKitConfig(
        providers={"p": ProviderConfig(id="p", base_url="http://mock/v1")},
        models={"p/m": ModelSpec(id="p/m", provider="p", model_name="m", kind="chat", api="openai-completions")},
        slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/m")},
    )
    return LlmRouter(cfg)


async def test_eval_runner_rules_judge_and_baseline_bridge() -> None:
    """验证 RemoteSseEvalRunner / GoldenEvalRunner 与 EvalRuleEngine / LlmReplyJudge / build_eval_baseline 打通。"""
    from tidaltolabs.agent_eval import (
        EvalCase,
        EvalRuleEngine,
        GoldenEvalRunner,
        LlmReplyJudge,
        RemoteSseEvalRunner,
        case_result_to_rule_turn,
        diff_eval_baselines,
        render_baseline_diff_markdown,
        suite_report_to_baseline,
    )

    sse_payload = "".join(
        [
            format_sse_frame("run_started", {"seq": 1, "runId": "r1", "conversationUid": "c1", "mode": "data"}),
            format_sse_frame(
                "step_start",
                {
                    "seq": 2,
                    "stepId": "s1",
                    "toolName": "query_kpi",
                    "title": "查指标",
                    "argsSummary": {"org": "一厂"},
                },
            ),
            format_sse_frame(
                "step_end",
                {"seq": 3, "stepId": "s1", "status": "ok", "latencyMs": 30, "summary": "共 2 行"},
            ),
            format_sse_frame("content_delta", {"seq": 4, "delta": "一厂指标为 98.5%。"}),
            format_sse_frame(
                "done",
                {
                    "seq": 5,
                    "finishReason": "stop",
                    "usage": {"promptTokens": 100, "completionTokens": 25, "cachedTokens": 40},
                    "telemetry": {"llmCalls": 2},
                },
            ),
        ]
    )

    transport = httpx.MockTransport(
        lambda _req: httpx.Response(200, text=sse_payload, headers={"content-type": "text/event-stream"})
    )
    client = httpx.AsyncClient(transport=transport)

    async def _fake_judge_call(_msgs: list[dict[str, str]]) -> str:
        return json.dumps(
            {"relevance": 5, "groundedness": 5, "clarity": 5, "reason": "准确清晰"},
            ensure_ascii=False,
        )

    rule_engine = EvalRuleEngine()
    judge = LlmReplyJudge(_fake_judge_call, judge_model="judge-m")

    runner = RemoteSseEvalRunner(
        "http://eval.local",
        transport_config=RemoteSseTransportConfig(http_client=client),
        config=RemoteEvalConfig(rule_engine=rule_engine, judge=judge),
    )
    cases = [
        EvalCase(
            case_id="c_pass",
            prompt="查一厂指标",
            mode="data",
            expected_substrings=("98.5%",),
            metadata={"category": "kpi", "expect": {"tools_include": ["query_kpi"]}},
        ),
        EvalCase(
            case_id="c_rule_fail",
            prompt="查二厂指标",
            mode="data",
            metadata={"category": "kpi", "expect": {"tools_include": ["missing_tool"]}},
        ),
    ]
    report = await runner.run(cases)
    assert report.total == 2
    assert report.results[0].passed is True
    assert report.results[0].tool_calls == (("query_kpi", {"org": "一厂"}),)
    assert report.results[0].tool_results == (("query_kpi", "共 2 行"),)
    assert report.results[0].completion_tokens == 25
    assert report.results[0].telemetry["judge"]["scores"]["relevance"] == 5

    # 第二条用例因规则 engine 要求 missing_tool 而失败
    assert report.results[1].passed is False
    assert any("missing_tool" in reason for reason in report.results[1].failure_reasons)

    # 转换 RuleTurnResult
    turn_obj = case_result_to_rule_turn(report.results[0])
    assert turn_obj.trace is not None and turn_obj.trace.tool_sequence == ("query_kpi",)

    # 桥接至 build_eval_baseline & diff_eval_baselines（零原文），并覆盖带规则重算的路径
    baseline_a = suite_report_to_baseline(
        report,
        suite="kpi_suite",
        model="qwen3-next",
        world="remote",
        rule_engine=rule_engine,
        case_expectations={"c_pass": {"tools_include": ["query_kpi"]}},
    )
    baseline_b = suite_report_to_baseline(report, suite="kpi_suite", model="qwen3-next", world="remote")
    assert baseline_a["cases"]["c_pass"]["pass_runs"] == 1
    assert baseline_a["cases"]["c_pass"]["hard_pass_runs"] == 1
    assert baseline_a["cases"]["c_rule_fail"]["hard_pass_runs"] == 0

    # 验证 rule_engine 通过但基础断言（如 expected_substrings）失败时，hardFailures 不被覆盖为空
    base_fail_case = EvalCase(
        case_id="c_base_fail",
        prompt="查指标",
        mode="data",
        expected_substrings=("不存在片段",),
        metadata={"category": "kpi", "expect": {"tools_include": ["query_kpi"]}},
    )
    base_fail_report = await runner.run([base_fail_case])
    assert base_fail_report.results[0].passed is False
    assert any("缺少期望片段" in reason for reason in base_fail_report.results[0].telemetry["hardFailures"])
    base_fail_bl = suite_report_to_baseline(base_fail_report, suite="kpi_suite", model="m", world="remote")
    assert base_fail_bl["cases"]["c_base_fail"]["hard_pass_runs"] == 0
    assert "98.5%" not in json.dumps(baseline_a, ensure_ascii=False)
    diff = diff_eval_baselines(baseline_a, baseline_b)
    md = render_baseline_diff_markdown(diff)
    assert "kpi_suite" in md

    # GoldenEvalRunner 同步验证透传参数构造兼容
    g_runner = GoldenEvalRunner(AgentRuntimeApp(llm=_make_dummy_router()), rule_engine=rule_engine, judge=judge)
    assert g_runner is not None
    await runner.aclose()
    await client.aclose()


async def test_report_executor_and_hook_extensibility() -> None:
    """验证 DeepReportExecutor 自定义提示词/参数/取消回调与 SingleReportPerTurnGateHook 参数化。"""
    seen_opts: list[float] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_opts.append(float(body.get("temperature", -1)))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "自定义报告正文内容"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    cfg = LlmKitConfig(
        providers={"p": ProviderConfig(id="p", base_url="http://mock/v1")},
        models={"p/m": ModelSpec(id="p/m", provider="p", model_name="m", kind="chat", api="openai-completions")},
        slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/m")},
    )
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    router = LlmRouter(cfg, options=RouterOptions(http_client=http_client))
    ctx = AgentContext(
        user_id="1",
        username="u",
        mode="default",
        principal=None,
        conversation_uid="c1",
        run_id="r1",
        llm=router,
    )

    executor = DeepReportExecutor(
        execution=ReportExecutionConfig(
            plan_prompt_builder=lambda topic, _p, _c: ("sys_plan", f"usr_plan:{topic}"),
            draft_prompt_builder=lambda title, out, ev, _p, _c: ("sys_draft", f"{title}|{out}|{ev}"),
            chat_options_builder=lambda stage, _p, _c: ChatOptions(temperature=0.15 if stage == "plan" else 0.45),
            is_cancelled=lambda: asyncio.sleep(0, result=False),
        )
    )

    async def _progress(_s: str, _pct: int, _msg: str) -> None:
        return None

    art = await executor.run("t1", {"topic": "能耗分析", "title": "能耗月报"}, ctx, _progress)
    assert art.filename == "能耗月报.md"
    assert seen_opts == [0.15, 0.45]

    # 测试取消回调触发 CancelledError
    cancelled_exec = DeepReportExecutor(
        execution=ReportExecutionConfig(is_cancelled=lambda: asyncio.sleep(0, result=True))
    )
    with pytest.raises(asyncio.CancelledError):
        await cancelled_exec.run("t2", {"topic": "能耗分析"}, ctx, _progress)

    # 测试 SingleReportPerTurnGateHook 参数化工具名与承诺词
    hook = SingleReportPerTurnGateHook(
        tool_names=("custom_report_tool",),
        promise_phrases=("定制报告正在生成中",),
    )
    mode = ModeSpec(name="default", system_prompt="sys")
    verdict1 = await hook.check_exit("定制报告正在生成中，请稍候", mode, ctx)
    assert isinstance(verdict1, ExitForceContinue)
    assert "custom_report_tool" in verdict1.nudge_message

    async def _noop_handler(_a: dict[str, object], _c: AgentContext) -> ToolResult:
        return ToolResult(ok=True)

    await hook.after_tool(
        ToolCallRequest(call_id="tc1", name="custom_report_tool", arguments={}),
        ToolResult(ok=True, text="submitted"),
        ToolSpec(name="custom_report_tool", description="d", parameters_schema={}, handler=_noop_handler),
        mode,
        ctx,
    )
    verdict2 = await hook.check_exit("定制报告正在生成中，请稍候", mode, ctx)
    assert not isinstance(verdict2, ExitForceContinue)

    await http_client.aclose()
