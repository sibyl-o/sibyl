"""Tests for equities macro feature calculator."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.macro_features import (
    ROC_SERIES,
    MacroFeatureCalculator,
    MacroFeatureConfig,
    MacroFeatureSet,
)

# -- helpers ---------------------------------------------------------------


def _make_series(
    values: list[float],
    start: str = "2024-01-02",
    freq: str = "B",
) -> pd.DataFrame:
    """Create a minimal FRED-style DataFrame with timestamp + value."""
    dates = pd.date_range(start, periods=len(values), freq=freq, tz="UTC")
    return pd.DataFrame({"timestamp": dates, "value": values})


def _make_macro_data(
    n: int = 300,
    base_value: float = 4.0,
    seed: int = 42,
) -> dict[str, pd.DataFrame]:
    """Generate synthetic macro_data dict for all ROC_SERIES."""
    rng = np.random.default_rng(seed)
    data: dict[str, pd.DataFrame] = {}
    dates = pd.date_range("2023-01-03", periods=n, freq="B", tz="UTC")
    for sid in ROC_SERIES:
        vals = base_value + np.cumsum(rng.normal(0, 0.05, n))
        data[sid] = pd.DataFrame({"timestamp": dates, "value": vals})
    return data


# -- config defaults -------------------------------------------------------


class TestMacroFeatureConfig:
    def test_default_windows(self):
        cfg = MacroFeatureConfig()
        assert cfg.rate_change_windows == (5, 21, 63)

    def test_default_z_score_lookback(self):
        cfg = MacroFeatureConfig()
        assert cfg.z_score_lookback == 252

    def test_default_regime_threshold(self):
        cfg = MacroFeatureConfig()
        assert cfg.regime_threshold == 1.5

    def test_frozen(self):
        cfg = MacroFeatureConfig()
        with pytest.raises(AttributeError):
            cfg.regime_threshold = 2.0  # type: ignore[misc]


# -- rate_of_change --------------------------------------------------------


class TestRateOfChange:
    def test_basic_increase(self):
        # 100 -> 110 over 5 steps: roc = (110 - 100) / 100 = 0.1
        vals = [100.0, 102.0, 104.0, 106.0, 108.0, 110.0]
        df = _make_series(vals)
        calc = MacroFeatureCalculator()
        assert calc.rate_of_change(df, 5) == pytest.approx(0.1)

    def test_decrease(self):
        vals = [100.0, 98.0, 96.0, 94.0, 92.0, 90.0]
        df = _make_series(vals)
        calc = MacroFeatureCalculator()
        assert calc.rate_of_change(df, 5) == pytest.approx(-0.1)

    def test_negative_prior(self):
        # prior = -50, current = -40: roc = (-40 - (-50)) / abs(-50) = 0.2
        vals = [-50.0, -48.0, -46.0, -44.0, -42.0, -40.0]
        df = _make_series(vals)
        calc = MacroFeatureCalculator()
        assert calc.rate_of_change(df, 5) == pytest.approx(0.2)

    def test_zero_prior_returns_none(self):
        vals = [0.0, 1.0, 2.0, 3.0, 4.0, 5.0]
        df = _make_series(vals)
        calc = MacroFeatureCalculator()
        assert calc.rate_of_change(df, 5) is None

    def test_insufficient_data_returns_none(self):
        vals = [100.0, 110.0]
        df = _make_series(vals)
        calc = MacroFeatureCalculator()
        assert calc.rate_of_change(df, 5) is None

    def test_window_21(self):
        vals = list(range(1, 25))  # 1..24, 24 points
        df = _make_series([float(v) for v in vals])
        calc = MacroFeatureCalculator()
        # prior = vals[24-21-1] = vals[2] = 3.0, current = 24.0
        roc = calc.rate_of_change(df, 21)
        assert roc == pytest.approx((24.0 - 3.0) / 3.0)

    def test_as_of_filters(self):
        vals = [100.0, 102.0, 104.0, 106.0, 108.0, 110.0, 200.0]
        df = _make_series(vals, start="2024-01-02")
        calc = MacroFeatureCalculator()
        # as_of before last point should exclude it
        as_of = pd.Timestamp("2024-01-08", tz="UTC")  # 5th business day
        roc = calc.rate_of_change(df, 4, as_of=as_of)
        # points up to Jan 8: 100, 102, 104, 106, 108 (5 points)
        # roc(4) = (108 - 100) / 100 = 0.08
        assert roc == pytest.approx(0.08)


# -- yield_curve_slope -----------------------------------------------------


class TestYieldCurveSlope:
    def test_normal_curve(self):
        dgs10 = _make_series([4.5])
        dgs2 = _make_series([3.8])
        calc = MacroFeatureCalculator()
        assert calc.yield_curve_slope(dgs10, dgs2) == pytest.approx(0.7)

    def test_inverted_curve(self):
        dgs10 = _make_series([3.5])
        dgs2 = _make_series([4.2])
        calc = MacroFeatureCalculator()
        assert calc.yield_curve_slope(dgs10, dgs2) == pytest.approx(-0.7)

    def test_flat_curve(self):
        dgs10 = _make_series([4.0])
        dgs2 = _make_series([4.0])
        calc = MacroFeatureCalculator()
        assert calc.yield_curve_slope(dgs10, dgs2) == pytest.approx(0.0)

    def test_empty_dgs10_returns_none(self):
        calc = MacroFeatureCalculator()
        assert calc.yield_curve_slope(pd.DataFrame(), _make_series([4.0])) is None

    def test_empty_dgs2_returns_none(self):
        calc = MacroFeatureCalculator()
        assert calc.yield_curve_slope(_make_series([4.0]), pd.DataFrame()) is None


# -- credit_spread ---------------------------------------------------------


class TestCreditSpread:
    def test_positive_spread(self):
        hy = _make_series([5.5])
        treasury = _make_series([4.0])
        calc = MacroFeatureCalculator()
        assert calc.credit_spread(hy, treasury) == pytest.approx(1.5)

    def test_empty_hy_returns_none(self):
        calc = MacroFeatureCalculator()
        assert calc.credit_spread(pd.DataFrame(), _make_series([4.0])) is None


# -- regime_indicator ------------------------------------------------------


class TestRegimeIndicator:
    def test_stress(self):
        # value far above mean -> stress
        history = np.array([1.0, 1.1, 0.9, 1.0, 1.05, 0.95] * 20)
        calc = MacroFeatureCalculator()
        assert calc.regime_indicator(5.0, history) == "stress"

    def test_expansion(self):
        history = np.array([1.0, 1.1, 0.9, 1.0, 1.05, 0.95] * 20)
        calc = MacroFeatureCalculator()
        assert calc.regime_indicator(-3.0, history) == "expansion"

    def test_normal(self):
        history = np.array([1.0, 1.1, 0.9, 1.0, 1.05, 0.95] * 20)
        calc = MacroFeatureCalculator()
        assert calc.regime_indicator(1.0, history) == "normal"

    def test_single_element_returns_normal(self):
        calc = MacroFeatureCalculator()
        assert calc.regime_indicator(5.0, np.array([1.0])) == "normal"

    def test_zero_std_returns_normal(self):
        calc = MacroFeatureCalculator()
        assert calc.regime_indicator(5.0, np.array([3.0, 3.0, 3.0])) == "normal"

    def test_nan_in_history_ignored(self):
        history = np.array([1.0, np.nan, 1.1, 0.9, np.nan, 1.0, 1.05] * 10)
        calc = MacroFeatureCalculator()
        # value near mean -> normal
        assert calc.regime_indicator(1.0, history) == "normal"

    def test_custom_threshold(self):
        cfg = MacroFeatureConfig(regime_threshold=0.5)
        calc = MacroFeatureCalculator(config=cfg)
        history = np.array([1.0, 1.1, 0.9, 1.0, 1.05, 0.95] * 20)
        # With lower threshold, moderate deviation triggers stress
        assert calc.regime_indicator(1.15, history) == "stress"


# -- compute (integration) ------------------------------------------------


class TestCompute:
    def test_full_compute(self):
        data = _make_macro_data(n=300)
        calc = MacroFeatureCalculator()
        result = calc.compute(data, as_of_date="2024-03-18")
        assert isinstance(result, MacroFeatureSet)
        assert result.n_valid > 0
        # Should have ROC features for multiple series x windows
        roc_keys = [k for k in result.features if "_roc_" in k]
        assert len(roc_keys) > 10
        # Should have yield curve slope and credit spread
        assert "yield_curve_slope" in result.features
        assert "credit_spread" in result.features
        # Regime flags
        assert "yield_curve" in result.regime_flags
        assert result.regime_flags["yield_curve"] in ("stress", "normal", "expansion")

    def test_staleness_populated(self):
        data = _make_macro_data(n=100)
        calc = MacroFeatureCalculator()
        result = calc.compute(data, as_of_date="2023-10-01")
        # All series present should have staleness
        assert len(result.staleness_days) > 0
        for days in result.staleness_days.values():
            assert days >= 0

    def test_empty_macro_data(self):
        calc = MacroFeatureCalculator()
        result = calc.compute({}, as_of_date="2024-06-01")
        assert result.n_valid == 0
        assert result.features == {}
        assert result.regime_flags == {}

    def test_all_nan_series(self):
        df = pd.DataFrame(
            {
                "timestamp": pd.date_range("2024-01-02", periods=5, freq="B", tz="UTC"),
                "value": [np.nan, np.nan, np.nan, np.nan, np.nan],
            }
        )
        # MacroDataProvider drops NaN rows, so simulate that
        df = df.dropna(subset=["value"])
        calc = MacroFeatureCalculator()
        result = calc.compute({"DGS10": df}, as_of_date="2024-01-08")
        # Empty after dropna -> no features
        assert result.n_valid == 0


# -- compute_all_roc -------------------------------------------------------


class TestComputeAllRoc:
    def test_keys_format(self):
        data = _make_macro_data(n=100)
        calc = MacroFeatureCalculator()
        roc = calc.compute_all_roc(data, as_of_date="2023-06-15")
        for key in roc:
            parts = key.rsplit("_roc_", 1)
            assert len(parts) == 2
            assert parts[0] in ROC_SERIES
            assert int(parts[1]) in (5, 21, 63)

    def test_missing_series_skipped(self):
        data = {"DGS10": _make_series(list(range(1, 101)))}
        calc = MacroFeatureCalculator()
        roc = calc.compute_all_roc(data, as_of_date="2024-06-01")
        # Only DGS10 keys
        for key in roc:
            assert key.startswith("DGS10_roc_")
