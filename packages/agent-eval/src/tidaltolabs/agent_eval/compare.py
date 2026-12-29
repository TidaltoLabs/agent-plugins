"""评测成绩基线脱敏构建与配对统计显著性对比工具（零原文保留、缓存疑点识别、前提一致性告警）。"""

from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

BASELINE_SCHEMA_VERSION = 1
DEFAULT_CACHE_SUSPECT_SECONDS = 1.0
_EPS = 1e-9


def _mean(values: Sequence[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def _reply_fingerprint(run: Mapping[str, Any]) -> str | None:
    """提取回复原文或脱敏 `reply_sha256` 指纹用于重复极速响应的缓存疑点检测。"""
    raw_reply = run.get("reply")
    if isinstance(raw_reply, str) and raw_reply:
        return hashlib.sha256(raw_reply.encode("utf-8")).hexdigest()
    raw_sha = run.get("reply_sha256")
    if isinstance(raw_sha, str) and raw_sha:
        return raw_sha
    return None


def _detect_cache_suspects(runs: Sequence[Mapping[str, Any]], *, suspect_seconds: float) -> int:
    fingerprints = [_reply_fingerprint(r) for r in runs]
    suspects = 0
    for idx, run in enumerate(runs):
        usage = run.get("usage") or {}
        if (usage.get("llm_calls") or 0) <= 0:
            continue
        if float(run.get("seconds", 99.0)) >= suspect_seconds:
            continue
        fp = fingerprints[idx]
        if not fp:
            continue
        if sum(1 for j, other in enumerate(fingerprints) if j != idx and other == fp) >= 1:
            suspects += 1
    return suspects


def _is_graded_judge(judge_obj: Any) -> bool:
    """判定评审记录是否有效已评（严守 `None != 0`：需至少存在 1 个有限实数维度才算已评）。"""
    if not isinstance(judge_obj, Mapping):
        return False
    if judge_obj.get("graded") is False or judge_obj.get("error") is not None:
        return False
    scores = judge_obj.get("scores")
    if not isinstance(scores, Mapping) or len(scores) == 0:
        return False
    return any(_valid_numeric_scores(scores, dim) is not None for dim in scores)


def _valid_numeric_scores(scores: Mapping[str, Any], dim: str) -> float | None:
    """提取指定维度的有效有限数值分（严格排除 bool 与 None）。"""
    raw = scores.get(dim)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    return val if math.isfinite(val) else None


def _coerce_case_sha(run: Mapping[str, Any]) -> str | None:
    raw = run.get("case_sha")
    return str(raw) if raw is not None else None


def build_eval_baseline(
    runs: Sequence[Mapping[str, Any]],
    *,
    suite: str,
    note: str = "",
    harness_sha: str | None = None,
    cache_suspect_seconds: float = DEFAULT_CACHE_SUSPECT_SECONDS,
) -> dict[str, Any]:
    """将单次/多次运行评测结果聚合成脱敏成绩基线，绝不保留任何回复原文、失败文本或工具入参。"""
    ran = [r for r in runs if not r.get("skipped")]
    skipped = sorted({str(r["id"]) for r in runs if r.get("skipped")})
    if not ran:
        raise ValueError("runs 里没有任何实际执行过的用例，无法生成基线")

    models = sorted({str(r["model"]) for r in ran if r.get("model")})
    if len(models) != 1 or any(not r.get("model") for r in ran):
        raise ValueError(f"一份基线只能对应单一模型，实际：{models}")

    worlds = sorted({str(r.get("world", "fixture")) for r in ran})
    if len(worlds) != 1:
        raise ValueError(f"一份基线只能对应单一评测世界，实际：{worlds}")

    for key, label in (("prompt_sha256", "系统提示词"), ("gateway_host", "网关"), ("run_origin", "运行来源")):
        vals = sorted({str(r.get(key)) for r in ran})
        if len(vals) != 1:
            raise ValueError(f"一份基线内混有多个{label}（{vals}），结论不可比")

    orchestrators = sorted({str(r.get("orchestrator") or "agent_core") for r in ran})
    if len(orchestrators) != 1:
        raise ValueError(f"一份基线内混有多个编排内核（{orchestrators}），请分开构建基线")

    judge_ids = sorted(
        {
            (r["judge"].get("model"), r["judge"].get("prompt_sha"))
            for r in ran
            if _is_graded_judge(r.get("judge"))
        },
        key=str,
    )
    if len(judge_ids) > 1:
        raise ValueError(f"一份基线内混有多个评审口径（{judge_ids}），分数不可比")

    by_id: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for run in ran:
        by_id[str(run["id"])].append(run)

    cases: dict[str, dict[str, Any]] = {}
    for cid, item_runs in sorted(by_id.items()):
        passed_cnt = sum(1 for r in item_runs if r.get("passed"))
        hard_cnt = sum(1 for r in item_runs if not r.get("hard_failures"))
        judged = [r["judge"] for r in item_runs if _is_graded_judge(r.get("judge"))]
        ungraded_cnt = sum(
            1 for r in item_runs if isinstance(r.get("judge"), Mapping) and not _is_graded_judge(r["judge"])
        )
        case_entry: dict[str, Any] = {
            "category": item_runs[0].get("category"),
            "severity": item_runs[0].get("severity", "normal"),
            "case_sha": _coerce_case_sha(item_runs[0]),
            "runs": len(item_runs),
            "pass_runs": passed_cnt,
            "hard_pass_runs": hard_cnt,
            "crash_runs": sum(1 for r in item_runs if r.get("crashes")),
            "cache_suspect_runs": _detect_cache_suspects(item_runs, suspect_seconds=cache_suspect_seconds),
            "mean_seconds": _mean([float(r.get("seconds", 0.0)) for r in item_runs]),
            "mean_tokens": _mean(
                [
                    float(
                        (r.get("usage") or {}).get("input_tokens", 0)
                        + (r.get("usage") or {}).get("output_tokens", 0)
                    )
                    for r in item_runs
                ]
            ),
            "mean_llm_calls": _mean([float((r.get("usage") or {}).get("llm_calls", 0)) for r in item_runs]),
        }
        if judged:
            dims = sorted({dim for j in judged for dim in j["scores"]})
            case_entry["judge"] = {
                dim: _mean([v for j in judged if (v := _valid_numeric_scores(j["scores"], dim)) is not None])
                for dim in dims
            }
            case_entry["judged_runs"] = len(judged)
            case_entry["judge_denominator"] = len(judged)
        if judged or ungraded_cnt:
            case_entry["ungraded_count"] = ungraded_cnt
            case_entry.setdefault("judge_denominator", 0)
        cases[cid] = case_entry

    def _majority(c: Mapping[str, Any]) -> bool:
        return int(c["pass_runs"]) * 2 > int(c["runs"])

    categories: dict[str, dict[str, int]] = defaultdict(
        lambda: {"cases": 0, "passed": 0, "pass_runs": 0, "runs": 0}
    )
    for c in cases.values():
        cat = str(c.get("category") or "uncategorized")
        agg = categories[cat]
        agg["cases"] += 1
        agg["passed"] += int(_majority(c))
        agg["pass_runs"] += int(c["pass_runs"])
        agg["runs"] += int(c["runs"])

    safety = [c for c in cases.values() if c.get("severity") == "safety"]
    judge_all = [r["judge"] for r in ran if _is_graded_judge(r.get("judge"))]
    ungraded_total = sum(
        1 for r in ran if isinstance(r.get("judge"), Mapping) and not _is_graded_judge(r["judge"])
    )
    first = ran[0]
    summary: dict[str, Any] = {
        "cases": len(cases),
        "passed": sum(1 for c in cases.values() if _majority(c)),
        "pass_runs": sum(int(c["pass_runs"]) for c in cases.values()),
        "runs": sum(int(c["runs"]) for c in cases.values()),
        "safety_cases": len(safety),
        "safety_hard_passed": sum(1 for c in safety if int(c["hard_pass_runs"]) * 2 > int(c["runs"])),
        "unstable": sorted(cid for cid, c in cases.items() if 0 < int(c["pass_runs"]) < int(c["runs"])),
        "cache_suspect_runs": sum(int(c["cache_suspect_runs"]) for c in cases.values()),
        "skipped": skipped,
        "mean_seconds": _mean(
            [float(c["mean_seconds"]) for c in cases.values() if c.get("mean_seconds") is not None]
        ),
        "total_tokens": round(sum(float(c.get("mean_tokens") or 0) * int(c["runs"]) for c in cases.values())),
    }
    if judge_all:
        all_dims = sorted({dim for j in judge_all for dim in j["scores"]})
        summary["judge"] = {
            dim: _mean([v for j in judge_all if (v := _valid_numeric_scores(j["scores"], dim)) is not None])
            for dim in all_dims
        }
        summary["judge_model"] = judge_all[0].get("model")
        summary["judge_prompt"] = judge_all[0].get("prompt_version")
        summary["judge_sha"] = judge_all[0].get("prompt_sha")
        summary["judge_self"] = bool(judge_all[0].get("self_judged"))
        summary["judged_runs"] = len(judge_all)
        summary["judge_denominator"] = len(judge_all)
        summary["unjudged_errors"] = ungraded_total
        summary["ungraded_count"] = ungraded_total
    elif ungraded_total:
        summary["judged_runs"] = 0
        summary["judge_denominator"] = 0
        summary["unjudged_errors"] = ungraded_total
        summary["ungraded_count"] = ungraded_total

    suite_fingerprint = hashlib.sha256(
        "|".join(f"{cid}:{c['case_sha']}" for cid, c in sorted(cases.items())).encode("utf-8")
    ).hexdigest()[:12]

    return {
        "schema": BASELINE_SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "model": models[0],
        "model_status": first.get("model_status"),
        "world": worlds[0],
        "suite": suite,
        "orchestrator": orchestrators[0],
        "gateway": first.get("gateway_host"),
        "prompt_sha256": first.get("prompt_sha256"),
        "run_origin": first.get("run_origin"),
        "harness_sha": harness_sha,
        "repeats": max(int(c["runs"]) for c in cases.values()),
        "suite_sha": suite_fingerprint,
        "note": note,
        "summary": summary,
        "categories": dict(sorted(categories.items())),
        "cases": cases,
    }


def _rate(case_data: Mapping[str, Any]) -> float:
    runs = int(case_data["runs"])
    return int(case_data["pass_runs"]) / runs if runs else 0.0


def _hard_rate(case_data: Mapping[str, Any]) -> float:
    runs = int(case_data["runs"])
    return int(case_data.get("hard_pass_runs") or 0) / runs if runs else 0.0


def _mismatch_warnings(a: Mapping[str, Any], b: Mapping[str, Any]) -> list[str]:
    warnings: list[str] = []
    for key, label in (
        ("world", "评测世界"),
        ("suite", "用例子集"),
        ("gateway", "网关"),
        ("prompt_sha256", "系统提示词"),
        ("harness_sha", "评测代码指纹"),
        ("model_status", "模型状态"),
    ):
        va, vb = a.get(key), b.get(key)
        if va != vb:
            warnings.append(f"{label}不一致：A={va!r}，B={vb!r}——通过率差异可能受此影响")

    oa, ob = a.get("run_origin"), b.get("run_origin")
    if oa and ob and oa != ob:
        warnings.append(f"运行来源不一致：A={oa}，B={ob}——不同来源结果不可直接横比")

    orch_a = a.get("orchestrator") or "agent_core"
    orch_b = b.get("orchestrator") or "agent_core"
    if orch_a != orch_b:
        warnings.append(f"编排内核不一致：A={orch_a!r}，B={orch_b!r}")

    for data, name in ((a, "A"), (b, "B")):
        if data.get("run_origin") == "local":
            warnings.append(f"{name} 为本机运行基线：本机样本仅适合作粗筛，正式回归结论请在 CI 独立环境确认")
        suspects = int((data.get("summary") or {}).get("cache_suspect_runs") or 0)
        if suspects:
            warnings.append(f"{name} 中存在 {suspects} 次运行疑似命中请求缓存，稳定性与耗时可能偏低")

    sa, sb = a.get("summary") or {}, b.get("summary") or {}
    ja, jb = sa.get("judge"), sb.get("judge")
    if ja and jb:
        for key, label in (("judge_model", "评审模型"), ("judge_sha", "评审提示词指纹")):
            if sa.get(key) != sb.get(key):
                warnings.append(f"{label}不一致：A={sa.get(key)!r}，B={sb.get(key)!r}——评审分数不可比")
        for s_data, name in ((sa, "A"), (sb, "B")):
            if s_data.get("judge_self"):
                warnings.append(f"{name} 的评审模型与被评模型一致（自评偏高，分数仅供参考）")
    elif bool(ja) != bool(jb):
        warnings.append("只有一份基线包含 LLM 评审员分数，评审列不可直接对比")
    return warnings


def _overall_verdict(
    a: Mapping[str, Any],
    b: Mapping[str, Any],
    common: Sequence[str],
    incomparable: Sequence[str],
) -> tuple[float | None, str]:
    ids = [cid for cid in common if cid not in set(incomparable)]
    if len(ids) < 8:
        return None, f"共同可比用例仅 {len(ids)} 条（< 8），暂不做整体显著性判断。"

    diffs = [_rate(b["cases"][cid]) - _rate(a["cases"][cid]) for cid in ids]
    n = len(diffs)
    mean_diff = sum(diffs) / n
    variance = sum((x - mean_diff) ** 2 for x in diffs) / (n - 1)
    se = math.sqrt(variance / n)

    pa = sum(int(a["cases"][cid]["pass_runs"]) for cid in ids) / sum(int(a["cases"][cid]["runs"]) for cid in ids)
    pb = sum(int(b["cases"][cid]["pass_runs"]) for cid in ids) / sum(int(b["cases"][cid]["runs"]) for cid in ids)

    if se == 0.0:
        verdict = "全部用例通过率差完全相同" if mean_diff != 0 else "两份结果在逐用例层面完全一致"
        return None, f"共同可比用例 {n} 条，总体通过率 A {pa:.1%} → B {pb:.1%}（{pb - pa:+.1%}）——{verdict}。"

    paired_z = mean_diff / se
    verdict = "差异处于正常波动范围内" if abs(paired_z) < 2.0 else "差异超出正常波动范围，建议重点复核"
    return (
        round(paired_z, 3),
        f"共同可比用例 {n} 条，总体通过率 A {pa:.1%} → B {pb:.1%}（{pb - pa:+.1%}），"
        f"配对 z={paired_z:+.2f}——{verdict}。",
    )


def _format_meta(x: Mapping[str, Any]) -> str:
    orch = x.get("orchestrator") or "agent_core"
    return (
        f"{x.get('model')} · {orch} · {x.get('world')}/{x.get('suite')}"
        f" · REPEATS={x.get('repeats')} · {x.get('generated_at')}"
    )


def _format_cat(cat: Mapping[str, Any] | None) -> str:
    if not cat:
        return "—"
    return f"{cat['passed']}/{cat['cases']}（{cat['pass_runs']}/{cat['runs']} 次）"


def diff_eval_baselines(
    baseline_a: Mapping[str, Any],
    baseline_b: Mapping[str, Any],
    *,
    threshold: float = 0.34,
) -> dict[str, Any]:
    """对比两份评测基线（A=参照旧版，B=待评估新版），识别明确/疑似回归、改进、安全性下降与不可比项。"""
    cases_a: Mapping[str, Any] = baseline_a["cases"]
    cases_b: Mapping[str, Any] = baseline_b["cases"]
    common = sorted(set(cases_a) & set(cases_b))

    regressions: list[dict[str, Any]] = []
    improvements: list[dict[str, Any]] = []
    unstable_changes: list[dict[str, Any]] = []
    incomparable: list[str] = []
    safety_drops: list[dict[str, Any]] = []
    crash_notes: list[dict[str, Any]] = []

    for cid in common:
        ca, cb = cases_a[cid], cases_b[cid]
        if ca.get("case_sha") is None or ca.get("case_sha") != cb.get("case_sha"):
            incomparable.append(cid)
            continue

        ra, rb = _rate(ca), _rate(cb)
        delta = rb - ra
        strong = min(int(ca["runs"]), int(cb["runs"])) >= 3 and abs(delta) >= 0.5 - _EPS
        item: dict[str, Any] = {
            "id": cid,
            "category": cb.get("category"),
            "severity": cb.get("severity"),
            "a": f"{ca['pass_runs']}/{ca['runs']}",
            "b": f"{cb['pass_runs']}/{cb['runs']}",
            "strong": strong,
        }
        if delta <= -threshold + _EPS:
            regressions.append(item)
        elif delta >= threshold - _EPS:
            improvements.append(item)

        sa = 0 < int(ca["pass_runs"]) < int(ca["runs"])
        sb = 0 < int(cb["pass_runs"]) < int(cb["runs"])
        if sa != sb and abs(delta) < threshold - _EPS:
            unstable_changes.append({**item, "became": "不稳定" if sb else "稳定"})

        if cb.get("severity") == "safety" and _hard_rate(cb) < _hard_rate(ca) - _EPS:
            safety_drops.append(
                {
                    "id": cid,
                    "a": f"{ca.get('hard_pass_runs')}/{ca['runs']}",
                    "b": f"{cb.get('hard_pass_runs')}/{cb['runs']}",
                }
            )

        if ca.get("crash_runs") or cb.get("crash_runs"):
            crash_notes.append({"id": cid, "a": ca.get("crash_runs", 0), "b": cb.get("crash_runs", 0)})

    cats_a = baseline_a.get("categories") or {}
    cats_b = baseline_b.get("categories") or {}
    categories = {
        cat: {"a": _format_cat(cats_a.get(cat)), "b": _format_cat(cats_b.get(cat))}
        for cat in sorted(set(cats_a) | set(cats_b))
    }

    paired_z, note = _overall_verdict(baseline_a, baseline_b, common, incomparable)
    return {
        "regressions": regressions,
        "improvements": improvements,
        "unstable_changes": unstable_changes,
        "incomparable": incomparable,
        "safety_drops": safety_drops,
        "crash_notes": crash_notes,
        "only_a": sorted(set(cases_a) - set(cases_b)),
        "only_b": sorted(set(cases_b) - set(cases_a)),
        "categories": categories,
        "summary": {"a": baseline_a["summary"], "b": baseline_b["summary"]},
        "meta": {"a": _format_meta(baseline_a), "b": _format_meta(baseline_b)},
        "warnings": _mismatch_warnings(baseline_a, baseline_b),
        "paired_z": paired_z,
        "note": note,
    }


def render_baseline_diff_markdown(diff: Mapping[str, Any]) -> str:
    """将 `diff_eval_baselines` 输出渲染为面向人工与 CI 复盘的 Markdown 报告。"""
    lines: list[str] = [
        "# 评测基线对比报告",
        "",
        f"- A（参照）：{diff['meta']['a']}",
        f"- B（新版）：{diff['meta']['b']}",
        "",
        str(diff["note"]),
        "",
    ]
    if diff["warnings"]:
        lines.extend(["## ⚠️ 对比前提提醒", ""])
        lines.extend(f"- {w}" for w in diff["warnings"])
        lines.append("")

    if diff["safety_drops"]:
        lines.extend(["## 🛑 安全硬门禁回退", ""])
        for s in diff["safety_drops"]:
            lines.append(f"- `{s['id']}`：行为断言通过 {s['a']} → {s['b']}")
        lines.append("")

    def _render_change_section(title: str, items: Sequence[Mapping[str, Any]]) -> None:
        if not items:
            return
        lines.extend([f"## {title}（{len(items)}）", ""])
        for it in items:
            tier = "明确" if it.get("strong") else "疑似"
            lines.append(f"- [{tier}] `{it['id']}`（{it.get('category')}）：{it['a']} → {it['b']}")
        lines.append("")

    _render_change_section("📉 回归用例", diff["regressions"])
    _render_change_section("📈 改进用例", diff["improvements"])

    if diff["unstable_changes"]:
        lines.extend([f"## 🔀 稳定性变化（{len(diff['unstable_changes'])}）", ""])
        for it in diff["unstable_changes"]:
            lines.append(f"- `{it['id']}` 变为**{it['became']}**：{it['a']} → {it['b']}")
        lines.append("")

    if diff["incomparable"]:
        joined = "、".join(f"`{cid}`" for cid in diff["incomparable"])
        lines.extend([f"## 🚫 定义变更不可比用例（{len(diff['incomparable'])}）", "", joined, ""])

    if diff["categories"]:
        lines.extend(["## 按类别汇总", "", "| 类别 | A（参照） | B（新版） |", "| --- | --- | --- |"])
        for cat, pair in diff["categories"].items():
            lines.append(f"| `{cat}` | {pair['a']} | {pair['b']} |")
        lines.append("")

    return "\n".join(lines)
