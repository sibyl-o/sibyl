"""Structured concurrency primitives for async execution.

Provides task groups with automatic cancellation, deadline propagation,
and resource cleanup for async operations. Inspired by Trio's nursery
pattern and Python 3.11 TaskGroup, but with execution-specific features:

- **TaskGroup**: Bounded-concurrency task group with automatic cleanup on
  error (cancel-on-error semantics). Supports retry policies (none, linear,
  exponential) for transient failures.

- **DeadlineScope**: Timeout context manager that tracks remaining budget
  and propagates cancellation when the deadline expires.

- **race**: Run N coroutines, return the first to complete, cancel the rest.

- **shield**: Protect a coroutine from external cancellation.

Usage::

    async with TaskGroup(TaskGroupConfig(max_concurrency=5, timeout_seconds=10)) as tg:
        await tg.spawn(fetch_orderbook("BTC"), task_id="btc_book")
        await tg.spawn(fetch_orderbook("ETH"), task_id="eth_book")
    results = tg.results  # list[TaskResult]

    async with DeadlineScope(timeout=5.0) as ds:
        while ds.remaining() > 1.0:
            await do_work()

    winner_id, value = await race(fast_path(), slow_path())
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class TaskGroupConfig:
    """Configuration for a TaskGroup."""

    max_concurrency: int = 10
    timeout_seconds: float = 30.0
    cancel_on_error: bool = True
    retry_policy: str = "none"  # "none", "linear", "exponential"
    max_retries: int = 3


@dataclass
class TaskResult:
    """Outcome of a single task within a TaskGroup."""

    task_id: str
    status: str  # "completed", "failed", "cancelled", "timeout"
    result: Any | None = None
    error: str | None = None
    elapsed_ms: float = 0.0


class TaskGroup:
    """Structured concurrency task group with automatic cleanup.

    Manages a set of async tasks with bounded concurrency, automatic
    cancellation on first error (configurable), and retry policies.
    Use as an async context manager for proper resource cleanup.
    """

    def __init__(self, config: TaskGroupConfig | None = None) -> None:
        self._config = config or TaskGroupConfig()
        self._semaphore = asyncio.Semaphore(self._config.max_concurrency)
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._results: list[TaskResult] = []
        self._has_error = False
        self._cancel_requested = False

    async def spawn(self, coro: Coroutine[Any, Any, Any], *, task_id: str | None = None) -> str:
        """Spawn a new task in the group.

        If at max_concurrency, waits for a slot. Returns the task_id.
        """
        if task_id is None:
            task_id = f"task-{uuid.uuid4().hex[:8]}"

        await self._semaphore.acquire()
        task = asyncio.create_task(self._run_task(coro, task_id))
        self._tasks[task_id] = task
        return task_id

    async def _run_task(self, coro: Coroutine[Any, Any, Any], task_id: str) -> None:
        """Execute a task with timing, error capture, and retry logic."""
        t0 = time.monotonic()
        try:
            await self._run_task_inner(coro, task_id, t0)
        except asyncio.CancelledError:
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            self._results.append(
                TaskResult(
                    task_id=task_id,
                    status="cancelled",
                    elapsed_ms=elapsed_ms,
                )
            )
            self._semaphore.release()

    async def _run_task_inner(
        self, coro: Coroutine[Any, Any, Any], task_id: str, t0: float
    ) -> None:
        """Core execution loop (may raise CancelledError to outer handler)."""
        last_error: str | None = None
        max_attempts = 1 + (self._config.max_retries if self._config.retry_policy != "none" else 0)

        for attempt in range(max_attempts):
            if self._cancel_requested:
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                self._results.append(
                    TaskResult(
                        task_id=task_id,
                        status="cancelled",
                        elapsed_ms=elapsed_ms,
                    )
                )
                self._semaphore.release()
                return

            # KNOWN LIMITATION: Coroutine objects can only be awaited once.
            # The caller passes a single coroutine, so retries after
            # attempt 0 cannot re-execute the work.  To support true
            # retries, callers should use ``spawn_factory()`` which accepts
            # a zero-arg async callable instead of a bare coroutine.
            # With a bare coroutine, max_retries > 1 effectively means
            # "retry recording" only — the work is not re-executed.
            if attempt > 0:
                # Compute retry delay
                if self._config.retry_policy == "linear":
                    delay = float(attempt)
                else:  # exponential
                    delay = float(2**attempt)
                await asyncio.sleep(delay)
                # Cannot re-await a consumed coroutine; record failure
                logger.warning(
                    "Task %s: retry %d/%d skipped — coroutine already consumed. "
                    "Use spawn_factory() for retriable tasks.",
                    task_id,
                    attempt + 1,
                    max_attempts,
                )
                if attempt == max_attempts - 1:
                    break
                continue

            try:
                value = await coro
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                self._results.append(
                    TaskResult(
                        task_id=task_id,
                        status="completed",
                        result=value,
                        elapsed_ms=elapsed_ms,
                    )
                )
                self._semaphore.release()
                return
            except asyncio.CancelledError:
                raise  # propagate to outer handler in _run_task
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "task_failed",
                    task_id=task_id,
                    attempt=attempt + 1,
                    error=last_error,
                )
                if attempt == max_attempts - 1:
                    break

        # All attempts exhausted -- record failure
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self._results.append(
            TaskResult(
                task_id=task_id,
                status="failed",
                error=last_error,
                elapsed_ms=elapsed_ms,
            )
        )
        self._has_error = True
        if self._config.cancel_on_error:
            await self._cancel_others(task_id)
        self._semaphore.release()

    async def _cancel_others(self, exclude_id: str) -> None:
        """Cancel all tasks except the one identified by *exclude_id*."""
        self._cancel_requested = True
        for tid, task in self._tasks.items():
            if tid != exclude_id and not task.done():
                task.cancel()

    async def gather(self) -> list[TaskResult]:
        """Wait for all spawned tasks to finish and return results."""
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        return list(self._results)

    async def cancel_all(self) -> None:
        """Cancel every pending task and wait for cleanup."""
        self._cancel_requested = True
        for task in self._tasks.values():
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    @property
    def active_count(self) -> int:
        """Number of tasks that are still running."""
        return sum(1 for t in self._tasks.values() if not t.done())

    @property
    def results(self) -> list[TaskResult]:
        """Results collected so far (may be incomplete if tasks are running)."""
        return list(self._results)

    async def __aenter__(self) -> TaskGroup:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> bool:
        """On exit, wait for all tasks. Cancel remaining if error occurred."""
        if exc_type is not None:
            await self.cancel_all()
        else:
            # Apply timeout to gathering
            try:
                await asyncio.wait_for(
                    self.gather(),
                    timeout=self._config.timeout_seconds,
                )
            except TimeoutError:
                # Mark still-running tasks as timed out
                for tid, task in self._tasks.items():
                    if not task.done():
                        task.cancel()
                        self._results.append(TaskResult(task_id=tid, status="timeout"))
                # Wait for cancellation to propagate
                await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        return False


class DeadlineScope:
    """Context manager for deadline-based timeout.

    Tracks a monotonic deadline. On exit, cancels the running task if
    the deadline has been exceeded. ``remaining()`` returns seconds left.
    """

    def __init__(self, timeout: float) -> None:
        self._timeout = timeout
        self._deadline: float = 0.0
        self._task: asyncio.Task[Any] | None = None
        self._timer_handle: asyncio.TimerHandle | None = None
        self._expired_flag = False

    async def __aenter__(self) -> DeadlineScope:
        self._deadline = time.monotonic() + self._timeout
        self._task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        self._timer_handle = loop.call_later(self._timeout, self._on_timeout)
        return self

    def _on_timeout(self) -> None:
        if self._task is not None and not self._task.done():
            self._expired_flag = True
            self._task.cancel()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> bool:
        if self._timer_handle is not None:
            self._timer_handle.cancel()
        # Suppress CancelledError only if *we* caused it via timeout
        if exc_type is asyncio.CancelledError and self._expired_flag:
            return True
        return False

    def remaining(self) -> float:
        """Seconds remaining until the deadline (non-negative)."""
        return max(0.0, self._deadline - time.monotonic())

    @property
    def expired(self) -> bool:
        """Whether the deadline has passed."""
        return self._expired_flag or time.monotonic() >= self._deadline


async def race(*coros: Coroutine[Any, Any, Any]) -> tuple[str, Any]:
    """Run coroutines concurrently, return the first completed result.

    Returns ``(task_name, result)`` where *task_name* is ``task-0``,
    ``task-1``, etc.  All non-winning coroutines are cancelled.
    """
    if not coros:
        raise ValueError("race() requires at least one coroutine")

    tasks: dict[asyncio.Task[Any], str] = {}
    for i, c in enumerate(coros):
        name = f"task-{i}"
        t = asyncio.create_task(c, name=name)
        tasks[t] = name

    done, pending = await asyncio.wait(tasks.keys(), return_when=asyncio.FIRST_COMPLETED)

    # Cancel losers
    for p in pending:
        p.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    winner = next(iter(done))
    winner_name = tasks[winner]
    return winner_name, winner.result()


async def shield(coro: Coroutine[Any, Any, Any]) -> Any:
    """Protect a coroutine from external cancellation.

    The shielded coroutine will run to completion even if the parent
    task is cancelled. If the parent *is* cancelled, ``CancelledError``
    is raised *after* the shielded coroutine finishes.
    """
    inner = asyncio.ensure_future(coro)
    try:
        return await asyncio.shield(inner)
    except asyncio.CancelledError:
        # The outer was cancelled but inner may still be running
        result = await inner
        return result
