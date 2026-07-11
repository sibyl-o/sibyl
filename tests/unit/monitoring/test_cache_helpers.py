"""Unit tests for ``SingleFlightTTL`` — the read-only-composite cache helper.

Pins the properties the 2026-07-11 perf work relies on and the adversarial
review flagged: TTL memoisation, single-flight coalescing of concurrent misses,
exceptions propagate to every waiter and are NEVER cached, and ``clear()``.
"""

from __future__ import annotations

import asyncio

import pytest

from sibyl.monitoring.cache_helpers import SingleFlightTTL


@pytest.mark.asyncio
async def test_hit_returns_cached_object_without_recompute():
    calls = 0

    async def loader():
        nonlocal calls
        calls += 1
        return {"n": calls}

    sf = SingleFlightTTL(ttl_seconds=60.0)
    first = await sf.get_or_load("k", loader)
    second = await sf.get_or_load("k", loader)

    assert calls == 1, "second call must be served from cache, not recomputed"
    assert first is second, "cache returns the same (shared, immutable) object"


@pytest.mark.asyncio
async def test_single_flight_coalesces_concurrent_misses():
    """N concurrent misses on one key share ONE loader run."""
    calls = 0
    gate = asyncio.Event()

    async def slow_loader():
        nonlocal calls
        calls += 1
        await gate.wait()  # hold every caller inside the one in-flight computation
        return {"v": calls}

    sf = SingleFlightTTL(ttl_seconds=60.0)
    tasks = [asyncio.create_task(sf.get_or_load("k", slow_loader)) for _ in range(8)]
    await asyncio.sleep(0.01)  # let all 8 reach the coalesce point
    gate.set()
    results = await asyncio.gather(*tasks)

    assert calls == 1, "8 concurrent misses must trigger exactly ONE loader call"
    assert all(r is results[0] for r in results), "all waiters get the same object"


@pytest.mark.asyncio
async def test_exception_propagates_and_is_not_cached():
    calls = 0

    async def flaky():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        return {"ok": True}

    sf = SingleFlightTTL(ttl_seconds=60.0)
    with pytest.raises(RuntimeError, match="boom"):
        await sf.get_or_load("k", flaky)
    # A failed miss caches nothing → the next call retries and succeeds.
    out = await sf.get_or_load("k", flaky)
    assert out == {"ok": True}
    assert calls == 2, "error must not be cached; second call recomputes"


@pytest.mark.asyncio
async def test_concurrent_waiters_all_see_the_exception():
    calls = 0
    gate = asyncio.Event()

    async def boom_loader():
        nonlocal calls
        calls += 1
        await gate.wait()
        raise ValueError("shared failure")

    sf = SingleFlightTTL(ttl_seconds=60.0)
    tasks = [asyncio.create_task(sf.get_or_load("k", boom_loader)) for _ in range(5)]
    await asyncio.sleep(0.01)
    gate.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)

    assert calls == 1, "coalesced — one loader run"
    assert all(isinstance(r, ValueError) for r in results), "every waiter re-raises"


@pytest.mark.asyncio
async def test_none_value_is_cached_not_recomputed():
    """A loader that legitimately returns None must be a cache HIT next time
    (values are wrapped so stored-None is distinguishable from a miss)."""
    calls = 0

    async def loader():
        nonlocal calls
        calls += 1
        return None

    sf = SingleFlightTTL(ttl_seconds=60.0)
    assert await sf.get_or_load("k", loader) is None
    assert await sf.get_or_load("k", loader) is None
    assert calls == 1, "stored None must not be mistaken for a miss and recomputed"


@pytest.mark.asyncio
async def test_owner_cancellation_does_not_hang_waiters():
    """If the flight owner's task is cancelled mid-load, a coalesced waiter must
    be released (with CancelledError) — never left hanging on a dead future."""
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()  # owner is cancelled while parked here
        return {"v": 1}

    sf = SingleFlightTTL(ttl_seconds=60.0)
    owner = asyncio.create_task(sf.get_or_load("k", slow))
    await started.wait()
    waiter = asyncio.create_task(sf.get_or_load("k", slow))
    await asyncio.sleep(0.01)  # let the waiter coalesce onto the in-flight future
    owner.cancel()

    # The waiter must resolve promptly (TimeoutError here would prove a hang).
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(waiter, timeout=1.0)
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert calls == 1, "single-flight: only the owner ran the loader"


@pytest.mark.asyncio
async def test_clear_drops_cache():
    calls = 0

    async def loader():
        nonlocal calls
        calls += 1
        return {"n": calls}

    sf = SingleFlightTTL(ttl_seconds=60.0)
    await sf.get_or_load("k", loader)
    sf.clear()
    await sf.get_or_load("k", loader)
    assert calls == 2, "clear() forces a recompute on the next call"
