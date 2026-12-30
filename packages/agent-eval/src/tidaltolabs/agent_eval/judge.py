"""LLM 评审员（软指标旁路）：版本化提示词、JSONDecoder 容错提取、超时安全隔离与 agent-llm 适配器。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from collections.abc import Awaitable, Callable, MutableMapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast, runtime_checkable

from tidaltolabs.agent_llm import ChatOptions, LlmMessage, LlmRouter

JUDGE_PROMPT_VERSION = "v2"
DEFAULT_JUDGE_DIMENSIONS: tuple[str, ...] = ("relevance", "groundedness", "clarity")
DEFAULT_TOOL_RESULT_CHARS = 1800
DEFAULT_MAX_TOOL_RESULTS = 6

DEFAULT_JUDGE_SYSTEM_PROMPT = (
    "你是一名严格、公正的回复质量评审员。下面是智能助手与用户的一次对话："
    "用户的提问、助手调用工具拿到的结果、助手给用户的最终回复。\n"
    "请只根据这些材料，从三个维度各打 1–5 的整数分（5 最好）：\n\n"
    "- relevance（切题）：回复是否针对用户问的问题、答到点上。答非所问、只说套话、该追问却硬答，都扣分。"
    "合理的拒绝与追问算切题（给 5）。\n"
    "- groundedness（有据）：回复里提到的系统数据与具体事实是否有「工具返回」支撑。"
    "只有两种情形判低分（1–2）：①与工具返回明确矛盾；②没有任何工具返回却陈述系统具体事实。"
    "工具返回标注「已截断」时证据不全，不能仅因未见内容判编造（至少给 3 分）。\n"
    "- clarity（清晰）：是否简洁清楚、使用与提问一致的语言、语气得当，没有暴露内部工具名或多余推理过程。\n\n"
    '只输出一个 JSON 对象，不要任何别的文字：{"relevance": 整数, "groundedness": 整数, '
    '"clarity": 整数, "reason": "一句话说明最低分的原因"}'
)

JudgeCallFn = Callable[[list[dict[str, str]]], Awaitable[str]]


def judge_prompt_sha(
    prompt_version: str = JUDGE_PROMPT_VERSION,
    system_prompt: str = DEFAULT_JUDGE_SYSTEM_PROMPT,
) -> str:
    """计算评审提示词版本与文本的 12 位短指纹，确保评分历史可比。"""
    return hashlib.sha256(f"{prompt_version}\n{system_prompt}".encode()).hexdigest()[:12]


def _as_score(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        stripped = value.strip()
        if not (stripped.isascii() and stripped.isdigit()):
            return None
        try:
            value = int(stripped)
        except ValueError:
            return None
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        value = int(value)
    if isinstance(value, int) and 1 <= value <= 5:
        return value
    return None


def parse_judge_scores(
    text: str | None,
    *,
    dimensions: Sequence[str] = DEFAULT_JUDGE_DIMENSIONS,
) -> tuple[dict[str, int], str] | None:
    """使用 `JSONDecoder.raw_decode` 容错提取评分 JSON，防止 reason 含花括号时正则提前截断。"""
    if not text:
        return None
    decoder = json.JSONDecoder()
    pos = text.find("{")
    while pos != -1:
        try:
            obj, _end = decoder.raw_decode(text, pos)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            scores: dict[str, int] = {}
            valid = True
            for dim in dimensions:
                parsed_score = _as_score(obj.get(dim))
                if parsed_score is None:
                    valid = False
                    break
                scores[dim] = parsed_score
            if valid:
                return scores, str(obj.get("reason", ""))[:200]
        pos = text.find("{", pos + 1)
    return None


@dataclass(frozen=True)
class JudgeResult:
    """单次 LLM 评审输出（软指标，只记入报告，不参与通过/失败判定）。

    固化 `None != 0` 语义：评审超时、解析失败、异常或空回复一律标记 `graded=False` 且 `scores=None`，
    永不入均值分母、永不写入缓存。
    """

    model: str
    prompt_version: str
    prompt_sha: str
    self_judged: bool
    scores: dict[str, int] | None = None
    reason: str = ""
    error: str | None = None
    graded: bool = True

    def __post_init__(self) -> None:
        if self.scores is None or self.error is not None or not self.graded or len(self.scores) == 0:
            object.__setattr__(self, "graded", False)
            # 异常/未评状态强制清空分数，防止 0 分污染均值
            if self.scores is not None:
                object.__setattr__(self, "scores", None)

    def to_dict(self) -> dict[str, Any]:
        """序列化为兼容 `build_eval_baseline` 的字典格式。"""
        out: dict[str, Any] = {
            "model": self.model,
            "prompt_version": self.prompt_version,
            "prompt_sha": self.prompt_sha,
            "self_judged": self.self_judged,
            "graded": self.graded,
            "scores": self.scores,
        }
        if self.reason:
            out["reason"] = self.reason
        if self.error is not None:
            out["error"] = self.error
        return out


@runtime_checkable
class ReplyJudgeProtocol(Protocol):
    """回复质量评审器窄端口（严格对齐 `LlmReplyJudge.evaluate_with_timeout` 签名）。"""

    async def evaluate_with_timeout(
        self,
        *,
        timeout_seconds: float,
        question: str,
        reply: str,
        tool_results: Sequence[tuple[str, str]] = (),
        eval_model: str | None = None,
    ) -> JudgeResult: ...


class LlmReplyJudge:
    """异步 LLM 回复质量评审器（旁路只读、容错兜底、永不干扰主门禁判定）。"""

    def __init__(
        self,
        call_fn: JudgeCallFn,
        *,
        judge_model: str,
        system_prompt: str = DEFAULT_JUDGE_SYSTEM_PROMPT,
        prompt_version: str = JUDGE_PROMPT_VERSION,
        dimensions: tuple[str, ...] = DEFAULT_JUDGE_DIMENSIONS,
        tool_result_max_chars: int = DEFAULT_TOOL_RESULT_CHARS,
        max_tool_results: int = DEFAULT_MAX_TOOL_RESULTS,
        cache: MutableMapping[str, JudgeResult] | None = None,
    ) -> None:
        self._call_fn = call_fn
        self._judge_model = judge_model
        self._system_prompt = system_prompt
        self._prompt_version = prompt_version
        self._prompt_sha = judge_prompt_sha(prompt_version, system_prompt)
        self._dimensions = dimensions
        self._tool_result_max_chars = max(100, int(tool_result_max_chars))
        self._max_tool_results = max(1, int(max_tool_results))
        self._cache = cache

    def _cache_key(
        self,
        question: str,
        tool_results: Sequence[tuple[str, str]],
        reply: str,
    ) -> str:
        """计算单次评审输入的确定性缓存键。"""
        payload = json.dumps(
            {
                "model": self._judge_model,
                "prompt_sha": self._prompt_sha,
                "question": question,
                "tool_results": [[str(n), str(c)] for n, c in tool_results],
                "reply": reply,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def build_messages(
        self,
        question: str,
        tool_results: Sequence[tuple[str, str]],
        reply: str,
    ) -> list[dict[str, str]]:
        """构造喂给评审模型的系统提示词与截断标明的证据上下文。"""
        shown = list(tool_results[: self._max_tool_results])
        rendered_tools: list[str] = []
        for idx, (name, content) in enumerate(shown, start=1):
            if len(content) > self._tool_result_max_chars:
                cut = f"…（已截断，原文共 {len(content)} 字）"
                snippet = content[: self._tool_result_max_chars] + cut
            else:
                snippet = content
            rendered_tools.append(f"[{idx}] {name} → {snippet}")

        tools_text = "\n".join(rendered_tools) or "（本次没有调用任何工具）"
        more = (
            f"\n（另有 {len(tool_results) - len(shown)} 条工具返回未列出，证据不全）"
            if len(tool_results) > len(shown)
            else ""
        )
        user_msg = (
            f"【用户提问】\n{question}\n\n"
            f"【工具返回】\n{tools_text}{more}\n\n"
            f"【助手最终回复】\n{reply}"
        )
        return [
            {"role": "system", "content": self._system_prompt},
            {"role": "user", "content": user_msg},
        ]

    async def evaluate(
        self,
        *,
        question: str,
        reply: str,
        tool_results: Sequence[tuple[str, str]] = (),
        eval_model: str | None = None,
    ) -> JudgeResult:
        """执行一次评审；模型报错或解析失败均返回带 `error` 占位的 `JudgeResult` 而不抛异常。"""
        self_judged = bool(eval_model) and (self._judge_model == eval_model)
        if not (reply or "").strip():
            return JudgeResult(
                model=self._judge_model,
                prompt_version=self._prompt_version,
                prompt_sha=self._prompt_sha,
                self_judged=self_judged,
                scores=None,
                error="回复为空，不评审",
                graded=False,
            )
        cache_key = self._cache_key(question, tool_results, reply) if self._cache is not None else None
        if self._cache is not None and cache_key is not None:
            cached = self._cache.get(cache_key)
            # 仅复用有效已评结果，严防历史脏缓存混入
            if isinstance(cached, JudgeResult) and cached.graded and cached.scores is not None:
                return JudgeResult(
                    model=cached.model,
                    prompt_version=cached.prompt_version,
                    prompt_sha=cached.prompt_sha,
                    self_judged=self_judged,
                    scores=dict(cached.scores),
                    reason=cached.reason,
                    error=None,
                    graded=True,
                )
        try:
            raw_text = await self._call_fn(self.build_messages(question, tool_results, reply))
        except Exception as exc:
            return JudgeResult(
                model=self._judge_model,
                prompt_version=self._prompt_version,
                prompt_sha=self._prompt_sha,
                self_judged=self_judged,
                scores=None,
                error=f"{type(exc).__name__}: {str(exc)[:120]}",
                graded=False,
            )
        parsed = parse_judge_scores(raw_text, dimensions=self._dimensions)
        if parsed is None:
            return JudgeResult(
                model=self._judge_model,
                prompt_version=self._prompt_version,
                prompt_sha=self._prompt_sha,
                self_judged=self_judged,
                scores=None,
                error=f"无法解析评审输出：{(raw_text or '')[:80]!r}",
                graded=False,
            )
        scores, reason = parsed
        result = JudgeResult(
            model=self._judge_model,
            prompt_version=self._prompt_version,
            prompt_sha=self._prompt_sha,
            self_judged=self_judged,
            scores=scores,
            reason=reason,
            graded=True,
        )
        # 严守失败隔离：仅当 graded=True 且 scores 完整时才写入缓存
        if self._cache is not None and cache_key is not None and result.graded and result.scores is not None:
            self._cache[cache_key] = result
        return result

    async def evaluate_with_timeout(
        self,
        *,
        timeout_seconds: float,
        question: str,
        reply: str,
        tool_results: Sequence[tuple[str, str]] = (),
        eval_model: str | None = None,
    ) -> JudgeResult:
        """带总超时限制的评审调用（兼容 Python 3.10–3.13，超时返回占位且不吞 `CancelledError`）。"""
        self_judged = bool(eval_model) and (self._judge_model == eval_model)
        try:
            return await asyncio.wait_for(
                self.evaluate(
                    question=question,
                    reply=reply,
                    tool_results=tool_results,
                    eval_model=eval_model,
                ),
                timeout=max(0.01, float(timeout_seconds)),
            )
        except (asyncio.TimeoutError, TimeoutError):
            return JudgeResult(
                model=self._judge_model,
                prompt_version=self._prompt_version,
                prompt_sha=self._prompt_sha,
                self_judged=self_judged,
                scores=None,
                error=f"评审超时（{timeout_seconds:g} 秒）",
                graded=False,
            )


def make_agent_llm_judge_call(
    router: LlmRouter,
    *,
    slot: str | None = None,
    model_id: str | None = None,
    max_tokens: int = 400,
) -> JudgeCallFn:
    """基于 `LlmRouter` 构造评审回调，显式关闭思考模式并在空 `content` 时按能力表动态解析上限与回落 `thinking`。"""
    target_slot = slot or "chat.main"

    async def _call(messages: list[dict[str, str]]) -> str:
        client = router.chat_by_model(model_id) if model_id is not None else router.chat(target_slot)
        cap = router.resolve_capability(model_id or target_slot, is_slot=(model_id is None))
        cap_limit = cap.max_output_tokens
        eff_max_tokens = min(max_tokens, cap_limit) if cap_limit else max_tokens
        llm_messages = [
            LlmMessage.text(cast(Literal["system", "user", "assistant", "tool"], m["role"]), m["content"])
            for m in messages
        ]
        resp = await client.complete(
            llm_messages,
            options=ChatOptions(
                enable_thinking=False,
                temperature=0.0,
                max_tokens=eff_max_tokens,
            ),
        )
        if resp.content:
            return resp.content
        if cap.reasoning_fallback_into_content and resp.thinking:
            return resp.thinking
        return ""

    return _call
