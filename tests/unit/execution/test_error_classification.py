"""Tests for API error classification (transient vs permanent).

Verifies that the MarketError hierarchy correctly classifies errors and that
LiveTrader routes transient errors to record_api_success() instead of
record_api_error() to prevent false kill-switch triggers.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.markets.base import (
    ConnectionError as MarketConnectionError,
)
from sibyl.markets.base import (
    ContractNotFoundError,
    InsufficientBalanceError,
    MarketError,
    OrderRejectedError,
    RateLimitError,
)

# ---------------------------------------------------------------------------
# Error hierarchy classification
# ---------------------------------------------------------------------------


class TestErrorTransientFlag:
    """Verify transient attribute on each exception class."""

    def test_market_error_not_transient(self):
        assert MarketError.transient is False
        assert MarketError("fail").transient is False

    def test_rate_limit_is_transient(self):
        assert RateLimitError.transient is True
        assert RateLimitError(500).transient is True

    def test_connection_error_is_transient(self):
        assert MarketConnectionError.transient is True
        assert MarketConnectionError("lost conn").transient is True

    def test_order_rejected_not_transient(self):
        assert OrderRejectedError.transient is False

    def test_insufficient_balance_not_transient(self):
        assert InsufficientBalanceError.transient is False

    def test_contract_not_found_not_transient(self):
        assert ContractNotFoundError.transient is False

    def test_getattr_fallback_for_non_market_errors(self):
        """Generic exceptions should return False via getattr."""
        e = ValueError("not a market error")
        assert getattr(e, "transient", False) is False


# ---------------------------------------------------------------------------
# LiveTrader routing — transient errors skip kill-switch escalation
# ---------------------------------------------------------------------------


def _make_trader_with_error(error: Exception):
    """Create a LiveTrader mock that raises *error* during poll cycle."""
    # We patch just enough of the LiveTrader to test the error routing
    # in run() and _poll_cycle().
    from sibyl.execution.live_trader import LiveTrader

    client = AsyncMock()
    strategy = AsyncMock()
    strategy.on_start = AsyncMock()
    strategy.on_market_data = AsyncMock(return_value=[])
    strategy.on_cycle_start = AsyncMock()
    risk = MagicMock()
    risk.kill_switch = MagicMock()
    risk.kill_switch.is_triggered = False
    risk.check_signal = MagicMock()
    risk.record_api_error = MagicMock(return_value=None)
    risk.record_api_success = MagicMock()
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

    executor = AsyncMock()
    executor.sweep_stale_orders = AsyncMock(return_value=[])

    trader = LiveTrader(
        config=config,
        client=client,
        strategy=strategy,
        risk_manager=risk,
        executor=executor,
        pnl_tracker=pnl,
    )

    # Make get_market_data raise the error
    client.get_market_data.side_effect = error
    client.get_positions.return_value = []

    return trader, risk


class TestLiveTraderErrorRouting:
    """Verify LiveTrader routes transient vs permanent errors correctly."""

    @pytest.mark.asyncio
    async def test_transient_error_calls_record_success(self):
        """Rate limit in per-contract loop should call record_api_success."""
        trader, risk = _make_trader_with_error(RateLimitError(1000))
        await trader.start()

        # Run one poll cycle (not the full run loop)
        await trader._poll_cycle()

        risk.record_api_success.assert_called()
        risk.record_api_error.assert_not_called()

    @pytest.mark.asyncio
    async def test_permanent_error_calls_record_error(self):
        """Non-transient MarketError should call record_api_error."""
        trader, risk = _make_trader_with_error(
            ContractNotFoundError("FAKE-CONTRACT"),
        )
        await trader.start()

        await trader._poll_cycle()

        risk.record_api_error.assert_called()
        risk.record_api_success.assert_not_called()

    @pytest.mark.asyncio
    async def test_connection_error_is_transient_in_poll(self):
        """ConnectionError (transient) should not escalate."""
        from sibyl.markets.base import ConnectionError as MarketConnError

        trader, risk = _make_trader_with_error(MarketConnError("timeout"))
        await trader.start()

        await trader._poll_cycle()

        risk.record_api_success.assert_called()
        risk.record_api_error.assert_not_called()
