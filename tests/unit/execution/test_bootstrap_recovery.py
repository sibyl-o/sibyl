"""Tests for bootstrap failure recovery — ensures trader can self-heal.

Covers:
1. PaperPriceFeed.refresh_assets() for standalone asset refresh
2. LiveTrader._contract_refresh_loop recovery from empty contracts
3. Factory bootstrap error handling (via factory test file)
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.price_feed import PaperPriceFeed
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.markets.base import (
    MarketClient,
    MarketData,
    OrderBook,
    Side,
)
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.kill_switch import KillSwitch
from sibyl.risk.risk_manager import RiskCheckResult, RiskManager
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import TradingStrategy

pytestmark = pytest.mark.anyio


# ── PaperPriceFeed.refresh_assets ────────────────────────────────


class TestRefreshAssets:
    """Test the new refresh_assets method on PaperPriceFeed."""

    @pytest.fixture
    def feed(self):
        client = MagicMock()
        price_service = MagicMock()
        price_service.refresh = AsyncMock(return_value=5)
        registry = MagicMock()
        return PaperPriceFeed(client, price_service, registry), price_service

    async def test_default_assets(self, feed):
        """Without args, refreshes BTC and ETH."""
        pf, svc = feed
        await pf.refresh_assets()
        assert svc.refresh.await_count == 2
        svc.refresh.assert_any_await("BTC")
        svc.refresh.assert_any_await("ETH")

    async def test_custom_assets(self, feed):
        """With explicit asset list, refreshes only those."""
        pf, svc = feed
        await pf.refresh_assets(["BTC"])
        assert svc.refresh.await_count == 1
        svc.refresh.assert_awaited_once_with("BTC")

    async def test_error_doesnt_propagate(self, feed):
        """Network errors are caught and logged, not raised."""
        pf, svc = feed
        svc.refresh = AsyncMock(side_effect=Exception("network error"))
        # Should NOT raise
        await pf.refresh_assets()

    async def test_partial_failure(self, feed):
        """If BTC fails, ETH still gets refreshed."""
        pf, svc = feed
        call_count = 0

        async def _side_effect(asset):
            nonlocal call_count
            call_count += 1
            if asset == "BTC":
                raise Exception("BTC failed")
            return 5

        svc.refresh = AsyncMock(side_effect=_side_effect)
        await pf.refresh_assets()
        assert call_count == 2  # Both attempted


# ── Contract refresh loop recovery ───────────────────────────────


def _make_recovery_trader(
    contract_ids: list[str] | None = None,
    refresher=None,
    price_feed=None,
) -> LiveTrader:
    """Create a LiveTrader configured for recovery testing."""
    config = LiveTraderConfig(
        mode="paper",
        contract_ids=contract_ids or [],
        poll_interval_seconds=0.01,
        contract_refresh_interval_seconds=0.01,
    )

    client = AsyncMock(spec=MarketClient)
    client.get_market_data = AsyncMock(
        side_effect=lambda cid: MarketData(
            contract_id=cid,
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=50,
        ),
    )
    client.get_orderbook = AsyncMock(
        side_effect=lambda cid: OrderBook(contract_id=cid),
    )
    client.register_contract = MagicMock()

    strategy = AsyncMock(spec=TradingStrategy)
    strategy.on_market_data = AsyncMock(return_value=[])
    strategy.on_start = AsyncMock()
    strategy.on_stop = AsyncMock()
    strategy.on_fill = AsyncMock()
    strategy.on_cycle_start = AsyncMock()

    risk_manager = MagicMock(spec=RiskManager)
    kill_switch = MagicMock(spec=KillSwitch)
    kill_switch.is_triggered = False
    risk_manager.kill_switch = kill_switch
    risk_manager.record_api_success = MagicMock()
    risk_manager.record_api_error = MagicMock(return_value=None)
    risk_manager.update_equity = MagicMock(return_value=None)
    risk_manager.update_bankroll = MagicMock(return_value=None)
    risk_manager.check_signal = MagicMock(
        return_value=RiskCheckResult(
            approved=False,
            signal=Signal(
                contract_id="X",
                side=Side.YES,
                quantity=1,
                price_cents=50,
                edge_cents=5,
                model_prob=0.55,
                confidence=0.8,
                strategy="directional",
            ),
            layer="test",
            reason="test",
            original_quantity=1,
        ),
    )

    executor = AsyncMock(spec=TradeExecutor)
    executor.cancel_all = AsyncMock(return_value=0)
    executor.on_fill = None
    type(executor).stats = property(
        lambda self: {
            "submitted": 0,
            "filled": 0,
            "rejected": 0,
            "active_orders": 0,
            "tracked_total": 0,
        }
    )

    pnl_tracker = MagicMock(spec=PnLTracker)
    pnl_tracker.total_equity_cents = 100_000
    pnl_tracker.open_position_ids = set()
    pnl_tracker.summary.return_value = {
        "total_equity_cents": 100_000,
        "cash_cents": 100_000,
        "realized_pnl_cents": 0,
        "unrealized_pnl_cents": 0,
        "daily_pnl_cents": 0,
        "trade_count": 0,
        "winning_trades": 0,
        "win_rate": 0.0,
        "open_positions": 0,
    }

    trader = LiveTrader(
        config=config,
        client=client,
        strategy=strategy,
        risk_manager=risk_manager,
        executor=executor,
        pnl_tracker=pnl_tracker,
    )

    if refresher is not None:
        trader._contract_refresher = refresher
    if price_feed is not None:
        trader._price_feed = price_feed

    return trader


class TestContractRefreshRecovery:
    """Test that the contract refresh loop recovers from empty state."""

    async def test_empty_contracts_triggers_refresh_assets(self):
        """When contract list is empty, refresh_assets is called before refresher."""
        price_feed = MagicMock()
        price_feed.refresh_assets = AsyncMock()
        price_feed.update = AsyncMock()

        refresher = MagicMock(return_value=["KXBTC-260215-T95000"])

        trader = _make_recovery_trader(
            contract_ids=[],
            refresher=refresher,
            price_feed=price_feed,
        )

        # Run one iteration of the refresh loop manually
        trader._running = True

        async def _stop_after_one():
            await asyncio.sleep(0.05)
            trader._running = False

        task = asyncio.create_task(_stop_after_one())
        await trader._contract_refresh_loop()
        await task

        # Price feed should have been asked to refresh assets
        price_feed.refresh_assets.assert_awaited()
        # Refresher should have been called to try generating contracts
        refresher.assert_called()

    async def test_nonempty_contracts_skips_refresh_assets(self):
        """When contract list is populated, refresh_assets is NOT called."""
        price_feed = MagicMock()
        price_feed.refresh_assets = AsyncMock()
        price_feed.update = AsyncMock()

        refresher = MagicMock(return_value=["KXBTC-260215-T95000"])

        trader = _make_recovery_trader(
            contract_ids=["KXBTC-existing"],
            refresher=refresher,
            price_feed=price_feed,
        )

        trader._running = True

        async def _stop_after_one():
            await asyncio.sleep(0.05)
            trader._running = False

        task = asyncio.create_task(_stop_after_one())
        await trader._contract_refresh_loop()
        await task

        # refresh_assets should NOT be called since we have contracts
        price_feed.refresh_assets.assert_not_awaited()

    async def test_recovery_populates_contracts(self):
        """After recovery refresh, new contracts are set on config."""
        price_feed = MagicMock()
        price_feed.refresh_assets = AsyncMock()
        price_feed.update = AsyncMock()

        new_contracts = ["KXBTC-260215-T95000", "KXBTC-260215-B90000"]
        refresher = MagicMock(return_value=new_contracts)

        trader = _make_recovery_trader(
            contract_ids=[],
            refresher=refresher,
            price_feed=price_feed,
        )

        trader._running = True

        async def _stop_after_one():
            await asyncio.sleep(0.05)
            trader._running = False

        task = asyncio.create_task(_stop_after_one())
        await trader._contract_refresh_loop()
        await task

        # Contracts should now be populated
        assert trader._config.contract_ids == new_contracts

    async def test_refresher_returns_empty_keeps_empty(self):
        """If refresher returns [] (still no data), contracts stay empty."""
        price_feed = MagicMock()
        price_feed.refresh_assets = AsyncMock()
        price_feed.update = AsyncMock()

        refresher = MagicMock(return_value=[])

        trader = _make_recovery_trader(
            contract_ids=[],
            refresher=refresher,
            price_feed=price_feed,
        )

        trader._running = True

        async def _stop_after_one():
            await asyncio.sleep(0.05)
            trader._running = False

        task = asyncio.create_task(_stop_after_one())
        await trader._contract_refresh_loop()
        await task

        # Refresh was attempted but contracts stay empty
        price_feed.refresh_assets.assert_awaited()
        assert trader._config.contract_ids == []

    async def test_no_price_feed_no_refresh(self):
        """Without a price feed, recovery refresh is skipped (still calls refresher)."""
        refresher = MagicMock(return_value=[])

        trader = _make_recovery_trader(
            contract_ids=[],
            refresher=refresher,
            price_feed=None,
        )

        trader._running = True

        async def _stop_after_one():
            await asyncio.sleep(0.05)
            trader._running = False

        task = asyncio.create_task(_stop_after_one())
        await trader._contract_refresh_loop()
        await task

        # Refresher still called even without price feed
        refresher.assert_called()


class TestFastRetryOnEmpty:
    """Fast-retry-on-empty path. The DNS-cold-boot scenario: scanner's
    first call fails (Kalshi unreachable), refresher returns [], trader
    is stuck. Pre-2026-05-12 the next attempt waited a full
    ``contract_refresh_interval_seconds`` (1h prod default). Post-fix,
    up to ``_EMPTY_REFRESH_FAST_RETRY_MAX`` rapid attempts happen
    before falling back to the slow cadence.
    """

    async def test_empty_refresh_triggers_multiple_fast_attempts(self):
        """When refresher keeps returning [], we should call it many times
        in a short window (not wait one full slow interval per attempt).
        """
        price_feed = MagicMock()
        price_feed.refresh_assets = AsyncMock()
        price_feed.update = AsyncMock()

        refresher = MagicMock(return_value=[])

        trader = _make_recovery_trader(
            contract_ids=[],
            refresher=refresher,
            price_feed=price_feed,
        )
        # Force ``min(fast_retry, configured)`` to pick the smaller test
        # interval. Already 0.01 from _make_recovery_trader.
        trader._running = True

        async def _stop_after_window():
            # Window long enough for ~5+ fast-retry iterations at 0.01s.
            await asyncio.sleep(0.15)
            trader._running = False

        task = asyncio.create_task(_stop_after_window())
        await trader._contract_refresh_loop()
        await task

        # Refresher should have been called many times — at least 3 —
        # not just once. Pre-fix this was exactly 1 (one fire then
        # idle for the full slow interval).
        assert refresher.call_count >= 3

    async def test_fast_retry_budget_resets_after_success(self):
        """After a successful refresh (non-empty result), the fast-retry
        budget resets so the next empty episode gets the full quota.
        Tested by: empty → empty → SUCCESS → empty refresher call count
        stays in the fast-retry regime.
        """
        price_feed = MagicMock()
        price_feed.refresh_assets = AsyncMock()
        price_feed.update = AsyncMock()

        # Drive a sequence: [], [], ["NEW"], [], []
        responses = iter([[], [], ["NEW-CONTRACT"], [], []])
        refresher = MagicMock(side_effect=lambda: next(responses, []))

        trader = _make_recovery_trader(
            contract_ids=[],
            refresher=refresher,
            price_feed=price_feed,
        )
        trader._running = True

        async def _stop_after_window():
            # Long enough for the full sequence plus a couple more.
            await asyncio.sleep(0.2)
            trader._running = False

        task = asyncio.create_task(_stop_after_window())
        await trader._contract_refresh_loop()
        await task

        # We expect at least 5 calls (the full sequence). If the budget
        # didn't reset after the SUCCESS, we'd stop after exhausting the
        # initial budget regardless of recovery.
        assert refresher.call_count >= 5
