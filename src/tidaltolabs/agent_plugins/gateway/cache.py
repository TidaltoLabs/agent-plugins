"""容器感知有界 TTL/LRU 内存缓存（支持读取 Linux cgroup 内存水位并在高压下自适应减半驱逐）。"""

from __future__ import annotations

import pathlib
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Generic, TypeVar

K = TypeVar("K")
V = TypeVar("V")


def read_cgroup_memory_ratio() -> float | None:
    """只读探测 Linux 容器 cgroup v2 / v1 内存使用比例 `[0.0, 1.0+]`，非容器或不可用时返回 `None`。"""
    # cgroup v2
    cur_v2 = pathlib.Path("/sys/fs/cgroup/memory.current")
    max_v2 = pathlib.Path("/sys/fs/cgroup/memory.max")
    if cur_v2.exists() and max_v2.exists():
        try:
            cur_val = int(cur_v2.read_text(encoding="utf-8").strip())
            max_raw = max_v2.read_text(encoding="utf-8").strip()
            if max_raw != "max":
                max_val = int(max_raw)
                if max_val > 0:
                    return cur_val / max_val
        except (OSError, ValueError):
            pass

    # cgroup v1
    cur_v1 = pathlib.Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    max_v1 = pathlib.Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    if cur_v1.exists() and max_v1.exists():
        try:
            cur_val = int(cur_v1.read_text(encoding="utf-8").strip())
            max_val = int(max_v1.read_text(encoding="utf-8").strip())
            # 忽略内核未限制时常见超大占位上限（~8 PiB）
            if 0 < max_val < 1 << 50:
                return cur_val / max_val
        except (OSError, ValueError):
            pass
    return None


class BoundedTtlCache(Generic[K, V]):
    """线程/单进程安全有界 LRU + TTL 缓存，可在容器内存高水位时主动减半收缩容量。"""

    def __init__(
        self,
        *,
        max_entries: int = 1024,
        ttl_seconds: float = 300.0,
        high_memory_ratio: float | None = 0.85,
        memory_ratio_reader: Callable[[], float | None] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._ttl_seconds = max(0.0, float(ttl_seconds))
        self._high_memory_ratio = high_memory_ratio
        self._memory_reader = memory_ratio_reader or read_cgroup_memory_ratio
        self._clock = clock or time.monotonic
        self._entries: OrderedDict[K, tuple[V, float]] = OrderedDict()

    def _evict_expired(self, now: float) -> None:
        if self._ttl_seconds <= 0:
            return
        expired_keys = [k for k, (_, exp) in self._entries.items() if exp <= now]
        for k in expired_keys:
            self._entries.pop(k, None)

    def _evict_if_memory_pressure(self) -> None:
        if self._high_memory_ratio is None:
            return
        ratio = self._memory_reader()
        if ratio is not None and ratio >= self._high_memory_ratio and len(self._entries) > 1:
            target = max(1, len(self._entries) // 2)
            while len(self._entries) > target:
                self._entries.popitem(last=False)

    def get(self, key: K) -> V | None:
        """读取有效缓存并刷新 LRU 访问序；过期或不存在返回 `None`。"""
        item = self._entries.get(key)
        if item is None:
            return None
        val, expires_at = item
        now = self._clock()
        if self._ttl_seconds > 0 and expires_at <= now:
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return val

    def set(self, key: K, value: V, *, ttl_seconds: float | None = None) -> None:
        """写入或刷新缓存条目，按 TTL 与最大条目数/内存高水位执行驱逐。"""
        now = self._clock()
        self._evict_expired(now)
        self._evict_if_memory_pressure()
        eff_ttl = self._ttl_seconds if ttl_seconds is None else max(0.0, float(ttl_seconds))
        expires_at = now + eff_ttl if eff_ttl > 0 else float("inf")
        if key in self._entries:
            self._entries.move_to_end(key)
        self._entries[key] = (value, expires_at)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def delete(self, key: K) -> bool:
        """移除指定键，存在返回 `True`。"""
        return self._entries.pop(key, None) is not None

    def clear(self) -> None:
        """清空全部缓存条目。"""
        self._entries.clear()

    def __len__(self) -> int:
        self._evict_expired(self._clock())
        return len(self._entries)
