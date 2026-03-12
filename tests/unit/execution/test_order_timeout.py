"""Tests for per-request order and cancel timeouts (Steps 2 & 3).

Verifies that:
- place_order calls that exceed order_timeout_seconds get cancelled
- cancel_order calls that hang are bounded by cancel_timeout_seconds
- sweep_stale_orders continues past individual cancel timeouts
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.execution.trade_executor import ExecutorConfig, TradeExecutor, TrackedOrder
from sibyl.markets.base import Order, OrderStatus, Side
from sibyl.trading.signal import Signal

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _signal(contract_id: str = "TEST-01", price_cents: int = 55) -> Signal:
    return Signal(
        contract_id=contract_id,
        side=Side.YES,
        quantity=10,
        price_cents=price_cents,
        edge_cents=5,
        model_prob=0.60,
        confidence=0.8,
        strategy="test",
    )


def _make_executor(
    *,
    order_timeout: float = 0.1,
    cancel_timeout: float = 0.1,
    max_retries: int = 0,
) -> tuple[TradeExecutor, AsyncMock]:
    """Create executor with a mock client and short timeouts for testing."""
    client = AsyncMock()
    config = ExecutorConfig(
        order_timeout_seconds=order_timeout,
        cancel_timeout_seconds=cancel_timeout,
        max_retries=max_retries,
    )
    executor = TradeExecutor(client, config=config)
    return executor, client


# ---------------------------------------------------------------------------
# Step 2: Order submit timeout
# ---------------------------------------------------------------------------


class TestOrderSubmitTimeout:
    """Verify that hung place_order calls are bounded."""

    async def test_timeout_rejects_order(self):
        """Order that exceeds timeout should be rejected."""
        executor, client = _make_executor(order_timeout=0.05, max_retries=0)

        async def _hang(*a, **kw):
            await asyncio.sleep(10)  # Much longer than timeout

        client.place_order.side_effect = _hang
        client.cancel_order = AsyncMock()  # best-effort cancel

        sig = _signal()
        order = await executor.submit_signal(sig)

        assert order.status == OrderStatus.REJECTED

    async def test_timeout_attempts_cancel(self):
        """After timeout, executor should try to cancel the order."""
        executor, client = _make_executor(order_timeout=0.05, max_retries=0)

        async def _hang(*a, **kw):
            await asyncio.sleep(10)

        client.place_order.side_effect = _hang
        client.cancel_order = AsyncMock()

        sig = _signal()
        await executor.submit_signal(sig)

        # cancel_order should have been called at least once
        client.cancel_order.assert_called()

    async def test_timeout_retry_then_reject(self):
        """With retries, timeout on every attempt → final rejection."""
        executor, client = _make_executor(
            order_timeout=0.05,
            max_retries=1,
        )
        call_count = 0

        async def _hang(*a, **kw):
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(10)

        client.place_order.side_effect = _hang
        client.cancel_order = AsyncMock()

        sig = _signal()
        order = await executor.submit_signal(sig)

        assert order.status == OrderStatus.REJECTED
        assert call_count == 2  # initial + 1 retry

    async def test_fast_submit_succeeds(self):
        """Orders that return quickly should not be affected by timeout."""
        executor, client = _make_executor(order_timeout=1.0, max_retries=0)

        filled = Order(
            order_id="ord-1",
            contract_id="TEST-01",
            side=Side.YES,
            price_cents=55,
            quantity=10,
            status=OrderStatus.FILLED,
        )
        client.place_order.return_value = filled

        sig = _signal()
        order = await executor.submit_signal(sig)

        assert order.status == OrderStatus.FILLED


# ---------------------------------------------------------------------------
# Step 2 (cancel_order timeout)
# ---------------------------------------------------------------------------


class TestCancelOrderTimeout:
    """Verify that cancel_order is bounded by cancel_timeout_seconds."""

    async def test_cancel_timeout_returns_none(self):
        """A hanging cancel should return None, not block forever."""
        executor, client = _make_executor(cancel_timeout=0.05)

        # Set up a tracked order
        sig = _signal()
        order = Order(
            order_id="ord-cancel",
            contract_id="TEST-01",
            side=Side.YES,
            price_cents=55,
            quantity=10,
            status=OrderStatus.OPEN,
        )
        executor._tracked["ord-cancel"] = TrackedOrder(signal=sig, order=order)

        async def _hang(*a, **kw):
            await asyncio.sleep(10)

        client.cancel_order.side_effect = _hang

        result = await executor.cancel_order("ord-cancel")
        assert result is None


# ---------------------------------------------------------------------------
# Step 3: sweep_stale_orders cancel timeout
# ---------------------------------------------------------------------------


class TestSweepStaleOrdersCancelTimeout:
    """Verify sweep_stale_orders continues past individual cancel timeouts."""

    async def test_one_hangs_others_proceed(self):
        """If one cancel hangs, the sweep should still process remaining."""
        executor, client = _make_executor(cancel_timeout=0.05)

        # Create two stale orders
        for i in range(2):
            oid = f"stale-{i}"
            sig = _signal(contract_id=f"TEST-{i}")
            order = Order(
                order_id=oid,
                contract_id=f"TEST-{i}",
                side=Side.YES,
                price_cents=55,
                quantity=10,
                status=OrderStatus.OPEN,
            )
            # status=OPEN means is_active=True
            executor._tracked[oid] = TrackedOrder(
                signal=sig,
                order=order,
                max_age_seconds=1,  # Will be considered stale
                submitted_at=datetime.now(UTC) - timedelta(seconds=10),
            )

        call_count = 0

        async def _cancel_hang_first(order_id):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                await asyncio.sleep(10)  # First one hangs
            return Order(
                order_id=order_id,
                contract_id="TEST-1",
                side=Side.YES,
                price_cents=55,
                quantity=10,
                status=OrderStatus.CANCELLED,
            )

        client.cancel_order.side_effect = _cancel_hang_first

        replacements = await executor.sweep_stale_orders()
        # Both should have been attempted
        assert call_count == 2

    async def test_all_hang_empty_replacements(self):
        """If all cancels hang, replacements should be empty."""
        executor, client = _make_executor(cancel_timeout=0.05)

        sig = _signal()
        order = Order(
            order_id="stale-only",
            contract_id="TEST-01",
            side=Side.YES,
            price_cents=55,
            quantity=10,
            status=OrderStatus.OPEN,
        )
        # status=OPEN means is_active=True
        executor._tracked["stale-only"] = TrackedOrder(
            signal=sig,
            order=order,
            max_age_seconds=1,
            submitted_at=datetime.now(UTC) - timedelta(seconds=10),
        )

        async def _hang(*a, **kw):
            await asyncio.sleep(10)

        client.cancel_order.side_effect = _hang

        replacements = await executor.sweep_stale_orders()
        assert replacements == []
