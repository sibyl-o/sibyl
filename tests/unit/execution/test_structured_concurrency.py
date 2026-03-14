"""Tests for structured concurrency primitives."""

from __future__ import annotations

import asyncio
import time

import pytest

from sibyl.execution.structured_concurrency import (
    DeadlineScope,
    TaskGroup,
    TaskGroupConfig,
    TaskResult,
    race,
    shield,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def succeed(value: int = 42, delay: float = 0.0) -> int:
    if delay:
        await asyncio.sleep(delay)
    return value


async def fail(msg: str = "boom", delay: float = 0.0) -> None:
    if delay:
        await asyncio.sleep(delay)
    raise RuntimeError(msg)


async def slow(seconds: float = 10.0) -> str:
    await asyncio.sleep(seconds)
    return "done"


# ---------------------------------------------------------------------------
# TaskGroupConfig
# ---------------------------------------------------------------------------


class TestTaskGroupConfig:
    def test_defaults(self):
        cfg = TaskGroupConfig()
        assert cfg.max_concurrency == 10
        assert cfg.timeout_seconds == 30.0
        assert cfg.cancel_on_error is True
        assert cfg.retry_policy == "none"
        assert cfg.max_retries == 3

    def test_custom_values(self):
        cfg = TaskGroupConfig(
            max_concurrency=5,
            timeout_seconds=60.0,
            cancel_on_error=False,
            retry_policy="exponential",
            max_retries=5,
        )
        assert cfg.max_concurrency == 5
        assert cfg.timeout_seconds == 60.0
        assert cfg.cancel_on_error is False
        assert cfg.retry_policy == "exponential"
        assert cfg.max_retries == 5

    def test_frozen(self):
        cfg = TaskGroupConfig()
        with pytest.raises(AttributeError):
            cfg.max_concurrency = 20  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TaskResult
# ---------------------------------------------------------------------------


class TestTaskResult:
    def test_completed(self):
        r = TaskResult(task_id="t1", status="completed", result=99, elapsed_ms=5.0)
        assert r.task_id == "t1"
        assert r.status == "completed"
        assert r.result == 99
        assert r.error is None
        assert r.elapsed_ms == 5.0

    def test_failed(self):
        r = TaskResult(task_id="t2", status="failed", error="RuntimeError: boom")
        assert r.status == "failed"
        assert r.error == "RuntimeError: boom"
        assert r.result is None


# ---------------------------------------------------------------------------
# TaskGroup — basic
# ---------------------------------------------------------------------------


class TestTaskGroupBasic:
    @pytest.mark.asyncio
    async def test_empty_group_returns_empty(self):
        async with TaskGroup() as tg:
            pass
        assert tg.results == []

    @pytest.mark.asyncio
    async def test_single_success(self):
        async with TaskGroup() as tg:
            tid = await tg.spawn(succeed(7), task_id="s1")
        assert tid == "s1"
        results = tg.results
        assert len(results) == 1
        assert results[0].status == "completed"
        assert results[0].result == 7

    @pytest.mark.asyncio
    async def test_multiple_successes(self):
        async with TaskGroup() as tg:
            await tg.spawn(succeed(1), task_id="a")
            await tg.spawn(succeed(2), task_id="b")
            await tg.spawn(succeed(3), task_id="c")
        results = tg.results
        assert len(results) == 3
        assert all(r.status == "completed" for r in results)
        values = {r.task_id: r.result for r in results}
        assert values == {"a": 1, "b": 2, "c": 3}

    @pytest.mark.asyncio
    async def test_failed_task_status(self):
        cfg = TaskGroupConfig(cancel_on_error=False)
        async with TaskGroup(cfg) as tg:
            await tg.spawn(fail("oops"), task_id="f1")
        results = tg.results
        assert len(results) == 1
        assert results[0].status == "failed"
        assert "oops" in results[0].error  # type: ignore[operator]

    @pytest.mark.asyncio
    async def test_elapsed_ms_positive(self):
        async with TaskGroup() as tg:
            await tg.spawn(succeed(1, delay=0.01), task_id="t")
        assert tg.results[0].elapsed_ms > 0.0

    @pytest.mark.asyncio
    async def test_auto_generated_task_id(self):
        async with TaskGroup() as tg:
            tid = await tg.spawn(succeed(1))
        assert tid.startswith("task-")
        assert len(tid) == 13  # "task-" + 8 hex chars


# ---------------------------------------------------------------------------
# TaskGroup — cancel_on_error
# ---------------------------------------------------------------------------


class TestTaskGroupCancellation:
    @pytest.mark.asyncio
    async def test_cancel_on_error_cancels_remaining(self):
        """When cancel_on_error=True, a failing task cancels slow siblings."""
        cfg = TaskGroupConfig(cancel_on_error=True, timeout_seconds=5.0)
        async with TaskGroup(cfg) as tg:
            # Spawn slow task first so it starts before the failer
            await tg.spawn(slow(10.0), task_id="slowpoke")
            await asyncio.sleep(0.01)  # let slowpoke start
            await tg.spawn(fail("fast-fail"), task_id="failer")
        statuses = {r.task_id: r.status for r in tg.results}
        assert statuses["failer"] == "failed"
        assert statuses["slowpoke"] in ("cancelled", "timeout")

    @pytest.mark.asyncio
    async def test_cancel_on_error_false_lets_all_finish(self):
        """When cancel_on_error=False, all tasks run to completion."""
        cfg = TaskGroupConfig(cancel_on_error=False, timeout_seconds=5.0)
        async with TaskGroup(cfg) as tg:
            await tg.spawn(fail("err"), task_id="failer")
            await tg.spawn(succeed(42, delay=0.05), task_id="ok")
        statuses = {r.task_id: r.status for r in tg.results}
        assert statuses["failer"] == "failed"
        assert statuses["ok"] == "completed"

    @pytest.mark.asyncio
    async def test_cancel_all(self):
        tg = TaskGroup(TaskGroupConfig(timeout_seconds=10.0))
        await tg.spawn(slow(10.0), task_id="s1")
        await tg.spawn(slow(10.0), task_id="s2")
        await asyncio.sleep(0.01)
        await tg.cancel_all()
        assert all(r.status == "cancelled" for r in tg.results)


# ---------------------------------------------------------------------------
# TaskGroup — concurrency
# ---------------------------------------------------------------------------


class TestTaskGroupConcurrency:
    @pytest.mark.asyncio
    async def test_max_concurrency_limits_parallelism(self):
        """With max_concurrency=1 tasks run sequentially."""
        cfg = TaskGroupConfig(max_concurrency=1, timeout_seconds=5.0)
        order: list[str] = []

        async def track(name: str) -> str:
            order.append(f"{name}-start")
            await asyncio.sleep(0.02)
            order.append(f"{name}-end")
            return name

        async with TaskGroup(cfg) as tg:
            await tg.spawn(track("a"), task_id="a")
            await tg.spawn(track("b"), task_id="b")

        # With concurrency=1, 'a' must finish before 'b' starts
        assert order.index("a-end") < order.index("b-start")

    @pytest.mark.asyncio
    async def test_active_count(self):
        cfg = TaskGroupConfig(timeout_seconds=5.0)
        tg = TaskGroup(cfg)
        assert tg.active_count == 0
        await tg.spawn(slow(5.0), task_id="x")
        await asyncio.sleep(0.01)
        assert tg.active_count == 1
        await tg.cancel_all()
        assert tg.active_count == 0


# ---------------------------------------------------------------------------
# TaskGroup — gather
# ---------------------------------------------------------------------------


class TestTaskGroupGather:
    @pytest.mark.asyncio
    async def test_gather_returns_results(self):
        tg = TaskGroup()
        await tg.spawn(succeed(10), task_id="g1")
        await tg.spawn(succeed(20), task_id="g2")
        results = await tg.gather()
        assert len(results) == 2
        assert all(r.status == "completed" for r in results)


# ---------------------------------------------------------------------------
# TaskGroup — retry
# ---------------------------------------------------------------------------


class TestTaskGroupRetry:
    @pytest.mark.asyncio
    async def test_retry_linear_records_failure(self):
        """With linear retry, a failing task eventually records 'failed'."""
        cfg = TaskGroupConfig(
            retry_policy="linear",
            max_retries=2,
            cancel_on_error=False,
            timeout_seconds=10.0,
        )
        async with TaskGroup(cfg) as tg:
            await tg.spawn(fail("retry-me"), task_id="r1")
        results = tg.results
        assert len(results) == 1
        assert results[0].status == "failed"
        assert "retry-me" in results[0].error  # type: ignore[operator]

    @pytest.mark.asyncio
    async def test_retry_exponential_records_failure(self):
        cfg = TaskGroupConfig(
            retry_policy="exponential",
            max_retries=1,
            cancel_on_error=False,
            timeout_seconds=10.0,
        )
        async with TaskGroup(cfg) as tg:
            await tg.spawn(fail("exp-fail"), task_id="r2")
        assert tg.results[0].status == "failed"

    @pytest.mark.asyncio
    async def test_no_retry_by_default(self):
        cfg = TaskGroupConfig(cancel_on_error=False, timeout_seconds=5.0)
        async with TaskGroup(cfg) as tg:
            await tg.spawn(fail("no-retry"), task_id="nr")
        assert len(tg.results) == 1
        assert tg.results[0].status == "failed"


# ---------------------------------------------------------------------------
# DeadlineScope
# ---------------------------------------------------------------------------


class TestDeadlineScope:
    @pytest.mark.asyncio
    async def test_remaining_decreases(self):
        async with DeadlineScope(timeout=1.0) as ds:
            r1 = ds.remaining()
            await asyncio.sleep(0.05)
            r2 = ds.remaining()
        assert r2 < r1

    @pytest.mark.asyncio
    async def test_expired_false_initially(self):
        async with DeadlineScope(timeout=10.0) as ds:
            assert not ds.expired

    @pytest.mark.asyncio
    async def test_timeout_cancels_work(self):
        t0 = time.monotonic()
        async with DeadlineScope(timeout=0.1) as ds:
            await asyncio.sleep(10.0)  # should be cancelled
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
        assert ds.expired

    @pytest.mark.asyncio
    async def test_no_timeout_when_work_finishes_fast(self):
        async with DeadlineScope(timeout=5.0) as ds:
            await asyncio.sleep(0.01)
        assert not ds.expired
        assert ds.remaining() > 4.0


# ---------------------------------------------------------------------------
# race()
# ---------------------------------------------------------------------------


class TestRace:
    @pytest.mark.asyncio
    async def test_returns_first_completed(self):
        name, value = await race(
            succeed(1, delay=0.01),
            slow(10.0),
        )
        assert name == "task-0"
        assert value == 1

    @pytest.mark.asyncio
    async def test_cancels_losers(self):
        """Slow tasks should be cancelled after the winner finishes."""
        t0 = time.monotonic()
        _, value = await race(
            succeed(99, delay=0.01),
            slow(10.0),
            slow(10.0),
        )
        elapsed = time.monotonic() - t0
        assert value == 99
        assert elapsed < 1.0

    @pytest.mark.asyncio
    async def test_empty_raises(self):
        with pytest.raises(ValueError, match="at least one"):
            await race()

    @pytest.mark.asyncio
    async def test_single_coroutine(self):
        name, value = await race(succeed(7))
        assert name == "task-0"
        assert value == 7


# ---------------------------------------------------------------------------
# shield()
# ---------------------------------------------------------------------------


class TestShield:
    @pytest.mark.asyncio
    async def test_shield_returns_result(self):
        result = await shield(succeed(55))
        assert result == 55

    @pytest.mark.asyncio
    async def test_shield_propagates_error(self):
        with pytest.raises(RuntimeError, match="boom"):
            await shield(fail("boom"))
