"""Tests for WebSocket reboot timer (Step 7).

Verifies:
- WS reboot loop (sleep then retry after max reconnects exhausted)
- Dead alert fires when WS has been dead too long
- Successful reconnect clears death state
- Stats include ws_dead_seconds
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.execution.streaming_trader import StreamingConfig, StreamingTrader

pytestmark = pytest.mark.anyio


def _make_streaming_trader(
    *,
    max_reconnect: int = 2,
    reboot_interval: float = 0.05,
    dead_alert: float = 0.02,
) -> tuple[StreamingTrader, AsyncMock]:
    """Build a StreamingTrader with mock WS and short timers."""
    live_trader = MagicMock()
    live_trader.stats = {"cycles": 0}
    live_trader._config = MagicMock()
    live_trader._config.poll_interval_seconds = 5.0

    ws = AsyncMock()

    config = StreamingConfig(
        reconnect_delay_seconds=0.01,
        max_reconnect_attempts=max_reconnect,
        ws_reboot_interval_seconds=reboot_interval,
        ws_dead_alert_seconds=dead_alert,
    )

    trader = StreamingTrader(live_trader, ws_client=ws, config=config)
    return trader, ws


class TestWSRebootLoop:
    """Verify WS reboots after max reconnect attempts."""

    async def test_reboot_resets_reconnect_count(self):
        """After reboot sleep, reconnect count should reset to 0.

        Deterministic-by-iteration: the loop is driven by *how many times*
        ``connect`` is invoked, not by a wall-clock ``wait_for`` window. The
        3rd connect raises ``CancelledError`` — which ``_ws_loop`` treats as
        its termination signal (``except asyncio.CancelledError: break``) —
        so the loop always ends after exactly:
            connect#1 -> count=1 (<=max, no reboot)
            connect#2 -> count=2 (>max=1) -> set _ws_died_at, reboot, count:=0
            connect#3 -> CancelledError -> break (before increment)
        This removes the CI-scheduler dependence that flaked PR #74 round 2
        (``assert 2 > 2``) and audit TODO #29 — see git history of this file.
        """
        trader, ws = _make_streaming_trader(
            max_reconnect=1,
            reboot_interval=0.02,
        )

        call_count = 0

        async def _connect():
            nonlocal call_count
            call_count += 1
            if call_count >= 3:
                # Terminate the loop deterministically once we have observed
                # the post-reboot retry (connect#3), regardless of timing.
                raise asyncio.CancelledError
            raise ConnectionError("test disconnect")

        ws.connect.side_effect = _connect
        ws.on_ticker = None
        ws.on_fill = None
        ws.on_disconnect = None

        # Safety ceiling only — termination is driven by the sentinel above,
        # not by this timeout, so runner contention cannot flake it.
        try:
            await asyncio.wait_for(trader._ws_loop(), timeout=5.0)
        except (TimeoutError, asyncio.CancelledError):
            pass

        # Reboot engaged after exhausting max_reconnect=1 ...
        assert call_count == 3
        assert trader._ws_died_at is not None
        # ... and the reboot branch reset the counter to 0.
        assert trader._reconnect_count == 0

    async def test_reboot_disabled_breaks(self):
        """With reboot_interval=0, WS loop should exit after max retries."""
        trader, ws = _make_streaming_trader(
            max_reconnect=1,
            reboot_interval=0,
        )

        call_count = 0

        async def _connect():
            nonlocal call_count
            call_count += 1
            raise ConnectionError("permanent")

        ws.connect.side_effect = _connect
        ws.on_ticker = None
        ws.on_fill = None
        ws.on_disconnect = None

        # Self-terminating: reboot_interval=0 makes the loop ``break`` once
        # max_reconnect is exceeded. The 5s ceiling is a safety net against a
        # logic regression hanging CI, not the termination mechanism (1.0s was
        # tight enough to flake under runner starvation).
        await asyncio.wait_for(trader._ws_loop(), timeout=5.0)
        # 1 initial + 1 retry = 2 (max_reconnect=1 means break after 2nd)
        assert call_count == 2


class TestWSDeadAlert:
    """Verify dead alert fires when WS is down too long."""

    async def test_dead_alert_sets_flag(self):
        """After exceeding dead_alert_seconds, _ws_dead_alerted should be True.

        Deterministic-by-iteration. Phase L.19 tried to fix the flake by
        *bumping* the wall-clock thresholds (0.01->0.1s etc.), but that only
        widened the race — under self-hosted runner contention the loop still
        sometimes failed to reach the dead-alert check inside the ``wait_for``
        window (red main 2026-05-29).

        Instead we make the threshold trivially satisfiable (``dead_alert=0``,
        so *any* elapsed time exceeds it) and drive termination by connect
        count. ``_ws_died_at`` is stamped at connect#2's reboot branch; the
        awaited ``asyncio.sleep(reboot_interval)`` guarantees a strictly
        positive elapsed time before connect#3's dead-alert check runs, so the
        flag fires regardless of scheduler latency:
            connect#1 -> count=1 (<=max)
            connect#2 -> count=2 (>max) -> _ws_died_at set, reboot sleep
            connect#3 -> dead_secs >= reboot_interval > 0 -> alert fires
            connect#4 -> CancelledError -> break
        """
        trader, ws = _make_streaming_trader(
            max_reconnect=1,
            reboot_interval=0.01,
            dead_alert=0.0,
        )

        call_count = 0

        async def _connect():
            nonlocal call_count
            call_count += 1
            if call_count >= 4:
                raise asyncio.CancelledError
            raise ConnectionError("down")

        ws.connect.side_effect = _connect
        ws.on_ticker = None
        ws.on_fill = None
        ws.on_disconnect = None

        try:
            await asyncio.wait_for(trader._ws_loop(), timeout=5.0)
        except (TimeoutError, asyncio.CancelledError):
            pass

        assert trader._ws_died_at is not None
        assert trader._ws_dead_alerted is True


class TestWSReconnectClearsState:
    """Verify successful reconnect clears death state."""

    async def test_reconnect_clears_died_at(self):
        """Successful connect should reset _ws_died_at and _ws_dead_alerted.

        Deterministic-by-iteration: connects 1-3 fail (driving a reboot that
        stamps ``_ws_died_at``), connect#4 succeeds (clearing death state),
        connect#5 raises ``CancelledError`` to break the loop. Previously the
        clear-state asserts were guarded behind ``if call_count >= 4`` so that
        a timed-out loop passed vacuously — now they always execute.
            connect#1 -> count=1 (<=max=2)
            connect#2 -> count=2 (<=max)
            connect#3 -> count=3 (>max) -> _ws_died_at set, reboot, count:=0
            connect#4 -> success -> death state cleared, run_forever returns
            connect#5 -> CancelledError -> break
        """
        trader, ws = _make_streaming_trader(max_reconnect=2, reboot_interval=0.01)

        call_count = 0

        async def _connect():
            nonlocal call_count
            call_count += 1
            if call_count <= 3:
                raise ConnectionError("failing")
            if call_count >= 5:
                raise asyncio.CancelledError
            # 4th call succeeds (after reboot)

        async def _run_forever():
            # Simulate brief connection then exit
            await asyncio.sleep(0.01)

        ws.connect.side_effect = _connect
        ws.run_forever.side_effect = _run_forever
        ws.on_ticker = None
        ws.on_fill = None
        ws.on_disconnect = None

        try:
            await asyncio.wait_for(trader._ws_loop(), timeout=5.0)
        except (TimeoutError, asyncio.CancelledError):
            pass

        # 4th connect succeeded → death state cleared (unconditional now).
        assert call_count == 5
        assert trader._ws_died_at is None
        assert trader._ws_dead_alerted is False


class TestWSStats:
    """Verify stats include ws_dead_seconds."""

    def test_stats_zero_when_alive(self):
        trader, ws = _make_streaming_trader()
        stats = trader.stats
        assert stats["ws_dead_seconds"] == 0.0

    def test_stats_positive_when_dead(self):
        trader, ws = _make_streaming_trader()
        trader._ws_died_at = time.monotonic() - 100
        stats = trader.stats
        assert stats["ws_dead_seconds"] >= 99.0
