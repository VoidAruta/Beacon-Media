"""Tier-1 RAM LRU cache (bounded for ARM64 1024 MB RAM) and active-stream activity tracker."""
from __future__ import annotations

from collections import OrderedDict
import copy
import time
from typing import Any


class TTLLRUCache:
    """Bounded in-memory LRU cache with per-entry TTL for hot catalog & search responses."""

    def __init__(
        self,
        max_size: int = 100,
        ttl_sec: float = 600.0,
        *,
        copy_values: bool = True,
    ) -> None:
        self.max_size = max(10, int(max_size))
        self.ttl_sec = max(5.0, float(ttl_sec))
        self.copy_values = bool(copy_values)
        self._store: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> Any | None:
        entry = self._store.get(key)
        if entry is None:
            self.misses += 1
            return None
        expires_at, payload = entry
        if time.monotonic() >= expires_at:
            self._store.pop(key, None)
            self.misses += 1
            return None
        self._store.move_to_end(key)
        self.hits += 1
        return copy.deepcopy(payload) if self.copy_values else payload

    def set(self, key: str, value: Any, *, ttl_sec: float | None = None) -> None:
        ttl = self.ttl_sec if ttl_sec is None else max(5.0, float(ttl_sec))
        expires_at = time.monotonic() + ttl
        if key in self._store:
            self._store.move_to_end(key)
        stored = copy.deepcopy(value) if self.copy_values else value
        self._store[key] = (expires_at, stored)
        while len(self._store) > self.max_size:
            self._store.popitem(last=False)

    def invalidate_prefix(self, prefix: str) -> int:
        keys = [k for k in self._store.keys() if k.startswith(prefix)]
        for k in keys:
            self._store.pop(k, None)
        return len(keys)

    def clear(self) -> None:
        self._store.clear()

    def prune_expired(self) -> int:
        now = time.monotonic()
        expired = [k for k, (exp, _v) in self._store.items() if now >= exp]
        for k in expired:
            self._store.pop(k, None)
        return len(expired)

    def stats(self) -> dict[str, Any]:
        self.prune_expired()
        total = self.hits + self.misses
        return {
            "entries": len(self._store),
            "max_entries": self.max_size,
            "ttl_sec": int(self.ttl_sec),
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": round((self.hits / total) * 100, 1) if total > 0 else 0.0,
        }


class ActiveStreamTracker:
    """Tracks recent stream resolve / playback activity so background harvesters yield bandwidth & CPU."""

    def __init__(self, hold_sec: float = 45.0) -> None:
        self.hold_sec = max(5.0, float(hold_sec))
        self._last_activity_mono: float = 0.0
        self._last_title_id: str | None = None

    def mark_active(self, title_id: str | None = None) -> None:
        self._last_activity_mono = time.monotonic()
        if title_id:
            self._last_title_id = title_id

    def is_active(self) -> bool:
        if self._last_activity_mono <= 0:
            return False
        return (time.monotonic() - self._last_activity_mono) < self.hold_sec

    def clear(self) -> None:
        self._last_activity_mono = 0.0
        self._last_title_id = None

    @property
    def last_title_id(self) -> str | None:
        return self._last_title_id
