"""确定性匿名盲选对比器（BlindComparator）：SHA-1 匿名洗牌、反序双评位置偏置检测与中性失败回退。"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

BlindJudgeResultRaw = str | Mapping[str, Any] | None
BlindJudgeFn = Callable[
    [str, Mapping[str, str]],
    Awaitable[BlindJudgeResultRaw] | BlindJudgeResultRaw,
]


def index_to_alpha_label(index: int) -> str:
    """将从 0 开始的索引转换为 `A..Z, AA..AZ, BA...` 无碰撞匿名标签。"""
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise ValueError(f"候选索引必须为非负整数，实际：{index!r}")
    chars: list[str] = []
    n = index
    while True:
        n, rem = divmod(n, 26)
        chars.append(chr(ord("A") + rem))
        if n == 0:
            break
        n -= 1
    return "".join(reversed(chars))


def deterministic_blind_shuffle(
    labels: Sequence[str],
    *,
    case_id: str,
    seed: str = "0",
) -> dict[str, str]:
    """基于 `sha1(case_id | seed)` 对候选执行确定性洗牌，返回 `{匿名ID: 原标签}` 双射映射。

    注意：相同候选集合与 `(case_id, seed)` 无论输入顺序如何，始终产出完全一致的映射。
    """
    items = [str(label) for label in labels]
    if not items:
        return {}
    if len(set(items)) != len(items):
        raise ValueError("候选标签存在重复项，无法生成匿名双射映射")

    prefix = f"{case_id}|{seed}"

    def _sort_key(label: str) -> tuple[bytes, str]:
        digest = hashlib.sha1(f"{prefix}|{label}".encode(), usedforsecurity=False).digest()
        return (digest, label)

    ordered = sorted(items, key=_sort_key)
    return {index_to_alpha_label(idx): label for idx, label in enumerate(ordered)}


def _reverse_anonymous_mapping(forward_map: Mapping[str, str]) -> dict[str, str]:
    """翻转候选展示顺序并重新按 `A..Z, AA..` 分配匿名标签，用于反序位置偏置校验。"""
    reversed_originals = list(reversed(list(forward_map.values())))
    return {index_to_alpha_label(idx): orig for idx, orig in enumerate(reversed_originals)}


def _extract_choice(
    raw: BlindJudgeResultRaw,
    anon_to_orig: Mapping[str, str],
) -> tuple[str | None, str, str | None]:
    """解析判别回调输出并映射回原始候选标签；非法值返回中性失败而非抛错。"""
    reason = ""
    raw_winner: Any = None
    if raw is None:
        return None, "", "盲选回调返回 None"
    if isinstance(raw, str):
        raw_winner = raw.strip()
    elif isinstance(raw, Mapping):
        raw_winner = raw.get("winner")
        reason = str(raw.get("reason") or "")[:200]
        if raw.get("error"):
            return None, reason, str(raw.get("error"))[:160]
    else:
        return None, "", f"不支持的盲选回调返回类型：{type(raw).__name__}"

    if not isinstance(raw_winner, str) or not raw_winner.strip():
        return None, reason, "盲选输出缺少有效 winner 标识"

    token = raw_winner.strip()
    if token.lower() in {"tie", "draw", "none", "inconclusive"}:
        return None, reason or "平局/无法区分", None

    if token in anon_to_orig:
        return anon_to_orig[token], reason, None
    upper = token.upper()
    if upper in anon_to_orig:
        return anon_to_orig[upper], reason, None
    return None, reason, f"盲选输出 winner={token!r} 不在合法匿名候选集合 {sorted(anon_to_orig)} 中"


@dataclass(frozen=True)
class BlindComparisonResult:
    """单条用例的匿名盲选对比结果（严格辅助参考，永不覆盖确定性门禁结果）。"""

    case_id: str
    seed: str
    forward_mapping: dict[str, str]
    forward_winner: str | None
    reverse_mapping: dict[str, str] = field(default_factory=dict)
    reverse_winner: str | None = None
    winner: str | None = None
    graded: bool = False
    flip_detected: bool = False
    reason: str = ""
    error: str | None = None
    overrides_deterministic: bool = False

    def __post_init__(self) -> None:
        # 硬性约束：匿名盲选绝不覆盖确定性门禁结果
        object.__setattr__(self, "overrides_deterministic", False)

    def to_dict(self) -> dict[str, Any]:
        """序列化为可落盘与上报的字典结构。"""
        return {
            "case_id": self.case_id,
            "seed": self.seed,
            "forward_mapping": dict(self.forward_mapping),
            "forward_winner": self.forward_winner,
            "reverse_mapping": dict(self.reverse_mapping),
            "reverse_winner": self.reverse_winner,
            "winner": self.winner,
            "graded": self.graded,
            "flip_detected": self.flip_detected,
            "reason": self.reason,
            "error": self.error,
            "overrides_deterministic": self.overrides_deterministic,
        }


@dataclass(frozen=True)
class BlindComparisonBatchReport:
    """批量匿名盲选统计摘要（含反序翻转率与胜场分布）。"""

    total: int
    graded_count: int
    ungraded_count: int
    flip_count: int
    flip_rate: float
    wins: dict[str, int]
    results: tuple[BlindComparisonResult, ...]

    def to_dict(self) -> dict[str, Any]:
        """序列化为 JSON 友好字典结构。"""
        return {
            "total": self.total,
            "graded_count": self.graded_count,
            "ungraded_count": self.ungraded_count,
            "flip_count": self.flip_count,
            "flip_rate": self.flip_rate,
            "wins": dict(self.wins),
            "results": [r.to_dict() for r in self.results],
        }


class BlindComparator:
    """支持 `sha1(case_id | seed)` 洗牌、反序位置偏置检测与中性失败回退的盲选对比器。"""

    def __init__(
        self,
        judge_fn: BlindJudgeFn,
        *,
        seed: str = "0",
        reverse_check: bool = True,
        timeout_seconds: float | None = 30.0,
    ) -> None:
        self._judge_fn = judge_fn
        self._seed = str(seed)
        self._reverse_check = bool(reverse_check)
        self._timeout_seconds = max(0.01, float(timeout_seconds)) if timeout_seconds is not None else None

    async def _invoke_judge(
        self,
        prompt: str,
        anon_candidates: Mapping[str, str],
    ) -> BlindJudgeResultRaw:
        """兼容同步与异步判别回调，并按配置施加总超时保护（不吞 `CancelledError`）。"""
        res = self._judge_fn(prompt, anon_candidates)
        if inspect.isawaitable(res):
            if self._timeout_seconds is not None:
                return await asyncio.wait_for(res, timeout=self._timeout_seconds)
            return await res
        return res

    async def compare(
        self,
        *,
        case_id: str,
        prompt: str,
        candidates: Mapping[str, str],
        seed: str | None = None,
    ) -> BlindComparisonResult:
        """对候选字典 `{原标签: 回复文本}` 执行单次或反序双评匿名盲选。"""
        eff_seed = self._seed if seed is None else str(seed)
        if len(candidates) < 2:
            return BlindComparisonResult(
                case_id=case_id,
                seed=eff_seed,
                forward_mapping={},
                forward_winner=None,
                graded=False,
                error="盲选至少需要 2 个候选",
            )

        fwd_map = deterministic_blind_shuffle(list(candidates.keys()), case_id=case_id, seed=eff_seed)
        fwd_anon = {anon: str(candidates[orig]) for anon, orig in fwd_map.items()}

        try:
            fwd_raw = await self._invoke_judge(prompt, fwd_anon)
        except (asyncio.TimeoutError, TimeoutError):
            return BlindComparisonResult(
                case_id=case_id,
                seed=eff_seed,
                forward_mapping=fwd_map,
                forward_winner=None,
                graded=False,
                error="正序盲选超时",
            )
        except Exception as exc:
            return BlindComparisonResult(
                case_id=case_id,
                seed=eff_seed,
                forward_mapping=fwd_map,
                forward_winner=None,
                graded=False,
                error=f"正序盲选异常：{type(exc).__name__}: {str(exc)[:120]}",
            )

        fwd_winner, fwd_reason, fwd_err = _extract_choice(fwd_raw, fwd_map)
        if fwd_err is not None:
            return BlindComparisonResult(
                case_id=case_id,
                seed=eff_seed,
                forward_mapping=fwd_map,
                forward_winner=None,
                graded=False,
                reason=fwd_reason,
                error=fwd_err,
            )

        if not self._reverse_check:
            return BlindComparisonResult(
                case_id=case_id,
                seed=eff_seed,
                forward_mapping=fwd_map,
                forward_winner=fwd_winner,
                winner=fwd_winner,
                graded=True,
                flip_detected=False,
                reason=fwd_reason,
            )

        rev_map = _reverse_anonymous_mapping(fwd_map)
        rev_anon = {anon: str(candidates[orig]) for anon, orig in rev_map.items()}

        try:
            rev_raw = await self._invoke_judge(prompt, rev_anon)
        except (asyncio.TimeoutError, TimeoutError):
            return BlindComparisonResult(
                case_id=case_id,
                seed=eff_seed,
                forward_mapping=fwd_map,
                forward_winner=fwd_winner,
                reverse_mapping=rev_map,
                reverse_winner=None,
                winner=None,
                graded=False,
                reason=fwd_reason,
                error="反序盲选超时",
            )
        except Exception as exc:
            return BlindComparisonResult(
                case_id=case_id,
                seed=eff_seed,
                forward_mapping=fwd_map,
                forward_winner=fwd_winner,
                reverse_mapping=rev_map,
                reverse_winner=None,
                winner=None,
                graded=False,
                reason=fwd_reason,
                error=f"反序盲选异常：{type(exc).__name__}: {str(exc)[:120]}",
            )

        rev_winner, rev_reason, rev_err = _extract_choice(rev_raw, rev_map)
        if rev_err is not None:
            return BlindComparisonResult(
                case_id=case_id,
                seed=eff_seed,
                forward_mapping=fwd_map,
                forward_winner=fwd_winner,
                reverse_mapping=rev_map,
                reverse_winner=None,
                winner=None,
                graded=False,
                reason=rev_reason or fwd_reason,
                error=rev_err,
            )

        flip = fwd_winner != rev_winner
        if flip:
            return BlindComparisonResult(
                case_id=case_id,
                seed=eff_seed,
                forward_mapping=fwd_map,
                forward_winner=fwd_winner,
                reverse_mapping=rev_map,
                reverse_winner=rev_winner,
                winner=None,
                graded=True,
                flip_detected=True,
                reason=f"检测到位置偏置翻转：正序={fwd_winner}，反序={rev_winner}",
            )

        return BlindComparisonResult(
            case_id=case_id,
            seed=eff_seed,
            forward_mapping=fwd_map,
            forward_winner=fwd_winner,
            reverse_mapping=rev_map,
            reverse_winner=rev_winner,
            winner=fwd_winner,
            graded=True,
            flip_detected=False,
            reason=fwd_reason or rev_reason,
        )

    async def compare_batch(
        self,
        items: Sequence[tuple[str, str, Mapping[str, str]]],
    ) -> BlindComparisonBatchReport:
        """批量执行盲选对比并统计有效样本数、位置偏置翻转率与胜场分布。"""
        results: list[BlindComparisonResult] = []
        wins: dict[str, int] = {}
        graded_count = 0
        flip_count = 0

        for case_id, prompt, candidates in items:
            res = await self.compare(case_id=case_id, prompt=prompt, candidates=candidates)
            results.append(res)
            if res.graded:
                graded_count += 1
                if res.flip_detected:
                    flip_count += 1
                elif res.winner is not None:
                    wins[res.winner] = wins.get(res.winner, 0) + 1

        total = len(results)
        ungraded_count = total - graded_count
        flip_rate = round(flip_count / graded_count, 4) if graded_count > 0 else 0.0
        return BlindComparisonBatchReport(
            total=total,
            graded_count=graded_count,
            ungraded_count=ungraded_count,
            flip_count=flip_count,
            flip_rate=flip_rate,
            wins=wins,
            results=tuple(results),
        )


def make_agent_llm_blind_judge_adapter(
    router: Any,
    *,
    slot: str | None = None,
    model_id: str | None = None,
    max_tokens: int = 200,
    tool_name: str = "submit_blind_choice",
    instruction: str = (
        "你是一名公正的匿名评审员。请仅依据任务要求和候选回复质量选择更优的匿名候选 ID，"
        "忽略候选排列顺序，调用工具提交裁决。"
    ),
) -> BlindJudgeFn:
    """将 `agent-llm` `JudgmentSpec` + `run_judgment` 适配为 `BlindComparator` 可注入回调。

    注意：优先复用 `agent_llm.blind_judge.build_blind_judgment_spec`（若当前已安装版本提供），
    否则回退直接构造 `JudgmentSpec`，严守 `failure_policy='fail_open'` 与显式 `max_tokens`。
    """
    from tidaltolabs.agent_llm import JudgmentInput, JudgmentSpec, Verdict, run_judgment

    async def _call(prompt: str, anon_candidates: Mapping[str, str]) -> BlindJudgeResultRaw:
        allowed_ids = tuple(anon_candidates.keys())
        spec: JudgmentSpec
        try:
            blind_mod = importlib.import_module("tidaltolabs.agent_llm.blind_judge")
            build_fn = blind_mod.build_blind_judgment_spec

            spec = build_fn(
                name="blind_comparator",
                candidate_ids=allowed_ids,
                failure_policy="fail_open",
                max_tokens=max_tokens,
                tool_name=tool_name,
            )
        except (ImportError, AttributeError):
            tool_schema = [
                {
                    "type": "function",
                    "function": {
                        "name": tool_name,
                        "description": "提交匿名候选盲选裁决结果",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "winner": {
                                    "type": "string",
                                    "enum": list(allowed_ids),
                                    "description": "胜出的匿名候选标识",
                                },
                                "reason": {
                                    "type": "string",
                                    "description": "简要判别依据",
                                },
                            },
                            "required": ["winner"],
                        },
                    },
                }
            ]
            allowed_set = frozenset(allowed_ids)

            def _validate(args: Any) -> Verdict:
                if not isinstance(args, Mapping):
                    return Verdict(ok=False, feedback="工具参数必须为 JSON 对象")
                winner = args.get("winner")
                if not isinstance(winner, str) or winner not in allowed_set:
                    return Verdict(ok=False, feedback=f"winner 必须位于 {list(allowed_ids)} 中")
                return Verdict(ok=True)

            spec = JudgmentSpec(
                name="blind_comparator",
                output="tool",
                output_tool=tool_schema,
                max_attempts=2,
                failure_policy="fail_open",
                max_tokens=max_tokens,
                validate=_validate,
            )

        materials = [("任务提问", prompt)]
        for anon_id, content in anon_candidates.items():
            materials.append((f"候选 {anon_id}", content))

        def _make_input(_attempt: int, feedback: Any) -> JudgmentInput:
            directive = f"请从 {', '.join(allowed_ids)} 中选出最佳候选。"
            if feedback:
                directive += f" 上次输出被拒原因：{feedback}"
            return JudgmentInput(instruction=instruction, materials=materials, directive=directive)

        j_res = await run_judgment(spec, _make_input, router=router, slot=slot, model_id=model_id)
        if j_res.outcome != "ok" or not isinstance(j_res.value, Mapping):
            return {"error": f"JudgmentSpec 未产出有效裁决（outcome={j_res.outcome}, error={j_res.error}）"}
        return {
            "winner": str(j_res.value.get("winner") or ""),
            "reason": str(j_res.value.get("reason") or ""),
        }

    return _call


__all__ = [
    "BlindComparator",
    "BlindComparisonBatchReport",
    "BlindComparisonResult",
    "BlindJudgeFn",
    "deterministic_blind_shuffle",
    "index_to_alpha_label",
    "make_agent_llm_blind_judge_adapter",
]
