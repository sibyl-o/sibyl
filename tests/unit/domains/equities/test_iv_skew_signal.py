"""Tests for IV skew signal analyzer."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.iv_skew_signal import (
    IVSkewAnalyzer,
    IVSkewConfig,
    IVSkewSignal,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def analyzer() -> IVSkewAnalyzer:
    return IVSkewAnalyzer()


@pytest.fixture()
def bearish_surface() -> dict[str, float]:
    """Surface where puts are richer than calls (bearish sentiment)."""
    return {
        "put_25d": 0.30,
        "call_25d": 0.22,
        "atm": 0.24,
        "put_10d": 0.38,
        "call_10d": 0.19,
        "30d": 0.24,
        "60d": 0.26,
        "90d": 0.28,
    }


@pytest.fixture()
def flat_surface() -> dict[str, float]:
    """All IVs equal — no skew."""
    return {
        "put_25d": 0.25,
        "call_25d": 0.25,
        "atm": 0.25,
        "put_10d": 0.25,
        "call_10d": 0.25,
        "30d": 0.25,
        "60d": 0.25,
        "90d": 0.25,
    }


@pytest.fixture()
def history_df() -> pd.DataFrame:
    """63 days of synthetic skew history, mean ~0.06, std ~0.02."""
    rng = np.random.default_rng(42)
    skews = rng.normal(loc=0.06, scale=0.02, size=63)
    return pd.DataFrame({"put_call_skew": skews})


# ---------------------------------------------------------------------------
# IVSkewConfig
# ---------------------------------------------------------------------------


class TestIVSkewConfig:
    def test_defaults(self):
        cfg = IVSkewConfig()
        assert cfg.delta_puts == (0.25, 0.10)
        assert cfg.delta_calls == (0.25, 0.10)
        assert cfg.term_tenors == (30, 60, 90)
        assert cfg.z_score_lookback == 63
        assert len(cfg.composite_weights) == 4
        assert abs(sum(cfg.composite_weights) - 1.0) < 1e-9

    def test_custom_config(self):
        cfg = IVSkewConfig(
            delta_puts=(0.25,),
            term_tenors=(30, 90),
            z_score_lookback=21,
        )
        assert cfg.delta_puts == (0.25,)
        assert cfg.term_tenors == (30, 90)
        assert cfg.z_score_lookback == 21

    def test_frozen(self):
        cfg = IVSkewConfig()
        with pytest.raises(AttributeError):
            cfg.z_score_lookback = 30  # type: ignore[misc]


# ---------------------------------------------------------------------------
# put_call_skew
# ---------------------------------------------------------------------------


class TestPutCallSkew:
    def test_bearish_surface(self, analyzer: IVSkewAnalyzer):
        """Puts richer → positive skew."""
        result = analyzer.put_call_skew(0.30, 0.22)
        assert result == pytest.approx(0.08, abs=1e-9)

    def test_bullish_surface(self, analyzer: IVSkewAnalyzer):
        """Calls richer → negative skew."""
        result = analyzer.put_call_skew(0.20, 0.28)
        assert result == pytest.approx(-0.08, abs=1e-9)

    def test_flat_skew(self, analyzer: IVSkewAnalyzer):
        result = analyzer.put_call_skew(0.25, 0.25)
        assert result == pytest.approx(0.0, abs=1e-9)

    def test_nan_put(self, analyzer: IVSkewAnalyzer):
        assert math.isnan(analyzer.put_call_skew(float("nan"), 0.25))

    def test_nan_call(self, analyzer: IVSkewAnalyzer):
        assert math.isnan(analyzer.put_call_skew(0.25, float("nan")))


# ---------------------------------------------------------------------------
# term_structure_slope
# ---------------------------------------------------------------------------


class TestTermStructureSlope:
    def test_contango(self, analyzer: IVSkewAnalyzer):
        """Longer tenor higher → positive slope (normal)."""
        ivs = {30: 0.20, 60: 0.23, 90: 0.26}
        result = analyzer.term_structure_slope(ivs)
        assert result == pytest.approx(0.06, abs=1e-9)

    def test_backwardation(self, analyzer: IVSkewAnalyzer):
        """Shorter tenor higher → negative slope (fear)."""
        ivs = {30: 0.30, 60: 0.26, 90: 0.22}
        result = analyzer.term_structure_slope(ivs)
        assert result == pytest.approx(-0.08, abs=1e-9)

    def test_flat_term(self, analyzer: IVSkewAnalyzer):
        ivs = {30: 0.25, 60: 0.25, 90: 0.25}
        result = analyzer.term_structure_slope(ivs)
        assert result == pytest.approx(0.0, abs=1e-9)

    def test_single_tenor(self, analyzer: IVSkewAnalyzer):
        """Need at least 2 tenors."""
        ivs = {30: 0.25}
        assert math.isnan(analyzer.term_structure_slope(ivs))

    def test_all_nan(self, analyzer: IVSkewAnalyzer):
        ivs = {30: float("nan"), 60: float("nan")}
        assert math.isnan(analyzer.term_structure_slope(ivs))


# ---------------------------------------------------------------------------
# butterfly_spread
# ---------------------------------------------------------------------------


class TestButterflySpread:
    def test_fat_tails(self, analyzer: IVSkewAnalyzer):
        """Wing avg > ATM → positive butterfly (kurtosis premium)."""
        result = analyzer.butterfly_spread(0.28, 0.24)
        assert result == pytest.approx(0.04, abs=1e-9)

    def test_thin_tails(self, analyzer: IVSkewAnalyzer):
        """Wing avg < ATM → negative butterfly."""
        result = analyzer.butterfly_spread(0.22, 0.24)
        assert result == pytest.approx(-0.02, abs=1e-9)

    def test_flat(self, analyzer: IVSkewAnalyzer):
        result = analyzer.butterfly_spread(0.25, 0.25)
        assert result == pytest.approx(0.0, abs=1e-9)

    def test_nan_wing(self, analyzer: IVSkewAnalyzer):
        assert math.isnan(analyzer.butterfly_spread(float("nan"), 0.25))

    def test_nan_atm(self, analyzer: IVSkewAnalyzer):
        assert math.isnan(analyzer.butterfly_spread(0.25, float("nan")))


# ---------------------------------------------------------------------------
# risk_reversal
# ---------------------------------------------------------------------------


class TestRiskReversal:
    def test_bullish(self, analyzer: IVSkewAnalyzer):
        """Calls richer → positive risk reversal."""
        result = analyzer.risk_reversal(0.28, 0.22)
        assert result == pytest.approx(0.06, abs=1e-9)

    def test_bearish(self, analyzer: IVSkewAnalyzer):
        """Puts richer → negative risk reversal."""
        result = analyzer.risk_reversal(0.20, 0.28)
        assert result == pytest.approx(-0.08, abs=1e-9)

    def test_opposite_of_skew(self, analyzer: IVSkewAnalyzer):
        """Risk reversal = -put_call_skew by construction."""
        put_iv, call_iv = 0.30, 0.22
        skew = analyzer.put_call_skew(put_iv, call_iv)
        rr = analyzer.risk_reversal(call_iv, put_iv)
        assert rr == pytest.approx(-skew, abs=1e-9)


# ---------------------------------------------------------------------------
# z_score
# ---------------------------------------------------------------------------


class TestZScore:
    def test_known_values(self, analyzer: IVSkewAnalyzer):
        """z-score of mean+2*std should be ~2.0."""
        hist = np.array([10.0, 12.0, 11.0, 13.0, 9.0])
        mean = float(np.mean(hist))
        std = float(np.std(hist, ddof=1))
        result = analyzer.z_score(mean + 2 * std, hist)
        assert result == pytest.approx(2.0, abs=1e-6)

    def test_at_mean(self, analyzer: IVSkewAnalyzer):
        hist = np.array([10.0, 12.0, 14.0])
        result = analyzer.z_score(12.0, hist)
        assert result == pytest.approx(0.0, abs=1e-6)

    def test_constant_history(self, analyzer: IVSkewAnalyzer):
        """Zero std → z-score = 0."""
        hist = np.array([5.0, 5.0, 5.0, 5.0])
        result = analyzer.z_score(10.0, hist)
        assert result == 0.0

    def test_too_few_observations(self, analyzer: IVSkewAnalyzer):
        """Fewer than 2 → z-score = 0."""
        result = analyzer.z_score(5.0, np.array([5.0]))
        assert result == 0.0

    def test_empty_history(self, analyzer: IVSkewAnalyzer):
        result = analyzer.z_score(5.0, np.array([]))
        assert result == 0.0


# ---------------------------------------------------------------------------
# compute (full pipeline)
# ---------------------------------------------------------------------------


class TestCompute:
    def test_bearish_surface_signals(
        self, analyzer: IVSkewAnalyzer, bearish_surface: dict[str, float]
    ):
        signal = analyzer.compute(bearish_surface)
        assert isinstance(signal, IVSkewSignal)
        # Puts richer → positive skew
        assert signal.put_call_skew > 0
        # Contango
        assert signal.term_slope > 0
        # Wings richer than ATM
        assert signal.butterfly > 0
        # Puts richer → negative risk reversal
        assert signal.risk_reversal < 0
        # No history → z-score is 0
        assert signal.skew_zscore == 0.0
        # Composite is finite
        assert math.isfinite(signal.composite_signal)

    def test_flat_surface_near_zero(
        self, analyzer: IVSkewAnalyzer, flat_surface: dict[str, float]
    ):
        signal = analyzer.compute(flat_surface)
        assert signal.put_call_skew == pytest.approx(0.0, abs=1e-9)
        assert signal.term_slope == pytest.approx(0.0, abs=1e-9)
        assert signal.butterfly == pytest.approx(0.0, abs=1e-9)
        assert signal.risk_reversal == pytest.approx(0.0, abs=1e-9)
        assert signal.composite_signal == pytest.approx(0.0, abs=1e-6)

    def test_with_history(
        self,
        analyzer: IVSkewAnalyzer,
        bearish_surface: dict[str, float],
        history_df: pd.DataFrame,
    ):
        signal = analyzer.compute(bearish_surface, history=history_df)
        # Skew of 0.08 vs history mean ~0.06, std ~0.02 → z ~ 1.0
        assert signal.skew_zscore != 0.0
        assert math.isfinite(signal.skew_zscore)

    def test_empty_surface(self, analyzer: IVSkewAnalyzer):
        signal = analyzer.compute({})
        assert math.isnan(signal.put_call_skew)
        assert math.isnan(signal.term_slope)
        assert math.isnan(signal.butterfly)
        assert math.isnan(signal.risk_reversal)

    def test_partial_surface(self, analyzer: IVSkewAnalyzer):
        """Only put/call 25D available — term and butterfly are NaN."""
        surface = {"put_25d": 0.30, "call_25d": 0.22}
        signal = analyzer.compute(surface)
        assert signal.put_call_skew == pytest.approx(0.08, abs=1e-9)
        assert signal.risk_reversal == pytest.approx(-0.08, abs=1e-9)
        assert math.isnan(signal.term_slope)
        assert math.isnan(signal.butterfly)

    def test_composite_is_finite(
        self, analyzer: IVSkewAnalyzer, bearish_surface: dict[str, float]
    ):
        signal = analyzer.compute(bearish_surface)
        assert math.isfinite(signal.composite_signal)

    def test_custom_config(self, bearish_surface: dict[str, float]):
        cfg = IVSkewConfig(
            z_score_lookback=10,
            composite_weights=(0.50, 0.20, 0.10, 0.20),
        )
        analyzer = IVSkewAnalyzer(config=cfg)
        signal = analyzer.compute(bearish_surface)
        assert math.isfinite(signal.composite_signal)

    def test_history_without_column(
        self, analyzer: IVSkewAnalyzer, bearish_surface: dict[str, float]
    ):
        """History DF without put_call_skew column → z-score stays 0."""
        bad_hist = pd.DataFrame({"other_col": [1.0, 2.0, 3.0]})
        signal = analyzer.compute(bearish_surface, history=bad_hist)
        assert signal.skew_zscore == 0.0

    def test_history_all_nan(
        self, analyzer: IVSkewAnalyzer, bearish_surface: dict[str, float]
    ):
        """History with all-NaN put_call_skew → z-score stays 0."""
        nan_hist = pd.DataFrame(
            {"put_call_skew": [float("nan")] * 10}
        )
        signal = analyzer.compute(bearish_surface, history=nan_hist)
        assert signal.skew_zscore == 0.0

    def test_composite_all_nan(self, analyzer: IVSkewAnalyzer):
        """Empty surface → composite is NaN (all components missing)."""
        signal = analyzer.compute({})
        assert math.isnan(signal.composite_signal)
