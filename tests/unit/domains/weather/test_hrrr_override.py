"""Tests for HRRROverrideStrategy — short-range resolution edge."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.hrrr_override import HRRROverrideConfig, HRRROverrideStrategy


def _make_registry(
    prob: float = 0.65,
    lead_days: int = 1,
    hrrr_high: float | None = 40.0,
    gfs_high: float = 35.0,
) -> MagicMock:
    registry = MagicMock()
    metadata = MagicMock()
    metadata.domain = "weather"
    metadata.contract_type = "daily_high"
    metadata.extra = {
        "city": "CHI",
        "target_date": "2026-01-15",
        "threshold": 35,
        "year": 2026,
        "game_key": "2026-01-15-CHI-daily_high-35",
    }
    registry.parse_contract.return_value = metadata

    model = MagicMock()
    model.predict_full.return_value = {
        "probability": prob,
        "confidence": 0.7,
        "lead_days": lead_days,
        "nwp_disagreement_f": 3.0,
    }
    registry.get_model_for_contract.return_value = model

    hrrr_data = MagicMock()
    hrrr_data.forecast_high_f = hrrr_high
    hrrr_data.forecast_low_f = 22.0
    hrrr_data.wind_speed_max_mph = 20.0

    plugin = MagicMock()
    plugin.get_prediction_context.return_value = {
        "forecast_high_f": gfs_high,
        "forecast_low_f": 20.0,
        "hrrr": hrrr_data,
    }
    registry.get_plugin_by_name.return_value = plugin

    # The override now prices the contract's CELL, so it needs the event's partition —
    # the same ladder the trader registers before its predict loop. Registered here with
    # the tested threshold as the tail matching the metric's canonical side, so `T35`
    # still means P(high > 35) and these assertions keep their meaning.
    from sibyl.domains.weather import ladder_cache

    t = float(metadata.extra["threshold"])
    ladder_cache.clear()
    if metadata.contract_type == "daily_low":
        ladder_cache.register(
            "CHI", "2026-01-15", "daily_low", [t, t + 0.5, t + 2.5, t + 4.5, t + 5]
        )
    else:
        ladder_cache.register(
            "CHI", "2026-01-15", "daily_high", [t - 5, t - 4.5, t - 2.5, t - 0.5, t]
        )
    return registry


def _make_market_data(yes_bid: int = 50, yes_ask: int = 54) -> MagicMock:
    md = MagicMock()
    md.yes_bid_cents = yes_bid
    md.yes_ask_cents = yes_ask
    md.last_price_cents = (yes_bid + yes_ask) // 2
    return md


class TestHRRROverrideConfig:
    def test_defaults(self) -> None:
        cfg = HRRROverrideConfig()
        assert cfg.trigger_disagreement_f == 3.0
        assert cfg.hrrr_weight == 0.8
        assert cfg.max_lead_days == 1


class TestHRRROverrideStrategy:
    @pytest.mark.anyio
    async def test_hrrr_override_triggers(self) -> None:
        """Large HRRR-GFS disagreement on short lead -> override signal."""
        registry = _make_registry(prob=0.60, lead_days=1, hrrr_high=42.0, gfs_high=35.0)
        strategy = HRRROverrideStrategy(
            config=HRRROverrideConfig(bankroll_cents=100_000),
            registry=registry,
        )
        md = _make_market_data(yes_bid=50, yes_ask=54)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert len(signals) == 1
        assert signals[0].metadata.get("hrrr_override") is True

    @pytest.mark.anyio
    async def test_no_hrrr_data_passthrough(self) -> None:
        """Without HRRR data, no signal."""
        registry = _make_registry(hrrr_high=None)
        registry.get_plugin_by_name.return_value.get_prediction_context.return_value = {
            "forecast_high_f": 35.0,
            "forecast_low_f": 20.0,
        }
        strategy = HRRROverrideStrategy(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_lead_time_filter(self) -> None:
        """Lead days > max_lead_days -> no signal."""
        registry = _make_registry(lead_days=3, hrrr_high=42.0, gfs_high=35.0)
        strategy = HRRROverrideStrategy(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_small_disagreement_no_signal(self) -> None:
        """HRRR-GFS disagreement below trigger -> no signal."""
        registry = _make_registry(lead_days=1, hrrr_high=36.0, gfs_high=35.0)
        strategy = HRRROverrideStrategy(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_hrrr_weight_in_blend(self) -> None:
        """HRRR-weighted probability uses configured weight."""
        registry = _make_registry(prob=0.50, lead_days=0, hrrr_high=45.0, gfs_high=35.0)
        strategy = HRRROverrideStrategy(
            config=HRRROverrideConfig(hrrr_weight=0.9, bankroll_cents=100_000),
            registry=registry,
        )
        md = _make_market_data(yes_bid=40, yes_ask=44)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert len(signals) == 1
        assert signals[0].model_prob > 0.50

    @pytest.mark.anyio
    async def test_non_weather_skipped(self) -> None:
        registry = _make_registry()
        registry.parse_contract.return_value.domain = "crypto"
        strategy = HRRROverrideStrategy(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXBTC-26JAN15-T50000", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_probability_bounded(self) -> None:
        """Output probability stays in [0.01, 0.99]."""
        registry = _make_registry(prob=0.95, lead_days=0, hrrr_high=60.0, gfs_high=35.0)
        strategy = HRRROverrideStrategy(
            config=HRRROverrideConfig(bankroll_cents=100_000),
            registry=registry,
        )
        md = _make_market_data(yes_bid=50, yes_ask=54)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        if signals:
            assert 0.01 <= signals[0].model_prob <= 0.99

    @pytest.mark.anyio
    async def test_daily_low_contract(self) -> None:
        """Works for daily_low contracts too."""
        registry = _make_registry(lead_days=0, hrrr_high=42.0, gfs_high=35.0)
        registry.parse_contract.return_value.contract_type = "daily_low"
        # The metric flips AFTER `_make_registry` ran, so its daily_high ladder is keyed
        # under the wrong metric and the override would refuse. Register the daily_low
        # partition for the same threshold: less 35 | [35,36] | [37,38] | [39,40] | >40.
        from sibyl.domains.weather import ladder_cache

        t = float(registry.parse_contract.return_value.extra["threshold"])
        ladder_cache.register(
            "CHI", "2026-01-15", "daily_low", [t, t + 0.5, t + 2.5, t + 4.5, t + 5]
        )
        hrrr_data = MagicMock()
        hrrr_data.forecast_high_f = 42.0
        hrrr_data.forecast_low_f = 15.0
        registry.get_plugin_by_name.return_value.get_prediction_context.return_value = {
            "forecast_high_f": 35.0,
            "forecast_low_f": 22.0,
            "hrrr": hrrr_data,
        }
        strategy = HRRROverrideStrategy(
            config=HRRROverrideConfig(bankroll_cents=100_000),
            registry=registry,
        )
        md = _make_market_data()
        signals = await strategy.on_market_data("KXLOW-26JAN15-CHI-T020", md)
        assert len(signals) >= 1

    @pytest.mark.anyio
    async def test_no_registry_returns_empty(self) -> None:
        strategy = HRRROverrideStrategy()
        md = _make_market_data()
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert signals == []
