"""Lightweight in-process TTL cache for Sibyl components."""

from __future__ import annotations

import heapq
import time
from typing import Generic, TypeVar

K = TypeVar("K")
V = TypeVar("V")

#: Inserts between amortized sweeps. A sweep is O(n) over the live dict, so the
#: amortized cost of ``set`` is O(n / sweep_every) — constant once the live set
#: is bounded, which is the property the sweep itself establishes.
DEFAULT_SWEEP_EVERY = 256


class TTLCache(Generic[K, V]):
    """Dict-backed cache with per-entry TTL expiration.

    Uses time.monotonic() — immune to system clock skew.
    Not thread-safe (single-threaded asyncio assumed).

    MEMORY INVARIANT — holds at most the entries written within one TTL window,
    plus up to ``sweep_every`` inserts since the last sweep.

    Getting that wrong caused a real leak (found 2026-07-31). Expiry used to
    happen ONLY on ``get`` of a specific key, and in ``__len__`` — and nothing
    in the codebase ever called ``len()`` on one of these. So an entry had to
    be *asked for* to be reclaimed, and any key written once and never read
    again could never expire. Weather and crypto key their caches on
    ``(city, date)`` and per-event bracket ids, which are read while the event
    is live and never again, so each day orphaned a fresh generation of entries
    permanently. Four unrelated long-lived paper traders each grew to ~11 GB.

    ``set`` now sweeps on a fixed insert cadence, so reclamation no longer
    depends on a future reader. ``maxsize`` is an optional hard ceiling for
    bursts inside a single TTL window.
    """

    def __init__(
        self,
        ttl_seconds: float,
        *,
        maxsize: int | None = None,
        sweep_every: int = DEFAULT_SWEEP_EVERY,
    ) -> None:
        self._data: dict[K, tuple[V, float]] = {}
        self._ttl_seconds = ttl_seconds
        self._maxsize = maxsize
        self._sweep_every = max(1, sweep_every)
        self._inserts_since_sweep = 0

    def get(self, key: K) -> V | None:
        """Return value if within TTL, else None (evicting that key)."""
        entry = self._data.get(key)
        if entry is None:
            return None
        value, ts = entry
        if (time.monotonic() - ts) > self._ttl_seconds:
            del self._data[key]
            return None
        return value

    def set(self, key: K, value: V) -> None:
        """Store value with current timestamp, sweeping on a fixed cadence."""
        self._data[key] = (value, time.monotonic())
        self._inserts_since_sweep += 1

        if self._inserts_since_sweep >= self._sweep_every:
            self.sweep()

        if self._maxsize is not None and len(self._data) > self._maxsize:
            # Reclaim dead entries before touching live ones: a burst of
            # inserts inside one TTL window is the only case that should ever
            # evict something which has not expired.
            self.sweep()
            self._evict_oldest(len(self._data) - self._maxsize)

    def sweep(self) -> int:
        """Drop every expired entry; returns how many were removed.

        Called automatically by ``set``. Exposed so a caller with a known quiet
        point (a cycle boundary, say) can reclaim eagerly.
        """
        now = time.monotonic()
        expired = [k for k, (_, ts) in self._data.items() if (now - ts) > self._ttl_seconds]
        for k in expired:
            del self._data[k]
        self._inserts_since_sweep = 0
        return len(expired)

    def _evict_oldest(self, count: int) -> None:
        """Evict the ``count`` oldest live entries (only reachable under maxsize).

        ``nsmallest`` rather than a full sort: at saturation this runs on every
        insert with ``count`` almost always 1, where sorting the whole dict
        would be a needless O(n log n) per ``set``.
        """
        if count <= 0:
            return
        oldest = heapq.nsmallest(count, self._data.items(), key=lambda kv: kv[1][1])
        for key, _ in oldest:
            del self._data[key]

    def __contains__(self, key: K) -> bool:
        """Check if key exists and is not expired."""
        return self.get(key) is not None

    def __len__(self) -> int:
        """Count of non-expired entries (sweeps first)."""
        self.sweep()
        return len(self._data)

    def clear(self) -> None:
        """Remove all entries."""
        self._data.clear()
        self._inserts_since_sweep = 0

    @property
    def ttl_seconds(self) -> float:
        return self._ttl_seconds

    @property
    def maxsize(self) -> int | None:
        return self._maxsize
