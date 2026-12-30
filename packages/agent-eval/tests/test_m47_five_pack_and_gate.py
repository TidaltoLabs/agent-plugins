"""M47 单测与对抗测试：五件套增强、三集防过拟合门禁与零凭据演练。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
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
    HasThreeSetSummaries,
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

    # R08 P1-11 回归：scores 仅含 None / NaN / Inf / bool 时严禁计入 judge_denominator 与 judged_runs
    for bad_scores in (
        {"relevance": None},
        {"relevance": float("nan")},
        {"relevance": float("inf")},
        {"relevance": True},
        {"relevance": None, "clarity": False},
    ):
        bad_judge = {
            "model": "jm",
            "prompt_version": "v2",
            "prompt_sha": "js",
            "self_judged": False,
            "graded": True,
            "scores": bad_scores,
        }
        b_res = build_eval_baseline([_make_run("c_bad", bad_judge)], suite="s")
        assert b_res["summary"]["judged_runs"] == 0
        assert b_res["summary"]["judge_denominator"] == 0
        assert b_res["summary"]["ungraded_count"] == 1
        assert "judge" not in b_res["summary"]
        assert b_res["cases"]["c_bad"]["judge_denominator"] == 0
        assert b_res["cases"]["c_bad"]["ungraded_count"] == 1

    # R08 P2-4 回归：judge.parse_judge_scores 对 Unicode 上标数字与阿拉伯-印度数字安全拒绝且不崩溃
    from tidaltolabs.agent_eval.judge import parse_judge_scores

    assert parse_judge_scores('{"relevance":"²","groundedness":4,"clarity":4}') is None
    assert parse_judge_scores('{"relevance":"٣","groundedness":4,"clarity":4}') is None
    assert parse_judge_scores('{"relevance":NaN,"groundedness":4,"clarity":4}') is None
    assert parse_judge_scores('{"relevance":Infinity,"groundedness":4,"clarity":4}') is None
    assert parse_judge_scores('{"relevance":"4","groundedness":5,"clarity":3}') == (
        {"relevance": 4, "groundedness": 5, "clarity": 3},
        "",
    )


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
                tool_calls=(ToolCall(id="t1", name="submit_blind_choice", arguments={"winner": "A", "reason": "优"}),),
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

    # 6) R08 P1-09 回归：ignore_fields 不得跳过容器子树或嵌套字符串值
    with pytest.raises(LeakageError) as container_exc:
        LeakageTripwire.assert_no_verdict_markers(
            {"pass_rate": {"expected_answer": "42", "ground_truth": "oracle_secret", "rubric": "hidden"}},
            ignore_fields=("pass_rate",),
        )
    container_markers = {f.marker for f in container_exc.value.findings}
    assert {"pass_rate", "expected_answer", "ground_truth", "rubric"}.issubset(container_markers)
    assert "oracle_secret" not in str(container_exc.value)

    with pytest.raises(LeakageError) as nested_val_exc:
        LeakageTripwire.assert_no_verdict_markers(
            {"trajectory": [{"tool_output": {"pass_rate": "expected_answer is SECRET_NESTED"}}]},
            ignore_fields=("pass_rate",),
        )
    assert "expected_answer" in {f.marker for f in nested_val_exc.value.findings}
    assert "SECRET_NESTED" not in str(nested_val_exc.value)

    # 7) R08 P1-09 回归：含点分路径 ignore_fields 豁免键名本身时也不跳过其容器子树
    with pytest.raises(LeakageError) as dotted_exc:
        LeakageTripwire.assert_no_verdict_markers(
            {"report": {"pass_rate": {"expected_answer": "HIDDEN_VAL"}}},
            ignore_fields=("report.pass_rate",),
        )
    assert "expected_answer" in {f.marker for f in dotted_exc.value.findings}
    assert "HIDDEN_VAL" not in str(dotted_exc.value)

    # 8) R08 P1-09 回归：无点分路径的容器值不豁免键名本身告警
    with pytest.raises(LeakageError) as scalar_only_exc:
        LeakageTripwire.assert_no_verdict_markers(
            {"pass_rate": {"value": 0.9}},
            ignore_fields=("pass_rate",),
        )
    assert "pass_rate" in {f.marker for f in scalar_only_exc.value.findings}

    # 9) R08 P1-09 回归：set/frozenset 容器值同样递归扫描
    with pytest.raises(LeakageError):
        LeakageTripwire.assert_no_verdict_markers(
            {"bag": frozenset({"contains expected_answer"})},
        )

    # 10) R08 P2-6 回归：camelCase / kebab-case / 下划线前后缀分词规范化
    for variant in (
        "expectedAnswer",
        "expected-answer",
        "my_ground_truth",
        "ground_truth_v2",
        "rubric_score",
        "goldenAnswer",
    ):
        with pytest.raises(LeakageError, match=r"marker="):
            LeakageTripwire.assert_no_verdict_markers({"k": variant})

    # 11) R08 P2-6 回归：普通不含词元边界的单词不误报；camelCase 键仅在精确匹配 ignore_fields 时放行
    LeakageTripwire.assert_no_verdict_markers({"note": "unrubricated summary"})
    camel_line = tmp_path / "camel_safe.txt"
    camel_line.write_text('{"passRate": 0.9}\n', encoding="utf-8")
    with pytest.raises(LeakageError):
        LeakageTripwire.assert_no_verdict_markers(camel_line, ignore_fields=("pass_rate",))
    LeakageTripwire.assert_no_verdict_markers(camel_line, ignore_fields=("passRate",))

    # 12) R08 P2-6 回归：非 UTF-8 文件不得静默跳过，需产生告警且继续扫描 ASCII 泄密词
    bad_utf8 = tmp_path / "latin.log"
    bad_utf8.write_bytes(b"\xff\xfeexpected_answer=SECRET_BYTES\n")
    with pytest.raises(LeakageError) as undec_exc:
        LeakageTripwire.assert_no_verdict_markers(bad_utf8)
    undec_markers = {f.marker for f in undec_exc.value.findings}
    assert "non_utf8_undecodable" in undec_markers
    assert "expected_answer" in undec_markers
    assert "SECRET_BYTES" not in str(undec_exc.value)


def test_canonical_trajectory_renderer_and_obs_trunc_guard() -> None:
    """验证 obs_trunc < 10_000 硬报错、TurnSnapshot/EvalTrace 投影语法与显式截断标记。"""
    for bad in (9_999, 1_000, 0, -5, True):
        with pytest.raises(ValueError):
            CanonicalTrajectoryRenderer(obs_trunc=bad)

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

    # R08 P2-6 回归：tool_calls/tool_results 为 str/bytes/bytearray 时不得逐字符拆解；obs_trunc 为只读 property
    md_str = renderer.render({"case_id": "t1", "tool_calls": "sql", "tool_results": b"res"})
    assert "[ACTION] s" not in md_str and "[ACTION] q" not in md_str and "[ACTION] l" not in md_str
    assert "[OBSERVATION]" not in md_str

    with pytest.raises(AttributeError):
        renderer.obs_trunc = 100  # type: ignore[misc]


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

    # R08 P1-10 回归：拒绝非有限容差/目标、非法样本下限、空基线与回归集缩水
    for bad_cfg_kwargs in (
        {"regression_tolerance": float("inf")},
        {"holdout_tolerance": float("inf")},
        {"regression_tolerance": float("nan")},
        {"diag_min_delta": float("inf")},
        {"diag_min_delta": True},
        {"regression_tolerance": True},
        {"holdout_tolerance": False},
        {"diag_target": float("nan")},
        {"diag_target": True},
        {"min_diag_samples": 0},
        {"min_diag_samples": True},
        {"min_regression_samples": 0},
        {"min_regression_samples": False},
        {"min_holdout_samples": True},
        {"allow_regression_subset": "yes"},
    ):
        with pytest.raises(ValueError):
            ThreeSetGateConfig(**bad_cfg_kwargs)

    # 回归集 100 -> 1 缩水默认阻断
    v_shrink = gate.evaluate(
        baseline_diag=EvalSetSummary("diag", 0.5, 10),
        candidate_diag=EvalSetSummary("diag", 0.8, 10),
        baseline_regression=EvalSetSummary("regression", 0.9, 100),
        candidate_regression=EvalSetSummary("regression", 1.0, 1),
        baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
        candidate_holdout=EvalSetSummary("holdout", 0.8, 12),
    )
    assert not v_shrink.passed and v_shrink.status == "reject_regression"
    assert v_shrink.checks["regression_coverage"] is False

    # 显式 allow_regression_subset=True 时允许子集对比
    subset_gate = ThreeSetGate(ThreeSetGateConfig(min_holdout_samples=10, allow_regression_subset=True))
    v_subset = subset_gate.evaluate(
        baseline_diag=EvalSetSummary("diag", 0.5, 10),
        candidate_diag=EvalSetSummary("diag", 0.8, 10),
        baseline_regression=EvalSetSummary("regression", 0.9, 100),
        candidate_regression=EvalSetSummary("regression", 1.0, 1),
        baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
        candidate_holdout=EvalSetSummary("holdout", 0.8, 12),
    )
    assert v_subset.passed and v_subset.checks["regression_coverage"] is True

    # 空基线 (None, 0) 自动阻断（diag 与 regression 均拦，同时触发 small_sample 与 ungraded）
    v_empty_reg = gate.evaluate(
        baseline_diag=EvalSetSummary("diag", 0.5, 10),
        candidate_diag=EvalSetSummary("diag", 0.8, 10),
        baseline_regression=EvalSetSummary("regression", None, 0),
        candidate_regression=EvalSetSummary("regression", 0.5, 2),
        baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
        candidate_holdout=EvalSetSummary("holdout", 0.8, 12),
    )
    assert not v_empty_reg.passed and v_empty_reg.status == "reject_multiple"
    assert v_empty_reg.checks["regression_sample_size"] is False
    assert v_empty_reg.checks["regression"] is False
    assert v_empty_reg.deltas["regression"] is None

    v_empty_diag = gate.evaluate(
        baseline_diag=EvalSetSummary("diag", None, 0),
        candidate_diag=EvalSetSummary("diag", 0.8, 10),
        baseline_regression=EvalSetSummary("regression", 0.9, 10),
        candidate_regression=EvalSetSummary("regression", 0.9, 10),
        baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
        candidate_holdout=EvalSetSummary("holdout", 0.8, 12),
    )
    assert not v_empty_diag.passed and v_empty_diag.status == "reject_multiple"
    assert v_empty_diag.checks["diag_sample_size"] is False
    assert v_empty_diag.checks["diag"] is False
    assert v_empty_diag.deltas["diag"] is None

    # 绕过 EvalSetSummary.__post_init__ 注入 NaN/Inf/bool 仍被 evaluate 拒绝
    tampered = EvalSetSummary("diag", 0.5, 10)
    object.__setattr__(tampered, "pass_rate", float("nan"))
    with pytest.raises(ValueError, match="有限"):
        gate.evaluate(
            baseline_diag=tampered,
            candidate_diag=EvalSetSummary("diag", 0.8, 10),
            baseline_regression=EvalSetSummary("regression", 0.9, 10),
            candidate_regression=EvalSetSummary("regression", 0.9, 10),
            baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
            candidate_holdout=EvalSetSummary("holdout", 0.8, 12),
        )


def test_three_set_gate_ungraded_none_pass_rate() -> None:
    """F2 回归：严守 pass_rate None != 0、Fail-Closed 阻断与 N/A 渲染。"""
    gate = ThreeSetGate(ThreeSetGateConfig(min_holdout_samples=10))

    # 1) 合法与非法 None 校验
    empty_ok = EvalSetSummary("diag", None, 0)
    assert empty_ok.pass_rate is None and empty_ok.sample_size == 0
    assert empty_ok.to_dict()["pass_rate"] is None

    empty_zero_passed = EvalSetSummary("diag", None, 0, passed_count=0)
    assert empty_zero_passed.pass_rate is None

    ungraded_ok = EvalSetSummary("holdout", None, 5, passed_count=None)
    assert ungraded_ok.pass_rate is None and ungraded_ok.sample_size == 5
    assert ungraded_ok.to_dict()["pass_rate"] is None

    with pytest.raises(ValueError, match="pass_rate"):
        EvalSetSummary("diag", None, 5, passed_count=2)

    # R13 P2-1 回归：sample_size==0 禁止非空 pass_rate；passed_count 拒绝 bool / 负数 / 越界
    with pytest.raises(ValueError, match="sample_size == 0"):
        EvalSetSummary("diag", 0.0, 0)
    with pytest.raises(ValueError, match="sample_size == 0"):
        EvalSetSummary("diag", 0.5, 0, None)
    for bad_passed in (True, False, -1, 6):
        with pytest.raises(ValueError, match="passed_count"):
            EvalSetSummary("diag", 0.5, 5, passed_count=bad_passed)

    # 绕过 __post_init__ 注入越界 passed_count 或空集非空 pass_rate 仍被 evaluate 拦截
    tampered_count = EvalSetSummary("diag", 0.5, 5, passed_count=2)
    object.__setattr__(tampered_count, "passed_count", 99)
    with pytest.raises(ValueError, match="passed_count"):
        gate.evaluate(
            baseline_diag=tampered_count,
            candidate_diag=EvalSetSummary("diag", 0.8, 5),
            baseline_regression=EvalSetSummary("regression", 0.9, 10),
            candidate_regression=EvalSetSummary("regression", 0.9, 10),
            baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
            candidate_holdout=EvalSetSummary("holdout", 0.8, 12),
        )

    tampered_empty = EvalSetSummary("diag", None, 0)
    object.__setattr__(tampered_empty, "pass_rate", 0.0)
    with pytest.raises(ValueError, match="sample_size == 0"):
        gate.evaluate(
            baseline_diag=tampered_empty,
            candidate_diag=EvalSetSummary("diag", 0.8, 5),
            baseline_regression=EvalSetSummary("regression", 0.9, 10),
            candidate_regression=EvalSetSummary("regression", 0.9, 10),
            baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
            candidate_holdout=EvalSetSummary("holdout", 0.8, 12),
        )

    # from_suite_report 与 from_baseline 空集返回 pass_rate=None, passed_count=None
    class _EmptyReport:
        total = 0
        passed = 0

    s_empty_rep = EvalSetSummary.from_suite_report("diag", _EmptyReport())
    assert s_empty_rep.sample_size == 0 and s_empty_rep.pass_rate is None and s_empty_rep.passed_count is None
    s_empty_base = EvalSetSummary.from_baseline("regression", {"summary": {"cases": 0, "passed": 0}})
    assert s_empty_base.sample_size == 0 and s_empty_base.pass_rate is None and s_empty_base.passed_count is None
    s_empty_missing = EvalSetSummary.from_baseline("holdout", {})
    assert (
        s_empty_missing.sample_size == 0
        and s_empty_missing.pass_rate is None
        and s_empty_missing.passed_count is None
    )

    # 绕过 __post_init__ 注入非法 None 仍被 evaluate 二次校验拦截
    tampered_none = EvalSetSummary("diag", 0.5, 5, passed_count=2)
    object.__setattr__(tampered_none, "pass_rate", None)
    with pytest.raises(ValueError, match="pass_rate"):
        gate.evaluate(
            baseline_diag=tampered_none,
            candidate_diag=EvalSetSummary("diag", 0.8, 5),
            baseline_regression=EvalSetSummary("regression", 0.9, 10),
            candidate_regression=EvalSetSummary("regression", 0.9, 10),
            baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
            candidate_holdout=EvalSetSummary("holdout", 0.8, 12),
        )

    # 2) 仅 ungraded（样本量充足、其余集健康）-> reject_ungraded, delta 为 None, overfit_suspected=False
    v_ungraded = gate.evaluate(
        baseline_diag=EvalSetSummary("diag", 0.5, 10),
        candidate_diag=EvalSetSummary("diag", 0.8, 10),
        baseline_regression=EvalSetSummary("regression", 0.9, 20),
        candidate_regression=EvalSetSummary("regression", 0.9, 20),
        baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
        candidate_holdout=EvalSetSummary("holdout", None, 12, passed_count=None),
    )
    assert not v_ungraded.passed
    assert v_ungraded.status == "reject_ungraded"
    assert v_ungraded.checks["holdout"] is False
    assert v_ungraded.checks["diag"] is True
    assert v_ungraded.checks["regression"] is True
    assert v_ungraded.deltas["diag"] == 0.3
    assert v_ungraded.deltas["regression"] == 0.0
    assert v_ungraded.deltas["holdout"] is None
    assert v_ungraded.overfit_suspected is False
    md = v_ungraded.to_markdown()
    assert "reject_ungraded" in md
    assert "holdout `N/A`" in md
    d = v_ungraded.to_dict()
    assert d["deltas"]["holdout"] is None and d["status"] == "reject_ungraded"

    # diag 为 None 时，即使 regression 退化也不误标 overfit_suspected，且并存失败 -> reject_multiple
    v_diag_none_reg_drop = gate.evaluate(
        baseline_diag=EvalSetSummary("diag", None, 10, passed_count=None),
        candidate_diag=EvalSetSummary("diag", 0.9, 10),
        baseline_regression=EvalSetSummary("regression", 0.9, 20),
        candidate_regression=EvalSetSummary("regression", 0.7, 20),
        baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
        candidate_holdout=EvalSetSummary("holdout", 0.8, 12),
    )
    assert not v_diag_none_reg_drop.passed
    assert v_diag_none_reg_drop.status == "reject_multiple"
    assert v_diag_none_reg_drop.deltas["diag"] is None
    assert v_diag_none_reg_drop.overfit_suspected is False
    assert "diag `N/A`" in v_diag_none_reg_drop.to_markdown()

    # 3) ungraded + small_sample 同时存在 -> reject_multiple
    v_empty_and_ungraded = gate.evaluate(
        baseline_diag=EvalSetSummary("diag", None, 0),
        candidate_diag=EvalSetSummary("diag", 0.8, 10),
        baseline_regression=EvalSetSummary("regression", 0.9, 10),
        candidate_regression=EvalSetSummary("regression", 0.9, 10),
        baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
        candidate_holdout=EvalSetSummary("holdout", 0.8, 12),
    )
    assert not v_empty_and_ungraded.passed
    assert v_empty_and_ungraded.status == "reject_multiple"
    assert v_empty_and_ungraded.checks["diag_sample_size"] is False
    assert v_empty_and_ungraded.checks["diag"] is False
    assert v_empty_and_ungraded.deltas["diag"] is None
    assert "diag `N/A`" in v_empty_and_ungraded.to_markdown()

    # 4) diag 提升且 regression 退化、holdout 为 None -> 仍能正确标记 overfit_suspected=True 且 reject_multiple
    v_overfit_with_none = gate.evaluate(
        baseline_diag=EvalSetSummary("diag", 0.5, 10),
        candidate_diag=EvalSetSummary("diag", 0.8, 10),
        baseline_regression=EvalSetSummary("regression", 0.9, 20),
        candidate_regression=EvalSetSummary("regression", 0.8, 20),
        baseline_holdout=EvalSetSummary("holdout", 0.8, 12),
        candidate_holdout=EvalSetSummary("holdout", None, 12, passed_count=None),
    )
    assert not v_overfit_with_none.passed
    assert v_overfit_with_none.status == "reject_multiple"
    assert v_overfit_with_none.overfit_suspected is True
    assert v_overfit_with_none.deltas["holdout"] is None

    # 5) 三集全部未评分 -> reject_ungraded 且三个 delta 均为 None，to_markdown/to_dict 正常
    v_all_none = gate.evaluate(
        baseline_diag=EvalSetSummary("diag", None, 10, passed_count=None),
        candidate_diag=EvalSetSummary("diag", None, 10, passed_count=None),
        baseline_regression=EvalSetSummary("regression", None, 10, passed_count=None),
        candidate_regression=EvalSetSummary("regression", None, 10, passed_count=None),
        baseline_holdout=EvalSetSummary("holdout", None, 12, passed_count=None),
        candidate_holdout=EvalSetSummary("holdout", None, 12, passed_count=None),
    )
    assert not v_all_none.passed and v_all_none.status == "reject_ungraded"
    assert v_all_none.deltas == {"diag": None, "regression": None, "holdout": None}
    assert v_all_none.overfit_suspected is False
    all_none_md = v_all_none.to_markdown()
    assert "diag `N/A`" in all_none_md
    assert "regression `N/A`" in all_none_md
    assert "holdout `N/A`" in all_none_md


def test_three_set_gate_evaluate_three_sets_protocol() -> None:
    """v1.5.0 回归：HasThreeSetSummaries 协议与 ThreeSetGate.evaluate_three_sets 便捷入口。"""

    @dataclass(frozen=True)
    class _FrozenBundle:
        diag: EvalSetSummary
        regression: EvalSetSummary
        holdout: EvalSetSummary

    @dataclass
    class _MutableBundle:
        diag: EvalSetSummary
        regression: EvalSetSummary
        holdout: EvalSetSummary

    gate = ThreeSetGate(ThreeSetGateConfig(min_holdout_samples=10))

    # 1) frozen dataclass 实例（同时验证 @runtime_checkable isinstance 检查）
    base_dc = _FrozenBundle(
        diag=EvalSetSummary("diag", 0.5, 10),
        regression=EvalSetSummary("regression", 0.9, 20),
        holdout=EvalSetSummary("holdout", 0.8, 12),
    )
    cand_dc = _MutableBundle(
        diag=EvalSetSummary("diag", 0.8, 10),
        regression=EvalSetSummary("regression", 0.9, 20),
        holdout=EvalSetSummary("holdout", 0.85, 12),
    )
    assert isinstance(base_dc, HasThreeSetSummaries)
    assert isinstance(cand_dc, HasThreeSetSummaries)
    v_dc = gate.evaluate_three_sets(base_dc, cand_dc)
    v_direct = gate.evaluate(
        baseline_diag=base_dc.diag,
        candidate_diag=cand_dc.diag,
        baseline_regression=base_dc.regression,
        candidate_regression=cand_dc.regression,
        baseline_holdout=base_dc.holdout,
        candidate_holdout=cand_dc.holdout,
    )
    assert v_dc == v_direct
    assert v_dc.passed and v_dc.status == "pass"

    # 2) SimpleNamespace 实例（鸭子类型）
    base_ns = SimpleNamespace(
        diag=EvalSetSummary("diag", 0.5, 10),
        regression=EvalSetSummary("regression", 0.9, 20),
        holdout=EvalSetSummary("holdout", 0.8, 12),
    )
    cand_ns = SimpleNamespace(
        diag=EvalSetSummary("diag", 0.8, 10),
        regression=EvalSetSummary("regression", 0.9, 20),
        holdout=EvalSetSummary("holdout", 0.8, 12),
    )
    assert isinstance(base_ns, HasThreeSetSummaries)
    assert isinstance(cand_ns, HasThreeSetSummaries)
    v_ns = gate.evaluate_three_sets(base_ns, cand_ns)
    assert v_ns.passed and v_ns.status == "pass"

    # 3) 含 pass_rate=None 的未评分对象 -> Fail-Closed 返回 reject_ungraded
    cand_ungraded = _FrozenBundle(
        diag=EvalSetSummary("diag", 0.8, 10),
        regression=EvalSetSummary("regression", 0.9, 20),
        holdout=EvalSetSummary("holdout", None, 12, passed_count=None),
    )
    v_ungraded = gate.evaluate_three_sets(base_dc, cand_ungraded)
    assert not v_ungraded.passed
    assert v_ungraded.status == "reject_ungraded"
    assert v_ungraded.deltas["holdout"] is None
    assert v_ungraded.overfit_suspected is False

    # 4) 不满足协议的输入（缺少属性、None、字典、空对象）-> 显式 TypeError
    missing_holdout = SimpleNamespace(
        diag=EvalSetSummary("diag", 0.5, 10),
        regression=EvalSetSummary("regression", 0.9, 20),
    )
    assert not isinstance(missing_holdout, HasThreeSetSummaries)
    assert not isinstance({}, HasThreeSetSummaries)
    assert not isinstance(object(), HasThreeSetSummaries)

    for bad in (missing_holdout, None, {"diag": base_dc.diag}, object()):
        with pytest.raises(TypeError, match="baseline 必须满足 HasThreeSetSummaries 协议"):
            gate.evaluate_three_sets(bad, cand_dc)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="candidate 必须满足 HasThreeSetSummaries 协议"):
            gate.evaluate_three_sets(base_dc, bad)  # type: ignore[arg-type]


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
