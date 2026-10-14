"""TTL cache + single-flight (request coalescing) for read-only dashboard composites.

The ops-dashboard composite endpoints (``/api/portal/live`` and friends)
re-aggregate a dozen blocking sub-reads (PG queries, a ``systemctl`` scan,
OCaml IPC file reads, a NAV curve) on *every* request — every page load and
every 30 s poll, across every open tab and operator.  That recompute is the
dominant TTFB cost (see the 2026-07-11 perf investigation).

``SingleFlightTTL`` fixes both halves of that cost:

* **TTL memoisation** — a hit returns the last-computed payload with no work.
* **Single-flight coalescing** — on a *miss*, N concurrent callers await ONE
  computation instead of each dogpiling the (5-connection) PG pool.

Contract (enforced by convention — this is opt-in per handler, not a decorator
that scans routes):

1. **READ-ONLY ONLY.**  Never wrap a mutating/admin handler.  A cached POST
   would serve a stale side-effect.  Every mutating route stays POST/PUT/DELETE
   and simply never calls ``get_or_load``.
2. **The returned payload is SHARED and MUST be treated as immutable.**  Every
   concurrent + subsequent caller within the TTL gets the *same object*.  A
   caller that mutates it corrupts it for all other in-flight readers.  Compute
   per-request fields (e.g. ``generated_at``) *inside* the loader, never after
   ``get_or_load`` returns.
3. **The cache KEY must include every body-varying input** — query params, and
   the effective role if the endpoint branches on role.  A role-blind constant
   key is safe only for a single-role-floor, param-free, role-invariant payload
   (which ``/api/portal/live`` is).  Cf. ``_NAV_CACHE`` keying on
   ``(curve, window_h)`` precisely because those change the body.

Single-threaded-asyncio is assumed (matching ``sibyl.cache.TTLCache``): the
miss-check and flight-insert run atomically up to the first ``await``, so no
lock is needed.  Exceptions are propagated to every waiter and never cached
(each miss retries).

The load runs as its own task, and every requester (the one that started it
included) awaits it through ``asyncio.shield``: cancelling one requester, e.g.
on a client disconnect, cancels only that requester, never the fetch the others
wait on. A load whose requesters all left still finishes and caches its result;
a failed one is marked retrieved, so asyncio logs nothing (DB-16 PRS fold).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar, cast

from sibyl.cache import TTLCache

T = TypeVar("T")


class SingleFlightTTL:
    """TTL cache whose concurrent misses on one key share a single computation.

    Read-only monitoring use ONLY — see the module docstring's contract.
    """

    def __init__(self, ttl_seconds: float) -> None:
        self._cache: TTLCache[str, Any] = TTLCache(ttl_seconds=ttl_seconds)
        self._flights: dict[str, asyncio.Task[Any]] = {}

    async def get_or_load(self, key: str, loader: Callable[[], Awaitable[T]]) -> T:
        """Return the cached payload for ``key`` or run ``loader`` exactly once.

        Callers MUST treat the result as immutable (see the module contract).
        """
        # Values are stored wrapped in a 1-tuple so a *hit* is never bare
        # ``None`` — this lets a loader legitimately cache ``None``/falsy values
        # without every subsequent read mistaking the stored ``None`` for a miss
        # (``TTLCache.get`` returns ``None`` for both miss and stored-``None``).
        wrapped = self._cache.get(key)
        if wrapped is not None:
            return cast(T, wrapped[0])  # fast path — synchronous, no await, no lock

        # No await between the miss-check above and the flight-insert below, so
        # under the single-threaded event loop this section is atomic: the first
        # miss wins the flight, every concurrent miss coalesces onto it.
        flight = self._flights.get(key)
        if flight is None:
            flight = asyncio.get_running_loop().create_task(self._load(key, loader))
            flight.add_done_callback(_retrieve_exception)
            self._flights[key] = flight
        # Shielded: cancelling this requester must not cancel the shared load.
        return cast(T, await asyncio.shield(flight))

    async def _load(self, key: str, loader: Callable[[], Awaitable[T]]) -> T:
        """The flight's own task: cache a result (never an error), then retire the flight."""
        try:
            result = await loader()
            self._cache.set(key, (result,))
            return result
        finally:
            self._flights.pop(key, None)

    def clear(self) -> None:
        """Drop all cached entries (in-flight futures are left to resolve).

        Used by the test-suite reset fixture so a cached payload from one test
        cannot bleed into the next.
        """
        self._cache.clear()


def _retrieve_exception(flight: asyncio.Task[Any]) -> None:
    """Mark a failed flight's exception retrieved. Its requesters re-raise it through
    their shields, but if every one was cancelled first, nobody awaits it and asyncio
    would log "Task exception was never retrieved" when it is collected."""
    if not flight.cancelled():
        flight.exception()
