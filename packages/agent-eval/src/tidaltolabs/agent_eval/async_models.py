"""多轮异步评测端口协议、用例/结果数据模型与公共断言辅助函数。"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from tidaltolabs.agent_core import CoreError, HitlResolution
from tidaltolabs.agent_protocol import AsyncTaskRecord

from tidaltolabs.agent_eval.artifacts import ArtifactValidationReport
from tidaltolabs.agent_eval.models import EvalCaseResult, EvalSuiteReport


@runtime_checkable
class EvalJobManagerPort(Protocol):
    """评测传输器所需的异步任务管理器最小端口（零 agent-runtime 硬依赖）。"""

    async def submit(
        self,
        *,
        handler: Any,
        task_type: str,
        title: str,
        payload: dict[str, Any],
        ctx: Any,
        task_uid: str | None = None,
        emit_created_event: bool = True,
    ) -> Any: ...

    async def wait_for(self, task_uid: str) -> AsyncTaskRecord | None: ...


@runtime_checkable
class EvalArtifactStorePort(Protocol):
    """评测传输器所需的产物存储最小端口。"""

    async def read_bytes(
        self, storage_key: str, *, expected_owner_id: str | None = None
    ) -> tuple[Any, bytes]: ...

    async def delete(self, storage_key: str) -> Any: ...


@runtime_checkable
class EvalTaskLedgerPort(Protocol):
    """评测传输器所需的任务账本最小端口。"""

    async def get_task(self, task_uid: str) -> AsyncTaskRecord | None: ...


@runtime_checkable
class ArtifactValidatorProtocol(Protocol):
    """产物体检器最小统一协议。"""

    def validate(self, artifact: bytes | Path | str) -> ArtifactValidationReport: ...


CleanupCallbackFn = Callable[[Any, "AsyncEvalResult"], Any]
LeakDetectorFn = Callable[[Any, "AsyncEvalResult"], bool | str | None | Awaitable[bool | str | None]]


@dataclass(frozen=True)
class AsyncEvalCase:
    """多轮 + 多轮 HITL + 异步任务产物交付黄金评测用例。"""

    case_id: str
    turns: tuple[str, ...]
    mode: str = "default"
    user_id: str | int = "eval_async"
    username: str = "eval_async"
    conversation_uid: str | None = None
    hitl_responses: tuple[dict[str, Any], ...] = ()
    expected_substrings: tuple[str, ...] = ()
    forbidden_substrings: tuple[str, ...] = ()
    expected_events: tuple[str, ...] = ()
    expect_task_kind: str | None = None
    expect_task_status: str | None = "succeeded"
    artifact_validator: ArtifactValidatorProtocol | None = None
    timeout_seconds: float = 30.0
    cleanup_after: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AsyncEvalResult:
    """单个多轮异步评测用例的执行实证报告（支持无损降维转 EvalCaseResult）。"""

    case_id: str
    passed: bool
    latency_ms: int
    turns_executed: int
    hitl_rounds: int
    events: tuple[str, ...]
    response_text: str
    task_uid: str | None = None
    task_type: str | None = None
    task_status: str | None = None
    storage_key: str | None = None
    artifact_filename: str | None = None
    artifact_bytes: bytes | None = None
    artifact_validation: ArtifactValidationReport | None = None
    failure_reasons: tuple[str, ...] = ()
    finish_reason: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    telemetry: dict[str, Any] = field(default_factory=dict)
    tool_calls: tuple[tuple[str, dict[str, Any]], ...] = ()
    tool_results: tuple[tuple[str, str], ...] = ()
    transitions: tuple[dict[str, Any], ...] = ()
    user_text: str = ""
    llm_calls: int = 0
    case_metadata: dict[str, Any] = field(default_factory=dict)
    cleanup_verified: bool | None = None

    def to_eval_case_result(self) -> EvalCaseResult:
        """无损桥接为标准 `EvalCaseResult`，直接复用 `EvalRuleEngine` 与基线对比工具。"""
        return EvalCaseResult(
            case_id=self.case_id,
            passed=self.passed,
            latency_ms=self.latency_ms,
            finish_reason=self.finish_reason,
            events=self.events,
            response_text=self.response_text,
            prompt_tokens=self.prompt_tokens,
            cached_tokens=self.cached_tokens,
            completion_tokens=self.completion_tokens,
            failure_reasons=self.failure_reasons,
            telemetry=dict(self.telemetry),
            user_text=self.user_text,
            tool_calls=self.tool_calls,
            tool_results=self.tool_results,
            transitions=self.transitions,
            llm_calls=self.llm_calls,
            case_metadata=dict(self.case_metadata),
        )


@dataclass(frozen=True)
class AsyncEvalSuiteReport:
    """多轮异步评测套件汇总报告（支持转换为标准 `EvalSuiteReport`）。"""

    total: int
    passed: int
    failed: int
    pass_rate_pct: float
    avg_latency_ms: float
    p95_latency_ms: int
    cache_hit_pct: float
    results: tuple[AsyncEvalResult, ...]

    def to_eval_suite_report(self) -> EvalSuiteReport:
        """转换为标准 `EvalSuiteReport`，可直接输出基线对比与覆盖门禁。"""
        return EvalSuiteReport(
            total=self.total,
            passed=self.passed,
            failed=self.failed,
            pass_rate_pct=self.pass_rate_pct,
            avg_latency_ms=self.avg_latency_ms,
            p95_latency_ms=self.p95_latency_ms,
            cache_hit_pct=self.cache_hit_pct,
            results=tuple(r.to_eval_case_result() for r in self.results),
        )

    def to_dict(self) -> dict[str, Any]:
        """导出为 CamelCase JSON 友好字典结构。"""
        return {
            "total": self.total,
            "passed": self.passed,
            "failed": self.failed,
            "passRatePct": self.pass_rate_pct,
            "avgLatencyMs": self.avg_latency_ms,
            "p95LatencyMs": self.p95_latency_ms,
            "cacheHitPct": self.cache_hit_pct,
            "results": [
                {
                    "caseId": r.case_id,
                    "passed": r.passed,
                    "latencyMs": r.latency_ms,
                    "turnsExecuted": r.turns_executed,
                    "hitlRounds": r.hitl_rounds,
                    "taskUid": r.task_uid,
                    "taskStatus": r.task_status,
                    "artifactFilename": r.artifact_filename,
                    "cleanupVerified": r.cleanup_verified,
                    "failureReasons": list(r.failure_reasons),
                }
                for r in self.results
            ],
        }

    def to_markdown(self) -> str:
        """复用标准套件 Markdown 报告渲染器。"""
        return self.to_eval_suite_report().to_markdown()


class AsyncEvalTransport(Protocol):
    """多轮异步评测传输层抽象接口（进程内 vs 远端 HTTP SSE 统一驱动）。"""

    async def execute_case(self, case: AsyncEvalCase) -> AsyncEvalResult: ...


def _evaluate_common_assertions(
    case: AsyncEvalCase,
    *,
    events: Sequence[str],
    response_text: str,
    task_uid: str | None,
    task_type: str | None,
    task_status: str | None,
    artifact_bytes: bytes | None,
) -> tuple[list[str], ArtifactValidationReport | None]:
    """执行多轮异步用例公共断言（事件、子串、异步任务类型与终态、交付产物体检）。"""
    failures: list[str] = []
    for ev in case.expected_events:
        if ev not in events:
            failures.append(f"缺少预期事件: {ev}")
    for sub in case.expected_substrings:
        if sub not in response_text:
            failures.append(f"响应缺失预期文本: {sub}")
    for forb in case.forbidden_substrings:
        if forb in response_text:
            failures.append(f"响应命中禁止文本: {forb}")
    if case.expect_task_kind is not None:
        if task_uid is None:
            failures.append(f"预期创建异步任务 ({case.expect_task_kind}) 但未捕获 taskUid")
        elif task_type != case.expect_task_kind:
            failures.append(f"异步任务类型不匹配: 期望 {case.expect_task_kind}, 实际 {task_type}")
    if case.expect_task_status is not None and task_uid is not None and task_status != case.expect_task_status:
        failures.append(f"异步任务终态不匹配: 期望 {case.expect_task_status}, 实际 {task_status}")

    art_rep: ArtifactValidationReport | None = None
    if case.artifact_validator is not None:
        if artifact_bytes is None:
            failures.append("配置了产物体检器但未获取到交付产物字节流")
        else:
            art_rep = case.artifact_validator.validate(artifact_bytes)
            if not art_rep.valid:
                for iss in art_rep.issues:
                    if iss.severity == "error":
                        failures.append(f"[{iss.code}] {iss.message}")
    return failures, art_rep


def _build_hitl_resolution_from_script(request_id: str, cfg: Mapping[str, Any]) -> HitlResolution:
    """根据用例脚本配置构造 `HitlResolution` 审批响应对象。"""
    action_raw = str(cfg.get("action") or "confirm")
    action: Any = action_raw if action_raw in {"confirm", "revise", "cancel"} else "confirm"
    approved_raw = cfg.get("approved")
    approved = bool(approved_raw) if isinstance(approved_raw, bool) else (action == "confirm")
    payload = dict(cfg.get("payload") or {}) if isinstance(cfg.get("payload"), Mapping) else {}
    if "values" in cfg and isinstance(cfg["values"], Mapping) and "values" not in payload:
        payload["values"] = dict(cfg["values"])
    sel_id = cfg.get("selectedOptionId") or cfg.get("selected_option_id")
    custom = cfg.get("customInput") if "customInput" in cfg else cfg.get("custom_input")
    return HitlResolution(
        request_id=request_id,
        selected_option_id=str(sel_id) if sel_id is not None else action_raw,
        approved=approved,
        action=action,
        custom_input=str(custom) if custom is not None else None,
        payload=payload,
    )


async def _run_cleanup_and_leak_check(
    *,
    cleanup_after: bool,
    target: Any,
    prelim: AsyncEvalResult,
    cleanup_callback: CleanupCallbackFn | None,
    leak_detector: LeakDetectorFn | None,
    failures: list[str],
    default_cleanup: Callable[[], Awaitable[None]] | None = None,
    leak_message: str = "LEAK_DETECTED: 清理后检测到残留对象或资源泄漏",
) -> bool | None:
    """统一执行清理回调与资源泄漏检测，并返回 `cleanup_verified` 标志。"""
    if not cleanup_after:
        return None
    try:
        if cleanup_callback is not None:
            cb_res = cleanup_callback(target, prelim)
            if inspect.isawaitable(cb_res):
                await cb_res
        elif default_cleanup is not None:
            await default_cleanup()

        if leak_detector is not None:
            leak_res = leak_detector(target, prelim)
            if inspect.isawaitable(leak_res):
                leak_res = await leak_res
            if leak_res is True:
                failures.append(leak_message)
                return False
            if isinstance(leak_res, str) and leak_res.strip():
                failures.append(f"LEAK_DETECTED: {leak_res.strip()}")
                return False
        return True
    except Exception as exc:
        failures.append(f"CLEANUP_ERROR: {type(exc).__name__}: {exc}")
        return False


def load_async_eval_cases(directory: str | Path) -> list[AsyncEvalCase]:
    """从 YAML 目录批量加载多轮异步黄金测试用例（按文件名升序排列）。"""
    try:
        import yaml
    except ImportError as exc:
        raise CoreError(
            "EVAL_DEPENDENCY_MISSING",
            "加载 YAML 评测用例需要 PyYAML（`pyyaml` 为 `tidaltolabs-agent-eval` 必选依赖，请检查安装）。",
            status_code=500,
        ) from exc

    root = Path(directory)
    if not root.is_dir():
        return []
    cases: list[AsyncEvalCase] = []
    files = sorted([*root.glob("*.yaml"), *root.glob("*.yml")])
    for fp in files:
        doc = yaml.safe_load(fp.read_text(encoding="utf-8"))
        if not doc:
            continue
        raw_list = doc if isinstance(doc, list) else (doc.get("cases", [doc]) if isinstance(doc, Mapping) else [])
        for idx, raw in enumerate(raw_list, start=1):
            if not isinstance(raw, Mapping):
                continue
            raw_turns = raw.get("turns")
            if isinstance(raw_turns, Sequence) and not isinstance(raw_turns, (str, bytes)):
                turns = tuple(str(t) for t in raw_turns)
            elif raw.get("prompt"):
                turns = (str(raw["prompt"]),)
            else:
                continue
            raw_hitl = raw.get("hitl_responses") or raw.get("hitlResponses") or ()
            hitl_resps = tuple(dict(r) for r in raw_hitl if isinstance(r, Mapping))
            cases.append(
                AsyncEvalCase(
                    case_id=str(raw.get("case_id") or raw.get("id") or f"{fp.stem}_{idx}"),
                    turns=turns,
                    mode=str(raw.get("mode") or "default"),
                    user_id=raw.get("user_id") or "eval_async",
                    username=str(raw.get("username") or "eval_async"),
                    conversation_uid=str(raw["conversation_uid"]) if raw.get("conversation_uid") else None,
                    hitl_responses=hitl_resps,
                    expected_substrings=tuple(str(x) for x in (raw.get("expected_substrings") or ())),
                    forbidden_substrings=tuple(str(x) for x in (raw.get("forbidden_substrings") or ())),
                    expected_events=tuple(str(x) for x in (raw.get("expected_events") or ())),
                    expect_task_kind=str(raw["expect_task_kind"]) if raw.get("expect_task_kind") else None,
                    expect_task_status=str(raw.get("expect_task_status") or "succeeded"),
                    timeout_seconds=float(raw.get("timeout_seconds") or 30.0),
                    cleanup_after=bool(raw.get("cleanup_after", True)),
                    metadata=dict(raw.get("metadata") or {}) if isinstance(raw.get("metadata"), Mapping) else {},
                )
            )
    return cases


__all__ = [
    "ArtifactValidatorProtocol",
    "AsyncEvalCase",
    "AsyncEvalResult",
    "AsyncEvalSuiteReport",
    "AsyncEvalTransport",
    "CleanupCallbackFn",
    "EvalArtifactStorePort",
    "EvalJobManagerPort",
    "EvalTaskLedgerPort",
    "LeakDetectorFn",
    "load_async_eval_cases",
]
