"""Lightweight in-process TTL cache for Sibyl components."""

from __future__ import annotations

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

    MEMORY INVARIANT — after every sweep, ``_data`` holds only unexpired
    entries. Between sweeps expired entries may accumulate, bounded by the
    number of keys that were present and have since aged out — NOT by
    ``sweep_every``, which bounds inserts between sweeps, not expiries. A daily
    key rollover expires a whole generation at once and holds it for up to
    ``sweep_every`` further inserts. Live cardinality within one TTL window is
    unbounded by design.

    KNOWN LIMIT — the sweep is driven by writes. A cache that goes write-idle
    holding a large expired residue keeps it until the next write or an explicit
    :meth:`sweep`. That is unchanged from the pre-fix behaviour and is not what
    the incident below was: those processes wrote continuously (new days, new
    events) and never read the old keys back.

    Getting that wrong caused a real leak (found 2026-07-31). Expiry used to
    happen ONLY on ``get`` of a specific key, and in ``__len__`` — and nothing
    in the codebase ever called ``len()`` on one of these. So an entry had to
    be *asked for* to be reclaimed, and any key written once and never read
    again could never expire. Weather and crypto key their caches on
    ``(city, date)`` and per-event bracket ids, which are read while the event
    is live and never again, so each day orphaned a fresh generation of entries
    permanently. Four unrelated long-lived paper traders each grew to ~11 GB.

    ``set`` now sweeps on a fixed insert cadence, so reclamation no longer
    depends on a future reader.
    """

    def __init__(
        self,
        ttl_seconds: float,
        *,
        sweep_every: int = DEFAULT_SWEEP_EVERY,
    ) -> None:
        # Fail fast rather than clamp: sweep_every=0 silently becoming 1 turns a
        # caller's typo into an O(n) sweep on every insert, in a trading loop,
        # with nothing to point at.
        if sweep_every < 1:
            raise ValueError(f"sweep_every must be >= 1, got {sweep_every}")
        self._data: dict[K, tuple[V, float]] = {}
        self._ttl_seconds = ttl_seconds
        self._sweep_every = sweep_every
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
