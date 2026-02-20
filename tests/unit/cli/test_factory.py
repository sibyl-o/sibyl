"""Tests for CLI component factory."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from sibyl.cli.factory import (
    create_domain_plugin,
    create_live_trader,
    create_market_client,
    create_risk_manager,
    create_strategy,
)
from sibyl.config.schema import (
    DomainConfig,
    RiskConfig,
    SibylConfig,
    TraderConfig,
)
from sibyl.domains.nfl.plugin import NFLDomainPlugin
from sibyl.execution.live_trader import LiveTrader
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.risk.risk_manager import RiskManager
from sibyl.trading.arbitrage import ArbitrageStrategy
from sibyl.trading.directional import DirectionalStrategy
from sibyl.trading.market_maker import MarketMaker
from sibyl.trading.stat_arb import StatArbStrategy


def _cfg(**overrides) -> SibylConfig:
    """Create a SibylConfig with sensible defaults for testing."""
    defaults = {
        "risk": RiskConfig(bankroll_cents=50_000),
        "domains": {"nfl": DomainConfig(enabled=True, model_dir="/tmp/test_models")},
        "trader": TraderConfig(
            mode="paper",
            contract_ids=["KXNFL-26-WIN-KC", "KXNFL-26-WIN-BUF"],
        ),
    }
    defaults.update(overrides)
    return SibylConfig(**defaults)


class TestCreateMarketClient:
    def test_paper_returns_paper_client(self):
        cfg = _cfg()
        client = create_market_client(cfg, exchange="kalshi", paper=True)
        assert isinstance(client, PaperMarketClient)

    def test_paper_uses_bankroll(self):
        cfg = _cfg(risk=RiskConfig(bankroll_cents=200_000))
        client = create_market_client(cfg, exchange="kalshi", paper=True)
        assert isinstance(client, PaperMarketClient)
        assert client._initial_balance_cents == 200_000

    def test_unknown_exchange_raises(self):
        cfg = _cfg()
        with pytest.raises(ValueError, match="Unknown exchange"):
            create_market_client(cfg, exchange="binance", paper=False)

    def test_paper_ignores_exchange(self):
        """Paper mode returns PaperMarketClient regardless of exchange name."""
        cfg = _cfg()
        client = create_market_client(cfg, exchange="polymarket", paper=True)
        assert isinstance(client, PaperMarketClient)


class TestCreateDomainPlugin:
    def test_nfl_returns_plugin(self):
        cfg = _cfg()
        plugin = create_domain_plugin("nfl", cfg)
        assert isinstance(plugin, NFLDomainPlugin)
        assert plugin.name == "nfl"

    def test_nfl_uses_model_dir(self):
        cfg = _cfg(domains={"nfl": DomainConfig(model_dir="/my/models")})
        plugin = create_domain_plugin("nfl", cfg)
        assert plugin._model_dir == "/my/models"

    def test_nhl_returns_plugin(self):
        cfg = _cfg(domains={"nhl": DomainConfig(enabled=True, model_dir="/tmp/nhl")})
        plugin = create_domain_plugin("nhl", cfg)
        assert plugin.name == "nhl"

    def test_nhl_uses_model_dir(self):
        cfg = _cfg(domains={"nhl": DomainConfig(model_dir="/my/nhl_v1")})
        plugin = create_domain_plugin("nhl", cfg)
        assert plugin._model_dir == "/my/nhl_v1"

    def test_nhl_no_domain_config(self):
        cfg = _cfg(domains={})
        plugin = create_domain_plugin("nhl", cfg)
        assert plugin.name == "nhl"
        assert plugin._model_dir == ""

    def test_unknown_domain_raises(self):
        cfg = _cfg()
        with pytest.raises(ValueError, match="Unknown domain"):
            create_domain_plugin("politics", cfg)


class TestCreateStrategy:
    def test_directional(self):
        cfg = _cfg()
        strat = create_strategy("directional", cfg)
        assert isinstance(strat, DirectionalStrategy)
        assert strat.name == "directional"

    def test_market_maker(self):
        cfg = _cfg()
        strat = create_strategy("market_maker", cfg)
        assert isinstance(strat, MarketMaker)

    def test_arbitrage(self):
        cfg = _cfg()
        strat = create_strategy("arbitrage", cfg)
        assert isinstance(strat, ArbitrageStrategy)

    def test_stat_arb(self):
        cfg = _cfg()
        strat = create_strategy("stat_arb", cfg)
        assert isinstance(strat, StatArbStrategy)

    def test_unknown_strategy_raises(self):
        cfg = _cfg()
        with pytest.raises(ValueError, match="Unknown strategy"):
            create_strategy("momentum", cfg)

    def test_directional_uses_config(self):
        cfg = _cfg()
        cfg.strategies.directional.min_edge_cents = 10
        strat = create_strategy("directional", cfg)
        assert strat._config.min_edge_cents == 10


class TestCreateRiskManager:
    def test_returns_risk_manager(self):
        cfg = _cfg()
        rm = create_risk_manager(cfg)
        assert isinstance(rm, RiskManager)

    def test_uses_bankroll(self):
        cfg = _cfg(risk=RiskConfig(bankroll_cents=75_000))
        rm = create_risk_manager(cfg)
        assert rm._kill_switch._peak_equity_cents == 75_000

    def test_with_feature_groups(self):
        cfg = _cfg()
        groups = {"base": {"prefixes": ["x_"], "min_count": 5, "critical": True}}
        rm = create_risk_manager(cfg, feature_groups=groups)
        assert isinstance(rm, RiskManager)


class TestCreateLiveTrader:
    def test_paper_trader(self):
        cfg = _cfg()
        trader = create_live_trader(cfg, paper=True)
        assert isinstance(trader, LiveTrader)
        assert trader._config.mode == "paper"
        assert isinstance(trader._client, PaperMarketClient)

    def test_paper_seeds_contracts(self):
        cfg = _cfg()
        trader = create_live_trader(cfg, paper=True)
        client = trader._client
        assert isinstance(client, PaperMarketClient)
        assert "KXNFL-26-WIN-KC" in client._markets

    def test_contract_ids_from_config(self):
        cfg = _cfg(trader=TraderConfig(contract_ids=["A", "B", "C"]))
        trader = create_live_trader(cfg, paper=True)
        assert trader._config.contract_ids == ["A", "B", "C"]

    def test_monitoring_components_created(self):
        cfg = _cfg()
        trader = create_live_trader(cfg, paper=True)
        assert trader._pnl_tracker is not None
        assert trader._drawdown_monitor is not None
        assert trader._trade_logger is not None
        assert trader._alert_manager is not None


class TestCryptoBootstrapRecovery:
    """Tests for crypto paper trading bootstrap failure handling.

    These test the bootstrap logic by patching at the source modules where
    classes are defined, since factory.py uses deferred imports inside the
    function body.
    """

    def _crypto_cfg(self, **extra_domain) -> SibylConfig:
        """Create config for crypto paper trading."""
        domain_extra = {"price_interval": "1h", **extra_domain}
        return SibylConfig(
            risk=RiskConfig(bankroll_cents=50_000),
            domains={
                "crypto": DomainConfig(
                    enabled=True,
                    model_dir="models/crypto_v6",
                    extra=domain_extra,
                ),
            },
            trader=TraderConfig(
                mode="paper",
                contract_ids=[],
                auto_generate_contracts=True,
            ),
        )

    @patch("sibyl.domains.crypto.data.store.CryptoDataStore")
    @patch("sibyl.domains.crypto.data.fetcher.CryptoDataFetcher")
    @patch("sibyl.domains.crypto.data.price_service.CryptoPriceService")
    def test_bootstrap_fetch_error_does_not_crash(
        self, mock_svc_cls, mock_fetcher_cls, mock_store_cls,
    ):
        """If bootstrap fetch fails, create_live_trader still returns a trader."""
        mock_svc = MagicMock()
        mock_svc_cls.return_value = mock_svc
        mock_svc.get_prices.return_value = pd.DataFrame(
            columns=["timestamp", "open", "high", "low", "close", "volume"],
        )

        # refresh() raises (simulates Binance down)
        async def _fail(asset):
            raise ConnectionError("Binance unreachable")

        mock_svc.refresh = _fail
        mock_svc.preload = MagicMock()
        mock_svc.preload_supplementary = MagicMock()

        cfg = self._crypto_cfg()
        # Should NOT raise — bootstrap failure is caught
        trader = create_live_trader(cfg, domain="crypto", paper=True)
        assert isinstance(trader, LiveTrader)
        # Contracts should be empty (no data available)
        assert trader._config.contract_ids == []
        # But refresher should be set for recovery
        assert trader._contract_refresher is not None

    @patch("sibyl.domains.crypto.data.store.CryptoDataStore")
    @patch("sibyl.domains.crypto.data.fetcher.CryptoDataFetcher")
    @patch("sibyl.domains.crypto.data.price_service.CryptoPriceService")
    def test_bootstrap_success_generates_contracts(
        self, mock_svc_cls, mock_fetcher_cls, mock_store_cls,
    ):
        """When bootstrap succeeds, contracts are auto-generated."""
        mock_svc = MagicMock()
        mock_svc_cls.return_value = mock_svc

        # First call (bootstrap check): empty → triggers fetch
        # After fetch: return price data
        call_count = [0]

        def _get_prices(asset, lookback_bars=100):
            call_count[0] += 1
            if call_count[0] <= 2:
                # First 2 calls: bootstrap check — empty
                return pd.DataFrame(
                    columns=["timestamp", "open", "high", "low", "close", "volume"],
                )
            # After bootstrap: return data
            return pd.DataFrame({
                "timestamp": pd.to_datetime(["2026-02-15"]),
                "open": [95000.0], "high": [96000.0], "low": [94000.0],
                "close": [95000.0], "volume": [1000.0],
            })

        mock_svc.get_prices = _get_prices
        mock_svc.preload = MagicMock()
        mock_svc.preload_supplementary = MagicMock()

        async def _refresh_ok(asset):
            return 100

        mock_svc.refresh = _refresh_ok

        cfg = self._crypto_cfg()
        trader = create_live_trader(cfg, domain="crypto", paper=True)
        assert isinstance(trader, LiveTrader)
        # Contracts should be generated from spot prices
        assert len(trader._config.contract_ids) > 0

    @patch("sibyl.domains.crypto.data.store.CryptoDataStore")
    @patch("sibyl.domains.crypto.data.fetcher.CryptoDataFetcher")
    @patch("sibyl.domains.crypto.data.price_service.CryptoPriceService")
    def test_refresher_always_created_even_on_empty_prices(
        self, mock_svc_cls, mock_fetcher_cls, mock_store_cls,
    ):
        """Refresher callback is created even when bootstrap has no price data."""
        mock_svc = MagicMock()
        mock_svc_cls.return_value = mock_svc
        mock_svc.get_prices.return_value = pd.DataFrame(
            columns=["timestamp", "open", "high", "low", "close", "volume"],
        )
        mock_svc.preload = MagicMock()
        mock_svc.preload_supplementary = MagicMock()

        async def _refresh_ok(asset):
            return 0

        mock_svc.refresh = _refresh_ok

        cfg = self._crypto_cfg()
        trader = create_live_trader(cfg, domain="crypto", paper=True)

        # Key assertion: refresher is set even though no contracts generated
        assert trader._contract_refresher is not None
        # And calling it returns [] since prices are still empty
        result = trader._contract_refresher()
        assert result == []
