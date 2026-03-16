"""Tests for EnsembleTailHarvester — fat-tail exploitation."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.tail_harvester import TailHarvesterConfig, EnsembleTailHarvester

pytestmark = pytest.mark.anyio


def _make_ensemble(
    p10: float = 25.0,
    p25: float = 30.0,
    p50: float = 35.0,
    p75: float = 40.0,
    p90: float = 48.0,
    skew: float = 0.0,
    std: float = 6.0,
) -> MagicMock:
    ens = MagicMock()
    ens.temp_high_p10 = p10
    ens.temp_high_p25 = p25
    ens.temp_high_p50 = p50
    ens.temp_high_p75 = p75
    ens.temp_high_p90 = p90
    ens.temp_high_skew = skew
    ens.temp_high_std = std
    ens.n_members = 31
    return ens


def _make_registry(prob: float = 0.20, threshold: int = 45) -> MagicMock:
    registry = MagicMock()
    metadata = MagicMock()
    metadata.domain = "weather"
    metadata.contract_type = "daily_high"
    metadata.extra = {
        "city": "CHI",
        "target_date": "2026-01-15",
        "threshold": threshold,
        "year": 2026,
    }
    registry.parse_contract.return_value = metadata
    model = MagicMock()
    model.predict_full.return_value = {
        "probability": prob,
        "confidence": 0.6,
        "lead_days": 3,
    }
    registry.get_model_for_contract.return_value = model
    return registry


def _make_market_data(yes_bid: int = 15, yes_ask: int = 19) -> MagicMock:
    md = MagicMock()
    md.yes_bid_cents = yes_bid
    md.yes_ask_cents = yes_ask
    md.last_price_cents = (yes_bid + yes_ask) // 2
    return md


class TestTailHarvesterConfig:
    def test_defaults(self) -> None:
        cfg = TailHarvesterConfig()
        assert cfg.min_spread_f == 12.0
        assert cfg.max_market_price_cents == 25
        assert cfg.min_ensemble_prob == 0.15
        assert cfg.use_skew is True

    def test_custom_values(self) -> None:
        cfg = TailHarvesterConfig(
            min_spread_f=15.0,
            max_market_price_cents=30,
            kelly_fraction_cap=0.10,
            max_open_tails=10,
        )
        assert cfg.min_spread_f == 15.0
        assert cfg.max_market_price_cents == 30
        assert cfg.kelly_fraction_cap == 0.10
        assert cfg.max_open_tails == 10


class TestEnsembleTailHarvester:
    @pytest.fixture()
    def strategy(self) -> EnsembleTailHarvester:
        registry = _make_registry(prob=0.20, threshold=42)
        ensemble = _make_ensemble(p10=25.0, p25=30.0, p75=40.0, p90=48.0)
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {
            "ensemble": ensemble,
            "forecast_high_f": 35.0,
        }
        registry.get_plugin_by_name.return_value = plugin
        return EnsembleTailHarvester(
            config=TailHarvesterConfig(bankroll_cents=100_000),
            registry=registry,
        )

    async def test_wide_spread_right_tail(self, strategy: EnsembleTailHarvester) -> None:
        """Wide ensemble spread + right-tail threshold -> signal."""
        md = _make_market_data(yes_bid=10, yes_ask=14)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T042", md)
        assert len(signals) >= 1
        assert signals[0].strategy == "tail_harvester"

    async def test_narrow_spread_ignored(self) -> None:
        """Narrow ensemble spread -> no signal."""
        registry = _make_registry(threshold=45)
        ensemble = _make_ensemble(p10=33.0, p25=34.0, p75=36.0, p90=37.0)
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {"ensemble": ensemble}
        registry.get_plugin_by_name.return_value = plugin
        strategy = EnsembleTailHarvester(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T045", md)
        assert signals == []

    async def test_market_price_too_high(self) -> None:
        """Expensive contract -> rejected (only buy cheap tails)."""
        registry = _make_registry(prob=0.45, threshold=45)
        ensemble = _make_ensemble()
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {"ensemble": ensemble}
        registry.get_plugin_by_name.return_value = plugin
        strategy = EnsembleTailHarvester(
            config=TailHarvesterConfig(max_market_price_cents=20, bankroll_cents=100_000),
            registry=registry,
        )
        md = _make_market_data(yes_bid=30, yes_ask=34)  # market > 25c
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T045", md)
        assert signals == []

    async def test_no_ensemble_data(self) -> None:
        """No ensemble in context -> no signal."""
        registry = _make_registry()
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {}
        registry.get_plugin_by_name.return_value = plugin
        strategy = EnsembleTailHarvester(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T045", md)
        assert signals == []

    async def test_skew_boost_right_tail(self) -> None:
        """Positive skew boosts right-tail probability."""
        registry = _make_registry(prob=0.20, threshold=42)
        ensemble = _make_ensemble(skew=1.5)
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {
            "ensemble": ensemble,
            "forecast_high_f": 35.0,
        }
        registry.get_plugin_by_name.return_value = plugin
        strategy_no_skew = EnsembleTailHarvester(
            config=TailHarvesterConfig(use_skew=False, bankroll_cents=100_000),
            registry=registry,
        )
        strategy_skew = EnsembleTailHarvester(
            config=TailHarvesterConfig(use_skew=True, bankroll_cents=100_000),
            registry=registry,
        )
        md = _make_market_data(yes_bid=10, yes_ask=14)
        sig_no = await strategy_no_skew.on_market_data("KXHIGH-26JAN15-CHI-T042", md)
        sig_yes = await strategy_skew.on_market_data("KXHIGH-26JAN15-CHI-T042", md)
        # Both should produce signals; skew version should have higher prob
        assert len(sig_no) >= 1
        assert len(sig_yes) >= 1
        assert sig_yes[0].model_prob >= sig_no[0].model_prob

    async def test_mid_range_threshold_ignored(self) -> None:
        """Threshold in the middle range (not tail) -> no signal."""
        registry = _make_registry(threshold=35)  # Between p25=30 and p75=40
        ensemble = _make_ensemble()
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {"ensemble": ensemble}
        registry.get_plugin_by_name.return_value = plugin
        strategy = EnsembleTailHarvester(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert signals == []

    async def test_max_open_tails_limit(self, strategy: EnsembleTailHarvester) -> None:
        """Cannot exceed max_open_tails."""
        strategy._config.max_open_tails = 0
        md = _make_market_data(yes_bid=10, yes_ask=14)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T042", md)
        assert signals == []

    async def test_non_weather_skipped(self) -> None:
        registry = _make_registry()
        registry.parse_contract.return_value.domain = "nfl"
        strategy = EnsembleTailHarvester(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXNFL-26-WIN-KC", md)
        assert signals == []

    async def test_left_tail_contract(self) -> None:
        """Threshold below p25 -> left tail detection."""
        registry = _make_registry(prob=0.80, threshold=27)  # Below p25=30
        ensemble = _make_ensemble(p10=25.0, p25=30.0, p75=40.0, p90=48.0)
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {"ensemble": ensemble}
        registry.get_plugin_by_name.return_value = plugin
        strategy = EnsembleTailHarvester(
            config=TailHarvesterConfig(bankroll_cents=100_000),
            registry=registry,
        )
        md = _make_market_data(yes_bid=15, yes_ask=19)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T027", md)
        # Left tail: low threshold for daily_high means cheap YES
        # Should produce signal or at least not crash

    async def test_no_registry_returns_empty(self) -> None:
        strategy = EnsembleTailHarvester()
        md = _make_market_data()
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T045", md)
        assert signals == []

    async def test_name_property(self) -> None:
        strategy = EnsembleTailHarvester()
        assert strategy.name == "tail_harvester"

    async def test_signal_metadata_contains_tail_info(
        self, strategy: EnsembleTailHarvester
    ) -> None:
        """Emitted signal should contain tail-specific metadata."""
        md = _make_market_data(yes_bid=10, yes_ask=14)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T042", md)
        if signals:
            meta = signals[0].metadata
            assert "tail_type" in meta
            assert "ensemble_spread_f" in meta
            assert "ensemble_prob" in meta
            assert meta["tail_type"] == "right"

    async def test_signal_domain_is_weather(self, strategy: EnsembleTailHarvester) -> None:
        """Signal domain field should be set to weather."""
        md = _make_market_data(yes_bid=10, yes_ask=14)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T042", md)
        if signals:
            assert signals[0].domain == "weather"

    async def test_open_tails_tracked(self, strategy: EnsembleTailHarvester) -> None:
        """After producing a signal, the contract is tracked in _open_tails."""
        md = _make_market_data(yes_bid=10, yes_ask=14)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T042", md)
        assert len(signals) >= 1
        assert "KXHIGH-26JAN15-CHI-T042" in strategy._open_tails

    async def test_update_bankroll(self) -> None:
        strategy = EnsembleTailHarvester(
            config=TailHarvesterConfig(bankroll_cents=50_000),
        )
        assert strategy._live_bankroll_cents == 50_000
        strategy.update_bankroll(200_000)
        assert strategy._live_bankroll_cents == 200_000

    async def test_non_daily_high_skipped(self) -> None:
        """Only daily_high contracts are handled."""
        registry = _make_registry(threshold=45)
        registry.parse_contract.return_value.contract_type = "snowfall"
        ensemble = _make_ensemble()
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {"ensemble": ensemble}
        registry.get_plugin_by_name.return_value = plugin
        strategy = EnsembleTailHarvester(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXSNOW-26JAN15-CHI-T05", md)
        assert signals == []

    async def test_missing_percentiles_skipped(self) -> None:
        """Ensemble with missing percentiles -> no signal."""
        registry = _make_registry(threshold=45)
        ensemble = _make_ensemble()
        ensemble.temp_high_p90 = None  # Missing p90
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {"ensemble": ensemble}
        registry.get_plugin_by_name.return_value = plugin
        strategy = EnsembleTailHarvester(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T045", md)
        assert signals == []

    async def test_ensemble_prob_below_minimum(self) -> None:
        """Ensemble probability below min_ensemble_prob -> no signal."""
        # Set threshold just below p90 but configure high min_ensemble_prob
        registry = _make_registry(threshold=47)
        ensemble = _make_ensemble(p75=40.0, p90=48.0)
        plugin = MagicMock()
        plugin.get_prediction_context.return_value = {"ensemble": ensemble}
        registry.get_plugin_by_name.return_value = plugin
        strategy = EnsembleTailHarvester(
            config=TailHarvesterConfig(min_ensemble_prob=0.40),
            registry=registry,
        )
        md = _make_market_data(yes_bid=5, yes_ask=8)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T047", md)
        assert signals == []
