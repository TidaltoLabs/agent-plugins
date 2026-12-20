"""egress 出口守卫与中文默认回退画像单元测试。"""

from __future__ import annotations

import json
from typing import Any

import httpx
from tidaltolabs.agent_core import AgentContext, AgentRuntimeApp, ModeSpec
from tidaltolabs.agent_core.hooks import ExitAccept, ExitForceContinue
from tidaltolabs.agent_core.output_guard import ModeFallbackProfile
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter, ModelSpec, ProviderConfig, RouterOptions, SlotBinding

from tidaltolabs.agent_plugins.egress import (
    DEFAULT_BUSINESS_FALLBACK_PROFILE,
    DEFAULT_LANGUAGE_FALLBACK_REPLY,
    DEFAULT_TECHNICAL_FALLBACK_PROFILE,
    DEFAULT_ZH_FALLBACK_PROFILES,
    EgressCapability,
    ReplyLanguageConfig,
    ReplyLanguageExitGateHook,
    UnfinishedTenseExitGateHook,
    build_bi_ops_fallback_profiles,
    is_english_dominant,
    language_ratio,
    looks_unfinished,
)


def _make_router(handler: Any) -> LlmRouter:
    cfg = LlmKitConfig(
        providers={"mock": ProviderConfig(id="mock", base_url="http://mock.local/v1")},
        models={
            "mock/chat": ModelSpec(
                id="mock/chat",
                provider="mock",
                model_name="mock-m",
                kind="chat",
                api="openai-completions",
            )
        },
        slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="mock/chat")},
    )
    return LlmRouter(cfg, options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))


def test_language_helpers_and_fallback_profiles() -> None:
    """验证语种占比、未完成将来时识别及默认中文回退画像预设。"""
    assert language_ratio("hello world", "This is an English reply with many words.") is None
    assert language_ratio("帮我查一下", "太短") is None
    assert is_english_dominant(
        "请总结这份季度经营报告",
        "This report summarizes the quarterly operating revenue and profit margin clearly for stakeholders.",
    )
    assert not is_english_dominant(
        "请总结这份季度经营报告",
        "本报告清晰汇总了本季度的营业收入、利润率与关键增长驱动因素。",
    )
    # 代码标识符与蛇形命名不应拉低中文占比
    assert not is_english_dominant(
        "排查一下错误码",
        "请检查字段 `user_profile_sync_status` 与 `order_payment_callback_handler` 是否正确落库。",
    )

    assert looks_unfinished("好的，我来帮你查询最新销售数据。")
    assert looks_unfinished("我先为您拉取最近七天的明细。")
    assert not looks_unfinished("已查得最近七天的销售额为 128 万元。")
    assert not looks_unfinished("")

    profiles = build_bi_ops_fallback_profiles()
    assert set(profiles.keys()) == {"business", "technical"}
    assert isinstance(DEFAULT_BUSINESS_FALLBACK_PROFILE, ModeFallbackProfile)
    assert isinstance(DEFAULT_TECHNICAL_FALLBACK_PROFILE, ModeFallbackProfile)
    assert DEFAULT_ZH_FALLBACK_PROFILES["business"] is DEFAULT_BUSINESS_FALLBACK_PROFILE
    assert DEFAULT_BUSINESS_FALLBACK_PROFILE.forbid_raw_identifiers is True
    assert DEFAULT_TECHNICAL_FALLBACK_PROFILE.forbid_raw_identifiers is False


async def test_reply_language_exit_gate_rewrite_and_exception_policies() -> None:
    """验证 ReplyLanguageExitGateHook 改写成功、回调通知与异常 Fail-Open/固定兜底。"""
    enforced_events: list[tuple[str, str, bool]] = []

    def _ok_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "这是经过改写后的简体中文回复，内容完整且准确覆盖全部关键业务指标。",
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20},
            },
        )

    hook = ReplyLanguageExitGateHook(
        config=ReplyLanguageConfig(failure_policy="fail_open"),
        on_enforced=lambda _ctx, orig, final, used_fb: enforced_events.append((orig, final, used_fb)),
    )
    assert hook.failure_policy == "fail_open"
    mode = ModeSpec(name="assistant", system_prompt="sys")
    ctx = AgentContext(
        user_id="u1",
        username="alice",
        mode="assistant",
        principal=None,
        conversation_uid="c1",
        run_id="r1",
        latest_user_text="请给出本季度核心经营指标结论",
        llm=_make_router(_ok_handler),
    )
    en_draft = "The quarterly operating metrics show steady growth across every primary business division."
    verdict = await hook.check_exit(en_draft, mode, ctx)
    assert isinstance(verdict, ExitAccept)
    assert "简体中文回复" in verdict.final_text
    assert len(enforced_events) == 1 and enforced_events[0][2] is False

    # 异常场景：默认 fail_open 放行原回复；开启 fallback_on_exception 返回固定中文兜底
    def _boom_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=json.dumps({"error": "upstream down"}))

    ctx_boom = AgentContext(
        user_id="u1",
        username="alice",
        mode="assistant",
        principal=None,
        conversation_uid="c1",
        run_id="r2",
        latest_user_text="请解释原因",
        llm=_make_router(_boom_handler),
    )
    v_open = await hook.check_exit(en_draft, mode, ctx_boom)
    assert isinstance(v_open, ExitAccept) and v_open.final_text == en_draft

    hook_fb = ReplyLanguageExitGateHook(config=ReplyLanguageConfig(fallback_on_exception=True))
    v_fb = await hook_fb.check_exit(en_draft, mode, ctx_boom)
    assert isinstance(v_fb, ExitAccept) and v_fb.final_text == DEFAULT_LANGUAGE_FALLBACK_REPLY


async def test_unfinished_tense_gate_uses_usage_steps_and_capability_install() -> None:
    """验证 UnfinishedTenseExitGateHook 读取 ctx.usage.executed_tool_steps 与 EgressCapability 挂载。"""
    hook = UnfinishedTenseExitGateHook(require_tool_activity=True)
    assert hook.failure_policy == "fail_open"
    mode = ModeSpec(name="assistant", system_prompt="sys")
    router = _make_router(lambda _r: httpx.Response(200, json={}))
    ctx = AgentContext(
        user_id="u1",
        username="alice",
        mode="assistant",
        principal=None,
        conversation_uid="c1",
        run_id="r1",
        llm=router,
    )
    # 无工具活动时放行
    v_no_act = await hook.check_exit("好的，我这就去查", mode, ctx)
    assert isinstance(v_no_act, ExitAccept)

    # 通过 ctx.usage.executed_tool_steps 触发拦截；已完成态草稿应直接放行
    ctx.usage.executed_tool_steps = 2
    v_force = await hook.check_exit("好的，我这就去查", mode, ctx)
    assert isinstance(v_force, ExitForceContinue)
    v_done = await hook.check_exit("已查得本季度营收为 320 万元。", mode, ctx)
    assert isinstance(v_done, ExitAccept)

    # 自定义 user_text_resolver、空草稿/中文草稿直通，以及异步回调异常兜底不中断出口
    async def _bad_async_cb(_ctx: AgentContext, _orig: str, _final: str, _fb: bool) -> None:
        raise RuntimeError("callback failed")

    lang_hook = ReplyLanguageExitGateHook(
        config=ReplyLanguageConfig(max_rewrites=1),
        user_text_resolver=lambda _c: "请总结关键指标",
        on_enforced=_bad_async_cb,
    )
    assert isinstance(await lang_hook.check_exit("", mode, ctx), ExitAccept)
    assert isinstance(await lang_hook.check_exit("本季度收入同比增长稳定。", mode, ctx), ExitAccept)

    still_en_router = _make_router(
        lambda _r: httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": (
                                "This rewritten answer is still completely in English without Chinese characters."
                            ),
                        }
                    }
                ]
            },
        )
    )
    ctx_still_en = AgentContext(
        user_id="u1",
        username="alice",
        mode="assistant",
        principal=None,
        conversation_uid="c1",
        run_id="r3",
        llm=still_en_router,
    )
    v_fallback = await lang_hook.check_exit(
        "The quarterly operating metrics show steady growth across every primary business division.",
        mode,
        ctx_still_en,
    )
    assert isinstance(v_fallback, ExitAccept)
    assert v_fallback.final_text == DEFAULT_LANGUAGE_FALLBACK_REPLY

    app = AgentRuntimeApp(llm=router)
    cap = EgressCapability()
    assert cap.name == "egress"
    cap.install(app)
    assert set(cap.fallback_profiles.keys()) == {"business", "technical"}
    await app.aclose()
