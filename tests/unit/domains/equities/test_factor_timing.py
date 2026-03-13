"""Tests for factor timing signal model."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.factor_timing import (
    VALID_REGIMES,
    FactorTimingConfig,
    FactorTimingModel,
    FactorTimingSignal,
)


# ---------------------------------------------------------------------------
# TestFactorTimingConfig
# ---------------------------------------------------------------------------
class TestFactorTimingConfig:
    def test_defaults(self):
        cfg = FactorTimingConfig()
        assert cfg.factors == ("value", "momentum", "quality", "size", "low_vol")
        assert cfg.lookback == 252
        assert cfg.signal_windows == (21, 63, 126)
        assert cfg.z_score_lookback == 504

    def test_custom_values(self):
        cfg = FactorTimingConfig(
            factors=("value", "quality"),
            lookback=126,
            signal_windows=(10, 30),
            z_score_lookback=252,
        )
        assert cfg.factors == ("value", "quality")
        assert cfg.lookback == 126
        assert cfg.signal_windows == (10, 30)
        assert cfg.z_score_lookback == 252

    def test_frozen(self):
        cfg = FactorTimingConfig()
        with pytest.raises(AttributeError):
            cfg.lookback = 500


# ---------------------------------------------------------------------------
# TestFactorTimingSignal
# ---------------------------------------------------------------------------
class TestFactorTimingSignal:
    def test_creation_defaults(self):
        sig = FactorTimingSignal()
        assert sig.factor_scores == {}
        assert sig.recommended_tilts == {}
        assert sig.regime == "neutral"
        assert sig.factor_momentum == {}
        assert sig.factor_valuation == {}

    def test_creation_with_values(self):
        sig = FactorTimingSignal(
            factor_scores={"value": 0.5, "momentum": -0.3},
            recommended_tilts={"value": 0.625, "momentum": -0.375},
            regime="risk_on",
            factor_momentum={"value": 0.02},
            factor_valuation={"value": 1.1},
        )
        assert sig.regime == "risk_on"
        assert len(sig.factor_scores) == 2

    def test_mutable(self):
        sig = FactorTimingSignal()
        sig.regime = "risk_off"
        assert sig.regime == "risk_off"


# ---------------------------------------------------------------------------
# TestComputeSignals
# ---------------------------------------------------------------------------
class TestComputeSignals:
    @pytest.fixture()
    def model(self):
        return FactorTimingModel()

    @pytest.fixture()
    def factor_returns(self):
        """Generate synthetic factor return series."""
        rng = np.random.default_rng(42)
        n = 300
        factors = ("value", "momentum", "quality", "size", "low_vol")
        return {
            f: pd.Series(rng.normal(0.0005, 0.01, n)) for f in factors
        }

    @pytest.fixture()
    def macro_neutral(self):
        return {"vix": 18.0, "yield_curve_slope": 0.5, "credit_spread": 5.0}

    def test_all_factors_present(self, model, factor_returns, macro_neutral):
        signal = model.compute_signals(factor_returns, macro_neutral)
        for f in model.config.factors:
            assert f in signal.factor_scores
            assert f in signal.recommended_tilts
            assert f in signal.factor_momentum
            assert f in signal.factor_valuation

    def test_tilts_abs_sum_to_one(self, model, factor_returns, macro_neutral):
        signal = model.compute_signals(factor_returns, macro_neutral)
        total = sum(abs(v) for v in signal.recommended_tilts.values())
        assert total == pytest.approx(1.0, abs=1e-8)

    def test_regime_is_valid(self, model, factor_returns, macro_neutral):
        signal = model.compute_signals(factor_returns, macro_neutral)
        assert signal.regime in VALID_REGIMES

    def test_risk_off_regime(self, model, factor_returns):
        macro = {"vix": 35.0, "yield_curve_slope": 0.5, "credit_spread": 3.0}
        signal = model.compute_signals(factor_returns, macro)
        assert signal.regime == "risk_off"

    def test_risk_on_regime(self, model, factor_returns):
        macro = {"vix": 12.0, "yield_curve_slope": 1.5, "credit_spread": 3.0}
        signal = model.compute_signals(factor_returns, macro)
        assert signal.regime == "risk_on"

    def test_inverted_curve_risk_off(self, model, factor_returns):
        macro = {"vix": 18.0, "yield_curve_slope": -1.0, "credit_spread": 3.0}
        signal = model.compute_signals(factor_returns, macro)
        assert signal.regime == "risk_off"

    def test_empty_factor_returns(self, model, macro_neutral):
        empty = {f: pd.Series(dtype=float) for f in model.config.factors}
        signal = model.compute_signals(empty, macro_neutral)
        assert len(signal.factor_scores) == len(model.config.factors)
        # Tilts should still sum to ~1
        total = sum(abs(v) for v in signal.recommended_tilts.values())
        assert total == pytest.approx(1.0, abs=1e-8)

    def test_missing_factor_returns(self, model, macro_neutral):
        """Factors not in factor_returns dict get zero momentum/valuation."""
        partial = {"value": pd.Series(np.random.default_rng(1).normal(0, 0.01, 100))}
        signal = model.compute_signals(partial, macro_neutral)
        for f in model.config.factors:
            assert f in signal.factor_scores


# ---------------------------------------------------------------------------
# TestFactorMomentumSignal
# ---------------------------------------------------------------------------
class TestFactorMomentumSignal:
    @pytest.fixture()
    def model(self):
        return FactorTimingModel()

    def test_uptrend_positive(self, model):
        # Consistently positive returns
        returns = pd.Series([0.01] * 200)
        mom = model.factor_momentum_signal(returns, (21, 63))
        assert mom > 0

    def test_downtrend_negative(self, model):
        returns = pd.Series([-0.01] * 200)
        mom = model.factor_momentum_signal(returns, (21, 63))
        assert mom < 0

    def test_zero_returns(self, model):
        returns = pd.Series([0.0] * 200)
        mom = model.factor_momentum_signal(returns, (21, 63))
        assert mom == pytest.approx(0.0)

    def test_single_window(self, model):
        returns = pd.Series([0.01] * 50)
        mom = model.factor_momentum_signal(returns, (21,))
        # Sum of last 21 entries = 0.21
        assert mom == pytest.approx(0.21)

    def test_window_exceeds_history(self, model):
        """When all windows exceed history, falls back to total return."""
        returns = pd.Series([0.01] * 5)
        mom = model.factor_momentum_signal(returns, (21, 63))
        # Total = 0.05
        assert mom == pytest.approx(0.05)

    def test_nan_values_filtered(self, model):
        returns = pd.Series([0.01, np.nan, 0.01, np.nan, 0.01] * 20)
        mom = model.factor_momentum_signal(returns, (21,))
        # Should compute on finite values only
        assert np.isfinite(mom)

    def test_empty_returns(self, model):
        returns = pd.Series(dtype=float)
        mom = model.factor_momentum_signal(returns, (21,))
        assert mom == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# TestFactorValuationSignal
# ---------------------------------------------------------------------------
class TestFactorValuationSignal:
    @pytest.fixture()
    def model(self):
        return FactorTimingModel()

    def test_extreme_high_spread(self, model):
        """Current value far above mean -> high positive z-score."""
        rng = np.random.default_rng(42)
        base = rng.normal(0, 1, 500)
        # Set last value to extreme
        base[-1] = 5.0
        spread = pd.Series(base)
        z = model.factor_valuation_signal(spread)
        assert z > 2.0

    def test_extreme_low_spread(self, model):
        """Current value far below mean -> high negative z-score."""
        rng = np.random.default_rng(42)
        base = rng.normal(0, 1, 500)
        base[-1] = -5.0
        spread = pd.Series(base)
        z = model.factor_valuation_signal(spread)
        assert z < -2.0

    def test_mean_value_near_zero(self, model):
        """Current value near mean -> z-score near zero."""
        spread = pd.Series(np.ones(100))  # constant
        z = model.factor_valuation_signal(spread)
        assert z == pytest.approx(0.0)

    def test_short_history(self, model):
        """With only 1 data point, returns 0."""
        spread = pd.Series([1.0])
        z = model.factor_valuation_signal(spread)
        assert z == pytest.approx(0.0)

    def test_all_nan(self, model):
        spread = pd.Series([np.nan, np.nan, np.nan])
        z = model.factor_valuation_signal(spread)
        assert z == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# TestCombineSignals
# ---------------------------------------------------------------------------
class TestCombineSignals:
    def test_equal_weight_average(self):
        model = FactorTimingModel()
        result = model.combine_signals(0.3, 0.6, 0.9)
        assert result == pytest.approx(0.6)

    def test_zeros(self):
        model = FactorTimingModel()
        result = model.combine_signals(0.0, 0.0, 0.0)
        assert result == pytest.approx(0.0)

    def test_negative_values(self):
        model = FactorTimingModel()
        result = model.combine_signals(-0.3, -0.6, -0.9)
        assert result == pytest.approx(-0.6)

    def test_mixed_signs(self):
        model = FactorTimingModel()
        result = model.combine_signals(1.0, -1.0, 0.0)
        assert result == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# TestClassifyRegime
# ---------------------------------------------------------------------------
class TestClassifyRegime:
    @pytest.fixture()
    def model(self):
        return FactorTimingModel()

    def test_high_vix_risk_off(self, model):
        assert model._classify_regime({"vix": 30.0}) == "risk_off"

    def test_inverted_curve_risk_off(self, model):
        assert model._classify_regime({"yield_curve_slope": -1.0}) == "risk_off"

    def test_low_vix_low_credit_risk_on(self, model):
        macro = {"vix": 12.0, "credit_spread": 3.0}
        assert model._classify_regime(macro) == "risk_on"

    def test_neutral_default(self, model):
        macro = {"vix": 18.0, "yield_curve_slope": 0.5, "credit_spread": 5.0}
        assert model._classify_regime(macro) == "neutral"

    def test_empty_features_neutral(self, model):
        assert model._classify_regime({}) == "neutral"

    def test_nan_vix_neutral(self, model):
        macro = {"vix": float("nan"), "yield_curve_slope": 0.5, "credit_spread": 5.0}
        assert model._classify_regime(macro) == "neutral"

    def test_nan_slope_not_risk_off(self, model):
        """NaN slope should be treated as absent, not trigger risk_off."""
        macro = {"vix": 18.0, "yield_curve_slope": float("nan")}
        assert model._classify_regime(macro) == "neutral"

    def test_vix_boundary_25(self, model):
        """VIX exactly 25 is NOT risk_off (threshold is >25)."""
        macro = {"vix": 25.0, "yield_curve_slope": 0.5}
        assert model._classify_regime(macro) == "neutral"

    def test_slope_boundary_neg05(self, model):
        """Slope exactly -0.5 is NOT risk_off (threshold is < -0.5)."""
        macro = {"vix": 18.0, "yield_curve_slope": -0.5}
        assert model._classify_regime(macro) == "neutral"


# ---------------------------------------------------------------------------
# TestNormalizeTilts
# ---------------------------------------------------------------------------
class TestNormalizeTilts:
    def test_abs_sum_to_one(self):
        scores = {"value": 0.5, "momentum": -0.3, "quality": 0.2}
        tilts = FactorTimingModel._normalize_tilts(scores)
        total = sum(abs(v) for v in tilts.values())
        assert total == pytest.approx(1.0)

    def test_preserves_sign(self):
        scores = {"a": 0.5, "b": -0.3}
        tilts = FactorTimingModel._normalize_tilts(scores)
        assert tilts["a"] > 0
        assert tilts["b"] < 0

    def test_all_zeros_equal_positive(self):
        scores = {"a": 0.0, "b": 0.0, "c": 0.0}
        tilts = FactorTimingModel._normalize_tilts(scores)
        for v in tilts.values():
            assert v == pytest.approx(1.0 / 3)

    def test_empty_dict(self):
        tilts = FactorTimingModel._normalize_tilts({})
        assert tilts == {}

    def test_single_factor(self):
        scores = {"value": 0.8}
        tilts = FactorTimingModel._normalize_tilts(scores)
        assert tilts["value"] == pytest.approx(1.0)

    def test_equal_momentum_equal_tilts(self):
        """All factors with the same score -> equal absolute tilts."""
        scores = {"a": 0.5, "b": 0.5, "c": 0.5}
        tilts = FactorTimingModel._normalize_tilts(scores)
        for v in tilts.values():
            assert v == pytest.approx(1.0 / 3)


# ---------------------------------------------------------------------------
# TestSingleFactor
# ---------------------------------------------------------------------------
class TestSingleFactor:
    def test_single_factor_config(self):
        cfg = FactorTimingConfig(factors=("value",), signal_windows=(21,))
        model = FactorTimingModel(cfg)
        returns = {"value": pd.Series([0.01] * 50)}
        macro = {"vix": 18.0, "yield_curve_slope": 0.5, "credit_spread": 5.0}
        signal = model.compute_signals(returns, macro)
        assert len(signal.factor_scores) == 1
        assert "value" in signal.factor_scores
        total = sum(abs(v) for v in signal.recommended_tilts.values())
        assert total == pytest.approx(1.0, abs=1e-8)
