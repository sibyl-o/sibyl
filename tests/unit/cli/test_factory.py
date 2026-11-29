"""Tests for CLI component factory."""

from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from sibyl.cli.factory import (
    _auto_generate_contracts,
    create_domain_plugin,
    create_live_trader,
    create_market_client,
    create_risk_manager,
    create_strategy,
)
from sibyl.config.schema import (
    ContextualBanditStrategyConfig,
    DomainConfig,
    MeanReversionStrategyConfig,
    RiskConfig,
    SibylConfig,
    StrategyConfigs,
    TraderConfig,
)
from sibyl.domains.nfl.plugin import NFLDomainPlugin
from sibyl.execution.live_trader import LiveTrader
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.risk.risk_manager import RiskManager
from sibyl.trading.arbitrage import ArbitrageStrategy
from sibyl.trading.directional import DirectionalStrategy
from sibyl.trading.market_maker import MarketMaker
from sibyl.trading.mean_reversion import MeanReversionStrategy
from sibyl.trading.signal_ensemble import SignalEnsembleStrategy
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

    def test_paper_uses_configured_spread(self):
        """Paper client uses paper_spread_cents from TraderConfig."""
        cfg = _cfg(trader=TraderConfig(paper_spread_cents=10))
        client = create_market_client(cfg, exchange="kalshi", paper=True)
        assert isinstance(client, PaperMarketClient)
        assert client._default_half_spread == 5  # 10 // 2

    def test_paper_ioc_mode_disabled(self):
        """Paper client has ioc_mode=False for resting maker orders."""
        cfg = _cfg()
        client = create_market_client(cfg, exchange="kalshi", paper=True)
        assert isinstance(client, PaperMarketClient)
        assert client._ioc_mode is False

    def test_paper_default_spread_is_6(self):
        """Default paper spread is 6 cents."""
        cfg = _cfg()
        assert cfg.trader.paper_spread_cents == 6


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
        rm, _vpin = create_risk_manager(cfg)
        assert isinstance(rm, RiskManager)

    def test_uses_bankroll(self):
        cfg = _cfg(risk=RiskConfig(bankroll_cents=75_000))
        rm, _vpin = create_risk_manager(cfg)
        assert rm._kill_switch._peak_equity_cents == 75_000

    def test_with_feature_groups(self):
        cfg = _cfg()
        groups = {"base": {"prefixes": ["x_"], "min_count": 5, "critical": True}}
        rm, _vpin = create_risk_manager(cfg, feature_groups=groups)
        assert isinstance(rm, RiskManager)

    def test_passes_group_resolver_from_registry(self):
        """Factory builds resolver from DomainRegistry and passes it through."""
        from sibyl.cli.factory import _build_group_resolver
        from sibyl.domains.registry import DomainRegistry

        registry = DomainRegistry()
        registry.register(NFLDomainPlugin(model_dir=""))
        resolver = _build_group_resolver(registry)
        assert resolver is not None
        # NFL contract → should resolve to team group
        result = resolver("KXNFL-26-WIN-KC")
        # Either resolves to "KC" (team) or "nfl" (domain fallback)
        assert result is not None

    def test_resolver_none_without_registry(self):
        """Without a registry, resolver is None."""
        from sibyl.cli.factory import _build_group_resolver

        assert _build_group_resolver(None) is None

    def test_max_correlation_pct_flows_to_limit_config(self):
        """max_correlation_pct from RiskConfig flows into LimitConfig."""
        cfg = _cfg(risk=RiskConfig(max_correlation_pct=0.08))
        rm, _vpin = create_risk_manager(cfg)
        assert rm._position_checker.config.max_correlation_pct == 0.08

    def test_margin_gate_disabled_by_default(self):
        """enable_margin_gate=False in config → RiskManager has no MarginGate."""
        cfg = _cfg()
        rm, _vpin = create_risk_manager(cfg)
        assert rm._margin_gate is None

    def test_margin_gate_enabled_via_config(self):
        """enable_margin_gate=True wires MarginGate into Layer 2.6."""
        from sibyl.risk.margin_gate import MarginGate

        cfg = _cfg(risk=RiskConfig(enable_margin_gate=True))
        rm, _vpin = create_risk_manager(cfg)
        assert isinstance(rm._margin_gate, MarginGate)

    def test_margin_gate_thresholds_flow_from_config(self):
        """Per-config thresholds reach the MarginManager attached to the gate."""
        cfg = _cfg(
            risk=RiskConfig(
                enable_margin_gate=True,
                margin_warning_utilization_pct=0.40,
                margin_soft_block_utilization_pct=0.65,
                margin_kill_switch_utilization_pct=0.80,
            )
        )
        rm, _vpin = create_risk_manager(cfg)
        assert rm._margin_gate is not None
        mgr_cfg = rm._margin_gate.manager.config
        assert mgr_cfg.warning_utilization_pct == 0.40
        assert mgr_cfg.soft_block_utilization_pct == 0.65
        assert mgr_cfg.kill_switch_utilization_pct == 0.80

    def test_a_declared_day_basis_reaches_the_kill_switch(self):
        """Panel round 2, Kimi re-run: deleting `day_basis=risk.day_basis` from
        the `RiskManager(...)` construction here left 1693 tests green. This is the
        one paper/live construction that carries `[risk] day_basis`, so without
        the wire an operator could declare a calendar, watch the config load under
        --strict, and have the book run on the domain default. The declared basis
        is one the nfl table would NOT pick by itself, so the table cannot mask a
        severed wire."""
        from sibyl.civil import Basis

        cfg = _cfg(risk=RiskConfig(day_basis="CME_TRADE_DATE"))
        rm, _vpin = create_risk_manager(cfg, domain="nfl")
        assert rm.kill_switch._basis is Basis.CME_TRADE_DATE

    def test_a_paper_domain_with_nothing_declared_sits_on_its_venues_day(self):
        """The other half of the same wire: with no `day_basis` declared, the
        domain the factory was built for decides — a paper nfl book is on the
        Kalshi Eastern day, not on INTERNAL_UTC (which rolls at 20:00 ET)."""
        from sibyl.civil import Basis

        rm, _vpin = create_risk_manager(_cfg(), domain="nfl")
        assert rm.kill_switch._basis is Basis.KALSHI_ET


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

    def test_trade_logger_names_the_books_domain(self):
        # The shared trade log is attributable only if every book stamps its domain (#2763).
        trader = create_live_trader(_cfg(), paper=True)
        assert trader._trade_logger.config.domain == "nfl"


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
        self,
        mock_svc_cls,
        mock_fetcher_cls,
        mock_store_cls,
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
        self,
        mock_svc_cls,
        mock_fetcher_cls,
        mock_store_cls,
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
            return pd.DataFrame(
                {
                    "timestamp": pd.to_datetime(["2026-02-15"]),
                    "open": [95000.0],
                    "high": [96000.0],
                    "low": [94000.0],
                    "close": [95000.0],
                    "volume": [1000.0],
                }
            )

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
        self,
        mock_svc_cls,
        mock_fetcher_cls,
        mock_store_cls,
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


class TestContractRefresherWiring:
    """Audit 2026-06-09 F#15: weather/MLB/NHL/NFL books must wire a contract
    refresher so contract_refresh_interval_seconds is not silently inert
    (the universe was frozen at the startup snapshot — the books signaled
    only settled contracts).
    """

    @staticmethod
    def _mk_kalshi_client(*args, **kwargs):
        """Mock KalshiClient: one open NY daily-high market."""
        client = MagicMock()

        async def _events(series_ticker=None, limit=5, status="open"):
            if series_ticker == "KXHIGHNY":
                return [{"event_ticker": "KXHIGHNY-26JUN10"}]
            return []

        client.get_events = AsyncMock(side_effect=_events)
        client.get_markets = AsyncMock(return_value=[{"ticker": "KXHIGHNY-26JUN10-B74.5"}])
        client.close = AsyncMock()
        return client

    def _weather_cfg(self) -> SibylConfig:
        return SibylConfig(
            risk=RiskConfig(bankroll_cents=50_000),
            domains={"weather": DomainConfig(enabled=True)},
            trader=TraderConfig(
                mode="paper",
                contract_ids=[],
                auto_generate_contracts=True,
            ),
        )

    @patch("sibyl.monitoring.freshness_sidecar.write_last_check_sidecar")
    @patch("sibyl.exchanges.kalshi.client.KalshiClient")
    @patch("sibyl.exchanges.kalshi.auth.KalshiAuth")
    def test_weather_refresher_wired(self, mock_auth, mock_client_cls, mock_sidecar):
        """domain=weather returns a callable refresher that re-discovers."""
        mock_client_cls.side_effect = self._mk_kalshi_client

        contract_ids, refresher = _auto_generate_contracts(
            ["weather"],
            self._weather_cfg(),
            MagicMock(spec=[]),  # no set_price → price-sync block skipped
            None,
            [],
            True,
        )

        assert contract_ids == ["KXHIGHNY-26JUN10-B74.5"]
        assert refresher is not None
        # The refresher re-runs discovery with a FRESH client each call.
        clients_after_startup = mock_client_cls.call_count
        assert refresher() == ["KXHIGHNY-26JUN10-B74.5"]
        assert mock_client_cls.call_count > clients_after_startup
        # Freshness sidecar stamped on startup discovery AND on refresh.
        assert mock_sidecar.call_count >= 2

    @patch("sibyl.domains.mlb.contract_generator.generate_mlb_contracts", new_callable=AsyncMock)
    @patch("sibyl.domains.mlb.contract_generator.generate_mlb_contracts_sync")
    @patch("sibyl.exchanges.kalshi.client.KalshiClient")
    @patch("sibyl.exchanges.kalshi.auth.KalshiAuth")
    def test_mlb_refresher_wired(self, mock_auth, mock_client_cls, mock_sync, mock_async):
        """domain=mlb returns a refresher that re-runs the scanner generator."""
        mock_client_cls.side_effect = lambda *a, **k: MagicMock(close=AsyncMock())
        mock_sync.return_value = ["KXMLBGAME-26JUN10LADNYM-LAD"]
        mock_async.return_value = ["KXMLBGAME-26JUN11SFGSD-SFG"]

        cfg = SibylConfig(
            risk=RiskConfig(bankroll_cents=50_000),
            domains={"mlb": DomainConfig(enabled=True)},
            trader=TraderConfig(
                mode="paper",
                contract_ids=[],
                auto_generate_contracts=True,
            ),
        )
        contract_ids, refresher = _auto_generate_contracts(
            ["mlb"], cfg, MagicMock(spec=[]), None, [], True
        )

        assert contract_ids == ["KXMLBGAME-26JUN10LADNYM-LAD"]
        assert refresher is not None
        # Refresh path uses the async generator with a fresh scan client.
        assert refresher() == ["KXMLBGAME-26JUN11SFGSD-SFG"]
        mock_async.assert_awaited()

    # ── crypto branch (#2301 item 4) ──────────────────────────────────────
    #
    # `scan_and_register_sync` had no caller under test: the weather, mlb and
    # economics branches each had one of these, the crypto branch had none. Its
    # contract has two halves and only one is visible in the return value — the
    # ids it returns are TRADED, the scan cache it leaves behind is what the
    # coherent-partition model SCORES against. A mutation that re-registers the
    # capped trade ladder over the full multi-event cache leaves every return
    # value identical, so these read the cache.

    def _crypto_scan_cfg(self) -> SibylConfig:
        return SibylConfig(
            risk=RiskConfig(bankroll_cents=50_000),
            domains={"crypto": DomainConfig(enabled=True)},
            trader=TraderConfig(mode="paper", contract_ids=[], auto_generate_contracts=True),
        )

    @staticmethod
    def _crypto_price_service(spot: float) -> MagicMock:
        svc = MagicMock()
        svc.get_prices.side_effect = lambda asset, lookback_bars=1: (
            pd.DataFrame({"close": [spot]}) if asset == "BTC" else pd.DataFrame()
        )
        return svc

    @staticmethod
    def _crypto_ladder(event: str, expiry: str) -> list[dict]:
        """One open event as the venue lists it: less tail, 5 betweens, greater tail.

        Self-contained rather than imported from ``test_bracket_scan`` — the
        ``tests`` tree is only importable when the cwd is on ``sys.path``
        (``python -m pytest``), not under the ``pytest`` console script that
        ``uv run pytest`` and CI use.
        """

        def _mkt(ticker, stype, floor=None, cap=None):
            return {
                "ticker": ticker,
                "event_ticker": event,
                "strike_type": stype,
                "floor_strike": floor,
                "cap_strike": cap,
                "expiry": expiry,
                "status": "open",
            }

        ms = [_mkt(f"{event}-T63200", "less", None, 63200)]
        for lo in range(63200, 63700, 100):
            ms.append(_mkt(f"{event}-B{lo + 50}", "between", lo, lo + 99.99))
        ms.append(_mkt(f"{event}-T63699.99", "greater", 63699.99, None))
        return ms

    @patch("sibyl.exchanges.kalshi.client.KalshiClient")
    @patch("sibyl.exchanges.kalshi.auth.KalshiAuth")
    def test_crypto_branch_trades_the_capped_ladder_and_scores_every_open_event(
        self, mock_auth, mock_client_cls
    ):
        from sibyl.domains.crypto import bracket_scan

        near = self._crypto_ladder("KXBTC-26JUN0213", "2026-06-02T21:00:00Z")
        far = self._crypto_ladder("KXBTC-26JUN0913", "2026-06-09T21:00:00Z")

        class _FakeKalshiVenue:
            """Filters by ``status`` only when one is sent, like the venue."""

            def __init__(self, *a, **k):
                self.closed = False

            async def get_markets(self, *, series_ticker, status=None):
                listed = near + far if series_ticker == "KXBTC" else []
                return [m for m in listed if m["status"] == status] if status else list(listed)

            async def close(self):
                self.closed = True

        mock_client_cls.side_effect = _FakeKalshiVenue

        bracket_scan.clear_scanned_markets()
        try:
            contract_ids, refresher = _auto_generate_contracts(
                ["crypto"],
                self._crypto_scan_cfg(),
                MagicMock(spec=[]),  # no set_price → price-sync block skipped
                self._crypto_price_service(63450.0),
                [],
                True,
            )
            # TRADED: the soonest event's ladder (2 tails + its 5 betweens, under the cap).
            assert set(contract_ids) == {m["ticker"] for m in near}
            # SCORED: BOTH events, full ladders — the cache is not the trade ladder.
            assert len(bracket_scan.scanned_event_ladder("KXBTC-26JUN0213")) == len(near)
            assert len(bracket_scan.scanned_event_ladder("KXBTC-26JUN0913")) == len(far)
            # The refresher re-scans with a FRESH client and re-registers the cache.
            assert refresher is not None
            bracket_scan.clear_scanned_markets()
            clients_after_startup = mock_client_cls.call_count
            assert set(refresher()) == {m["ticker"] for m in near}
            assert mock_client_cls.call_count > clients_after_startup
            assert len(bracket_scan.scanned_event_ladder("KXBTC-26JUN0913")) == len(far)
        finally:
            bracket_scan.clear_scanned_markets()

    def test_crypto_branch_falls_back_to_synthetic_when_the_scan_is_empty(self, monkeypatch):
        """``[]`` from the scan (offline, no credentials) → the synthetic generator,
        and the synthetic ids carry no geometry into the cache."""
        from sibyl.domains.crypto import bracket_scan

        monkeypatch.setattr(
            "sibyl.domains.crypto.bracket_scan.scan_and_register_sync",
            lambda assets, spots, **_kw: [],
        )
        monkeypatch.setattr(
            "sibyl.domains.crypto.contract_generator.generate_paper_contracts",
            lambda spots, *a, **k: ["KXBTC-SYNTHETIC-T1"],
        )
        bracket_scan.clear_scanned_markets()
        try:
            contract_ids, _ = _auto_generate_contracts(
                ["crypto"],
                self._crypto_scan_cfg(),
                MagicMock(spec=[]),
                self._crypto_price_service(63450.0),
                [],
                True,
            )
            assert contract_ids == ["KXBTC-SYNTHETIC-T1"]
            assert bracket_scan.get_scanned_market("KXBTC-SYNTHETIC-T1") is None
        finally:
            bracket_scan.clear_scanned_markets()

    def test_economics_generation_gated_on_auto_generate_contracts(self):
        """The economics branch must respect tc.auto_generate_contracts like every
        other domain — pre-fix it appended strike-less event-level ids (unsettleable
        ledger orphans) unconditionally, on top of the curated config universe."""
        curated = ["KXFEDDECISION-26MAR-H0", "KXCPI-26MAR-T3.3"]
        cfg = SibylConfig(
            risk=RiskConfig(bankroll_cents=50_000),
            domains={"economics": DomainConfig(enabled=True)},
            trader=TraderConfig(
                mode="paper",
                contract_ids=list(curated),
                auto_generate_contracts=False,
            ),
        )
        contract_ids, refresher = _auto_generate_contracts(
            ["economics"], cfg, MagicMock(spec=[]), None, list(curated), True
        )
        assert contract_ids == curated  # gate off + curated list → nothing appended
        assert refresher is None

    def test_economics_generation_runs_when_enabled(self, monkeypatch):
        # The real refresher scans Kalshi — patch a sentinel so this test pins the
        # GATING (enabled → discovery appended, refresher wired), not the scan.
        asked: list[int | None] = []

        def _refresher_factory(strikes_per_event=None):
            asked.append(strikes_per_event)
            return lambda: ["KXCPI-26NOV-T0.2", "KXFEDDECISION-26MAR-H0"]

        monkeypatch.setattr("sibyl.cli.factory._make_economics_refresher", _refresher_factory)
        cfg = SibylConfig(
            risk=RiskConfig(bankroll_cents=50_000),
            domains={"economics": DomainConfig(enabled=True)},
            trader=TraderConfig(
                mode="paper",
                contract_ids=["KXFEDDECISION-26MAR-H0"],
                auto_generate_contracts=True,
            ),
        )
        contract_ids, refresher = _auto_generate_contracts(
            ["economics"], cfg, MagicMock(spec=[]), None, ["KXFEDDECISION-26MAR-H0"], True
        )
        # Curated ∪ discovered, the overlap once.
        assert contract_ids == ["KXFEDDECISION-26MAR-H0", "KXCPI-26NOV-T0.2"]
        # The refresher is wired, so the universe follows the venue instead of freezing.
        assert refresher is not None
        assert refresher() == ["KXCPI-26NOV-T0.2", "KXFEDDECISION-26MAR-H0"]
        assert asked == [3]  # contract_generator.STRIKES_PER_EVENT, no override set

    def test_economics_generation_bootstraps_empty_universe(self, monkeypatch):
        """Same `auto_gen or not contract_ids` fallback as the other domains: an
        empty universe still bootstraps even with the gate off."""
        monkeypatch.setattr(
            "sibyl.cli.factory._make_economics_refresher",
            lambda strikes_per_event=None: lambda: ["KXCPI-26NOV-T0.2"],
        )
        cfg = SibylConfig(
            risk=RiskConfig(bankroll_cents=50_000),
            domains={"economics": DomainConfig(enabled=True)},
            trader=TraderConfig(
                mode="paper",
                contract_ids=[],
                auto_generate_contracts=False,
            ),
        )
        contract_ids, refresher = _auto_generate_contracts(
            ["economics"], cfg, MagicMock(spec=[]), None, [], True
        )
        assert contract_ids == ["KXCPI-26NOV-T0.2"]
        assert refresher is not None

    def test_the_economics_refresher_keeps_the_universe_on_a_failed_scan(self, monkeypatch):
        """A scan that raises returns [], which the refresh loop reads as "keep the
        previous universe" (as the sports refresher does)."""
        from sibyl.cli.factory import _make_economics_refresher

        def _boom(*_a, **_k):
            raise RuntimeError("no credentials")

        monkeypatch.setattr("sibyl.exchanges.kalshi.auth.KalshiAuth.from_env", _boom)
        assert _make_economics_refresher()() == []

    def test_the_economics_refresher_selects_from_every_discovery_series(self, monkeypatch):
        from sibyl.cli.factory import _make_economics_refresher
        from sibyl.domains.economics.contract_generator import DISCOVERY_SERIES

        asked: list[str] = []

        class _Client:
            def __init__(self, **_k):
                pass

            async def get_markets(self, *, series_ticker, status, with_custom_strike=False):
                asked.append(f"{series_ticker}:{status}:{with_custom_strike}")
                if series_ticker != "KXCPI":
                    return []
                return [
                    {
                        "ticker": "KXCPI-26NOV-T0.2",
                        "event_ticker": "KXCPI-26NOV",
                        "status": "active",
                        "strike_type": "greater",
                        "floor_strike": 0.2,
                        "yes_bid": 1,
                        "yes_ask": 2,
                        "close_time": "2026-12-10T13:29:00Z",
                    }
                ]

            async def close(self):
                pass

        monkeypatch.setattr("sibyl.exchanges.kalshi.auth.KalshiAuth.from_env", lambda: None)
        monkeypatch.setattr("sibyl.exchanges.kalshi.client.KalshiClient", _Client)
        assert _make_economics_refresher()() == ["KXCPI-26NOV-T0.2"]
        assert asked == [f"{s}:open:True" for s in DISCOVERY_SERIES]

    def test_an_events_strikes_are_one_exposure_unit_in_the_risk_layer(self):
        """The correlation limit and group-Kelly cap group by ``asset``/``team``, else the
        domain. Economics metadata carries neither, so every strike of every event, and
        the Fed partition, lands in ONE group: coarser than per-event, never finer."""
        from types import SimpleNamespace

        from sibyl.cli.factory import _build_group_resolver
        from sibyl.domains.economics.parser import EconomicsContractParser

        resolve = _build_group_resolver(
            SimpleNamespace(parse_contract=EconomicsContractParser().parse)
        )
        tickers = [
            "KXPAYROLLS-26NOV-T90000",
            "KXPAYROLLS-26NOV-T100000",
            "KXCPI-26NOV-T0.2",
            "KXFEDDECISION-26DEC-H0",
            "KXFEDDECISION-26DEC-H25",
        ]
        assert {resolve(t) for t in tickers} == {"economics"}

    @pytest.mark.parametrize("bad", [0, -1, "3", 2.5, True])
    def test_a_bad_strikes_per_event_refuses_the_book(self, bad):
        cfg = SibylConfig(
            risk=RiskConfig(bankroll_cents=50_000),
            domains={"economics": DomainConfig(enabled=True, extra={"strikes_per_event": bad})},
            trader=TraderConfig(mode="paper", contract_ids=[], auto_generate_contracts=True),
        )
        with pytest.raises(ValueError, match="strikes_per_event"):
            _auto_generate_contracts(["economics"], cfg, MagicMock(spec=[]), None, [], True)

    def test_strikes_per_event_comes_from_the_domain_config(self, monkeypatch):
        asked: list[int | None] = []

        def _refresher_factory(strikes_per_event=None):
            asked.append(strikes_per_event)
            return lambda: []

        monkeypatch.setattr("sibyl.cli.factory._make_economics_refresher", _refresher_factory)
        cfg = SibylConfig(
            risk=RiskConfig(bankroll_cents=50_000),
            domains={"economics": DomainConfig(enabled=True, extra={"strikes_per_event": 5})},
            trader=TraderConfig(mode="paper", contract_ids=[], auto_generate_contracts=True),
        )
        _auto_generate_contracts(["economics"], cfg, MagicMock(spec=[]), None, [], True)
        assert asked == [5]

    def test_refresh_interval_without_refresher_warns(self, caplog):
        """Configured-but-unwired refresh interval must log a WARNING."""
        cfg = _cfg(
            trader=TraderConfig(
                mode="paper",
                contract_ids=["KXNFL-26-WIN-KC"],
                contract_refresh_interval_seconds=3600.0,
            )
        )
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            trader = create_live_trader(cfg, paper=True)

        assert trader._contract_refresher is None
        assert any(
            "no contract refresher was wired" in record.getMessage() for record in caplog.records
        )


class TestRiskManagerDriftDetectorWiring:
    """Tests for PCA/autoencoder drift detector forwarding through RiskManager."""

    def test_risk_manager_forwards_pca_detector(self):
        """PCA detector is forwarded to FeatureHealthChecker."""
        mock_pca = MagicMock()
        cfg = _cfg()
        rm, _vpin = create_risk_manager(
            cfg,
            pca_detector=mock_pca,
            pca_feature_names=["feat_a", "feat_b"],
        )
        assert rm._health_checker._pca_detector is mock_pca
        assert rm._health_checker._pca_feature_names == ["feat_a", "feat_b"]

    def test_risk_manager_forwards_autoencoder_detector(self):
        """Autoencoder detector is forwarded to FeatureHealthChecker."""
        mock_ae = MagicMock()
        cfg = _cfg()
        rm, _vpin = create_risk_manager(
            cfg,
            autoencoder_detector=mock_ae,
            autoencoder_feature_names=["feat_x", "feat_y"],
        )
        assert rm._health_checker._ae_detector is mock_ae
        assert rm._health_checker._ae_feature_names == ["feat_x", "feat_y"]

    def test_risk_manager_forwards_both_detectors(self):
        """Both PCA and autoencoder detectors can be provided simultaneously."""
        mock_pca = MagicMock()
        mock_ae = MagicMock()
        cfg = _cfg()
        rm, _vpin = create_risk_manager(
            cfg,
            pca_detector=mock_pca,
            pca_feature_names=["a"],
            autoencoder_detector=mock_ae,
            autoencoder_feature_names=["b"],
        )
        assert rm._health_checker._pca_detector is mock_pca
        assert rm._health_checker._ae_detector is mock_ae

    def test_risk_manager_none_detectors_by_default(self):
        """When no detectors provided, FeatureHealthChecker gets None."""
        cfg = _cfg()
        rm, _vpin = create_risk_manager(cfg)
        assert rm._health_checker._pca_detector is None
        assert rm._health_checker._ae_detector is None


class TestDriftDetectorLoadingFromModelDir:
    """Tests for factory loading drift detectors from model directory artifacts.

    ADR-021 Phase 0: PCA / autoencoder drift detectors are DEACTIVATED by
    default (no production path writes their artifacts; FeatureHealth treats
    their output as non-blocking). Construction is re-wired only when
    SIBYL_ENABLE_DARK_DRIFT_DETECTORS=1. The load path itself is unchanged, so
    the "loaded when artifact exists" tests now set the flag to exercise it.
    """

    def test_pca_detector_loaded_when_artifact_exists(self, tmp_path, monkeypatch):
        """PCA drift detector is loaded from model_dir/pca_drift.json (flag on)."""
        monkeypatch.setenv("SIBYL_ENABLE_DARK_DRIFT_DETECTORS", "1")
        model_dir = tmp_path / "model"
        model_dir.mkdir()

        # Create mock PCA artifact
        pca_artifact = {"n_components": 0.95, "threshold_k": 3.0, "fitted": True}
        (model_dir / "pca_drift.json").write_text(json.dumps(pca_artifact))

        # Create feature importance artifact (provides feature names)
        importance = {"feat_a": 0.5, "feat_b": 0.3, "feat_c": 0.2}
        (model_dir / "feature_importance.json").write_text(json.dumps(importance))

        cfg = _cfg(domains={"nfl": DomainConfig(enabled=True, model_dir=str(model_dir))})

        with patch("sibyl.learning.feature_drift.PCADriftDetector.load") as mock_load:
            mock_detector = MagicMock()
            mock_load.return_value = mock_detector

            trader = create_live_trader(cfg, paper=True)

            mock_load.assert_called_once()
            assert trader._risk_manager._health_checker._pca_detector is mock_detector
            assert trader._risk_manager._health_checker._pca_feature_names == [
                "feat_a",
                "feat_b",
                "feat_c",
            ]

    def test_ae_detector_loaded_when_artifact_exists(self, tmp_path, monkeypatch):
        """Autoencoder drift detector loaded from model_dir/autoencoder_drift.json (flag on)."""
        monkeypatch.setenv("SIBYL_ENABLE_DARK_DRIFT_DETECTORS", "1")
        model_dir = tmp_path / "model"
        model_dir.mkdir()

        # Create mock AE artifact
        ae_artifact = {"threshold_k": 3.0, "fitted": True}
        (model_dir / "autoencoder_drift.json").write_text(json.dumps(ae_artifact))

        # Feature names
        importance = {"feat_x": 0.6, "feat_y": 0.4}
        (model_dir / "feature_importance.json").write_text(json.dumps(importance))

        cfg = _cfg(domains={"nfl": DomainConfig(enabled=True, model_dir=str(model_dir))})

        with patch("sibyl.learning.autoencoder_drift.AutoencoderDriftDetector.load") as mock_load:
            mock_detector = MagicMock()
            mock_load.return_value = mock_detector

            trader = create_live_trader(cfg, paper=True)

            mock_load.assert_called_once()
            assert trader._risk_manager._health_checker._ae_detector is mock_detector

    def test_detectors_deactivated_by_default_even_with_artifacts(self, tmp_path, monkeypatch):
        """ADR-021 Phase 0: with the flag UNSET, valid artifacts on disk are NOT
        loaded — the dark drift surface is silenced in the default production path."""
        monkeypatch.delenv("SIBYL_ENABLE_DARK_DRIFT_DETECTORS", raising=False)
        model_dir = tmp_path / "model"
        model_dir.mkdir()
        (model_dir / "pca_drift.json").write_text(
            json.dumps({"n_components": 0.95, "threshold_k": 3.0, "fitted": True})
        )
        (model_dir / "autoencoder_drift.json").write_text(json.dumps({"threshold_k": 3.0}))
        (model_dir / "feature_importance.json").write_text(json.dumps({"feat_a": 0.5}))

        cfg = _cfg(domains={"nfl": DomainConfig(enabled=True, model_dir=str(model_dir))})

        with (
            patch("sibyl.learning.feature_drift.PCADriftDetector.load") as mock_pca,
            patch("sibyl.learning.autoencoder_drift.AutoencoderDriftDetector.load") as mock_ae,
        ):
            trader = create_live_trader(cfg, paper=True)
            mock_pca.assert_not_called()
            mock_ae.assert_not_called()
            assert trader._risk_manager._health_checker._pca_detector is None
            assert trader._risk_manager._health_checker._ae_detector is None

    def test_no_artifacts_means_no_detectors(self):
        """When model dir has no drift artifacts, detectors are None."""
        cfg = _cfg()
        trader = create_live_trader(cfg, paper=True)
        assert trader._risk_manager._health_checker._pca_detector is None
        assert trader._risk_manager._health_checker._ae_detector is None

    def test_load_failure_is_graceful(self, tmp_path):
        """Failed artifact loading logs warning but doesn't crash."""
        model_dir = tmp_path / "model"
        model_dir.mkdir()

        # Write invalid JSON to trigger load failure
        (model_dir / "pca_drift.json").write_text("not valid json {{{")

        cfg = _cfg(domains={"nfl": DomainConfig(enabled=True, model_dir=str(model_dir))})
        # Should not raise
        trader = create_live_trader(cfg, paper=True)
        assert isinstance(trader, LiveTrader)
        assert trader._risk_manager._health_checker._pca_detector is None


class TestStrategySelector:
    """Tests for contextual strategy selector wiring in factory."""

    def test_selector_not_created_when_disabled(self):
        """Strategy selector is not created when contextual_bandit.enabled=False."""
        cfg = _cfg()
        trader = create_live_trader(cfg, paper=True)
        assert trader._strategy_selector is None

    def test_selector_created_and_subscribed_when_enabled(self):
        """When contextual_bandit.enabled=True, selector is created and subscribed."""
        strategies = StrategyConfigs()
        strategies.contextual_bandit = ContextualBanditStrategyConfig(enabled=True)
        cfg = _cfg(strategies=strategies)
        trader = create_live_trader(cfg, paper=True)
        assert hasattr(trader, "_strategy_selector")
        assert trader._strategy_selector is not None
        # Verify it has the on_settlement protocol (SettlementBus subscriber)
        assert hasattr(trader._strategy_selector, "on_settlement")

    def test_selector_includes_primary_strategy(self):
        """Selector's strategy names include the primary strategy."""
        strategies = StrategyConfigs()
        strategies.contextual_bandit = ContextualBanditStrategyConfig(enabled=True)
        cfg = _cfg(strategies=strategies)
        trader = create_live_trader(cfg, paper=True, strategy="directional")
        selector = trader._strategy_selector
        assert "directional" in selector._arms


class TestPaperExecutorCostModel:
    """Tests for zero-slippage executor in paper mode."""

    def test_paper_executor_has_lightweight_cost_model(self):
        """Paper mode uses a lightweight cost model (slippage only, no exchange fees)."""
        cfg = _cfg()
        trader = create_live_trader(cfg, paper=True)
        cost_model = trader._executor._cost_model
        assert cost_model is not None
        assert cost_model.slippage_cents == cfg.trader.paper_slippage_cents
        assert cost_model.exchange_fee_cents == 0

    def test_paper_strategy_keeps_cost_model(self):
        """Strategy should still have KALSHI_COSTS for edge calculation."""
        cfg = _cfg()
        trader = create_live_trader(cfg, paper=True)
        # DirectionalStrategy stores cost_model in config
        assert trader._strategy._config.cost_model is not None


class TestPaperPositionRestore:
    """Tests for restoring paper client positions from PnL checkpoint."""

    def test_positions_restored_from_checkpoint(self, tmp_path):
        """Paper client gets positions synced from PnL checkpoint."""
        from sibyl.markets.base import Side
        from sibyl.monitoring.pnl_tracker import PnLTracker

        # Create a checkpoint with an open position
        tracker = PnLTracker(initial_equity_cents=50_000)
        tracker.record_fill("KXNFL-26-WIN-KC", Side.YES, 55, 10)
        checkpoint_path = str(tmp_path / "checkpoint.json")
        tracker.save_checkpoint(checkpoint_path)

        cfg = _cfg(
            trader=TraderConfig(
                mode="paper",
                contract_ids=["KXNFL-26-WIN-KC"],
                checkpoint_path=checkpoint_path,
            ),
        )
        trader = create_live_trader(cfg, paper=True)
        client = trader._client

        assert isinstance(client, PaperMarketClient)
        # Position should be restored
        assert "KXNFL-26-WIN-KC" in client._positions
        pos = client._positions["KXNFL-26-WIN-KC"]
        assert pos.side == Side.YES
        assert pos.quantity == 10
        assert pos.avg_entry_cents == 55
        # Balance should reflect the cost of the position
        assert client._balance_cents == 50_000 - (55 * 10)

    def test_empty_checkpoint_no_positions(self, tmp_path):
        """Checkpoint with no positions doesn't add any to paper client."""
        from sibyl.monitoring.pnl_tracker import PnLTracker

        tracker = PnLTracker(initial_equity_cents=50_000)
        checkpoint_path = str(tmp_path / "checkpoint.json")
        tracker.save_checkpoint(checkpoint_path)

        cfg = _cfg(
            trader=TraderConfig(
                mode="paper",
                contract_ids=["KXNFL-26-WIN-KC"],
                checkpoint_path=checkpoint_path,
            ),
        )
        trader = create_live_trader(cfg, paper=True)
        client = trader._client

        assert isinstance(client, PaperMarketClient)
        assert len(client._positions) == 0
        assert client._balance_cents == 50_000

    def test_multiple_positions_restored(self, tmp_path):
        """Multiple positions are all restored correctly."""
        from sibyl.markets.base import Side
        from sibyl.monitoring.pnl_tracker import PnLTracker

        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("CONTRACT-A", Side.YES, 40, 20)
        tracker.record_fill("CONTRACT-B", Side.NO, 30, 15)
        checkpoint_path = str(tmp_path / "checkpoint.json")
        tracker.save_checkpoint(checkpoint_path)

        cfg = _cfg(
            trader=TraderConfig(
                mode="paper",
                contract_ids=["CONTRACT-A", "CONTRACT-B"],
                checkpoint_path=checkpoint_path,
            ),
        )
        trader = create_live_trader(cfg, paper=True)
        client = trader._client

        assert isinstance(client, PaperMarketClient)
        assert len(client._positions) == 2
        assert client._positions["CONTRACT-A"].quantity == 20
        assert client._positions["CONTRACT-B"].quantity == 15
        # Balance synced from PnL tracker cash (100K - 40*20 - 30*15)
        assert client._balance_cents == tracker._cash_cents


class TestMultiStrategyEnsembleWrapping:
    """Tests for automatic directional + mean_reversion ensemble wrapping."""

    def _cfg_with_mean_reversion(self, enabled: bool = True) -> SibylConfig:
        """Create a config with mean_reversion enabled or disabled."""
        strategies = StrategyConfigs()
        strategies.mean_reversion = MeanReversionStrategyConfig(
            enabled=enabled,
            entry_z_threshold=2.0,
            exit_z_threshold=0.5,
            lookback_window=50,
            min_observations=20,
            min_days_to_expiry=1.0,
            reversion_confidence=0.6,
            kelly_fraction_cap=0.10,
            max_contracts_per_signal=50,
            cooldown_seconds=120,
        )
        return _cfg(strategies=strategies)

    def test_directional_with_mean_reversion_returns_ensemble(self):
        """When mean_reversion enabled + directional, returns SignalEnsembleStrategy."""
        cfg = self._cfg_with_mean_reversion(enabled=True)
        strat = create_strategy("directional", cfg)
        assert isinstance(strat, SignalEnsembleStrategy)
        assert strat.name == "signal_ensemble"

    def test_directional_without_mean_reversion_returns_directional(self):
        """When mean_reversion disabled, returns plain DirectionalStrategy."""
        cfg = self._cfg_with_mean_reversion(enabled=False)
        strat = create_strategy("directional", cfg)
        assert isinstance(strat, DirectionalStrategy)
        assert strat.name == "directional"

    def test_default_config_returns_directional(self):
        """Default config (mean_reversion disabled) returns DirectionalStrategy."""
        cfg = _cfg()
        strat = create_strategy("directional", cfg)
        assert isinstance(strat, DirectionalStrategy)

    def test_ensemble_has_two_child_strategies(self):
        """Ensemble wraps exactly 2 child strategies."""
        cfg = self._cfg_with_mean_reversion(enabled=True)
        strat = create_strategy("directional", cfg)
        assert isinstance(strat, SignalEnsembleStrategy)
        assert len(strat._strategies) == 2

    def test_ensemble_children_are_correct_types(self):
        """First child is DirectionalStrategy, second is MeanReversionStrategy."""
        cfg = self._cfg_with_mean_reversion(enabled=True)
        strat = create_strategy("directional", cfg)
        assert isinstance(strat, SignalEnsembleStrategy)
        assert isinstance(strat._strategies[0], DirectionalStrategy)
        assert isinstance(strat._strategies[1], MeanReversionStrategy)

    def test_ensemble_config_min_agreement(self):
        """Ensemble uses min_agreement=0.4 so individual signals pass."""
        cfg = self._cfg_with_mean_reversion(enabled=True)
        strat = create_strategy("directional", cfg)
        assert isinstance(strat, SignalEnsembleStrategy)
        assert strat._config.min_agreement == 0.4

    def test_ensemble_config_no_unanimous_edge(self):
        """Ensemble uses require_unanimous_edge=False."""
        cfg = self._cfg_with_mean_reversion(enabled=True)
        strat = create_strategy("directional", cfg)
        assert isinstance(strat, SignalEnsembleStrategy)
        assert strat._config.require_unanimous_edge is False

    def test_ensemble_config_confidence_weighted(self):
        """Ensemble uses confidence_weighted combination method."""
        cfg = self._cfg_with_mean_reversion(enabled=True)
        strat = create_strategy("directional", cfg)
        assert isinstance(strat, SignalEnsembleStrategy)
        assert strat._config.combination_method == "confidence_weighted"

    def test_mean_reversion_child_uses_config_params(self):
        """MeanReversionStrategy child gets its config from the TOML section."""
        strategies = StrategyConfigs()
        strategies.mean_reversion = MeanReversionStrategyConfig(
            enabled=True,
            entry_z_threshold=3.0,
            kelly_fraction_cap=0.05,
            cooldown_seconds=200,
        )
        cfg = _cfg(strategies=strategies)
        strat = create_strategy("directional", cfg)
        assert isinstance(strat, SignalEnsembleStrategy)
        mr = strat._strategies[1]
        assert isinstance(mr, MeanReversionStrategy)
        assert mr._config.entry_z_threshold == 3.0
        assert mr._config.kelly_fraction_cap == 0.05
        assert mr._config.cooldown_seconds == 200

    def test_mean_reversion_child_uses_bankroll_from_risk(self):
        """MeanReversionStrategy child inherits bankroll from risk config."""
        strategies = StrategyConfigs()
        strategies.mean_reversion = MeanReversionStrategyConfig(enabled=True)
        cfg = _cfg(
            strategies=strategies,
            risk=RiskConfig(bankroll_cents=200_000),
        )
        strat = create_strategy("directional", cfg)
        assert isinstance(strat, SignalEnsembleStrategy)
        mr = strat._strategies[1]
        assert isinstance(mr, MeanReversionStrategy)
        assert mr._config.bankroll_cents == 200_000

    def test_mean_reversion_standalone_not_affected(self):
        """Creating mean_reversion directly still works independently."""
        strategies = StrategyConfigs()
        strategies.mean_reversion = MeanReversionStrategyConfig(enabled=True)
        cfg = _cfg(strategies=strategies)
        strat = create_strategy("mean_reversion", cfg)
        assert isinstance(strat, MeanReversionStrategy)
        assert not isinstance(strat, SignalEnsembleStrategy)

    def test_live_trader_gets_ensemble_when_mean_reversion_enabled(self):
        """create_live_trader passes ensemble strategy to LiveTrader."""
        strategies = StrategyConfigs()
        strategies.mean_reversion = MeanReversionStrategyConfig(enabled=True)
        cfg = _cfg(strategies=strategies)
        trader = create_live_trader(cfg, paper=True)
        assert isinstance(trader._strategy, SignalEnsembleStrategy)


class TestVPINGateWiring:
    """Tests for VPIN toxicity gate wiring through factory → RiskManager → LiveTrader."""

    def test_vpin_not_created_when_disabled(self):
        """Factory does not create VPINEstimator when enforce_vpin_gate=False."""
        cfg = _cfg(risk=RiskConfig(bankroll_cents=50_000, enforce_vpin_gate=False))
        rm, vpin = create_risk_manager(cfg)
        assert vpin is None
        assert rm._vpin_estimator is None
        assert rm.config.enforce_vpin_gate is False

    def test_vpin_created_when_enabled(self):
        """Factory creates VPINEstimator when enforce_vpin_gate=True."""
        cfg = _cfg(
            risk=RiskConfig(
                bankroll_cents=50_000,
                enforce_vpin_gate=True,
                vpin_bucket_volume=100,
                vpin_n_buckets=20,
                vpin_toxicity_threshold=0.8,
                vpin_scale_threshold=0.4,
                vpin_min_scale=0.2,
            )
        )
        rm, vpin = create_risk_manager(cfg)
        assert vpin is not None
        assert rm._vpin_estimator is vpin
        assert rm.config.enforce_vpin_gate is True
        # Verify config values propagated
        assert vpin._config.bucket_volume == 100
        assert vpin._config.n_buckets == 20
        assert vpin._config.toxicity_threshold == 0.8
        assert vpin._config.scale_threshold == 0.4
        assert vpin._config.min_scale == 0.2

    def test_vpin_defaults(self):
        """Factory uses default VPIN config values."""
        cfg = _cfg(risk=RiskConfig(bankroll_cents=50_000, enforce_vpin_gate=True))
        rm, vpin = create_risk_manager(cfg)
        assert vpin is not None
        assert vpin._config.bucket_volume == 50
        assert vpin._config.n_buckets == 50
        assert vpin._config.toxicity_threshold == 0.7

    def test_risk_manager_receives_vpin(self):
        """RiskManager has VPIN estimator stored and enforce flag set."""
        cfg = _cfg(risk=RiskConfig(bankroll_cents=50_000, enforce_vpin_gate=True))
        rm, vpin = create_risk_manager(cfg)
        assert rm._vpin_estimator is not None
        assert rm._vpin_estimator is vpin

    def test_live_trader_receives_vpin_when_enabled(self):
        """LiveTrader gets VPINEstimator when enforce_vpin_gate=True."""
        cfg = _cfg(risk=RiskConfig(bankroll_cents=50_000, enforce_vpin_gate=True))
        trader = create_live_trader(cfg, paper=True)
        assert trader._vpin_estimator is not None
        assert trader._risk_manager._vpin_estimator is trader._vpin_estimator

    def test_live_trader_no_vpin_when_disabled(self):
        """LiveTrader gets no VPINEstimator when enforce_vpin_gate=False."""
        cfg = _cfg(risk=RiskConfig(bankroll_cents=50_000, enforce_vpin_gate=False))
        trader = create_live_trader(cfg, paper=True)
        assert trader._vpin_estimator is None

    def test_live_trader_vpin_fed_on_fill(self):
        """LiveTrader feeds VPIN estimator on fill events."""
        from sibyl.markets.base import Order, Side
        from sibyl.risk.vpin_gate import VPINEstimator

        cfg = _cfg(risk=RiskConfig(bankroll_cents=50_000, enforce_vpin_gate=True))
        trader = create_live_trader(cfg, paper=True)
        vpin = trader._vpin_estimator
        assert isinstance(vpin, VPINEstimator)

        # Simulate a fill
        order = Order(
            order_id="test-001",
            contract_id="KXNFL-26-WIN-KC",
            side=Side.YES,
            price_cents=55,
            quantity=10,
            status="filled",
        )
        order.avg_fill_price_cents = 55
        order.filled_quantity = 10

        signal = MagicMock()
        signal.contract_id = "KXNFL-26-WIN-KC"
        signal.side = Side.YES
        signal.price_cents = 55
        signal.quantity = 10
        signal.metadata = {}

        initial_buy_vol = vpin._buy_volume
        initial_sell_vol = vpin._sell_volume
        trader._on_fill_callback(order, signal)

        # VPIN should have been fed: YES side maps to buy, volume increased
        assert vpin._buy_volume > initial_buy_vol or len(vpin._buckets) > 0
        assert vpin._sell_volume == initial_sell_vol  # Sell side unchanged

    def test_schema_vpin_fields_exist(self):
        """RiskConfig has all VPIN fields with correct defaults."""
        rc = RiskConfig()
        assert rc.enforce_vpin_gate is False
        assert rc.vpin_bucket_volume == 50
        assert rc.vpin_n_buckets == 50
        assert rc.vpin_toxicity_threshold == 0.7
        assert rc.vpin_scale_threshold == 0.5
        assert rc.vpin_min_scale == 0.3


class TestEconomicsSettlerRateCuts:
    """Stream 3 — KXRATECUTCOUNT settler dispatch.

    Closes the silent skip-clause that dropped these contracts despite the
    parser routing them through with valid types. Mirrors the structural
    pattern of the FED block (DFF before/after each FOMC meeting in horizon).
    """

    def _macro_with_dff(self, dff_rows: list[tuple[str, float]]) -> dict:
        """Build a fake macro dict with only a DFF series."""
        df = pd.DataFrame(
            {
                "timestamp": pd.to_datetime([d for d, _ in dff_rows]),
                "value": [v for _, v in dff_rows],
            }
        )
        return {"DFF": df}

    def test_rate_cuts_settles_above_threshold(self, monkeypatch):
        """KXRATECUTCOUNT-26DEC31-T2 with two 25bp cuts at FOMC meetings → YES.

        FOMC 2026 has 8 meetings; we plant rate cuts at the Mar 18 and Sep 16
        meetings (each 25bp) and a hold at every other meeting. The venue lists
        T2 as "Exactly 2 cuts", so it resolves YES; T1 and T3 resolve NO
        (asserted at the end).
        """
        import datetime as _dt
        from datetime import UTC, datetime

        from sibyl.cli import factory as factory_mod

        # Pin "today" to a date past the horizon so the settler will resolve.
        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2027, 1, 5, tzinfo=tz or UTC)

        monkeypatch.setattr(_dt, "datetime", FakeDateTime)

        # Build a DFF series with cuts at March + September meetings.
        # Pre-Jan-28 hold at 4.50, post still 4.50 (no cut).
        # Pre-Mar-18 4.50, post 4.25 (25bp cut).
        # Pre-Apr-29 4.25, post 4.25 (hold).
        # Pre-Jun-17 4.25, post 4.25 (hold).
        # Pre-Jul-29 4.25, post 4.25 (hold).
        # Pre-Sep-16 4.25, post 4.00 (25bp cut).
        # Pre-Oct-28 4.00, post 4.00 (hold).
        # Pre-Dec-09 4.00, post 4.00 (hold).
        dff_rows = [
            ("2025-12-15", 4.50),
            ("2026-01-27", 4.50),
            ("2026-01-30", 4.50),
            ("2026-03-17", 4.50),
            ("2026-03-20", 4.25),
            ("2026-04-28", 4.25),
            ("2026-05-01", 4.25),
            ("2026-06-16", 4.25),
            ("2026-06-19", 4.25),
            ("2026-07-28", 4.25),
            ("2026-07-31", 4.25),
            ("2026-09-15", 4.25),
            ("2026-09-18", 4.00),
            ("2026-10-27", 4.00),
            ("2026-10-30", 4.00),
            ("2026-12-08", 4.00),
            ("2026-12-11", 4.00),
        ]
        macro = self._macro_with_dff(dff_rows)

        # Patch MacroDataProvider.load() to return our fake macro.
        from sibyl.domains.shared.macro_provider import MacroDataProvider

        monkeypatch.setattr(MacroDataProvider, "load", lambda self: macro)

        settle = factory_mod._make_economics_fred_reader()
        result = settle({"KXRATECUTCOUNT-26DEC31-T2"})

        # 3rd element = the realized scalar (cut count) for ladder-CRPS scoring.
        assert result == [("KXRATECUTCOUNT-26DEC31-T2", True, 2.0)], (
            f"Expected YES (exactly 2 cuts on T2) + realized count 2.0, got {result}"
        )

        # The venue's KXRATECUTCOUNT-26DEC31-T{N} is strike_type `between` with
        # floor = cap = N ("Exactly N cuts"). Two cuts settle T1 NO; the old
        # `cut_count >= threshold` settled it YES.
        assert sorted(settle({"KXRATECUTCOUNT-26DEC31-T1", "KXRATECUTCOUNT-26DEC31-T3"})) == [
            ("KXRATECUTCOUNT-26DEC31-T1", False, 2.0),
            ("KXRATECUTCOUNT-26DEC31-T3", False, 2.0),
        ]

    def test_rate_cuts_skipped_before_horizon(self, monkeypatch):
        """A KXRATECUTCOUNT contract whose horizon is in the future is not settled."""
        import datetime as _dt
        from datetime import UTC, datetime

        from sibyl.cli import factory as factory_mod

        # Pin "today" to BEFORE the contract's Dec 31 horizon.
        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 6, 1, tzinfo=tz or UTC)

        monkeypatch.setattr(_dt, "datetime", FakeDateTime)

        settle = factory_mod._make_economics_fred_reader()
        result = settle({"KXRATECUTCOUNT-26DEC31-T1"})

        assert result == [], f"Expected no settlement before horizon, got {result}"

    def test_other_deferred_types_skip_cleanly(self, monkeypatch):
        """KXGDP, KXFEDCOMBO, KXLCPIMAXYOY remain deferred — must not crash.

        Explicit assertion that the settler returns an empty list rather
        than raising, even when fed contracts with valid parser routing
        but no settle block. Guards against future regressions where a
        new ctype slips past the gate without a handler.
        """
        import datetime as _dt
        from datetime import UTC, datetime

        from sibyl.cli import factory as factory_mod

        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2027, 6, 1, tzinfo=tz or UTC)

        monkeypatch.setattr(_dt, "datetime", FakeDateTime)

        deferred_contracts = {
            "KXGDP-26Q4-T2.0",
            "KXFEDCOMBO-26MAR-0-T0",
            "KXLCPIMAXYOY-27-P3",
        }

        settle = factory_mod._make_economics_fred_reader()
        result = settle(deferred_contracts)

        # All three must skip — none should appear in settlements.
        settled_ids = {cid for cid, _ in result}
        for cid in deferred_contracts:
            assert cid not in settled_ids, (
                f"{cid} unexpectedly settled — handler added without test update?"
            )


class TestEconomicsSettlerGDP:
    """KXGDP settler branch (closes the TODO that left 100% of the economics
    recording stream unsettleable — 757 KXGDP ledger rows, 0 settled ever).

    Settles annualized QoQ real GDP growth from GDPC1 LEVELS: the parquet's
    rows are stamped at QUARTER START (Q2-2026 -> 2026-04-01), while the
    parser's meta month is the quarter END — the branch must key the start
    month or it never settles (the latent guard bug found in review).
    """

    def _macro_with_gdp(self, rows: list[tuple[str, float]]) -> dict:
        df = pd.DataFrame(
            {
                "timestamp": pd.to_datetime([d for d, _ in rows]),
                "value": [v for _, v in rows],
            }
        )
        return {"GDPC1": df}

    def _pin_today(self, monkeypatch, y, m, d):
        import datetime as _dt
        from datetime import UTC, datetime

        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(y, m, d, tzinfo=tz or UTC)

        monkeypatch.setattr(_dt, "datetime", FakeDateTime)

    def _patched_settler(self, monkeypatch, macro):
        from sibyl.cli import factory as factory_mod
        from sibyl.domains.shared.macro_provider import MacroDataProvider

        monkeypatch.setattr(MacroDataProvider, "load", lambda self: macro)
        return factory_mod._make_economics_fred_reader()

    def test_gdp_above_threshold_settles_yes(self, monkeypatch):
        # 23400 -> 23517 QoQ = +0.5%, annualized (1.005^4 - 1) ~= +2.02% >= 1.5
        self._pin_today(monkeypatch, 2026, 8, 5)  # past the Jul-28 release gate
        macro = self._macro_with_gdp([("2026-01-01", 23400.0), ("2026-04-01", 23517.0)])
        settle = self._patched_settler(monkeypatch, macro)
        result = settle({"KXGDP-26Q2-T1.5"})
        assert len(result) == 1
        cid, outcome, realized = result[0]
        assert (cid, outcome) == ("KXGDP-26Q2-T1.5", True)
        # The one-decimal value BEA publishes (2.015 rounded), which is what the
        # venue settles on (venue_terms).
        assert realized == 2.0

    def test_gdp_on_the_strike_settles_no_like_the_venue(self, monkeypatch):
        # The venue record: KXGDP-26JUL30-T1.5 finalized "no", expiration_value
        # "1.5" ("more than 1.5" on the one-decimal BEA value). This repo used to
        # settle it YES because the unrounded value (1.50015 on gmk's ledger; this
        # fixture gives 1.50014) is >= 1.5.
        self._pin_today(monkeypatch, 2026, 8, 5)
        macro = self._macro_with_gdp([("2026-01-01", 23400.0), ("2026-04-01", 23487.269)])
        settle = self._patched_settler(monkeypatch, macro)
        assert settle({"KXGDP-26JUL30-T1.5"}) == [("KXGDP-26JUL30-T1.5", False, 1.5)]

    def test_gdp_rounds_half_up_across_the_strike(self, monkeypatch):
        # 1.5502 publishes as 1.6 (> 1.5, YES); 1.5499 publishes as 1.5 (NO).
        self._pin_today(monkeypatch, 2026, 8, 5)
        up = self._macro_with_gdp([("2026-01-01", 23400.0), ("2026-04-01", 23490.164)])
        assert self._patched_settler(monkeypatch, up)({"KXGDP-26JUL30-T1.5"}) == [
            ("KXGDP-26JUL30-T1.5", True, 1.6)
        ]
        down = self._macro_with_gdp([("2026-01-01", 23400.0), ("2026-04-01", 23490.147)])
        assert self._patched_settler(monkeypatch, down)({"KXGDP-26JUL30-T1.5"}) == [
            ("KXGDP-26JUL30-T1.5", False, 1.5)
        ]

    def _macro_with_cpi(self, prev: float, curr: float) -> dict:
        return {
            "CPIAUCSL": pd.DataFrame(
                {"timestamp": pd.to_datetime(["2026-07-01", "2026-08-01"]), "value": [prev, curr]}
            )
        }

    @pytest.mark.parametrize(
        ("prev", "curr"),
        [
            (float("inf"), float("inf")),  # NaN growth (panel round 3)
            (float("inf"), 25000.0),  # a finite -100.0 growth (panel round 4)
            (25000.0, float("inf")),  # inf growth
            (25000.0, 0.0),  # a fabricated -100.0 (panel round 5)
            (25000.0, -25000.0),  # the 4th power erases the sign: 0.0 (panel round 5)
        ],
    )
    def test_an_invalid_gdp_level_never_settles(self, monkeypatch, prev, curr):
        # GDP settles in its own branch, so it needs its own guard, on the LEVELS.
        self._pin_today(monkeypatch, 2026, 8, 5)
        macro = self._macro_with_gdp([("2026-01-01", prev), ("2026-04-01", curr)])
        settle = self._patched_settler(monkeypatch, macro)
        assert settle({"KXGDP-26JUL30-T1.5"}) == []

    def test_a_non_finite_cpi_print_never_settles(self, monkeypatch):
        # A NaN compares False under every strict test, which would settle NO on no
        # data; the settler must skip it instead.
        self._pin_today(monkeypatch, 2026, 9, 20)
        settle = self._patched_settler(monkeypatch, self._macro_with_cpi(300.0, float("nan")))
        assert settle({"KXCPI-26AUG-T0.2", "KXCPI-26AUG-T0.3"}) == []

    def test_a_monthly_row_is_read_on_the_named_observation_basis(self, monkeypatch):
        # Each row's observation day is read on ONE named basis (_observation_day,
        # _FED_OBS_BASIS = INTERNAL_UTC; check_civil_day_basis), never the zone the
        # frame happens to carry. Stamped 22:00 ET the evening before, these are the
        # July and August rows (07-01 and 08-01 02:00Z); a bare `.dt.date` read them
        # as June 30 and July 31 and settled nothing.
        self._pin_today(monkeypatch, 2026, 9, 20)
        stamps = pd.to_datetime(["2026-06-30 22:00", "2026-07-31 22:00"]).tz_localize(
            "America/New_York"
        )
        macro = {"CPIAUCSL": pd.DataFrame({"timestamp": stamps, "value": [300.0, 300.6]})}
        settle = self._patched_settler(monkeypatch, macro)
        assert sorted(settle({"KXCPI-26AUG-T0.1", "KXCPI-26AUG-T0.2"})) == [
            ("KXCPI-26AUG-T0.1", True, 0.2),
            ("KXCPI-26AUG-T0.2", False, 0.2),
        ]

    def test_cpi_on_the_strike_settles_no(self, monkeypatch):
        # 300.0 -> 300.6 is +0.2% MoM: "more than 0.2% (single-decimal)" is NO,
        # while T0.1 is YES. The old `>=` settled T0.2 YES.
        self._pin_today(monkeypatch, 2026, 9, 20)
        settle = self._patched_settler(monkeypatch, self._macro_with_cpi(300.0, 300.6))
        assert sorted(settle({"KXCPI-26AUG-T0.1", "KXCPI-26AUG-T0.2"})) == [
            ("KXCPI-26AUG-T0.1", True, 0.2),
            ("KXCPI-26AUG-T0.2", False, 0.2),
        ]

    def test_cpi_rounds_half_up_across_the_strike(self, monkeypatch):
        # +0.25% publishes as 0.3 (> 0.2, YES); +0.2497% publishes as 0.2 (NO).
        self._pin_today(monkeypatch, 2026, 9, 20)
        up = self._patched_settler(monkeypatch, self._macro_with_cpi(300.0, 300.75))
        assert up({"KXCPI-26AUG-T0.2"}) == [("KXCPI-26AUG-T0.2", True, 0.3)]
        down = self._patched_settler(monkeypatch, self._macro_with_cpi(300.0, 300.749))
        assert down({"KXCPI-26AUG-T0.2"}) == [("KXCPI-26AUG-T0.2", False, 0.2)]

    def test_cpi_exact_tie_publishes_up_like_bls(self, monkeypatch):
        # 280.000 -> 280.700 is exactly +0.25%, which BLS publishes as 0.3 (YES on
        # T0.2). The float quotient is 0.24999999999999592, which would publish 0.2.
        self._pin_today(monkeypatch, 2026, 9, 20)
        settle = self._patched_settler(monkeypatch, self._macro_with_cpi(280.0, 280.7))
        assert settle({"KXCPI-26AUG-T0.2"}) == [("KXCPI-26AUG-T0.2", True, 0.3)]

    def test_cpi_reads_its_own_month_once_the_next_has_landed(self, monkeypatch):
        # A settle that waits for the venue can run after the NEXT month's row exists.
        # KXCPI-26AUG is August's change (+0.3%), never September's (+1.0%) (#2540 panel).
        self._pin_today(monkeypatch, 2026, 10, 20)
        macro = {
            "CPIAUCSL": pd.DataFrame(
                {
                    "timestamp": pd.to_datetime(["2026-07-01", "2026-08-01", "2026-09-01"]),
                    "value": [300.0, 300.9, 303.909],
                }
            )
        }
        settle = self._patched_settler(monkeypatch, macro)
        assert settle({"KXCPI-26AUG-T0.2"}) == [("KXCPI-26AUG-T0.2", True, 0.3)]

    def test_payrolls_read_their_own_month_once_the_next_has_landed(self, monkeypatch):
        self._pin_today(monkeypatch, 2026, 8, 10)
        macro = {
            "PAYEMS": pd.DataFrame(
                {
                    "timestamp": pd.to_datetime(["2026-05-01", "2026-06-01", "2026-07-01"]),
                    "value": [160000.0, 160150.0, 160500.0],
                }
            )
        }
        settle = self._patched_settler(monkeypatch, macro)
        assert settle({"KXPAYROLLS-26JUN-T100000"}) == [("KXPAYROLLS-26JUN-T100000", True, 150.0)]

    @pytest.mark.parametrize(
        ("series", "cid", "stamps", "values"),
        [
            # The data month itself is missing (BLS skipped Oct-2025 CPI in the shutdown):
            # no realized value, never July's change passed off as August's.
            (
                "CPIAUCSL",
                "KXCPI-26AUG-T0.2",
                ["2026-06-01", "2026-07-01", "2026-09-01"],
                [300.0, 303.0, 306.0],
            ),
            # The month BEFORE is missing: no change over two months.
            (
                "CPIAUCSL",
                "KXCPI-26AUG-T0.2",
                ["2026-06-01", "2026-08-01", "2026-09-01"],
                [300.0, 303.0, 306.0],
            ),
            (
                "PAYEMS",
                "KXPAYROLLS-26JUN-T100000",
                ["2026-04-01", "2026-05-01", "2026-07-01"],
                [159000.0, 160000.0, 160500.0],
            ),
            (
                "PAYEMS",
                "KXPAYROLLS-26JUN-T100000",
                ["2026-04-01", "2026-06-01", "2026-07-01"],
                [159000.0, 160150.0, 160500.0],
            ),
        ],
    )
    def test_a_missing_month_yields_no_realized_value(
        self, monkeypatch, series, cid, stamps, values
    ):
        self._pin_today(monkeypatch, 2026, 10, 20)
        macro = {series: pd.DataFrame({"timestamp": pd.to_datetime(stamps), "value": values})}
        settle = self._patched_settler(monkeypatch, macro)
        assert settle({cid}) == []

    def test_payrolls_on_the_strike_settles_no(self, monkeypatch):
        # "above 150000": a print of exactly 150k is NO.
        self._pin_today(monkeypatch, 2026, 7, 10)
        macro = {
            "PAYEMS": pd.DataFrame(
                {
                    "timestamp": pd.to_datetime(["2026-05-01", "2026-06-01"]),
                    "value": [160000.0, 160150.0],
                }
            )
        }
        settle = self._patched_settler(monkeypatch, macro)
        assert settle({"KXPAYROLLS-26JUN-T150000"}) == [("KXPAYROLLS-26JUN-T150000", False, 150.0)]

    def test_gdp_below_threshold_settles_no(self, monkeypatch):
        self._pin_today(monkeypatch, 2026, 8, 5)
        macro = self._macro_with_gdp([("2026-01-01", 23400.0), ("2026-04-01", 23517.0)])
        settle = self._patched_settler(monkeypatch, macro)
        result = settle({"KXGDP-26Q2-T3.0"})
        assert result[0][:2] == ("KXGDP-26Q2-T3.0", False)

    def test_gdp_skips_before_release_window(self, monkeypatch):
        # Jul-20 < the Jul-28 earliest-attempt gate for Q2 -> hold, never guess
        self._pin_today(monkeypatch, 2026, 7, 20)
        macro = self._macro_with_gdp([("2026-01-01", 23400.0), ("2026-04-01", 23517.0)])
        settle = self._patched_settler(monkeypatch, macro)
        assert settle({"KXGDP-26Q2-T1.5"}) == []

    def test_gdp_skips_when_quarter_row_absent(self, monkeypatch):
        # Stale parquet: BEA advance estimate not ingested yet -> skip (the
        # guard must key the QUARTER-START month; quarter-end would never match)
        self._pin_today(monkeypatch, 2026, 8, 5)
        macro = self._macro_with_gdp([("2025-10-01", 23300.0), ("2026-01-01", 23400.0)])
        settle = self._patched_settler(monkeypatch, macro)
        assert settle({"KXGDP-26Q2-T1.5"}) == []

    def test_gdp_skips_without_prior_quarter(self, monkeypatch):
        self._pin_today(monkeypatch, 2026, 8, 5)
        macro = self._macro_with_gdp([("2026-04-01", 23517.0)])
        settle = self._patched_settler(monkeypatch, macro)
        assert settle({"KXGDP-26Q2-T1.5"}) == []

    def test_gdp_skips_on_gapped_series(self, monkeypatch):
        # Prior ROW is Q4-2025, not Q1-2026: growth across the gap would be
        # wrong — hold, never guess.
        self._pin_today(monkeypatch, 2026, 8, 5)
        macro = self._macro_with_gdp([("2025-10-01", 23300.0), ("2026-04-01", 23517.0)])
        settle = self._patched_settler(monkeypatch, macro)
        assert settle({"KXGDP-26Q2-T1.5"}) == []

    def test_gdp_skips_on_nan_value(self, monkeypatch):
        # float(NaN) doesn't raise — unguarded it flows into the comparison
        # and silently settles NO (panel finding).
        self._pin_today(monkeypatch, 2026, 8, 5)
        macro = self._macro_with_gdp([("2026-01-01", 23400.0), ("2026-04-01", float("nan"))])
        settle = self._patched_settler(monkeypatch, macro)
        assert settle({"KXGDP-26Q2-T1.5"}) == []

    def test_gdp_q4_release_gate_wraps_year(self, monkeypatch):
        # Q4-2026 (month=12) releases late Jan-2027: the gate must wrap the
        # year, and the branch must settle from the Q4 + Q3 rows.
        self._pin_today(monkeypatch, 2027, 2, 5)
        macro = self._macro_with_gdp([("2026-07-01", 23517.0), ("2026-10-01", 23635.0)])
        settle = self._patched_settler(monkeypatch, macro)
        # 23517 -> 23635 = +0.5% QoQ ~= +2.02% annualized >= 1.5 -> YES
        assert settle({"KXGDP-26Q4-T1.5"})[0][:2] == ("KXGDP-26Q4-T1.5", True)

    def test_fed_cut_realized_scalar_is_negative_bps(self, monkeypatch):
        """Fix-forward semantics lock (panel): a CUT's realized_value must be
        the SIGNED delta (-25.0), never a magnitude — settled rows are never
        rewritten, so a sign error would be baked into the ledger forever."""
        self._pin_today(monkeypatch, 2026, 8, 5)
        # DFF 4.50 before the Jul-29 FOMC, 4.25 after -> delta -25bps.
        macro = {
            "DFF": pd.DataFrame(
                {
                    "timestamp": pd.to_datetime(["2026-07-28", "2026-07-31"]),
                    "value": [4.50, 4.25],
                }
            )
        }
        settle = self._patched_settler(monkeypatch, macro)
        assert settle({"KXFEDDECISION-26JUL-C25"}) == [("KXFEDDECISION-26JUL-C25", True, -25.0)]

    def test_payrolls_realized_scalar_is_thousands(self, monkeypatch):
        """Fix-forward semantics lock (panel): realized payrolls is in
        THOUSANDS (206.0 for a 206k print), matching the parser's /1000
        strike scaling — a raw-count scalar would be a 1000x unit error."""
        self._pin_today(monkeypatch, 2026, 7, 10)  # past first-Friday July
        macro = {
            "PAYEMS": pd.DataFrame(
                {
                    "timestamp": pd.to_datetime(["2026-05-01", "2026-06-01"]),
                    "value": [160000.0, 160206.0],  # PAYEMS is in thousands
                }
            )
        }
        settle = self._patched_settler(monkeypatch, macro)
        assert settle({"KXPAYROLLS-26JUN-T150000"}) == [("KXPAYROLLS-26JUN-T150000", True, 206.0)]

    def test_gdp_release_date_ticker_form_settles(self, monkeypatch):
        # The live Kalshi form (KXGDP-26JUL30) routes through the same branch.
        self._pin_today(monkeypatch, 2026, 8, 5)
        macro = self._macro_with_gdp([("2026-01-01", 23400.0), ("2026-04-01", 23517.0)])
        settle = self._patched_settler(monkeypatch, macro)
        assert settle({"KXGDP-26JUL30-T1.5"})[0][:2] == ("KXGDP-26JUL30-T1.5", True)


# ──────────────────────────────────────────────────────────────────────
# Checkpoint baseline-desync guard (trip #324, 2026-06-04; #2250, 2026-09-17)
#
# Moved to tests/unit/cli/test_checkpoint_baseline_desync.py, where the cases
# are driven through the real _restore_checkpoint instead of re-implementing
# its body inline. The old TestRebaseClearsPhantomTrip did exactly that, and
# pinned the defect: it asserted `dd.max_drawdown_pct == 0.0` and a peak
# collapsed to the ledger as the CORRECT outcome.
# ──────────────────────────────────────────────────────────────────────


class TestSetupCryptoPriceService:
    """The production CryptoPriceService construction must inject ALL the
    supplementary fetchers. A missing injection is silent: every refresh_*
    method no-ops on its fetcher-is-None guard, so the corresponding cache
    starves with no error anywhere (the third link of the dead chain fixed
    across #1219/#1220 — refresh_options_summaries was wired but the
    options_fetcher was never injected here)."""

    def test_injects_all_supplementary_fetchers(self, tmp_path):
        from sibyl.cli.factory import _setup_crypto_price_service

        config = _cfg(
            domains={
                "crypto": DomainConfig(
                    enabled=True,
                    model_dir="/tmp/test_models",
                    extra={"data_dir": str(tmp_path)},
                )
            }
        )
        svc = _setup_crypto_price_service(config, ["crypto"])

        assert svc is not None
        # The fetcher-is-None guards make a missing injection silent — pin
        # every injection so a future refactor can't quietly starve a cache.
        assert svc._iv_fetcher is not None
        assert svc._options_fetcher is not None
        assert svc._derivatives_fetcher is not None
        assert svc._macro_fetcher is not None
        assert svc._fear_greed_fetcher is not None
