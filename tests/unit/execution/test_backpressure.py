"""Tests for circuit breaker / backpressure (Step 4).

Verifies that:
- pending_count tracks active tracked orders
- queue_full triggers when pending >= threshold
- LiveTrader skips signals when queue is full
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.execution.trade_executor import ExecutorConfig, TradeExecutor, TrackedOrder
from sibyl.markets.base import Order, OrderStatus, Side
from sibyl.trading.signal import Signal

pytestmark = pytest.mark.anyio


def _signal(contract_id: str = "TEST-01") -> Signal:
    return Signal(
        contract_id=contract_id,
        side=Side.YES,
        quantity=10,
        price_cents=55,
        edge_cents=5,
        model_prob=0.60,
        confidence=0.8,
        strategy="test",
    )


def _tracked_order(order_id: str, status: OrderStatus = OrderStatus.OPEN) -> TrackedOrder:
    sig = _signal()
    order = Order(
        order_id=order_id,
        contract_id="TEST-01",
        side=Side.YES,
        price_cents=55,
        quantity=10,
        status=status,
    )
    return TrackedOrder(signal=sig, order=order)


class TestPendingCount:
    """Verify pending_count and queue_full properties."""

    def test_empty_executor_zero_pending(self):
        client = AsyncMock()
        executor = TradeExecutor(client)
        assert executor.pending_count == 0
        assert not executor.queue_full

    def test_pending_count_tracks_active(self):
        client = AsyncMock()
        config = ExecutorConfig(max_pending_signals=3)
        executor = TradeExecutor(client, config=config)

        # Add 2 open orders
        executor._tracked["o1"] = _tracked_order("o1", OrderStatus.OPEN)
        executor._tracked["o2"] = _tracked_order("o2", OrderStatus.OPEN)
        assert executor.pending_count == 2
        assert not executor.queue_full

    def test_queue_full_at_threshold(self):
        client = AsyncMock()
        config = ExecutorConfig(max_pending_signals=2)
        executor = TradeExecutor(client, config=config)

        executor._tracked["o1"] = _tracked_order("o1", OrderStatus.OPEN)
        executor._tracked["o2"] = _tracked_order("o2", OrderStatus.PENDING)
        assert executor.pending_count == 2
        assert executor.queue_full

    def test_filled_orders_not_counted(self):
        client = AsyncMock()
        config = ExecutorConfig(max_pending_signals=2)
        executor = TradeExecutor(client, config=config)

        executor._tracked["o1"] = _tracked_order("o1", OrderStatus.OPEN)
        executor._tracked["o2"] = _tracked_order("o2", OrderStatus.FILLED)
        executor._tracked["o3"] = _tracked_order("o3", OrderStatus.REJECTED)
        assert executor.pending_count == 1
        assert not executor.queue_full


class TestLiveTraderBackpressure:
    """Verify LiveTrader skips signals when executor queue is full."""

    async def test_queue_full_skips_signal(self):
        from sibyl.execution.live_trader import LiveTrader

        client = AsyncMock()
        client.get_positions.return_value = []

        strategy = AsyncMock()
        strategy.on_start = AsyncMock()
        strategy.on_market_data = AsyncMock(return_value=[_signal()])
        strategy.on_cycle_start = AsyncMock()

        risk = MagicMock()
        risk.kill_switch = MagicMock()
        risk.kill_switch.is_triggered = False

        executor = MagicMock()
        executor.queue_full = True
        executor.pending_count = 20
        executor.sweep_stale_orders = AsyncMock(return_value=[])
        executor.submit_signal = AsyncMock()

        pnl = MagicMock()
        pnl.realized_pnl_cents = 0
        pnl.unrealized_pnl_cents = 0
        pnl.trade_count = 0

        config = MagicMock()
        config.poll_interval_seconds = 0.01
        config.contract_ids = ["TEST-1"]
        config.max_contracts_per_cycle = 50
        config.checkpoint_path = ""
        config.equity_snapshot_interval_seconds = 9999
        config.reconciliation_interval_seconds = 9999
        config.contract_refresh_interval_seconds = 0
        config.empty_cycle_warn_threshold = 0

        trader = LiveTrader(
            config=config,
            client=client,
            strategy=strategy,
            risk_manager=risk,
            executor=executor,
            pnl_tracker=pnl,
        )
        await trader.start()

        # Provide market data so the strategy generates a signal
        md = MagicMock()
        md.last_price_cents = 50
        md.volume_24h = 100
        ob = MagicMock()
        ob.best_bid_cents = 49
        ob.best_ask_cents = 51

        await trader._handle_market_data("TEST-1", md, ob)

        # Signal should have been blocked (skipped), not submitted
        executor.submit_signal.assert_not_called()
        risk.check_signal.assert_not_called()  # Backpressure is before risk check
        assert trader._signals_blocked == 1

    async def test_queue_not_full_submits(self):
        from sibyl.execution.live_trader import LiveTrader

        client = AsyncMock()
        client.get_positions.return_value = []

        sig = _signal()
        strategy = AsyncMock()
        strategy.on_start = AsyncMock()
        strategy.on_market_data = AsyncMock(return_value=[sig])
        strategy.on_cycle_start = AsyncMock()

        risk = MagicMock()
        risk.kill_switch = MagicMock()
        risk.kill_switch.is_triggered = False
        result_mock = MagicMock()
        result_mock.approved = True
        result_mock.signal = sig
        risk.check_signal.return_value = result_mock

        executor = MagicMock()
        executor.queue_full = False
        executor.pending_count = 5
        executor.sweep_stale_orders = AsyncMock(return_value=[])
        executor.submit_signal = AsyncMock(
            return_value=Order(
                order_id="o1",
                contract_id="TEST-1",
                side=Side.YES,
                price_cents=55,
                quantity=10,
                status=OrderStatus.FILLED,
            ),
        )

        pnl = MagicMock()
        pnl.realized_pnl_cents = 0
        pnl.unrealized_pnl_cents = 0
        pnl.trade_count = 0

        config = MagicMock()
        config.poll_interval_seconds = 0.01
        config.contract_ids = ["TEST-1"]
        config.max_contracts_per_cycle = 50
        config.checkpoint_path = ""
        config.equity_snapshot_interval_seconds = 9999
        config.reconciliation_interval_seconds = 9999
        config.contract_refresh_interval_seconds = 0
        config.empty_cycle_warn_threshold = 0

        trader = LiveTrader(
            config=config,
            client=client,
            strategy=strategy,
            risk_manager=risk,
            executor=executor,
            pnl_tracker=pnl,
        )
        await trader.start()

        md = MagicMock()
        md.last_price_cents = 50
        md.volume_24h = 100
        ob = MagicMock()
        ob.best_bid_cents = 49
        ob.best_ask_cents = 51

        # _cycle_signals is normally reset in _poll_cycle
        trader._cycle_signals = []

        await trader._handle_market_data("TEST-1", md, ob)

        # Signal should have been submitted
        executor.submit_signal.assert_called_once()
