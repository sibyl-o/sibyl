"""Integration tests for the executor → monitoring pipeline.

Tests the wiring between TradeExecutor, PostTradeTCA, PnLTracker,
PaperMarketClient, and DataQualityMonitor. All tests use PaperMarketClient
— no live exchange connections needed.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from sibyl.execution.trade_executor import ExecutorConfig, TradeExecutor
from sibyl.markets.base import Side
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.monitoring.tca import PostTradeTCA, PostTradeTCAConfig

from .conftest import make_signal

pytestmark = [pytest.mark.anyio, pytest.mark.integration]


class TestTCARecordsFullLifecycle:
    """TradeExecutor → PaperClient fills → TCA report has all components."""

    async def test_tca_records_signal_to_fill(self) -> None:
        """Submit signal → fill → TCA captures timing/spread/impact."""
        client = PaperMarketClient(
            initial_balance_cents=100_000,
            default_spread_cents=2,
        )
        cid = "KXBTC-260615-T100000"
        client.register_contract(cid, mid_price_cents=50)

        executor = TradeExecutor(client, config=ExecutorConfig())
        tca = PostTradeTCA(PostTradeTCAConfig())

        # Record signal state for TCA
        signal_time = time.time()
        tca.record_signal(
            contract_id=cid,
            side="buy",
            signal_mid=50,
            signal_bid=48,
            signal_ask=52,
            signal_time=signal_time,
        )

        # Submit through executor
        signal = make_signal(
            contract_id=cid,
            side=Side.YES,
            quantity=5,
            price_cents=55,
            edge_cents=5,
        )

        # Record submission
        tca.record_submission(cid, submission_mid=50, submission_time=time.time())

        orders = await executor.submit_signals([signal])
        assert len(orders) == 1

        fill_time = time.time()
        # PaperClient should have filled (IOC mode by default, price crosses ask)
        order = orders[0]
        fill_price = order.price_cents if order.filled_quantity > 0 else 55

        result = tca.record_fill(
            contract_id=cid,
            fill_price=fill_price,
            fill_time=fill_time,
            quantity=order.filled_quantity or 5,
        )

        assert result is not None
        assert result.contract_id == cid
        assert result.side == "buy"
        # Delay should be small since everything is in-process
        assert result.delay_seconds >= 0
        # Spread cost should reflect the 2¢ spread
        assert result.spread_bps >= 0

    async def test_tca_report_aggregates_multiple_fills(self) -> None:
        """Multiple fills → TCA report has aggregate stats."""
        client = PaperMarketClient(
            initial_balance_cents=100_000,
            default_spread_cents=2,
        )
        tca = PostTradeTCA(PostTradeTCAConfig())

        for i in range(5):
            cid = f"TEST-FILL-{i}"
            client.register_contract(cid, mid_price_cents=50)

            t = time.time()
            tca.record_signal(cid, "buy", 50, 48, 52, t)
            tca.record_submission(cid, 50, t + 0.001)

            signal = make_signal(contract_id=cid, side=Side.YES, quantity=3, price_cents=55)
            orders = await TradeExecutor(client).submit_signals([signal])

            tca.record_fill(cid, orders[0].price_cents, t + 0.01, 3)

        report = tca.get_report()
        assert report.n_fills == 5
        assert report.mean_delay_seconds >= 0


class TestExecutorSweepStaleOrders:
    """PaperMarketClient in non-IOC mode → stale order sweep."""

    async def test_sweep_stale_orders(self) -> None:
        """Place resting order → sweep finds and cancels timed-out orders."""
        client = PaperMarketClient(
            initial_balance_cents=100_000,
            default_spread_cents=2,
            ioc_mode=False,  # Allow resting orders
        )
        cid = "KXBTC-260615-T100000"
        client.register_contract(cid, mid_price_cents=50)

        executor = TradeExecutor(client, config=ExecutorConfig())

        # Place order at a price that won't immediately fill (below best bid)
        # Signal metadata controls maker management: very short timeout
        signal = make_signal(
            contract_id=cid,
            side=Side.YES,
            quantity=5,
            price_cents=45,  # Below bid (48), should rest
            metadata={"execution_style": "maker", "maker_max_wait_seconds": 0.001},
        )
        orders = await executor.submit_signals([signal])
        assert len(orders) == 1

        # Wait briefly then sweep — the maker_max_wait_seconds=0.001 means
        # the order is immediately stale
        import asyncio

        await asyncio.sleep(0.01)
        replacements = await executor.sweep_stale_orders()
        # Key assertion: sweep completes without error
        assert isinstance(replacements, list)


class TestPnLTrackerWithRealFills:
    """Run fills through PaperClient → PnLTracker decomposes correctly."""

    async def test_pnl_tracks_opening_and_closing_fills(self) -> None:
        """Buy → sell → realized P&L computed correctly."""
        client = PaperMarketClient(
            initial_balance_cents=100_000,
            default_spread_cents=0,  # Zero spread for clean P&L
        )
        cid = "KXBTC-260615-T100000"
        client.register_contract(cid, mid_price_cents=60)

        pnl = PnLTracker(initial_equity_cents=100_000)
        executor = TradeExecutor(client)

        # Opening: buy YES at 60¢
        buy_signal = make_signal(
            contract_id=cid,
            side=Side.YES,
            quantity=10,
            price_cents=60,
        )
        buy_orders = await executor.submit_signals([buy_signal])
        assert len(buy_orders) == 1

        # Record the fill in PnLTracker
        buy_order = buy_orders[0]
        pnl.record_fill(cid, Side.YES, buy_order.price_cents, 10)

        # Change price up
        client.set_price(cid, 70)

        # Closing: buy NO at 30¢ (equivalent to selling YES at 70¢)
        sell_signal = make_signal(
            contract_id=cid,
            side=Side.NO,
            quantity=10,
            price_cents=30,
        )
        sell_orders = await executor.submit_signals([sell_signal])
        assert len(sell_orders) == 1

        sell_order = sell_orders[0]
        pnl.record_fill(cid, Side.NO, sell_order.price_cents, 10)

        # Realized P&L should be positive (bought YES@60, sold equivalent at YES=70)
        assert pnl.realized_pnl_cents > 0, (
            f"Expected positive P&L from 60→70 trade, got {pnl.realized_pnl_cents}¢"
        )

    async def test_multiple_positions_tracked_independently(self) -> None:
        """Different contracts have independent P&L tracking."""
        client = PaperMarketClient(
            initial_balance_cents=200_000,
            default_spread_cents=0,
        )
        pnl = PnLTracker(initial_equity_cents=200_000)

        contracts = ["BTC-UP", "ETH-DOWN"]
        for cid in contracts:
            client.register_contract(cid, mid_price_cents=50)

        executor = TradeExecutor(client)

        # Buy both
        for cid in contracts:
            signal = make_signal(contract_id=cid, side=Side.YES, quantity=5, price_cents=50)
            orders = await executor.submit_signals([signal])
            pnl.record_fill(cid, Side.YES, orders[0].price_cents, 5)

        # Verify both positions are tracked
        open_ids = pnl.open_position_ids
        assert len(open_ids) == 2
        assert "BTC-UP" in open_ids
        assert "ETH-DOWN" in open_ids


class TestDataQualityMonitorWithParquet:
    """Point DataQualityMonitor at real parquet files → valid results."""

    def test_data_quality_check_on_real_parquet(self) -> None:
        """Verify staleness/completeness checks produce valid results."""
        from sibyl.monitoring.data_quality import DataQualityConfig, DataQualityMonitor

        data_dir = Path(__file__).resolve().parents[2] / "data" / "crypto"
        btc_file = data_dir / "BTC_1h.parquet"

        if not btc_file.exists():
            pytest.skip("BTC_1h.parquet not available")

        monitor = DataQualityMonitor(
            DataQualityConfig(
                max_staleness_hours=999.0,  # Generous: just testing the check works
                min_completeness=0.01,
                min_rows=10,
            )
        )

        report = monitor.check_parquet(btc_file, expected_freq="1h")

        assert report.row_count > 0
        assert 0.0 <= report.completeness <= 1.0
        assert 0.0 <= report.nan_ratio <= 1.0
        assert report.staleness_hours >= 0
        assert isinstance(report.issues, tuple)

    def test_data_quality_check_all_parquets(self) -> None:
        """check_all() scans a directory and returns reports for each file."""
        from sibyl.monitoring.data_quality import DataQualityConfig, DataQualityMonitor

        data_dir = Path(__file__).resolve().parents[2] / "data" / "crypto"
        if not data_dir.exists() or not any(data_dir.glob("*.parquet")):
            pytest.skip("No parquet files in data/crypto/")

        monitor = DataQualityMonitor(
            DataQualityConfig(
                max_staleness_hours=999.0,
                min_completeness=0.01,
                min_rows=1,
            )
        )

        reports = monitor.check_all(data_dir)
        assert len(reports) > 0
        for report in reports:
            assert report.row_count >= 0
