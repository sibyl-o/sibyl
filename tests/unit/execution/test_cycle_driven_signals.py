"""Tests for cycle-driven strategy signal wiring (audit 2026-05-21 AU-4).

Strategies that expose ``generate_signals(positions, equity_cents)`` —
canonically ``TSMOMStrategy`` for the futures overlay — are portfolio-level
rebalancers. They pick their own contracts (one per family root) and emit
signals once per LiveTrader poll cycle. The per-tick ``on_market_data``
hook returns [] for them by design.

Pre-fix: ``LiveTrader._cycle`` only called ``on_market_data`` per contract.
``generate_signals`` was never invoked → ``sibyl-paper-futures.service``
emitted zero signals across 2d 19h of uptime per the audit's T2-3 finding.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.markets.base import Order, OrderStatus, Side
from sibyl.trading.signal import Signal

pytestmark = pytest.mark.anyio


def _signal(contract_id: str = "MESH26", quantity: int = 2) -> Signal:
    return Signal(
        contract_id=contract_id,
        side=Side.BUY,
        quantity=quantity,
        price_cents=742500,
        confidence=0.7,
        edge_cents=10,
        strategy="tsmom",
        model_prob=0.7,
    )


def _make_trader(*, cycle_signals: list[Signal] | None, approved: bool = True):
    """Build a LiveTrader with a strategy exposing ``generate_signals``."""
    from sibyl.execution.live_trader import LiveTrader

    client = AsyncMock()
    client.get_market_data = AsyncMock(return_value=MagicMock(last_price_cents=742500))
    client.get_orderbook = AsyncMock(return_value=MagicMock(spread_cents=10))
    client.get_positions = AsyncMock(return_value=[])

    strategy = MagicMock()
    strategy.on_start = AsyncMock()
    strategy.on_cycle_start = AsyncMock()
    strategy.on_market_data = AsyncMock(return_value=[])
    # generate_signals is the cycle-driven hook
    strategy.generate_signals = MagicMock(return_value=cycle_signals or [])

    risk = MagicMock()
    risk.kill_switch = MagicMock()
    risk.kill_switch.is_triggered = False
    risk_result = MagicMock()
    risk_result.approved = approved
    risk_result.signal = cycle_signals[0] if cycle_signals else None
    risk_result.layer = None if approved else "position_limits"
    risk_result.reason = None if approved else "size exceeds cap"
    risk.check_signal = MagicMock(return_value=risk_result)

    executor = AsyncMock()
    executor.sweep_stale_orders = AsyncMock(return_value=[])
    executor.snapshot_tracked_orders = MagicMock(return_value=[])
    executor.submit_signal = AsyncMock(
        return_value=Order(
            order_id="ord-1",
            contract_id="MESH26",
            side=Side.BUY,
            price_cents=742500,
            quantity=2,
            status=OrderStatus.OPEN,
        )
    )

    pnl = MagicMock()
    pnl.summary = MagicMock(return_value={"total_equity_cents": 10_000_000})
    pnl._cash_cents = 10_000_000
    pnl.realized_pnl_cents = 0
    pnl.unrealized_pnl_cents = 0
    pnl.trade_count = 0

    reconciler = AsyncMock()

    config = MagicMock()
    config.poll_interval_seconds = 0.01
    config.contract_ids = []
    config.max_contracts_per_cycle = 50
    config.checkpoint_path = ""
    config.equity_snapshot_interval_seconds = 9999
    config.reconciliation_interval_seconds = 0.01
    config.contract_refresh_interval_seconds = 0
    config.empty_cycle_warn_threshold = 0
    config.reconciliation_auto_fix = False
    config.reconciliation_auto_fix_max_qty = 1
    config.reconciliation_escalation_threshold = 3

    trader = LiveTrader(
        config=config,
        client=client,
        strategy=strategy,
        risk_manager=risk,
        executor=executor,
        pnl_tracker=pnl,
        reconciler=reconciler,
    )

    return trader, strategy, risk, executor, client


class TestCycleDrivenSignals:
    """generate_signals must be called once per cycle and route signals
    through risk + executor for strategies that define it."""

    async def test_generate_signals_called_with_positions_and_equity(self):
        trader, strategy, *_ = _make_trader(cycle_signals=[])

        await trader._run_cycle_signals(positions=[])

        strategy.generate_signals.assert_called_once()
        kwargs = strategy.generate_signals.call_args.kwargs
        assert "positions" in kwargs
        assert "equity_cents" in kwargs
        assert kwargs["equity_cents"] == 10_000_000

    async def test_signal_routed_through_risk_and_executor(self):
        sig = _signal("MESH26", 2)
        trader, _strategy, risk, executor, _client = _make_trader(
            cycle_signals=[sig], approved=True
        )

        await trader._run_cycle_signals(positions=[])

        risk.check_signal.assert_called_once()
        executor.submit_signal.assert_called_once()
        # cycle_signals trail populated with cycle_driven=True
        assert any(
            entry.get("cycle_driven") is True for entry in trader._cycle_signals
        )

    async def test_blocked_signal_not_submitted(self):
        sig = _signal("MESH26", 99)
        trader, _strategy, risk, executor, _client = _make_trader(
            cycle_signals=[sig], approved=False
        )

        await trader._run_cycle_signals(positions=[])

        risk.check_signal.assert_called_once()
        executor.submit_signal.assert_not_called()

    async def test_strategy_exception_caught(self):
        trader, strategy, _risk, executor, _client = _make_trader(cycle_signals=[])
        strategy.generate_signals = MagicMock(
            side_effect=RuntimeError("simulated strategy bug")
        )

        # Must not propagate
        await trader._run_cycle_signals(positions=[])
        executor.submit_signal.assert_not_called()

    async def test_market_data_fetch_failure_skips_signal(self):
        sig = _signal("MESH26", 2)
        trader, _strategy, _risk, executor, client = _make_trader(
            cycle_signals=[sig], approved=True
        )
        client.get_market_data = AsyncMock(side_effect=RuntimeError("md unavailable"))

        await trader._run_cycle_signals(positions=[])
        executor.submit_signal.assert_not_called()

    async def test_orderbook_fetch_failure_still_runs_risk(self):
        """ob=None is tolerated by the risk pipeline; we shouldn't bail out."""
        sig = _signal("MESH26", 2)
        trader, _strategy, risk, executor, client = _make_trader(
            cycle_signals=[sig], approved=True
        )
        client.get_orderbook = AsyncMock(side_effect=RuntimeError("ob unavailable"))

        await trader._run_cycle_signals(positions=[])

        # risk + executor STILL called — ob is optional
        risk.check_signal.assert_called_once()
        executor.submit_signal.assert_called_once()

    async def test_strategy_without_generate_signals_unaffected(self):
        """The hook is duck-typed — strategies without the method see no
        cycle-level call. This is verified at the _cycle() callsite via
        hasattr() but we also document it: the helper itself only runs
        when explicitly invoked."""
        from sibyl.execution.live_trader import LiveTrader

        # No need to call anything — the hasattr check happens in _cycle().
        # Just confirm the strategy ABC doesn't accidentally implement it.
        from sibyl.trading.strategy import TradingStrategy

        assert not hasattr(TradingStrategy, "generate_signals")
