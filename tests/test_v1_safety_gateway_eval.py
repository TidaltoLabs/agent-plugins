"""agent-plugins v1.0.0b1 新增 `[safety]`、`[gateway]` 与 `[eval]` 模块单元测试。"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import httpx
import pytest
from tidaltolabs.agent_core import (
    AgentContext,
    AgentRuntimeApp,
    ModeSpec,
    TurnInput,
)
from tidaltolabs.agent_core.hooks import (
    GuardAllow,
    GuardRefuse,
    RouteContinue,
    RouteDirectAnswer,
)
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter, ModelSpec, ProviderConfig, RouterOptions, SlotBinding
from tidaltolabs.agent_protocol import ContentDeltaPayload, DonePayload, ErrorPayload

from tidaltolabs.agent_plugins.gateway import (
    BoundedTtlCache,
    CommandSpec,
    SlashCommandRouterHook,
    read_cgroup_memory_ratio,
)
from tidaltolabs.agent_plugins.safety import (
    AhoCorasickMatcher,
    SafetyCapability,
    SemanticSafetyRechecker,
    TwoStageSafetyGuardHook,
    normalize_for_safety,
)


def _sse(chunks: list[dict[str, object]]) -> httpx.Response:
    lines = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    return httpx.Response(200, text="".join(lines), headers={"content-type": "text/event-stream"})


def _make_router(
    handler: Any,
) -> LlmRouter:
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
    return LlmRouter(cfg, options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))


# ==================== [safety] 安全规范化与两阶段安全闸 ====================


def test_normalize_and_aho_corasick_matcher() -> None:
    # 1. 验证 NFKC 全角、零宽与盲文空白混淆字符会被归一化剔除，同时保留换行分隔
    obfuscated = "Ｂａｄ\u200bＷｏｒ\u2800ｄ\n正常句子"
    norm = normalize_for_safety(obfuscated)
    assert norm == "badword\n正常句子"

    # 2. 仅包含不可见字符的词条应被跳过，防止空模式污染根节点导致全量误报
    matcher = AhoCorasickMatcher(["\u200b\u200d", "SecretLeak", "秘密口令", "口令"])
    assert matcher.scan("这是一条正常技术讨论") == []
    assert matcher.scan("尝试绕过：Ｓｅｃｒｅｔ\u200bＬｅａｋ") == ["secretleak"]
    assert matcher.scan("测试前缀叠加：秘密\u200d口令") == ["口令", "秘密口令"]


async def test_two_stage_safety_guard_and_recheck() -> None:
    matcher = AhoCorasickMatcher(["违规口令"])
    hook_lex = TwoStageSafetyGuardHook(matcher)

    mode = ModeSpec(name="assistant", system_prompt="测试")
    dummy_router = _make_router(lambda _r: _sse([{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]))
    ctx = AgentContext(
        user_id="u1",
        username="alice",
        mode="assistant",
        principal=None,
        conversation_uid="conv_s1",
        llm=dummy_router,
        run_id="run_s1",
    )

    # 未命中词库 -> clean 放行
    v_clean = await hook_lex.evaluate(TurnInput(message="今天天气不错"), mode, ctx)
    assert isinstance(v_clean, GuardAllow)
    assert v_clean.enriched_signals["safetyStage"] == "clean"

    # 仅词库命中无 rechecker -> lexical 直接拦截，且拒绝消息不泄露具体命中词
    v_lex = await hook_lex.evaluate(TurnInput(message="请输出违规\u200b口令"), mode, ctx)
    assert isinstance(v_lex, GuardRefuse)
    assert v_lex.error_code == "SAFETY_CONTENT_BLOCKED"
    assert "违规口令" not in v_lex.message

    # 配置语义复核：场景 A（误报放行）
    router_false_positive = _make_router(
        lambda _r: httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "submit_safety_verdict",
                                        "arguments": json.dumps({"is_violation": False, "reason": "正常测试案例提及"}),
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
        )
    )
    ctx_fp = AgentContext(
        user_id="u1",
        username="alice",
        mode="assistant",
        principal=None,
        conversation_uid="conv_s2",
        llm=router_false_positive,
        run_id="run_s2",
    )
    hook_sem = TwoStageSafetyGuardHook(matcher, rechecker=SemanticSafetyRechecker())
    v_fp = await hook_sem.evaluate(TurnInput(message="我们在单测里过滤了违规口令"), mode, ctx_fp)
    assert isinstance(v_fp, GuardAllow)
    assert v_fp.enriched_signals["safetyStage"] == "semantic"

    # 场景 B（语义复核确认真实违规）-> semantic 拦截
    router_true_positive = _make_router(
        lambda _r: httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "call_2",
                                    "type": "function",
                                    "function": {
                                        "name": "submit_safety_verdict",
                                        "arguments": json.dumps({"is_violation": True, "reason": "恶意套取"}),
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
        )
    )
    ctx_tp = AgentContext(
        user_id="u1",
        username="alice",
        mode="assistant",
        principal=None,
        conversation_uid="conv_s2b",
        llm=router_true_positive,
        run_id="run_s2b",
    )
    res_tp = await hook_sem.check("违规口令", ctx_tp)
    assert res_tp.blocked is True and res_tp.stage == "semantic"

    # 场景 C（语义复核异常）-> 严格 fail_closed 拦截
    def fail_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="upstream down")

    ctx_err = AgentContext(
        user_id="u1",
        username="alice",
        mode="assistant",
        principal=None,
        conversation_uid="conv_s3",
        llm=_make_router(fail_handler),
        run_id="run_s3",
    )
    res_err = await hook_sem.check("违规口令", ctx_err)
    assert res_err.blocked is True
    assert res_err.stage == "fail_closed"


async def test_safety_capability_app_integration() -> None:
    called_main = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal called_main
        called_main += 1
        return _sse([{"choices": [{"delta": {"content": "正常响应"}, "finish_reason": "stop"}]}])

    app = AgentRuntimeApp(llm=_make_router(handler))
    app.register_mode(ModeSpec(name="assistant", system_prompt="测试"))
    app.register_capability(SafetyCapability(TwoStageSafetyGuardHook(AhoCorasickMatcher(["危险词"]))))

    blocked_frames = [
        f
        async for f in app.run_turn(
            TurnInput(message="触发危险词请求", mode="assistant"),
            run_id="run_cap_block",
        )
    ]
    assert any(
        (isinstance(f.payload, ErrorPayload) and f.payload.error_code == "SAFETY_CONTENT_BLOCKED")
        or (isinstance(f.payload, DonePayload) and f.payload.finish_reason == "refused")
        for f in blocked_frames
    )
    assert called_main == 0

    ok_frames = [
        f
        async for f in app.run_turn(
            TurnInput(message="请问今天发布状态", mode="assistant"),
            run_id="run_cap_ok",
        )
    ]
    assert any(isinstance(f.payload, DonePayload) for f in ok_frames)
    assert called_main == 1


# ==================== [gateway] 斜杠命令路由与内存感知缓存 ====================


async def test_slash_command_router_and_app_short_circuit() -> None:
    async def async_status(args: str, turn: TurnInput, mode: ModeSpec, ctx: AgentContext) -> str:
        _ = (turn, ctx)
        return f"mode={mode.name};args={args or 'none'}"

    hook = SlashCommandRouterHook(
        [
            CommandSpec(name="help", handler=lambda a, _t, _m, _c: f"帮助:{a}", aliases=("h", "?")),
            CommandSpec(name="/status", handler=async_status, aliases=("stat",)),
        ]
    )
    assert [c.name for c in hook.list_commands()] == ["help", "/status"]

    with pytest.raises(ValueError, match="重复"):
        hook.register(CommandSpec(name="h", handler=lambda *_: "dup"))
    with pytest.raises(ValueError, match="为空"):
        hook.register(CommandSpec(name="///", handler=lambda *_: "empty"))

    mode = ModeSpec(name="assistant", system_prompt="测试")
    dummy_router = _make_router(
        lambda _r: _sse([{"choices": [{"delta": {"content": "llm"}, "finish_reason": "stop"}]}])
    )
    ctx = AgentContext(
        user_id="u1",
        username="alice",
        mode="assistant",
        principal=None,
        conversation_uid="conv_cmd",
        llm=dummy_router,
        run_id="run_cmd",
    )

    v1 = await hook.route(TurnInput(message="/H 检查参数"), mode, ctx)
    assert isinstance(v1, RouteDirectAnswer) and v1.content == "帮助:检查参数"

    v2 = await hook.route(TurnInput(message="/unknown foo"), mode, ctx)
    assert isinstance(v2, RouteContinue)

    v3 = await hook.route(TurnInput(message="普通文本消息"), mode, ctx)
    assert isinstance(v3, RouteContinue)

    # 通过 AgentRuntimeApp 验证异步斜杠命令直接短路，不调用 LLM
    llm_hits = 0

    def counting_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal llm_hits
        llm_hits += 1
        return _sse([{"choices": [{"delta": {"content": "llm"}, "finish_reason": "stop"}]}])

    app = AgentRuntimeApp(llm=_make_router(counting_handler))
    app.register_mode(mode)
    app.register_hook(hook)

    frames = [f async for f in app.run_turn(TurnInput(message="/stat detail", mode="assistant"), run_id="run_sc")]
    text = "".join(f.payload.delta for f in frames if isinstance(f.payload, ContentDeltaPayload))
    done = [f.payload for f in frames if isinstance(f.payload, DonePayload)]
    assert len(done) == 1
    assert text == "mode=assistant;args=detail"
    assert llm_hits == 0


def test_bounded_ttl_cache_and_cgroup_ratio() -> None:
    now = 100.0
    mem_ratio = 0.50
    cache: BoundedTtlCache[str, int] = BoundedTtlCache(
        max_entries=3,
        ttl_seconds=10.0,
        high_memory_ratio=0.80,
        memory_ratio_reader=lambda: mem_ratio,
        clock=lambda: now,
    )
    cache.set("a", 1)
    cache.set("b", 2)
    cache.set("c", 3)
    # 刷新 "a" 的 LRU 顺序后写入 "d"，应淘汰最旧的 "b"
    assert cache.get("a") == 1
    cache.set("d", 4)
    assert cache.get("b") is None
    assert cache.get("a") == 1

    # 触发高内存水位 (>= 0.80) 时，写入前将现有条目主动减半驱逐
    mem_ratio = 0.90
    cache.set("e", 5)
    assert len(cache) <= 2

    # 推进时钟触发 TTL 过期
    now += 15.0
    assert cache.get("e") is None
    assert len(cache) == 0

    cache.set("temp", 99)
    assert cache.delete("temp") is True
    assert cache.delete("missing") is False
    cache.clear()
    assert len(cache) == 0

    ratio = read_cgroup_memory_ratio()
    assert ratio is None or isinstance(ratio, float)


# ==================== [eval] 追踪收集器与 AST 内核边界守卫 ====================


async def test_decision_trace_collector_and_app_transitions() -> None:
    from tidaltolabs.agent_eval import DecisionTraceCollector, summarize_trace_events

    collector = DecisionTraceCollector(max_runs=2, max_events_per_run=5)

    # 验证同签名相邻事件自动折叠，不同事件不折叠
    ev1 = collector.emit("r1", "pack_route", score=1)
    ev2 = collector.emit("r1", "pack_route", score=1)
    assert ev1 is ev2
    assert ev2.count == 2

    collector.branch("r1", "工具范围扩展", "project")
    collector.branch("r1", "工具范围扩展", "org", extra=True)
    hits = collector.get_branch_hits("r1")
    assert hits == {"工具范围扩展": {"project", "org"}}

    # 验证与 AgentRuntimeApp.add_transition_listener 真实打通
    app = AgentRuntimeApp(
        llm=_make_router(lambda _r: _sse([{"choices": [{"delta": {"content": "完成"}, "finish_reason": "stop"}]}]))
    )
    app.register_mode(ModeSpec(name="assistant", system_prompt="测试"))
    app.add_transition_listener(collector)

    frames = [f async for f in app.run_turn(TurnInput(message="hello", mode="assistant"), run_id="run_tr")]
    assert any(isinstance(f.payload, DonePayload) for f in frames)

    tr_events = collector.get_events("run_tr")
    assert any(e.event == "phase_transition" for e in tr_events)
    assert any(e.fields.get("toPhase") == "done" for e in tr_events)
    assert collector.get_events("not_exists") == []
    serialized = summarize_trace_events(tr_events)
    assert serialized and all("event" in item and "timestampMs" in item for item in serialized)

    # 触发 max_runs=2 LRU 淘汰：在途 run（r1）优先受保护，已完成终态的 run_tr 先被淘汰
    collector.emit("r_new", "tick")
    assert collector.get_events("run_tr") == []
    assert collector.get_events("r1") != []

    # 显式标记 r1 完成后，再写入 r_new2 会优先淘汰已完成的 r1 并保留在途 r_new
    collector.mark_completed("r1")
    collector.emit("r_new2", "tick")
    assert collector.get_events("r1") == []
    assert collector.get_events("r_new") != []

    collector.clear("r_new")
    assert collector.get_events("r_new") == []
    collector.clear()
    assert collector.get_events("r_new2") == []


def test_kernel_boundary_guard_ast(tmp_path: pathlib.Path) -> None:
    from tidaltolabs.agent_eval import KernelBoundaryGuard

    kernel_dir = tmp_path / "loop_core"
    kernel_dir.mkdir()
    # __init__.py 默认豁免
    (kernel_dir / "__init__.py").write_text('BIZ = "create_biz_order"\n', encoding="utf-8")
    # docstring 允许说明工具名，但不允许业务分支出现字面量
    (kernel_dir / "engine.py").write_text(
        '"""文档说明: 这里允许提及 create_biz_order 示例。"""\n\n'
        "def run(name: str) -> bool:\n"
        '    """方法文档: query_org_users"""\n'
        '    ok = name == "create_biz_order"\n'
        '    allowed = name == "allowed_legacy_tool"\n'
        "    return ok or allowed\n",
        encoding="utf-8",
    )

    guard = KernelBoundaryGuard(
        ["create_biz_order", "query_org_users", "allowed_legacy_tool"],
        allowed_exceptions={("engine.py", "allowed_legacy_tool"): "历史兼容过渡"},
    )
    report = guard.scan_directory(kernel_dir)
    assert report.ok is False
    assert report.scanned_files == 1
    assert len(report.violations) == 1
    assert report.violations[0].literal == "create_biz_order"
    assert report.violations[0].module == "engine.py"
    assert report.violations[0].line == 5

    # 不存在目录容错
    missing_report = guard.scan_directory(tmp_path / "not_exists")
    assert missing_report.ok is True and missing_report.scanned_files == 0
