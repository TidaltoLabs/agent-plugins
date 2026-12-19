"""容器感知有界 TTL/LRU 内存缓存（支持读取 Linux cgroup 内存水位并在高压下自适应减半驱逐）。"""

from __future__ import annotations

import pathlib
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any, Generic, TypeVar

K = TypeVar("K")
V = TypeVar("V")
_UNSET: Any = object()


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
    """线程/单进程安全有界 LRU + TTL 缓存，可在容器内存高水位时主动减半收缩容量。

    说明：
    - `sliding_ttl=True` 时，命中 `get()` 按当前默认 `ttl_seconds` 续期（`ttl_seconds == 0` 时不续期）；
    - `evict_under_pressure(..., include_expired=False)` 会跳过过期预清理，此时若队列中仍混有已过期条目，
      其仍参与 `protect_recent` / `batch_size` / LRU 顺序计算。
    """

    def __init__(
        self,
        *,
        max_entries: int = 1024,
        ttl_seconds: float = 300.0,
        high_memory_ratio: float | None = 0.85,
        memory_ratio_reader: Callable[[], float | None] | None = None,
        memory_check_interval_seconds: float | None = None,
        clock: Callable[[], float] | None = None,
        sliding_ttl: bool = False,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._ttl_seconds = max(0.0, float(ttl_seconds))
        self._high_memory_ratio = high_memory_ratio
        self._memory_reader = memory_ratio_reader or read_cgroup_memory_ratio
        default_interval = 5.0 if memory_ratio_reader is None else 0.0
        self._memory_check_interval = max(
            0.0,
            float(default_interval if memory_check_interval_seconds is None else memory_check_interval_seconds),
        )
        self._clock = clock or time.monotonic
        self._sliding_ttl = bool(sliding_ttl)
        self._lock = threading.RLock()
        self._last_mem_check_at: float | None = None
        self._last_mem_ratio: float | None = None
        self._writes_since_prune = 0
        self._entries: OrderedDict[K, tuple[V, float]] = OrderedDict()

    def _evict_expired(self, now: float) -> int:
        expired_keys = [k for k, (_, exp) in self._entries.items() if exp <= now]
        for k in expired_keys:
            self._entries.pop(k, None)
        return len(expired_keys)

    def _evict_if_memory_pressure(self, now: float) -> int:
        if self._high_memory_ratio is None:
            return 0
        sampled = False
        if (
            self._last_mem_check_at is None
            or self._memory_check_interval <= 0.0
            or (now - self._last_mem_check_at) >= self._memory_check_interval
        ):
            self._last_mem_ratio = self._memory_reader()
            self._last_mem_check_at = now
            sampled = True
        if not sampled:
            return 0
        ratio = self._last_mem_ratio
        if ratio is not None and ratio >= self._high_memory_ratio and len(self._entries) > 1:
            return self._evict_oldest_half_locked()
        return 0

    def _evict_oldest_half_locked(self, *, batch_size: int | None = None, protect_recent: int = 0) -> int:
        """在持锁状态下按 LRU 顺序驱逐最旧条目（可保护最近访问的 `protect_recent` 项）。"""
        total = len(self._entries)
        protected = max(0, int(protect_recent))
        evictable = max(0, total - protected)
        if evictable <= 0:
            return 0
        if batch_size is not None:
            count = min(evictable, max(0, int(batch_size)))
        else:
            count = max(0, total - max(1, total // 2)) if total > 1 else 0
            count = min(evictable, count)
        removed = 0
        while removed < count and self._entries:
            self._entries.popitem(last=False)
            removed += 1
        return removed

    @property
    def max_entries(self) -> int:
        """当前允许的最大条目上限。"""
        with self._lock:
            return self._max_entries

    @property
    def ttl_seconds(self) -> float:
        """当前默认 TTL 秒数。"""
        with self._lock:
            return self._ttl_seconds

    @property
    def high_memory_ratio(self) -> float | None:
        """当前容器内存高压驱逐阈值（`None` 表示禁用）。"""
        with self._lock:
            return self._high_memory_ratio

    @property
    def memory_check_interval_seconds(self) -> float:
        """当前内存水位采样间隔秒数。"""
        with self._lock:
            return self._memory_check_interval

    @property
    def sliding_ttl(self) -> bool:
        """是否启用命中续期（sliding TTL）。"""
        with self._lock:
            return self._sliding_ttl

    def configure(
        self,
        *,
        max_entries: int | None = None,
        ttl_seconds: float | None = None,
        high_memory_ratio: float | None = _UNSET,
        memory_check_interval_seconds: float | None = None,
        sliding_ttl: bool | None = None,
    ) -> None:
        """运行期热更新缓存参数；若调小 `max_entries`，立即按 LRU 收缩至新上限。"""
        with self._lock:
            if max_entries is not None:
                self._max_entries = max(1, int(max_entries))
                while len(self._entries) > self._max_entries:
                    self._entries.popitem(last=False)
            if ttl_seconds is not None:
                self._ttl_seconds = max(0.0, float(ttl_seconds))
            if high_memory_ratio is not _UNSET:
                self._high_memory_ratio = high_memory_ratio
            if memory_check_interval_seconds is not None:
                self._memory_check_interval = max(0.0, float(memory_check_interval_seconds))
            if sliding_ttl is not None:
                self._sliding_ttl = bool(sliding_ttl)

    def evict_expired(self, *, now: float | None = None) -> int:
        """显式清理全部已过期条目并返回清理数量。"""
        with self._lock:
            return self._evict_expired(self._clock() if now is None else float(now))

    def evict_under_pressure(
        self,
        *,
        ratio: float | None = None,
        batch_size: int | None = None,
        protect_recent: int = 0,
        include_expired: bool = True,
        threshold_ratio: float | None = None,
    ) -> int:
        """按当前内存水位 `ratio` 与触发阈值 `threshold_ratio`（缺省用 `high_memory_ratio`）执行压力驱逐。

        参数说明：
        - `ratio`：当前容器内存使用比例（缺省调用 `memory_ratio_reader` 实时采样）；
        - `threshold_ratio`：本次覆写的高水位触发阈值（缺省使用构造/热配置的 `high_memory_ratio`）；
        - `batch_size`：高压下按 LRU 驱逐的最大条数（缺省减半收缩）；
        - `protect_recent`：保护最近访问的 N 项不被高压驱逐；
        - `include_expired`：是否在压力判断前清理并计入已过期条目（默认 `True` 保持兼容）。
        """
        with self._lock:
            now = self._clock()
            expired_removed = self._evict_expired(now) if include_expired else 0
            eff_threshold = self._high_memory_ratio if threshold_ratio is None else threshold_ratio
            if eff_threshold is None:
                return expired_removed
            eff_ratio = self._memory_reader() if ratio is None else ratio
            self._last_mem_ratio = eff_ratio
            self._last_mem_check_at = now
            if eff_ratio is None or eff_ratio < eff_threshold:
                return expired_removed
            return expired_removed + self._evict_oldest_half_locked(
                batch_size=batch_size,
                protect_recent=protect_recent,
            )

    def stats(self) -> dict[str, int]:
        """返回缓存容量与实时有效条目统计。"""
        with self._lock:
            self._evict_expired(self._clock())
            return {
                "size": len(self._entries),
                "max_entries": self._max_entries,
            }

    def snapshot(self) -> dict[K, V]:
        """清理过期项后返回当前全部有效条目的浅拷贝字典。"""
        with self._lock:
            self._evict_expired(self._clock())
            return {k: v for k, (v, _) in self._entries.items()}

    def __contains__(self, key: object) -> bool:
        with self._lock:
            item = self._entries.get(key)  # type: ignore[arg-type]
            if item is None:
                return False
            if item[1] <= self._clock():
                self._entries.pop(key, None)  # type: ignore[arg-type]
                return False
            return True

    def get(self, key: K) -> V | None:
        """读取有效缓存并刷新 LRU 访问序；过期或不存在返回 `None`。"""
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            val, expires_at = item
            now = self._clock()
            if expires_at <= now:
                self._entries.pop(key, None)
                return None
            if self._sliding_ttl and self._ttl_seconds > 0:
                self._entries[key] = (val, now + self._ttl_seconds)
            self._entries.move_to_end(key)
            return val

    def set(self, key: K, value: V, *, ttl_seconds: float | None = None) -> None:
        """写入或刷新缓存条目，惰性分摊清理过期项并按最大条目数/内存高水位执行驱逐。"""
        with self._lock:
            now = self._clock()
            self._writes_since_prune += 1
            if (
                len(self._entries) >= self._max_entries
                or self._writes_since_prune >= max(32, self._max_entries // 4)
            ):
                self._evict_expired(now)
                self._writes_since_prune = 0
            self._evict_if_memory_pressure(now)
            if ttl_seconds is None:
                expires_at = now + self._ttl_seconds if self._ttl_seconds > 0 else float("inf")
            else:
                eff_ttl = max(0.0, float(ttl_seconds))
                # ttl_seconds <= 0 直接删除旧条目并返回，避免先插入再挤出其他活跃键
                if eff_ttl <= 0.0:
                    self._entries.pop(key, None)
                    return
                expires_at = now + eff_ttl
            if key in self._entries:
                self._entries.move_to_end(key)
            self._entries[key] = (value, expires_at)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def delete(self, key: K) -> bool:
        """移除指定键，存在返回 `True`。"""
        with self._lock:
            return self._entries.pop(key, None) is not None

    def clear(self) -> None:
        """清空全部缓存条目。"""
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            self._evict_expired(self._clock())
            return len(self._entries)
