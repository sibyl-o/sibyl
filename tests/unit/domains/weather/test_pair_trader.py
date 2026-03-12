"""Tests for CrossCityPairTrader — spatial lag edge."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.pair_trader import CrossCityPairConfig, CrossCityPairTrader


def _make_registry(prob: float = 0.65) -> MagicMock:
    registry = MagicMock()
    metadata = MagicMock()
    metadata.domain = "weather"
    metadata.contract_type = "daily_high"
    metadata.extra = {
        "city": "DTW",
        "target_date": "2026-01-15",
        "threshold": 30,
        "year": 2026,
        "game_key": "2026-01-15-DTW-daily_high-30",
    }
    registry.parse_contract.return_value = metadata
    model = MagicMock()
    model.predict_full.return_value = {
        "probability": prob,
        "confidence": 0.7,
        "lead_days": 2,
    }
    registry.get_model_for_contract.return_value = model
    plugin = MagicMock()
    plugin.get_prediction_context.return_value = {"forecast_high_f": 30.0}
    registry.get_plugin.return_value = plugin
    return registry


def _make_market_data(yes_bid: int = 50, yes_ask: int = 54) -> MagicMock:
    md = MagicMock()
    md.yes_bid_cents = yes_bid
    md.yes_ask_cents = yes_ask
    md.last_price_cents = (yes_bid + yes_ask) // 2
    return md


class TestCrossCityPairConfig:
    def test_defaults(self) -> None:
        cfg = CrossCityPairConfig()
        assert cfg.min_lag_f == 3.0
        assert cfg.max_open_pairs == 3
        assert cfg.cooldown_seconds == 900


class TestCrossCityPairTrader:
    @pytest.fixture()
    def trader(self) -> CrossCityPairTrader:
        return CrossCityPairTrader(
            config=CrossCityPairConfig(bankroll_cents=100_000),
            registry=_make_registry(),
        )

    @pytest.mark.anyio
    async def test_lag_detected_produces_signal(self, trader: CrossCityPairTrader) -> None:
        """CHI drops 7F, DTW hasn't moved -> signal on DTW."""
        trader.update_shifts({"CHI": -7.0, "DTW": 0.0}, target_date="2026-01-15")
        md = _make_market_data()
        signals = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        assert len(signals) >= 1
        assert signals[0].metadata.get("source_city") == "CHI"
        assert signals[0].metadata.get("lag_f") > 0

    @pytest.mark.anyio
    async def test_no_lag_no_signal(self, trader: CrossCityPairTrader) -> None:
        """All cities shift equally -> no lag."""
        trader.update_shifts({"CHI": -5.0, "DTW": -5.0}, target_date="2026-01-15")
        md = _make_market_data()
        signals = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_cooldown_enforced(self, trader: CrossCityPairTrader) -> None:
        """Second signal within cooldown is blocked."""
        trader.update_shifts({"CHI": -7.0, "DTW": 0.0}, target_date="2026-01-15")
        md = _make_market_data()
        sig1 = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        sig2 = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        assert len(sig1) >= 1
        assert sig2 == []

    @pytest.mark.anyio
    async def test_max_pairs_limit(self, trader: CrossCityPairTrader) -> None:
        """Cannot exceed max_open_pairs."""
        trader._config.max_open_pairs = 1
        trader.update_shifts(
            {"CHI": -8.0, "DTW": 0.0, "MSP": 0.0, "STL": 0.0},
            target_date="2026-01-15",
        )
        md = _make_market_data()
        sig1 = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        # Reset cooldown for different contract
        trader._last_signal_time.clear()
        # Change target city for next contract
        trader._registry.parse_contract.return_value.extra["city"] = "MSP"
        sig2 = await trader.on_market_data("KXHIGH-26JAN15-MSP-T025", md)
        assert len(sig1) >= 1
        assert sig2 == []  # max_open_pairs=1 exceeded

    @pytest.mark.anyio
    async def test_positive_shift(self, trader: CrossCityPairTrader) -> None:
        """Warming shift also detected."""
        trader.update_shifts({"CHI": 7.0, "DTW": 0.0}, target_date="2026-01-15")
        md = _make_market_data()
        signals = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        assert len(signals) >= 1

    @pytest.mark.anyio
    async def test_no_shifts_no_signal(self, trader: CrossCityPairTrader) -> None:
        """Without calling update_shifts, no signals."""
        md = _make_market_data()
        signals = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_non_weather_skipped(self, trader: CrossCityPairTrader) -> None:
        trader._registry.parse_contract.return_value.domain = "nfl"
        md = _make_market_data()
        signals = await trader.on_market_data("KXNFL-26-WIN-KC", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_small_shift_ignored(self, trader: CrossCityPairTrader) -> None:
        """Source shift below min_shift is not analyzed."""
        trader._config.min_shift_f = 5.0
        trader.update_shifts({"CHI": -3.0, "DTW": 0.0}, target_date="2026-01-15")
        md = _make_market_data()
        signals = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_no_registry_returns_empty(self) -> None:
        trader = CrossCityPairTrader()
        md = _make_market_data()
        signals = await trader.on_market_data("KXHIGH-26JAN15-DTW-T030", md)
        assert signals == []
