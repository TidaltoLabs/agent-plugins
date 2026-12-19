"""多轮异步 + HITL 全流程端到端评测引擎（支持进程内 Runtime 与远端 HTTP SSE 双传输）。"""

from __future__ import annotations

import asyncio
import inspect
import ssl
import string
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx
from tidaltolabs.agent_core import AgentRuntimeApp, CoreError, HitlResolution, TurnInput
from tidaltolabs.agent_protocol import (
    AsyncTaskCreatedPayload,
    AsyncTaskRecord,
    AsyncTaskUpdatedPayload,
    ChartArtifactPayload,
    ContentDeltaPayload,
    CustomArtifactPayload,
    DonePayload,
    ErrorPayload,
    EvidenceMetaPayload,
    EvidenceTablePayload,
    HitlRequestEventPayload,
    PhaseChangedPayload,
    StepEndPayload,
    StepStartPayload,
    ThinkingDeltaPayload,
    parse_sse_frame,
)

from tidaltolabs.agent_eval.artifacts import ArtifactValidationReport
from tidaltolabs.agent_eval.runner import EvalCaseResult, EvalSuiteReport


def _validate_path_template(param_name: str, template: str, allowed_fields: frozenset[str]) -> None:
    """在构造期严格校验 URL 路径模板占位符，仅允许白名单裸变量名，拒绝格式说明符/转换标记与语法错误。"""
    formatter = string.Formatter()
    try:
        parsed = list(formatter.parse(template))
    except ValueError as exc:
        raise ValueError(f"{param_name} 路径模板语法非法: {exc}") from exc
    for _literal, field_name, format_spec, conversion in parsed:
        if field_name is None:
            continue
        if format_spec or conversion:
            raise ValueError(
                f"{param_name} 占位符 {{{field_name}}} 不允许使用格式说明符或转换标记"
            )
        if field_name not in allowed_fields:
            allowed = ", ".join(sorted(allowed_fields))
            raise ValueError(
                f"{param_name} 含非法占位符 {{{field_name}}}，仅允许: {allowed}"
            )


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
    action_raw = str(cfg.get("action") or "confirm")
    action: Any = action_raw if action_raw in {"confirm", "revise", "cancel"} else "confirm"
    approved_raw = cfg.get("approved")
    approved = bool(approved_raw) if isinstance(approved_raw, bool) else (action != "cancel")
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


class InProcessRuntimeEvalTransport:
    """基于进程内 `AgentRuntimeApp` + `AsyncJobManager` + `ArtifactStore` 的零网络评测传输器。"""

    def __init__(
        self,
        app: AgentRuntimeApp,
        *,
        job_manager: EvalJobManagerPort | None = None,
        artifact_store: EvalArtifactStorePort | None = None,
        task_ledger: EvalTaskLedgerPort | None = None,
        cleanup_callback: CleanupCallbackFn | None = None,
        leak_detector: LeakDetectorFn | None = None,
    ) -> None:
        self._app = app
        self._job_manager = job_manager
        self._artifact_store = artifact_store
        self._task_ledger = task_ledger
        self._cleanup_callback = cleanup_callback
        self._leak_detector = leak_detector

    async def execute_case(self, case: AsyncEvalCase) -> AsyncEvalResult:
        t0 = time.perf_counter()
        conv_uid = case.conversation_uid or f"conv_{case.case_id}"
        ctx = self._app.create_context(
            user_id=case.user_id,
            username=case.username,
            mode=case.mode,
            conversation_uid=conv_uid,
            turn=TurnInput(message=case.turns[0] if case.turns else "", mode=case.mode, metadata=dict(case.metadata)),
        )
        events: list[str] = []
        chunks: list[str] = []
        tool_calls: list[tuple[str, dict[str, Any]]] = []
        tool_results: list[tuple[str, str]] = []
        transitions: list[dict[str, Any]] = []
        failures: list[str] = []
        telemetry: dict[str, Any] = {}
        finish_reason: str | None = None
        prompt_tokens = 0
        completion_tokens = 0
        cached_tokens = 0
        llm_calls_counted = 0
        task_uid: str | None = None
        task_type: str | None = None
        task_status: str | None = None
        storage_key: str | None = None
        artifact_filename: str | None = None
        artifact_bytes: bytes | None = None
        turns_executed = 0
        hitl_rounds = 0
        hitl_idx = 0

        async def _consume_one(inp: TurnInput) -> str | None:
            nonlocal task_uid, task_type, finish_reason, telemetry
            nonlocal prompt_tokens, completion_tokens, cached_tokens, llm_calls_counted
            step_names: dict[str, str] = {}
            ignored_steps: set[str] = set()
            pending_id: str | None = None
            async for frame in self._app.run_turn(
                inp,
                user_id=case.user_id,
                username=case.username,
                conversation_uid=conv_uid,
            ):
                events.append(frame.event)
                p = frame.payload
                if isinstance(p, ContentDeltaPayload):
                    chunks.append(p.delta)
                elif frame.event == "content_reset":
                    chunks.clear()
                elif isinstance(p, PhaseChangedPayload):
                    transitions.append(p.model_dump(by_alias=True, exclude_none=True))
                    if p.to_phase in {"call_llm", "synthesis"} and not p.is_subagent:
                        llm_calls_counted += 1
                elif isinstance(p, HitlRequestEventPayload):
                    pending_id = p.request_id
                elif isinstance(p, StepStartPayload):
                    if p.hidden:
                        ignored_steps.add(p.step_id)
                    else:
                        step_names[p.step_id] = p.tool_name
                        tool_calls.append((p.tool_name, dict(p.args_summary or {})))
                elif isinstance(p, StepEndPayload):
                    if p.step_id not in ignored_steps:
                        tname = step_names.get(p.step_id, p.step_id)
                        obs = str(p.summary or p.error_code or ("ok" if p.ok else "err"))
                        tool_results.append((tname, obs))
                elif isinstance(p, AsyncTaskCreatedPayload):
                    task_uid = p.task_uid
                    task_type = p.task_type
                    if self._job_manager is not None:
                        executor = self._app.get_executor(p.task_type)
                        if executor is not None:
                            stashed = await self._app.dispatch_payload_store.pop(p.task_uid)
                            exec_payload = dict(stashed) if stashed is not None else dict(p.summary_payload or {})
                            await self._job_manager.submit(
                                handler=executor,
                                task_type=p.task_type,
                                title=p.title,
                                payload=exec_payload,
                                ctx=ctx,
                                task_uid=p.task_uid,
                                emit_created_event=False,
                            )
                elif isinstance(p, ErrorPayload):
                    failures.append(f"[{p.error_code}] {p.message}")
                elif isinstance(p, DonePayload):
                    finish_reason = p.finish_reason
                    telemetry = dict(p.telemetry or {})
                    usage = p.usage if isinstance(p.usage, Mapping) else {}
                    prompt_tokens += int(usage.get("promptTokens") or 0)
                    completion_tokens += int(usage.get("completionTokens") or 0)
                    cached_tokens += int(usage.get("cachedTokens") or 0)
            return pending_id

        try:
            for prompt_msg in case.turns:
                turns_executed += 1
                pending_req = await _consume_one(
                    TurnInput(message=prompt_msg, mode=case.mode, metadata=dict(case.metadata))
                )
                while pending_req is not None and hitl_idx < len(case.hitl_responses):
                    hitl_rounds += 1
                    res_cfg = case.hitl_responses[hitl_idx]
                    hitl_idx += 1
                    resolution = _build_hitl_resolution_from_script(pending_req, res_cfg)
                    pending_req = await _consume_one(
                        TurnInput(
                            message=str(res_cfg.get("message") or ""),
                            mode=case.mode,
                            hitl_resolution=resolution,
                            metadata=dict(case.metadata),
                        )
                    )

            if task_uid is not None and self._job_manager is not None:
                try:
                    rec = await asyncio.wait_for(
                        self._job_manager.wait_for(task_uid),
                        timeout=max(0.05, float(case.timeout_seconds)),
                    )
                except asyncio.TimeoutError:
                    failures.append(f"ASYNC_TASK_TIMEOUT: {task_uid}")
                    rec = None
                if rec is not None:
                    task_status = rec.status
                    if rec.artifact is not None:
                        storage_key = rec.artifact.storage_key
                        artifact_filename = rec.artifact.filename
                        if self._artifact_store is not None:
                            _, artifact_bytes = await self._artifact_store.read_bytes(
                                rec.artifact.storage_key,
                                expected_owner_id=str(ctx.user_id),
                            )
            elif task_uid is not None and self._task_ledger is not None:
                rec = await self._task_ledger.get_task(task_uid)
                if rec is not None:
                    task_status = rec.status
                    if rec.artifact is not None:
                        storage_key = rec.artifact.storage_key
                        artifact_filename = rec.artifact.filename
                        if self._artifact_store is not None:
                            _, artifact_bytes = await self._artifact_store.read_bytes(
                                rec.artifact.storage_key,
                                expected_owner_id=str(ctx.user_id),
                            )
        except Exception as exc:
            failures.append(f"异常中断: {type(exc).__name__}: {exc}")

        response_text = "".join(chunks)
        common_fails, art_rep = _evaluate_common_assertions(
            case,
            events=events,
            response_text=response_text,
            task_uid=task_uid,
            task_type=task_type,
            task_status=task_status,
            artifact_bytes=artifact_bytes,
        )
        failures.extend(common_fails)

        prelim_result = AsyncEvalResult(
            case_id=case.case_id,
            passed=len(failures) == 0,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            turns_executed=turns_executed,
            hitl_rounds=hitl_rounds,
            events=tuple(events),
            response_text=response_text,
            task_uid=task_uid,
            task_type=task_type,
            task_status=task_status,
            storage_key=storage_key,
            artifact_filename=artifact_filename,
            artifact_bytes=artifact_bytes,
            artifact_validation=art_rep,
            failure_reasons=tuple(failures),
            finish_reason=finish_reason,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
            telemetry=telemetry,
            tool_calls=tuple(tool_calls),
            tool_results=tuple(tool_results),
            transitions=tuple(transitions),
            user_text=case.turns[0] if case.turns else "",
            llm_calls=max(llm_calls_counted, int(telemetry.get("llmCalls") or 0)),
            case_metadata=dict(case.metadata),
        )

        cleanup_ok: bool | None = None
        if case.cleanup_after:
            try:
                if self._cleanup_callback is not None:
                    cb_res = self._cleanup_callback(ctx, prelim_result)
                    if inspect.isawaitable(cb_res):
                        await cb_res
                elif storage_key is not None and self._artifact_store is not None:
                    await self._artifact_store.delete(storage_key)

                if self._leak_detector is not None:
                    leak_res = self._leak_detector(ctx, prelim_result)
                    if inspect.isawaitable(leak_res):
                        leak_res = await leak_res
                    if leak_res is True:
                        cleanup_ok = False
                        failures.append("LEAK_DETECTED: 清理后检测到残留对象或资源泄漏")
                    elif isinstance(leak_res, str) and leak_res.strip():
                        cleanup_ok = False
                        failures.append(f"LEAK_DETECTED: {leak_res.strip()}")
                    else:
                        cleanup_ok = True
                else:
                    cleanup_ok = True
            except Exception as exc:
                cleanup_ok = False
                failures.append(f"CLEANUP_ERROR: {type(exc).__name__}: {exc}")

        return AsyncEvalResult(
            case_id=prelim_result.case_id,
            passed=len(failures) == 0,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            turns_executed=turns_executed,
            hitl_rounds=hitl_rounds,
            events=tuple(events),
            response_text=response_text,
            task_uid=task_uid,
            task_type=task_type,
            task_status=task_status,
            storage_key=storage_key,
            artifact_filename=artifact_filename,
            artifact_bytes=artifact_bytes,
            artifact_validation=art_rep,
            failure_reasons=tuple(failures),
            finish_reason=finish_reason,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
            telemetry=telemetry,
            tool_calls=tuple(tool_calls),
            tool_results=tuple(tool_results),
            transitions=tuple(transitions),
            user_text=prelim_result.user_text,
            llm_calls=prelim_result.llm_calls,
            case_metadata=dict(case.metadata),
            cleanup_verified=cleanup_ok,
        )


class RemoteHttpSseEvalTransport:
    """面向远端 FastAPI / HTTP SSE 服务端的跨进程多轮异步评测传输器（支持轮询超时与防泄漏校验）。"""

    def __init__(
        self,
        base_url: str,
        *,
        stream_path: str = "/runs/stream",
        task_status_path: str = "/tasks/{task_uid}",
        artifact_download_path: str = "/artifacts/{storage_key}",
        headers: Mapping[str, str] | None = None,
        http_client: httpx.AsyncClient | None = None,
        verify: bool | str | ssl.SSLContext = True,
        headers_provider: Callable[[], Awaitable[Mapping[str, str]] | Mapping[str, str]] | None = None,
        start_run_path: str | None = None,
        stream_run_path: str | None = None,
        run_id_extractor: Callable[[Mapping[str, Any]], str] | None = None,
        poll_interval_seconds: float = 0.05,
        timeout_seconds: float = 60.0,
        response_unwrapper: Callable[[Any], Any] | None = None,
        cleanup_callback: CleanupCallbackFn | None = None,
        leak_detector: LeakDetectorFn | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._stream_path = stream_path if stream_path.startswith("/") else f"/{stream_path}"
        self._task_status_path = task_status_path
        self._artifact_download_path = artifact_download_path
        self._headers = dict(headers or {})
        self._headers_provider = headers_provider
        self._verify = verify
        self._start_run_path = (
            (start_run_path if start_run_path.startswith("/") else f"/{start_run_path}")
            if start_run_path
            else None
        )
        self._stream_run_path = (
            (stream_run_path if stream_run_path.startswith("/") else f"/{stream_run_path}")
            if stream_run_path
            else None
        )
        _validate_path_template("task_status_path", self._task_status_path, frozenset({"task_uid"}))
        _validate_path_template(
            "artifact_download_path",
            self._artifact_download_path,
            frozenset({"storage_key", "artifact_uid", "task_uid"}),
        )
        if self._start_run_path is not None:
            _validate_path_template(
                "start_run_path", self._start_run_path, frozenset({"conversation_uid"})
            )
        if self._stream_run_path is not None:
            _validate_path_template(
                "stream_run_path", self._stream_run_path, frozenset({"run_id", "conversation_uid"})
            )
        self._run_id_extractor = run_id_extractor
        self._response_unwrapper = response_unwrapper
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=max(0.05, float(timeout_seconds)), verify=verify)
        self._poll_interval = max(0.01, float(poll_interval_seconds))
        self._cleanup_callback = cleanup_callback
        self._leak_detector = leak_detector

    def _unwrap_json(self, doc: Any) -> Any:
        """支持企业网关 `{code, data}` 信封解包（未配置解包器时原样返回）。"""
        if self._response_unwrapper is not None:
            return self._response_unwrapper(doc)
        return doc

    async def _build_headers(self) -> dict[str, str]:
        """合并静态请求头与动态 `headers_provider` 提供的实时鉴权头。"""
        merged = dict(self._headers)
        if self._headers_provider is not None:
            provided = self._headers_provider()
            if inspect.isawaitable(provided):
                provided = await provided
            if provided:
                merged.update({str(k): str(v) for k, v in provided.items()})
        return merged

    async def _request_with_auth_retry(
        self,
        method: str,
        url: str,
        *,
        json_body: Mapping[str, Any] | None = None,
    ) -> httpx.Response:
        """发送非流式请求；若遇 401 且配置了 `headers_provider`，刷新鉴权头后自动重试一次。"""
        headers = await self._build_headers()
        resp = await self._client.request(method, url, json=json_body, headers=headers)
        if resp.status_code == 401 and self._headers_provider is not None:
            headers = await self._build_headers()
            resp = await self._client.request(method, url, json=json_body, headers=headers)
        return resp

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def execute_case(self, case: AsyncEvalCase) -> AsyncEvalResult:
        t0 = time.perf_counter()
        events: list[str] = []
        chunks: list[str] = []
        tool_calls: list[tuple[str, dict[str, Any]]] = []
        tool_results: list[tuple[str, str]] = []
        transitions: list[dict[str, Any]] = []
        failures: list[str] = []
        telemetry: dict[str, Any] = {}
        finish_reason: str | None = None
        prompt_tokens = 0
        completion_tokens = 0
        cached_tokens = 0
        llm_calls_counted = 0
        task_uid: str | None = None
        task_type: str | None = None
        task_status: str | None = None
        storage_key: str | None = None
        artifact_filename: str | None = None
        artifact_bytes: bytes | None = None
        turns_executed = 0
        hitl_rounds = 0
        hitl_idx = 0
        conv_uid = case.conversation_uid or f"conv_{case.case_id}"
        artifact_uid: str | None = None
        captured_charts: list[dict[str, Any]] = []
        captured_artifacts: list[dict[str, Any]] = []
        captured_tables: list[dict[str, Any]] = []
        captured_evidence_meta: dict[str, Any] = {}
        thinking_chunks: list[str] = []

        async def _post_sse(body: dict[str, Any]) -> str | None:
            nonlocal task_uid, task_type, finish_reason, telemetry
            nonlocal prompt_tokens, completion_tokens, cached_tokens, llm_calls_counted
            pending_id: str | None = None
            step_names: dict[str, str] = {}
            ignored: set[str] = set()

            stream_method = "POST"
            stream_url = f"{self._base_url}{self._stream_path}"
            stream_json: Mapping[str, Any] | None = body

            if self._start_run_path is not None and self._stream_run_path is not None:
                start_path = self._start_run_path.format(conversation_uid=conv_uid)
                start_url = f"{self._base_url}{start_path}"
                start_resp = await self._request_with_auth_retry("POST", start_url, json_body=body)
                if start_resp.status_code >= 400:
                    failures.append(f"HTTP 状态异常: {start_resp.status_code}")
                    return None
                start_doc = self._unwrap_json(start_resp.json())
                if not isinstance(start_doc, Mapping):
                    failures.append("两段式启动端点返回格式非法")
                    return None
                raw_id = (
                    self._run_id_extractor(start_doc)
                    if self._run_id_extractor is not None
                    else (start_doc.get("runId") or start_doc.get("run_id"))
                )
                extracted_id = "" if raw_id is None else str(raw_id).strip()
                if not extracted_id:
                    failures.append("两段式启动端点未返回有效的 run_id")
                    return None
                suffix = self._stream_run_path.format(
                    run_id=extracted_id,
                    conversation_uid=conv_uid,
                )
                stream_method = "GET"
                stream_url = f"{self._base_url}{suffix}"
                stream_json = None

            def _consume(raw_block: str) -> None:
                nonlocal pending_id, task_uid, task_type, task_status, finish_reason, telemetry
                nonlocal prompt_tokens, completion_tokens, cached_tokens, llm_calls_counted
                if raw_block.startswith(":"):
                    return
                frame = parse_sse_frame(raw_block)
                events.append(frame.event)
                p = frame.payload
                if isinstance(p, ContentDeltaPayload):
                    chunks.append(p.delta)
                elif frame.event == "content_reset":
                    chunks.clear()
                elif isinstance(p, PhaseChangedPayload):
                    transitions.append(p.model_dump(by_alias=True, exclude_none=True))
                    if p.to_phase in {"call_llm", "synthesis"} and not p.is_subagent:
                        llm_calls_counted += 1
                elif isinstance(p, HitlRequestEventPayload):
                    pending_id = p.request_id
                elif isinstance(p, StepStartPayload):
                    if p.hidden:
                        ignored.add(p.step_id)
                    else:
                        step_names[p.step_id] = p.tool_name
                        tool_calls.append((p.tool_name, dict(p.args_summary or {})))
                elif isinstance(p, StepEndPayload):
                    if p.step_id not in ignored:
                        tool_results.append(
                            (step_names.get(p.step_id, p.step_id), str(p.summary or p.error_code or "ok"))
                        )
                elif isinstance(p, ThinkingDeltaPayload):
                    thinking_chunks.append(p.delta)
                elif isinstance(p, ChartArtifactPayload):
                    captured_charts.append(p.model_dump(by_alias=True, exclude_none=True))
                elif isinstance(p, CustomArtifactPayload):
                    captured_artifacts.append(p.model_dump(by_alias=True, exclude_none=True))
                elif isinstance(p, EvidenceTablePayload):
                    captured_tables.append(p.model_dump(by_alias=True, exclude_none=True))
                elif isinstance(p, EvidenceMetaPayload):
                    captured_evidence_meta.update(p.model_dump(by_alias=True, exclude_none=True))
                elif isinstance(p, AsyncTaskCreatedPayload):
                    task_uid = p.task_uid
                    task_type = p.task_type
                elif isinstance(p, AsyncTaskUpdatedPayload):
                    if p.task_uid == task_uid and p.status in {
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        "expired",
                    }:
                        task_status = p.status
                elif isinstance(p, ErrorPayload):
                    failures.append(f"[{p.error_code}] {p.message}")
                elif isinstance(p, DonePayload):
                    finish_reason = p.finish_reason
                    telemetry = dict(p.telemetry or {})
                    usage = p.usage if isinstance(p.usage, Mapping) else {}
                    prompt_tokens += int(usage.get("promptTokens") or 0)
                    completion_tokens += int(usage.get("completionTokens") or 0)
                    cached_tokens += int(usage.get("cachedTokens") or 0)

            max_attempts = 2 if self._headers_provider is not None else 1
            for attempt in range(max_attempts):
                req_headers = await self._build_headers()
                stream_kwargs: dict[str, Any] = {"headers": req_headers}
                if stream_json is not None:
                    stream_kwargs["json"] = stream_json
                async with self._client.stream(stream_method, stream_url, **stream_kwargs) as resp:
                    if resp.status_code == 401 and self._headers_provider is not None and attempt == 0:
                        continue
                    if resp.status_code >= 400:
                        failures.append(f"HTTP 状态异常: {resp.status_code}")
                        return None
                    block_lines: list[str] = []
                    async for raw_ln in resp.aiter_lines():
                        ln = raw_ln.rstrip("\r")
                        if ln.startswith(":"):
                            continue
                        if ln == "":
                            if block_lines:
                                _consume("\n".join(block_lines) + "\n\n")
                                block_lines.clear()
                        else:
                            block_lines.append(ln)
                    if block_lines:
                        _consume("\n".join(block_lines) + "\n\n")
                    break
            return pending_id

        try:
            for msg in case.turns:
                turns_executed += 1
                pending_req = await _post_sse(
                    {
                        "message": msg,
                        "mode": case.mode,
                        "conversationUid": conv_uid,
                        "metadata": dict(case.metadata),
                    }
                )
                while pending_req is not None and hitl_idx < len(case.hitl_responses):
                    hitl_rounds += 1
                    res_cfg = case.hitl_responses[hitl_idx]
                    hitl_idx += 1
                    resolution = _build_hitl_resolution_from_script(pending_req, res_cfg)
                    pending_req = await _post_sse(
                        {
                            "message": str(res_cfg.get("message") or ""),
                            "mode": case.mode,
                            "conversationUid": conv_uid,
                            "hitlResolution": {
                                "requestId": resolution.request_id,
                                "selectedOptionId": resolution.selected_option_id,
                                "approved": resolution.approved,
                                "action": resolution.action,
                                "customInput": resolution.custom_input,
                                "payload": dict(resolution.payload),
                            },
                        }
                    )

            if task_uid is not None:
                deadline = time.monotonic() + max(0.05, float(case.timeout_seconds))
                status_url = f"{self._base_url}{self._task_status_path.format(task_uid=task_uid)}"
                while True:
                    st_resp = await self._request_with_auth_retry("GET", status_url)
                    if st_resp.status_code >= 400:
                        failures.append(f"查询任务状态失败: HTTP {st_resp.status_code}")
                        break
                    st_doc = self._unwrap_json(st_resp.json())
                    if not isinstance(st_doc, Mapping):
                        failures.append("查询任务状态返回格式非法")
                        break
                    task_status = str(st_doc.get("status") or "")
                    if task_status in {"succeeded", "failed", "cancelled", "interrupted", "expired"}:
                        art = st_doc.get("artifact")
                        if isinstance(art, Mapping):
                            raw_sk = art.get("storageKey") if "storageKey" in art else art.get("storage_key")
                            storage_key = str(raw_sk) if raw_sk else None
                            raw_au = art.get("artifactUid") if "artifactUid" in art else art.get("artifact_uid")
                            artifact_uid = str(raw_au) if raw_au else None
                            raw_fn = art.get("filename")
                            artifact_filename = str(raw_fn) if raw_fn else None
                        break
                    if time.monotonic() >= deadline:
                        failures.append(f"ASYNC_TASK_TIMEOUT: 轮询 {task_uid} 超时")
                        break
                    await asyncio.sleep(self._poll_interval)

                template_values = {
                    "storage_key": storage_key or "",
                    "artifact_uid": artifact_uid or "",
                    "task_uid": task_uid or "",
                }
                need_storage = "{storage_key}" in self._artifact_download_path
                need_artifact_uid = "{artifact_uid}" in self._artifact_download_path
                need_task_uid = "{task_uid}" in self._artifact_download_path
                can_download = (
                    (not need_storage or bool(storage_key))
                    and (not need_artifact_uid or bool(artifact_uid))
                    and (not need_task_uid or bool(task_uid))
                    and (bool(storage_key) or bool(artifact_uid) or (need_task_uid and bool(task_uid)))
                )
                if can_download:
                    dl_path = self._artifact_download_path.format(**template_values)
                    dl_url = f"{self._base_url}{dl_path}"
                    dl_resp = await self._request_with_auth_retry("GET", dl_url)
                    if dl_resp.status_code >= 400:
                        failures.append(f"下载产物失败: HTTP {dl_resp.status_code}")
                    else:
                        artifact_bytes = dl_resp.content
                elif (storage_key or artifact_uid) and (need_storage or need_artifact_uid):
                    failures.append("下载产物模板占位符缺少对应标识（storage_key / artifact_uid）")
        except Exception as exc:
            failures.append(f"远端评测异常: {type(exc).__name__}: {exc}")

        response_text = "".join(chunks)
        common_fails, art_rep = _evaluate_common_assertions(
            case,
            events=events,
            response_text=response_text,
            task_uid=task_uid,
            task_type=task_type,
            task_status=task_status,
            artifact_bytes=artifact_bytes,
        )
        failures.extend(common_fails)

        if captured_charts:
            telemetry.setdefault("charts", captured_charts)
        if captured_artifacts:
            telemetry.setdefault("customArtifacts", captured_artifacts)
        if captured_tables:
            telemetry.setdefault("evidenceTables", captured_tables)
        if captured_evidence_meta:
            telemetry.setdefault("evidenceMeta", captured_evidence_meta)
        if thinking_chunks:
            telemetry.setdefault("thinkingText", "".join(thinking_chunks))

        prelim = AsyncEvalResult(
            case_id=case.case_id,
            passed=len(failures) == 0,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            turns_executed=turns_executed,
            hitl_rounds=hitl_rounds,
            events=tuple(events),
            response_text=response_text,
            task_uid=task_uid,
            task_type=task_type,
            task_status=task_status,
            storage_key=storage_key,
            artifact_filename=artifact_filename,
            artifact_bytes=artifact_bytes,
            artifact_validation=art_rep,
            failure_reasons=tuple(failures),
            finish_reason=finish_reason,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
            telemetry=telemetry,
            tool_calls=tuple(tool_calls),
            tool_results=tuple(tool_results),
            transitions=tuple(transitions),
            user_text=case.turns[0] if case.turns else "",
            llm_calls=max(llm_calls_counted, int(telemetry.get("llmCalls") or 0)),
            case_metadata=dict(case.metadata),
        )

        cleanup_ok: bool | None = None
        if case.cleanup_after:
            try:
                if self._cleanup_callback is not None:
                    cb_res = self._cleanup_callback(conv_uid, prelim)
                    if inspect.isawaitable(cb_res):
                        await cb_res
                if self._leak_detector is not None:
                    leak_res = self._leak_detector(conv_uid, prelim)
                    if inspect.isawaitable(leak_res):
                        leak_res = await leak_res
                    if leak_res is True:
                        cleanup_ok = False
                        failures.append("LEAK_DETECTED: 远端清理后仍检测到残留对象")
                    elif isinstance(leak_res, str) and leak_res.strip():
                        cleanup_ok = False
                        failures.append(f"LEAK_DETECTED: {leak_res.strip()}")
                    else:
                        cleanup_ok = True
                else:
                    cleanup_ok = True
            except Exception as exc:
                cleanup_ok = False
                failures.append(f"CLEANUP_ERROR: {type(exc).__name__}: {exc}")

        return AsyncEvalResult(
            case_id=prelim.case_id,
            passed=len(failures) == 0,
            latency_ms=int((time.perf_counter() - t0) * 1000),
            turns_executed=turns_executed,
            hitl_rounds=hitl_rounds,
            events=tuple(events),
            response_text=response_text,
            task_uid=task_uid,
            task_type=task_type,
            task_status=task_status,
            storage_key=storage_key,
            artifact_filename=artifact_filename,
            artifact_bytes=artifact_bytes,
            artifact_validation=art_rep,
            failure_reasons=tuple(failures),
            finish_reason=finish_reason,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
            telemetry=telemetry,
            tool_calls=tuple(tool_calls),
            tool_results=tuple(tool_results),
            transitions=tuple(transitions),
            user_text=prelim.user_text,
            llm_calls=prelim.llm_calls,
            case_metadata=dict(case.metadata),
            cleanup_verified=cleanup_ok,
        )


class AsyncMultiTurnEvalRunner:
    """多轮异步 + HITL 并发黄金评测运行器。"""

    def __init__(self, transport: AsyncEvalTransport, *, concurrency: int = 2) -> None:
        self._transport = transport
        self._concurrency = max(1, int(concurrency))

    async def run(self, cases: Sequence[AsyncEvalCase]) -> AsyncEvalSuiteReport:
        sem = asyncio.Semaphore(self._concurrency)

        async def _run_one(c: AsyncEvalCase) -> AsyncEvalResult:
            async with sem:
                return await self._transport.execute_case(c)

        results = tuple(await asyncio.gather(*(_run_one(c) for c in cases)))
        total = len(results)
        passed = sum(1 for r in results if r.passed)
        failed = total - passed
        latencies = sorted(r.latency_ms for r in results)
        avg_lat = round(sum(latencies) / total, 2) if total else 0.0
        p95_idx = min(total - 1, max(0, int(total * 0.95) - 1)) if total else 0
        p95_lat = latencies[p95_idx] if latencies else 0
        total_prompt = sum(r.prompt_tokens for r in results)
        total_cached = sum(r.cached_tokens for r in results)
        cache_pct = round(total_cached / total_prompt * 100.0, 2) if total_prompt > 0 else 0.0

        return AsyncEvalSuiteReport(
            total=total,
            passed=passed,
            failed=failed,
            pass_rate_pct=round(passed / total * 100.0, 2) if total else 100.0,
            avg_latency_ms=avg_lat,
            p95_latency_ms=p95_lat,
            cache_hit_pct=cache_pct,
            results=results,
        )


def load_async_eval_cases(directory: str | Path) -> list[AsyncEvalCase]:
    """从 YAML 目录批量加载多轮异步黄金测试用例（按文件名升序排列）。"""
    try:
        import yaml
    except ImportError as exc:
        raise CoreError(
            "EVAL_DEPENDENCY_MISSING",
            "加载 YAML 评测用例需要 pyyaml，请执行 `pip install tidaltolabs-agent-plugins[eval]`。",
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
    "AsyncMultiTurnEvalRunner",
    "CleanupCallbackFn",
    "InProcessRuntimeEvalTransport",
    "LeakDetectorFn",
    "RemoteHttpSseEvalTransport",
    "load_async_eval_cases",
]