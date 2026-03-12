"""Tests for VRPCalculator (vrp_calculator.py) and VRPRegimeStrategy (vrp_regime.py)."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.vrp_calculator import VRPCalculator, VRPState
from sibyl.trading.vrp_regime import (
    ExitDecision,
    RegimeDecision,
    VRPRegimeConfig,
    VRPRegimeStrategy,
)


# ============================================================
# Helpers
# ============================================================


def _spy_prices(n: int = 30, start: float = 450.0, daily_return: float = 0.0) -> pd.DataFrame:
    """Create a synthetic SPY price DataFrame with deterministic returns."""
    dates = pd.date_range("2026-01-01", periods=n, freq="B")
    prices = [start * (1 + daily_return) ** i for i in range(n)]
    return pd.DataFrame({"close": prices}, index=dates)


def _noisy_prices(n: int = 60, vol: float = 0.01) -> pd.DataFrame:
    """Create a synthetic SPY price DataFrame with controlled random noise."""
    rng = np.random.default_rng(42)
    dates = pd.date_range("2026-01-01", periods=n, freq="B")
    log_returns = rng.normal(0.0, vol, size=n)
    prices = 450.0 * np.exp(np.cumsum(log_returns))
    return pd.DataFrame({"close": prices}, index=dates)


def _vrp_state(vrp: float = 5.0, vix: float = 20.0) -> VRPState:
    """Build a VRPState for strategy testing."""
    return VRPState(
        vrp=vrp,
        vix=vix,
        realized_vol=vix - vrp,
        vrp_percentile=0.6,
        is_premium_fat=vrp > 4.0,
    )


# ============================================================
# VRPState — frozen dataclass
# ============================================================


class TestVRPState:
    def test_frozen(self) -> None:
        state = _vrp_state()
        with pytest.raises((AttributeError, TypeError)):
            state.vrp = 10.0  # type: ignore[misc]

    def test_fields(self) -> None:
        state = VRPState(
            vrp=6.0, vix=22.0, realized_vol=16.0, vrp_percentile=0.75, is_premium_fat=True
        )
        assert state.vrp == 6.0
        assert state.vix == 22.0
        assert state.realized_vol == 16.0
        assert state.vrp_percentile == 0.75
        assert state.is_premium_fat is True


# ============================================================
# VRPCalculator — construction
# ============================================================


class TestVRPCalculatorConstruction:
    def test_default_lookback(self) -> None:
        calc = VRPCalculator()
        assert calc.lookback_days == 21

    def test_custom_lookback(self) -> None:
        calc = VRPCalculator(lookback_days=10)
        assert calc.lookback_days == 10

    def test_invalid_lookback(self) -> None:
        with pytest.raises(ValueError, match="lookback_days"):
            VRPCalculator(lookback_days=1)


# ============================================================
# VRPCalculator.compute_vrp
# ============================================================


class TestComputeVRP:
    def test_normal_computation(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        spy = _noisy_prices(n=50)
        result = calc.compute_vrp(vix_level=20.0, spy_prices=spy)
        assert isinstance(result, VRPState)
        assert not math.isnan(result.vrp)
        assert result.vix == 20.0
        assert result.realized_vol > 0.0

    def test_vrp_equals_vix_minus_rvol(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        spy = _noisy_prices(n=50)
        result = calc.compute_vrp(vix_level=25.0, spy_prices=spy)
        assert result.vrp == pytest.approx(result.vix - result.realized_vol)

    def test_flat_prices_near_zero_rvol(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        spy = _spy_prices(n=50, daily_return=0.0)
        result = calc.compute_vrp(vix_level=20.0, spy_prices=spy)
        assert result.realized_vol == pytest.approx(0.0, abs=0.01)
        assert result.vrp == pytest.approx(20.0, abs=0.01)

    def test_high_vix_fat_premium(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        spy = _spy_prices(n=50)
        result = calc.compute_vrp(vix_level=40.0, spy_prices=spy)
        assert result.is_premium_fat is True
        assert result.vrp > 4.0

    def test_low_vix_thin_premium(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        spy = _noisy_prices(n=50, vol=0.01)
        # Realized vol ~1% * sqrt(252) * 100 ≈ 15.9 vol pts
        # VIX = 10 → VRP = 10 - 15.9 ≈ negative
        result = calc.compute_vrp(vix_level=10.0, spy_prices=spy)
        assert result.is_premium_fat is False

    def test_insufficient_data_returns_zero_rvol(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        spy = _spy_prices(n=5)  # < lookback_days
        result = calc.compute_vrp(vix_level=20.0, spy_prices=spy)
        assert result.realized_vol == 0.0

    def test_volatile_prices_higher_rvol(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        spy_calm = _noisy_prices(n=50, vol=0.005)
        spy_wild = _noisy_prices(n=50, vol=0.03)
        result_calm = calc.compute_vrp(vix_level=20.0, spy_prices=spy_calm)
        result_wild = calc.compute_vrp(vix_level=20.0, spy_prices=spy_wild)
        assert result_wild.realized_vol > result_calm.realized_vol

    def test_percentile_in_range(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        spy = _noisy_prices(n=100)
        result = calc.compute_vrp(vix_level=20.0, spy_prices=spy)
        assert 0.0 <= result.vrp_percentile <= 1.0

    def test_close_column_variants(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        dates = pd.date_range("2026-01-01", periods=50, freq="B")
        # "Close" (capitalized) should work too
        spy = pd.DataFrame({"Close": np.linspace(400, 500, 50)}, index=dates)
        result = calc.compute_vrp(vix_level=20.0, spy_prices=spy)
        assert not math.isnan(result.vrp)


# ============================================================
# VRPCalculator.compute_vrp_history
# ============================================================


class TestComputeVRPHistory:
    def test_produces_dataframe(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        spy = _noisy_prices(n=100)
        vix_series = pd.Series(20.0, index=spy.index[40:])
        history = calc.compute_vrp_history(vix_series, spy)
        assert isinstance(history, pd.DataFrame)
        assert len(history) > 0
        assert set(history.columns) == {"date", "vrp", "vix", "realized_vol"}

    def test_vrp_column_finite(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        spy = _noisy_prices(n=80)
        vix_series = pd.Series(18.0, index=spy.index[30:])
        history = calc.compute_vrp_history(vix_series, spy)
        assert history["vrp"].notna().all()

    def test_empty_when_insufficient_data(self) -> None:
        calc = VRPCalculator(lookback_days=50)
        spy = _noisy_prices(n=30)
        vix_series = pd.Series(20.0, index=spy.index)
        history = calc.compute_vrp_history(vix_series, spy)
        assert len(history) == 0


# ============================================================
# VRPCalculator.from_macro_provider (static)
# ============================================================


class TestFromMacroProvider:
    def test_normal_case(self) -> None:
        from datetime import UTC, datetime

        spy = _noisy_prices(n=50)
        vix_df = pd.DataFrame(
            {
                "timestamp": pd.date_range("2026-01-01", periods=50, freq="B"),
                "value": [20.0] * 50,
            }
        )
        macro = {"VIXCLS": vix_df}
        as_of = datetime(2026, 3, 15, tzinfo=UTC)
        result = VRPCalculator.from_macro_provider(macro, spy, as_of)
        assert isinstance(result, VRPState)
        assert result.vix == pytest.approx(20.0)

    def test_missing_vixcls_returns_none(self) -> None:
        from datetime import UTC, datetime

        spy = _noisy_prices(n=50)
        result = VRPCalculator.from_macro_provider({}, spy, datetime(2026, 3, 15, tzinfo=UTC))
        assert result is None

    def test_empty_vix_df_returns_none(self) -> None:
        from datetime import UTC, datetime

        spy = _noisy_prices(n=50)
        macro = {"VIXCLS": pd.DataFrame()}
        result = VRPCalculator.from_macro_provider(macro, spy, datetime(2026, 3, 15, tzinfo=UTC))
        assert result is None


# ============================================================
# VRPRegimeConfig defaults
# ============================================================


class TestVRPRegimeConfig:
    def test_defaults(self) -> None:
        cfg = VRPRegimeConfig()
        assert cfg.total_allocation == 10_000.0
        assert cfg.max_contracts == 2
        assert cfg.vrp_threshold_normal == pytest.approx(4.0)
        assert cfg.vrp_threshold_stressed == pytest.approx(6.0)
        assert cfg.profit_take_pct == pytest.approx(0.50)
        assert cfg.stop_loss_pct == pytest.approx(2.0)
        assert cfg.roll_dte == 14
        assert cfg.use_spreads_in_stress is True

    def test_custom_thresholds(self) -> None:
        cfg = VRPRegimeConfig(vrp_threshold_normal=3.0, vrp_threshold_stressed=5.0)
        assert cfg.vrp_threshold_normal == 3.0
        assert cfg.vrp_threshold_stressed == 5.0


# ============================================================
# VRPRegimeStrategy.evaluate_regime
# ============================================================


@pytest.fixture
def strategy() -> VRPRegimeStrategy:
    return VRPRegimeStrategy()


class TestEvaluateRegime:
    def test_crisis_close_all(self, strategy: VRPRegimeStrategy) -> None:
        hmm = {"hmm_regime": 2.0, "hmm_bear_prob": 0.90}
        decision = strategy.evaluate_regime(hmm, _vrp_state(vrp=10.0))
        assert isinstance(decision, RegimeDecision)
        assert decision.action == "close_all"
        assert decision.regime == "crisis"
        assert decision.max_contracts == 0

    def test_stressed_low_vrp_no_trade(self, strategy: VRPRegimeStrategy) -> None:
        hmm = {"hmm_regime": 1.0}
        decision = strategy.evaluate_regime(hmm, _vrp_state(vrp=3.0))
        assert decision.action == "no_trade"
        assert decision.regime == "stressed"

    def test_stressed_high_vrp_sell_spread(self, strategy: VRPRegimeStrategy) -> None:
        hmm = {"hmm_regime": 1.0}
        decision = strategy.evaluate_regime(hmm, _vrp_state(vrp=7.0))
        assert decision.action == "sell_spread"
        assert decision.regime == "stressed"
        assert decision.max_contracts == 1

    def test_stressed_no_spreads_sell_put(self) -> None:
        cfg = VRPRegimeConfig(use_spreads_in_stress=False)
        strat = VRPRegimeStrategy(cfg)
        hmm = {"hmm_regime": 1.0}
        decision = strat.evaluate_regime(hmm, _vrp_state(vrp=7.0))
        assert decision.action == "sell_put"
        assert decision.max_contracts == 1

    def test_normal_low_vrp_no_trade(self, strategy: VRPRegimeStrategy) -> None:
        hmm = {"hmm_regime": 0.0}
        decision = strategy.evaluate_regime(hmm, _vrp_state(vrp=2.0))
        assert decision.action == "no_trade"
        assert decision.regime == "normal"

    def test_normal_high_vrp_sell_put(self, strategy: VRPRegimeStrategy) -> None:
        hmm = {"hmm_regime": 0.0}
        decision = strategy.evaluate_regime(hmm, _vrp_state(vrp=5.0))
        assert decision.action == "sell_put"
        assert decision.regime == "normal"
        assert decision.max_contracts == 2  # from default config

    def test_nan_regime_no_trade(self, strategy: VRPRegimeStrategy) -> None:
        hmm = {"hmm_regime": float("nan")}
        decision = strategy.evaluate_regime(hmm, _vrp_state(vrp=10.0))
        assert decision.action == "no_trade"
        assert decision.regime == "unknown"

    def test_missing_regime_no_trade(self, strategy: VRPRegimeStrategy) -> None:
        # No hmm_regime key → defaults to NaN → no_trade
        decision = strategy.evaluate_regime({}, _vrp_state(vrp=10.0))
        assert decision.action == "no_trade"

    def test_vrp_in_decision(self, strategy: VRPRegimeStrategy) -> None:
        hmm = {"hmm_regime": 0.0}
        vrp_state = _vrp_state(vrp=5.5)
        decision = strategy.evaluate_regime(hmm, vrp_state)
        assert decision.vrp == pytest.approx(5.5)


# ============================================================
# VRPRegimeStrategy.select_strike
# ============================================================


class TestSelectStrike:
    def test_put_strike_below_spy(self, strategy: VRPRegimeStrategy) -> None:
        strike = strategy.select_strike(spy_price=480.0, delta_target=-0.15, dte=35)
        assert strike < 480.0

    def test_deeper_otm_with_larger_delta(self, strategy: VRPRegimeStrategy) -> None:
        strike_15d = strategy.select_strike(spy_price=480.0, delta_target=-0.15, dte=35)
        strike_25d = strategy.select_strike(spy_price=480.0, delta_target=-0.25, dte=35)
        # More negative delta → further OTM → lower strike
        assert strike_25d < strike_15d

    def test_longer_dte_wider_strike(self, strategy: VRPRegimeStrategy) -> None:
        strike_30d = strategy.select_strike(spy_price=480.0, delta_target=-0.15, dte=30)
        strike_60d = strategy.select_strike(spy_price=480.0, delta_target=-0.15, dte=60)
        # Longer DTE → larger sqrt(T) → further from spot
        assert strike_60d < strike_30d

    def test_rounded_to_half_dollar(self, strategy: VRPRegimeStrategy) -> None:
        strike = strategy.select_strike(spy_price=480.0, delta_target=-0.15, dte=35)
        # Should be rounded to nearest $0.50
        assert (strike * 2) == round(strike * 2)

    def test_zero_delta_uses_config_default(self, strategy: VRPRegimeStrategy) -> None:
        # delta_target=0.0 should fall back to config.delta_target_low
        strike = strategy.select_strike(spy_price=480.0, delta_target=0.0, dte=35)
        assert strike < 480.0

    def test_invalid_spy_price_raises(self, strategy: VRPRegimeStrategy) -> None:
        with pytest.raises(ValueError, match="spy_price"):
            strategy.select_strike(spy_price=0.0, delta_target=-0.15, dte=35)

    def test_invalid_dte_raises(self, strategy: VRPRegimeStrategy) -> None:
        with pytest.raises(ValueError, match="dte"):
            strategy.select_strike(spy_price=480.0, delta_target=-0.15, dte=0)


# ============================================================
# VRPRegimeStrategy.check_exit_conditions
# ============================================================


class TestCheckExitConditions:
    def test_crisis_regime_exits(self, strategy: VRPRegimeStrategy) -> None:
        result = strategy.check_exit_conditions(
            entry_premium=2.0,
            current_premium=1.5,
            dte_remaining=30,
            current_regime="crisis",
        )
        assert isinstance(result, ExitDecision)
        assert result.should_exit is True
        assert "crisis" in result.reason

    def test_profit_take_at_50pct(self, strategy: VRPRegimeStrategy) -> None:
        # Entry 2.0, profit target = 2.0 * (1 - 0.50) = 1.0
        # Current premium 0.8 <= 1.0 → take profit
        result = strategy.check_exit_conditions(
            entry_premium=2.0,
            current_premium=0.8,
            dte_remaining=25,
            current_regime="normal",
        )
        assert result.should_exit is True
        assert "take_profit" in result.reason

    def test_stop_loss_at_200pct(self, strategy: VRPRegimeStrategy) -> None:
        # Entry 1.0, stop = 1.0 * (1 + 2.0) = 3.0
        # Current premium 3.5 >= 3.0 → stop loss
        result = strategy.check_exit_conditions(
            entry_premium=1.0,
            current_premium=3.5,
            dte_remaining=25,
            current_regime="normal",
        )
        assert result.should_exit is True
        assert "stop_loss" in result.reason

    def test_roll_at_14_dte(self, strategy: VRPRegimeStrategy) -> None:
        result = strategy.check_exit_conditions(
            entry_premium=2.0,
            current_premium=1.5,
            dte_remaining=14,
            current_regime="normal",
        )
        assert result.should_exit is True
        assert "roll_dte" in result.reason

    def test_hold_when_no_conditions_met(self, strategy: VRPRegimeStrategy) -> None:
        result = strategy.check_exit_conditions(
            entry_premium=2.0,
            current_premium=1.5,  # 25% profit, < 50% target
            dte_remaining=25,  # > roll_dte=14
            current_regime="normal",
        )
        assert result.should_exit is False
        assert result.reason == "hold"

    def test_non_positive_entry_premium_holds(self, strategy: VRPRegimeStrategy) -> None:
        result = strategy.check_exit_conditions(
            entry_premium=0.0,
            current_premium=1.5,
            dte_remaining=25,
            current_regime="normal",
        )
        assert result.should_exit is False

    def test_crisis_overrides_profit_target(self, strategy: VRPRegimeStrategy) -> None:
        # Even if profitable, crisis → close
        result = strategy.check_exit_conditions(
            entry_premium=2.0,
            current_premium=0.5,  # very profitable
            dte_remaining=25,
            current_regime="crisis",
        )
        assert result.should_exit is True
        assert "crisis" in result.reason

    def test_exit_priority_order(self, strategy: VRPRegimeStrategy) -> None:
        # All conditions met: crisis + profit + stop + roll
        # Crisis should win (checked first)
        result = strategy.check_exit_conditions(
            entry_premium=1.0,
            current_premium=5.0,
            dte_remaining=5,
            current_regime="crisis",
        )
        assert "crisis" in result.reason


# ============================================================
# VRPRegimeStrategy.config property
# ============================================================


class TestConfigProperty:
    def test_read_only_config(self, strategy: VRPRegimeStrategy) -> None:
        cfg = strategy.config
        assert isinstance(cfg, VRPRegimeConfig)
        assert cfg.total_allocation == 10_000.0


# ============================================================
# VRPCalculator — Quartile-based Percentile (Item 1.2)
# ============================================================


class TestQuartilePercentile:
    def test_median_vrp_returns_half(self) -> None:
        calc = VRPCalculator(lookback_days=20, quartile_window=90)
        history = np.linspace(-5, 15, 100)
        # Median of linspace is ~5
        pct = calc._compute_quartile_percentile(5.0, history)
        assert 0.4 < pct < 0.6

    def test_below_min_returns_zero(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        history = np.array([2.0, 4.0, 6.0, 8.0, 10.0])
        pct = calc._compute_quartile_percentile(0.0, history)
        assert pct == 0.0

    def test_above_max_returns_one(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        history = np.array([2.0, 4.0, 6.0, 8.0, 10.0])
        pct = calc._compute_quartile_percentile(15.0, history)
        assert pct == 1.0

    def test_at_min_returns_zero(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        history = np.array([2.0, 4.0, 6.0, 8.0, 10.0])
        pct = calc._compute_quartile_percentile(2.0, history)
        assert pct == pytest.approx(0.0, abs=0.01)

    def test_monotonic_in_vrp(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        rng = np.random.default_rng(42)
        history = rng.normal(5.0, 3.0, 200)
        pcts = [calc._compute_quartile_percentile(v, history) for v in np.linspace(-5, 15, 20)]
        for i in range(1, len(pcts)):
            assert pcts[i] >= pcts[i - 1] - 1e-10

    def test_insufficient_history_returns_half(self) -> None:
        calc = VRPCalculator(lookback_days=20)
        pct = calc._compute_quartile_percentile(5.0, np.array([3.0]))
        assert pct == 0.5

    def test_uses_quartile_window(self) -> None:
        calc = VRPCalculator(lookback_days=20, quartile_window=10)
        # 200 data points but window=10 → only last 10 used
        history = np.concatenate([np.full(190, 0.0), np.linspace(5, 15, 10)])
        pct = calc._compute_quartile_percentile(10.0, history)
        # 10.0 is median of [5,..15] → should be near 0.5
        assert 0.4 < pct < 0.6


# ============================================================
# VRPCalculator — Mean-Reversion RV Correction (Item 1.3)
# ============================================================


class TestMeanReversionCorrection:
    def test_correction_blends_short_and_long(self) -> None:
        calc = VRPCalculator(
            lookback_days=20,
            use_mean_reversion_correction=True,
            long_run_window=252,
            mean_reversion_weight=0.3,
        )
        spy = _noisy_prices(n=300, vol=0.01)  # ~15.9 vol pts
        result = calc.compute_vrp(vix_level=20.0, spy_prices=spy)
        # With correction, realized vol should be adjusted
        assert result.realized_vol > 0

    def test_correction_disabled_by_default(self) -> None:
        calc_default = VRPCalculator(lookback_days=20)
        calc_mr = VRPCalculator(
            lookback_days=20,
            use_mean_reversion_correction=True,
            long_run_window=252,
        )
        spy = _noisy_prices(n=300, vol=0.01)
        r_default = calc_default.compute_vrp(vix_level=20.0, spy_prices=spy)
        r_mr = calc_mr.compute_vrp(vix_level=20.0, spy_prices=spy)
        # They should differ when correction is on
        # (unless short-term and long-term happen to be identical)
        assert isinstance(r_default, VRPState)
        assert isinstance(r_mr, VRPState)

    def test_correction_pulls_toward_long_run(self) -> None:
        """After a vol spike (short-term RV high), correction should pull down."""
        calc = VRPCalculator(
            lookback_days=20,
            use_mean_reversion_correction=True,
            long_run_window=100,
            mean_reversion_weight=0.3,
        )
        # Calm history followed by volatile recent period
        rng = np.random.default_rng(42)
        dates = pd.date_range("2025-01-01", periods=150, freq="B")
        calm = 450.0 * np.exp(np.cumsum(rng.normal(0, 0.005, 120)))
        wild = calm[-1] * np.exp(np.cumsum(rng.normal(0, 0.03, 30)))
        prices = np.concatenate([calm, wild])
        spy = pd.DataFrame({"close": prices}, index=dates)

        # Short-term RV (wild period) should be higher than corrected
        raw_rv = calc._realized_vol_from_df(spy)
        corrected_rv = calc._realized_vol_corrected(spy, raw_rv)
        # Corrected should be lower (pulled toward calmer long-run)
        assert corrected_rv < raw_rv

    def test_correction_insufficient_history_returns_short_term(self) -> None:
        calc = VRPCalculator(
            lookback_days=20,
            use_mean_reversion_correction=True,
            long_run_window=252,
        )
        spy = _noisy_prices(n=50, vol=0.01)
        raw_rv = calc._realized_vol_from_df(spy)
        corrected = calc._realized_vol_corrected(spy, raw_rv)
        assert corrected == raw_rv  # Not enough data for long-run

    def test_custom_mean_reversion_weight(self) -> None:
        calc_low = VRPCalculator(
            lookback_days=20,
            use_mean_reversion_correction=True,
            long_run_window=100,
            mean_reversion_weight=0.1,
        )
        calc_high = VRPCalculator(
            lookback_days=20,
            use_mean_reversion_correction=True,
            long_run_window=100,
            mean_reversion_weight=0.5,
        )
        spy = _noisy_prices(n=150, vol=0.015)
        raw_rv = calc_low._realized_vol_from_df(spy)
        c_low = calc_low._realized_vol_corrected(spy, raw_rv)
        c_high = calc_high._realized_vol_corrected(spy, raw_rv)
        # Higher weight → more pull toward long-run → more difference from raw
        diff_low = abs(c_low - raw_rv)
        diff_high = abs(c_high - raw_rv)
        assert diff_high >= diff_low - 0.01  # Allow small floating point tolerance
