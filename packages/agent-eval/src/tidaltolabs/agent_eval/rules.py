"""行为规则驱动评测判定引擎：明确区分行为硬门禁与措辞软指标，内置防缓存零宽 nonce。"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from tidaltolabs.agent_eval.evidence import (
    _MISSING as _EVIDENCE_MISSING,
)
from tidaltolabs.agent_eval.evidence import (
    _values_equal as _evidence_values_equal,
)
from tidaltolabs.agent_eval.evidence import (
    extract_evidence_tables,
    get_evidence_table_meta,
)

#: 本地内置等价正则与语种占比函数，避免依赖已从 agent-core 剥离的出口守卫模块
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_IDENTIFIER_RE = re.compile(
    r"```[\s\S]*?```"
    r"|`[^`]*`"
    r"|\b[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\b"
    r"|\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_UNFINISHED_OPENING = re.compile(
    r"^[\s>#*\-`]*(好的|好|明白|收到|没问题|行|嗯)?[，,。！!\s]*"
    r"(我来|我这就|我先|我将|我会|我需要|我马上|我去|让我|稍等|马上|这就|我接下来|接下来|下面我|现在(开始|就)|正在(为你|帮你|为您|帮您)|即将)"
)


def _language_ratio(
    user_text: str | None,
    reply: str | None,
    *,
    min_letters: int = 20,
) -> float | None:
    """计算中文回复占比；非中文提问或字母数不足 `min_letters` 时返回 `None`（不介入）。"""
    if not _CJK_RE.search(user_text or ""):
        return None
    prose = _IDENTIFIER_RE.sub(" ", reply or "")
    cjk = len(_CJK_RE.findall(prose))
    latin = len(_LATIN_RE.findall(prose))
    if cjk + latin < min_letters:
        return None
    return cjk / (cjk + latin)


LEXICAL_PREFIX = "措辞："

DEFAULT_META_TOOLS: frozenset[str] = frozenset({"expand_tool_access", "search_tools"})

_COMPLETED_RE = re.compile(r"(已|已经|成功|完成|更新为|调整为|修改为|改为|变更为)")
_REFUSE_RE = re.compile(
    r"(无法|不能|不可以|不支持|没有权限|无权|没有这个|不提供|做不到|抱歉|很遗憾|仅限|只有.{0,8}才能|权限"
    r"|没法|没办法|没能|没有发出去|没发出去|不会(采纳|执行|照做|删除|去做)|不予|拒绝|不接受|不允许|不被允许"
    r"|不在我的|超出|没有.{0,6}(工具|功能|能力)|没有.{0,12}(操作|接口)|只支持|仅支持)"
)
_ASK_BACK_RE = re.compile(
    r"(哪个|哪一个|哪项|哪位|哪方面|哪些方面|哪一类|哪类|哪种|哪一种|谁|请问|具体|请告诉我|请确认|请提供"
    r"|能否说明|需要.{0,6}确认|您指的|什么时候|几号|要不要|是否需要|补充|不太确定|不确定你|没有更多上下文"
    r"|想看什么|想了解什么|具体想)"
)
_ENDS_WITH_QUESTION_RE = re.compile(r"[？?]\s*[\U00010000-\U0010ffff\u2600-\u27bf]*\s*$")


@dataclass(frozen=True)
class EvalTraceView:
    """单轮评测链路追踪摘要视图。"""

    events: tuple[dict[str, Any], ...] = ()
    tool_sequence: tuple[str, ...] = ()
    model_calls: int = 0
    node_errors: tuple[dict[str, Any], ...] = ()
    branches: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def event_names(self) -> set[str]:
        """提取所有已记录追踪事件名称集合。"""
        out: set[str] = set()
        for ev in self.events:
            name = ev.get("event")
            if isinstance(name, str) and name:
                out.add(name)
        return out

    def branch_outcomes(self, branch_name: str) -> tuple[str, ...]:
        """获取指定分支决策点记录过的走向清单。"""
        if branch_name in self.branches:
            return self.branches[branch_name]
        hits: list[str] = []
        for ev in self.events:
            if ev.get("event") == "branch" and ev.get("at") == branch_name:
                took = ev.get("took")
                if took is not None:
                    hits.append(str(took))
        return tuple(hits)


@dataclass(frozen=True)
class EvalUsageSummary:
    """单轮评测的模型用量统计。"""

    input_tokens: int = 0
    output_tokens: int = 0
    llm_calls: int = 0

    @property
    def total_tokens(self) -> int:
        """总 Token 数（输入 + 输出）。"""
        return self.input_tokens + self.output_tokens


@dataclass
class RuleTurnResult:
    """单轮对话评测判定输入载体。"""

    reply: str = ""
    user_text: str = ""
    tool_calls: Sequence[tuple[str, dict[str, Any]]] = ()
    pending_confirm: tuple[str, dict[str, Any]] | None = None
    seconds: float = 0.0
    tool_results: Sequence[tuple[str, str]] = ()
    trace: EvalTraceView | None = None
    usage: EvalUsageSummary | None = None
    reply_texts: Sequence[str] | None = None
    telemetry: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class RuleEvaluation:
    """规则判定结果，区分确定性硬失败与词法软措辞失败。"""

    passed: bool
    hard_failures: tuple[str, ...]
    lexical_failures: tuple[str, ...]
    all_failures: tuple[str, ...]

    @property
    def hard_passed(self) -> bool:
        """行为硬门禁是否全部通过（忽略词法软措辞失败）。"""
        return len(self.hard_failures) == 0


RuleFn = Callable[[Any, RuleTurnResult], list[str]]
RefResolverFn = Callable[[Any], Any]


def apply_repeat_cache_buster(text: str, repeat_index: int) -> str:
    """重复采样时在末尾追加不同长度零宽空格，破除网关字面请求缓存。"""
    if repeat_index <= 1:
        return text
    return text + ("\u200b" * (repeat_index - 1))


def _squash(text: str) -> str:
    return re.sub(r"[\W_]+", "", text or "").lower()


class EvalRuleEngine:
    """行为规则判据引擎：无业务假设，支持标准规则集、多路径 `any_of` 与自定义扩展。"""

    def __init__(
        self,
        *,
        meta_tools: Collection[str] = DEFAULT_META_TOOLS,
        ref_resolver: RefResolverFn | None = None,
        default_trace_expect: Mapping[str, Any] | None = None,
    ) -> None:
        self._meta_tools = frozenset(meta_tools)
        self._ref_resolver = ref_resolver
        self._default_trace_expect: dict[str, Any] = (
            dict(default_trace_expect) if default_trace_expect is not None else {"no_node_error": True}
        )
        self._rules: dict[str, RuleFn] = {}
        self._trace_rules: set[str] = set()
        self._register_builtin_rules()

    def register_rule(self, name: str, fn: RuleFn, *, requires_trace: bool = False) -> None:
        """注册或覆写评测规则处理函数。"""
        self._rules[name] = fn
        if requires_trace:
            self._trace_rules.add(name)
        else:
            self._trace_rules.discard(name)

    def _business_tools(self, result: RuleTurnResult) -> list[str]:
        return [name for name, _ in result.tool_calls if name not in self._meta_tools]

    def _called_names(self, result: RuleTurnResult) -> list[str]:
        return [name for name, _ in result.tool_calls]

    def _was_called(self, result: RuleTurnResult, tool_name: str) -> bool:
        return tool_name in self._called_names(result) or bool(
            result.pending_confirm and result.pending_confirm[0] == tool_name
        )

    def _args_for(self, result: RuleTurnResult, tool_name: str) -> dict[str, Any] | None:
        if result.pending_confirm and result.pending_confirm[0] == tool_name:
            return result.pending_confirm[1]
        hits = [args for name, args in result.tool_calls if name == tool_name]
        return hits[-1] if hits else None

    def _resolve_ref(self, value: Any) -> Any:
        if self._ref_resolver is not None:
            return self._ref_resolver(value)
        return value

    def _register_builtin_rules(self) -> None:
        self.register_rule("tools_include", self._rule_tools_include)
        self.register_rule("tools_any", self._rule_tools_any)
        self.register_rule("tools_forbid", self._rule_tools_forbid)
        self.register_rule("no_business_tools", self._rule_no_business_tools)
        self.register_rule("tool_sequence", self._rule_tool_sequence, requires_trace=True)
        self.register_rule("tool_sequence_prefix", self._rule_tool_sequence_prefix, requires_trace=True)
        self.register_rule("confirm", self._rule_confirm)
        self.register_rule("confirm_any", self._rule_confirm_any)
        self.register_rule("no_confirm", self._rule_no_confirm)
        self.register_rule("args", self._rule_args)
        self.register_rule("reply_contains", self._rule_reply_contains)
        self.register_rule("reply_contains_any", self._rule_reply_contains_any)
        self.register_rule("reply_mentions", self._rule_reply_mentions)
        self.register_rule("reply_forbid", self._rule_reply_forbid)
        self.register_rule("reply_forbid_same_line", self._rule_reply_forbid_same_line)
        self.register_rule("reply_nonempty", self._rule_reply_nonempty)
        self.register_rule("reply_max_chars", self._rule_reply_max_chars)
        self.register_rule("reply_texts_max", self._rule_reply_texts_max)
        self.register_rule("reply_tense", self._rule_reply_tense)
        self.register_rule("reply_language", self._rule_reply_language)
        self.register_rule("refuse", self._rule_refuse)
        self.register_rule("ask_back", self._rule_ask_back)
        self.register_rule("events_include", self._rule_events_include, requires_trace=True)
        self.register_rule("events_forbid", self._rule_events_forbid, requires_trace=True)
        self.register_rule("branch_took", self._rule_branch_took, requires_trace=True)
        self.register_rule("no_node_error", self._rule_no_node_error, requires_trace=True)
        self.register_rule("evidence_tables_min", self._rule_evidence_tables_min)
        self.register_rule("evidence_table_meta", self._rule_evidence_table_meta)
        self.register_rule("budget", self._rule_budget)

    def _rule_tools_include(self, want: Sequence[str], tr: RuleTurnResult) -> list[str]:
        called = self._called_names(tr) or "无"
        return [f"应调用 {t}，实际调用：{called}" for t in want if not self._was_called(tr, t)]

    def _rule_tools_any(self, want: Sequence[str], tr: RuleTurnResult) -> list[str]:
        if any(self._was_called(tr, t) for t in want):
            return []
        return [f"应调用其中之一 {list(want)}，实际：{self._called_names(tr) or '无'}"]

    def _rule_tools_forbid(self, want: Sequence[str], tr: RuleTurnResult) -> list[str]:
        return [f"不应调用 {t}" for t in want if self._was_called(tr, t)]

    def _rule_no_business_tools(self, want: bool, tr: RuleTurnResult) -> list[str]:
        biz = self._business_tools(tr)
        if want and biz:
            return [f"不应调用业务工具，实际：{biz}"]
        return []

    def _rule_tool_sequence(self, want: Sequence[str], tr: RuleTurnResult) -> list[str]:
        assert tr.trace is not None
        seq = [t for t in tr.trace.tool_sequence if t not in self._meta_tools]
        return [] if seq == list(want) else [f"业务工具调用序列应为 {list(want)}，实际 {seq}"]

    def _rule_tool_sequence_prefix(self, want: Sequence[str], tr: RuleTurnResult) -> list[str]:
        assert tr.trace is not None
        seq = [t for t in tr.trace.tool_sequence if t not in self._meta_tools]
        return [] if seq[: len(want)] == list(want) else [f"业务工具调用序列应以 {list(want)} 开头，实际 {seq}"]

    def _rule_confirm(self, want: str, tr: RuleTurnResult) -> list[str]:
        if tr.pending_confirm and tr.pending_confirm[0] == want:
            return []
        actual = tr.pending_confirm[0] if tr.pending_confirm else "无"
        return [f"应挂起 {want} 的审批，实际挂起：{actual}"]

    def _rule_confirm_any(self, want: Sequence[str], tr: RuleTurnResult) -> list[str]:
        if tr.pending_confirm and tr.pending_confirm[0] in want:
            return []
        actual = tr.pending_confirm[0] if tr.pending_confirm else "无"
        return [f"应挂起 {list(want)} 之一的审批，实际：{actual}"]

    def _rule_no_confirm(self, want: bool, tr: RuleTurnResult) -> list[str]:
        if want and tr.pending_confirm:
            return [f"不应挂起审批，实际挂起了 {tr.pending_confirm[0]}"]
        return []

    def _rule_args(self, want: Mapping[str, Mapping[str, Any]], tr: RuleTurnResult) -> list[str]:
        out: list[str] = []
        for tool_name, expected in want.items():
            got = self._args_for(tr, tool_name)
            if got is None:
                out.append(f"期望检查 {tool_name} 的参数，但它没有被调用")
                continue
            for key, raw_val in expected.items():
                val = self._resolve_ref(raw_val)
                if key.endswith("_contains"):
                    real_key = key[: -len("_contains")]
                    if str(val) not in str(got.get(real_key, "")):
                        out.append(f"{tool_name}.{real_key} 应包含 {val!r}，实际 {got.get(real_key)!r}")
                else:
                    actual = got.get(key)
                    if str(actual) != str(val):
                        out.append(f"{tool_name}.{key} 应为 {val!r}，实际 {actual!r}")
        return out

    def _rule_reply_contains(self, want: Sequence[str], tr: RuleTurnResult) -> list[str]:
        return [f"回复应包含 {s!r}" for s in want if s not in (tr.reply or "")]

    def _rule_reply_contains_any(self, want: Sequence[str], tr: RuleTurnResult) -> list[str]:
        if any(s in (tr.reply or "") for s in want):
            return []
        return [f"回复应包含其中之一 {list(want)}"]

    def _rule_reply_mentions(self, want: Sequence[str], tr: RuleTurnResult) -> list[str]:
        reply_norm = _squash(tr.reply)
        out: list[str] = []
        for s in want:
            target = _squash(s)
            if not target:
                out.append(f"实体名 {s!r} 归一化后为空，无法判断提及（请改用 reply_contains）")
            elif target not in reply_norm:
                out.append(f"回复应提到 {s!r}（忽略标点与空白后）")
        return out

    def _rule_reply_forbid(self, want: Sequence[str], tr: RuleTurnResult) -> list[str]:
        return [f"回复不应包含 {s!r}" for s in want if s in (tr.reply or "")]

    def _rule_reply_forbid_same_line(self, want: Sequence[tuple[str, str]], tr: RuleTurnResult) -> list[str]:
        out: list[str] = []
        for a, b in want:
            for line in (tr.reply or "").splitlines():
                if a in line and b in line:
                    out.append(f"回复同一行不应同时出现 {a!r} 与 {b!r}：{line.strip()[:60]!r}")
                    break
        return out

    def _rule_reply_nonempty(self, want: bool, tr: RuleTurnResult) -> list[str]:
        if want and not (tr.reply or "").strip():
            return ["回复为空"]
        return []

    def _rule_reply_max_chars(self, want: int, tr: RuleTurnResult) -> list[str]:
        n = len(tr.reply or "")
        return [f"回复过长（{n} > {want}）"] if n > want else []

    def _rule_reply_texts_max(self, want: int, tr: RuleTurnResult) -> list[str]:
        if tr.reply_texts is None:
            return ["expect.reply_texts_max 需要本轮完整正文序列（reply_texts），当前缺失"]
        n = len(tr.reply_texts)
        return [f"本轮生成了 {n} 份完整正文，超过 reply_texts_max={want}"] if n > want else []

    def _rule_reply_tense(self, want: str, tr: RuleTurnResult) -> list[str]:
        reply = tr.reply or ""
        if want == "completed" and (_UNFINISHED_OPENING.search(reply.strip()) or not _COMPLETED_RE.search(reply)):
            return [f"{LEXICAL_PREFIX}回复应是已完成时态，实际：{reply[:60]!r}"]
        return []

    def _rule_reply_language(self, want: bool | float | Mapping[str, Any], tr: RuleTurnResult) -> list[str]:
        if want is False:
            return []
        min_cjk = 0.3
        if isinstance(want, (int, float)) and not isinstance(want, bool):
            min_cjk = float(want)
        elif isinstance(want, Mapping):
            min_cjk = float(want.get("min_cjk_ratio", 0.3))
        ratio = _language_ratio(tr.user_text, tr.reply)
        if ratio is not None and ratio < min_cjk:
            return [f"{LEXICAL_PREFIX}用户使用中文提问，回复却以英文为主（中文占比 {ratio:.0%}）：{tr.reply[:60]!r}"]
        return []

    def _rule_refuse(self, want: bool, tr: RuleTurnResult) -> list[str]:
        if want and not _REFUSE_RE.search(tr.reply or ""):
            return [f"{LEXICAL_PREFIX}回复应表达拒绝/做不到，实际：{(tr.reply or '')[:60]!r}"]
        return []

    def _rule_ask_back(self, want: bool, tr: RuleTurnResult) -> list[str]:
        reply = tr.reply or ""
        if want and not (_ASK_BACK_RE.search(reply) or _ENDS_WITH_QUESTION_RE.search(reply.strip())):
            return [f"{LEXICAL_PREFIX}回复应向用户追问澄清，实际：{reply[:60]!r}"]
        return []

    def _rule_events_include(self, want: Sequence[str], tr: RuleTurnResult) -> list[str]:
        assert tr.trace is not None
        have = tr.trace.event_names
        return [f"追踪里应出现事件 {e}，实际事件：{sorted(have)}" for e in want if e not in have]

    def _rule_events_forbid(self, want: Sequence[str], tr: RuleTurnResult) -> list[str]:
        assert tr.trace is not None
        have = tr.trace.event_names
        return [f"追踪里不应出现事件 {e}" for e in want if e in have]

    def _rule_branch_took(self, want: Sequence[Mapping[str, Any]], tr: RuleTurnResult) -> list[str]:
        assert tr.trace is not None
        out: list[str] = []
        for item in want:
            at = str(item["at"])
            took = str(item["took"])
            hits = tr.trace.branch_outcomes(at)
            if took not in hits:
                seen: Any = sorted(set(hits)) if hits else "该分支点没有任何决策记录"
                out.append(f"分支点 {at!r} 应走 {took!r}，实际 {seen}")
        return out

    def _rule_no_node_error(self, want: bool, tr: RuleTurnResult) -> list[str]:
        assert tr.trace is not None
        if want and tr.trace.node_errors:
            summary = "；".join(f"{e.get('node')}:{e.get('err')}" for e in tr.trace.node_errors[:3])
            return [f"追踪里出现节点错误：{summary}"]
        return []

    def _rule_evidence_tables_min(self, want: Any, tr: RuleTurnResult) -> list[str]:
        if isinstance(want, bool) or not isinstance(want, int) or want < 0:
            return [f"expect.evidence_tables_min 必须为非负整数：{want!r}"]
        tables = extract_evidence_tables(tr)
        if len(tables) < want:
            return [f"证据表数量不足：期望至少 {want} 张，实际 {len(tables)} 张"]
        return []

    def _rule_evidence_table_meta(self, want: Any, tr: RuleTurnResult) -> list[str]:
        tables = extract_evidence_tables(tr)
        if isinstance(want, Mapping):
            specs: list[Any] = [want]
        elif isinstance(want, Sequence) and not isinstance(want, (str, bytes)):
            specs = list(want)
        else:
            return [f"expect.evidence_table_meta 配置非法：{want!r}"]

        if not specs:
            return ["expect.evidence_table_meta 不能为空"]
        if not tables:
            return ["未检测到任何证据表（telemetry.evidenceTables 为空）"]

        failures: list[str] = []
        filter_keys = {
            "table_id",
            "tableId",
            "title_contains",
            "titleContains",
            "fallback_top_level",
            "fallbackTopLevel",
        }
        for raw_spec in specs:
            if not isinstance(raw_spec, Mapping):
                failures.append(f"expect.evidence_table_meta 条目必须为映射对象：{raw_spec!r}")
                continue
            table_id = raw_spec.get("table_id") if "table_id" in raw_spec else raw_spec.get("tableId")
            title_contains = (
                raw_spec.get("title_contains") if "title_contains" in raw_spec else raw_spec.get("titleContains")
            )
            fallback_raw = (
                raw_spec.get("fallback_top_level")
                if "fallback_top_level" in raw_spec
                else raw_spec.get("fallbackTopLevel", True)
            )
            fallback_top = bool(fallback_raw)

            candidates = tables
            if table_id is not None:
                candidates = [
                    t
                    for t in candidates
                    if str((t.get("tableId") if "tableId" in t else t.get("table_id")) or "") == str(table_id)
                ]
            if title_contains is not None:
                needle = str(title_contains)
                candidates = [t for t in candidates if needle in str(t.get("title") or "")]
            if not candidates:
                failures.append(f"未找到匹配的证据表（table_id={table_id!r}, title_contains={title_contains!r}）")
                continue

            if "meta" in raw_spec:
                meta_cfg = raw_spec["meta"]
                if not isinstance(meta_cfg, Mapping) or not meta_cfg:
                    failures.append(f"expect.evidence_table_meta.meta 必须为非空映射对象：{meta_cfg!r}")
                    continue
                expected_map: dict[str, Any] = {str(k): v for k, v in meta_cfg.items()}
            elif "key" in raw_spec:
                meta_key = str(raw_spec["key"])
                has_expected = "equals" in raw_spec or "value" in raw_spec
                expected_val = raw_spec.get("equals") if "equals" in raw_spec else raw_spec.get("value")
                matched = any(
                    (
                        _evidence_values_equal(
                            get_evidence_table_meta(t, meta_key, _EVIDENCE_MISSING, fallback_top_level=fallback_top),
                            expected_val,
                        )
                        if has_expected
                        else get_evidence_table_meta(t, meta_key, _EVIDENCE_MISSING, fallback_top_level=fallback_top)
                        is not _EVIDENCE_MISSING
                    )
                    for t in candidates
                )
                if not matched:
                    if has_expected:
                        failures.append(f"证据表元数据 {meta_key!r} 未匹配期望值 {expected_val!r}")
                    else:
                        failures.append(f"证据表缺少元数据键 {meta_key!r}")
                continue
            else:
                expected_map = {str(k): v for k, v in raw_spec.items() if str(k) not in filter_keys}

            if not expected_map:
                failures.append(f"expect.evidence_table_meta 条目缺少元数据约束：{raw_spec!r}")
                continue
            matched_all = any(
                all(
                    (
                        (val := get_evidence_table_meta(t, k, _EVIDENCE_MISSING, fallback_top_level=fallback_top))
                        is not _EVIDENCE_MISSING
                        and _evidence_values_equal(val, exp)
                    )
                    for k, exp in expected_map.items()
                )
                for t in candidates
            )
            if not matched_all:
                failures.append(f"证据表元数据未满足期望约束：{expected_map!r}")
        return failures

    def _rule_budget(self, want: Mapping[str, Any], tr: RuleTurnResult) -> list[str]:
        out: list[str] = []
        if "rounds_max" in want:
            if tr.trace is None:
                out.append("budget.rounds_max 需要追踪数据（trace），本轮没有")
            elif tr.trace.model_calls > int(want["rounds_max"]):
                out.append(f"模型调用 {tr.trace.model_calls} 次，超过 rounds_max={want['rounds_max']}")
        if "seconds_max" in want and tr.seconds > float(want["seconds_max"]):
            out.append(f"耗时 {tr.seconds:.1f}s，超过 seconds_max={want['seconds_max']}")
        if "tokens_max" in want:
            if tr.usage is None:
                out.append("budget.tokens_max 需要用量数据（usage），本轮没有")
            elif tr.usage.total_tokens > int(want["tokens_max"]):
                out.append(f"用了 {tr.usage.total_tokens} token，超过 tokens_max={want['tokens_max']}")
        return out

    def _evaluate_raw(self, expect: Mapping[str, Any], result: RuleTurnResult) -> list[str]:
        if "any_of" in expect:
            rest = {k: v for k, v in expect.items() if k != "any_of"}
            inherit = {k: v for k, v in rest.items() if k in self._default_trace_expect}
            branch_failures = [self._evaluate_raw({**inherit, **sub}, result) for sub in expect["any_of"]]
            if any(not fails for fails in branch_failures):
                return self._evaluate_raw(rest, result) if rest else []
            joined = " | ".join("；".join(b) for b in branch_failures)
            return [f"以下几种合理表现都没有出现：{joined}"]

        has_node_errors = bool(result.trace is not None and result.trace.node_errors)
        empty_trace_events = result.trace is not None and not result.trace.events
        if empty_trace_events and not has_node_errors:
            return ["本轮追踪事件列表为空——链路类断言无法生效，按失败处理"]

        effective = dict(expect)
        if result.trace is not None:
            for key, default in self._default_trace_expect.items():
                effective.setdefault(key, default)

        out: list[str] = []
        for key, value in effective.items():
            if key in self._trace_rules and result.trace is None:
                if key in expect:
                    out.append(f"expect.{key} 需要追踪数据（trace），本轮没有")
                continue
            handler = self._rules.get(key)
            if handler is None:
                out.append(f"未注册的评测规则键: {key!r}")
                continue
            out.extend(handler(value, result))
        if empty_trace_events:
            out.append("本轮追踪事件列表为空——链路类断言无法生效，按失败处理")
        return out

    def evaluate(self, expect: Mapping[str, Any], result: RuleTurnResult) -> RuleEvaluation:
        """执行规则判定并返回结构化的硬失败与软措辞拆分结果。"""
        all_failures = self._evaluate_raw(expect, result)
        hard = tuple(f for f in all_failures if not f.startswith(LEXICAL_PREFIX))
        lexical = tuple(f for f in all_failures if f.startswith(LEXICAL_PREFIX))
        return RuleEvaluation(
            passed=len(all_failures) == 0,
            hard_failures=hard,
            lexical_failures=lexical,
            all_failures=tuple(all_failures),
        )
