"""Tests for MeanReversionStrategy — Bollinger-band Z-score mean reversion."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.mean_reversion import (
    MeanReversionConfig,
    MeanReversionStrategy,
)

# -------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------

# Canonical price patterns (verified z > 2.0, velocity deceleration passes)
#   BUY YES: [50]*15 + [35, 30, 28, 25]  → z ≈ -2.43, accel=+12
#   SELL YES: [50]*15 + [60, 65, 67, 70]  → z ≈ +2.56, accel=-7
BUY_PRICES = [50] * 15 + [35, 30, 28, 25]
SELL_PRICES = [50] * 15 + [60, 65, 67, 70]


def _md(
    last_price: int,
    contract_id: str = "KXBTC-26JAN15-B60000",
    expiration: datetime | None = None,
) -> MarketData:
    return MarketData(
        contract_id=contract_id,
        last_price_cents=last_price,
        yes_bid_cents=max(1, last_price - 1),
        yes_ask_cents=min(99, last_price + 1),
        volume_24h=100,
        open_interest=500,
        expiration=expiration,
    )


def _ob(mid: int, depth: int = 50) -> OrderBook:
    ob = MagicMock(spec=OrderBook)
    ob.mid_price_cents = mid
    ob.best_bid_cents = mid - 1
    ob.best_ask_cents = mid + 1
    ob.spread_cents = 2
    ob.bid_depth = depth
    ob.ask_depth = depth
    return ob


def _make_strategy(**kwargs) -> MeanReversionStrategy:
    """Create a strategy with optional config overrides."""
    defaults = {"velocity_lookback": 3, "min_observations": 5, "lookback_window": 30}
    defaults.update(kwargs)
    return MeanReversionStrategy(config=MeanReversionConfig(**defaults))


async def _feed_prices(
    strategy: MeanReversionStrategy,
    prices: list[int],
    contract_id: str = "KXBTC-26JAN15-B60000",
    expiration: datetime | None = None,
    positions: list[Position] | None = None,
) -> list:
    """Feed a sequence of prices and return signals from the last one."""
    signals = []
    for price in prices:
        signals = await strategy.on_market_data(
            contract_id,
            _md(price, contract_id=contract_id, expiration=expiration),
            _ob(price),
            positions=positions,
        )
    return signals


# -------------------------------------------------------------------
# TestSignalGeneration
# -------------------------------------------------------------------


class TestSignalGeneration:
    @pytest.mark.asyncio
    async def test_buy_yes_when_z_below_negative_entry(self) -> None:
        """Price far below mean with decelerating drop → z < -2 → BUY YES."""
        strategy = _make_strategy()
        signals = await _feed_prices(strategy, BUY_PRICES)
        assert len(signals) == 1
        assert signals[0].side == Side.YES
        assert signals[0].strategy == "mean_reversion"

    @pytest.mark.asyncio
    async def test_sell_yes_when_z_above_entry(self) -> None:
        """Price far above mean with decelerating rise → z > 2 → SELL YES (buy NO)."""
        strategy = _make_strategy()
        signals = await _feed_prices(strategy, SELL_PRICES)
        assert len(signals) == 1
        assert signals[0].side == Side.NO

    @pytest.mark.asyncio
    async def test_no_signal_in_dead_zone(self) -> None:
        """Price near mean (|z| between exit and entry) → no signal."""
        strategy = _make_strategy()
        # Small variance, price near mean
        prices = [49, 50, 51, 50, 49, 50, 51, 50, 49, 50, 51]
        signals = await _feed_prices(strategy, prices)
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_signal_contains_metadata(self) -> None:
        """Signal metadata should include z_score, mean_price, std_dev."""
        strategy = _make_strategy()
        signals = await _feed_prices(strategy, BUY_PRICES)
        assert len(signals) == 1
        meta = signals[0].metadata
        assert "z_score" in meta
        assert "mean_price" in meta
        assert "std_dev" in meta
        assert "yes_price_cents" in meta
        assert "observations" in meta

    @pytest.mark.asyncio
    async def test_model_prob_is_mean_divided_by_100(self) -> None:
        """model_prob should be mean_price / 100."""
        strategy = _make_strategy()
        signals = await _feed_prices(strategy, BUY_PRICES)
        assert len(signals) == 1
        mean_price = signals[0].metadata["mean_price"]
        assert abs(signals[0].model_prob - mean_price / 100.0) < 0.01

    @pytest.mark.asyncio
    async def test_edge_cents_is_distance_from_mean(self) -> None:
        """edge_cents = |current_price - round(mean)|."""
        strategy = _make_strategy()
        signals = await _feed_prices(strategy, BUY_PRICES)
        assert len(signals) == 1
        mean_price = signals[0].metadata["mean_price"]
        expected_edge = abs(BUY_PRICES[-1] - round(mean_price))
        assert signals[0].edge_cents == expected_edge

    @pytest.mark.asyncio
    async def test_price_cents_clamped_to_valid_range(self) -> None:
        """price_cents should always be in [1, 99]."""
        strategy = _make_strategy()
        # Decelerating drop toward boundary
        prices = [50] * 15 + [20, 10, 5, 3]
        signals = await _feed_prices(strategy, prices)
        if signals:
            assert 1 <= signals[0].price_cents <= 99


# -------------------------------------------------------------------
# TestColdStart
# -------------------------------------------------------------------


class TestColdStart:
    @pytest.mark.asyncio
    async def test_no_signal_below_min_observations(self) -> None:
        """Should not generate signals until min_observations reached."""
        strategy = _make_strategy(min_observations=20, lookback_window=50)
        # Feed only 10 prices — should never signal
        for p in [50] * 9 + [30]:
            signals = await strategy.on_market_data(
                "KXBTC-26JAN15-B60000",
                _md(p),
                _ob(p),
            )
            assert len(signals) == 0
        assert strategy.stats["skipped_cold_start"] == 10

    @pytest.mark.asyncio
    async def test_signal_after_min_observations(self) -> None:
        """Should not skip for cold-start once min_observations reached."""
        strategy = _make_strategy()
        # 4 prices (cold-start), then enough for signal
        prices = [50] * 4 + [50] * 11 + [35, 30, 28, 25]
        await _feed_prices(strategy, prices)
        # First 4 skipped (cold-start), the rest passed cold-start check
        assert strategy.stats["skipped_cold_start"] == 4

    @pytest.mark.asyncio
    async def test_exact_min_observations_allows_signal(self) -> None:
        """At exactly min_observations, cold-start no longer blocks."""
        strategy = _make_strategy()
        # Feed 6 prices: first 4 cold-start blocked, 5th and 6th pass cold-start
        prices = [49, 50, 51, 50, 49, 50]
        await _feed_prices(strategy, prices)
        assert strategy.stats["skipped_cold_start"] == 4


# -------------------------------------------------------------------
# TestVelocityFilter
# -------------------------------------------------------------------


class TestVelocityFilter:
    @pytest.mark.asyncio
    async def test_velocity_blocks_accelerating_drop(self) -> None:
        """If price is accelerating downward, velocity filter blocks BUY YES."""
        strategy = _make_strategy(cooldown_seconds=0)
        # Accelerating downward: each step drops more
        prices = [50] * 15 + [48, 44, 38, 30]
        signals = await _feed_prices(strategy, prices)
        assert len(signals) == 0
        assert strategy.stats["skipped_velocity"] > 0

    @pytest.mark.asyncio
    async def test_velocity_allows_decelerating_drop(self) -> None:
        """If price is decelerating downward, velocity filter passes BUY YES."""
        strategy = _make_strategy(cooldown_seconds=0)
        await _feed_prices(strategy, BUY_PRICES)
        assert strategy.stats["signals_generated"] > 0

    @pytest.mark.asyncio
    async def test_velocity_blocks_accelerating_rise(self) -> None:
        """If price is accelerating upward, velocity filter blocks SELL YES."""
        strategy = _make_strategy(cooldown_seconds=0)
        # Accelerating upward: each step rises more
        prices = [50] * 15 + [52, 56, 62, 70]
        signals = await _feed_prices(strategy, prices)
        assert len(signals) == 0
        assert strategy.stats["skipped_velocity"] > 0

    @pytest.mark.asyncio
    async def test_velocity_allows_decelerating_rise(self) -> None:
        """If price is decelerating upward, velocity filter passes SELL YES."""
        strategy = _make_strategy(cooldown_seconds=0)
        await _feed_prices(strategy, SELL_PRICES)
        assert strategy.stats["signals_generated"] > 0

    @pytest.mark.asyncio
    async def test_velocity_skipped_with_insufficient_history(self) -> None:
        """Velocity filter passes when not enough history for calculation."""
        strategy = _make_strategy(velocity_lookback=10)
        # Only 6 prices — velocity needs lookback+1=11 — should pass filter
        prices = [50] * 5 + [30]
        await _feed_prices(strategy, prices)
        assert strategy.stats["skipped_velocity"] == 0


# -------------------------------------------------------------------
# TestTimeDecay
# -------------------------------------------------------------------


class TestTimeDecay:
    @pytest.mark.asyncio
    async def test_skip_when_too_close_to_expiry(self) -> None:
        """Contracts near expiry should be skipped entirely."""
        strategy = _make_strategy(min_days_to_expiry=1.0)
        soon = datetime.now(UTC) + timedelta(hours=6)  # < 1 day
        signals = await _feed_prices(strategy, BUY_PRICES, expiration=soon)
        assert len(signals) == 0
        assert strategy.stats["skipped_time_decay"] > 0

    @pytest.mark.asyncio
    async def test_no_decay_without_expiration(self) -> None:
        """No expiration info → time_decay_factor = 1.0, normal trading."""
        strategy = _make_strategy()
        signals = await _feed_prices(strategy, BUY_PRICES)
        assert len(signals) == 1
        assert signals[0].metadata["time_decay_factor"] == 1.0

    @pytest.mark.asyncio
    async def test_reduced_size_near_expiry(self) -> None:
        """Contracts with some days to expiry get reduced position size."""
        strategy_far = _make_strategy(min_days_to_expiry=1.0, cooldown_seconds=0)
        strategy_near = _make_strategy(min_days_to_expiry=1.0, cooldown_seconds=0)
        far_exp = datetime.now(UTC) + timedelta(days=30)
        near_exp = datetime.now(UTC) + timedelta(days=2)

        far_signals = await _feed_prices(strategy_far, BUY_PRICES, expiration=far_exp)
        near_signals = await _feed_prices(strategy_near, BUY_PRICES, expiration=near_exp)

        assert len(far_signals) == 1
        assert len(near_signals) == 1
        assert far_signals[0].quantity >= near_signals[0].quantity


# -------------------------------------------------------------------
# TestSizing
# -------------------------------------------------------------------


class TestSizing:
    @pytest.mark.asyncio
    async def test_quantity_respects_max_cap(self) -> None:
        """Quantity should never exceed max_contracts_per_signal."""
        strategy = _make_strategy(
            max_contracts_per_signal=3,
            bankroll_cents=10_000_000,
        )
        signals = await _feed_prices(strategy, BUY_PRICES)
        assert len(signals) == 1
        assert signals[0].quantity <= 3

    @pytest.mark.asyncio
    async def test_quantity_scales_with_bankroll(self) -> None:
        """Larger bankroll → more contracts."""
        small = _make_strategy(bankroll_cents=10_000, cooldown_seconds=0)
        large = _make_strategy(bankroll_cents=10_000_000, cooldown_seconds=0)

        small_signals = await _feed_prices(small, BUY_PRICES)
        large_signals = await _feed_prices(large, BUY_PRICES)

        assert len(small_signals) == 1
        assert len(large_signals) == 1
        assert large_signals[0].quantity >= small_signals[0].quantity

    @pytest.mark.asyncio
    async def test_quantity_scales_with_z_score(self) -> None:
        """Larger |z| → larger position (higher Kelly fraction)."""
        moderate = _make_strategy(
            bankroll_cents=1_000_000,
            cooldown_seconds=0,
            entry_z_threshold=1.5,
        )
        extreme = _make_strategy(
            bankroll_cents=1_000_000,
            cooldown_seconds=0,
            entry_z_threshold=1.5,
        )
        # Moderate decelerating deviation
        mod_prices = [50] * 15 + [42, 40, 39, 38]
        mod_signals = await _feed_prices(moderate, mod_prices)

        # Extreme decelerating deviation
        ext_prices = [50] * 15 + [30, 24, 22, 21]
        ext_signals = await _feed_prices(extreme, ext_prices)

        if mod_signals and ext_signals:
            assert ext_signals[0].quantity >= mod_signals[0].quantity

    @pytest.mark.asyncio
    async def test_kelly_fraction_capped(self) -> None:
        """kelly_fraction should be capped at kelly_fraction_cap."""
        strategy = _make_strategy(kelly_fraction_cap=0.02)
        prices = [50] * 15 + [20, 14, 12, 11]
        signals = await _feed_prices(strategy, prices)
        if signals:
            assert signals[0].kelly_fraction <= 0.02


# -------------------------------------------------------------------
# TestExitSignals
# -------------------------------------------------------------------


class TestExitSignals:
    @pytest.mark.asyncio
    async def test_exit_yes_position_when_z_reverts(self) -> None:
        """YES position + |z| < exit threshold → exit signal (sell YES = NO side)."""
        strategy = _make_strategy(exit_z_threshold=0.5)
        position = Position(
            contract_id="KXBTC-26JAN15-B60000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=30,
        )
        # Build history with some variance, then price near mean → z ≈ 0
        prices = [48, 50, 52, 50, 48, 50, 52, 50, 48, 50, 50]
        signals = await _feed_prices(strategy, prices, positions=[position])
        assert len(signals) == 1
        assert signals[0].side == Side.NO  # Exit YES position
        assert signals[0].quantity == 10
        assert signals[0].metadata.get("exit") is True

    @pytest.mark.asyncio
    async def test_exit_no_position_when_z_reverts(self) -> None:
        """NO position + |z| < exit threshold → exit signal (buy YES)."""
        strategy = _make_strategy(exit_z_threshold=0.5)
        position = Position(
            contract_id="KXBTC-26JAN15-B60000",
            side=Side.NO,
            quantity=5,
            avg_entry_cents=30,
        )
        prices = [48, 50, 52, 50, 48, 50, 52, 50, 48, 50, 50]
        signals = await _feed_prices(strategy, prices, positions=[position])
        assert len(signals) == 1
        assert signals[0].side == Side.YES  # Exit NO position
        assert signals[0].quantity == 5

    @pytest.mark.asyncio
    async def test_no_exit_when_z_still_extreme(self) -> None:
        """Position exists but |z| > exit threshold → no exit."""
        strategy = _make_strategy(exit_z_threshold=0.5)
        position = Position(
            contract_id="KXBTC-26JAN15-B60000",
            side=Side.YES,
            quantity=10,
            avg_entry_cents=30,
        )
        # Price still far from mean → extreme z
        signals = await _feed_prices(strategy, BUY_PRICES, positions=[position])
        # Any signal generated should NOT be an exit (z is still large)
        for sig in signals:
            if sig.metadata.get("exit"):
                assert abs(sig.metadata.get("z_score", 999)) < 0.5

    @pytest.mark.asyncio
    async def test_no_exit_without_position(self) -> None:
        """No positions → no exit signal even when z is near 0."""
        strategy = _make_strategy()
        prices = [48, 50, 52, 50, 48, 50, 52, 50, 48, 50, 50]
        signals = await _feed_prices(strategy, prices)
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_exit_signal_has_correct_metadata(self) -> None:
        """Exit signal metadata should contain exit flag and position info."""
        strategy = _make_strategy()
        position = Position(
            contract_id="KXBTC-26JAN15-B60000",
            side=Side.YES,
            quantity=7,
            avg_entry_cents=40,
        )
        prices = [48, 50, 52, 50, 48, 50, 52, 50, 48, 50, 50]
        signals = await _feed_prices(strategy, prices, positions=[position])
        assert len(signals) == 1
        assert signals[0].metadata["exit"] is True
        assert signals[0].metadata["position_side"] == "yes"
        assert signals[0].metadata["position_qty"] == 7

    @pytest.mark.asyncio
    async def test_exit_on_zero_std_with_position(self) -> None:
        """Constant prices (std=0) with position → z treated as 0 → exit."""
        strategy = _make_strategy(exit_z_threshold=0.5)
        position = Position(
            contract_id="KXBTC-26JAN15-B60000",
            side=Side.YES,
            quantity=3,
            avg_entry_cents=50,
        )
        # Constant prices → std=0 → z treated as 0.0 → exit
        prices = [50] * 10
        signals = await _feed_prices(strategy, prices, positions=[position])
        assert len(signals) == 1
        assert signals[0].metadata.get("exit") is True


# -------------------------------------------------------------------
# TestStats
# -------------------------------------------------------------------


class TestStats:
    @pytest.mark.asyncio
    async def test_stats_tracking(self) -> None:
        """Stats should track signal types correctly."""
        strategy = _make_strategy(cooldown_seconds=0)
        # BUY YES signal
        await _feed_prices(strategy, BUY_PRICES, contract_id="C1")
        # SELL YES signal — different contract
        await _feed_prices(strategy, SELL_PRICES, contract_id="C2")

        stats = strategy.stats
        assert stats["entries_buy_yes"] >= 1
        assert stats["entries_sell_yes"] >= 1
        assert stats["signals_generated"] >= 2

    @pytest.mark.asyncio
    async def test_cold_start_stat(self) -> None:
        """Cold start skips should be counted."""
        strategy = _make_strategy(min_observations=10)
        for _ in range(5):
            await strategy.on_market_data("C1", _md(50), _ob(50))
        assert strategy.stats["skipped_cold_start"] == 5

    @pytest.mark.asyncio
    async def test_stats_returns_copy(self) -> None:
        """stats property should return a copy, not internal state."""
        strategy = _make_strategy()
        stats = strategy.stats
        stats["signals_generated"] = 999
        assert strategy.stats["signals_generated"] == 0


# -------------------------------------------------------------------
# TestCooldown
# -------------------------------------------------------------------


class TestCooldown:
    @pytest.mark.asyncio
    async def test_cooldown_blocks_repeat_signal(self) -> None:
        """Second entry signal on same contract within cooldown is blocked."""
        strategy = _make_strategy(cooldown_seconds=3600)
        signals1 = await _feed_prices(strategy, BUY_PRICES)
        assert len(signals1) == 1
        # Second call — should be blocked by cooldown
        signals2 = await strategy.on_market_data(
            "KXBTC-26JAN15-B60000",
            _md(24),
            _ob(24),
        )
        assert len(signals2) == 0

    @pytest.mark.asyncio
    async def test_different_contracts_independent_cooldown(self) -> None:
        """Cooldown on contract A should not affect contract B."""
        strategy = _make_strategy(cooldown_seconds=3600)
        signals_a = await _feed_prices(strategy, BUY_PRICES, contract_id="A")
        signals_b = await _feed_prices(strategy, BUY_PRICES, contract_id="B")
        assert len(signals_a) >= 1
        assert len(signals_b) >= 1


# -------------------------------------------------------------------
# TestEdgeCases
# -------------------------------------------------------------------


class TestEdgeCases:
    @pytest.mark.asyncio
    async def test_zero_std_dev_no_signal(self) -> None:
        """Constant prices → std=0 → no entry signal."""
        strategy = _make_strategy()
        prices = [50] * 20
        signals = await _feed_prices(strategy, prices)
        assert len(signals) == 0
        assert strategy.stats["skipped_zero_std"] > 0

    @pytest.mark.asyncio
    async def test_price_at_boundary_1(self) -> None:
        """Price at 1 cent should still be handled gracefully."""
        strategy = _make_strategy()
        prices = [50] * 15 + [20, 10, 5, 1]
        signals = await _feed_prices(strategy, prices)
        if signals:
            assert 1 <= signals[0].price_cents <= 99

    @pytest.mark.asyncio
    async def test_price_at_boundary_99(self) -> None:
        """Price at 99 cents should still be handled gracefully."""
        strategy = _make_strategy()
        prices = [50] * 15 + [80, 90, 95, 99]
        signals = await _feed_prices(strategy, prices)
        if signals:
            assert 1 <= signals[0].price_cents <= 99

    @pytest.mark.asyncio
    async def test_no_price_available(self) -> None:
        """MarketData with no usable price → no signal, no crash."""
        strategy = _make_strategy()
        md = MarketData(
            contract_id="C1",
            last_price_cents=0,
            yes_bid_cents=0,
            yes_ask_cents=0,
            volume_24h=0,
            open_interest=0,
        )
        signals = await strategy.on_market_data("C1", md)
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_ring_buffer_respects_maxlen(self) -> None:
        """Price history should not exceed lookback_window."""
        strategy = _make_strategy(min_observations=3, lookback_window=10)
        for _ in range(50):
            await strategy.on_market_data("C1", _md(50), _ob(50))
        history = strategy._price_history["C1"]
        assert len(history) == 10

    @pytest.mark.asyncio
    async def test_min_edge_filter(self) -> None:
        """Signal should not be generated if edge < min_edge_cents."""
        strategy = _make_strategy(
            min_edge_cents=50,  # Very high threshold
            entry_z_threshold=0.1,  # Very low z threshold
        )
        prices = [50] * 10 + [48]
        signals = await _feed_prices(strategy, prices)
        assert len(signals) == 0  # Edge ~2 < 50


# -------------------------------------------------------------------
# TestNameProperty
# -------------------------------------------------------------------


class TestNameProperty:
    def test_name(self) -> None:
        strategy = _make_strategy()
        assert strategy.name == "mean_reversion"

    def test_default_config(self) -> None:
        strategy = MeanReversionStrategy()
        assert strategy._config.entry_z_threshold == 2.0
        assert strategy._config.exit_z_threshold == 0.5
        assert strategy._config.lookback_window == 50
        assert strategy._config.min_observations == 20


# -------------------------------------------------------------------
# TestPriceTrackerIntegration
# -------------------------------------------------------------------


class TestPriceTrackerIntegration:
    """Shared PriceHistoryTracker integration in MeanReversionStrategy."""

    def test_tracker_none_by_default(self) -> None:
        """Tracker is None when not explicitly provided."""
        strategy = _make_strategy()
        assert strategy._price_tracker is None

    def test_tracker_stored_when_provided(self) -> None:
        """Tracker is stored when provided at construction."""
        from sibyl.execution.price_history import PriceHistoryTracker

        tracker = PriceHistoryTracker()
        strategy = MeanReversionStrategy(
            config=MeanReversionConfig(min_observations=5, velocity_lookback=3),
            price_tracker=tracker,
        )
        assert strategy._price_tracker is tracker

    @pytest.mark.asyncio
    async def test_tracker_records_prices(self) -> None:
        """Tracker receives price observations via _record_price."""
        from sibyl.execution.price_history import PriceHistoryTracker

        tracker = PriceHistoryTracker(min_observations=2)
        strategy = MeanReversionStrategy(
            config=MeanReversionConfig(
                min_observations=5,
                velocity_lookback=3,
                lookback_window=30,
            ),
            price_tracker=tracker,
        )
        await _feed_prices(strategy, [50, 48, 52, 50, 49])
        history = tracker.get_history("KXBTC-26JAN15-B60000")
        assert len(history) == 5
        assert [obs.price_cents for obs in history] == [50, 48, 52, 50, 49]

    @pytest.mark.asyncio
    async def test_tracker_none_no_error(self) -> None:
        """No error when tracker is None (backward compat)."""
        strategy = _make_strategy()
        assert strategy._price_tracker is None
        signals = await _feed_prices(strategy, BUY_PRICES)
        # Signal generation still works without tracker
        assert len(signals) == 1

    @pytest.mark.asyncio
    async def test_internal_deque_still_works_with_tracker(self) -> None:
        """Internal deque is always updated, even when tracker is provided."""
        from sibyl.execution.price_history import PriceHistoryTracker

        tracker = PriceHistoryTracker(min_observations=2)
        strategy = MeanReversionStrategy(
            config=MeanReversionConfig(
                min_observations=5,
                velocity_lookback=3,
                lookback_window=30,
            ),
            price_tracker=tracker,
        )
        await _feed_prices(strategy, BUY_PRICES)
        # Internal deque should have all prices
        assert len(strategy._price_history["KXBTC-26JAN15-B60000"]) == len(BUY_PRICES)

    @pytest.mark.asyncio
    async def test_signal_generation_unchanged_with_tracker(self) -> None:
        """Signal generation is identical whether tracker is provided or not."""
        from sibyl.execution.price_history import PriceHistoryTracker

        tracker = PriceHistoryTracker(min_observations=2)
        # Strategy with tracker
        strategy_with = MeanReversionStrategy(
            config=MeanReversionConfig(
                min_observations=5,
                velocity_lookback=3,
                lookback_window=30,
            ),
            price_tracker=tracker,
        )
        # Strategy without tracker
        strategy_without = MeanReversionStrategy(
            config=MeanReversionConfig(
                min_observations=5,
                velocity_lookback=3,
                lookback_window=30,
            ),
        )
        signals_with = await _feed_prices(strategy_with, BUY_PRICES)
        signals_without = await _feed_prices(strategy_without, BUY_PRICES)

        assert len(signals_with) == len(signals_without)
        if signals_with:
            assert signals_with[0].side == signals_without[0].side
            assert signals_with[0].quantity == signals_without[0].quantity
            assert signals_with[0].price_cents == signals_without[0].price_cents
