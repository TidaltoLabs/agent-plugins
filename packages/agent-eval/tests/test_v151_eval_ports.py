"""v1.5.1 `agent-eval` 窄端口契约测试：传输端口、评审器端口、`None != 0` 与隔离导入校验。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys

import httpx
import pytest
from tidaltolabs.agent_core import AgentRuntimeApp, ModeSpec
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter, ModelSpec, ProviderConfig, RouterOptions, SlotBinding

from tidaltolabs.agent_eval import (
    EvalCase,
    GoldenEvalRunner,
    InMemorySingleTurnEvalTransport,
    LlmReplyJudge,
    RemoteEvalConfig,
    RemoteSseEvalRunner,
    RemoteSseSingleTurnTransport,
    ReplyJudgeProtocol,
    SingleTurnEvalOutcome,
    SingleTurnEvalTransport,
    StubReplyJudge,
)


def test_eval_ports_runtime_checkable() -> None:
    mem_transport = InMemorySingleTurnEvalTransport()
    assert isinstance(mem_transport, SingleTurnEvalTransport)

    sse_adapter = RemoteSseSingleTurnTransport(object())
    assert isinstance(sse_adapter, SingleTurnEvalTransport)

    stub_judge = StubReplyJudge()
    assert isinstance(stub_judge, ReplyJudgeProtocol)

    async def _noop_call(_msgs: list[dict[str, str]]) -> str:
        return '{"relevance": 5, "groundedness": 5, "clarity": 5}'

    llm_judge = LlmReplyJudge(_noop_call, judge_model="m1")
    assert isinstance(llm_judge, ReplyJudgeProtocol)


async def test_remote_sse_runner_with_custom_transport_and_stub_judge() -> None:
    transport = InMemorySingleTurnEvalTransport(
        outcomes={
            "c1": SingleTurnEvalOutcome(
                elapsed_ms=12,
                full_text="营收同比增长 20%",
                finish_reason="stop",
                events=("content_delta", "done"),
                prompt_tokens=100,
                completion_tokens=20,
                cached_tokens=50,
            ),
            "c2": SingleTurnEvalOutcome(
                elapsed_ms=8,
                full_text="无法确认",
                finish_reason="stop",
                events=("content_delta", "done"),
            ),
        }
    )
    graded_judge = StubReplyJudge(scores={"relevance": 5, "groundedness": 4, "clarity": 5}, reason="ok")
    runner = RemoteSseEvalRunner(
        transport=transport,
        config=RemoteEvalConfig(judge=graded_judge, concurrency=2),
    )
    # 彻底消除对底层传输私有属性的穿透
    assert not hasattr(runner, "_base_url")
    assert not hasattr(runner, "_session")

    cases = (
        EvalCase(case_id="c1", prompt="营收如何", expected_substrings=("20%",)),
        EvalCase(case_id="c2", prompt="未知问题", expected_substrings=("无法确认",)),
    )
    report = await runner.run(cases)
    assert report.total == 2 and report.passed == 2
    assert report.results[0].telemetry["judge"]["graded"] is True
    assert report.results[0].telemetry["judge"]["scores"] == {"relevance": 5, "groundedness": 4, "clarity": 5}
    assert len(graded_judge.calls) == 2

    # 外部注入 transport 不得被 Runner.aclose() 关闭
    await runner.aclose()
    assert transport.closed is False

    # 未评/异常评审器严格遵守 None != 0
    ungraded_judge = StubReplyJudge(graded=False, scores={"relevance": 0}, error="timeout")
    runner_ungraded = RemoteSseEvalRunner(
        transport=transport,
        config=RemoteEvalConfig(judge=ungraded_judge),
    )
    rep_ungraded = await runner_ungraded.run((cases[0],))
    j_dict = rep_ungraded.results[0].telemetry["judge"]
    assert j_dict["graded"] is False
    assert j_dict["scores"] is None
    assert j_dict["error"] == "timeout"

    # 自定义传输抛异常与取消透传
    def _boom(_case: EvalCase) -> SingleTurnEvalOutcome:
        raise RuntimeError("transport failed")

    runner_err = RemoteSseEvalRunner(transport=InMemorySingleTurnEvalTransport(handler=_boom))
    rep_err = await runner_err.run((cases[0],))
    assert rep_err.results[0].passed is False
    assert rep_err.results[0].node_errors[0]["node"] == "RuntimeError"

    def _cancel(_case: EvalCase) -> SingleTurnEvalOutcome:
        raise asyncio.CancelledError("cancelled")

    runner_cancel = RemoteSseEvalRunner(transport=InMemorySingleTurnEvalTransport(handler=_cancel))
    with pytest.raises(asyncio.CancelledError):
        await runner_cancel.run((cases[0],))


async def test_golden_eval_runner_accepts_reply_judge_protocol() -> None:
    def _handler(_req: httpx.Request) -> httpx.Response:
        chunk = {"choices": [{"delta": {"content": "Echo: hello"}, "finish_reason": "stop"}]}
        body = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\ndata: [DONE]\n\n"
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    router = LlmRouter(
        LlmKitConfig(
            providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
            models={"p/c": ModelSpec(id="p/c", provider="p", model_name="c", kind="chat", api="openai-completions")},
            slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/c")},
        ),
        options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(_handler))),
    )
    app = AgentRuntimeApp(llm=router)
    app.register_mode(ModeSpec(name="default", system_prompt="sys"))
    stub_judge = StubReplyJudge(scores={"relevance": 4, "groundedness": 4, "clarity": 5})
    runner = GoldenEvalRunner(app, judge=stub_judge)
    report = await runner.run([EvalCase(case_id="g1", prompt="hello", expected_substrings=("Echo: hello",))])
    assert report.passed == 1
    assert report.results[0].telemetry["judge"]["graded"] is True
    assert report.results[0].telemetry["judge"]["scores"]["relevance"] == 4


def test_agent_eval_zero_agent_runtime_import() -> None:
    code = (
        "import sys; "
        "import tidaltolabs.agent_eval; "
        "loaded = sorted(m for m in sys.modules if m.startswith('tidaltolabs.agent_runtime') "
        "or m.startswith('tidaltolabs.safe_sql')); "
        "assert not loaded, f'unexpected imports: {loaded}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"stderr={proc.stderr}"


async def test_remote_sse_single_turn_transport_uses_public_properties() -> None:
    """P2-1：`RemoteHttpSseEvalTransport` 暴露公开窄属性，`RemoteSseSingleTurnTransport` 不依赖私有字段。"""
    from tidaltolabs.agent_protocol import ContentDeltaPayload, DonePayload, SseEventFrame

    from tidaltolabs.agent_eval import RemoteHttpSseEvalTransport, RemoteSseTransportConfig

    def _sse_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=(
                "event: content_delta\ndata: {\"seq\":1,\"delta\":\"ok\"}\n\n"
                "event: done\ndata: {\"seq\":2,\"finishReason\":\"stop\"}\n\n"
            ),
            headers={"content-type": "text/event-stream"},
        )

    raw_transport = RemoteHttpSseEvalTransport(
        "http://eval.local",
        config=RemoteSseTransportConfig(
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(_sse_handler))
        ),
    )
    assert raw_transport.base_url == "http://eval.local"
    assert raw_transport.stream_path == "/runs/stream"
    assert raw_transport.start_run_path is None
    assert raw_transport.stream_run_path is None
    assert raw_transport.run_id_extractor is None
    assert raw_transport.session is not None

    # 仅暴露公开属性（无任何 _base_url / _session 私有字段）的对象亦可驱动单轮采集
    class _PublicOnlySession:
        async def stream_sse(self, _method: str, _url: str, *, json_body: object = None, on_frame: object) -> int:
            _ = json_body
            assert callable(on_frame)
            on_frame(SseEventFrame(seq=1, event="content_delta", payload=ContentDeltaPayload(seq=1, delta="pub")))
            on_frame(SseEventFrame(seq=2, event="done", payload=DonePayload(seq=2, finish_reason="stop")))
            return 200

    class _PublicOnlyTransport:
        base_url = "http://pub.local"
        stream_path = "/v2/stream"
        start_run_path = None
        stream_run_path = None
        run_id_extractor = None
        session = _PublicOnlySession()

        async def aclose(self) -> None:
            return None

    adapter = RemoteSseSingleTurnTransport(_PublicOnlyTransport())
    assert adapter.stream_path == "/v2/stream"
    outcome = await adapter.run_case(EvalCase(case_id="pub1", prompt="hi"))
    assert outcome.full_text == "pub"
    assert outcome.finish_reason == "stop"
    await raw_transport.aclose()
