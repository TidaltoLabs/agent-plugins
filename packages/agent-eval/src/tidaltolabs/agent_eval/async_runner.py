"""多轮异步 + HITL 全流程端到端评测引擎（支持进程内 Runtime 与远端 HTTP SSE 双传输）。"""

from __future__ import annotations

import asyncio
import ssl
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from tidaltolabs.agent_core import AgentRuntimeApp, TurnInput

from tidaltolabs.agent_eval._eval_accumulator import _TERMINAL_TASK_STATUSES, EvalRunAccumulator
from tidaltolabs.agent_eval._http_sse import (
    HttpSseSession,
    RichTelemetryBuffer,
    format_url_path,
    normalize_url_path,
    validate_path_template,
)
from tidaltolabs.agent_eval.async_models import (
    ArtifactValidatorProtocol,
    AsyncEvalCase,
    AsyncEvalResult,
    AsyncEvalSuiteReport,
    AsyncEvalTransport,
    CleanupCallbackFn,
    EvalArtifactStorePort,
    EvalJobManagerPort,
    EvalTaskLedgerPort,
    LeakDetectorFn,
    _build_hitl_resolution_from_script,
    _evaluate_common_assertions,
    _run_cleanup_and_leak_check,
    load_async_eval_cases,
)
from tidaltolabs.agent_eval.metrics import percentile_value
from tidaltolabs.agent_eval.runmark import (
    FileRunMarkStore,
    RunMarkStore,
    _resolve_runmark_store,
    deserialize_async_suite_report,
    persist_runmark_to_store,
    serialize_async_suite_report,
    try_resume_from_store,
)


def _build_prelim_result(
    case: AsyncEvalCase,
    acc: EvalRunAccumulator,
    *,
    t0: float,
    turns_executed: int,
    hitl_rounds: int,
    storage_key: str | None,
    artifact_filename: str | None,
    artifact_bytes: bytes | None,
    art_rep: Any,
) -> AsyncEvalResult:
    """从共享归约状态构建初步评测结果（清理检查前）。"""
    return AsyncEvalResult(
        case_id=case.case_id,
        passed=len(acc.failures) == 0,
        latency_ms=int((time.perf_counter() - t0) * 1000),
        turns_executed=turns_executed,
        hitl_rounds=hitl_rounds,
        events=tuple(acc.events),
        response_text=acc.response_text(),
        task_uid=acc.task_uid,
        task_type=acc.task_type,
        task_status=acc.task_status,
        storage_key=storage_key,
        artifact_filename=artifact_filename,
        artifact_bytes=artifact_bytes,
        artifact_validation=art_rep,
        failure_reasons=tuple(acc.failures),
        finish_reason=acc.finish_reason,
        prompt_tokens=acc.prompt_tokens,
        completion_tokens=acc.completion_tokens,
        cached_tokens=acc.cached_tokens,
        telemetry=acc.telemetry,
        tool_calls=tuple(acc.tool_calls),
        tool_results=tuple(acc.tool_results),
        transitions=tuple(acc.transitions),
        user_text=case.turns[0] if case.turns else "",
        llm_calls=acc.effective_llm_calls(),
        case_metadata=dict(case.metadata),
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
        """在进程内驱动多轮对话、HITL 审批与异步任务产物校验及清理。"""
        t0 = time.perf_counter()
        conv_uid = case.conversation_uid or f"conv_{case.case_id}"
        ctx = self._app.create_context(
            user_id=case.user_id,
            username=case.username,
            mode=case.mode,
            conversation_uid=conv_uid,
            turn=TurnInput(message=case.turns[0] if case.turns else "", mode=case.mode, metadata=dict(case.metadata)),
        )
        acc = EvalRunAccumulator()
        rich_buf = RichTelemetryBuffer()
        storage_key: str | None = None
        artifact_filename: str | None = None
        artifact_bytes: bytes | None = None
        turns_executed = 0
        hitl_rounds = 0
        hitl_idx = 0

        async def _consume_one(inp: TurnInput) -> str | None:
            step_names: dict[str, str] = {}
            ignored_steps: set[str] = set()
            pending_id: str | None = None
            async for frame in self._app.run_turn(
                inp,
                user_id=case.user_id,
                username=case.username,
                conversation_uid=conv_uid,
            ):
                hit_id, created = acc.observe_frame(
                    frame,
                    step_names=step_names,
                    ignored_steps=ignored_steps,
                    rich_buf=rich_buf,
                )
                if hit_id is not None:
                    pending_id = hit_id
                if created is not None and self._job_manager is not None:
                    executor = self._app.get_executor(created.task_type)
                    if executor is not None:
                        stashed = await self._app.dispatch_payload_store.pop(created.task_uid)
                        exec_payload = dict(stashed) if stashed is not None else dict(created.summary_payload or {})
                        await self._job_manager.submit(
                            handler=executor,
                            task_type=created.task_type,
                            title=created.title,
                            payload=exec_payload,
                            ctx=ctx,
                            task_uid=created.task_uid,
                            emit_created_event=False,
                        )
            rich_buf.apply_defaults(acc.telemetry)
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

            rec = None
            if acc.task_uid is not None and self._job_manager is not None:
                try:
                    rec = await asyncio.wait_for(
                        self._job_manager.wait_for(acc.task_uid),
                        timeout=max(0.05, float(case.timeout_seconds)),
                    )
                except asyncio.TimeoutError:
                    acc.failures.append(f"ASYNC_TASK_TIMEOUT: {acc.task_uid}")
            elif acc.task_uid is not None and self._task_ledger is not None:
                rec = await self._task_ledger.get_task(acc.task_uid)

            if rec is not None:
                acc.task_status = rec.status
                if rec.artifact is not None:
                    storage_key = rec.artifact.storage_key
                    artifact_filename = rec.artifact.filename
                    if self._artifact_store is not None:
                        _, artifact_bytes = await self._artifact_store.read_bytes(
                            rec.artifact.storage_key,
                            expected_owner_id=str(ctx.user_id),
                        )
        except Exception as exc:
            acc.failures.append(f"异常中断: {type(exc).__name__}: {exc}")

        common_fails, art_rep = _evaluate_common_assertions(
            case,
            events=acc.events,
            response_text=acc.response_text(),
            task_uid=acc.task_uid,
            task_type=acc.task_type,
            task_status=acc.task_status,
            artifact_bytes=artifact_bytes,
        )
        acc.failures.extend(common_fails)
        rich_buf.apply_defaults(acc.telemetry)
        prelim = _build_prelim_result(
            case,
            acc,
            t0=t0,
            turns_executed=turns_executed,
            hitl_rounds=hitl_rounds,
            storage_key=storage_key,
            artifact_filename=artifact_filename,
            artifact_bytes=artifact_bytes,
            art_rep=art_rep,
        )

        async def _default_delete() -> None:
            if storage_key is not None and self._artifact_store is not None:
                await self._artifact_store.delete(storage_key)

        cleanup_ok = await _run_cleanup_and_leak_check(
            cleanup_after=case.cleanup_after,
            target=ctx,
            prelim=prelim,
            cleanup_callback=self._cleanup_callback,
            leak_detector=self._leak_detector,
            failures=acc.failures,
            default_cleanup=_default_delete,
        )
        return AsyncEvalResult(
            **{
                **prelim.__dict__,
                "passed": len(acc.failures) == 0,
                "latency_ms": int((time.perf_counter() - t0) * 1000),
                "failure_reasons": tuple(acc.failures),
                "cleanup_verified": cleanup_ok,
            }
        )


@dataclass(frozen=True, kw_only=True)
class RemoteSseTransportConfig:
    """远端 HTTP SSE 评测传输连接、路径模板、鉴权、轮询与清理回调配置。"""

    stream_path: str = "/runs/stream"
    task_status_path: str = "/tasks/{task_uid}"
    artifact_download_path: str = "/artifacts/{storage_key}"
    headers: Mapping[str, str] | None = None
    http_client: httpx.AsyncClient | None = None
    verify: bool | str | ssl.SSLContext = True
    headers_provider: Callable[[], Awaitable[Mapping[str, str]] | Mapping[str, str]] | None = None
    start_run_path: str | None = None
    stream_run_path: str | None = None
    run_id_extractor: Callable[[Mapping[str, Any]], str] | None = None
    poll_interval_seconds: float = 0.05
    timeout_seconds: float = 60.0
    response_unwrapper: Callable[[Any], Any] | None = None
    cleanup_callback: CleanupCallbackFn | None = None
    leak_detector: LeakDetectorFn | None = None


class RemoteHttpSseEvalTransport:
    """面向远端 FastAPI / HTTP SSE 服务端的跨进程多轮异步评测传输器（支持轮询超时与防泄漏校验）。"""

    def __init__(
        self,
        base_url: str,
        *,
        config: RemoteSseTransportConfig | None = None,
    ) -> None:
        cfg = config or RemoteSseTransportConfig()
        self.config = cfg
        self._base_url = base_url.rstrip("/")
        self._stream_path = normalize_url_path(cfg.stream_path)
        self._task_status_path = cfg.task_status_path
        self._artifact_download_path = cfg.artifact_download_path
        self._verify = cfg.verify
        self._start_run_path = normalize_url_path(cfg.start_run_path) if cfg.start_run_path else None
        self._stream_run_path = normalize_url_path(cfg.stream_run_path) if cfg.stream_run_path else None
        validate_path_template("task_status_path", self._task_status_path, frozenset({"task_uid"}))
        validate_path_template(
            "artifact_download_path",
            self._artifact_download_path,
            frozenset({"storage_key", "artifact_uid", "task_uid"}),
        )
        if self._start_run_path is not None:
            validate_path_template("start_run_path", self._start_run_path, frozenset({"conversation_uid"}))
        if self._stream_run_path is not None:
            validate_path_template(
                "stream_run_path", self._stream_run_path, frozenset({"run_id", "conversation_uid"})
            )
        self._run_id_extractor = cfg.run_id_extractor
        self._session = HttpSseSession(
            base_url,
            headers=cfg.headers,
            headers_provider=cfg.headers_provider,
            http_client=cfg.http_client,
            verify=cfg.verify,
            timeout_seconds=cfg.timeout_seconds,
            response_unwrapper=cfg.response_unwrapper,
        )
        self._poll_interval = max(0.01, float(cfg.poll_interval_seconds))
        self._cleanup_callback = cfg.cleanup_callback
        self._leak_detector = cfg.leak_detector

    @property
    def base_url(self) -> str:
        """远端服务根地址（已去除末尾斜杠）。"""
        return self._base_url

    @property
    def stream_path(self) -> str:
        """单段式 SSE 流式端点路径。"""
        return self._stream_path

    @property
    def start_run_path(self) -> str | None:
        """两段式运行启动端点路径（未启用时为 `None`）。"""
        return self._start_run_path

    @property
    def stream_run_path(self) -> str | None:
        """两段式运行 SSE 订阅端点路径模板（未启用时为 `None`）。"""
        return self._stream_run_path

    @property
    def run_id_extractor(self) -> Callable[[Mapping[str, Any]], str] | None:
        """两段式运行 `run_id` 提取回调。"""
        return self._run_id_extractor

    @property
    def session(self) -> HttpSseSession:
        """底层复用的 HTTP/SSE 会话对象。"""
        return self._session

    async def aclose(self) -> None:
        """释放内部自建的 HTTP 连接池。"""
        await self._session.aclose()

    async def _poll_remote_task(
        self,
        case: AsyncEvalCase,
        acc: EvalRunAccumulator,
    ) -> tuple[str | None, str | None, bytes | None]:
        """轮询远端异步任务状态直至终态并按模板下载产物。"""
        storage_key: str | None = None
        artifact_uid: str | None = None
        artifact_filename: str | None = None
        artifact_bytes: bytes | None = None
        task_uid = acc.task_uid
        if task_uid is None:
            return storage_key, artifact_filename, artifact_bytes

        deadline = time.monotonic() + max(0.05, float(case.timeout_seconds))
        status_url = f"{self._base_url}{format_url_path(self._task_status_path, task_uid=task_uid)}"
        while True:
            st_resp = await self._session.request_with_auth_retry("GET", status_url)
            if st_resp.status_code >= 400:
                acc.failures.append(f"查询任务状态失败: HTTP {st_resp.status_code}")
                break
            st_doc = self._session.unwrap_json(st_resp.json())
            if not isinstance(st_doc, Mapping):
                acc.failures.append("查询任务状态返回格式非法")
                break
            acc.task_status = str(st_doc.get("status") or "")
            if acc.task_status in _TERMINAL_TASK_STATUSES:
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
                acc.failures.append(f"ASYNC_TASK_TIMEOUT: 轮询 {task_uid} 超时")
                break
            await asyncio.sleep(self._poll_interval)

        template_values = {
            "storage_key": storage_key or "",
            "artifact_uid": artifact_uid or "",
            "task_uid": task_uid,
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
            dl_path = format_url_path(self._artifact_download_path, **template_values)
            dl_resp = await self._session.request_with_auth_retry("GET", f"{self._base_url}{dl_path}")
            if dl_resp.status_code >= 400:
                acc.failures.append(f"下载产物失败: HTTP {dl_resp.status_code}")
            else:
                artifact_bytes = dl_resp.content
        elif (storage_key or artifact_uid) and (need_storage or need_artifact_uid):
            acc.failures.append("下载产物模板占位符缺少对应标识（storage_key / artifact_uid）")
        return storage_key, artifact_filename, artifact_bytes

    async def execute_case(self, case: AsyncEvalCase) -> AsyncEvalResult:
        """通过远端 HTTP/SSE 驱动多轮对话、HITL 审批、异步任务轮询及产物体检与清理。"""
        t0 = time.perf_counter()
        acc = EvalRunAccumulator()
        storage_key: str | None = None
        artifact_filename: str | None = None
        artifact_bytes: bytes | None = None
        turns_executed = 0
        hitl_rounds = 0
        hitl_idx = 0
        conv_uid = case.conversation_uid or f"conv_{case.case_id}"
        rich_buf = RichTelemetryBuffer()

        async def _post_sse(body: dict[str, Any]) -> str | None:
            pending_id: str | None = None
            step_names: dict[str, str] = {}
            ignored: set[str] = set()

            stream_method = "POST"
            stream_url = f"{self._base_url}{self._stream_path}"
            stream_json: Mapping[str, Any] | None = body

            if self._start_run_path is not None and self._stream_run_path is not None:
                resolved_url, _err_status, err_msg = await self._session.start_two_stage_run(
                    self._start_run_path,
                    self._stream_run_path,
                    json_body=body,
                    run_id_extractor=self._run_id_extractor,
                    start_params={"conversation_uid": conv_uid},
                    stream_params={"conversation_uid": conv_uid},
                )
                if err_msg is not None or resolved_url is None:
                    acc.failures.append(err_msg or "两段式启动失败")
                    return None
                stream_method = "GET"
                stream_url = resolved_url
                stream_json = None

            def _on_frame(frame: Any) -> None:
                nonlocal pending_id
                hit_id, _ = acc.observe_frame(
                    frame,
                    step_names=step_names,
                    ignored_steps=ignored,
                    rich_buf=rich_buf,
                    track_terminal_task_status=True,
                )
                if hit_id is not None:
                    pending_id = hit_id

            status_code = await self._session.stream_sse(
                stream_method,
                stream_url,
                json_body=stream_json,
                on_frame=_on_frame,
            )
            if status_code >= 400:
                acc.failures.append(f"HTTP 状态异常: {status_code}")
                return None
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

            storage_key, artifact_filename, artifact_bytes = await self._poll_remote_task(case, acc)
        except Exception as exc:
            acc.failures.append(f"远端评测异常: {type(exc).__name__}: {exc}")

        common_fails, art_rep = _evaluate_common_assertions(
            case,
            events=acc.events,
            response_text=acc.response_text(),
            task_uid=acc.task_uid,
            task_type=acc.task_type,
            task_status=acc.task_status,
            artifact_bytes=artifact_bytes,
        )
        acc.failures.extend(common_fails)
        rich_buf.apply_defaults(acc.telemetry)

        prelim = _build_prelim_result(
            case,
            acc,
            t0=t0,
            turns_executed=turns_executed,
            hitl_rounds=hitl_rounds,
            storage_key=storage_key,
            artifact_filename=artifact_filename,
            artifact_bytes=artifact_bytes,
            art_rep=art_rep,
        )

        cleanup_ok = await _run_cleanup_and_leak_check(
            cleanup_after=case.cleanup_after,
            target=conv_uid,
            prelim=prelim,
            cleanup_callback=self._cleanup_callback,
            leak_detector=self._leak_detector,
            failures=acc.failures,
            leak_message="LEAK_DETECTED: 远端清理后仍检测到残留对象",
        )
        return AsyncEvalResult(
            **{
                **prelim.__dict__,
                "passed": len(acc.failures) == 0,
                "latency_ms": int((time.perf_counter() - t0) * 1000),
                "failure_reasons": tuple(acc.failures),
                "cleanup_verified": cleanup_ok,
            }
        )


class AsyncMultiTurnEvalRunner:
    """多轮异步 + HITL 并发黄金评测运行器。"""

    def __init__(
        self,
        transport: AsyncEvalTransport,
        *,
        concurrency: int = 2,
        runmark_store: RunMarkStore | None = None,
    ) -> None:
        self._transport = transport
        self._concurrency = max(1, int(concurrency))
        self._runmark_store = runmark_store
        self.last_runmark_reused: bool = False
        self.last_runmark_reason: str | None = None

    async def run(
        self,
        cases: Sequence[AsyncEvalCase],
        *,
        runmark_path: str | Path | None = None,
        checkpoint_sha256: str | None = None,
        contract_version: str = "1",
        case_inputs_sha256: str | None = None,
        report_cache_path: str | Path | None = None,
        runmark_store: RunMarkStore | None = None,
    ) -> AsyncEvalSuiteReport:
        """并发执行全部多轮异步评测用例并返回聚合报告（支持 `runmark_store` 或 `runmark_path` 双指纹续跑复用）。"""
        eff_store = _resolve_runmark_store(
            runmark_store=runmark_store,
            runmark_path=runmark_path,
            report_cache_path=report_cache_path,
            default_store=self._runmark_store,
        )
        cached_raw, eff_inputs_sha, reason = try_resume_from_store(
            store=eff_store,
            checkpoint_sha256=checkpoint_sha256,
            contract_version=contract_version,
            case_inputs_sha256=case_inputs_sha256,
            cases=cases,
        )
        if cached_raw is not None:
            cached = deserialize_async_suite_report(cached_raw)
            if isinstance(cached, AsyncEvalSuiteReport):
                self.last_runmark_reused = True
                self.last_runmark_reason = None
                return cached
            reason = (
                f"runmark 缓存报告结构无效：{eff_store.report_cache_path}"
                if isinstance(eff_store, FileRunMarkStore)
                else "runmark 缓存报告结构无效"
            )
        self.last_runmark_reused = False
        self.last_runmark_reason = reason

        sem = asyncio.Semaphore(self._concurrency)

        async def _run_one(c: AsyncEvalCase) -> AsyncEvalResult:
            async with sem:
                return await self._transport.execute_case(c)

        results = tuple(await asyncio.gather(*(_run_one(c) for c in cases)))
        total = len(results)
        passed = sum(1 for r in results if r.passed)
        failed = total - passed
        latencies = [r.latency_ms for r in results]
        avg_lat = round(sum(latencies) / total, 2) if total else 0.0
        p95_lat = int(round(percentile_value(latencies, 95))) if total else 0
        total_prompt = sum(r.prompt_tokens for r in results)
        total_cached = sum(r.cached_tokens for r in results)
        cache_pct = round(total_cached / total_prompt * 100.0, 2) if total_prompt > 0 else 0.0

        report = AsyncEvalSuiteReport(
            total=total,
            passed=passed,
            failed=failed,
            pass_rate_pct=round(passed / total * 100.0, 2) if total else 100.0,
            avg_latency_ms=avg_lat,
            p95_latency_ms=p95_lat,
            cache_hit_pct=cache_pct,
            results=results,
        )
        if eff_store is not None and checkpoint_sha256 and eff_inputs_sha:
            persist_runmark_to_store(
                store=eff_store,
                checkpoint_sha256=checkpoint_sha256,
                case_inputs_sha256=eff_inputs_sha,
                contract_version=contract_version,
                payload=serialize_async_suite_report(report),
            )
        return report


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
    "RemoteSseTransportConfig",
    "load_async_eval_cases",
]
