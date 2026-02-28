"""Tests for WeatherStraddleStrategy — NWP disagreement volatility play."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.markets.base import MarketData, OrderBook, OrderBookLevel, Side
from sibyl.trading.weather_straddle import (
    WeatherStraddleConfig,
    WeatherStraddleStrategy,
    _bounded_kelly,
)

pytestmark = pytest.mark.anyio


def _make_registry(
    domain: str = "weather",
    contract_type: str = "daily_high",
    probability: float = 0.65,
    confidence: float = 0.8,
    nwp_disagreement_f: float = 6.0,
    lead_days: int = 2,
) -> MagicMock:
    """Create a mock DomainRegistry for weather straddle testing."""
    registry = MagicMock()
    registry.parse_contract.return_value = ContractMetadata(
        domain=domain,
        contract_type=contract_type,
        raw_id="KXHIGH-26JAN15-CHI-T35",
        extra={"city": "CHI", "target_date": "2026-01-15", "threshold": 35},
    )
    model = MagicMock()
    model.predict_full.return_value = {
        "probability": probability,
        "confidence": confidence,
        "nwp_disagreement_f": nwp_disagreement_f,
        "lead_days": lead_days,
    }
    registry.get_model_for_contract.return_value = model
    registry.get_plugin.return_value = None
    return registry


def _md_and_ob(market_price: int = 50) -> tuple[MarketData, OrderBook]:
    md = MarketData(
        contract_id="KXHIGH-26JAN15-CHI-T35",
        last_price_cents=market_price,
        yes_bid_cents=market_price - 1,
        yes_ask_cents=market_price + 1,
        volume_24h=100,
        open_interest=0,
    )
    ob = OrderBook(
        contract_id="KXHIGH-26JAN15-CHI-T35",
        yes_bids=[OrderBookLevel(price_cents=market_price - 1, quantity=50)],
        yes_asks=[OrderBookLevel(price_cents=market_price + 1, quantity=50)],
    )
    return md, ob


class TestStraddleTrigger:
    """Tests for straddle trigger conditions."""

    async def test_triggers_on_high_disagreement(self) -> None:
        """Straddle triggers when NWP disagreement > threshold."""
        registry = _make_registry(nwp_disagreement_f=6.0)
        config = WeatherStraddleConfig(disagreement_trigger_f=5.0)
        strategy = WeatherStraddleStrategy(config=config, registry=registry)
        md, ob = _md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 1
        assert signals[0].metadata["nwp_disagreement_f"] == 6.0

    async def test_no_trigger_below_threshold(self) -> None:
        """No straddle when NWP disagreement < threshold."""
        registry = _make_registry(nwp_disagreement_f=3.0)
        config = WeatherStraddleConfig(disagreement_trigger_f=5.0)
        strategy = WeatherStraddleStrategy(config=config, registry=registry)
        md, ob = _md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 0

    async def test_no_trigger_missing_disagreement(self) -> None:
        """No straddle when nwp_disagreement_f is missing."""
        registry = _make_registry(nwp_disagreement_f=0.0)
        # Set to None directly
        registry.get_model_for_contract().predict_full.return_value = {
            "probability": 0.65,
            "confidence": 0.8,
            "lead_days": 2,
        }
        config = WeatherStraddleConfig(disagreement_trigger_f=5.0)
        strategy = WeatherStraddleStrategy(config=config, registry=registry)
        md, ob = _md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 0


class TestLeadTimeFilter:
    """Tests for lead time filtering (1-3 days only)."""

    async def test_within_lead_range(self) -> None:
        """Contract at 2 days lead → allowed."""
        registry = _make_registry(lead_days=2)
        config = WeatherStraddleConfig(min_lead_days=1, max_lead_days=3)
        strategy = WeatherStraddleStrategy(config=config, registry=registry)
        md, ob = _md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 1

    async def test_too_far_out(self) -> None:
        """Contract at 5 days lead → filtered out."""
        registry = _make_registry(lead_days=5)
        config = WeatherStraddleConfig(min_lead_days=1, max_lead_days=3)
        strategy = WeatherStraddleStrategy(config=config, registry=registry)
        md, ob = _md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 0

    async def test_same_day_filtered(self) -> None:
        """Contract at 0 days lead → filtered out."""
        registry = _make_registry(lead_days=0)
        config = WeatherStraddleConfig(min_lead_days=1, max_lead_days=3)
        strategy = WeatherStraddleStrategy(config=config, registry=registry)
        md, ob = _md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 0


class TestPositionSizing:
    """Tests for Kelly position sizing."""

    async def test_quantity_respects_max_per_leg(self) -> None:
        """Quantity is capped at max_contracts_per_leg."""
        registry = _make_registry(probability=0.80)  # Large edge → big Kelly
        config = WeatherStraddleConfig(
            bankroll_cents=1_000_000,  # Large bankroll
            max_contracts_per_leg=10,
        )
        strategy = WeatherStraddleStrategy(config=config, registry=registry)
        md, ob = _md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 1
        assert signals[0].quantity <= 10

    async def test_zero_edge_no_signal(self) -> None:
        """When model prob equals market price, no signal."""
        registry = _make_registry(probability=0.50)  # 50% = market
        config = WeatherStraddleConfig(min_leg_edge_cents=3)
        strategy = WeatherStraddleStrategy(config=config, registry=registry)
        md, ob = _md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 0


class TestSignalMetadata:
    """Tests for signal metadata."""

    async def test_metadata_contains_straddle_key(self) -> None:
        """Signal metadata should contain straddle_key (city-date)."""
        registry = _make_registry()
        config = WeatherStraddleConfig()
        strategy = WeatherStraddleStrategy(config=config, registry=registry)
        md, ob = _md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 1
        assert signals[0].metadata["straddle_key"] == "CHI-2026-01-15"

    async def test_strategy_name(self) -> None:
        """Signal strategy should be 'weather_straddle'."""
        registry = _make_registry()
        strategy = WeatherStraddleStrategy(registry=registry)
        md, ob = _md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 1
        assert signals[0].strategy == "weather_straddle"


class TestStaddleLimits:
    """Tests for max open straddles limit."""

    async def test_max_straddles_respected(self) -> None:
        """No new straddle when max_open_straddles reached."""
        registry = _make_registry()
        config = WeatherStraddleConfig(max_open_straddles=1)
        strategy = WeatherStraddleStrategy(config=config, registry=registry)

        # First straddle succeeds
        md, ob = _md_and_ob(market_price=50)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 1

        # Second straddle on different city → blocked
        registry.parse_contract.return_value = ContractMetadata(
            domain="weather",
            contract_type="daily_high",
            raw_id="KXHIGH-26JAN15-NYC-T35",
            extra={"city": "NYC", "target_date": "2026-01-16", "threshold": 35},
        )
        md2 = MarketData(
            contract_id="KXHIGH-26JAN15-NYC-T35",
            last_price_cents=50,
            yes_bid_cents=49,
            yes_ask_cents=51,
            volume_24h=100,
            open_interest=0,
        )
        ob2 = OrderBook(
            contract_id="KXHIGH-26JAN15-NYC-T35",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=50)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=50)],
        )
        signals2 = await strategy.on_market_data("KXHIGH-26JAN15-NYC-T35", md2, ob2)
        assert len(signals2) == 0


class TestNonWeatherPassthrough:
    """Non-weather contracts should be skipped."""

    async def test_crypto_contract_skipped(self) -> None:
        registry = _make_registry(domain="crypto", contract_type="binary")
        strategy = WeatherStraddleStrategy(registry=registry)
        md, ob = _md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXBTC-260220-T95000", md, ob)
        assert len(signals) == 0

    async def test_precipitation_skipped(self) -> None:
        """Precip contracts aren't part of temperature straddle."""
        registry = _make_registry(contract_type="precipitation")
        strategy = WeatherStraddleStrategy(registry=registry)
        md, ob = _md_and_ob(market_price=50)

        signals = await strategy.on_market_data("KXRAIN-26JAN15-CHI-T1", md, ob)
        assert len(signals) == 0


class TestNoRegistry:
    """Strategy without registry produces no signals."""

    async def test_no_registry_empty(self) -> None:
        strategy = WeatherStraddleStrategy()
        md, ob = _md_and_ob(market_price=50)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T35", md, ob)
        assert len(signals) == 0


class TestBoundedKelly:
    """Unit tests for _bounded_kelly helper."""

    def test_positive_edge(self) -> None:
        """p=0.7, c=0.5 → Kelly = (0.7-0.5)/(1-0.5) = 0.4."""
        assert _bounded_kelly(0.7, 0.5) == pytest.approx(0.4)

    def test_no_edge(self) -> None:
        """p=0.5, c=0.5 → Kelly = 0."""
        assert _bounded_kelly(0.5, 0.5) == 0.0

    def test_negative_edge(self) -> None:
        """p=0.3, c=0.5 → Kelly = 0 (no bet)."""
        assert _bounded_kelly(0.3, 0.5) == 0.0

    def test_extreme_values(self) -> None:
        """Edge cases at boundaries."""
        assert _bounded_kelly(0.0, 0.5) == 0.0
        assert _bounded_kelly(1.0, 0.5) == 0.0
        assert _bounded_kelly(0.5, 0.0) == 0.0
        assert _bounded_kelly(0.5, 1.0) == 0.0
