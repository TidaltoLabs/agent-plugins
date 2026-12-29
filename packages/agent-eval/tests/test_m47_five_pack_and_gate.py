"""M47 单测与对抗测试：五件套增强、三集防过拟合门禁与零凭据演练。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from tidaltolabs.agent_protocol import (
    ContentDeltaPayload,
    DonePayload,
    SnapshotStepRecord,
    SseEventFrame,
    TurnSnapshot,
)

from tidaltolabs.agent_eval import (
    DEFAULT_OBS_TRUNC,
    MIN_OBS_TRUNC,
    AsyncEvalCase,
    AsyncEvalResult,
    AsyncMultiTurnEvalRunner,
    BlindComparator,
    CanonicalTrajectoryRenderer,
    EvalCase,
    EvalCaseResult,
    EvalSetSummary,
    EvalTraceView,
    GoldenEvalRunner,
    JudgeResult,
    LeakageError,
    LeakageTripwire,
    LlmReplyJudge,
    RunMark,
    ThreeSetGate,
    ThreeSetGateConfig,
    build_eval_baseline,
    check_runmark_reusable,
    compute_case_inputs_sha256,
    compute_file_sha256,
    compute_sha256_text,
    deterministic_blind_shuffle,
    index_to_alpha_label,
    make_agent_llm_blind_judge_adapter,
    read_runmark,
    summarize_eval_metrics,
    write_runmark,
)
from tidaltolabs.agent_eval.demo import run_demo


def test_runmark_atomic_and_diagnostics(tmp_path: Path) -> None:
    """验证双指纹原子写入、复用判定、各维度漂移诊断与损坏容错。"""
    sample = tmp_path / "ckpt.bin"
    sample.write_bytes(b"checkpoint-bytes-v1")
    ckpt_sha = compute_file_sha256(sample)
    cases = [EvalCase(case_id="c1", prompt="你好")]
    inp_sha = compute_case_inputs_sha256(cases)
    mark_path = tmp_path / "eval.runmark.json"

    mark = RunMark(
        checkpoint_sha256=ckpt_sha,
        case_inputs_sha256=inp_sha,
        contract_version="1.3",
        suite="golden",
    )
    write_runmark(mark_path, mark)
    assert list(tmp_path.glob("*.tmp")) == []

    loaded = read_runmark(mark_path)
    assert loaded is not None
    assert loaded.is_reusable(
        checkpoint_sha256=ckpt_sha,
        case_inputs_sha256=inp_sha,
        contract_version="1.3",
    )
    assert loaded.why_not(
        checkpoint_sha256=ckpt_sha,
        case_inputs_sha256=inp_sha,
        contract_version="1.3",
    ) is None

    reason = loaded.why_not(
        checkpoint_sha256=compute_sha256_text("other"),
        case_inputs_sha256=compute_sha256_text("other-inp"),
        contract_version="2.0",
    )
    assert reason is not None
    assert "checkpoint_sha256" in reason
    assert "case_inputs_sha256" in reason
    assert "contract_version" in reason

    # 损坏 JSON 不应崩溃，返回可读原因
    mark_path.write_text("{corrupt", encoding="utf-8")
    assert read_runmark(mark_path) is None
    ok, diag = check_runmark_reusable(
        mark_path,
        checkpoint_sha256=ckpt_sha,
        case_inputs_sha256=inp_sha,
        contract_version="1.3",
    )
    assert not ok and diag is not None and "解析失败" in diag


@pytest.mark.asyncio
async def test_golden_runner_and_async_runner_runmark_resume(tmp_path: Path) -> None:
    """验证 GoldenEvalRunner 与 AsyncMultiTurnEvalRunner 双指纹续跑跳过与漂移重跑。"""
    calls = {"golden": 0, "async": 0}

    class _FakeKernel:
        def add_transition_listener(self, _listener: Any) -> None:
            return None

        def remove_transition_listener(self, _listener: Any) -> None:
            return None

    class _FakeApp:
        kernel = _FakeKernel()

        async def run_turn(self, *_args: Any, **_kwargs: Any) -> AsyncIterator[SseEventFrame]:
            calls["golden"] += 1
            yield SseEventFrame(seq=1, event="content_delta", payload=ContentDeltaPayload(seq=1, delta="ok"))
            yield SseEventFrame(seq=2, event="done", payload=DonePayload(seq=2, finish_reason="stop"))

    runner = GoldenEvalRunner(_FakeApp())  # type: ignore[arg-type]
    cases = [EvalCase(case_id="rm_1", prompt="查销量", expected_substrings=("ok",))]
    rm_path = tmp_path / "golden.runmark.json"
    ckpt = compute_sha256_text("ckpt-a")

    # 缺少 checkpoint_sha256 必须硬报错
    with pytest.raises(ValueError, match="checkpoint_sha256"):
        await runner.run(cases, runmark_path=rm_path)

    r1 = await runner.run(cases, runmark_path=rm_path, checkpoint_sha256=ckpt, contract_version="1.0")
    assert r1.passed == 1 and calls["golden"] == 1 and not runner.last_runmark_reused

    r2 = await runner.run(cases, runmark_path=rm_path, checkpoint_sha256=ckpt, contract_version="1.0")
    assert r2.passed == 1 and calls["golden"] == 1 and runner.last_runmark_reused

    # 更换 checkpoint 指纹触发重跑
    r3 = await runner.run(
        cases,
        runmark_path=rm_path,
        checkpoint_sha256=compute_sha256_text("ckpt-b"),
        contract_version="1.0",
    )
    assert r3.passed == 1 and calls["golden"] == 2 and not runner.last_runmark_reused

    class _FakeAsyncTransport:
        async def execute_case(self, case: AsyncEvalCase) -> AsyncEvalResult:
            calls["async"] += 1
            return AsyncEvalResult(
                case_id=case.case_id,
                passed=True,
                latency_ms=5,
                turns_executed=1,
                hitl_rounds=0,
                events=("done",),
                response_text="done",
            )

    a_runner = AsyncMultiTurnEvalRunner(_FakeAsyncTransport())
    a_cases = [AsyncEvalCase(case_id="a1", turns=("开始",))]
    a_rm = tmp_path / "async.runmark.json"
    ar1 = await a_runner.run(a_cases, runmark_path=a_rm, checkpoint_sha256=ckpt)
    assert ar1.passed == 1 and calls["async"] == 1 and not a_runner.last_runmark_reused
    ar2 = await a_runner.run(a_cases, runmark_path=a_rm, checkpoint_sha256=ckpt)
    assert ar2.passed == 1 and calls["async"] == 1 and a_runner.last_runmark_reused


@pytest.mark.asyncio
async def test_judge_none_not_zero_isolation_and_cache() -> None:
    """对抗测试：Judge 异常/超时/解析失败永不记 0、不入缓存、不入均值分母。"""
    # 构造器强制隔离
    forced = JudgeResult(
        model="m",
        prompt_version="v2",
        prompt_sha="abc",
        self_judged=False,
        scores={"relevance": 5},
        error="forced err",
    )
    assert forced.graded is False and forced.scores is None

    cache: dict[str, JudgeResult] = {}
    mode = {"val": "ok"}
    invocations = {"n": 0}

    async def _judge_call(_msgs: list[dict[str, str]]) -> str:
        invocations["n"] += 1
        if mode["val"] == "ok":
            return json.dumps({"relevance": 4, "groundedness": 5, "clarity": 4, "reason": "ok"})
        if mode["val"] == "boom":
            raise RuntimeError("boom")
        if mode["val"] == "timeout":
            await asyncio.sleep(0.5)
            return "{}"
        return "not json"

    judge = LlmReplyJudge(_judge_call, judge_model="j-model", cache=cache)

    ok1 = await judge.evaluate(question="q1", reply="good")
    ok2 = await judge.evaluate(question="q1", reply="good")  # 命中缓存
    assert ok1.graded and ok2.graded and invocations["n"] == 1 and len(cache) == 1

    mode["val"] = "boom"
    err_res = await judge.evaluate(question="q_boom", reply="r")
    assert not err_res.graded and err_res.scores is None and len(cache) == 1

    mode["val"] = "timeout"
    to_res = await judge.evaluate_with_timeout(timeout_seconds=0.05, question="q_to", reply="r")
    assert not to_res.graded and to_res.scores is None and len(cache) == 1

    mode["val"] = "bad"
    bad_res = await judge.evaluate(question="q_bad", reply="r")
    assert not bad_res.graded and bad_res.scores is None and len(cache) == 1

    # metrics 聚合：有效分母=1，ungraded=3，均值不被 0 拉低
    metrics = summarize_eval_metrics(
        [
            EvalCaseResult(
                case_id="c1",
                passed=True,
                latency_ms=10,
                finish_reason="stop",
                events=("done",),
                response_text="ok",
                telemetry={"judge": ok1.to_dict()},
            ),
            EvalCaseResult(
                case_id="c2",
                passed=True,
                latency_ms=10,
                finish_reason="stop",
                events=("done",),
                response_text="err",
                telemetry={"judge": err_res.to_dict()},
            ),
            EvalCaseResult(
                case_id="c3",
                passed=True,
                latency_ms=10,
                finish_reason="stop",
                events=("done",),
                response_text="to",
                telemetry={"judge": to_res.to_dict()},
            ),
            EvalCaseResult(
                case_id="c4",
                passed=True,
                latency_ms=10,
                finish_reason="stop",
                events=("done",),
                response_text="bad",
                telemetry={"judge": bad_res.to_dict()},
            ),
        ]
    )
    assert metrics.graded_count == 1
    assert metrics.ungraded_count == 3
    assert metrics.judge_denominator == 1
    assert metrics.judge_mean_scores == {"clarity": 4.0, "groundedness": 5.0, "relevance": 4.0}
    assert metrics.to_dict()["ungradedCount"] == 3
    assert "未评/隔离 **3**" in metrics.to_markdown()

    # compare.build_eval_baseline：同样隔离未评样本并输出 ungraded_count 与 judge_denominator
    def _make_run(cid: str, j_dict: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": cid,
            "model": "m1",
            "world": "w",
            "prompt_sha256": "p",
            "gateway_host": "g",
            "run_origin": "ci",
            "case_sha": cid,
            "passed": True,
            "hard_failures": [],
            "crashes": [],
            "seconds": 0.1,
            "usage": {"input_tokens": 10, "output_tokens": 5, "llm_calls": 1},
            "judge": j_dict,
        }

    base = build_eval_baseline([_make_run("c1", ok1.to_dict()), _make_run("c2", err_res.to_dict())], suite="s")
    assert base["summary"]["judged_runs"] == 1
    assert base["summary"]["judge_denominator"] == 1
    assert base["summary"]["ungraded_count"] == 1
    assert base["summary"]["judge"]["relevance"] == 4.0
    assert base["cases"]["c2"]["ungraded_count"] == 1
    assert base["cases"]["c2"]["judge_denominator"] == 0

    all_ungraded = build_eval_baseline([_make_run("c2", err_res.to_dict())], suite="s")
    assert all_ungraded["summary"]["judged_runs"] == 0
    assert all_ungraded["summary"]["ungraded_count"] == 1


@pytest.mark.asyncio
async def test_blind_comparator_shuffle_flip_and_fallback() -> None:
    """验证确定性匿名标签生成、反序翻转检出、中性失败回退及 agent-llm JudgmentSpec 适配。"""
    assert index_to_alpha_label(0) == "A"
    assert index_to_alpha_label(25) == "Z"
    assert index_to_alpha_label(26) == "AA"
    assert index_to_alpha_label(51) == "AZ"
    assert index_to_alpha_label(52) == "BA"
    with pytest.raises(ValueError):
        index_to_alpha_label(-1)

    m1 = deterministic_blind_shuffle(["alpha", "beta", "gamma"], case_id="k1", seed="s1")
    m2 = deterministic_blind_shuffle(["gamma", "alpha", "beta"], case_id="k1", seed="s1")
    assert m1 == m2
    assert list(m1.keys()) == ["A", "B", "C"]

    # 一致判别
    comp_ok = BlindComparator(
        lambda _p, anon: {"winner": next(k for k, v in anon.items() if "BETTER" in v), "reason": "完整"},
        seed="s1",
    )
    res_ok = await comp_ok.compare(case_id="c1", prompt="p", candidates={"old": "weak", "new": "BETTER"})
    assert res_ok.graded and res_ok.winner == "new" and not res_ok.flip_detected
    assert res_ok.overrides_deterministic is False

    # 位置偏置：永远选第一个匿名标签 -> 反序必翻转
    comp_bias = BlindComparator(lambda _p, anon: next(iter(anon.keys())), seed="s1")
    res_bias = await comp_bias.compare(case_id="c2", prompt="p", candidates={"old": "weak", "new": "BETTER"})
    assert res_bias.graded and res_bias.flip_detected and res_bias.winner is None

    # 异常回调 -> 中性失败回退不抛错
    def _boom(_p: str, _anon: Mapping[str, str]) -> str:
        raise RuntimeError("judge down")

    comp_err = BlindComparator(_boom)
    res_err = await comp_err.compare(case_id="c3", prompt="p", candidates={"old": "a", "new": "b"})
    assert not res_err.graded and res_err.winner is None and res_err.error is not None

    # 批量统计
    batch = await comp_bias.compare_batch(
        [("b1", "p", {"x": "1", "y": "2"}), ("b2", "p", {"x": "1", "y": "2"})]
    )
    assert batch.total == 2 and batch.flip_count == 2 and batch.flip_rate == 1.0

    # agent-llm JudgmentSpec 适配冒烟
    class _FakeClient:
        async def complete(self, _msgs: Any, **_kwargs: Any) -> Any:
            from tidaltolabs.agent_llm import ChatResponse, ToolCall

            return ChatResponse(
                content="",
                tool_calls=[ToolCall(id="t1", name="submit_blind_choice", arguments={"winner": "A", "reason": "优"})],
                finish_reason="tool_calls",
            )

    class _FakeRouter:
        def chat(self, _slot: str = "chat.main") -> _FakeClient:
            return _FakeClient()

    adapter_fn = make_agent_llm_blind_judge_adapter(_FakeRouter())
    comp_llm = BlindComparator(adapter_fn, reverse_check=False, seed="s1")
    res_llm = await comp_llm.compare(case_id="c4", prompt="比较", candidates={"old": "a", "new": "b"})
    assert res_llm.graded and res_llm.winner in {"old", "new"}


def test_leakage_tripwire_and_ignore_fields(tmp_path: Path) -> None:
    """对抗测试：路径拦截、标记词脱敏硬拦截、`ignore_fields` 精确放行不掩盖同层/同行泄露。"""
    # 1) 路径拦截
    (tmp_path / "hidden" / "gold").mkdir(parents=True)
    (tmp_path / "hidden" / "gold" / "answers.yaml").write_text("ok: true\n", encoding="utf-8")
    with pytest.raises(LeakageError) as path_exc:
        LeakageTripwire.assert_no_leak_paths(tmp_path, ("**/answers.yaml",))
    assert "answers.yaml" in str(path_exc.value)

    # 2) 敏感正文绝不回显
    secret = "SUPER_SECRET_EXPECTED_PAYLOAD_999"
    with pytest.raises(LeakageError) as marker_exc:
        LeakageTripwire.assert_no_verdict_markers({"expected_answer": secret, "ok": 1})
    assert secret not in str(marker_exc.value)
    assert "expected_answer" in str(marker_exc.value)

    # 3) ignore_fields 精确放行合法业务键，但不放行其他标记词
    safe_tree = {"report": {"metrics": {"pass_rate": 0.95}, "name": "质检报表"}}
    LeakageTripwire.assert_no_verdict_markers(safe_tree, ignore_fields=("report.metrics.pass_rate",))

    mixed_tree = {"report": {"metrics": {"pass_rate": 0.95}, "other": {"pass_rate": 0.1}}}
    with pytest.raises(LeakageError):
        LeakageTripwire.assert_no_verdict_markers(mixed_tree, ignore_fields=("report.metrics.pass_rate",))

    # 4) 纯文本同行：合法 pass_rate 键放行，但同行出现 expected_answer 仍被拦截
    txt_file = tmp_path / "trace.txt"
    txt_file.write_text('{"pass_rate": 0.9, "expected_answer": "SECRET_LINE"}\n', encoding="utf-8")
    with pytest.raises(LeakageError) as line_exc:
        LeakageTripwire.assert_no_verdict_markers(txt_file, ignore_fields=("pass_rate",))
    assert "SECRET_LINE" not in str(line_exc.value)
    assert "expected_answer" in str(line_exc.value)

    # 5) extra_markers 生效
    with pytest.raises(LeakageError):
        LeakageTripwire.assert_no_verdict_markers(
            {"note": "contains custom_verdict_tok"},
            extra_markers=("custom_verdict_tok",),
        )


def test_canonical_trajectory_renderer_and_obs_trunc_guard() -> None:
    """验证 obs_trunc < 10_000 硬报错、TurnSnapshot/EvalTrace 投影语法与显式截断标记。"""
    for bad in (9_999, 1_000, 0, -5, True):
        with pytest.raises(ValueError):
            CanonicalTrajectoryRenderer(obs_trunc=bad)  # type: ignore[arg-type]

    renderer = CanonicalTrajectoryRenderer(obs_trunc=DEFAULT_OBS_TRUNC)
    long_text = "A" * (MIN_OBS_TRUNC * 6 + 77)
    snap = TurnSnapshot(
        run_id="run_1",
        mode="report",
        status="completed",
        clean_content="最终报告",
        steps=[
            SnapshotStepRecord(
                step_id="s1",
                tool_name="sql_query",
                title="查询",
                status="error",
                args_summary={"sql": "SELECT 1"},
                summary=long_text,
                error_code="QUERY_TIMEOUT",
            )
        ],
    )
    md = renderer.render(snap)
    assert "[ACTION] sql_query" in md
    assert "[OBSERVATION]" in md
    assert f"…(+{len(long_text) - DEFAULT_OBS_TRUNC} chars — render truncation)" in md
    assert "[ERROR] QUERY_TIMEOUT" in md

    # 兼容 EvalTraceView
    tv = EvalTraceView(events=(), tool_sequence=("tool_a",), model_calls=1, node_errors=({"err": "boom"},))
    md_tv = renderer.render(tv)
    assert "[ACTION] tool_a" in md_tv and "[ERROR]" in md_tv


def test_three_set_gate_blocks_regression_and_overfit() -> None:
    """验证三集门禁：健康通过、目标达标、回归阻断、Holdout 过拟合阻断与小样本噪声阻断。"""
    gate = ThreeSetGate(ThreeSetGateConfig(min_holdout_samples=10))

    # 健康候选通过
    v_ok = gate.evaluate(
        baseline_diag=EvalSetSummary("diag", 0.5, 10),
        candidate_diag=EvalSetSummary("diag", 0.8, 10),
        baseline_regression=EvalSetSummary("regression", 0.9, 20),
        candidate_regression=EvalSetSummary("regression", 0.9, 20),
        baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
        candidate_holdout=EvalSetSummary("holdout", 0.85, 12),
    )
    assert v_ok.passed and v_ok.status == "pass" and not v_ok.overfit_suspected
    assert "PASS" in v_ok.to_markdown()

    # 回归退化阻断
    v_reg = gate.evaluate(
        baseline_diag=EvalSetSummary("diag", 0.5, 10),
        candidate_diag=EvalSetSummary("diag", 0.8, 10),
        baseline_regression=EvalSetSummary("regression", 0.9, 20),
        candidate_regression=EvalSetSummary("regression", 0.85, 20),
        baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
        candidate_holdout=EvalSetSummary("holdout", 0.8, 12),
    )
    assert not v_reg.passed and v_reg.status == "reject_regression" and v_reg.overfit_suspected

    # Holdout 过拟合阻断
    v_overfit = gate.evaluate(
        baseline_diag=EvalSetSummary("diag", 0.5, 10),
        candidate_diag=EvalSetSummary("diag", 0.95, 10),
        baseline_regression=EvalSetSummary("regression", 0.9, 20),
        candidate_regression=EvalSetSummary("regression", 0.9, 20),
        baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
        candidate_holdout=EvalSetSummary("holdout", 0.7, 12),
    )
    assert not v_overfit.passed and v_overfit.status == "reject_holdout" and v_overfit.overfit_suspected

    # 小样本噪声阻断
    v_small = gate.evaluate(
        baseline_diag=EvalSetSummary("diag", 0.5, 10),
        candidate_diag=EvalSetSummary("diag", 0.8, 10),
        baseline_regression=EvalSetSummary("regression", 0.9, 20),
        candidate_regression=EvalSetSummary("regression", 0.9, 20),
        baseline_holdout=EvalSetSummary("holdout", 0.8, 5),
        candidate_holdout=EvalSetSummary("holdout", 0.9, 5),
    )
    assert not v_small.passed and v_small.status == "reject_small_sample"

    # 目标模式（diag_target）
    target_gate = ThreeSetGate(ThreeSetGateConfig(diag_target=0.8, min_holdout_samples=5))
    v_tgt = target_gate.evaluate(
        baseline_diag=EvalSetSummary("diag", 0.8, 10),
        candidate_diag=EvalSetSummary("diag", 0.8, 10),
        baseline_regression=EvalSetSummary("regression", 0.9, 10),
        candidate_regression=EvalSetSummary("regression", 0.9, 10),
        baseline_holdout=EvalSetSummary("holdout", 0.8, 5),
        candidate_holdout=EvalSetSummary("holdout", 0.8, 5),
    )
    assert v_tgt.passed


@pytest.mark.asyncio
async def test_demo_end_to_end_and_isolation_sentinel() -> None:
    """验证零凭据 demo 可端到端运行且导入 tidaltolabs.agent_eval 零加载 runtime/evolve。"""
    out = await run_demo()
    assert out["runmark"]["reusable"] is True  # type: ignore[index]
    assert out["judge_isolation"]["ungraded_count"] == 2  # type: ignore[index]
    assert out["three_set_gate"]["overfit_suspected"] is True  # type: ignore[index]

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, tidaltolabs.agent_eval; "
                "assert not any(m.startswith(('tidaltolabs.agent_runtime', 'tidaltolabs.agent_evolve')) "
                "for m in sys.modules)"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
