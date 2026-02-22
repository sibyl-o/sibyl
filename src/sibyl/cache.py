"""Lightweight in-process TTL cache for Sibyl components."""

from __future__ import annotations

import time
from typing import Generic, TypeVar

K = TypeVar("K")
V = TypeVar("V")


class TTLCache(Generic[K, V]):
    """Dict-backed cache with per-entry TTL expiration.

    Uses time.monotonic() — immune to system clock skew.
    Not thread-safe (single-threaded asyncio assumed).
    """

    def __init__(self, ttl_seconds: float) -> None:
        self._data: dict[K, tuple[V, float]] = {}
        self._ttl_seconds = ttl_seconds

    def get(self, key: K) -> V | None:
        """Return value if within TTL, else None (lazy eviction)."""
        entry = self._data.get(key)
        if entry is None:
            return None
        value, ts = entry
        if (time.monotonic() - ts) > self._ttl_seconds:
            del self._data[key]
            return None
        return value

    def set(self, key: K, value: V) -> None:
        """Store value with current timestamp."""
        self._data[key] = (value, time.monotonic())

    def __contains__(self, key: K) -> bool:
        """Check if key exists and is not expired."""
        return self.get(key) is not None

    def __len__(self) -> int:
        """Count of non-expired entries (triggers lazy eviction)."""
        now = time.monotonic()
        expired = [k for k, (_, ts) in self._data.items() if (now - ts) > self._ttl_seconds]
        for k in expired:
            del self._data[k]
        return len(self._data)

    def clear(self) -> None:
        """Remove all entries."""
        self._data.clear()

    @property
    def ttl_seconds(self) -> float:
        return self._ttl_seconds
