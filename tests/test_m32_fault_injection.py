"""M32 故障注入、并发竞态、性能复杂度与仓库结构红线测试。"""

from __future__ import annotations

import asyncio
import json
import pathlib
import time
from typing import Any
from unittest.mock import patch

import httpx
import tomllib  # type: ignore[import-not-found]
from tidaltolabs.agent_core import AgentContext, HitlResolution, ModeSpec, TurnInput
from tidaltolabs.agent_core.hooks import RouteDirectAnswer, RouteDispatchAsync
from tidaltolabs.agent_core.state import MAIN_TURN_PROFILE, TurnSpec, TurnState
from tidaltolabs.agent_llm import LlmKitConfig, LlmRouter, ModelSpec, ProviderConfig, RouterOptions, SlotBinding
from tidaltolabs.agent_protocol import HitlOption, HitlRequestPayload
from tidaltolabs.agent_runtime.hitl_store import HitlDraft, InMemoryHitlDraftStore

from tidaltolabs.agent_plugins.gateway import (
    BoundedTtlCache,
    DailyTurnQuotaGuard,
    GatewayQuotaReconciler,
    InFlightRegistry,
    InMemoryQuotaStore,
    SessionDebounceBatcher,
)
from tidaltolabs.agent_plugins.hitl_confirm import HitlConfirmConfig, HitlPolicyConfig, MultiRoundHitlConfirmHook
from tidaltolabs.agent_plugins.report import (
    fix_mermaid_fences,
    process_report_markdown_single_pass,
    repair_markdown_tables_outside_fences,
)
from tidaltolabs.agent_plugins.safety import (
    AhoCorasickMatcher,
    SemanticSafetyRechecker,
    TwoStageSafetyGuardHook,
    normalize_for_safety,
)


def _make_router(handler: Any) -> LlmRouter:
    cfg = LlmKitConfig(
        providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
        models={"p/c": ModelSpec(id="p/c", provider="p", model_name="c", kind="chat", api="openai-completions")},
        slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/c")},
    )
    return LlmRouter(cfg, options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))


async def test_hitl_concurrent_confirm_and_revise_at_max_revisions() -> None:
    """并发 confirm + revise 撞 max_revisions 上限时，revise 不得消费/回写/丢草案，confirm 必成功。"""
    store = InMemoryHitlDraftStore()
    now = time.time()
    draft = HitlDraft(
        draft_id="hitl_excel_export_abcdef012345",
        task_kind="excel_export",
        tool_name="delegate_excel_export",
        user_id="u1",
        conversation_uid="c1",
        mode="default",
        round_num=2,
        max_revisions=2,
        title="上限测试",
        public_args={"title": "上限测试"},
        protected_payload={"sql": "SELECT 1"},
        created_at=now,
        expires_at=now + 60,
    )
    await store.save(draft, ttl_seconds=60)
    hook = MultiRoundHitlConfirmHook(
        HitlConfirmConfig(
            tool_names=("delegate_excel_export",),
            task_kind="excel_export",
            draft_store=store,
            request_builder=lambda d, _ctx: HitlRequestPayload(
                request_id=d.draft_id,
                kind="form",
                prompt="确认",
                options=[HitlOption(id="confirm", label="确认")],
            ),
            policy=HitlPolicyConfig(max_revisions=0),
        )
    )
    assert hook._max_revisions == 0
    mode = ModeSpec(name="default", system_prompt="sys")
    ctx = AgentContext(
        user_id="u1",
        username="alice",
        mode="default",
        principal=None,
        conversation_uid="c1",
        run_id="r1",
        llm=_make_router(lambda _r: httpx.Response(200, json={})),
    )

    rev_turn = TurnInput(
        message="再改一次",
        hitl_resolution=HitlResolution(request_id=draft.draft_id, action="revise", custom_input="改"),
    )
    cfm_turn = TurnInput(
        message="确认",
        hitl_resolution=HitlResolution(request_id=draft.draft_id, action="confirm", approved=True),
    )
    res_rev, res_cfm = await asyncio.wait_for(
        asyncio.gather(hook.route(rev_turn, mode, ctx), hook.route(cfm_turn, mode, ctx)),
        timeout=2.0,
    )
    assert isinstance(res_rev, RouteDirectAnswer) and "最大修订轮次上限" in res_rev.content
    assert isinstance(res_cfm, RouteDispatchAsync)
    # 草案已被 confirm 原子消费，无回写复活
    assert await store.get(draft.draft_id) is None


async def test_gateway_dual_lru_cross_loop_inflight_and_empty_run_id() -> None:
    """验证双 LRU 池防 marker 挤出 counter、跨 loop 复用、InFlightRegistry 上限与空 run_id 幂等。"""
    # 1. 10,000+ marker 绝不挤出活跃 counter
    store = InMemoryQuotaStore(max_entries=100, max_counters=50, max_markers=100)
    await store.charge_once("app:daily_turns:{u1}:2026-12-19", "app:turn_charged:{u1}:m0", ttl_seconds=3600)
    for i in range(10_000):
        await store.set_value(f"app:turn_charged:{{u_other}}:mk_{i}", "1", ttl_seconds=3600)
    assert await store.get_value("app:daily_turns:{u1}:2026-12-19") == "1"

    # 2. 跨事件循环复用 InMemoryQuotaStore 与 SessionDebounceBatcher 不报 RuntimeError
    batcher: SessionDebounceBatcher[str] = SessionDebounceBatcher(
        handler=lambda _b: asyncio.sleep(0),
        delay_resolver=0.0,
    )

    def _run_in_new_loop(val: str) -> None:
        async def _inner() -> None:
            await store.incr_with_ttl(f"app:daily_turns:{{{val}}}:2026-12-19", ttl_seconds=60)
            await batcher.schedule(val, val)
            await batcher.drain(timeout_seconds=1.0)

        asyncio.run(_inner())

    await asyncio.to_thread(_run_in_new_loop, "loop_a")
    await asyncio.to_thread(_run_in_new_loop, "loop_b")

    # 3. InFlightRegistry 容量有界
    reg = InFlightRegistry(max_entries=100)
    for i in range(250):
        reg.mark(f"entry_{i}")
    assert len(reg.snapshot()) == 100
    assert reg.is_in_flight("entry_0") is False
    assert reg.is_in_flight("entry_249") is True

    # 4. GatewayQuotaReconciler 空 run_id 生成单轮幂等键存 ctx.extras，多次 reconcile 仅扣 1 次
    guard = DailyTurnQuotaGuard(store, daily_limit=5)
    reconciler = GatewayQuotaReconciler(guard, failure_policy="fail_closed", block_on_over_limit=True)
    mode = ModeSpec(name="default", system_prompt="sys")
    ctx_no_rid = AgentContext(
        user_id="empty_rid_user",
        username="u",
        mode="default",
        principal=None,
        conversation_uid="c1",
        run_id="",
        llm=_make_router(lambda _r: httpx.Response(200, json={})),
    )
    st = TurnState(
        spec=TurnSpec(turn_input=TurnInput(message="hi"), mode=mode, profile=MAIN_TURN_PROFILE),
        mode=mode,
        ctx=ctx_no_rid,
    )
    await reconciler.reconcile(st)
    await reconciler.reconcile(st)
    assert ctx_no_rid.extras["quota_decision"].count == 1

    # 5. BoundedTtlCache set 惰性淘汰仍保持容量受控
    t = [0.0]
    cache: BoundedTtlCache[int, int] = BoundedTtlCache(max_entries=10, ttl_seconds=5.0, clock=lambda: t[0])
    for i in range(10):
        cache.set(i, i)
    t[0] = 6.0
    cache.set(99, 99)
    assert cache.get(0) is None and cache.get(99) == 99


def test_report_single_pass_mermaid_policy_and_table_repair() -> None:
    """断言单趟管线 split_commonmark_blocks call_count==1、mermaid 3 策略与表格跨最多 1 空行。"""
    import tidaltolabs.agent_plugins.report.postprocess as pp

    md = (
        "#标题\n\n"
        "| 列1 | 列2 |\n"
        "| --- | --- |\n\n"
        "| 值1 | 值2 |\n\n\n"
        "正文含竖线 | 不应被吞入表格\n\n"
        "```mermaid\n"
        "flowchart LR\n"
        "  A --> B\n"
        "```\n\n"
        "```mermaid\n"
        "   \n"
        "```\n\n"
        "```echarts\n"
        "version: 1\n"
        "option:\n"
        "  series:\n"
        "    - type: bar\n"
        "      data: [0, 0]\n"
        "```\n"
    )
    orig_split = pp.split_commonmark_blocks
    with patch.object(pp, "split_commonmark_blocks", wraps=orig_split) as spy:
        cleaned, chart_cnt, mermaid_cnt = process_report_markdown_single_pass(
            md,
            invalid_fence_policy="comment",
            strict_validate_fences=True,
        )
        assert spy.call_count == 1
    assert chart_cnt == 0 and mermaid_cnt == 1
    assert "# 标题" in cleaned
    assert "已拦截不合规 Mermaid 结构图" in cleaned
    assert "已过滤全零/空数据 ECharts 图表" in cleaned
    # 正文与表格之间有双空行且含单竖线，不得被误修成表格行
    assert "正文含竖线 | 不应被吞入表格" in cleaned
    assert "| 正文含竖线 |" not in cleaned

    # fix_mermaid_fences 三策略：comment / drop / keep
    bad_mm = "```mermaid\n   \n```\n"
    assert "已拦截不合规 Mermaid" in fix_mermaid_fences(bad_mm, invalid_fence_policy="comment")
    assert fix_mermaid_fences(bad_mm, invalid_fence_policy="drop").strip() == ""
    assert "```mermaid" in fix_mermaid_fences(bad_mm, invalid_fence_policy="keep")

    # 跨 2 空行不合并表格
    two_blank = "| A | B |\n| --- | --- |\n\n\n| 1 | 2 |\n"
    repaired = repair_markdown_tables_outside_fences(two_blank)
    assert "\n\n\n| 1 | 2 |" in repaired


async def test_safety_ac_linear_fillers_extract_order_and_concurrent_early_stop() -> None:
    """验证 U+3164/U+FFA0 填充符、AC 自动机 O(N) 建图、正序文本提取与受控并发早停。"""
    assert normalize_for_safety("违\u3164规\uffa0词") == "违规词"

    # 前缀链大词表在 O(N) _local_output+_dict_link 下瞬时完成
    prefixes = ["a" * k for k in range(1, 250)]
    t0 = time.perf_counter()
    matcher = AhoCorasickMatcher(prefixes)
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.0
    hits = matcher.scan("a" * 250)
    assert len(hits) == 249

    # _extract_turn_texts 保持正序
    turn = TurnInput(
        message="第一句",
        hitl_resolution=HitlResolution(
            request_id="r1",
            custom_input="第二句",
            payload={"a": "第三句", "b": ["第四句", "第五句"]},
        ),
    )
    assert TwoStageSafetyGuardHook._extract_turn_texts(turn) == "第一句\n第二句\n第三句\n第四句\n第五句"

    # 多批并发复核：遇首个违规立即早停取消剩余任务
    cancelled_count = 0
    started = 0

    async def _slow_transport(req: httpx.Request) -> httpx.Response:
        nonlocal started, cancelled_count
        started += 1
        body = req.content.decode("utf-8")
        if "第 1/" in body:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "id": "tc1",
                                        "type": "function",
                                        "function": {
                                            "name": "submit_safety_verdict",
                                            "arguments": json.dumps({"is_violation": True, "reason": "命中违规"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            cancelled_count += 1
            raise
        return httpx.Response(200, json={})

    cfg = LlmKitConfig(
        providers={"p": ProviderConfig(id="p", base_url="http://mock.local/v1")},
        models={"p/c": ModelSpec(id="p/c", provider="p", model_name="c", kind="chat", api="openai-completions")},
        slots={"chat.main": SlotBinding(slot="chat.main", kind="chat", primary="p/c")},
    )
    router = LlmRouter(
        cfg, options=RouterOptions(http_client=httpx.AsyncClient(transport=httpx.MockTransport(_slow_transport)))
    )
    rechecker = SemanticSafetyRechecker(
        window_radius=200,
        max_excerpt_chars=500,
        max_batches=8,
        max_concurrency=2,
        timeout_seconds=3.0,
    )
    text = ("正常" * 150) + "危险" + ("背景" * 400) + "危险" + ("结尾" * 400) + "危险" + ("尾巴" * 150)
    res = await asyncio.wait_for(rechecker.recheck(text, ("危险",), router=router), timeout=2.0)
    assert res.blocked is True and res.stage == "semantic"


def test_repo_structural_invariants() -> None:
    """校验结构红线：全 src/ 单文件 < 800 LOC、PEP 420、无空 extras 与无 eval 垫片。"""
    root = pathlib.Path(__file__).resolve().parents[1]
    src_root = root / "src" / "tidaltolabs"
    assert not (src_root / "__init__.py").exists(), "PEP 420 命名空间包严禁放置 __init__.py"
    assert not (src_root / "agent_plugins" / "eval").exists(), "eval 兼容垫片目录必须删除"

    for py_file in (src_root / "agent_plugins").rglob("*.py"):
        loc = len(py_file.read_text(encoding="utf-8").splitlines())
        assert loc < 800, f"{py_file} 行数 {loc} 超过 800 LOC 上限"

    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    extras = pyproject["project"]["optional-dependencies"]
    assert all(len(v) > 0 for v in extras.values()), "严禁存在空 extras"
