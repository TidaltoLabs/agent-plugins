"""agent-plugins 与 L0/L1 全栈真实组装端到端集成测试。"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
from tidaltolabs.agent_core import (
    AgentRuntimeApp,
    HitlResolution,
    ModeSpec,
)
from tidaltolabs.agent_core.hooks import RiskApprovalBeforeToolHook
from tidaltolabs.agent_core.policy import StandardRiskPolicy
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter, ModelSpec, ProviderConfig, SlotBinding
from tidaltolabs.agent_protocol import (
    AsyncTaskCreatedPayload,
    DonePayload,
    HitlRequestEventPayload,
)
from tidaltolabs.agent_runtime import (
    AsyncJobManager,
    InMemoryArtifactStore,
    InMemoryAuditStore,
    InMemoryConversationStore,
    InMemoryRunBroker,
    InMemoryScheduleStore,
    InMemoryTaskLedgerStore,
    TurnLifecycleCoordinator,
)

from tidaltolabs.agent_plugins import (
    PdfCapability,
    PdfRenderClient,
    ReportCapability,
    ReportPipelineConfig,
    SchedulerCapability,
    __version__,
)


def _sse_response(chunks: list[dict[str, object]]) -> httpx.Response:
    lines = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    return httpx.Response(200, text="".join(lines), headers={"content-type": "text/event-stream"})


def _build_scripted_llm(script: list[list[dict[str, object]]]) -> LlmRouter:
    call_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        body = json.loads(request.content.decode("utf-8"))
        # 报告执行器内部的 completion 请求不携带 tools，与主 ReAct 轮次清晰隔离
        if not body.get("stream", True) or not body.get("tools"):
            return httpx.Response(
                200,
                json={
                    "id": "comp_1",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "# 专项报告\n\n- 核心指标稳定\n\n## 结论\n\n一切正常。",
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 16, "total_tokens": 28},
                },
            )
        if call_idx < len(script):
            chunks = script[call_idx]
            call_idx += 1
            return _sse_response(chunks)
        return _sse_response(
            [
                {"choices": [{"delta": {"content": "任务已稳妥处理完成。"}, "finish_reason": "stop"}]},
            ]
        )

    cfg = LlmKitConfig(
        providers={"mock": ProviderConfig(id="mock", base_url="http://mock.local/v1")},
        models={
            "mock/chat": ModelSpec(
                id="mock/chat",
                provider="mock",
                model_name="gpt-mock",
                kind="chat",
                api="openai-completions",
            )
        },
        slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="mock/chat")},
    )
    return LlmRouter(cfg, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_full_assembly_report_pdf_dedup_and_scheduler_hitl() -> None:
    assert __version__ == "1.0.0"

    pdf_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, content=b"%PDF-1.4\nmock-pdf-bytes\n")
        )
    )
    pdf_client = PdfRenderClient("http://pdf.local", http_client=pdf_http)
    schedule_store = InMemoryScheduleStore()

    scripted_llm = _build_scripted_llm(
        [
            # 第 1 次：LLM 通过工具调用 delegate_deep_report（测试 5 参 Hook 无 TypeError 且不重复发帧）
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_rpt_1",
                                        "type": "function",
                                        "function": {
                                            "name": "delegate_deep_report",
                                            "arguments": json.dumps(
                                                {"title": "Q4稳定性分析", "topic": "网关与星环稳定性"}
                                            ),
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                },
                {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            ],
            # 第 2 次：工具观察回传后 LLM 正常收尾
            [{"choices": [{"delta": {"content": "深度报告已进入后台流水线处理。"}, "finish_reason": "stop"}]}],
            # 第 3 次（下一轮会话）：连续调用两次相同标题的 delegate_pdf_export
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_pdf_1",
                                        "type": "function",
                                        "function": {
                                            "name": "delegate_pdf_export",
                                            "arguments": json.dumps({"title": "月报", "markdown": "# 1月月报"}),
                                        },
                                    },
                                    {
                                        "index": 1,
                                        "id": "call_pdf_2",
                                        "type": "function",
                                        "function": {
                                            "name": "delegate_pdf_export",
                                            "arguments": json.dumps({"title": "月报", "markdown": "# 1月月报-修订版"}),
                                        },
                                    },
                                ]
                            }
                        }
                    ]
                },
                {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            ],
            [{"choices": [{"delta": {"content": "两份同标题 PDF 任务已分别提交。"}, "finish_reason": "stop"}]}],
            # 第 5 次（第三轮会话）：调用高风险写工具 schedule_create_job -> 首轮被 RiskApprovalBeforeToolHook 拦截暂停
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_sched_1",
                                        "type": "function",
                                        "function": {
                                            "name": "schedule_create_job",
                                            "arguments": json.dumps(
                                                {"name": "每日巡检", "prompt": "巡检服务状态", "interval_seconds": 60}
                                            ),
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                },
                {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            ],
            # 第 6 次（第四轮携带 HitlResolution 恢复）：再次调用 schedule_create_job，此时应单轮放行落库
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_sched_2",
                                        "type": "function",
                                        "function": {
                                            "name": "schedule_create_job",
                                            "arguments": json.dumps(
                                                {"name": "每日巡检", "prompt": "巡检服务状态", "interval_seconds": 60}
                                            ),
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                },
                {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            ],
            [{"choices": [{"delta": {"content": "已按您的确认创建每日巡检定时任务。"}, "finish_reason": "stop"}]}],
        ]
    )

    app = AgentRuntimeApp(llm=scripted_llm)
    app.register_mode(
        ModeSpec(
            name="assistant",
            system_prompt="你是全功能智能体助手。",
            risk_policy=StandardRiskPolicy(),
        )
    )
    app.register_hook(RiskApprovalBeforeToolHook())
    app.register_capability(ReportCapability(config=ReportPipelineConfig(enable_fast_route=False)))
    app.register_capability(PdfCapability(pdf_client=pdf_client))
    app.register_capability(SchedulerCapability(schedule_store=schedule_store))

    convs = InMemoryConversationStore()
    ledger = InMemoryTaskLedgerStore()
    artifacts = InMemoryArtifactStore()
    audits = InMemoryAuditStore()
    broker = InMemoryRunBroker()
    jobs_mgr = AsyncJobManager(task_ledger=ledger, artifacts=artifacts, conversations=convs, broker=broker)
    svc = TurnLifecycleCoordinator(
        app=app,
        broker=broker,
        history=convs,
        audits=audits,
        jobs=jobs_mgr,
    )

    # 1. 验证 ReAct 工具委派报告无 TypeError、单轮仅 1 个 async_task_created 且后台交付卡片落地
    cid, rid1 = await svc.start_turn(
        message="请帮我做一份 Q4 稳定性专项报告",
        user_id="u1",
        mode="assistant",
        conversation_uid="conv_full",
    )
    frames1 = [f async for f in svc.stream_frames(rid1)]
    created1 = [f.payload for f in frames1 if isinstance(f.payload, AsyncTaskCreatedPayload)]
    assert len(created1) == 1
    rpt_task = await jobs_mgr.wait_for(created1[0].task_uid)
    assert rpt_task is not None and rpt_task.status == "succeeded" and rpt_task.artifact is not None
    history = await convs.get_messages(cid)
    assert any(any(getattr(b, "type", "") == "artifact_ref" for b in m.blocks) for m in history)

    # 2. 验证同标题两次 delegate_pdf_export 生成唯一 taskUid 且均成功产出 PDF
    _, rid2 = await svc.start_turn(
        message="同时把这两版月报都导出 PDF",
        user_id="u1",
        mode="assistant",
        conversation_uid=cid,
    )
    frames2 = [f async for f in svc.stream_frames(rid2)]
    created2 = [f.payload for f in frames2 if isinstance(f.payload, AsyncTaskCreatedPayload)]
    assert len(created2) == 2
    assert created2[0].task_uid != created2[1].task_uid
    for p in created2:
        rec = await jobs_mgr.wait_for(p.task_uid)
        assert rec is not None and rec.status == "succeeded" and rec.artifact is not None

    # 3. 验证 schedule_create_job 先触发 HITL 审批暂停（未落库），再携带 HitlResolution 恢复落库
    _, rid3 = await svc.start_turn(
        message="创建一个每分钟执行一次的巡检定时任务",
        user_id="u1",
        mode="assistant",
        conversation_uid=cid,
    )
    frames3 = [f async for f in svc.stream_frames(rid3)]
    hitl_frames = [f.payload for f in frames3 if isinstance(f.payload, HitlRequestEventPayload)]
    assert len(hitl_frames) == 1
    assert isinstance(frames3[-1].payload, DonePayload) and frames3[-1].payload.finish_reason == "hitl_paused"
    assert await schedule_store.list_due_jobs(now=datetime(2099, 1, 1, tzinfo=timezone.utc)) == []

    _, rid4 = await svc.start_turn(
        message="确认批准创建该定时任务",
        user_id="u1",
        mode="assistant",
        conversation_uid=cid,
        hitl_resolution=HitlResolution(
            request_id=hitl_frames[0].request_id,
            selected_option_id="approve",
            action="confirm",
            approved=True,
            payload={
                "toolName": "schedule_create_job",
                "argumentsHash": (hitl_frames[0].metadata or {}).get("argumentsHash"),
            },
        ),
    )
    frames4 = [f async for f in svc.stream_frames(rid4)]
    assert isinstance(frames4[-1].payload, DonePayload) and frames4[-1].payload.finish_reason == "stop"
    jobs = await schedule_store.list_due_jobs(now=datetime(2099, 1, 1, tzinfo=timezone.utc))
    assert len(jobs) == 1
    assert jobs[0].name == "每日巡检"

    # 校验 TurnSnapshot 自动写入 assistant 消息且双审计均已入库（含 HITL 暂停轮次）
    saved_msgs = await convs.get_messages(cid)
    assistant_msgs = [m for m in saved_msgs if m.role == "assistant"]
    assert any(isinstance(m.metadata.get("turnSnapshot"), dict) for m in assistant_msgs)
    turn_audits = await audits.list_turn_audits(user_id="u1")
    tool_audits = await audits.list_tool_audits(user_id="u1")
    assert len(turn_audits) >= 3
    assert any(t.status == "hitl_paused" for t in turn_audits)
    assert any(t.tool_name == "delegate_deep_report" for t in tool_audits)
    assert any(t.tool_name == "schedule_create_job" for t in tool_audits)

    await svc.shutdown()
    await jobs_mgr.shutdown()
    await app.aclose()
    await pdf_client.aclose()
