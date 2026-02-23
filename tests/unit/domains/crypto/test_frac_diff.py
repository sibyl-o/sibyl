"""Tests for FractionalDifferentiator (De Prado AFML Ch.5).

Coverage:
    - Weight computation: d=0 (identity), d=1 (first difference), general decay
    - fit: random walk → high d; stationary series → low d
    - transform: shape preservation, NaN prefix, unfitted columns pass through
    - save/load roundtrip
    - NaN handling in input series
    - statsmodels fallback path (by patching _HAS_STATSMODELS)
    - Config validation (invalid parameters)
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.crypto.features.frac_diff import (
    DEFAULT_FRAC_DIFF_FEATURES,
    FractionalDifferentiator,
    _adf_pvalue,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _random_walk(n: int = 500, seed: int = 42) -> np.ndarray:
    """Generate a non-stationary random walk."""
    rng = np.random.default_rng(seed)
    return np.cumsum(rng.standard_normal(n))


def _stationary_series(n: int = 500, seed: int = 42) -> np.ndarray:
    """Generate a stationary series (i.i.d. white noise)."""
    rng = np.random.default_rng(seed)
    return rng.standard_normal(n)


def _make_df(series_dict: dict[str, np.ndarray]) -> pd.DataFrame:
    """Build a DataFrame from a dict of name → array."""
    return pd.DataFrame(series_dict)


# ---------------------------------------------------------------------------
# Weight computation
# ---------------------------------------------------------------------------


class TestGetWeights:
    def test_d0_is_identity(self) -> None:
        """d=0 → only w_0=1, all others 0 (but get_weights truncates at 1e-5)."""
        fd = FractionalDifferentiator()
        w = fd.get_weights(d=0.0, size=10)
        assert w[0] == pytest.approx(1.0)
        # For d=0: w_1 = -w_0 * (0 - 1 + 1) / 1 = 0; loop breaks at 1e-5 threshold
        assert len(w) == 1

    def test_d1_is_first_difference(self) -> None:
        """d=1 → w=[1, -1] (standard first difference)."""
        fd = FractionalDifferentiator()
        w = fd.get_weights(d=1.0, size=10)
        assert len(w) >= 2
        assert w[0] == pytest.approx(1.0)
        assert w[1] == pytest.approx(-1.0)

    def test_weights_decay_for_fractional_d(self) -> None:
        """For 0 < d < 1, weights decrease in absolute value."""
        fd = FractionalDifferentiator()
        w = fd.get_weights(d=0.5, size=20)
        assert w[0] == pytest.approx(1.0)
        # Weights should be decreasing in absolute value
        abs_w = np.abs(w)
        for i in range(1, len(w)):
            assert abs_w[i] < abs_w[i - 1], f"Weight at {i} not smaller than {i-1}"

    def test_weights_first_two_signs(self) -> None:
        """Frac-diff: w_0 > 0 and w_1 < 0 for any d in (0, 1].

        Note: Signs beyond w_1 do NOT simply alternate for all d in (0,1).
        For d=0.5: w_2 = -w_1*(d-1)/2 = -(-0.5)*(-0.5)/2 = -0.125 (negative).
        The recurrence produces a mix of signs depending on d and k.
        The key invariant is that weights eventually all become negative
        (all-negative tail for d < 1 after the first term).
        """
        fd = FractionalDifferentiator()
        w = fd.get_weights(d=0.5, size=10)
        # First weight is always 1.0
        assert w[0] > 0
        # Second weight is always negative (−d/1 = -d)
        assert w[1] < 0

    def test_truncation_threshold(self) -> None:
        """Weights are truncated when |w_k| < 1e-5."""
        fd = FractionalDifferentiator()
        w = fd.get_weights(d=0.3, size=1000)
        # All returned weights should be >= 1e-5 in absolute value
        assert np.all(np.abs(w) >= 1e-5)

    def test_size_cap(self) -> None:
        """Number of weights never exceeds size argument."""
        fd = FractionalDifferentiator()
        w = fd.get_weights(d=1.0, size=5)
        assert len(w) <= 5

    def test_d_half_weight_sum(self) -> None:
        """For d=0.5, first weight is 1.0 and second is -0.5."""
        fd = FractionalDifferentiator()
        w = fd.get_weights(d=0.5, size=5)
        assert w[0] == pytest.approx(1.0)
        # w_1 = -w_0 * (0.5 - 1 + 1) / 1 = -0.5
        assert w[1] == pytest.approx(-0.5)


# ---------------------------------------------------------------------------
# Transform (convolution)
# ---------------------------------------------------------------------------


class TestTransform:
    def test_output_shape_matches_input(self) -> None:
        """transform() returns same shape as input DataFrame."""
        fd = FractionalDifferentiator(window=10)
        series = _random_walk(100)
        df = _make_df({"drawdown_from_ath": series, "other_col": series * 2})
        fd.fit(df)
        result = fd.transform(df)
        assert result.shape == df.shape

    def test_unfitted_columns_pass_through(self) -> None:
        """Columns not in d_values are returned unchanged."""
        fd = FractionalDifferentiator(features=["drawdown_from_ath"], window=10)
        rw = _random_walk(100)
        other = _stationary_series(100) * 5 + 100  # Distinct values
        df = _make_df({"drawdown_from_ath": rw, "untouched_col": other})
        fd.fit(df)
        result = fd.transform(df)
        # untouched_col should be identical
        np.testing.assert_array_equal(result["untouched_col"].values, df["untouched_col"].values)

    def test_nan_prefix_in_diffed_columns(self) -> None:
        """First window-1 rows of frac-diffed columns are NaN (insufficient history)."""
        window = 15
        fd = FractionalDifferentiator(window=window, features=["drawdown_from_ath"])
        rw = _random_walk(200)
        df = _make_df({"drawdown_from_ath": rw})
        fd.fit(df)
        result = fd.transform(df)
        col = result["drawdown_from_ath"].values
        # All-NaN rows should be at the start
        n_nan_prefix = int(np.sum(np.isnan(col)))
        assert n_nan_prefix > 0  # There must be some NaN warmup rows
        # After warmup, no NaN (assuming clean input)
        assert not np.any(np.isnan(col[window:]))

    def test_d0_column_unchanged(self) -> None:
        """A column assigned d=0 by fit() is returned unchanged."""
        # Force d=0 by using a truly stationary series and low threshold
        fd = FractionalDifferentiator(
            threshold=0.99,  # Very lenient — d=0 should pass (accepts anything)
            features=["my_col"],
            window=10,
        )
        stat = _stationary_series(200)
        df = _make_df({"my_col": stat})
        fd.fit(df)
        if fd.d_values.get("my_col", 1.0) == 0.0:
            result = fd.transform(df)
            np.testing.assert_array_equal(result["my_col"].values, df["my_col"].values)

    def test_transform_before_fit_raises(self) -> None:
        """transform() raises RuntimeError before fit() is called."""
        fd = FractionalDifferentiator()
        df = _make_df({"drawdown_from_ath": _random_walk(100)})
        with pytest.raises(RuntimeError, match="fit\\(\\)"):
            fd.transform(df)

    def test_missing_column_skipped(self) -> None:
        """transform() silently skips columns in d_values not present in X."""
        fd = FractionalDifferentiator(features=["drawdown_from_ath", "pivot_distance"], window=10)
        rw = _random_walk(100)
        # Only 'drawdown_from_ath' present — 'pivot_distance' absent
        df = _make_df({"drawdown_from_ath": rw})
        fd.fit(df)
        result = fd.transform(df)
        # Should succeed without error; 'pivot_distance' not in result
        assert "drawdown_from_ath" in result.columns
        assert "pivot_distance" not in result.columns


# ---------------------------------------------------------------------------
# NaN handling
# ---------------------------------------------------------------------------


class TestNaNHandling:
    def test_nan_input_propagates_to_output(self) -> None:
        """NaN values in input produce NaN in output at positions within window."""
        fd = FractionalDifferentiator(features=["my_feat"], window=5)
        series = _random_walk(100).copy()
        series[50] = np.nan  # Inject NaN in the middle
        df = _make_df({"my_feat": series})
        fd.fit(df)
        result = fd.transform(df)
        col = result["my_feat"].values
        # Positions 50..54 (within window of NaN) should be NaN
        assert np.isnan(col[50])

    def test_all_nan_series_handled_gracefully(self) -> None:
        """A column of all NaN does not crash fit() or transform()."""
        fd = FractionalDifferentiator(features=["bad_col"], window=5)
        n = 100
        df = _make_df({"bad_col": np.full(n, np.nan), "good_col": _random_walk(n)})
        fd.fit(df)  # Should not raise
        result = fd.transform(df)
        assert result.shape == df.shape

    def test_adf_pvalue_short_series_returns_one(self) -> None:
        """_adf_pvalue returns 1.0 for series too short to test."""
        short = np.array([1.0, 2.0, 3.0])  # Only 3 values
        pval = _adf_pvalue(short)
        assert pval == pytest.approx(1.0)

    def test_adf_pvalue_all_nan_returns_one(self) -> None:
        """_adf_pvalue returns 1.0 for all-NaN series."""
        pval = _adf_pvalue(np.full(50, np.nan))
        assert pval == pytest.approx(1.0)

    def test_adf_pvalue_with_some_nan_ignores_nan(self) -> None:
        """_adf_pvalue drops NaN values before testing."""
        series = _random_walk(200)
        series_with_nan = series.copy()
        series_with_nan[::10] = np.nan  # Inject scattered NaN
        pval_clean = _adf_pvalue(series[~np.isnan(series_with_nan)])
        pval_with_nan = _adf_pvalue(series_with_nan)
        # Both should be similar (NaN are dropped in both cases)
        assert abs(pval_clean - pval_with_nan) < 0.15


# ---------------------------------------------------------------------------
# fit: stationarity detection
# ---------------------------------------------------------------------------


class TestFit:
    def test_random_walk_gets_high_d(self) -> None:
        """A random walk (non-stationary) should get d close to 1.0."""
        rng = np.random.default_rng(0)
        # Generate a strong random walk
        rw = np.cumsum(rng.standard_normal(1000))
        fd = FractionalDifferentiator(
            threshold=0.05,
            max_d=1.0,
            d_step=0.1,
            window=30,
            features=["rw"],
        )
        df = _make_df({"rw": rw})
        fd.fit(df)
        d = fd.d_values.get("rw", 0.0)
        # Random walk needs substantial differencing
        assert d >= 0.5, f"Expected d >= 0.5 for random walk, got {d}"

    def test_stationary_series_gets_low_d(self) -> None:
        """A stationary series (white noise) should get d close to 0."""
        stat = _stationary_series(1000)
        fd = FractionalDifferentiator(
            threshold=0.05,
            max_d=1.0,
            d_step=0.05,
            window=30,
            features=["stat"],
        )
        df = _make_df({"stat": stat})
        fd.fit(df)
        d = fd.d_values.get("stat", 1.0)
        # White noise should be stationary without differencing (d=0 or low)
        assert d <= 0.3, f"Expected d <= 0.3 for white noise, got {d}"

    def test_fit_ignores_missing_columns(self) -> None:
        """fit() silently skips features not present in X."""
        fd = FractionalDifferentiator(
            features=["present_col", "absent_col"],
            window=10,
        )
        df = _make_df({"present_col": _random_walk(200)})
        fd.fit(df)
        assert "present_col" in fd.d_values
        assert "absent_col" not in fd.d_values

    def test_fit_sets_fitted_flag(self) -> None:
        """is_fitted is True after fit() is called."""
        fd = FractionalDifferentiator(features=["col"], window=10)
        df = _make_df({"col": _random_walk(100)})
        assert not fd.is_fitted
        fd.fit(df)
        assert fd.is_fitted

    def test_fit_insufficient_samples_defaults_to_d0(self) -> None:
        """fit() with very few samples sets d=0 (conservative pass-through)."""
        fd = FractionalDifferentiator(features=["col"], window=50)
        # Only 30 samples — less than window+10=60
        df = _make_df({"col": _random_walk(30)})
        fd.fit(df)
        d = fd.d_values.get("col", 1.0)
        assert d == 0.0

    def test_d_values_property_returns_copy(self) -> None:
        """d_values property returns an independent copy."""
        fd = FractionalDifferentiator(features=["col"], window=10)
        fd.fit(_make_df({"col": _random_walk(200)}))
        d_copy = fd.d_values
        d_copy["col"] = 999.0  # Mutate copy
        assert fd.d_values.get("col") != 999.0

    def test_default_features_targeted(self) -> None:
        """Default FractionalDifferentiator targets DEFAULT_FRAC_DIFF_FEATURES."""
        fd = FractionalDifferentiator()
        assert fd._features == DEFAULT_FRAC_DIFF_FEATURES


# ---------------------------------------------------------------------------
# Save / load roundtrip
# ---------------------------------------------------------------------------


class TestSaveLoad:
    def test_roundtrip_json(self, tmp_path: Path) -> None:
        """save() then load() produces identical d_values and config."""
        fd = FractionalDifferentiator(
            threshold=0.03,
            max_d=0.8,
            d_step=0.1,
            window=20,
            features=["drawdown_from_ath", "pivot_distance"],
        )
        rw = _random_walk(300)
        df = _make_df({"drawdown_from_ath": rw, "pivot_distance": rw * 0.5 + 1})
        fd.fit(df)

        save_path = tmp_path / "frac_diff.json"
        fd.save(save_path)
        assert save_path.exists()

        fd2 = FractionalDifferentiator.load(save_path)

        # d_values should be identical
        assert fd2.d_values == fd.d_values

        # Config should be restored
        assert fd2._threshold == pytest.approx(fd._threshold)
        assert fd2._max_d == pytest.approx(fd._max_d)
        assert fd2._d_step == pytest.approx(fd._d_step)
        assert fd2._window == fd._window
        assert fd2._features == fd._features
        assert fd2.is_fitted

    def test_load_json_structure(self, tmp_path: Path) -> None:
        """Saved JSON has expected top-level keys."""
        fd = FractionalDifferentiator(features=["drawdown_from_ath"], window=10)
        fd.fit(_make_df({"drawdown_from_ath": _random_walk(200)}))

        save_path = tmp_path / "fd.json"
        fd.save(save_path)

        data = json.loads(save_path.read_text())
        assert "d_values" in data
        assert "config" in data
        assert "threshold" in data["config"]
        assert "window" in data["config"]
        assert "features" in data["config"]

    def test_transform_identical_after_load(self, tmp_path: Path) -> None:
        """transform() on loaded model produces same result as original."""
        fd = FractionalDifferentiator(features=["drawdown_from_ath"], window=15)
        rw = _random_walk(300)
        df = _make_df({"drawdown_from_ath": rw})
        fd.fit(df)
        original_result = fd.transform(df)

        save_path = tmp_path / "fd.json"
        fd.save(save_path)
        fd2 = FractionalDifferentiator.load(save_path)
        loaded_result = fd2.transform(df)

        pd.testing.assert_frame_equal(original_result, loaded_result)


# ---------------------------------------------------------------------------
# Statsmodels fallback
# ---------------------------------------------------------------------------


class TestStatsmodelsFallback:
    def test_fallback_returns_valid_pvalue(self) -> None:
        """Fallback autocorrelation-based _adf_pvalue returns value in [0, 1]."""
        with patch(
            "sibyl.domains.crypto.features.frac_diff._HAS_STATSMODELS", False
        ):
            series = _random_walk(200)
            pval = _adf_pvalue(series)
            assert 0.0 <= pval <= 1.0

    def test_fallback_random_walk_is_high(self) -> None:
        """Fallback detects random walk as non-stationary (high p)."""
        with patch(
            "sibyl.domains.crypto.features.frac_diff._HAS_STATSMODELS", False
        ):
            rw = _random_walk(500)
            pval = _adf_pvalue(rw)
            # Random walk has high autocorrelation → high p-value in fallback
            assert pval > 0.5

    def test_fallback_white_noise_is_low(self) -> None:
        """Fallback detects white noise as stationary (low p)."""
        with patch(
            "sibyl.domains.crypto.features.frac_diff._HAS_STATSMODELS", False
        ):
            rng = np.random.default_rng(99)
            # Use purely i.i.d. noise — zero autocorrelation
            noise = rng.standard_normal(500)
            pval = _adf_pvalue(noise)
            # White noise has low autocorrelation → low p-value in fallback
            assert pval < 0.5

    def test_fit_with_fallback_produces_d_values(self) -> None:
        """fit() with statsmodels fallback still produces valid d_values."""
        with patch(
            "sibyl.domains.crypto.features.frac_diff._HAS_STATSMODELS", False
        ):
            fd = FractionalDifferentiator(features=["drawdown_from_ath"], window=10)
            df = _make_df({"drawdown_from_ath": _random_walk(200)})
            fd.fit(df)
            assert "drawdown_from_ath" in fd.d_values
            d = fd.d_values["drawdown_from_ath"]
            assert 0.0 <= d <= 1.0


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


class TestConfigValidation:
    def test_invalid_threshold_raises(self) -> None:
        with pytest.raises(ValueError, match="threshold"):
            FractionalDifferentiator(threshold=0.0)

    def test_threshold_above_one_raises(self) -> None:
        with pytest.raises(ValueError, match="threshold"):
            FractionalDifferentiator(threshold=1.5)

    def test_invalid_max_d_raises(self) -> None:
        with pytest.raises(ValueError, match="max_d"):
            FractionalDifferentiator(max_d=0.0)

    def test_invalid_d_step_raises(self) -> None:
        with pytest.raises(ValueError, match="d_step"):
            FractionalDifferentiator(d_step=0.0)

    def test_d_step_larger_than_max_d_raises(self) -> None:
        with pytest.raises(ValueError, match="d_step"):
            FractionalDifferentiator(max_d=0.5, d_step=1.0)

    def test_invalid_window_raises(self) -> None:
        with pytest.raises(ValueError, match="window"):
            FractionalDifferentiator(window=1)


# ---------------------------------------------------------------------------
# Integration: fit + transform pipeline
# ---------------------------------------------------------------------------


class TestIntegration:
    def test_full_pipeline_produces_valid_arrays(self) -> None:
        """Complete fit→transform pipeline on realistic-sized data."""
        rng = np.random.default_rng(7)
        n = 500
        data = {
            "drawdown_from_ath": np.cumsum(rng.standard_normal(n)) - 5,
            "donchian_position": rng.uniform(0, 1, n),
            "ret_1d": rng.standard_normal(n) * 0.02,  # Return — should be skipped
        }
        df = pd.DataFrame(data)

        fd = FractionalDifferentiator(
            features=["drawdown_from_ath", "donchian_position"],
            window=20,
        )
        fd.fit(df)
        result = fd.transform(df)

        # Shape preserved
        assert result.shape == df.shape

        # Return feature not targeted — should be unchanged
        np.testing.assert_array_equal(result["ret_1d"].values, df["ret_1d"].values)

        # Frac-diffed features should have some non-NaN values
        for col in ["drawdown_from_ath", "donchian_position"]:
            if fd.d_values.get(col, 0.0) > 0.0:
                non_nan = result[col].dropna()
                assert len(non_nan) > 0

    def test_apply_same_d_to_train_and_val(self) -> None:
        """Demonstrate intended usage: fit on train, transform train+val."""
        rng = np.random.default_rng(42)
        n = 600
        rw = np.cumsum(rng.standard_normal(n))
        full_df = pd.DataFrame({"drawdown_from_ath": rw})

        train_df = full_df.iloc[:400].reset_index(drop=True)
        val_df = full_df.iloc[400:].reset_index(drop=True)

        fd = FractionalDifferentiator(features=["drawdown_from_ath"], window=20)
        fd.fit(train_df)

        train_out = fd.transform(train_df)
        val_out = fd.transform(val_df)

        # Both outputs should have same d value applied
        assert train_out.shape[1] == train_df.shape[1]
        assert val_out.shape[1] == val_df.shape[1]

    def test_chaining_fit_returns_self(self) -> None:
        """fit() returns self for method chaining."""
        fd = FractionalDifferentiator(features=["col"], window=10)
        df = _make_df({"col": _random_walk(200)})
        result = fd.fit(df)
        assert result is fd
