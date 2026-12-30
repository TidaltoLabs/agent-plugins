"""安全两阶段检测窄端口协议、结果 DTO 与内存参考桩（纯标准库，零框架依赖）。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable


@dataclass(frozen=True)
class SafetyCheckResult:
    """两阶段安全检查结果载体（内部记录 `hits`，对用户文案严禁透传命中词以防探测）。"""

    blocked: bool
    stage: Literal["clean", "lexical", "semantic", "fail_closed", "fail_open"]
    hits: tuple[str, ...] = ()
    reason: str = ""
    overflow: bool = False


@runtime_checkable
class LexicalSafetyMatcher(Protocol):
    """第一阶段词法安全匹配器窄端口（`AhoCorasickMatcher` 零改造天然满足）。"""

    def scan_spans(self, text: str) -> Sequence[tuple[int, int, str]]: ...


@runtime_checkable
class SemanticSafetyRecheckerPort(Protocol):
    """第二阶段语义安全复核器窄端口（支持外部自定义复核服务与离线桩）。"""

    async def recheck(
        self,
        text: str,
        hits: tuple[str, ...],
        *,
        router: Any = None,
        spans: Sequence[tuple[int, int, str]] = (),
        failure_policy: Literal["fail_open", "fail_closed"] | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> SafetyCheckResult: ...


class InMemoryLexicalMatcher:
    """内存级词法安全匹配器参考桩（纯子串匹配，满足 `LexicalSafetyMatcher`）。"""

    def __init__(self, words: Sequence[str], *, case_sensitive: bool = False) -> None:
        self._case_sensitive = bool(case_sensitive)
        dedup: list[str] = []
        seen: set[str] = set()
        for raw in words:
            w = str(raw)
            key = w if self._case_sensitive else w.casefold()
            if w and key not in seen:
                seen.add(key)
                dedup.append(w)
        self._words = tuple(dedup)

    def scan_spans(self, text: str) -> list[tuple[int, int, str]]:
        """扫描输入文本并返回有序 `(start, end, word)` 命中区间列表。"""
        if not text or not self._words:
            return []
        haystack = text if self._case_sensitive else text.casefold()
        spans: list[tuple[int, int, str]] = []
        for word in self._words:
            needle = word if self._case_sensitive else word.casefold()
            if not needle:
                continue
            start = haystack.find(needle)
            while start != -1:
                end = start + len(needle)
                spans.append((start, end, needle))
                start = haystack.find(needle, start + max(1, len(needle)))
        spans.sort(key=lambda item: (item[0], item[1], item[2]))
        return spans

    def scan(self, text: str) -> list[str]:
        """返回去重有序的命中词条列表。"""
        return sorted({pat for _, _, pat in self.scan_spans(text)})


@dataclass
class StubSemanticSafetyRechecker:
    """内存级语义安全复核器参考桩（记录入参并支持模拟放行、拦截与异常）。"""

    blocked: bool = False
    reason: str = "内存桩语义复核结果"
    stage: Literal["clean", "lexical", "semantic", "fail_closed", "fail_open"] = "semantic"
    raise_error: BaseException | None = None
    decision_fn: Callable[..., SafetyCheckResult] | None = None
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def recheck(
        self,
        text: str,
        hits: tuple[str, ...],
        *,
        router: Any = None,
        spans: Sequence[tuple[int, int, str]] = (),
        failure_policy: Literal["fail_open", "fail_closed"] | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> SafetyCheckResult:
        """记录调用上下文并返回预设或回调计算的复核结果。"""
        self.calls.append(
            {
                "text": text,
                "hits": hits,
                "router": router,
                "spans": tuple(spans),
                "failure_policy": failure_policy,
                "context": dict(context) if context is not None else None,
            }
        )
        if self.raise_error is not None:
            raise self.raise_error
        if self.decision_fn is not None:
            return self.decision_fn(
                text=text,
                hits=hits,
                router=router,
                spans=spans,
                failure_policy=failure_policy,
                context=context,
            )
        return SafetyCheckResult(
            blocked=self.blocked,
            stage=self.stage,
            hits=hits,
            reason=self.reason,
        )


__all__ = [
    "InMemoryLexicalMatcher",
    "LexicalSafetyMatcher",
    "SafetyCheckResult",
    "SemanticSafetyRecheckerPort",
    "StubSemanticSafetyRechecker",
]
