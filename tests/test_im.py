"""[im] 过程卡片流式投影与飞书 Schema 2.0 渲染/无损分页测试。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from tidaltolabs.agent_protocol import build_sse_frame

from tidaltolabs.agent_plugins.im import (
    CardStreamConfig,
    FeishuProcessCardRenderer,
    ProcessCardState,
    ThrottledCardStreamSink,
    build_feishu_approval_card,
    build_feishu_resolved_approval_card,
    build_feishu_superseded_approval_card,
    deliver_final_card_reply,
    neutralize_card_contents,
    neutralize_mention_tags,
    split_markdown_for_cards,
)


class _FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now


@pytest.mark.asyncio
async def test_sink_short_qa_skips_process_card() -> None:
    sent: list[dict[str, Any]] = []
    patched: list[tuple[str, dict[str, Any]]] = []

    async def send_card(card: dict[str, Any]) -> str:
        sent.append(card)
        return "msg_1"

    async def patch_card(msg_id: str, card: dict[str, Any]) -> bool:
        patched.append((msg_id, card))
        return True

    sink = ThrottledCardStreamSink(
        renderer=FeishuProcessCardRenderer(),
        send_card_fn=send_card,
        patch_card_fn=patch_card,
        config=CardStreamConfig(initial_delay_seconds=0.5),
    )
    await sink.on_frame(build_sse_frame(1, "run_started", {"runId": "r1", "conversationUid": "c1", "mode": "default"}))
    await sink.on_frame(build_sse_frame(2, "content_delta", {"delta": "你好"}))
    await sink.on_frame(build_sse_frame(3, "done", {"finishReason": "stop"}))
    await sink.aclose()

    assert sink.card_message_id is None
    assert sent == []
    assert patched == []


@pytest.mark.asyncio
async def test_sink_lazy_create_after_delay() -> None:
    sent: list[dict[str, Any]] = []

    async def send_card(card: dict[str, Any]) -> str:
        sent.append(card)
        return "msg_lazy"

    async def patch_card(_msg_id: str, _card: dict[str, Any]) -> bool:
        return True

    sink = ThrottledCardStreamSink(
        renderer=FeishuProcessCardRenderer(),
        send_card_fn=send_card,
        patch_card_fn=patch_card,
        config=CardStreamConfig(initial_delay_seconds=0.02),
    )
    await sink.on_frame(build_sse_frame(1, "run_started", {"runId": "r1", "conversationUid": "c1", "mode": "default"}))
    await asyncio.sleep(0.05)
    await sink.on_frame(build_sse_frame(2, "done", {"finishReason": "stop"}))
    await sink.aclose()

    assert sink.card_message_id == "msg_lazy"
    assert len(sent) == 1
    assert "正在理解你的请求" in sent[0]["body"]["elements"][0]["content"]


@pytest.mark.asyncio
async def test_sink_hidden_steps_goal_folding_throttle_and_hitl_force_patch() -> None:
    clock = _FakeClock()
    sent: list[dict[str, Any]] = []
    patched: list[tuple[str, dict[str, Any]]] = []

    async def send_card(card: dict[str, Any]) -> str:
        sent.append(card)
        return "msg_card"

    async def patch_card(msg_id: str, card: dict[str, Any]) -> bool:
        patched.append((msg_id, card))
        return True

    sink = ThrottledCardStreamSink(
        renderer=FeishuProcessCardRenderer(),
        send_card_fn=send_card,
        patch_card_fn=patch_card,
        config=CardStreamConfig(initial_delay_seconds=1.0, min_patch_interval_seconds=0.6, clock=clock),
    )
    await sink.on_frame(build_sse_frame(1, "run_started", {"runId": "r1", "conversationUid": "c1", "mode": "default"}))
    # 隐藏 / 元步骤直接跳过，不触发建卡
    await sink.on_frame(
        build_sse_frame(
            2,
            "step_start",
            {"stepId": "s0", "toolName": "expand_tool_access", "title": "加载", "hidden": True},
        )
    )
    await sink.on_frame(build_sse_frame(3, "step_end", {"stepId": "s0", "status": "ok", "latencyMs": 5}))
    assert sink.card_message_id is None

    # 真实步骤触发建卡
    await sink.on_frame(
        build_sse_frame(4, "step_start", {"stepId": "s1", "toolName": "query_tasks", "title": "查询任务"})
    )
    assert sink.card_message_id == "msg_card"
    assert len(sent) == 1

    # 同目的并发第二步，在节流窗口内不发 PATCH
    clock.now += 0.1
    await sink.on_frame(
        build_sse_frame(5, "step_start", {"stepId": "s2", "toolName": "query_tasks", "title": "查询任务"})
    )
    assert len(patched) == 0

    # s1 结束但 s2 仍在跑，过节流窗后 PATCH 应仍显示 running 与 ×2
    clock.now += 0.7
    await sink.on_frame(build_sse_frame(6, "step_end", {"stepId": "s1", "status": "cached", "latencyMs": 10}))
    assert len(patched) == 1
    body_text = patched[-1][1]["body"]["elements"][1]["content"]
    assert "🔄 查询任务 ×2" in body_text

    # s2 结束、预览刷新与重置
    clock.now += 0.7
    await sink.on_frame(build_sse_frame(7, "step_end", {"stepId": "s2", "status": "ok", "latencyMs": 20}))
    clock.now += 0.7
    await sink.on_frame(build_sse_frame(8, "content_delta", {"delta": "草稿内容"}))
    await sink.on_frame(build_sse_frame(9, "content_reset", {"reason": "rewrite"}))
    # HITL 跳过节流强刷橙色等待状态
    await sink.on_frame(
        build_sse_frame(
            10,
            "hitl_request",
            {"requestId": "h1", "kind": "approval", "prompt": "确认删除该任务？"},
        )
    )
    assert patched[-1][1]["header"]["template"] == "orange"
    assert patched[-1][1]["header"]["title"]["content"] == "等待操作确认"
    await sink.aclose(error_text="HITL 期间不应覆盖为错误")
    assert patched[-1][1]["header"]["template"] == "orange"


@pytest.mark.asyncio
async def test_sink_fail_open_on_send_and_patch_errors() -> None:
    async def broken_send(_card: dict[str, Any]) -> str:
        raise RuntimeError("network down")

    async def broken_patch(_msg_id: str, _card: dict[str, Any]) -> bool:
        raise RuntimeError("patch failed")

    clock = _FakeClock()
    sink = ThrottledCardStreamSink(
        renderer=FeishuProcessCardRenderer(),
        send_card_fn=broken_send,
        patch_card_fn=broken_patch,
        config=CardStreamConfig(min_patch_interval_seconds=0.0, clock=clock),
    )
    await sink.on_frame(build_sse_frame(1, "step_start", {"stepId": "s1", "toolName": "t1", "title": "查数"}))
    assert sink.card_message_id is None
    await sink.aclose(error_text="失败也不抛异常")

    # 已有卡片但 patch 失败同样 Fail-Open
    sink2 = ThrottledCardStreamSink(
        renderer=FeishuProcessCardRenderer(),
        send_card_fn=broken_send,
        patch_card_fn=broken_patch,
        config=CardStreamConfig(existing_card_message_id="existing_1", min_patch_interval_seconds=0.0, clock=clock),
    )
    await sink2.on_frame(build_sse_frame(1, "step_start", {"stepId": "s1", "toolName": "t1", "title": "查数"}))
    await sink2.aclose(error_text="出错了")


def test_feishu_neutralize_and_approval_cards() -> None:
    text = "你好 <at id=all>所有人</at>，且 a < b 且 <3"
    cleaned = neutralize_mention_tags(text)
    assert "<at" not in cleaned
    assert "</at>" not in cleaned
    assert "＜at id=all>" in cleaned
    assert "a < b" in cleaned

    card = build_feishu_approval_card(
        "请确认：<at id=all></at> 删除",
        approve_value={"action": "approve", "raw": "<at id=all>"},
        reject_value={"action": "reject"},
    )
    assert card["schema"] == "2.0"
    assert card["config"] == {"update_multi": True}
    assert "<at" not in card["body"]["elements"][0]["content"]
    # 回调 value 原样保留不被误改
    assert card["body"]["elements"][1]["behaviors"] == [
        {"type": "callback", "value": {"action": "approve", "raw": "<at id=all>"}}
    ]

    resolved = build_feishu_resolved_approval_card("摘要", decision="approve")
    assert resolved["header"]["template"] == "green"
    superseded = build_feishu_superseded_approval_card("摘要")
    assert superseded["header"]["template"] == "grey"
    assert neutralize_card_contents([{"content": "<AT id=1>"}])[0]["content"] == "＜AT id=1>"


def test_split_markdown_lossless_table_code_and_amplification_guard() -> None:
    # 1. 大表格每个分片都重复表头
    rows = "\n".join(f"| 任务{i} | 进行中 |" for i in range(40))
    table = "| 标题 | 状态 |\n| --- | --- |\n" + rows
    parts = split_markdown_for_cards(table, max_chars=240)
    assert len(parts) > 1
    assert all(p.startswith("| 标题 | 状态 |\n| --- | --- |") for p in parts)

    # 2. 代码块跨分片自动闭合并重开围栏
    code = "```python\n" + "\n".join(f"x_{i} = {i}" for i in range(40)) + "\n```"
    code_parts = split_markdown_for_cards(code, max_chars=180)
    assert len(code_parts) > 1
    assert all(p.count("```") % 2 == 0 for p in code_parts)
    assert code_parts[1].startswith("```python\n")

    # 3. 畸形超长围栏行（或前置大量空格）放大防护：卡片数不会爆炸
    huge_fence = (" " * 500) + "```python" + ("x" * 1000) + "\n正文内容测试" * 20
    guarded_parts = split_markdown_for_cards(huge_fence, max_chars=300)
    assert len(guarded_parts) < 25

    # 4. 超长无换行单行按标点软切后无缝还原原文
    long_line = "这是一段没有换行的总结，包含很多信息。下一句继续说明具体结果！" * 15
    line_parts = split_markdown_for_cards(long_line, max_chars=120)
    assert len(line_parts) > 1
    assert "".join(line_parts) == long_line

    # 5. Renderer 默认渲染支持 completed/error 状态
    state = ProcessCardState(
        phase="error",
        steps=(),
        status_line="⚠️ 出错",
        error_text="出错",
        header_title="处理异常",
        header_template="red",
    )
    rendered = FeishuProcessCardRenderer().render(state)
    assert rendered["header"]["template"] == "red"


@pytest.mark.asyncio
async def test_deliver_final_card_reply_patch_fallback_and_pagination() -> None:
    sent: list[dict[str, Any]] = []
    patched: list[tuple[str, dict[str, Any]]] = []

    async def send_card(card: dict[str, Any]) -> str:
        sent.append(card)
        return f"new_{len(sent)}"

    async def ok_patch(msg_id: str, card: dict[str, Any]) -> bool:
        patched.append((msg_id, card))
        return True

    long_md = ("第一段内容比较长。\n\n" * 6).strip()
    ids = await deliver_final_card_reply(
        long_md,
        send_card_fn=send_card,
        patch_card_fn=ok_patch,
        process_card_message_id="proc_1",
        title="任务汇总",
        max_chars=45,
    )
    assert ids[0] == "proc_1"
    assert len(ids) > 1
    assert patched[0][1]["config"] == {"update_multi": True}
    assert patched[0][1]["header"]["title"]["content"] == f"任务汇总（1/{len(ids)}）"
    assert sent[0]["header"]["title"]["content"] == f"任务汇总（2/{len(ids)}）"

    # PATCH 异常降级新建
    async def broken_patch(_msg_id: str, _card: dict[str, Any]) -> bool:
        raise RuntimeError("patch fail")

    sent.clear()
    ids2 = await deliver_final_card_reply(
        "短回复",
        send_card_fn=send_card,
        patch_card_fn=broken_patch,
        process_card_message_id="proc_2",
        title="助手",
    )
    assert ids2 == ["new_1"]


@pytest.mark.asyncio
async def test_sink_custom_resolvers_and_error_close() -> None:
    clock = _FakeClock()
    sent: list[dict[str, Any]] = []
    patched: list[tuple[str, dict[str, Any]]] = []

    async def send_card(card: dict[str, Any]) -> str:
        sent.append(card)
        return "msg_err"

    async def patch_card(msg_id: str, card: dict[str, Any]) -> bool:
        patched.append((msg_id, card))
        return True

    sink = ThrottledCardStreamSink(
        renderer=FeishuProcessCardRenderer(),
        send_card_fn=send_card,
        patch_card_fn=patch_card,
        config=CardStreamConfig(
            step_visibility_resolver=lambda tool, _p: tool != "internal_probe",
            step_title_resolver=lambda tool, _p: "排查问题" if tool == "diag" else None,
            min_patch_interval_seconds=0.0,
            clock=clock,
        ),
    )
    await sink.on_frame(
        build_sse_frame(1, "step_start", {"stepId": "s0", "toolName": "meta", "title": "元", "isMeta": True})
    )
    await sink.on_frame(
        build_sse_frame(2, "step_start", {"stepId": "s1", "toolName": "internal_probe", "title": "探测"})
    )
    assert sink.card_message_id is None

    await sink.on_frame(build_sse_frame(3, "step_start", {"stepId": "s2", "toolName": "diag", "title": "diag"}))
    assert sink.card_message_id == "msg_err"
    assert "🔄 排查问题" in sent[0]["body"]["elements"][1]["content"]

    await sink.aclose(error_text="下游超时")
    assert patched[-1][1]["header"]["template"] == "red"
    assert "⚠️ 下游超时" in patched[-1][1]["body"]["elements"][0]["content"]


@pytest.mark.asyncio
async def test_deliver_final_card_reply_transform_and_neutralize() -> None:
    """验证 deliver_final_card_reply 的 card_transform 与 neutralize_mentions 净化生效，以及 Mapping/tuple 递归。"""
    from types import MappingProxyType

    from tidaltolabs.agent_plugins.im.feishu import neutralize_card_contents

    nested = MappingProxyType({"body": MappingProxyType({"elements": ({"content": "提醒 <at id=all>所有人</at>"},)})})
    sanitized = neutralize_card_contents(nested)
    assert "<at" not in sanitized["body"]["elements"][0]["content"]
    assert "＜at" in sanitized["body"]["elements"][0]["content"]

    patched: list[tuple[str, dict[str, Any]]] = []
    sent: list[dict[str, Any]] = []

    async def patch_card(msg_id: str, card: dict[str, Any]) -> bool:
        patched.append((msg_id, card))
        return True

    async def send_card(card: dict[str, Any]) -> str:
        sent.append(card)
        return f"m_{len(sent)}"

    def inject_unsafe_tag(card: dict[str, Any]) -> dict[str, Any]:
        # 故意在 transform 后注入 <at id=all>，验证 neutralize_mentions=True 会再次净化
        out = dict(card)
        out["body"] = {
            "elements": [
                *card["body"]["elements"],
                {"tag": "markdown", "content": "通知 <at id=all>全部</at>"},
            ]
        }
        return out

    ids = await deliver_final_card_reply(
        "第一段文本内容。" * 4,
        send_card_fn=send_card,
        patch_card_fn=patch_card,
        process_card_message_id="proc_n1",
        max_chars=24,
        neutralize_mentions=True,
        card_transform=inject_unsafe_tag,
    )
    assert ids[0] == "proc_n1"
    assert len(patched) == 1
    assert len(sent) >= 1
    for card in [patched[0][1], *sent]:
        assert "<at" not in str(card)
        assert "＜at" in str(card)


@pytest.mark.asyncio
async def test_im_sink_done_circuit_breaker_renders_error_state() -> None:
    """验证 done 帧携带 finish_reason='circuit_breaker' 时切入失败/熔断态且不覆盖已有错误。"""
    from tidaltolabs.agent_protocol import DonePayload, ErrorPayload, SseEventFrame

    patched: list[tuple[str, dict[str, Any]]] = []

    async def send_card(_card: dict[str, Any]) -> str:
        return "proc_cb"

    async def patch_card(msg_id: str, card: dict[str, Any]) -> bool:
        patched.append((msg_id, card))
        return True

    # 1. 无 reason_detail 且无 _error_text -> 使用 config.circuit_breaker_error_text
    sink_default = ThrottledCardStreamSink(
        renderer=FeishuProcessCardRenderer(),
        send_card_fn=send_card,
        patch_card_fn=patch_card,
        config=CardStreamConfig(
            existing_card_message_id="proc_cb_1",
            circuit_breaker_error_text="任务触发安全熔断，已中止执行。",
        ),
    )
    await sink_default.on_frame(
        SseEventFrame(seq=1, event="done", payload=DonePayload(seq=1, finish_reason="circuit_breaker"))
    )
    assert sink_default.error_text == "任务触发安全熔断，已中止执行。"
    assert sink_default.snapshot().phase == "error"
    assert sink_default.closed is True
    assert patched[-1][0] == "proc_cb_1"
    assert patched[-1][1]["header"]["template"] == "red"

    # 2. 有 reason_detail 时优先使用 reason_detail
    sink_detail = ThrottledCardStreamSink(
        renderer=FeishuProcessCardRenderer(),
        send_card_fn=send_card,
        patch_card_fn=patch_card,
        config=CardStreamConfig(existing_card_message_id="proc_cb_2"),
    )
    await sink_detail.on_frame(
        SseEventFrame(
            seq=2,
            event="done",
            payload=DonePayload(seq=2, finish_reason="circuit_breaker", reason_detail="预算耗尽熔断"),
        )
    )
    assert sink_detail.error_text == "预算耗尽熔断"
    assert sink_detail.snapshot().phase == "error"

    # 3. 已有 _error_text 时 done(circuit_breaker) 不覆盖原错误文案
    sink_keep = ThrottledCardStreamSink(
        renderer=FeishuProcessCardRenderer(),
        send_card_fn=send_card,
        patch_card_fn=patch_card,
        config=CardStreamConfig(existing_card_message_id="proc_cb_3"),
    )
    await sink_keep.on_frame(
        SseEventFrame(
            seq=3,
            event="error",
            payload=ErrorPayload(seq=3, error_code="BOOM", message="前置原始错误"),
        )
    )
    await sink_keep.on_frame(
        SseEventFrame(seq=4, event="done", payload=DonePayload(seq=4, finish_reason="circuit_breaker"))
    )
    assert sink_keep.error_text == "前置原始错误"
