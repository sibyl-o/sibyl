"""Tests for CLI component factory."""

from __future__ import annotations

from unittest.mock import patch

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

    def test_unknown_domain_raises(self):
        cfg = _cfg()
        with pytest.raises(ValueError, match="Unknown domain"):
            create_domain_plugin("crypto", cfg)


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
