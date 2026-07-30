"""Unit tests for the dashboard's periodic opportunities-refresh loop.

`_run_opportunities_refresh_loop` keeps the Sports page's snapshot cache
fresh on a long-lived dashboard process. These tests cover the two failure
modes it exists to prevent — the cache never refreshing after boot, and a
single scanner failure killing the refresh task for the whole process — plus
clean cancellation on lifespan shutdown.
"""

from __future__ import annotations

import asyncio

import pytest

from sibyl.monitoring.ops_dashboard import _run_opportunities_refresh_loop


class _FakeCache:
    """Records refresh() calls; can be told to raise on the first N calls."""

    def __init__(self, *, stale_after_s: float = 0.001, raise_first_n: int = 0) -> None:
        self.stale_after_s = stale_after_s
        self.refresh_calls = 0
        self._raise_first_n = raise_first_n

    async def refresh(self, *, only_domain: str | None = None):  # noqa: ANN202
        self.refresh_calls += 1
        if self.refresh_calls <= self._raise_first_n:
            raise RuntimeError("scanner exploded")
        return None


async def _wait_for(predicate, *, timeout: float = 15.0, step: float = 0.005) -> bool:
    """Poll until predicate() is truthy or timeout elapses.

    The timeout is a FAILSAFE, not a measurement: the poll returns the instant
    the predicate holds, so a generous bound costs nothing when the code works
    and only decides how long a genuine hang takes to report. The previous 2.0 s
    was tight enough to be a measurement — `test_survives_refresh_exception`
    (which needs three event-loop turns) failed on PR #1572, a change to ops
    *shell scripts* that cannot touch this module, and passed 3/3 locally in
    ~0.12 s. gmk runs eight concurrent CI jobs alongside the paper-trading
    flywheel, so an asyncio task can simply not be scheduled for seconds.

    If a future regression really does hang the loop, this still fails — 13 s
    later, with the same message.
    """
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(step)
    return bool(predicate())


async def _cancel(task: asyncio.Task) -> None:
    """Cancel a loop task and confirm it unwinds via CancelledError."""
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


class TestOpportunitiesRefreshLoop:
    @pytest.mark.asyncio
    async def test_refreshes_repeatedly(self):
        # The fake cache records every refresh the loop drives.
        cache = _FakeCache(stale_after_s=0.001)
        task = asyncio.create_task(
            _run_opportunities_refresh_loop(lambda: cache, initial_delay_s=0.0)
        )
        try:
            assert await _wait_for(lambda: cache.refresh_calls >= 3)
        finally:
            await _cancel(task)
        # Warm refresh + at least two periodic refreshes recorded.
        assert cache.refresh_calls >= 3

    @pytest.mark.asyncio
    async def test_survives_refresh_exception(self):
        # First refresh raises; the loop must keep going and refresh again
        # rather than dying and freezing the snapshot for the whole process.
        cache = _FakeCache(stale_after_s=0.001, raise_first_n=1)
        task = asyncio.create_task(
            _run_opportunities_refresh_loop(lambda: cache, initial_delay_s=0.0)
        )
        try:
            survived = await _wait_for(lambda: cache.refresh_calls >= 3)
        finally:
            await _cancel(task)
        assert survived, "loop died after refresh() raised"
        assert cache.refresh_calls >= 3

    @pytest.mark.asyncio
    async def test_cancels_cleanly(self):
        # Long interval: after the first refresh the loop parks in sleep, so
        # cancellation exercises the mid-sleep teardown path (lifespan shutdown).
        cache = _FakeCache(stale_after_s=30.0)
        task = asyncio.create_task(
            _run_opportunities_refresh_loop(lambda: cache, initial_delay_s=0.0)
        )
        assert await _wait_for(lambda: cache.refresh_calls >= 1)
        await _cancel(task)
        assert task.cancelled()

    @pytest.mark.asyncio
    async def test_initial_delay_gates_first_refresh(self):
        # With a long initial delay the loop must not refresh before it elapses.
        cache = _FakeCache(stale_after_s=0.001)
        task = asyncio.create_task(
            _run_opportunities_refresh_loop(lambda: cache, initial_delay_s=30.0)
        )
        try:
            await asyncio.sleep(0.02)  # let the task reach its initial sleep
            assert cache.refresh_calls == 0
        finally:
            await _cancel(task)

    @pytest.mark.asyncio
    async def test_falls_back_to_default_interval_without_attr(self):
        # A cache lacking a stale_after_s attribute must not crash the loop —
        # it falls back to default_interval_s. (The real SnapshotCache exposes
        # the property; this guards the getattr fallback.) refresh() paces
        # itself so default_interval_s=0 doesn't spin.
        class _NoIntervalCache:
            def __init__(self) -> None:
                self.refresh_calls = 0

            async def refresh(self, *, only_domain: str | None = None):  # noqa: ANN202
                self.refresh_calls += 1
                await asyncio.sleep(0.001)

        cache = _NoIntervalCache()
        task = asyncio.create_task(
            _run_opportunities_refresh_loop(
                lambda: cache, initial_delay_s=0.0, default_interval_s=0
            )
        )
        try:
            assert await _wait_for(lambda: cache.refresh_calls >= 2)
        finally:
            await _cancel(task)
