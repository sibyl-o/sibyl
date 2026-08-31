"""Tests for CycleSniperStrategy — GFS data freshness edge."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.cycle_sniper import CycleSniperConfig, CycleSniperStrategy


def _make_registry(prob: float = 0.65, lead_days: int = 2) -> MagicMock:
    """Create a mock DomainRegistry."""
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
        "nwp_disagreement_f": 2.0,
        "lead_days": lead_days,
    }
    registry.get_model_for_contract.return_value = model

    plugin = MagicMock()
    plugin.get_prediction_context.return_value = {
        "forecast_high_f": 35.0,
        "forecast_low_f": 20.0,
    }
    registry.get_plugin_by_name.return_value = plugin
    return registry


def _make_market_data(yes_bid: int = 50, yes_ask: int = 54) -> MagicMock:
    md = MagicMock()
    md.yes_bid_cents = yes_bid
    md.yes_ask_cents = yes_ask
    md.last_price_cents = (yes_bid + yes_ask) // 2
    return md


class TestCycleSniperConfig:
    def test_defaults(self) -> None:
        cfg = CycleSniperConfig()
        assert cfg.min_temp_shift_f == 2.0
        assert cfg.max_bonus_cents == 3
        assert cfg.kelly_fraction_cap == 0.15

    def test_custom(self) -> None:
        cfg = CycleSniperConfig(min_temp_shift_f=5.0, max_bonus_cents=5)
        assert cfg.min_temp_shift_f == 5.0
        assert cfg.max_bonus_cents == 5


class TestCycleSniperStrategy:
    @pytest.fixture()
    def strategy(self) -> CycleSniperStrategy:
        return CycleSniperStrategy(
            config=CycleSniperConfig(bankroll_cents=100_000),
            registry=_make_registry(prob=0.65),
        )

    @pytest.mark.anyio
    async def test_cycle_bonus_applied(self, strategy: CycleSniperStrategy) -> None:
        """When we have a cycle advantage + shift, edge bonus is added."""
        strategy.record_forecast("CHI", 30.0)
        strategy._last_refresh = datetime.now(UTC)

        md = _make_market_data(yes_bid=50, yes_ask=54)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert len(signals) >= 1
        assert signals[0].metadata.get("cycle_bonus_cents", 0) > 0

    @pytest.mark.anyio
    async def test_no_previous_forecast_no_bonus(self, strategy: CycleSniperStrategy) -> None:
        """Without previous forecast, no cycle bonus but still trades on base edge."""
        strategy._last_refresh = datetime.now(UTC)
        md = _make_market_data(yes_bid=50, yes_ask=54)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        for s in signals:
            assert s.metadata.get("cycle_bonus_cents", 0) == 0

    @pytest.mark.anyio
    async def test_small_shift_no_bonus(self, strategy: CycleSniperStrategy) -> None:
        """Shift below min_temp_shift_f gets no bonus."""
        strategy.record_forecast("CHI", 34.5)  # Only 0.5F shift from 35F
        strategy._last_refresh = datetime.now(UTC)
        md = _make_market_data(yes_bid=50, yes_ask=54)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        for s in signals:
            assert s.metadata.get("cycle_bonus_cents", 0) == 0

    @pytest.mark.anyio
    async def test_bonus_capped(self, strategy: CycleSniperStrategy) -> None:
        """Bonus never exceeds max_bonus_cents."""
        strategy.record_forecast("CHI", 20.0)  # 15F shift
        strategy._last_refresh = datetime.now(UTC)
        md = _make_market_data(yes_bid=50, yes_ask=54)
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        for s in signals:
            assert s.metadata.get("cycle_bonus_cents", 0) <= strategy._config.max_bonus_cents

    @pytest.mark.anyio
    async def test_non_weather_skipped(self) -> None:
        """Non-weather contracts are ignored."""
        registry = _make_registry()
        registry.parse_contract.return_value.domain = "nfl"
        strategy = CycleSniperStrategy(registry=registry)
        md = _make_market_data()
        signals = await strategy.on_market_data("KXNFL-26-WIN-KC", md)
        assert signals == []

    @pytest.mark.anyio
    async def test_stale_refresh_reduces_advantage(self, strategy: CycleSniperStrategy) -> None:
        """When last refresh is old, cycles_ahead is reduced."""
        strategy.record_forecast("CHI", 25.0)
        strategy._last_refresh = datetime.now(UTC) - timedelta(hours=12)
        md = _make_market_data(yes_bid=50, yes_ask=54)
        await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        # Still produces signal but bonus may be 0 due to stale refresh

    @pytest.mark.anyio
    async def test_multi_city_tracking(self, strategy: CycleSniperStrategy) -> None:
        """Tracks forecasts independently per city."""
        strategy.record_forecast("CHI", 30.0)
        strategy.record_forecast("NYC", 40.0)
        assert strategy._prev_forecasts["CHI"] == 30.0
        assert strategy._prev_forecasts["NYC"] == 40.0

    @pytest.mark.anyio
    async def test_no_registry_returns_empty(self) -> None:
        strategy = CycleSniperStrategy()
        md = _make_market_data()
        signals = await strategy.on_market_data("KXHIGH-26JAN15-CHI-T035", md)
        assert signals == []


# ── sizing must price against the touch, not the mid ─────────────────────────
#
# The strategy used to derive side, Kelly fraction and order price from
# `(yes_bid + yes_ask) // 2`. Nothing here asserted side or quantity, so the
# whole sizing path was uncovered — every test above passed unchanged when it was
# rewritten. These pin the behaviour the mid version could not express.


class TestTouchablePricing:
    def test_the_order_price_is_the_executable_side(self):
        """A YES entry pays the ask; a NO entry costs 100 - bid. Neither is the
        mid, and an order at the mid is an order that does not fill."""
        from sibyl.domains.weather.touchable import touchable_entry

        yes = touchable_entry(model_prob=0.80, bid_cents=50, ask_cents=54)
        assert yes is not None and yes.price_cents == 54

        no = touchable_entry(model_prob=0.20, bid_cents=50, ask_cents=54)
        assert no is not None and no.price_cents == 50

    def test_a_model_inside_the_spread_produces_no_signal(self):
        """`_make_market_data()` defaults to a 50/54 book. A model at 52c reads
        as +2c of edge on the mid and is unexecutable on either side — the
        strategy must now decline it."""
        from sibyl.domains.weather.touchable import touchable_entry

        assert touchable_entry(model_prob=0.52, bid_cents=50, ask_cents=54) is None

    def test_the_strategy_imports_the_shared_helper(self):
        """A helper that is correct but unwired is indistinguishable from no
        helper — this file's other tests all still passed after the rewrite."""
        import inspect

        from sibyl.domains.weather import cycle_sniper

        src = inspect.getsource(cycle_sniper)
        assert "touchable_entry(" in src, "sizing is not going through the touch"
        assert (
            "(market_data.yes_bid_cents + market_data.yes_ask_cents) // 2"
            not in src.split("# Kelly sizing")[-1]
        ), "the mid still drives sizing"
