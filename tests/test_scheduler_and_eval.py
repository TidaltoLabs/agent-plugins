"""[scheduler] 与 [eval] 插件离线单测。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
from tidaltolabs.agent_core import AgentRuntimeApp, ModeSpec, StandardRiskPolicy, TurnInput
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter, ModelSpec, ProviderConfig, SlotBinding
from tidaltolabs.agent_protocol import HitlRequestEventPayload
from tidaltolabs.agent_runtime import InMemoryConversationStore, InMemoryScheduleStore, ScheduleRunner

from tidaltolabs.agent_plugins import (
    EvalCase,
    GoldenEvalRunner,
    SchedulerCapability,
    build_headless_schedule_trigger,
)


def _sse(chunks: list[dict[str, object]]) -> httpx.Response:
    lines = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    return httpx.Response(200, text="".join(lines), headers={"content-type": "text/event-stream"})


async def test_scheduler_capability_hitl_approval_and_headless_trigger() -> None:
    """验证 schedule_create_job 受 HITL 审批拦截、工具落库后由 ScheduleRunner 无头触发执行。"""
    call_idx = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        _ = req
        call_idx += 1
        if call_idx == 1:
            return _sse(
                [
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_sched",
                                            "function": {
                                                "name": "schedule_create_job",
                                                "arguments": json.dumps(
                                                    {
                                                        "name": "晨检",
                                                        "prompt": "巡检健康状态",
                                                        "interval_seconds": 60,
                                                    }
                                                ),
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    }
                ]
            )
        return _sse(
            [
                {"choices": [{"delta": {"content": "数据库状态正常，指标全部达标。"}}]},
                {
                    "choices": [{"delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cached_tokens": 80},
                },
            ]
        )

    router = LlmRouter(
        LlmKitConfig(
            providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
            models={"p/c": ModelSpec(id="p/c", provider="p", model_name="c", kind="chat", api="openai-completions")},
            slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/c")},
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    sched_store = InMemoryScheduleStore()
    conv_store = InMemoryConversationStore()
    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="default", system_prompt="sys", risk_policy=StandardRiskPolicy()))
    from tidaltolabs.agent_core import RiskApprovalBeforeToolHook

    app.register_hook(RiskApprovalBeforeToolHook())
    app.register_capability(SchedulerCapability(sched_store))

    # 1. 模型尝试调用 APPROVAL_REQUIRED 的 schedule_create_job -> 必须被 HITL 审批门控暂停
    frames = [
        f
        async for f in app.run_turn(
            TurnInput(message="每天巡检一次数据库"),
            user_id="u1",
            username="alice",
        )
    ]
    assert any(isinstance(f.payload, HitlRequestEventPayload) for f in frames)

    # 2. 直接验证已授权执行写入与列表、启停及 ScheduleRunner 无头触发回写对话
    ctx = app.create_context(user_id="u1", username="alice")
    create_spec = app.registry.get("schedule_create_job")
    list_spec = app.registry.get("schedule_list_jobs")
    toggle_spec = app.registry.get("schedule_toggle_job")
    assert create_spec and list_spec and toggle_spec

    created = await create_spec.handler({"name": "晨检", "prompt": "巡检健康状态", "interval_seconds": 60}, ctx)
    assert created.ok and created.data["jobUid"]
    job_uid = str(created.data["jobUid"])

    listed = await list_spec.handler({}, ctx)
    assert listed.ok and len(listed.data) == 1

    # 将 next_run_at 拨回到当前之前，让 ScheduleRunner 触发一次无头执行
    saved_job = await sched_store.get_job(job_uid)
    assert saved_job is not None
    await sched_store.upsert_job(
        saved_job.model_copy(update={"next_run_at": datetime.now(timezone.utc) - timedelta(seconds=1)})
    )

    runner = ScheduleRunner(
        store=sched_store,
        trigger_fn=build_headless_schedule_trigger(app, conversations=conv_store),
    )
    executed = await runner.tick_once()
    assert executed == [job_uid]
    msgs = await conv_store.get_messages(f"sched_{job_uid}")
    assert len(msgs) == 2

    toggled = await toggle_spec.handler({"job_uid": job_uid, "enabled": False}, ctx)
    assert toggled.ok and toggled.data["enabled"] is False
    missing_toggle = await toggle_spec.handler({"job_uid": "missing", "enabled": True}, ctx)
    assert missing_toggle.ok is False

    await app.aclose()


async def test_golden_eval_runner_and_failure_review_report() -> None:
    """验证 GoldenEvalRunner 批量评测、缓存命中率计算及失败用例完整复盘 Markdown 报告。"""

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        user_text = str(body["messages"][-1]["content"])
        reply = "指标同比上升 12%，一切正常。" if "营收" in user_text else "包含 forbidden_secret 错误关键词。"
        return _sse(
            [
                {"choices": [{"delta": {"content": reply}}]},
                {
                    "choices": [{"delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 10, "cached_tokens": 75},
                },
            ]
        )

    router = LlmRouter(
        LlmKitConfig(
            providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
            models={"p/c": ModelSpec(id="p/c", provider="p", model_name="c", kind="chat", api="openai-completions")},
            slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/c")},
        ),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))

    runner = GoldenEvalRunner(app, concurrency=2)
    report = await runner.run(
        [
            EvalCase(
                case_id="c_pass",
                prompt="查看营收指标",
                expected_substrings=("同比上升",),
                expected_events=("run_started", "content_delta", "done"),
            ),
            EvalCase(
                case_id="c_fail",
                prompt="异常探测",
                expected_substrings=("必需词",),
                forbidden_substrings=("forbidden_secret",),
                expected_events=("chart",),
                expected_finish_reason="hitl_paused",
            ),
        ]
    )

    assert report.total == 2 and report.passed == 1 and report.failed == 1
    assert report.pass_rate_pct == 50.0
    assert report.cache_hit_pct == 75.0

    data_dict = report.to_dict()
    assert data_dict["failed"] == 1
    md = report.to_markdown()
    assert "未通过用例证据复盘" in md
    assert "c_fail" in md
    assert "forbidden_secret" in md

    await app.aclose()
