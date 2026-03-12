"""Tests for PrecipTimingScanner — hourly precipitation distribution."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.precip_timing import (
    PrecipTimingConfig,
    PrecipTimingScanner,
    concentration_ratio,
)


def _make_registry(prob: float = 0.60) -> MagicMock:
    registry = MagicMock()
    metadata = MagicMock()
    metadata.domain = "weather"
    metadata.contract_type = "precipitation"
    metadata.extra = {
        "city": "CHI",
        "target_date": "2026-01-15",
        "threshold": 0.5,
        "year": 2026,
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
    plugin.get_prediction_context.return_value = {"forecast_high_f": 35.0}
    registry.get_plugin.return_value = plugin
    return registry


def _make_market_data(yes_bid: int = 50, yes_ask: int = 54) -> MagicMock:
    md = MagicMock()
    md.yes_bid_cents = yes_bid
    md.yes_ask_cents = yes_ask
    md.last_price_cents = (yes_bid + yes_ask) // 2
    return md


class TestConcentrationRatio:
    def test_all_concentrated(self) -> None:
        """All precip in 1 hour -> ratio near 1.0."""
        hourly = [0.0] * 10 + [1.0] + [0.0] * 13
        assert concentration_ratio(hourly) == pytest.approx(1.0)

    def test_evenly_distributed(self) -> None:
        """Even distribution -> low concentration."""
        hourly = [0.1] * 24
        ratio = concentration_ratio(hourly)
        assert ratio < 0.15  # 3/24 = 0.125

    def test_three_hour_burst(self) -> None:
        """3-hour burst covers most of the rain."""
        hourly = [0.0] * 8 + [0.5, 0.5, 0.5] + [0.0] * 13
        ratio = concentration_ratio(hourly)
        assert ratio == pytest.approx(1.0)

    def test_zero_total(self) -> None:
        hourly = [0.0] * 24
        assert concentration_ratio(hourly) == 0.0

    def test_empty_list(self) -> None:
        assert concentration_ratio([]) == 0.0

    def test_two_bursts(self) -> None:
        """Two separate bursts."""
        hourly = [0.0] * 4 + [0.3, 0.3, 0.3] + [0.0] * 10 + [0.2, 0.2, 0.2] + [0.0]
        ratio = concentration_ratio(hourly)
        # max 3h = 0.9, total = 1.5, ratio = 0.6
        assert 0.5 < ratio < 0.7


class TestPrecipTimingConfig:
    def test_defaults(self) -> None:
        cfg = PrecipTimingConfig()
        assert cfg.concentration_threshold == 0.8
        assert cfg.steady_threshold == 0.3
        assert cfg.fade_min_market_cents == 55
        assert cfg.buy_max_market_cents == 45


class TestPrecipTimingScanner:
    def _thunderstorm_hourly(self) -> list[float]:
        """Concentrated: all rain in 2 hours."""
        return [0.0] * 10 + [0.8, 0.7] + [0.0] * 12

    def _steady_hourly(self) -> list[float]:
        """Steady: light rain all day."""
        return [0.05] * 24  # total=1.2in, concentration=0.125

    @pytest.mark.anyio
    async def test_concentrated_fades_expensive(self) -> None:
        """Thunderstorm pattern + expensive contract -> fade (sell)."""
        registry = _make_registry(prob=0.60)
        strategy = PrecipTimingScanner(
            config=PrecipTimingConfig(bankroll_cents=100_000),
            registry=registry,
        )
        strategy.set_hourly_precip("CHI", "2026-01-15", self._thunderstorm_hourly())
        md = _make_market_data(yes_bid=60, yes_ask=64)  # expensive
        signals = await strategy.on_market_data("KXPRECIP-26JAN15-CHI-P050", md)
        assert len(signals) == 1
        assert signals[0].side.value == "no"
        assert signals[0].metadata["pattern"] == "thunderstorm"

    @pytest.mark.anyio
    async def test_steady_buys_cheap(self) -> None:
        """Steady rain + cheap contract -> buy."""
        registry = _make_registry(prob=0.40)
        strategy = PrecipTimingScanner(
            config=PrecipTimingConfig(bankroll_cents=100_000),
            registry=registry,
        )
        strategy.set_hourly_precip("CHI", "2026-01-15", self._steady_hourly())
        md = _make_market_data(yes_bid=30, yes_ask=34)  # cheap
        signals = await strategy.on_market_data("KXPRECIP-26JAN15-CHI-P050", md)
        assert len(signals) == 1
        assert signals[0].side.value == "yes"
        assert signals[0].metadata["pattern"] == "steady"

    @pytest.mark.anyio
    async def test_trace_precip_ignored(self) -> None:
        """Very little rain -> no signal."""
        registry = _make_registry()
        strategy = PrecipTimingScanner(registry=registry)
        strategy.set_hourly_precip("CHI", "2026-01-15", [0.001] * 24)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXPRECIP-26JAN15-CHI-P050", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_no_hourly_data(self) -> None:
        """No hourly data -> no signal."""
        registry = _make_registry()
        strategy = PrecipTimingScanner(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXPRECIP-26JAN15-CHI-P050", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_non_precip_contract_skipped(self) -> None:
        """Non-precipitation contract -> no signal."""
        registry = _make_registry()
        registry.parse_contract.return_value.contract_type = "daily_high"
        strategy = PrecipTimingScanner(registry=registry)
        strategy.set_hourly_precip("CHI", "2026-01-15", self._steady_hourly())
        md = _make_market_data()
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_concentrated_cheap_no_signal(self) -> None:
        """Thunderstorm pattern but cheap contract -> no fade."""
        registry = _make_registry(prob=0.30)
        strategy = PrecipTimingScanner(
            config=PrecipTimingConfig(fade_min_market_cents=55, bankroll_cents=100_000),
            registry=registry,
        )
        strategy.set_hourly_precip("CHI", "2026-01-15", self._thunderstorm_hourly())
        md = _make_market_data(yes_bid=30, yes_ask=34)  # cheap
        signals = await strategy.on_market_data("KXPRECIP-26JAN15-CHI-P050", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_steady_expensive_no_signal(self) -> None:
        """Steady rain but expensive -> no buy."""
        registry = _make_registry(prob=0.60)
        strategy = PrecipTimingScanner(
            config=PrecipTimingConfig(buy_max_market_cents=45, bankroll_cents=100_000),
            registry=registry,
        )
        strategy.set_hourly_precip("CHI", "2026-01-15", self._steady_hourly())
        md = _make_market_data(yes_bid=55, yes_ask=59)  # expensive
        signals = await strategy.on_market_data("KXPRECIP-26JAN15-CHI-P050", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_no_registry_returns_empty(self) -> None:
        strategy = PrecipTimingScanner()
        md = _make_market_data()
        signals = await strategy.on_market_data("KXPRECIP-26JAN15-CHI-P050", md)
        assert signals == []
