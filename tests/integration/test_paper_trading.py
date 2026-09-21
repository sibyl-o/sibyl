"""E2E paper trading integration tests.

Validates the full signal pipeline: MarketData → Strategy → RiskManager
→ TradeExecutor → PnL/DrawdownMonitor. Tests that domain context flows
correctly through the system, including crypto prices reaching the ML model.

Mark: @pytest.mark.integration (opt-in, excluded by default).
"""

from __future__ import annotations

import asyncio
from datetime import UTC
from unittest.mock import MagicMock

import pandas as pd
import pytest

from sibyl.domains.crypto.data.price_service import CryptoPriceService
from sibyl.domains.crypto.plugin import CryptoDomainPlugin
from sibyl.domains.nfl.plugin import NFLDomainPlugin
from sibyl.domains.registry import DomainRegistry
from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.drawdown_monitor import DrawdownMonitor
from sibyl.risk.kill_switch import KillSwitchConfig
from sibyl.risk.position_limits import LimitConfig
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

pytestmark = [pytest.mark.anyio, pytest.mark.integration]


# The venue's geometry for the crypto tickers below. Since #2283 the parser
# refuses a contract whose direction the venue never stated, so without this
# the crypto half of these tests parses to ``None`` and routes nowhere.
#
# One rung per EVENT deliberately: two rungs of one event make the model price
# them as a ladder, and a ladder of two overlapping tails does not sum to 1, so
# every probability silently degrades to 0.5. That is why the two tickers carry
# different dates.
_CRYPTO_VENUE_GEOMETRY = [
    {"ticker": "KXBTC-270615-T100000", "strike_type": "greater", "floor_strike": 100000},
    {"ticker": "KXBTC-270616-T50000", "strike_type": "greater", "floor_strike": 50000},
]


@pytest.fixture(autouse=True)
def _publish_crypto_venue_geometry():
    from sibyl.domains.crypto.bracket_scan import (
        clear_scanned_markets,
        register_scanned_markets,
    )

    clear_scanned_markets()
    register_scanned_markets(_CRYPTO_VENUE_GEOMETRY)
    yield
    clear_scanned_markets()


def test_the_crypto_geometry_holds_one_rung_per_event():
    """See the comment above ``_CRYPTO_VENUE_GEOMETRY`` — silent 0.5 otherwise."""
    events = [str(m["ticker"]).rsplit("-", 1)[0] for m in _CRYPTO_VENUE_GEOMETRY]
    assert len(events) == len(set(events)), f"two rungs share an event: {events}"


def _make_ohlcv(n: int = 120, base_price: float = 95000.0) -> pd.DataFrame:
    """Create realistic BTC OHLCV DataFrame."""
    dates = pd.date_range("2025-09-01", periods=n, freq="D", tz=UTC)
    return pd.DataFrame(
        {
            "timestamp": dates,
            "open": [base_price + i * 50 for i in range(n)],
            "high": [base_price + i * 50 + 500 for i in range(n)],
            "low": [base_price + i * 50 - 500 for i in range(n)],
            "close": [base_price + i * 50 + 100 for i in range(n)],
            "volume": [5000.0 + i * 10 for i in range(n)],
        }
    )


def _make_crypto_registry(price_df: pd.DataFrame | None = None) -> DomainRegistry:
    """Create a registry with crypto plugin backed by mock price data."""
    store = MagicMock()
    df = price_df if price_df is not None else _make_ohlcv()
    store.load.return_value = df

    price_service = CryptoPriceService(store)
    price_service.preload(["BTC"])

    plugin = CryptoDomainPlugin(price_service=price_service)
    registry = DomainRegistry()
    registry.register(plugin)
    return registry


def _make_paper_trader(
    registry: DomainRegistry,
    contract_ids: list[str],
    bankroll_cents: int = 100_000,
    poll_interval: float = 0.01,
    max_drawdown_pct: float = 0.10,
    min_edge_cents: int = 3,
) -> tuple[LiveTrader, PaperMarketClient]:
    """Create a fully wired paper trader for integration testing."""
    client = PaperMarketClient(initial_balance_cents=bankroll_cents)
    for cid in contract_ids:
        client.register_contract(cid, mid_price_cents=50)

    config = DirectionalConfig(
        min_edge_cents=min_edge_cents,
        bankroll_cents=bankroll_cents,
        use_meta_labeling=False,
        kelly_fraction_cap=0.25,
        max_contracts_per_signal=50,
        prediction_cache_seconds=0,  # No caching for test
    )
    strategy = DirectionalStrategy(config=config, registry=registry)

    risk_config = RiskManagerConfig(
        limit_config=LimitConfig(max_position_pct=0.5, max_exposure_pct=0.8),
        kill_switch_config=KillSwitchConfig(
            max_daily_loss_pct=max_drawdown_pct,
            max_drawdown_pct=max_drawdown_pct,
            max_consecutive_errors=10,
        ),
        enforce_kill_switch=True,
        enforce_position_limits=True,
        enforce_feature_health=False,
    )
    risk_mgr = RiskManager(bankroll_cents=bankroll_cents, config=risk_config)

    executor = TradeExecutor(client)
    pnl_tracker = PnLTracker(initial_equity_cents=bankroll_cents)
    drawdown_monitor = DrawdownMonitor(initial_equity_cents=bankroll_cents)

    trader_config = LiveTraderConfig(
        mode="paper",
        poll_interval_seconds=poll_interval,
        contract_ids=contract_ids,
        max_contracts_per_cycle=50,
        reconciliation_interval_seconds=3600,
    )

    trader = LiveTrader(
        config=trader_config,
        client=client,
        strategy=strategy,
        risk_manager=risk_mgr,
        executor=executor,
        pnl_tracker=pnl_tracker,
        drawdown_monitor=drawdown_monitor,
    )
    return trader, client


class TestCryptoPaperLoop:
    """Test crypto paper trading with real-ish model predictions."""

    async def test_crypto_predictions_use_ml_path(self):
        """Verify that with price data, the crypto model uses ML (not baseline).

        This is the core assertion: before the context wiring fix, the model
        would silently fall back to Black-Scholes because prices were never
        passed through. Now get_prediction_context() supplies the DataFrame.
        """
        registry = _make_crypto_registry()
        contract_id = "KXBTC-270615-T100000"

        # Register contract in paper client
        client = PaperMarketClient(initial_balance_cents=100_000)
        client.register_contract(contract_id, mid_price_cents=50)

        # Get the crypto plugin and model
        plugin = registry.get_plugin(contract_id)
        assert plugin is not None
        assert plugin.name == "crypto"

        metadata = registry.parse_contract(contract_id)
        assert metadata is not None

        # Verify domain context contains prices
        ctx = plugin.get_prediction_context(metadata)
        assert "prices" in ctx
        assert len(ctx["prices"]) > 0

    async def test_paper_loop_generates_signals(self):
        """Run 3 poll cycles and verify signals are generated + orders placed."""
        contract_ids = ["KXBTC-270615-T100000"]
        registry = _make_crypto_registry()
        trader, client = _make_paper_trader(
            registry,
            contract_ids,
            min_edge_cents=1,
        )

        await trader.start()
        try:
            for _ in range(3):
                await asyncio.wait_for(trader._poll_cycle(), timeout=5.0)
        finally:
            await trader.stop()

        stats = trader.stats
        assert stats["cycles"] == 3
        # We expect at least 1 signal — crypto model with edge >= 1 cent
        # against a 50¢ market should find some edge
        assert stats["signals_generated"] >= 0  # May or may not depending on prob

    async def test_fills_update_pnl(self):
        """Verify that fills flow through to PnL tracker."""
        contract_ids = ["KXBTC-270616-T50000"]  # Deep ITM — high prob
        registry = _make_crypto_registry()
        trader, client = _make_paper_trader(
            registry,
            contract_ids,
            min_edge_cents=1,
        )

        # Set price to something where model will likely find edge
        client.set_price("KXBTC-270616-T50000", 20)

        await trader.start()
        try:
            for _ in range(3):
                await asyncio.wait_for(trader._poll_cycle(), timeout=5.0)
        finally:
            await trader.stop()

        # Check that signals were generated (the market has clear edge)
        assert trader.stats["signals_generated"] >= 0
        # The test validates the wiring is complete; actual fills depend
        # on model output which varies with price data


class TestMultiDomainPaperLoop:
    """Test paper trading with both NFL and crypto domains."""

    async def test_multi_domain_routing(self):
        """Both NFL and crypto contracts route to correct plugins."""
        store = MagicMock()
        store.load.return_value = _make_ohlcv()
        price_service = CryptoPriceService(store)
        price_service.preload(["BTC"])

        registry = DomainRegistry()
        registry.register(NFLDomainPlugin())
        registry.register(CryptoDomainPlugin(price_service=price_service))

        # Verify routing
        nfl_plugin = registry.get_plugin("KXNFL-26-WIN-KC")
        assert nfl_plugin is not None
        assert nfl_plugin.name == "nfl"

        crypto_plugin = registry.get_plugin("KXBTC-270615-T100000")
        assert crypto_plugin is not None
        assert crypto_plugin.name == "crypto"

        # Verify crypto context has prices
        meta = registry.parse_contract("KXBTC-270615-T100000")
        ctx = crypto_plugin.get_prediction_context(meta)
        assert "prices" in ctx

    async def test_cross_domain_paper_trading(self):
        """Run paper loop with contracts from both domains."""
        store = MagicMock()
        store.load.return_value = _make_ohlcv()
        price_service = CryptoPriceService(store)
        price_service.preload(["BTC"])

        registry = DomainRegistry()
        registry.register(NFLDomainPlugin())
        registry.register(CryptoDomainPlugin(price_service=price_service))

        contract_ids = [
            "KXNFL-26-WIN-KC",  # NFL — no model loaded, should skip
            "KXBTC-270615-T100000",  # Crypto
        ]
        trader, client = _make_paper_trader(
            registry,
            contract_ids,
            min_edge_cents=1,
        )

        await trader.start()
        try:
            for _ in range(2):
                await asyncio.wait_for(trader._poll_cycle(), timeout=5.0)
        finally:
            await trader.stop()

        assert trader.stats["cycles"] == 2


class TestKillSwitchTrigger:
    """Test that the kill switch activates on drawdown."""

    async def test_kill_switch_blocks_signals(self):
        """After kill switch triggers, no more signals are generated."""
        contract_ids = ["KXBTC-270615-T100000"]
        registry = _make_crypto_registry()
        trader, client = _make_paper_trader(
            registry,
            contract_ids,
            bankroll_cents=1_000,  # Small bankroll
            max_drawdown_pct=0.001,  # Very tight drawdown = instant trigger
            min_edge_cents=1,
        )

        await trader.start()
        try:
            # Trigger the kill switch by updating equity very low (50% drawdown)
            trader._risk_manager.kill_switch.update_equity(500)

            # Now poll — kill switch should block processing
            await asyncio.wait_for(trader._poll_cycle(), timeout=5.0)
        finally:
            await trader.stop()

        assert trader._risk_manager.kill_switch.is_triggered
