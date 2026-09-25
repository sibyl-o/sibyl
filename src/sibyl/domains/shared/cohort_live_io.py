"""One event loop per cohort daemon, owning its Kalshi client (#2338).

The cohort shadow daemons (``scripts/run_{nfl,mlb,nhl}_cohort_shadow.py``) are SYNC loops that
scan Kalshi with an ASYNC client. They used to wrap each scan in ``asyncio.run(...)``: a NEW
event loop per cycle, closed on exit. The client's ``httpx.AsyncClient`` pools connections,
and a pooled connection is bound to the loop that opened it. When Kalshi dropped an idle
pooled connection BETWEEN cycles, the next cycle's pool tried to close it through the dead
loop and raised ``RuntimeError: Event loop is closed``. The scanner caught that per series,
so the first series of EVERY cycle came back empty: for nfl that is ``KXNFLGAME``, the series
with every game market.

:class:`PersistentLoop` keeps ONE loop for the daemon's lifetime, so pooled connections stay on
a live loop. :func:`run_daemon` makes shutdown close the client and then the loop, on the
normal exit AND on ``SIGTERM`` (``systemctl stop``), whose default action would kill the
process without running any cleanup.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Callable, Coroutine, Iterator
from typing import Any, Protocol, TypeVar

T = TypeVar("T")


class _ClosableClient(Protocol):
    async def close(self) -> None: ...


class _Daemon(Protocol):
    def run_forever(self, *, max_cycles: int | None = None) -> None: ...


class PersistentLoop:
    """One event loop that outlives every scan cycle, and the async client bound to it."""

    def __init__(self, client: _ClosableClient) -> None:
        self._client = client
        self._loop = asyncio.new_event_loop()

    @property
    def closed(self) -> bool:
        return self._loop.is_closed()

    def run(self, coro: Coroutine[Any, Any, T]) -> T:
        """Run one scan on the daemon's loop (never a fresh one)."""
        return self._loop.run_until_complete(coro)

    def close(self) -> None:
        """Cancel what is still pending, close the client ON this loop, then the loop.

        Idempotent. The client closes first, while its loop is still open: closing its
        pooled connections needs that loop.
        """
        if self._loop.is_closed():
            return
        try:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:  # load-bearing: gather() with NO awaitables needs a CURRENT loop,
                # which this one never is (it is not set as the thread's loop)
                self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self._loop.run_until_complete(self._client.close())
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
        finally:
            self._loop.close()


@contextlib.contextmanager
def _sigterm_exits() -> Iterator[None]:
    """``SIGTERM`` raises ``SystemExit(0)`` (a clean stop) so the caller's ``finally`` runs.

    The handler is installed only for the block and the previous one restored after.
    Signal handlers run in the main thread, which is where the daemons run.
    """

    def _exit(signum: int, frame: Any) -> None:
        raise SystemExit(0)

    previous = signal.signal(signal.SIGTERM, _exit)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def run_daemon(daemon: _Daemon, *, max_cycles: int | None, close: Callable[[], None]) -> None:
    """Run the daemon until it returns or is stopped, then ALWAYS ``close()`` its live IO."""
    with _sigterm_exits():
        try:
            daemon.run_forever(max_cycles=max_cycles)
        finally:
            close()
