"""Tests for VRPHarvestStrategy."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sibyl.markets.base import MarketData, Side
from sibyl.trading.vrp_harvest import VRPHarvestConfig, VRPHarvestStrategy


@pytest.fixture
def config() -> VRPHarvestConfig:
    return VRPHarvestConfig(
        fat_threshold=4.0,
        spread_threshold=6.0,
        panic_vix=35.0,
        calm_vix=20.0,
        base_kelly=0.10,
        bankroll_cents=100_000,  # $1000
        signal_cooldown_seconds=0,  # disable for tests
    )


@pytest.fixture
def strategy(config: VRPHarvestConfig) -> VRPHarvestStrategy:
    return VRPHarvestStrategy(config=config)


def _make_market_data(mid: int = 50) -> MarketData:
    return MarketData(
        contract_id="SPY-PUT-TEST",
        last_price_cents=mid,
        yes_bid_cents=mid - 1,
        yes_ask_cents=mid + 1,
        volume_24h=1000,
        open_interest=5000,
    )


class TestVRPState:
    def test_update_vrp_state(self, strategy: VRPHarvestStrategy) -> None:
        strategy.update_vrp_state(
            vrp=5.0, vix=18.0, realized_vol=13.0,
            vrp_percentile=0.7, is_premium_fat=True,
        )
        assert strategy._vrp == 5.0
        assert strategy._vix == 18.0

    def test_update_from_state_object(self, strategy: VRPHarvestStrategy) -> None:
        class FakeState:
            vrp = 4.5
            vix = 17.0
            realized_vol = 12.5
            vrp_percentile = 0.65
            is_premium_fat = True

        strategy.update_vrp_from_state(FakeState())
        assert strategy._vrp == 4.5


class TestSignalGeneration:
    @pytest.mark.asyncio
    async def test_fat_premium_generates_signal(self, strategy: VRPHarvestStrategy) -> None:
        strategy.update_vrp_state(
            vrp=5.0, vix=18.0, realized_vol=13.0,
            vrp_percentile=0.7, is_premium_fat=True,
        )
        signals = await strategy.on_market_data(
            "SPY-PUT-TEST", _make_market_data(50),
        )
        assert len(signals) == 1
        assert signals[0].strategy == "vrp_harvest"
        assert signals[0].metadata["signal_type"] == "sell_put"

    @pytest.mark.asyncio
    async def test_spread_signal_at_high_vrp(self, strategy: VRPHarvestStrategy) -> None:
        strategy.update_vrp_state(
            vrp=7.0, vix=16.0, realized_vol=9.0,
            vrp_percentile=0.85, is_premium_fat=True,
        )
        signals = await strategy.on_market_data(
            "SPY-PUT-TEST", _make_market_data(50),
        )
        assert len(signals) == 1
        assert signals[0].metadata["signal_type"] == "sell_spread"

    @pytest.mark.asyncio
    async def test_no_signal_below_threshold(self, strategy: VRPHarvestStrategy) -> None:
        strategy.update_vrp_state(
            vrp=2.0, vix=15.0, realized_vol=13.0,
            vrp_percentile=0.3, is_premium_fat=False,
        )
        signals = await strategy.on_market_data(
            "SPY-PUT-TEST", _make_market_data(50),
        )
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_no_signal_negative_vrp(self, strategy: VRPHarvestStrategy) -> None:
        strategy.update_vrp_state(
            vrp=-2.0, vix=30.0, realized_vol=32.0,
            vrp_percentile=0.1, is_premium_fat=False,
        )
        signals = await strategy.on_market_data(
            "SPY-PUT-TEST", _make_market_data(50),
        )
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_no_signal_panic_vix(self, strategy: VRPHarvestStrategy) -> None:
        strategy.update_vrp_state(
            vrp=8.0, vix=40.0, realized_vol=32.0,
            vrp_percentile=0.9, is_premium_fat=True,
        )
        signals = await strategy.on_market_data(
            "SPY-PUT-TEST", _make_market_data(50),
        )
        assert len(signals) == 0


class TestVIXDamping:
    def test_full_damping_below_calm(self, strategy: VRPHarvestStrategy) -> None:
        strategy._vix = 15.0
        assert strategy._vix_damping() == 1.0

    def test_min_damping_at_panic(self, strategy: VRPHarvestStrategy) -> None:
        strategy._vix = 35.0
        assert strategy._vix_damping() == pytest.approx(0.3)

    def test_linear_interpolation(self, strategy: VRPHarvestStrategy) -> None:
        strategy._vix = 27.5  # midpoint between 20 and 35
        damping = strategy._vix_damping()
        assert 0.3 < damping < 1.0


class TestKellyComputation:
    def test_kelly_scales_with_percentile(self, strategy: VRPHarvestStrategy) -> None:
        strategy._vix = 15.0  # calm, full damping

        strategy._vrp_percentile = 0.5
        k1 = strategy._compute_kelly()

        strategy._vrp_percentile = 0.9
        k2 = strategy._compute_kelly()

        assert k2 > k1

    def test_kelly_capped_at_max(self, strategy: VRPHarvestStrategy) -> None:
        strategy._vix = 10.0
        strategy._vrp_percentile = 1.0
        k = strategy._compute_kelly()
        assert k <= strategy._config.max_kelly

    def test_kelly_damped_by_vix(self, strategy: VRPHarvestStrategy) -> None:
        strategy._vrp_percentile = 0.8

        strategy._vix = 15.0
        k_calm = strategy._compute_kelly()

        strategy._vix = 30.0
        k_elevated = strategy._compute_kelly()

        assert k_elevated < k_calm


class TestQuantityComputation:
    def test_quantity_from_kelly(self, strategy: VRPHarvestStrategy) -> None:
        # $1000 bankroll (100_000¢), 0.1% Kelly, 50¢ contracts = 2
        qty = strategy._compute_quantity(0.001, 50)
        assert qty == 2

    def test_quantity_proportional(self, strategy: VRPHarvestStrategy) -> None:
        # Higher Kelly → higher qty (up to cap)
        q1 = strategy._compute_quantity(0.001, 50)
        q2 = strategy._compute_quantity(0.005, 50)
        assert q2 > q1

    def test_quantity_capped(self, strategy: VRPHarvestStrategy) -> None:
        qty = strategy._compute_quantity(0.50, 1)  # would be 500
        assert qty <= strategy._config.max_contracts

    def test_zero_mid_returns_zero(self, strategy: VRPHarvestStrategy) -> None:
        assert strategy._compute_quantity(0.10, 0) == 0


class TestCooldown:
    @pytest.mark.asyncio
    async def test_cooldown_blocks_signal(self) -> None:
        config = VRPHarvestConfig(signal_cooldown_seconds=3600)
        strategy = VRPHarvestStrategy(config=config)
        strategy.update_vrp_state(
            vrp=5.0, vix=18.0, realized_vol=13.0,
            vrp_percentile=0.7, is_premium_fat=True,
        )

        # First signal should work
        signals1 = await strategy.on_market_data(
            "SPY-PUT-TEST", _make_market_data(50),
        )
        assert len(signals1) == 1

        # Second signal blocked by cooldown
        signals2 = await strategy.on_market_data(
            "SPY-PUT-TEST", _make_market_data(50),
        )
        assert len(signals2) == 0


class TestSignalFields:
    @pytest.mark.asyncio
    async def test_signal_metadata(self, strategy: VRPHarvestStrategy) -> None:
        strategy.update_vrp_state(
            vrp=5.0, vix=18.0, realized_vol=13.0,
            vrp_percentile=0.7, is_premium_fat=True,
        )
        signals = await strategy.on_market_data(
            "SPY-PUT-TEST", _make_market_data(50),
        )
        assert len(signals) == 1
        s = signals[0]
        assert s.domain == "equities"
        assert s.model_prob > 0.5
        assert s.confidence > 0.0
        assert s.kelly_fraction > 0.0
        assert "vrp" in s.metadata
        assert "vix" in s.metadata
        assert "vix_damping" in s.metadata

    @pytest.mark.asyncio
    async def test_name_property(self, strategy: VRPHarvestStrategy) -> None:
        assert strategy.name == "vrp_harvest"
