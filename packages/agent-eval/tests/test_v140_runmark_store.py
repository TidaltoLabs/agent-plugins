"""v1.4.0 单测：`RunMarkStore` 窄端口、纯内存零磁盘续跑、防软链原子写与向后兼容性。"""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from tidaltolabs.agent_protocol import ContentDeltaPayload, DonePayload, SseEventFrame

from tidaltolabs.agent_eval import (
    AsyncEvalCase,
    AsyncEvalResult,
    AsyncMultiTurnEvalRunner,
    EvalCase,
    FileRunMarkStore,
    GoldenEvalRunner,
    InMemoryRunMarkStore,
    RemoteEvalConfig,
    RemoteSseEvalRunner,
    RunMark,
    RunMarkStore,
    atomic_write_json,
    check_runmark_reusable,
    compute_case_inputs_sha256,
    compute_sha256_text,
    persist_runmark_to_store,
    read_runmark,
    try_resume_from_store,
)
from tidaltolabs.agent_eval.runmark import (
    load_cached_json,
    persist_runmark_with_cache,
    try_resume_from_runmark,
)


class _FakeKernel:
    """最小化 Kernel 桩（仅提供监听注册/卸载空操作）。"""

    def add_transition_listener(self, _listener: Any) -> None:
        return None

    def remove_transition_listener(self, _listener: Any) -> None:
        return None


class _FakeApp:
    """最小化进程内 App 桩（计数真实执行次数）。"""

    def __init__(self, counter: dict[str, int]) -> None:
        self.kernel = _FakeKernel()
        self._counter = counter

    async def run_turn(self, *_args: Any, **_kwargs: Any) -> AsyncIterator[SseEventFrame]:
        self._counter["app"] += 1
        yield SseEventFrame(seq=1, event="content_delta", payload=ContentDeltaPayload(seq=1, delta="ok"))
        yield SseEventFrame(seq=2, event="done", payload=DonePayload(seq=2, finish_reason="stop"))


class _FakeSseSession:
    """最小化远端 HTTP SSE 会话桩。"""

    def __init__(self, counter: dict[str, int]) -> None:
        self._counter = counter

    async def stream_sse(
        self,
        _method: str,
        _url: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        on_frame: Any,
    ) -> int:
        _ = json_body
        self._counter["remote"] += 1
        on_frame(SseEventFrame(seq=1, event="content_delta", payload=ContentDeltaPayload(seq=1, delta="ok")))
        on_frame(SseEventFrame(seq=2, event="done", payload=DonePayload(seq=2, finish_reason="stop")))
        return 200


class _FakeRemoteTransport:
    """最小化远端传输容器桩（供 `RemoteSseEvalRunner` 注入）。"""

    def __init__(self, counter: dict[str, int]) -> None:
        self._base_url = "https://eval.example.invalid"
        self._stream_path = "/runs/stream"
        self._start_run_path = None
        self._stream_run_path = None
        self._run_id_extractor = None
        self._session = _FakeSseSession(counter)

    async def aclose(self) -> None:
        return None


class _FakeAsyncTransport:
    """最小化异步多轮传输桩。"""

    def __init__(self, counter: dict[str, int]) -> None:
        self._counter = counter

    async def execute_case(self, case: AsyncEvalCase) -> AsyncEvalResult:
        self._counter["async"] += 1
        return AsyncEvalResult(
            case_id=case.case_id,
            passed=True,
            latency_ms=3,
            turns_executed=1,
            hitl_rounds=0,
            events=("done",),
            response_text="ok",
        )


def test_protocol_and_in_memory_deepcopy_isolation(tmp_path: Path) -> None:
    """验证 `RunMarkStore` 运行时协议判定与 `InMemoryRunMarkStore` 深拷贝隔离。"""
    mem = InMemoryRunMarkStore()
    fs = FileRunMarkStore(tmp_path / "m.runmark.json")
    assert isinstance(mem, RunMarkStore)
    assert isinstance(fs, RunMarkStore)
    assert not isinstance(object(), RunMarkStore)
    assert mem.load_runmark() is None
    assert mem.load_report() is None

    extra: dict[str, Any] = {"tags": ["a", "b"]}
    mark = RunMark(
        checkpoint_sha256="c1",
        case_inputs_sha256="i1",
        contract_version="1.4",
        suite="golden",
        extra=extra,
    )
    mem.save_runmark(mark)
    extra["tags"].append("mutated_after_save")

    loaded_mark = mem.load_runmark()
    assert loaded_mark is not None
    assert loaded_mark.extra == {"tags": ["a", "b"]}
    loaded_mark.extra["tags"].append("mutated_after_load")
    loaded_mark_again = mem.load_runmark()
    assert loaded_mark_again is not None
    assert loaded_mark_again.extra == {"tags": ["a", "b"]}

    payload: dict[str, Any] = {"total": 1, "nested": {"items": [1, 2]}}
    mem.save_report(payload)
    payload["nested"]["items"].append(99)

    loaded_report = mem.load_report()
    assert loaded_report == {"total": 1, "nested": {"items": [1, 2]}}
    assert loaded_report is not None
    loaded_report["nested"]["items"].append(100)
    assert mem.load_report() == {"total": 1, "nested": {"items": [1, 2]}}


def test_persist_order_and_try_resume_from_store_diagnostics() -> None:
    """验证先写报告后写标记顺序、失败不落标记以及各类未复用诊断。"""
    events: list[str] = []

    class _RecordingStore:
        def __init__(self, *, fail_report: bool = False) -> None:
            self._mark: RunMark | None = None
            self._report: dict[str, Any] | None = None
            self._fail_report = fail_report

        def load_runmark(self) -> RunMark | None:
            return self._mark

        def save_runmark(self, mark: RunMark) -> None:
            events.append("save_runmark")
            self._mark = mark

        def load_report(self) -> dict[str, Any] | None:
            return dict(self._report) if self._report is not None else None

        def save_report(self, payload: Mapping[str, Any]) -> None:
            events.append("save_report")
            if self._fail_report:
                raise RuntimeError("report write failed")
            self._report = dict(payload)

    cases = [EvalCase(case_id="c1", prompt="hi")]
    ckpt = compute_sha256_text("ckpt-1")
    inp_sha = compute_case_inputs_sha256(cases)

    # 报告写失败时绝不写入完成标记
    failing_store = _RecordingStore(fail_report=True)
    with pytest.raises(RuntimeError, match="report write failed"):
        persist_runmark_to_store(
            store=failing_store,
            checkpoint_sha256=ckpt,
            case_inputs_sha256=inp_sha,
            contract_version="1.4",
            payload={"total": 1},
        )
    assert failing_store.load_runmark() is None
    assert events == ["save_report"]

    # 正常写入必须先写报告再写标记
    events.clear()
    ok_store = _RecordingStore()
    persist_runmark_to_store(
        store=ok_store,
        checkpoint_sha256=ckpt,
        case_inputs_sha256=inp_sha,
        contract_version="1.4",
        payload={"total": 1},
        suite="s1",
    )
    assert events == ["save_report", "save_runmark"]
    cached, eff_sha, reason = try_resume_from_store(
        store=ok_store,
        checkpoint_sha256=ckpt,
        contract_version="1.4",
        case_inputs_sha256=None,
        cases=cases,
    )
    assert cached == {"total": 1} and eff_sha == inp_sha and reason is None
    saved = ok_store.load_runmark()
    assert saved is not None and saved.suite == "s1"

    # 标记存在但报告缺失时给出明确诊断
    missing_report_store = InMemoryRunMarkStore()
    missing_report_store.save_runmark(
        RunMark(checkpoint_sha256=ckpt, case_inputs_sha256=inp_sha, contract_version="1.4")
    )
    cached_m, _, reason_m = try_resume_from_store(
        store=missing_report_store,
        checkpoint_sha256=ckpt,
        contract_version="1.4",
        case_inputs_sha256=inp_sha,
        cases=cases,
    )
    assert cached_m is None and reason_m is not None and "缓存报告缺失" in reason_m

    # store=None 直接透传空结果且不要求 checkpoint_sha256
    assert try_resume_from_store(
        store=None,
        checkpoint_sha256=None,
        contract_version="1.4",
        case_inputs_sha256=None,
        cases=cases,
    ) == (None, None, None)

    # 启用 store 但缺 checkpoint_sha256 必须硬报错
    with pytest.raises(ValueError, match="checkpoint_sha256"):
        try_resume_from_store(
            store=ok_store,
            checkpoint_sha256=None,
            contract_version="1.4",
            case_inputs_sha256=None,
            cases=cases,
        )


@pytest.mark.asyncio
async def test_in_memory_zero_disk_resume_and_drift_rebuild(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证三类运行器均支持 `InMemoryRunMarkStore` 零磁盘续跑与三维度漂移重跑。"""
    import tidaltolabs.agent_eval.runmark as rm_mod

    def _forbid_disk_write(*_args: Any, **_kwargs: Any) -> Path:
        raise AssertionError("纯内存续跑严禁触碰磁盘写入")

    monkeypatch.setattr(rm_mod, "atomic_write_json", _forbid_disk_write)
    counts = {"app": 0, "remote": 0, "async": 0}
    ckpt_a = compute_sha256_text("ckpt-a")
    ckpt_b = compute_sha256_text("ckpt-b")
    cases = [EvalCase(case_id="m1", prompt="查库存", expected_substrings=("ok",))]
    cases_changed = [EvalCase(case_id="m1", prompt="查毛利", expected_substrings=("ok",))]

    # 1) GoldenEvalRunner：方法级注入 + 优先级高于未传入的 runmark_path（且不落盘）
    golden_store = InMemoryRunMarkStore()
    golden_runner = GoldenEvalRunner(_FakeApp(counts))  # type: ignore[arg-type]
    fake_path = tmp_path / "should_not_exist.runmark.json"
    with pytest.raises(ValueError, match="checkpoint_sha256"):
        await golden_runner.run(cases, runmark_store=golden_store)

    r1 = await golden_runner.run(
        cases,
        runmark_path=fake_path,
        runmark_store=golden_store,
        checkpoint_sha256=ckpt_a,
        contract_version="1.0",
    )
    assert r1.passed == 1 and counts["app"] == 1 and not golden_runner.last_runmark_reused
    assert not fake_path.exists()

    r2 = await golden_runner.run(
        cases,
        runmark_path=fake_path,
        runmark_store=golden_store,
        checkpoint_sha256=ckpt_a,
        contract_version="1.0",
    )
    assert r2.passed == 1 and counts["app"] == 1 and golden_runner.last_runmark_reused
    assert golden_runner.last_runmark_reason is None

    # checkpoint_sha256 漂移触发重建
    await golden_runner.run(cases, runmark_store=golden_store, checkpoint_sha256=ckpt_b, contract_version="1.0")
    assert counts["app"] == 2 and not golden_runner.last_runmark_reused
    assert golden_runner.last_runmark_reason is not None and "checkpoint_sha256" in golden_runner.last_runmark_reason

    # case_inputs_sha256（cases 变更）漂移触发重建
    await golden_runner.run(cases_changed, runmark_store=golden_store, checkpoint_sha256=ckpt_b, contract_version="1.0")
    assert counts["app"] == 3 and not golden_runner.last_runmark_reused
    assert golden_runner.last_runmark_reason is not None and "case_inputs_sha256" in golden_runner.last_runmark_reason

    # contract_version 漂移触发重建
    await golden_runner.run(cases_changed, runmark_store=golden_store, checkpoint_sha256=ckpt_b, contract_version="2.0")
    assert counts["app"] == 4 and not golden_runner.last_runmark_reused
    assert golden_runner.last_runmark_reason is not None and "contract_version" in golden_runner.last_runmark_reason

    # 损坏内存缓存报告时安全回退重跑且提示无效结构
    golden_store.save_report({"total": "bad-int"})
    await golden_runner.run(cases_changed, runmark_store=golden_store, checkpoint_sha256=ckpt_b, contract_version="2.0")
    assert counts["app"] == 5 and not golden_runner.last_runmark_reused
    assert golden_runner.last_runmark_reason == "runmark 缓存报告结构无效"

    # 2) RemoteSseEvalRunner：通过 RemoteEvalConfig 预注入默认 runmark_store
    remote_store = InMemoryRunMarkStore()
    remote_runner = RemoteSseEvalRunner(
        transport=_FakeRemoteTransport(counts),  # type: ignore[arg-type]
        config=RemoteEvalConfig(runmark_store=remote_store),
    )
    rr1 = await remote_runner.run(cases, checkpoint_sha256=ckpt_a, contract_version="1.0")
    rr2 = await remote_runner.run(cases, checkpoint_sha256=ckpt_a, contract_version="1.0")
    assert rr1.passed == 1 and rr2.passed == 1 and counts["remote"] == 1 and remote_runner.last_runmark_reused

    # 3) AsyncMultiTurnEvalRunner：构造级默认 runmark_store + 方法级覆盖
    async_default_store = InMemoryRunMarkStore()
    async_runner = AsyncMultiTurnEvalRunner(_FakeAsyncTransport(counts), runmark_store=async_default_store)
    a_cases = [AsyncEvalCase(case_id="a1", turns=("开始",))]
    ar1 = await async_runner.run(a_cases, checkpoint_sha256=ckpt_a, contract_version="1.0")
    ar2 = await async_runner.run(a_cases, checkpoint_sha256=ckpt_a, contract_version="1.0")
    assert ar1.passed == 1 and ar2.passed == 1 and counts["async"] == 1 and async_runner.last_runmark_reused

    async_override_store = InMemoryRunMarkStore()
    await async_runner.run(
        a_cases,
        runmark_store=async_override_store,
        checkpoint_sha256=ckpt_a,
        contract_version="1.0",
    )
    assert counts["async"] == 2 and not async_runner.last_runmark_reused
    assert list(tmp_path.iterdir()) == []


def test_file_runmark_store_atomic_and_legacy_helpers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 `FileRunMarkStore` 原子写入、无临时残留、失败清理以及旧辅助函数 100% 兼容。"""
    mark_path = tmp_path / "nested" / "eval.runmark.json"
    cache_path = tmp_path / "nested" / "custom.report.json"
    store = FileRunMarkStore(mark_path, report_cache_path=cache_path)
    assert store.runmark_path == mark_path
    assert store.report_cache_path == cache_path
    assert store.load_runmark() is None
    assert store.load_report() is None

    cases = [EvalCase(case_id="f1", prompt="hello")]
    ckpt = compute_sha256_text("ckpt-file")
    inp_sha = compute_case_inputs_sha256(cases)
    persist_runmark_with_cache(
        runmark_path=mark_path,
        checkpoint_sha256=ckpt,
        case_inputs_sha256=inp_sha,
        contract_version="1.0",
        report_cache_path=cache_path,
        payload={"total": 2, "ok": True},
    )
    assert list(mark_path.parent.glob("*.tmp")) == []
    assert store.load_report() == {"total": 2, "ok": True}
    loaded_mark = store.load_runmark()
    assert loaded_mark is not None and loaded_mark.is_reusable(
        checkpoint_sha256=ckpt,
        case_inputs_sha256=inp_sha,
        contract_version="1.0",
    )

    # 通过旧 try_resume_from_runmark 可直接命中缓存
    cached, eff_sha, eff_cache, reason = try_resume_from_runmark(
        runmark_path=mark_path,
        checkpoint_sha256=ckpt,
        contract_version="1.0",
        case_inputs_sha256=None,
        report_cache_path=cache_path,
        cases=cases,
    )
    assert cached == {"total": 2, "ok": True}
    assert eff_sha == inp_sha and eff_cache == cache_path and reason is None

    # os.replace 失败时应以同目录 dir_fd 清理 .tmp 且保留原文件内容
    original = mark_path.read_text(encoding="utf-8")
    replace_kwargs: dict[str, Any] = {}
    unlink_calls: list[dict[str, Any]] = []
    real_unlink = os.unlink

    def _boom_replace(_src: Any, _dst: Any, **kwargs: Any) -> None:
        replace_kwargs.update(kwargs)
        raise OSError("disk full simulated")

    def _spy_unlink(path: Any, *, dir_fd: int | None = None) -> None:
        unlink_calls.append({"path": str(path), "dir_fd": dir_fd})
        real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "replace", _boom_replace)
    monkeypatch.setattr(os, "unlink", _spy_unlink)
    with pytest.raises(OSError, match="disk full simulated"):
        atomic_write_json(mark_path, {"broken": True})
    monkeypatch.undo()
    assert isinstance(replace_kwargs.get("src_dir_fd"), int)
    assert replace_kwargs["src_dir_fd"] == replace_kwargs.get("dst_dir_fd")
    assert len(unlink_calls) == 1 and unlink_calls[0]["dir_fd"] == replace_kwargs["src_dir_fd"]
    assert mark_path.read_text(encoding="utf-8") == original
    assert list(mark_path.parent.glob("*.tmp")) == []

    # 缓存报告缺失时旧函数应返回带路径的诊断
    cache_path.unlink()
    cached_miss, _, _, reason_miss = try_resume_from_runmark(
        runmark_path=mark_path,
        checkpoint_sha256=ckpt,
        contract_version="1.0",
        case_inputs_sha256=None,
        report_cache_path=cache_path,
        cases=cases,
    )
    assert cached_miss is None and reason_miss is not None and str(cache_path) in reason_miss

    # 损坏 JSON / 非对象 JSON 在 FileRunMarkStore 上安全返回 None
    mark_path.write_text("[1, 2, 3]", encoding="utf-8")
    assert store.load_runmark() is None
    cache_path.write_text("{bad", encoding="utf-8")
    assert store.load_report() is None
    ok, diag = check_runmark_reusable(
        mark_path,
        checkpoint_sha256=ckpt,
        case_inputs_sha256=inp_sha,
        contract_version="1.0",
    )
    assert not ok and diag is not None and "期望 JSON 对象" in diag


def test_file_runmark_store_rejects_symlinks(tmp_path: Path) -> None:
    """验证目标文件软链、悬空软链、报告软链与符号链接目录均被安全拒绝。"""
    outside_mark = tmp_path / "outside_mark.json"
    outside_mark.write_text(json.dumps({"safe": True}), encoding="utf-8")
    outside_report = tmp_path / "outside_report.json"
    outside_report.write_text(json.dumps({"report": True}), encoding="utf-8")

    # 1) 指向外部文件的软链
    sym_mark = tmp_path / "sym.runmark.json"
    sym_mark.symlink_to(outside_mark)
    sym_report = tmp_path / "sym.report.json"
    sym_report.symlink_to(outside_report)
    sym_store = FileRunMarkStore(sym_mark, report_cache_path=sym_report)

    with pytest.raises(OSError, match="符号链接"):
        sym_store.save_runmark(RunMark("c", "i", "1"))
    with pytest.raises(OSError, match="符号链接"):
        sym_store.load_runmark()
    with pytest.raises(OSError, match="符号链接"):
        sym_store.save_report({"x": 1})
    with pytest.raises(OSError, match="符号链接"):
        sym_store.load_report()
    assert json.loads(outside_mark.read_text(encoding="utf-8")) == {"safe": True}
    assert json.loads(outside_report.read_text(encoding="utf-8")) == {"report": True}
    assert read_runmark(sym_mark) is None
    assert load_cached_json(sym_report) is None
    ok, diag = check_runmark_reusable(
        sym_mark,
        checkpoint_sha256="c",
        case_inputs_sha256="i",
        contract_version="1",
    )
    assert not ok and diag is not None and "符号链接" in diag

    cached, _, _, reason = try_resume_from_runmark(
        runmark_path=sym_mark,
        checkpoint_sha256="c",
        contract_version="1",
        case_inputs_sha256="i",
        report_cache_path=sym_report,
        cases=[],
    )
    assert cached is None and reason is not None and "符号链接" in reason

    # 2) 悬空软链（读写均拒绝）
    dangling = tmp_path / "dangling.runmark.json"
    dangling.symlink_to(tmp_path / "does_not_exist.json")
    with pytest.raises(OSError, match="符号链接") as exc_dangling_w:
        atomic_write_json(dangling, {"a": 1})
    assert exc_dangling_w.value.errno == errno.ELOOP
    with pytest.raises(OSError, match="符号链接") as exc_dangling_r:
        FileRunMarkStore(dangling).load_runmark()
    assert exc_dangling_r.value.errno == errno.ELOOP

    # 3) 非系统根级父目录软链（直接父目录、未创建嵌套子目录、已存在子目录祖先）
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_dir"
    sym_dir.symlink_to(real_dir)
    dir_store = FileRunMarkStore(sym_dir / "eval.runmark.json")
    with pytest.raises(OSError, match="符号链接"):
        dir_store.save_runmark(RunMark("c", "i", "1"))
    with pytest.raises(OSError, match="符号链接"):
        dir_store.load_runmark()
    nested_store = FileRunMarkStore(sym_dir / "new_sub" / "eval.runmark.json")
    with pytest.raises(OSError, match="符号链接"):
        nested_store.save_runmark(RunMark("c", "i", "1"))
    assert list(real_dir.iterdir()) == []

    # 4) 系统根级 /tmp（macOS 下为系统软链）仍可正常写入
    with tempfile.TemporaryDirectory(dir="/tmp") as td:
        sys_tmp_store = FileRunMarkStore(Path(td) / "ok.runmark.json")
        sys_tmp_store.save_runmark(RunMark("c", "i", "1"))
        loaded = sys_tmp_store.load_runmark()
        assert loaded is not None and loaded.checkpoint_sha256 == "c"


def test_p1_4_intermediate_symlink_ancestor_and_p2_7_directory_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归 P1-4（已存在子目录下的中间软链祖先绕过）与 P2-7（目录路径读取返回 None）。"""
    import tidaltolabs.agent_eval._runmark_io as rm_io

    # P1-4 PoC：link_dir -> real_target_dir 且 real_target_dir/sub 已存在
    real_target_dir = tmp_path / "real_target_dir"
    existing_sub = real_target_dir / "sub"
    existing_sub.mkdir(parents=True)
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_target_dir)
    poc_target = link_dir / "sub" / "runmark.json"
    poc_store = FileRunMarkStore(poc_target)

    with pytest.raises(OSError, match="符号链接") as exc_save:
        poc_store.save_runmark(RunMark("c", "i", "1"))
    assert exc_save.value.errno == errno.ELOOP
    with pytest.raises(OSError, match="符号链接") as exc_load:
        poc_store.load_runmark()
    assert exc_load.value.errno == errno.ELOOP
    assert list(existing_sub.iterdir()) == []

    ok_poc, diag_poc = check_runmark_reusable(
        poc_target,
        checkpoint_sha256="c",
        case_inputs_sha256="i",
        contract_version="1",
    )
    assert not ok_poc and diag_poc is not None and "符号链接" in diag_poc

    # 相对路径与包含 .. 的未折叠路径均须逐段拒绝中间软链
    monkeypatch.chdir(tmp_path)
    rel_target = Path("link_dir") / "sub" / "runmark.json"
    with pytest.raises(OSError, match="符号链接"):
        FileRunMarkStore(rel_target).save_runmark(RunMark("c", "i", "1"))
    dotdot_target = link_dir / ".." / "real_target_dir" / "runmark.json"
    with pytest.raises(OSError, match="符号链接"):
        FileRunMarkStore(dotdot_target).save_runmark(RunMark("c", "i", "1"))
    assert list(real_target_dir.iterdir()) == [existing_sub]

    # 非根级的 tmp 软链不得享受 /tmp 白名单豁免
    non_root_tmp = tmp_path / "tmp"
    non_root_tmp.symlink_to(real_target_dir)
    with pytest.raises(OSError, match="符号链接"):
        FileRunMarkStore(non_root_tmp / "sub" / "runmark.json").save_runmark(RunMark("c", "i", "1"))
    with pytest.raises(OSError, match="符号链接"):
        rm_io._reject_symlink_path(non_root_tmp / "sub" / "runmark.json")
    with pytest.raises(OSError, match="符号链接"):
        rm_io._reject_symlink_path(poc_target)

    # 非 POSIX 回退路径也须逐段拒绝已存在子目录下的中间软链
    monkeypatch.setattr(rm_io, "_supports_dir_fd_ops", lambda: False)
    with pytest.raises(OSError, match="符号链接"):
        poc_store.save_runmark(RunMark("c", "i", "1"))
    with pytest.raises(OSError, match="符号链接"):
        poc_store.load_runmark()
    monkeypatch.undo()

    # 软链指向目录（作为目标文件）或软链指向普通文件（作为父目录）必须继续抛 ELOOP
    with pytest.raises(OSError, match="符号链接"):
        FileRunMarkStore(link_dir).load_runmark()
    plain_file = tmp_path / "plain.txt"
    plain_file.write_text("not a dir", encoding="utf-8")
    sym_to_file = tmp_path / "sym_to_file"
    sym_to_file.symlink_to(plain_file)
    with pytest.raises(OSError, match="符号链接"):
        FileRunMarkStore(sym_to_file / "runmark.json").load_runmark()

    # P2-7 PoC：真实目录路径读取返回 None，写入抛 IsADirectoryError
    existing_dir = tmp_path / "existing_dir"
    existing_dir.mkdir()
    dir_target_store = FileRunMarkStore(existing_dir)
    assert dir_target_store.load_runmark() is None
    assert dir_target_store.load_report() is None
    with pytest.raises(IsADirectoryError):
        dir_target_store.save_runmark(RunMark("c", "i", "1"))
    ok_dir, diag_dir = check_runmark_reusable(
        existing_dir,
        checkpoint_sha256="c",
        case_inputs_sha256="i",
        contract_version="1",
    )
    assert not ok_dir and diag_dir is not None and "不是普通文件" in diag_dir

    # 普通文件作父目录（非软链 ENOTDIR）与根/当前目录读取均返回 None
    assert FileRunMarkStore(plain_file / "runmark.json").load_runmark() is None
    with pytest.raises(NotADirectoryError):
        FileRunMarkStore(plain_file / "runmark.json").save_runmark(RunMark("c", "i", "1"))
    assert FileRunMarkStore(Path("/")).load_runmark() is None
    assert FileRunMarkStore(Path(".")).load_runmark() is None

    # FIFO 非阻塞拒绝且不挂起
    if hasattr(os, "mkfifo"):
        fifo_path = tmp_path / "pipe.runmark.json"
        os.mkfifo(fifo_path)
        with pytest.raises(OSError, match="不是普通文件"):
            FileRunMarkStore(fifo_path).load_runmark()

    # 权限错误语义必须保留（root 用户会忽略 chmod 000）
    if os.name == "posix" and os.geteuid() != 0:
        unreadable = tmp_path / "secret.runmark.json"
        unreadable.write_text("{}", encoding="utf-8")
        os.chmod(unreadable, 0)
        try:
            with pytest.raises(PermissionError):
                FileRunMarkStore(unreadable).load_runmark()
        finally:
            os.chmod(unreadable, stat.S_IRUSR | stat.S_IWUSR)

    # 非空目录 fsync 调用验证：写入成功路径应以 dir_fd 刷盘目录
    fsync_fds: list[int] = []
    real_fsync = os.fsync

    def _spy_fsync(fd: int) -> None:
        fsync_fds.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _spy_fsync)
    valid_path = tmp_path / "durability" / "ok.runmark.json"
    FileRunMarkStore(valid_path).save_runmark(RunMark("c", "i", "1"))
    monkeypatch.undo()
    assert len(fsync_fds) >= 2
    assert valid_path.is_file()


@pytest.mark.asyncio
async def test_legacy_runmark_path_overrides_default_store(tmp_path: Path) -> None:
    """验证构造器默认注入 `runmark_store` 时，显式传 `runmark_path` 仍可落盘并续跑。"""
    counts = {"app": 0}
    default_store = InMemoryRunMarkStore()
    runner = GoldenEvalRunner(_FakeApp(counts), runmark_store=default_store)  # type: ignore[arg-type]
    cases = [EvalCase(case_id="lp1", prompt="销量", expected_substrings=("ok",))]
    rm_path = tmp_path / "legacy.runmark.json"
    ckpt = compute_sha256_text("ckpt-legacy")

    await runner.run(cases, runmark_path=rm_path, checkpoint_sha256=ckpt, contract_version="1.0")
    assert rm_path.is_file() and counts["app"] == 1 and default_store.load_runmark() is None
    await runner.run(cases, runmark_path=rm_path, checkpoint_sha256=ckpt, contract_version="1.0")
    assert counts["app"] == 1 and runner.last_runmark_reused


def test_clean_import_no_runtime_or_safe_sql() -> None:
    """验证全新进程顶层导入 `tidaltolabs.agent_eval` 零加载 runtime / safe_sql / sqlalchemy / fastapi。"""
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, tidaltolabs.agent_eval as ae; "
                "assert hasattr(ae, 'RunMarkStore') and hasattr(ae, 'FileRunMarkStore') "
                "and hasattr(ae, 'InMemoryRunMarkStore') and hasattr(ae, 'try_resume_from_store') "
                "and hasattr(ae, 'persist_runmark_to_store'); "
                "forbidden = ('tidaltolabs.agent_runtime', 'tidaltolabs.safe_sql', 'sqlalchemy', 'fastapi'); "
                "prefixes = tuple(f + '.' for f in forbidden); "
                "leaked = [m for m in sys.modules if m in forbidden or m.startswith(prefixes)]; "
                "assert not leaked, f'发现禁止加载模块: {leaked}'"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
