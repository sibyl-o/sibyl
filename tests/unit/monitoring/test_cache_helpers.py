"""Unit tests for ``SingleFlightTTL`` — the read-only-composite cache helper.

Pins the properties the 2026-07-11 perf work relies on and the adversarial
review flagged: TTL memoisation, single-flight coalescing of concurrent misses,
exceptions propagate to every waiter and are NEVER cached, and ``clear()``.
Since the DB-16 PRS fold: cancelling one requester (the owner included) never cancels
the shared fetch, and a failed fetch nobody is left to see logs nothing.
"""

from __future__ import annotations

import asyncio
import gc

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


def _parked_loader(result: object = None, *, fail: bool = False):
    """A loader that parks until ``release`` is set, then returns or raises."""
    started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def loader():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        if fail:
            raise RuntimeError("load failed")
        return result

    return loader, started, release, lambda: calls


@pytest.mark.asyncio
async def test_owner_cancellation_does_not_cancel_the_shared_flight():
    """DB-16 PRS fold: the request that started the flight being cancelled (a client
    disconnect) cancels only that request. The fetch runs on, the waiter gets its
    result, and the result is cached. (Before: the owner's cancel cancelled the flight
    and every waiter got CancelledError.)"""
    loader, started, release, calls = _parked_loader({"v": 1})
    sf = SingleFlightTTL(ttl_seconds=60.0)
    owner = asyncio.create_task(sf.get_or_load("k", loader))
    await started.wait()
    waiter = asyncio.create_task(sf.get_or_load("k", loader))
    await asyncio.sleep(0.01)  # let the waiter coalesce onto the in-flight fetch
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    release.set()

    assert await asyncio.wait_for(waiter, timeout=1.0) == {"v": 1}
    assert await sf.get_or_load("k", loader) == {"v": 1}
    assert calls() == 1, "one fetch, and its result was cached despite the owner's cancel"


@pytest.mark.asyncio
async def test_one_waiter_cancelled_leaves_the_owner_and_the_others_unaffected():
    loader, started, release, calls = _parked_loader({"v": 2})
    sf = SingleFlightTTL(ttl_seconds=60.0)
    owner = asyncio.create_task(sf.get_or_load("k", loader))
    await started.wait()
    gone, stays = (asyncio.create_task(sf.get_or_load("k", loader)) for _ in range(2))
    await asyncio.sleep(0.01)
    gone.cancel()
    with pytest.raises(asyncio.CancelledError):
        await gone
    release.set()

    assert await asyncio.wait_for(owner, timeout=1.0) == {"v": 2}
    assert await asyncio.wait_for(stays, timeout=1.0) == {"v": 2}
    assert calls() == 1


def _never_retrieved(loop: asyncio.AbstractEventLoop) -> list[dict]:
    """Capture the loop's "exception was never retrieved" reports (asyncio sends them
    to the loop's exception handler when an unretrieved future is collected)."""
    seen: list[dict] = []
    loop.set_exception_handler(lambda _loop, ctx: seen.append(ctx))
    return seen


async def _collect() -> None:
    for _ in range(3):
        await asyncio.sleep(0)  # let done-callbacks run
    gc.collect()


@pytest.mark.asyncio
async def test_a_lone_failed_flight_logs_no_never_retrieved_error():
    """One caller, a failing loader: the caller gets the error and asyncio logs nothing.
    (Before: the flight future held the exception with no one awaiting it, so every such
    failure logged "Future exception was never retrieved".)"""
    loop = asyncio.get_running_loop()
    seen = _never_retrieved(loop)
    try:

        async def boom():
            raise RuntimeError("load failed")

        sf = SingleFlightTTL(ttl_seconds=60.0)
        with pytest.raises(RuntimeError, match="load failed"):
            await sf.get_or_load("k", boom)
        await _collect()
        assert [c.get("message") for c in seen] == []
    finally:
        loop.set_exception_handler(None)


@pytest.mark.asyncio
async def test_a_failed_flight_whose_requesters_all_left_logs_nothing_and_caches_nothing():
    loop = asyncio.get_running_loop()
    seen = _never_retrieved(loop)
    try:
        loader, started, release, calls = _parked_loader(fail=True)
        sf = SingleFlightTTL(ttl_seconds=60.0)
        owner = asyncio.create_task(sf.get_or_load("k", loader))
        await started.wait()
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        release.set()  # the fetch now fails with no requester left to see it
        await _collect()
        assert [c.get("message") for c in seen] == []

        async def ok():
            return {"ok": True}

        assert await sf.get_or_load("k", ok) == {"ok": True}, "the error was not cached"
        assert calls() == 1
    finally:
        loop.set_exception_handler(None)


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
