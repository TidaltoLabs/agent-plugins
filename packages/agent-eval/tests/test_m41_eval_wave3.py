"""M41 Wave 3 回归测试：P0-1 HITL 审批对称性、P1-3 富遥测对齐、Golden Fixtures 回放与证据表规则。"""

from __future__ import annotations

import importlib
import json
import sys
import types
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from tidaltolabs.agent_protocol import (
    ChartArtifactPayload,
    ContentDeltaPayload,
    CustomArtifactPayload,
    DonePayload,
    EvidenceMetaPayload,
    EvidenceTablePayload,
    SseEventFrame,
    ThinkingDeltaPayload,
    format_sse_frame,
    parse_sse_frame,
)

from tidaltolabs.agent_eval import (
    AsyncEvalCase,
    EvalCaseResult,
    EvalRuleEngine,
    InProcessRuntimeEvalTransport,
    RemoteHttpSseEvalTransport,
    RemoteSseTransportConfig,
    case_result_to_rule_turn,
    extract_evidence_tables,
    find_evidence_table,
    get_evidence_table_meta,
    iter_golden_sse_frames,
    load_golden_fixtures,
    load_sse_golden_cases,
    replay_frames_through_accumulator,
)
from tidaltolabs.agent_eval.async_models import _build_hitl_resolution_from_script


def test_p0_hitl_resolution_default_approved_symmetry() -> None:
    """验证 action=revise/cancel 默认 approved=False，action=confirm 默认 approved=True。"""
    rev = _build_hitl_resolution_from_script("req_1", {"action": "revise", "customInput": "补一列"})
    assert rev.action == "revise"
    assert rev.approved is False
    assert rev.custom_input == "补一列"

    cancel = _build_hitl_resolution_from_script("req_2", {"action": "cancel"})
    assert cancel.action == "cancel"
    assert cancel.approved is False

    confirm = _build_hitl_resolution_from_script("req_3", {"action": "confirm", "values": {"a": 1}})
    assert confirm.action == "confirm"
    assert confirm.approved is True
    assert confirm.payload == {"values": {"a": 1}}

    # 显式传入 approved=False 且 action=confirm 时遵从 HitlResolution 对称语义
    explicit_false = _build_hitl_resolution_from_script("req_4", {"action": "confirm", "approved": False})
    assert explicit_false.approved is False
    assert explicit_false.action == "cancel"


def _build_rich_frames() -> list[SseEventFrame]:
    return [
        SseEventFrame(seq=1, event="thinking_delta", payload=ThinkingDeltaPayload(seq=1, delta="先查询指标")),
        SseEventFrame(
            seq=2,
            event="chart",
            payload=ChartArtifactPayload(seq=2, chart_id="c1", chart_type="bar", title="营收柱状图", option={"x": [1]}),
        ),
        SseEventFrame(
            seq=3,
            event="custom_artifact",
            payload=CustomArtifactPayload(
                seq=3,
                artifact_id="a1",
                artifact_type="canvas",
                title="摘要画布",
                data={"k": "v"},
            ),
        ),
        SseEventFrame(
            seq=4,
            event="evidence_table",
            payload=EvidenceTablePayload(
                seq=4,
                table_id="tbl_sales",
                title="华东营收明细",
                columns=["区域", "金额"],
                rows=[["上海", 100]],
                total_rows=1,
                metadata={"domainName": "finance", "data_source": "starrocks"},
            ),
        ),
        SseEventFrame(
            seq=5,
            event="evidence_meta",
            payload=EvidenceMetaPayload(
                seq=5,
                citations=[{"label": "营收口径"}],
                metadata={"sqlTrace": {"dialect": "starrocks"}},
            ),
        ),
        SseEventFrame(seq=6, event="content_delta", payload=ContentDeltaPayload(seq=6, delta="汇总完毕")),
        SseEventFrame(
            seq=7,
            event="done",
            payload=DonePayload(seq=7, finish_reason="stop", usage={"promptTokens": 10}),
        ),
    ]


@pytest.mark.asyncio
async def test_p1_inprocess_and_remote_rich_telemetry_symmetry() -> None:
    """验证 InProcessRuntimeEvalTransport 与 RemoteHttpSseEvalTransport 产出完全对称的富遥测。"""
    frames = _build_rich_frames()
    sse_body = "".join(format_sse_frame(f.event, f.payload) for f in frames).encode("utf-8")

    class _FakeApp:
        def create_context(self, **_kwargs: Any) -> Any:
            return types.SimpleNamespace(user_id="u1")

        async def run_turn(self, *_args: Any, **_kwargs: Any) -> AsyncIterator[SseEventFrame]:
            for f in frames:
                yield f

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/runs/stream"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_body)

    case = AsyncEvalCase(case_id="rich_sym_1", turns=("查询华东营收",), expected_substrings=("汇总完毕",))
    in_res = await InProcessRuntimeEvalTransport(_FakeApp()).execute_case(case)  # type: ignore[arg-type]

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        remote_t = RemoteHttpSseEvalTransport(
            "http://eval.local",
            config=RemoteSseTransportConfig(http_client=client),
        )
        rem_res = await remote_t.execute_case(case)

    assert in_res.passed and rem_res.passed
    for key in ("charts", "customArtifacts", "evidenceTables", "evidenceMeta", "thinkingText"):
        assert key in in_res.telemetry
        assert in_res.telemetry[key] == rem_res.telemetry[key]


def test_evidence_helpers_and_rule_engine() -> None:
    """验证 extract/get/find helper（含 camel/snake 互查与回退开关）及规则引擎新增规则。"""
    nested_table = {
        "tableId": "tbl_1",
        "title": "销售区域明细",
        "metadata": {"dataSource": "starrocks", "zeroFlag": 0, "falseFlag": False},
    }
    legacy_table = {
        "table_id": "tbl_2",
        "title": "历史汇总表",
        "domain_name": "legacy_ops",
    }
    result = EvalCaseResult(
        case_id="ev_1",
        passed=True,
        latency_ms=10,
        finish_reason="stop",
        events=("evidence_table", "done"),
        response_text="ok",
        telemetry={"evidenceTables": [nested_table, legacy_table]},
    )

    assert len(extract_evidence_tables(result)) == 2
    assert len(extract_evidence_tables({"evidence_tables": [legacy_table]})) == 1
    assert len(extract_evidence_tables([nested_table])) == 1
    assert extract_evidence_tables(None) == []
    assert extract_evidence_tables("invalid") == []

    # camelCase <-> snake_case 互查及 falsy 值保留
    assert get_evidence_table_meta(nested_table, "data_source") == "starrocks"
    assert get_evidence_table_meta(nested_table, "dataSource") == "starrocks"
    assert get_evidence_table_meta(nested_table, "zero_flag") == 0
    assert get_evidence_table_meta(nested_table, "false_flag") is False

    # 旧顶层键回退开关
    assert get_evidence_table_meta(legacy_table, "domainName") == "legacy_ops"
    assert get_evidence_table_meta(legacy_table, "domainName", fallback_top_level=False) is None

    found = find_evidence_table(
        result, table_id="tbl_1", title_contains="明细", meta_equals={"data_source": "starrocks"}
    )
    assert found is not None and found["tableId"] == "tbl_1"
    assert find_evidence_table(result, table_id="tbl_1", meta_equals={"data_source": "mysql"}) is None
    assert find_evidence_table(result, meta_equals={"domainName": "legacy_ops"}) is not None

    turn = case_result_to_rule_turn(result)
    assert turn.telemetry is not None and len(turn.telemetry["evidenceTables"]) == 2

    engine = EvalRuleEngine()
    assert engine.evaluate({"evidence_tables_min": 2}, turn).passed
    assert not engine.evaluate({"evidence_tables_min": 3}, turn).passed
    assert engine.evaluate(
        {"evidence_table_meta": {"table_id": "tbl_1", "meta": {"data_source": "starrocks"}}},
        turn,
    ).passed
    assert engine.evaluate(
        {"evidence_table_meta": [{"key": "domainName", "equals": "legacy_ops"}, {"key": "zero_flag"}]},
        turn,
    ).passed
    assert engine.evaluate({"evidence_table_meta": {"data_source": "starrocks"}}, turn).passed
    assert not engine.evaluate(
        {"evidence_table_meta": {"table_id": "tbl_2", "domainName": "legacy_ops", "fallback_top_level": False}},
        turn,
    ).passed
    assert not engine.evaluate(
        {"evidence_table_meta": {"table_id": "missing", "data_source": "starrocks"}},
        turn,
    ).passed


def test_protocol_fixtures_replay_or_missing_diagnostic() -> None:
    """当安装了 agent-protocol>=1.2.0rc1 时直接回放全部 19 类 SSE 黄金帧，否则校验清晰诊断。"""
    try:
        importlib.import_module("tidaltolabs.agent_protocol.fixtures")
    except ImportError:
        with pytest.raises(ImportError, match="tidaltolabs-agent-protocol>=1.2.0rc1"):
            load_sse_golden_cases()
        # 使用轻量 mock 夹具验证 iter_golden_sse_frames / replay_frames_through_accumulator
        rich_frames = _build_rich_frames()
        fake_cases = [
            {"expectValid": False, "frame": "bad"},
            {"expectValid": True, "frame": format_sse_frame(rich_frames[3].event, rich_frames[3].payload)},
            {"expectValid": True, "frame": format_sse_frame(rich_frames[4].event, rich_frames[4].payload)},
            {"expectValid": True, "frame": format_sse_frame(rich_frames[-1].event, rich_frames[-1].payload)},
        ]
        fake_mod = types.ModuleType("tidaltolabs.agent_protocol.fixtures")
        fake_mod.load_golden_fixtures = lambda _name: {"cases": fake_cases}  # type: ignore[attr-defined]
        fake_mod.load_sse_golden_cases = lambda: fake_cases  # type: ignore[attr-defined]
        with patch.dict(sys.modules, {"tidaltolabs.agent_protocol.fixtures": fake_mod}):
            assert "cases" in load_golden_fixtures("sse-events")
            ev_frames = list(iter_golden_sse_frames(event_filter="evidence_table"))
            assert len(ev_frames) == 1
            acc, rich_buf = replay_frames_through_accumulator(iter_golden_sse_frames())
            assert len(rich_buf.evidence_tables) == 1
            assert "evidenceTables" in acc.telemetry
            assert "evidenceMeta" in acc.telemetry
        return

    # 真实 agent-protocol>=1.2.0rc1 随包 Golden Fixtures 全 19 类回放验证
    all_cases = load_sse_golden_cases()
    assert len(all_cases) > 0
    assert "cases" in load_golden_fixtures("sse-events")

    all_frames = list(iter_golden_sse_frames())
    acc, rich_buf = replay_frames_through_accumulator(all_frames)
    unique_events = set(acc.events)
    assert len(unique_events) == 19
    assert {
        "evidence_table",
        "evidence_meta",
        "hitl_request",
        "phase_changed",
        "done",
        "error",
    }.issubset(unique_events)
    assert len(rich_buf.evidence_tables) >= 1
    assert rich_buf.evidence_meta
    assert "evidenceTables" in acc.telemetry
    assert "evidenceMeta" in acc.telemetry
    assert len(acc.transitions) >= 1

    # 单独验证 circuit_breaker done 帧可正确解析与回放
    cb_frames = [
        parse_sse_frame(str(c["frame"]))
        for c in all_cases
        if c.get("expectValid") and "circuit_breaker" in json.dumps(c)
    ]
    assert cb_frames
    cb_acc, _ = replay_frames_through_accumulator(cb_frames)
    assert cb_acc.finish_reason == "circuit_breaker" or any(
        t.get("reason") == "circuit_breaker" for t in cb_acc.transitions
    )


def test_redteam_p2_evidence_bool_int_strictness_buffer_copy_and_attr_error() -> None:
    """【P2】严格区分 bool/int、非法规则入参校验、RichTelemetryBuffer 深拷贝与 AttributeError 诊断。"""
    from tidaltolabs.agent_eval._http_sse import RichTelemetryBuffer
    from tidaltolabs.agent_eval.models import EvalCaseResult

    tbl = {"tableId": "t1", "title": "明细", "metadata": {"zeroInt": 0, "oneInt": 1, "flag": False}}
    res = EvalCaseResult(
        case_id="rt_p2",
        passed=True,
        latency_ms=1,
        finish_reason="stop",
        events=("evidence_table", "done"),
        response_text="ok",
        telemetry={"evidenceTables": [tbl]},
    )
    assert find_evidence_table(res, meta_equals={"zeroInt": False}) is None
    assert find_evidence_table(res, meta_equals={"oneInt": True}) is None
    assert find_evidence_table(res, meta_equals={"flag": 0}) is None
    assert find_evidence_table(res, meta_equals={"zeroInt": 0}) is not None

    turn = case_result_to_rule_turn(res)
    engine = EvalRuleEngine()
    assert not engine.evaluate({"evidence_tables_min": True}, turn).passed
    assert not engine.evaluate({"evidence_tables_min": 1.5}, turn).passed
    assert not engine.evaluate({"evidence_tables_min": -1}, turn).passed
    assert not engine.evaluate({"evidence_table_meta": []}, turn).passed
    assert not engine.evaluate({"evidence_table_meta": {"table_id": "t1", "meta": "bad"}}, turn).passed
    assert not engine.evaluate({"evidence_table_meta": {"table_id": "t1"}}, turn).passed
    assert not engine.evaluate({"evidence_table_meta": {"key": "zeroInt", "equals": False}}, turn).passed

    # RichTelemetryBuffer.apply_defaults 写入深拷贝，防止外部修改污染缓冲区
    buf = RichTelemetryBuffer()
    buf.evidence_tables.append({"tableId": "t1", "metadata": {"k": "orig"}})
    telem: dict[str, Any] = {}
    buf.apply_defaults(telem)
    telem["evidenceTables"][0]["metadata"]["k"] = "mutated"
    assert buf.evidence_tables[0]["metadata"]["k"] == "orig"

    # protocol_fixtures 兼容模块存在但缺少预期函数（AttributeError）时给出一致诊断
    broken_mod = types.ModuleType("tidaltolabs.agent_protocol.fixtures")
    with patch.dict(sys.modules, {"tidaltolabs.agent_protocol.fixtures": broken_mod}):
        with pytest.raises(ImportError, match="tidaltolabs-agent-protocol>=1.2.0rc1"):
            load_sse_golden_cases()


@pytest.mark.asyncio
async def test_rc3_golden_eval_runner_rich_telemetry_buffer() -> None:
    """【P2】GoldenEvalRunner._run_one 接入 RichTelemetryBuffer 回填缺失富载荷且不覆写已有字段。"""
    from tidaltolabs.agent_eval import EvalCase, GoldenEvalRunner

    frames = _build_rich_frames()
    # 替换为包含部分遥测的 done 帧，验证已有 charts 保留、其余富载荷由 buffer 回填
    frames[-1] = SseEventFrame(
        seq=7,
        event="done",
        payload=DonePayload(
            seq=7,
            finish_reason="stop",
            usage={"promptTokens": 10},
            telemetry={"charts": [{"chartId": "from_done"}]},
        ),
    )

    class _FakeKernel:
        def add_transition_listener(self, _listener: Any) -> None:
            return None

        def remove_transition_listener(self, _listener: Any) -> None:
            return None

    class _FakeApp:
        kernel = _FakeKernel()

        async def run_turn(self, *_args: Any, **_kwargs: Any) -> AsyncIterator[SseEventFrame]:
            for frame in frames:
                yield frame

    runner = GoldenEvalRunner(_FakeApp())  # type: ignore[arg-type]
    report = await runner.run(
        [EvalCase(case_id="rich_local", prompt="查询华东营收", expected_substrings=("汇总完毕",))]
    )
    assert report.total == 1 and report.passed == 1
    telem = report.results[0].telemetry
    assert telem["charts"] == [{"chartId": "from_done"}]
    assert len(telem["customArtifacts"]) == 1
    assert len(telem["evidenceTables"]) == 1
    assert telem["evidenceTables"][0]["tableId"] == "tbl_sales"
    assert telem["evidenceMeta"]["citations"] == [{"label": "营收口径"}]
    assert telem["thinkingText"] == "先查询指标"
