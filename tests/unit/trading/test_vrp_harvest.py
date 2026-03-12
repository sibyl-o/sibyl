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
            vrp=5.0,
            vix=18.0,
            realized_vol=13.0,
            vrp_percentile=0.7,
            is_premium_fat=True,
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
            vrp=5.0,
            vix=18.0,
            realized_vol=13.0,
            vrp_percentile=0.7,
            is_premium_fat=True,
        )
        signals = await strategy.on_market_data(
            "SPY-PUT-TEST",
            _make_market_data(50),
        )
        assert len(signals) == 1
        assert signals[0].strategy == "vrp_harvest"
        assert signals[0].metadata["signal_type"] == "sell_put"

    @pytest.mark.asyncio
    async def test_spread_signal_at_high_vrp(self, strategy: VRPHarvestStrategy) -> None:
        strategy.update_vrp_state(
            vrp=7.0,
            vix=16.0,
            realized_vol=9.0,
            vrp_percentile=0.85,
            is_premium_fat=True,
        )
        signals = await strategy.on_market_data(
            "SPY-PUT-TEST",
            _make_market_data(50),
        )
        assert len(signals) == 1
        assert signals[0].metadata["signal_type"] == "sell_spread"

    @pytest.mark.asyncio
    async def test_no_signal_below_threshold(self, strategy: VRPHarvestStrategy) -> None:
        strategy.update_vrp_state(
            vrp=2.0,
            vix=15.0,
            realized_vol=13.0,
            vrp_percentile=0.3,
            is_premium_fat=False,
        )
        signals = await strategy.on_market_data(
            "SPY-PUT-TEST",
            _make_market_data(50),
        )
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_no_signal_negative_vrp(self, strategy: VRPHarvestStrategy) -> None:
        strategy.update_vrp_state(
            vrp=-2.0,
            vix=30.0,
            realized_vol=32.0,
            vrp_percentile=0.1,
            is_premium_fat=False,
        )
        signals = await strategy.on_market_data(
            "SPY-PUT-TEST",
            _make_market_data(50),
        )
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_no_signal_panic_vix(self, strategy: VRPHarvestStrategy) -> None:
        strategy.update_vrp_state(
            vrp=8.0,
            vix=40.0,
            realized_vol=32.0,
            vrp_percentile=0.9,
            is_premium_fat=True,
        )
        signals = await strategy.on_market_data(
            "SPY-PUT-TEST",
            _make_market_data(50),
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
            vrp=5.0,
            vix=18.0,
            realized_vol=13.0,
            vrp_percentile=0.7,
            is_premium_fat=True,
        )

        # First signal should work
        signals1 = await strategy.on_market_data(
            "SPY-PUT-TEST",
            _make_market_data(50),
        )
        assert len(signals1) == 1

        # Second signal blocked by cooldown
        signals2 = await strategy.on_market_data(
            "SPY-PUT-TEST",
            _make_market_data(50),
        )
        assert len(signals2) == 0


class TestSignalFields:
    @pytest.mark.asyncio
    async def test_signal_metadata(self, strategy: VRPHarvestStrategy) -> None:
        strategy.update_vrp_state(
            vrp=5.0,
            vix=18.0,
            realized_vol=13.0,
            vrp_percentile=0.7,
            is_premium_fat=True,
        )
        signals = await strategy.on_market_data(
            "SPY-PUT-TEST",
            _make_market_data(50),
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


# ---- VIX Tier Sizing (Item 1.1) ----


class TestVIXTierSizing:
    def test_calm_vix_full_sizing(self) -> None:
        strategy = VRPHarvestStrategy(VRPHarvestConfig(signal_cooldown_seconds=0))
        strategy._vix = 15.0
        assert strategy._vix_tier_sizing() == 1.0

    def test_moderate_vix_reduced_sizing(self) -> None:
        strategy = VRPHarvestStrategy(VRPHarvestConfig(signal_cooldown_seconds=0))
        strategy._vix = 25.0  # Between 20 and 30 → 0.8
        assert strategy._vix_tier_sizing() == 0.8

    def test_high_vix_half_sizing(self) -> None:
        strategy = VRPHarvestStrategy(VRPHarvestConfig(signal_cooldown_seconds=0))
        strategy._vix = 35.0  # Between 30 and 40 → 0.5
        assert strategy._vix_tier_sizing() == 0.5

    def test_very_high_vix_quarter_sizing(self) -> None:
        strategy = VRPHarvestStrategy(VRPHarvestConfig(signal_cooldown_seconds=0))
        strategy._vix = 45.0  # Between 40 and 50 → 0.25
        assert strategy._vix_tier_sizing() == 0.25

    def test_extreme_vix_zero_sizing(self) -> None:
        strategy = VRPHarvestStrategy(VRPHarvestConfig(signal_cooldown_seconds=0))
        strategy._vix = 55.0  # Above 50 → 0.0
        assert strategy._vix_tier_sizing() == 0.0


# ---- IVTS Gate (Item 1.1) ----


class TestIVTSGate:
    @pytest.mark.asyncio
    async def test_ivts_blocks_entry(self) -> None:
        config = VRPHarvestConfig(
            ivts_enabled=True,
            ivts_backwardation_threshold=1.0,
            signal_cooldown_seconds=0,
        )
        strategy = VRPHarvestStrategy(config=config)
        strategy.update_vrp_state(
            vrp=6.0,
            vix=25.0,
            realized_vol=19.0,
            vrp_percentile=0.8,
            is_premium_fat=True,
        )
        # IVTS > 1.0: backwardation
        strategy.update_ivts(25.0, 23.0)  # 25/23 ≈ 1.087
        signals = await strategy.on_market_data("TEST", _make_market_data(50))
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_ivts_allows_contango(self) -> None:
        config = VRPHarvestConfig(
            ivts_enabled=True,
            ivts_backwardation_threshold=1.0,
            signal_cooldown_seconds=0,
        )
        strategy = VRPHarvestStrategy(config=config)
        strategy.update_vrp_state(
            vrp=6.0,
            vix=18.0,
            realized_vol=12.0,
            vrp_percentile=0.8,
            is_premium_fat=True,
        )
        # IVTS < 1.0: contango (normal)
        strategy.update_ivts(18.0, 20.0)  # 18/20 = 0.9
        signals = await strategy.on_market_data("TEST", _make_market_data(50))
        assert len(signals) == 1

    @pytest.mark.asyncio
    async def test_ivts_disabled(self) -> None:
        config = VRPHarvestConfig(
            ivts_enabled=False,
            signal_cooldown_seconds=0,
        )
        strategy = VRPHarvestStrategy(config=config)
        strategy.update_vrp_state(
            vrp=6.0,
            vix=25.0,
            realized_vol=19.0,
            vrp_percentile=0.8,
            is_premium_fat=True,
        )
        strategy.update_ivts(25.0, 23.0)  # Would block if enabled
        signals = await strategy.on_market_data("TEST", _make_market_data(50))
        assert len(signals) == 1


# ---- Calibrated Kelly (Item 1.2) ----


class TestCalibratedKelly:
    def test_kelly_uses_historical_blend(self) -> None:
        """Kelly should blend 70% historical + 30% current percentile."""
        config = VRPHarvestConfig(
            vrp_historical_win_rate=0.868,
            signal_cooldown_seconds=0,
        )
        strategy = VRPHarvestStrategy(config=config)
        strategy._vix = 15.0  # calm
        strategy._vrp_percentile = 0.5

        kelly = strategy._compute_kelly()

        # calibrated_p = 0.7 * 0.868 + 0.3 * 0.5 = 0.7576
        # kelly = 0.10 * 0.7576 * 1.0 (damping) * 1.0 (tier) = 0.07576
        expected = 0.10 * (0.7 * 0.868 + 0.3 * 0.5) * 1.0 * 1.0
        assert kelly == pytest.approx(expected, rel=1e-3)

    def test_kelly_higher_with_calibration(self) -> None:
        """Calibrated Kelly should generally be higher than raw percentile
        for moderate percentiles (since historical win rate is 86.8%)."""
        strategy = VRPHarvestStrategy(VRPHarvestConfig(signal_cooldown_seconds=0))
        strategy._vix = 15.0
        strategy._vrp_percentile = 0.5

        kelly = strategy._compute_kelly()

        # Without calibration: 0.10 * 0.5 * 1.0 * 1.0 = 0.05
        raw_kelly = 0.10 * 0.5
        assert kelly > raw_kelly

    def test_kelly_still_capped(self) -> None:
        config = VRPHarvestConfig(max_kelly=0.25, signal_cooldown_seconds=0)
        strategy = VRPHarvestStrategy(config=config)
        strategy._vix = 10.0
        strategy._vrp_percentile = 1.0
        assert strategy._compute_kelly() <= 0.25


# ---- GARCH Vol Gate (Item 1.6) ----


class TestGARCHGate:
    @pytest.mark.asyncio
    async def test_garch_gate_blocks_when_enabled(self) -> None:
        config = VRPHarvestConfig(
            use_garch_gate=True,
            signal_cooldown_seconds=0,
        )
        strategy = VRPHarvestStrategy(config=config)
        strategy.update_vrp_state(
            vrp=6.0,
            vix=18.0,
            realized_vol=12.0,
            vrp_percentile=0.8,
            is_premium_fat=True,
        )
        strategy.update_garch_forecast(vol_increasing=True)
        signals = await strategy.on_market_data("TEST", _make_market_data(50))
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_garch_gate_allows_when_vol_decreasing(self) -> None:
        config = VRPHarvestConfig(
            use_garch_gate=True,
            signal_cooldown_seconds=0,
        )
        strategy = VRPHarvestStrategy(config=config)
        strategy.update_vrp_state(
            vrp=6.0,
            vix=18.0,
            realized_vol=12.0,
            vrp_percentile=0.8,
            is_premium_fat=True,
        )
        strategy.update_garch_forecast(vol_increasing=False)
        signals = await strategy.on_market_data("TEST", _make_market_data(50))
        assert len(signals) == 1

    @pytest.mark.asyncio
    async def test_garch_gate_ignored_when_disabled(self) -> None:
        config = VRPHarvestConfig(
            use_garch_gate=False,
            signal_cooldown_seconds=0,
        )
        strategy = VRPHarvestStrategy(config=config)
        strategy.update_vrp_state(
            vrp=6.0,
            vix=18.0,
            realized_vol=12.0,
            vrp_percentile=0.8,
            is_premium_fat=True,
        )
        strategy.update_garch_forecast(vol_increasing=True)
        signals = await strategy.on_market_data("TEST", _make_market_data(50))
        assert len(signals) == 1


# ---- Term Structure Carry (Item 1.9) ----


class TestTermStructureCarry:
    def test_carry_boost_applied(self) -> None:
        config = VRPHarvestConfig(
            use_term_structure_carry=True,
            carry_boost_threshold=0.05,
            carry_boost_kelly_mult=1.15,
            signal_cooldown_seconds=0,
        )
        strategy = VRPHarvestStrategy(config=config)
        strategy._vix = 15.0
        strategy._vrp_percentile = 0.7

        # No carry
        k_no_carry = strategy._compute_kelly()

        # Steep contango: VIX3M = 25, VIX = 15 → carry = 10/90 ≈ 0.111
        strategy.update_term_structure(15.0, 25.0)
        k_with_carry = strategy._compute_kelly()

        assert k_with_carry > k_no_carry
        assert k_with_carry == pytest.approx(k_no_carry * 1.15, rel=1e-3)

    def test_carry_not_applied_below_threshold(self) -> None:
        config = VRPHarvestConfig(
            use_term_structure_carry=True,
            carry_boost_threshold=0.05,
            carry_boost_kelly_mult=1.15,
            signal_cooldown_seconds=0,
        )
        strategy = VRPHarvestStrategy(config=config)
        strategy._vix = 18.0
        strategy._vrp_percentile = 0.7

        k_base = strategy._compute_kelly()

        # Flat term structure: VIX3M = 19, VIX = 18 → carry = 1/90 ≈ 0.011 < 0.05
        strategy.update_term_structure(18.0, 19.0)
        k_flat = strategy._compute_kelly()

        assert k_flat == pytest.approx(k_base, rel=1e-6)

    def test_carry_disabled_by_default(self) -> None:
        strategy = VRPHarvestStrategy(VRPHarvestConfig(signal_cooldown_seconds=0))
        strategy._vix = 15.0
        strategy._vrp_percentile = 0.7

        k_base = strategy._compute_kelly()
        strategy.update_term_structure(15.0, 30.0)  # Huge carry
        k_after = strategy._compute_kelly()

        # Should be identical since carry is disabled by default
        assert k_after == pytest.approx(k_base, rel=1e-6)

    def test_carry_computation(self) -> None:
        strategy = VRPHarvestStrategy(VRPHarvestConfig(signal_cooldown_seconds=0))
        strategy.update_term_structure(20.0, 25.0)
        assert strategy._term_carry == pytest.approx((25 - 20) / 90.0, rel=1e-6)

    def test_carry_backwardation_negative(self) -> None:
        strategy = VRPHarvestStrategy(VRPHarvestConfig(signal_cooldown_seconds=0))
        strategy.update_term_structure(25.0, 20.0)
        assert strategy._term_carry < 0


# ---- Gap Slippage Config (Item 1.8) ----


class TestGapSlippageConfig:
    def test_defaults(self) -> None:
        config = VRPHarvestConfig()
        assert config.gap_slippage_min_pct == 0.30
        assert config.gap_slippage_max_pct == 0.50


# ---- VIX > 50 Hard Block ----


class TestVIX50Block:
    @pytest.mark.asyncio
    async def test_vix_above_50_blocks(self) -> None:
        config = VRPHarvestConfig(panic_vix=60.0, signal_cooldown_seconds=0)
        strategy = VRPHarvestStrategy(config=config)
        strategy.update_vrp_state(
            vrp=10.0,
            vix=55.0,
            realized_vol=45.0,
            vrp_percentile=0.9,
            is_premium_fat=True,
        )
        signals = await strategy.on_market_data("TEST", _make_market_data(50))
        assert len(signals) == 0


# ── Regime state gating (Item 2) ──────────────────────────────────────


from sibyl.learning.regime_state import RegimeState


class TestRegimeStateGating:
    @pytest.mark.asyncio
    async def test_crisis_macro_blocks_entry(self) -> None:
        config = VRPHarvestConfig(signal_cooldown_seconds=0)
        strategy = VRPHarvestStrategy(config=config)
        strategy.update_vrp_state(
            vrp=5.0,
            vix=18.0,
            realized_vol=13.0,
            vrp_percentile=0.7,
            is_premium_fat=True,
        )
        strategy.update_regime_state(RegimeState(macro_regime=3))
        signals = await strategy.on_market_data("TEST", _make_market_data(50))
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_credit_risk_off_blocks_entry(self) -> None:
        config = VRPHarvestConfig(signal_cooldown_seconds=0)
        strategy = VRPHarvestStrategy(config=config)
        strategy.update_vrp_state(
            vrp=5.0,
            vix=18.0,
            realized_vol=13.0,
            vrp_percentile=0.7,
            is_premium_fat=True,
        )
        strategy.update_regime_state(RegimeState(credit_regime=2))
        signals = await strategy.on_market_data("TEST", _make_market_data(50))
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_normal_regime_allows_entry(self) -> None:
        config = VRPHarvestConfig(signal_cooldown_seconds=0)
        strategy = VRPHarvestStrategy(config=config)
        strategy.update_vrp_state(
            vrp=5.0,
            vix=18.0,
            realized_vol=13.0,
            vrp_percentile=0.7,
            is_premium_fat=True,
        )
        strategy.update_regime_state(RegimeState(macro_regime=0, credit_regime=0))
        signals = await strategy.on_market_data("TEST", _make_market_data(50))
        assert len(signals) == 1
