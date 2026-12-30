"""基于 `dir_fd` 与 `O_NOFOLLOW` 的防软链路径校验与原子 JSON 读写原语（内部模块）。"""

from __future__ import annotations

import errno
import json
import os
import secrets
import stat
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

# 仅豁免 POSIX 根级系统目录白名单（如 macOS 下 /tmp -> private/tmp、/var -> private/var、/etc -> private/etc）
_SYSTEM_ROOT_SYMLINK_ALLOWLIST = frozenset({"/tmp", "/var", "/etc"})
_EMLINK = getattr(errno, "EMLINK", -1)
_DIR_FSYNC_UNSUPPORTED_ERRNOS = frozenset(
    code
    for code in (
        errno.EINVAL,
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
    )
    if code is not None
)

# 启动时冻结平台 dir_fd 能力判定，避免运行期 monkeypatch os.unlink 等函数误降级安全路径。
# 注：macOS Python 上 `os.replace in os.supports_dir_fd` 常为 False，但实际支持 src_dir_fd/dst_dir_fd。
_SUPPORTS_DIR_FD_OPS: bool = (
    os.name == "posix"
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
    and os.open in os.supports_dir_fd
    and os.rename in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.mkdir in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
)


def _supports_dir_fd_ops() -> bool:
    """返回当前平台是否启用基于 `dir_fd` 与 `O_NOFOLLOW` 的 POSIX 原子文件操作。"""
    return _SUPPORTS_DIR_FD_OPS


def _split_path_components(path: Path) -> tuple[bool, list[str], str | None]:
    """拆分原始路径段（绝不调用 `resolve()` 折叠软链），返回 `(是否绝对路径, 父目录段列表, 叶子名)`。"""
    is_abs = path.is_absolute()
    raw_parts = path.parts[1:] if is_abs else path.parts
    segments = [part for part in raw_parts if part and part != "."]
    if not segments:
        return is_abs, [], None
    return is_abs, segments[:-1], segments[-1]


def _is_allowed_system_root_symlink(is_abs: bool, index: int, segment: str) -> bool:
    """仅豁免 POSIX 根级系统目录白名单 `/tmp`、`/var`、`/etc`。"""
    return os.name == "posix" and is_abs and index == 0 and f"/{segment}" in _SYSTEM_ROOT_SYMLINK_ALLOWLIST


def _is_symlink_at_dir_fd(dir_fd: int, name: str) -> bool:
    """在已锚定的 `dir_fd` 下通过 `lstat` 判断指定目录项是否为符号链接。"""
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode)


def _maybe_raise_symlink_error(
    exc: OSError,
    *,
    dir_fd: int,
    name: str,
    display: Path,
    is_dir: bool,
) -> None:
    """将 `ELOOP` 或 macOS 下由软链触发的 `ENOTDIR`/`EMLINK` 统一转换为带中文说明的 `ELOOP`。"""
    if exc.errno == errno.ELOOP or (
        exc.errno in (errno.ENOTDIR, _EMLINK) and _is_symlink_at_dir_fd(dir_fd, name)
    ):
        msg = f"拒绝通过符号链接目录访问：{display}" if is_dir else f"拒绝访问符号链接路径：{display}"
        raise OSError(errno.ELOOP, msg, str(display)) from exc


def _fsync_dir_fd(dir_fd: int) -> None:
    """刷盘目录项变更；仅忽略底层文件系统明确不支持目录 `fsync` 的错误码。"""
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno not in _DIR_FSYNC_UNSUPPORTED_ERRNOS:
            raise


def _open_parent_dir_fd(target: Path, *, create: bool) -> tuple[int, str]:
    """从根目录或当前目录逐段以 `O_DIRECTORY | O_NOFOLLOW` 锚定父目录 `dir_fd` 并返回 `(dir_fd, leaf_name)`。"""
    is_abs, parent_segs, leaf_name = _split_path_components(target)
    if leaf_name is None:
        raise IsADirectoryError(errno.EISDIR, f"目标不是普通文件：{target}", str(target))
    cloexec = os.O_CLOEXEC if hasattr(os, "O_CLOEXEC") else 0
    if is_abs:
        root_anchor = "/" if target.anchor.startswith("/") else target.anchor
        cur_display = Path(root_anchor)
        cur_fd = os.open(root_anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec)
    else:
        cur_display = Path(".")
        cur_fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | cloexec)
    try:
        for idx, seg in enumerate(parent_segs):
            next_display = cur_display / seg
            open_flags = os.O_RDONLY | os.O_DIRECTORY | cloexec
            if not _is_allowed_system_root_symlink(is_abs, idx, seg):
                open_flags |= os.O_NOFOLLOW
            try:
                next_fd = os.open(seg, open_flags, dir_fd=cur_fd)
            except OSError as exc:
                _maybe_raise_symlink_error(exc, dir_fd=cur_fd, name=seg, display=next_display, is_dir=True)
                if exc.errno != errno.ENOENT or not create:
                    raise
                try:
                    os.mkdir(seg, 0o777, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                else:
                    _fsync_dir_fd(cur_fd)
                try:
                    next_fd = os.open(seg, open_flags, dir_fd=cur_fd)
                except OSError as retry_exc:
                    _maybe_raise_symlink_error(
                        retry_exc,
                        dir_fd=cur_fd,
                        name=seg,
                        display=next_display,
                        is_dir=True,
                    )
                    raise
            os.close(cur_fd)
            cur_fd = next_fd
            cur_display = next_display
    except BaseException:
        os.close(cur_fd)
        raise
    return cur_fd, leaf_name


def _assert_leaf_writable(dir_fd: int, leaf_name: str, target: Path) -> None:
    """在已锚定的父目录 `dir_fd` 下校验目标叶子名既非符号链接也非目录。"""
    if leaf_name in (".", ".."):
        raise IsADirectoryError(errno.EISDIR, f"目标不是普通文件：{target}", str(target))
    try:
        st = os.stat(leaf_name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise OSError(errno.ELOOP, f"拒绝访问符号链接路径：{target}", str(target))
    if stat.S_ISDIR(st.st_mode):
        raise IsADirectoryError(errno.EISDIR, f"目标不是普通文件：{target}", str(target))


def _reject_symlink_path(target: Path) -> None:
    """逐段校验目标与每一级祖先目录（仅豁免 POSIX 根级 `/tmp`、`/var`、`/etc`）。"""
    is_abs, parent_segs, leaf_name = _split_path_components(target)
    if is_abs:
        root_anchor = "/" if (os.name == "posix" and target.anchor.startswith("/")) else target.anchor
        cur = Path(root_anchor)
    else:
        cur = Path(".")
    for idx, seg in enumerate(parent_segs):
        cur = cur / seg
        if _is_allowed_system_root_symlink(is_abs, idx, seg):
            continue
        if cur.is_symlink():
            raise OSError(errno.ELOOP, f"拒绝通过符号链接目录访问：{cur}", str(cur))
    if leaf_name is not None and leaf_name not in (".", ".."):
        leaf = cur / leaf_name
        if leaf.is_symlink():
            raise OSError(errno.ELOOP, f"拒绝访问符号链接路径：{target}", str(target))


def _open_regular_read_fd(path: Path) -> int:
    """在 `dir_fd` 锚定与 `O_NOFOLLOW` 约束下打开普通文件并返回文件描述符。"""
    if not _supports_dir_fd_ops():
        _reject_symlink_path(path)
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_NONBLOCK"):
            flags |= os.O_NONBLOCK
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise OSError(errno.ELOOP, f"拒绝访问符号链接路径：{path}", str(path)) from exc
            raise
    else:
        parent_fd, leaf_name = _open_parent_dir_fd(path, create=False)
        try:
            if leaf_name in (".", ".."):
                raise IsADirectoryError(errno.EISDIR, f"目标不是普通文件：{path}", str(path))
            flags = os.O_RDONLY | os.O_NOFOLLOW
            if hasattr(os, "O_CLOEXEC"):
                flags |= os.O_CLOEXEC
            if hasattr(os, "O_NONBLOCK"):
                flags |= os.O_NONBLOCK
            try:
                fd = os.open(leaf_name, flags, dir_fd=parent_fd)
            except OSError as exc:
                _maybe_raise_symlink_error(exc, dir_fd=parent_fd, name=leaf_name, display=path, is_dir=False)
                raise
        finally:
            os.close(parent_fd)
    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(errno.EISDIR, f"目标不是普通文件：{path}", str(path))
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"目标不是普通文件：{path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_regular_text(path: Path) -> str:
    """安全读取普通 UTF-8 文本文件（防软链、`dir_fd` 锚定与非普通文件阻塞）。"""
    fd = _open_regular_read_fd(path)
    try:
        fh = os.fdopen(fd, "r", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    with fh:
        return fh.read()


def _create_temp_file_at_dir_fd(dir_fd: int, leaf_name: str) -> tuple[int, str]:
    """在已锚定的 `dir_fd` 下以 `O_CREAT | O_EXCL | O_NOFOLLOW` 独占创建同目录临时文件。"""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    last_exc: FileExistsError | None = None
    for _ in range(16):
        candidate = f".{leaf_name}.{secrets.token_hex(8)}.tmp"
        try:
            fd = os.open(candidate, flags, 0o600, dir_fd=dir_fd)
            return fd, candidate
        except FileExistsError as exc:
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def atomic_write_json(path: str | Path, data: Mapping[str, Any], *, indent: int = 2) -> Path:
    """通过逐级防软链锚定 `dir_fd` + `O_CREAT|O_EXCL|O_NOFOLLOW` + `fsync` + `os.replace` 原子写入 UTF-8 JSON 文件。"""
    target = Path(path)
    rendered = json.dumps(dict(data), ensure_ascii=False, indent=indent) + "\n"
    if not _supports_dir_fd_ops():
        _reject_symlink_path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        _reject_symlink_path(target)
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

    dir_fd, leaf_name = _open_parent_dir_fd(target, create=True)
    tmp_name: str | None = None
    try:
        _assert_leaf_writable(dir_fd, leaf_name, target)
        fd, tmp_name = _create_temp_file_at_dir_fd(dir_fd, leaf_name)
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        _assert_leaf_writable(dir_fd, leaf_name, target)
        os.replace(tmp_name, leaf_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        tmp_name = None
        _fsync_dir_fd(dir_fd)
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
        os.close(dir_fd)
    return target
