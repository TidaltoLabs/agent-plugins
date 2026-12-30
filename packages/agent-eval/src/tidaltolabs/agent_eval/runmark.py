"""双指纹原子完成标记（RunMark）：支持续跑复用判定、可读诊断与原子持久化。"""

from __future__ import annotations

import copy
import errno
import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

RUNMARK_SCHEMA_VERSION = 1


def compute_sha256_text(text: str) -> str:
    """计算 UTF-8 文本的 SHA-256 十六进制指纹。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_file_sha256(path: str | Path) -> str:
    """分块计算文件内容的 SHA-256 十六进制指纹。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_for_hash(value: Any) -> Any:
    """将用例对象（dataclass / Mapping / Sequence / 基础值）归一化为可稳定序列化的 JSON 结构。"""
    if is_dataclass(value) and not isinstance(value, type):
        return _normalize_for_hash(asdict(value))
    if isinstance(value, Mapping):
        return {str(k): _normalize_for_hash(v) for k, v in sorted(value.items(), key=lambda item: str(item[0]))}
    if isinstance(value, (list, tuple)):
        return [_normalize_for_hash(item) for item in value]
    if isinstance(value, (set, frozenset)):
        normalized = [_normalize_for_hash(item) for item in value]
        return sorted(normalized, key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    # 非 JSON 原语（如可调用 validator）仅取稳定类型名，避免内存地址导致指纹抖动
    return f"<{type(value).__module__}.{type(value).__qualname__}>"


def compute_case_inputs_sha256(cases: Sequence[Any]) -> str:
    """计算评测用例集合的确定性输入指纹（与传入对象内存地址无关）。"""
    payload = [_normalize_for_hash(c) for c in cases]
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _reject_symlink_path(target: Path) -> None:
    """拒绝符号链接目标文件及非系统根级符号链接父目录（兼顾 macOS `/tmp`、`/var`）。"""
    if target.is_symlink():
        raise OSError(errno.ELOOP, f"拒绝访问符号链接路径：{target}", str(target))
    cur = target.parent
    while cur != cur.parent and not cur.exists() and not cur.is_symlink():
        cur = cur.parent
    if cur.is_symlink() and not (cur.is_absolute() and cur.parent == Path(cur.anchor)):
        raise OSError(errno.ELOOP, f"拒绝通过符号链接目录访问：{cur}", str(cur))


def _read_regular_text(path: Path) -> str:
    """安全读取普通 UTF-8 文本文件（防软链与非普通文件阻塞）。"""
    _reject_symlink_path(path)
    flags = os.O_RDONLY | (os.O_NOFOLLOW if hasattr(os, "O_NOFOLLOW") else 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"目标不是普通文件：{path}")
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        return fh.read()


def atomic_write_json(path: str | Path, data: Mapping[str, Any], *, indent: int = 2) -> Path:
    """通过防软链校验与同目录 `mkstemp` + `fsync` + `os.replace` 原子写入 UTF-8 JSON 文件。"""
    target = Path(path)
    _reject_symlink_path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink_path(target)
    rendered = json.dumps(dict(data), ensure_ascii=False, indent=indent) + "\n"
    tmp_path: Path | None = None
    try:
        fd, raw_tmp = tempfile.mkstemp(
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(raw_tmp)
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        _reject_symlink_path(target)
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return target


@dataclass(frozen=True)
class RunMark:
    """评测完成双指纹标记（同时绑定检查点内容指纹、用例输入指纹与工具契约版本号）。"""

    checkpoint_sha256: str
    case_inputs_sha256: str
    contract_version: str
    completed_at: str = ""
    suite: str = ""
    schema_version: int = RUNMARK_SCHEMA_VERSION
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.completed_at:
            ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            object.__setattr__(self, "completed_at", ts)
        if not isinstance(self.extra, dict):
            object.__setattr__(self, "extra", dict(self.extra))

    def to_dict(self) -> dict[str, Any]:
        """导出为可原子落盘的 JSON 字典。"""
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "checkpoint_sha256": self.checkpoint_sha256,
            "case_inputs_sha256": self.case_inputs_sha256,
            "contract_version": self.contract_version,
            "completed_at": self.completed_at,
        }
        if self.suite:
            out["suite"] = self.suite
        if self.extra:
            out["extra"] = dict(self.extra)
        return out

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> RunMark:
        """从字典恢复 `RunMark` 并校验必需字段完整性。"""
        required = ("checkpoint_sha256", "case_inputs_sha256", "contract_version")
        missing = [k for k in required if not isinstance(raw.get(k), str) or not str(raw.get(k)).strip()]
        if missing:
            raise ValueError(f"runmark 缺少必需字段: {', '.join(missing)}")
        raw_extra = raw.get("extra")
        extra_map = dict(raw_extra) if isinstance(raw_extra, Mapping) else {}
        return cls(
            checkpoint_sha256=str(raw["checkpoint_sha256"]),
            case_inputs_sha256=str(raw["case_inputs_sha256"]),
            contract_version=str(raw["contract_version"]),
            completed_at=str(raw.get("completed_at") or ""),
            suite=str(raw.get("suite") or ""),
            schema_version=int(raw.get("schema_version") or RUNMARK_SCHEMA_VERSION),
            extra=extra_map,
        )

    def why_not(
        self,
        *,
        checkpoint_sha256: str,
        case_inputs_sha256: str,
        contract_version: str,
    ) -> str | None:
        """返回无法复用的可读中文诊断原因；若完全匹配可复用则返回 `None`。"""
        reasons: list[str] = []
        if self.schema_version != RUNMARK_SCHEMA_VERSION:
            reasons.append(
                f"schema_version 不匹配（记录={self.schema_version}，期望={RUNMARK_SCHEMA_VERSION}）"
            )
        if self.checkpoint_sha256 != checkpoint_sha256:
            reasons.append(
                f"checkpoint_sha256 已变化（记录={self.checkpoint_sha256[:12]}，"
                f"当前={checkpoint_sha256[:12]}）"
            )
        if self.case_inputs_sha256 != case_inputs_sha256:
            reasons.append(
                f"case_inputs_sha256 已变化（记录={self.case_inputs_sha256[:12]}，"
                f"当前={case_inputs_sha256[:12]}）"
            )
        if self.contract_version != contract_version:
            reasons.append(
                f"contract_version 不匹配（记录={self.contract_version!r}，"
                f"当前={contract_version!r}）"
            )
        return "；".join(reasons) if reasons else None

    def is_reusable(
        self,
        *,
        checkpoint_sha256: str,
        case_inputs_sha256: str,
        contract_version: str,
    ) -> bool:
        """判断当前完成标记是否与给定双指纹和工具契约版本严格一致。"""
        return (
            self.why_not(
                checkpoint_sha256=checkpoint_sha256,
                case_inputs_sha256=case_inputs_sha256,
                contract_version=contract_version,
            )
            is None
        )


@runtime_checkable
class RunMarkStore(Protocol):
    """评测双指纹完成标记与缓存报告的存储无关窄端口。"""

    def load_runmark(self) -> RunMark | None:
        """读取完成标记；不存在或内容损坏时返回 `None`。"""
        ...

    def save_runmark(self, mark: RunMark) -> None:
        """持久化完成标记。"""
        ...

    def load_report(self) -> dict[str, Any] | None:
        """读取缓存报告字典；不存在或内容损坏时返回 `None`。"""
        ...

    def save_report(self, payload: Mapping[str, Any]) -> None:
        """持久化缓存报告字典。"""
        ...


class FileRunMarkStore:
    """基于本地文件的 `RunMarkStore` 实现（防软链 + `mkstemp` + `fsync` + `os.replace`）。"""

    def __init__(
        self,
        runmark_path: str | Path,
        report_cache_path: str | Path | None = None,
    ) -> None:
        self._runmark_path = Path(runmark_path)
        self._report_cache_path = (
            Path(report_cache_path)
            if report_cache_path is not None
            else default_report_cache_path(self._runmark_path)
        )

    @property
    def runmark_path(self) -> Path:
        """返回完成标记文件路径。"""
        return self._runmark_path

    @property
    def report_cache_path(self) -> Path:
        """返回缓存报告文件路径。"""
        return self._report_cache_path

    def _load_json_dict(self, path: Path) -> dict[str, Any] | None:
        """安全读取 JSON 对象文件；不存在或损坏返回 `None`，命中软链抛出 `OSError`。"""
        try:
            text = _read_regular_text(path)
        except FileNotFoundError:
            return None
        except IsADirectoryError:
            return None
        try:
            raw = json.loads(text)
        except (ValueError, TypeError):
            return None
        return dict(raw) if isinstance(raw, Mapping) else None

    def load_runmark(self) -> RunMark | None:
        """读取并解析 `RunMark`；不存在或损坏返回 `None`，命中软链抛出 `OSError`。"""
        raw = self._load_json_dict(self._runmark_path)
        if raw is None:
            return None
        try:
            return RunMark.from_dict(raw)
        except (ValueError, TypeError):
            return None

    def save_runmark(self, mark: RunMark) -> None:
        """原子写入完成标记（拒绝符号链接目标与非系统根级符号链接目录）。"""
        atomic_write_json(self._runmark_path, mark.to_dict())

    def load_report(self) -> dict[str, Any] | None:
        """读取缓存报告 JSON；不存在或损坏返回 `None`，命中软链抛出 `OSError`。"""
        return self._load_json_dict(self._report_cache_path)

    def save_report(self, payload: Mapping[str, Any]) -> None:
        """原子写入缓存报告 JSON（拒绝符号链接目标与非系统根级符号链接目录）。"""
        atomic_write_json(self._report_cache_path, payload)


class InMemoryRunMarkStore:
    """纯内存 `RunMarkStore` 实现（读写深拷贝隔离，零磁盘 IO）。"""

    def __init__(self) -> None:
        self._mark: RunMark | None = None
        self._report: dict[str, Any] | None = None

    def load_runmark(self) -> RunMark | None:
        """返回完成标记的深拷贝快照；尚未保存时返回 `None`。"""
        if self._mark is None:
            return None
        return copy.deepcopy(self._mark)

    def save_runmark(self, mark: RunMark) -> None:
        """深拷贝保存完成标记，避免调用方后续修改 `extra` 污染内部状态。"""
        self._mark = copy.deepcopy(mark)

    def load_report(self) -> dict[str, Any] | None:
        """返回缓存报告字典的深拷贝副本；尚未保存时返回 `None`。"""
        if self._report is None:
            return None
        return copy.deepcopy(self._report)

    def save_report(self, payload: Mapping[str, Any]) -> None:
        """深拷贝保存缓存报告字典，避免与调用方共享可变嵌套对象。"""
        self._report = copy.deepcopy(dict(payload))


def _resolve_runmark_store(
    *,
    runmark_store: RunMarkStore | None,
    runmark_path: str | Path | None,
    report_cache_path: str | Path | None,
    default_store: RunMarkStore | None = None,
) -> RunMarkStore | None:
    """按调用级 `runmark_store` > 调用级 `runmark_path` > 默认 `default_store` 解析存储适配器。"""
    if runmark_store is not None:
        return runmark_store
    if runmark_path is not None:
        return FileRunMarkStore(runmark_path, report_cache_path=report_cache_path)
    return default_store


def write_runmark(path: str | Path, mark: RunMark) -> Path:
    """将 `RunMark` 通过防软链校验 + `mkstemp` + `os.replace` 原子写入目标路径。"""
    return atomic_write_json(path, mark.to_dict())


def read_runmark(path: str | Path) -> RunMark | None:
    """读取并解析 `RunMark`；文件不存在、损坏或命中软链时返回 `None`。"""
    try:
        return FileRunMarkStore(path).load_runmark()
    except (OSError, ValueError, TypeError):
        return None


def check_runmark_reusable(
    path: str | Path,
    *,
    checkpoint_sha256: str,
    case_inputs_sha256: str,
    contract_version: str,
) -> tuple[bool, str | None]:
    """检查磁盘上的 `runmark` 是否可复用，并返回 `(可复用标志, 不可复用诊断)`。"""
    target = Path(path)
    try:
        _reject_symlink_path(target)
        if not target.is_file():
            return False, f"runmark 文件不存在：{target}"
        raw = json.loads(_read_regular_text(target))
        if not isinstance(raw, Mapping):
            return False, f"runmark 格式非法（期望 JSON 对象）：{target}"
        mark = RunMark.from_dict(raw)
    except (OSError, ValueError, TypeError) as exc:
        return False, f"runmark 读取或解析失败（{type(exc).__name__}）：{exc}"
    reason = mark.why_not(
        checkpoint_sha256=checkpoint_sha256,
        case_inputs_sha256=case_inputs_sha256,
        contract_version=contract_version,
    )
    return (reason is None), reason


def default_report_cache_path(runmark_path: str | Path) -> Path:
    """返回与 `runmark_path` 相邻的默认报告缓存文件路径。"""
    p = Path(runmark_path)
    return p.parent / f"{p.name}.report.json"


def load_cached_json(path: Path) -> Mapping[str, Any] | None:
    """读取 JSON 对象缓存；文件不存在、解析失败或命中软链时返回 `None`。"""
    try:
        raw = json.loads(_read_regular_text(path))
        return raw if isinstance(raw, Mapping) else None
    except (OSError, ValueError, TypeError):
        return None


def try_resume_from_store(
    *,
    store: RunMarkStore | None,
    checkpoint_sha256: str | None,
    contract_version: str,
    case_inputs_sha256: str | None,
    cases: Sequence[Any],
) -> tuple[Mapping[str, Any] | None, str | None, str | None]:
    """通过 `RunMarkStore` 执行双指纹续跑检查，返回 `(缓存报告, 有效inputs_sha, 未复用原因)`。"""
    if store is None:
        return None, None, None
    if not checkpoint_sha256:
        raise ValueError("启用 runmark_store 或 runmark_path 时必须提供 checkpoint_sha256")
    eff_inputs_sha = case_inputs_sha256 or compute_case_inputs_sha256(cases)
    try:
        mark = store.load_runmark()
    except (OSError, ValueError, TypeError) as exc:
        return None, eff_inputs_sha, f"runmark 读取或解析失败（{type(exc).__name__}）：{exc}"
    if mark is None:
        return None, eff_inputs_sha, "runmark 不存在或格式无效"
    reason = mark.why_not(
        checkpoint_sha256=checkpoint_sha256,
        case_inputs_sha256=eff_inputs_sha,
        contract_version=contract_version,
    )
    if reason is not None:
        return None, eff_inputs_sha, reason
    try:
        cached = store.load_report()
    except (OSError, ValueError, TypeError) as exc:
        return None, eff_inputs_sha, f"runmark 缓存报告读取失败（{type(exc).__name__}）：{exc}"
    if cached is not None:
        return cached, eff_inputs_sha, None
    return None, eff_inputs_sha, "runmark 可复用但缓存报告缺失或损坏"


def persist_runmark_to_store(
    *,
    store: RunMarkStore,
    checkpoint_sha256: str,
    case_inputs_sha256: str,
    contract_version: str,
    payload: Mapping[str, Any],
    suite: str = "",
) -> None:
    """先写入缓存报告，再写入双指纹完成标记（避免缓存半写状态被标记为已完成）。"""
    store.save_report(payload)
    store.save_runmark(
        RunMark(
            checkpoint_sha256=checkpoint_sha256,
            case_inputs_sha256=case_inputs_sha256,
            contract_version=contract_version,
            suite=suite,
        )
    )


def try_resume_from_runmark(
    *,
    runmark_path: str | Path | None,
    checkpoint_sha256: str | None,
    contract_version: str,
    case_inputs_sha256: str | None,
    report_cache_path: str | Path | None,
    cases: Sequence[Any],
) -> tuple[Mapping[str, Any] | None, str | None, Path | None, str | None]:
    """统一执行双指纹续跑检查（委托 `FileRunMarkStore`），返回 `(缓存JSON, 有效inputs_sha, 缓存路径, 未复用原因)`。"""
    if runmark_path is None:
        return None, None, None, None
    if not checkpoint_sha256:
        raise ValueError("启用 runmark_path 时必须提供 checkpoint_sha256")
    store = FileRunMarkStore(runmark_path, report_cache_path=report_cache_path)
    eff_cache_path = store.report_cache_path
    cached, eff_inputs_sha, reason = try_resume_from_store(
        store=store,
        checkpoint_sha256=checkpoint_sha256,
        contract_version=contract_version,
        case_inputs_sha256=case_inputs_sha256,
        cases=cases,
    )
    if cached is None and reason == "runmark 不存在或格式无效":
        _, detailed_reason = check_runmark_reusable(
            runmark_path,
            checkpoint_sha256=checkpoint_sha256,
            case_inputs_sha256=eff_inputs_sha or compute_case_inputs_sha256(cases),
            contract_version=contract_version,
        )
        reason = detailed_reason or reason
    elif cached is None and reason == "runmark 可复用但缓存报告缺失或损坏":
        reason = f"runmark 可复用但缓存报告缺失或损坏：{eff_cache_path}"
    return cached, eff_inputs_sha, eff_cache_path, reason


def persist_runmark_with_cache(
    *,
    runmark_path: str | Path,
    checkpoint_sha256: str,
    case_inputs_sha256: str,
    contract_version: str,
    report_cache_path: Path,
    payload: Mapping[str, Any],
) -> None:
    """先原子写入报告缓存，再原子写入双指纹完成标记（委托 `FileRunMarkStore`）。"""
    store = FileRunMarkStore(runmark_path, report_cache_path=report_cache_path)
    persist_runmark_to_store(
        store=store,
        checkpoint_sha256=checkpoint_sha256,
        case_inputs_sha256=case_inputs_sha256,
        contract_version=contract_version,
        payload=payload,
    )


def serialize_eval_suite_report(report: Any) -> dict[str, Any]:
    """无损序列化 `EvalSuiteReport` 供双指纹 `runmark` 续跑复用。"""
    return {
        "total": report.total,
        "passed": report.passed,
        "failed": report.failed,
        "pass_rate_pct": report.pass_rate_pct,
        "avg_latency_ms": report.avg_latency_ms,
        "p95_latency_ms": report.p95_latency_ms,
        "cache_hit_pct": report.cache_hit_pct,
        "results": [
            {
                "case_id": r.case_id,
                "passed": r.passed,
                "latency_ms": r.latency_ms,
                "finish_reason": r.finish_reason,
                "events": list(r.events),
                "response_text": r.response_text,
                "prompt_tokens": r.prompt_tokens,
                "cached_tokens": r.cached_tokens,
                "failure_reasons": list(r.failure_reasons),
                "telemetry": dict(r.telemetry),
                "user_text": r.user_text,
                "tool_calls": [[n, dict(a)] for n, a in r.tool_calls],
                "tool_results": [[n, s] for n, s in r.tool_results],
                "completion_tokens": r.completion_tokens,
                "case_metadata": dict(r.case_metadata),
                "pending_confirm": (
                    [r.pending_confirm[0], dict(r.pending_confirm[1])]
                    if r.pending_confirm is not None
                    else None
                ),
                "trace_events": [dict(e) for e in r.trace_events],
                "transitions": [dict(t) for t in r.transitions],
                "llm_calls": r.llm_calls,
                "node_errors": [dict(e) for e in r.node_errors],
            }
            for r in report.results
        ],
    }


def deserialize_eval_suite_report(raw: Mapping[str, Any]) -> Any | None:
    """从字典缓存恢复 `EvalSuiteReport`（惰性导入避免循环依赖）。"""
    from tidaltolabs.agent_eval.models import EvalCaseResult, EvalSuiteReport

    try:
        results: list[EvalCaseResult] = []
        for item in raw.get("results", ()):
            if not isinstance(item, Mapping):
                return None
            raw_pc = item.get("pending_confirm")
            pc: tuple[str, dict[str, Any]] | None = None
            if isinstance(raw_pc, Sequence) and len(raw_pc) == 2 and isinstance(raw_pc[1], Mapping):
                pc = (str(raw_pc[0]), dict(raw_pc[1]))
            results.append(
                EvalCaseResult(
                    case_id=str(item["case_id"]),
                    passed=bool(item["passed"]),
                    latency_ms=int(item["latency_ms"]),
                    finish_reason=item.get("finish_reason"),
                    events=tuple(str(x) for x in item.get("events", ())),
                    response_text=str(item.get("response_text", "")),
                    prompt_tokens=int(item.get("prompt_tokens", 0)),
                    cached_tokens=int(item.get("cached_tokens", 0)),
                    failure_reasons=tuple(str(x) for x in item.get("failure_reasons", ())),
                    telemetry=dict(item.get("telemetry") or {}),
                    user_text=str(item.get("user_text", "")),
                    tool_calls=tuple((str(tc[0]), dict(tc[1])) for tc in item.get("tool_calls", ())),
                    tool_results=tuple((str(tr[0]), str(tr[1])) for tr in item.get("tool_results", ())),
                    completion_tokens=int(item.get("completion_tokens", 0)),
                    case_metadata=dict(item.get("case_metadata") or {}),
                    pending_confirm=pc,
                    trace_events=tuple(dict(e) for e in item.get("trace_events", ())),
                    transitions=tuple(dict(t) for t in item.get("transitions", ())),
                    llm_calls=int(item.get("llm_calls", 0)),
                    node_errors=tuple(dict(e) for e in item.get("node_errors", ())),
                )
            )
        return EvalSuiteReport(
            total=int(raw["total"]),
            passed=int(raw["passed"]),
            failed=int(raw["failed"]),
            pass_rate_pct=float(raw["pass_rate_pct"]),
            avg_latency_ms=float(raw["avg_latency_ms"]),
            p95_latency_ms=int(raw["p95_latency_ms"]),
            cache_hit_pct=float(raw["cache_hit_pct"]),
            results=tuple(results),
        )
    except (ValueError, KeyError, TypeError):
        return None


def serialize_async_suite_report(report: Any) -> dict[str, Any]:
    """序列化 `AsyncEvalSuiteReport` 供双指纹 `runmark` 续跑复用（省略二进制字节）。"""
    return {
        "total": report.total,
        "passed": report.passed,
        "failed": report.failed,
        "pass_rate_pct": report.pass_rate_pct,
        "avg_latency_ms": report.avg_latency_ms,
        "p95_latency_ms": report.p95_latency_ms,
        "cache_hit_pct": report.cache_hit_pct,
        "results": [
            {
                "case_id": r.case_id,
                "passed": r.passed,
                "latency_ms": r.latency_ms,
                "turns_executed": r.turns_executed,
                "hitl_rounds": r.hitl_rounds,
                "events": list(r.events),
                "response_text": r.response_text,
                "task_uid": r.task_uid,
                "task_type": r.task_type,
                "task_status": r.task_status,
                "storage_key": r.storage_key,
                "artifact_filename": r.artifact_filename,
                "failure_reasons": list(r.failure_reasons),
                "finish_reason": r.finish_reason,
                "prompt_tokens": r.prompt_tokens,
                "completion_tokens": r.completion_tokens,
                "cached_tokens": r.cached_tokens,
                "telemetry": dict(r.telemetry),
                "tool_calls": [[n, dict(a)] for n, a in r.tool_calls],
                "tool_results": [[n, s] for n, s in r.tool_results],
                "transitions": [dict(t) for t in r.transitions],
                "user_text": r.user_text,
                "llm_calls": r.llm_calls,
                "case_metadata": dict(r.case_metadata),
                "cleanup_verified": r.cleanup_verified,
            }
            for r in report.results
        ],
    }


def deserialize_async_suite_report(raw: Mapping[str, Any]) -> Any | None:
    """从字典缓存恢复 `AsyncEvalSuiteReport`（惰性导入避免循环依赖）。"""
    from tidaltolabs.agent_eval.async_models import AsyncEvalResult, AsyncEvalSuiteReport

    try:
        results: list[AsyncEvalResult] = []
        for item in raw.get("results", ()):
            if not isinstance(item, Mapping):
                return None
            results.append(
                AsyncEvalResult(
                    case_id=str(item["case_id"]),
                    passed=bool(item["passed"]),
                    latency_ms=int(item["latency_ms"]),
                    turns_executed=int(item["turns_executed"]),
                    hitl_rounds=int(item["hitl_rounds"]),
                    events=tuple(str(x) for x in item.get("events", ())),
                    response_text=str(item.get("response_text", "")),
                    task_uid=item.get("task_uid"),
                    task_type=item.get("task_type"),
                    task_status=item.get("task_status"),
                    storage_key=item.get("storage_key"),
                    artifact_filename=item.get("artifact_filename"),
                    failure_reasons=tuple(str(x) for x in item.get("failure_reasons", ())),
                    finish_reason=item.get("finish_reason"),
                    prompt_tokens=int(item.get("prompt_tokens", 0)),
                    completion_tokens=int(item.get("completion_tokens", 0)),
                    cached_tokens=int(item.get("cached_tokens", 0)),
                    telemetry=dict(item.get("telemetry") or {}),
                    tool_calls=tuple((str(tc[0]), dict(tc[1])) for tc in item.get("tool_calls", ())),
                    tool_results=tuple((str(tr[0]), str(tr[1])) for tr in item.get("tool_results", ())),
                    transitions=tuple(dict(t) for t in item.get("transitions", ())),
                    user_text=str(item.get("user_text", "")),
                    llm_calls=int(item.get("llm_calls", 0)),
                    case_metadata=dict(item.get("case_metadata") or {}),
                    cleanup_verified=item.get("cleanup_verified"),
                )
            )
        return AsyncEvalSuiteReport(
            total=int(raw["total"]),
            passed=int(raw["passed"]),
            failed=int(raw["failed"]),
            pass_rate_pct=float(raw["pass_rate_pct"]),
            avg_latency_ms=float(raw["avg_latency_ms"]),
            p95_latency_ms=int(raw["p95_latency_ms"]),
            cache_hit_pct=float(raw["cache_hit_pct"]),
            results=tuple(results),
        )
    except (ValueError, KeyError, TypeError):
        return None


__all__ = [
    "RUNMARK_SCHEMA_VERSION",
    "FileRunMarkStore",
    "InMemoryRunMarkStore",
    "RunMark",
    "RunMarkStore",
    "atomic_write_json",
    "check_runmark_reusable",
    "compute_case_inputs_sha256",
    "compute_file_sha256",
    "compute_sha256_text",
    "default_report_cache_path",
    "persist_runmark_to_store",
    "read_runmark",
    "try_resume_from_store",
    "write_runmark",
]
