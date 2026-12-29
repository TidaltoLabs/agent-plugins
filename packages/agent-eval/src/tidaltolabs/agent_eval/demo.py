"""零模型凭据本地确定性演练入口：`python -m tidaltolabs.agent_eval.demo`。"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from tidaltolabs.agent_eval.blind_comparator import BlindComparator
from tidaltolabs.agent_eval.judge import JudgeResult, LlmReplyJudge
from tidaltolabs.agent_eval.leakage import LeakageError, LeakageTripwire
from tidaltolabs.agent_eval.metrics import summarize_eval_metrics
from tidaltolabs.agent_eval.models import EvalCase, EvalCaseResult
from tidaltolabs.agent_eval.runmark import (
    RunMark,
    check_runmark_reusable,
    compute_case_inputs_sha256,
    compute_sha256_text,
    write_runmark,
)
from tidaltolabs.agent_eval.three_set_gate import (
    EvalSetSummary,
    ThreeSetGate,
    ThreeSetGateConfig,
)
from tidaltolabs.agent_eval.trajectory_render import (
    DEFAULT_OBS_TRUNC,
    CanonicalTrajectoryRenderer,
)


async def run_demo() -> dict[str, object]:
    """端到端跑通双指纹续跑、崩溃隔离、匿名盲选、防泄密绊线、轨迹投影与三集防过拟合门禁。"""
    summary: dict[str, object] = {}

    with tempfile.TemporaryDirectory(prefix="agent_eval_demo_") as tmp:
        root = Path(tmp)

        # 1. 双指纹原子完成标记 RunMark
        cases = [EvalCase(case_id="c1", prompt="统计华东上月营收")]
        ckpt_sha = compute_sha256_text("checkpoint-v1")
        inputs_sha = compute_case_inputs_sha256(cases)
        mark_path = root / "eval.runmark.json"
        write_runmark(
            mark_path,
            RunMark(
                checkpoint_sha256=ckpt_sha,
                case_inputs_sha256=inputs_sha,
                contract_version="1.0",
                suite="demo",
            ),
        )
        ok_reuse, reason_reuse = check_runmark_reusable(
            mark_path,
            checkpoint_sha256=ckpt_sha,
            case_inputs_sha256=inputs_sha,
            contract_version="1.0",
        )
        ok_stale, reason_stale = check_runmark_reusable(
            mark_path,
            checkpoint_sha256=compute_sha256_text("checkpoint-v2"),
            case_inputs_sha256=inputs_sha,
            contract_version="1.0",
        )
        assert ok_reuse and reason_reuse is None
        assert not ok_stale and reason_stale is not None
        summary["runmark"] = {"reusable": ok_reuse, "stale_reason": reason_stale}

        # 2. Judge None != 0 崩溃隔离（失败不入缓存、不入均值分母）
        cache: dict[str, JudgeResult] = {}
        calls = {"n": 0}

        async def _stub_judge(_msgs: list[dict[str, str]]) -> str:
            calls["n"] += 1
            if calls["n"] == 1:
                return json.dumps({"relevance": 5, "groundedness": 4, "clarity": 5, "reason": "准确"})
            if calls["n"] == 2:
                raise RuntimeError("模拟评审超时异常")
            return "not-json"

        judge = LlmReplyJudge(_stub_judge, judge_model="demo-stub", cache=cache)
        j_ok = await judge.evaluate(question="q1", reply="ok reply")
        j_err = await judge.evaluate(question="q2", reply="err reply")
        j_bad = await judge.evaluate(question="q3", reply="bad reply")
        assert j_ok.graded and j_ok.scores is not None
        assert not j_err.graded and j_err.scores is None
        assert not j_bad.graded and j_bad.scores is None
        assert len(cache) == 1  # 仅有效结果入缓存

        metrics = summarize_eval_metrics(
            [
                EvalCaseResult(
                    case_id="c1",
                    passed=True,
                    latency_ms=10,
                    finish_reason="stop",
                    events=("done",),
                    response_text="ok",
                    telemetry={"judge": j_ok.to_dict()},
                ),
                EvalCaseResult(
                    case_id="c2",
                    passed=True,
                    latency_ms=12,
                    finish_reason="stop",
                    events=("done",),
                    response_text="err",
                    telemetry={"judge": j_err.to_dict()},
                ),
                EvalCaseResult(
                    case_id="c3",
                    passed=True,
                    latency_ms=15,
                    finish_reason="stop",
                    events=("done",),
                    response_text="bad",
                    telemetry={"judge": j_bad.to_dict()},
                ),
            ]
        )
        assert metrics.judge_denominator == 1 and metrics.ungraded_count == 2
        summary["judge_isolation"] = {
            "graded_count": metrics.graded_count,
            "ungraded_count": metrics.ungraded_count,
            "judge_denominator": metrics.judge_denominator,
            "judge_mean_scores": metrics.judge_mean_scores,
            "cache_entries": len(cache),
        }

        # 3. BlindComparator 确定性洗牌与反序翻转检出
        consistent = BlindComparator(
            lambda _p, anon: next(k for k, v in anon.items() if "详细证据" in v),
            seed="demo-seed",
        )
        biased = BlindComparator(lambda _p, anon: next(iter(anon.keys())), seed="demo-seed")
        r_cons = await consistent.compare(
            case_id="b1",
            prompt="选择更优回答",
            candidates={"baseline": "简略回答", "candidate": "带详细证据的回答"},
        )
        r_bias = await biased.compare(
            case_id="b2",
            prompt="选择更优回答",
            candidates={"baseline": "简略回答", "candidate": "带详细证据的回答"},
        )
        assert r_cons.winner == "candidate" and not r_cons.flip_detected
        assert r_bias.flip_detected and r_bias.winner is None
        summary["blind_comparator"] = {
            "consistent_winner": r_cons.winner,
            "biased_flip_detected": r_bias.flip_detected,
        }

        # 4. LeakageTripwire 防泄密绊线与精确 ignore_fields 放行
        clean_dir = root / "clean"
        clean_dir.mkdir()
        (clean_dir / "report.json").write_text(
            json.dumps({"metrics": {"pass_rate": 0.92}, "title": "质检报告"}),
            encoding="utf-8",
        )
        LeakageTripwire.assert_no_verdict_markers(clean_dir, ignore_fields=("pass_rate",))

        leak_blocked = False
        secret_body = "TOP_SECRET_GOLDEN_42"
        try:
            LeakageTripwire.assert_no_verdict_markers(
                {"pass_rate": 0.9, "expected_answer": secret_body},
                ignore_fields=("pass_rate",),
            )
        except LeakageError as exc:
            leak_blocked = secret_body not in str(exc)
        assert leak_blocked
        summary["leakage_tripwire"] = {"ignore_fields_allowed": True, "leak_blocked_redacted": leak_blocked}

        # 5. CanonicalTrajectoryRenderer（含超长观测显式截断与 obs_trunc 下限断言）
        try:
            CanonicalTrajectoryRenderer(obs_trunc=5_000)
            raise AssertionError("obs_trunc < 10_000 必须抛 ValueError")
        except ValueError:
            pass
        renderer = CanonicalTrajectoryRenderer(obs_trunc=DEFAULT_OBS_TRUNC)
        long_obs = "X" * (DEFAULT_OBS_TRUNC + 123)
        rendered = renderer.render(
            EvalCaseResult(
                case_id="traj1",
                passed=True,
                latency_ms=50,
                finish_reason="stop",
                events=("done",),
                response_text="完成",
                tool_calls=(("query_sales", {"month": "2026-11"}),),
                tool_results=(("query_sales", long_obs),),
                node_errors=({"node": "demo_warn", "err": "none"},),
            )
        )
        assert "[ACTION]" in rendered and "[OBSERVATION]" in rendered and "[ERROR]" in rendered
        assert "render truncation" in rendered
        summary["trajectory_render"] = {"obs_trunc": renderer.obs_trunc, "has_truncation_marker": True}

        # 6. ThreeSetGate 防回归 / 防过拟合门禁
        gate = ThreeSetGate(ThreeSetGateConfig(min_holdout_samples=10))
        v_pass = gate.evaluate(
            baseline_diag=EvalSetSummary("diag", 0.60, 10),
            candidate_diag=EvalSetSummary("diag", 0.80, 10),
            baseline_regression=EvalSetSummary("regression", 0.90, 20),
            candidate_regression=EvalSetSummary("regression", 0.90, 20),
            baseline_holdout=EvalSetSummary("holdout", 0.80, 15),
            candidate_holdout=EvalSetSummary("holdout", 0.80, 15),
        )
        v_overfit = gate.evaluate(
            baseline_diag=EvalSetSummary("diag", 0.60, 10),
            candidate_diag=EvalSetSummary("diag", 0.90, 10),
            baseline_regression=EvalSetSummary("regression", 0.90, 20),
            candidate_regression=EvalSetSummary("regression", 0.90, 20),
            baseline_holdout=EvalSetSummary("holdout", 0.80, 15),
            candidate_holdout=EvalSetSummary("holdout", 0.60, 15),
        )
        assert v_pass.passed and not v_overfit.passed and v_overfit.overfit_suspected
        summary["three_set_gate"] = {
            "healthy_status": v_pass.status,
            "overfit_status": v_overfit.status,
            "overfit_suspected": v_overfit.overfit_suspected,
        }

    return summary


def main() -> int:
    """命令行入口：打印 JSON 演练摘要并返回退出码 0。"""
    result = asyncio.run(run_demo())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
