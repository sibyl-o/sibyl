"""Tests for time series imputation engine."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.shared.ts_imputation import (
    ImputationConfig,
    ImputationResult,
    TimeSeriesImputer,
)

# ------------------------------------------------------------------
# Config defaults
# ------------------------------------------------------------------


class TestImputationConfig:
    def test_defaults(self):
        cfg = ImputationConfig()
        assert cfg.method == "adaptive"
        assert cfg.max_gap == 5
        assert cfg.seasonal_period is None
        assert cfg.interpolation_method == "cubic"
        assert cfg.market_hours_only is True

    def test_frozen(self):
        cfg = ImputationConfig()
        with pytest.raises(AttributeError):
            cfg.method = "ffill"  # type: ignore[misc]

    def test_custom(self):
        cfg = ImputationConfig(method="ffill", max_gap=10, seasonal_period=7)
        assert cfg.method == "ffill"
        assert cfg.max_gap == 10
        assert cfg.seasonal_period == 7


# ------------------------------------------------------------------
# Forward fill
# ------------------------------------------------------------------


class TestForwardFill:
    def test_basic(self):
        imputer = TimeSeriesImputer()
        data = np.array([1.0, np.nan, np.nan, 4.0])
        result = imputer.forward_fill(data)
        np.testing.assert_array_equal(result, [1.0, 1.0, 1.0, 4.0])

    def test_leading_nan_stays(self):
        imputer = TimeSeriesImputer()
        data = np.array([np.nan, np.nan, 3.0, np.nan])
        result = imputer.forward_fill(data)
        assert np.isnan(result[0])
        assert np.isnan(result[1])
        assert result[2] == 3.0
        assert result[3] == 3.0

    def test_no_nan(self):
        imputer = TimeSeriesImputer()
        data = np.array([1.0, 2.0, 3.0])
        result = imputer.forward_fill(data)
        np.testing.assert_array_equal(result, [1.0, 2.0, 3.0])

    def test_does_not_mutate_input(self):
        imputer = TimeSeriesImputer()
        data = np.array([1.0, np.nan, 3.0])
        original = data.copy()
        imputer.forward_fill(data)
        np.testing.assert_array_equal(data, original)


# ------------------------------------------------------------------
# Interpolation
# ------------------------------------------------------------------


class TestInterpolation:
    def test_linear_exact_for_linear_data(self):
        imputer = TimeSeriesImputer()
        data = np.array([0.0, np.nan, np.nan, 3.0])
        result = imputer.interpolate(data, "linear")
        np.testing.assert_allclose(result, [0.0, 1.0, 2.0, 3.0])

    def test_cubic_interpolation(self):
        """Cubic should produce smooth results, not identical to linear."""
        imputer = TimeSeriesImputer()
        # Quadratic-ish data: cubic should handle better than linear
        data = np.array([0.0, np.nan, np.nan, np.nan, 16.0, np.nan, 36.0])
        result = imputer.interpolate(data, "cubic")
        assert not np.any(np.isnan(result))
        # Should fill gaps smoothly
        assert result[1] > 0.0
        assert result[2] > result[1]

    def test_linear_single_gap(self):
        imputer = TimeSeriesImputer()
        data = np.array([10.0, np.nan, 20.0])
        result = imputer.interpolate(data, "linear")
        np.testing.assert_allclose(result, [10.0, 15.0, 20.0])

    def test_too_few_valid_points(self):
        imputer = TimeSeriesImputer()
        data = np.array([np.nan, 5.0, np.nan])
        result = imputer.interpolate(data, "linear")
        # Only 1 valid point — can't interpolate
        assert result[1] == 5.0


# ------------------------------------------------------------------
# Seasonal decompose
# ------------------------------------------------------------------


class TestSeasonalDecompose:
    def test_known_period(self):
        imputer = TimeSeriesImputer()
        # Weekly pattern: constant values at each position (no trend)
        base = np.array([10.0, 12.0, 14.0, 16.0, 18.0, 20.0, 22.0])
        data = np.tile(base, 4).astype(float)  # 28 points
        # Remove some values
        data[7] = np.nan  # position 0 in period → should be ~10
        data[14] = np.nan  # position 0 in period → should be ~10
        result = imputer.seasonal_decompose(data, period=7)
        assert not np.isnan(result[7])
        assert not np.isnan(result[14])
        # Seasonal decompose reconstructs from trend + seasonal;
        # values should be within reasonable range of the pattern
        np.testing.assert_allclose(result[7], 10.0, atol=3.0)
        np.testing.assert_allclose(result[14], 10.0, atol=3.0)

    def test_period_one_falls_back(self):
        imputer = TimeSeriesImputer()
        data = np.array([1.0, np.nan, 3.0])
        result = imputer.seasonal_decompose(data, period=1)
        # period < 2 → falls back to linear
        np.testing.assert_allclose(result, [1.0, 2.0, 3.0])


# ------------------------------------------------------------------
# Adaptive impute
# ------------------------------------------------------------------


class TestAdaptiveImpute:
    def test_short_gap_uses_linear(self):
        imputer = TimeSeriesImputer(ImputationConfig(max_gap=5))
        data = np.array([0.0, np.nan, 2.0, 3.0, 4.0])
        result = imputer.adaptive_impute(data)
        np.testing.assert_allclose(result[1], 1.0, atol=0.5)

    def test_medium_gap_filled(self):
        imputer = TimeSeriesImputer(ImputationConfig(max_gap=5))
        data = np.array([0.0, np.nan, np.nan, np.nan, 4.0, 5.0, 6.0])
        result = imputer.adaptive_impute(data)
        assert not np.any(np.isnan(result[1:4]))

    def test_long_gap_forward_filled_then_reverted(self):
        """Gaps > max_gap should be reverted to NaN by impute()."""
        cfg = ImputationConfig(method="adaptive", max_gap=3)
        imputer = TimeSeriesImputer(cfg)
        data = np.array([1.0, np.nan, np.nan, np.nan, np.nan, np.nan, 7.0])
        result = imputer.impute(data)
        # 5 consecutive NaN > max_gap=3, should remain NaN
        assert np.all(np.isnan(result.data[1:6]))


# ------------------------------------------------------------------
# Gap detection
# ------------------------------------------------------------------


class TestDetectGaps:
    def test_finds_correct_ranges(self):
        imputer = TimeSeriesImputer()
        data = np.array([1.0, np.nan, np.nan, 3.0, np.nan, 5.0])
        gaps = imputer._detect_gaps(data)
        assert gaps == [(1, 3), (4, 5)]

    def test_trailing_gap(self):
        imputer = TimeSeriesImputer()
        data = np.array([1.0, 2.0, np.nan, np.nan])
        gaps = imputer._detect_gaps(data)
        assert gaps == [(2, 4)]

    def test_no_gaps(self):
        imputer = TimeSeriesImputer()
        data = np.array([1.0, 2.0, 3.0])
        gaps = imputer._detect_gaps(data)
        assert gaps == []

    def test_all_nan(self):
        imputer = TimeSeriesImputer()
        data = np.array([np.nan, np.nan, np.nan])
        gaps = imputer._detect_gaps(data)
        assert gaps == [(0, 3)]

    def test_accepts_bool_mask(self):
        imputer = TimeSeriesImputer()
        mask = np.array([False, True, True, False, True])
        gaps = imputer._detect_gaps(mask)
        assert gaps == [(1, 3), (4, 5)]

    def test_empty_array(self):
        imputer = TimeSeriesImputer()
        gaps = imputer._detect_gaps(np.array([]))
        assert gaps == []


# ------------------------------------------------------------------
# Full impute() integration
# ------------------------------------------------------------------


class TestImpute:
    def test_no_nan_returns_clean(self):
        imputer = TimeSeriesImputer()
        data = np.array([1.0, 2.0, 3.0, 4.0])
        result = imputer.impute(data)
        assert result.n_imputed == 0
        assert result.n_original == 4
        assert result.imputation_quality == 1.0
        assert result.method_used == "none"
        assert not result.mask.any()

    def test_max_gap_respected(self):
        cfg = ImputationConfig(method="ffill", max_gap=2)
        imputer = TimeSeriesImputer(cfg)
        data = np.array([1.0, np.nan, np.nan, np.nan, 5.0])
        result = imputer.impute(data)
        # Gap of 3 > max_gap=2 → remains NaN
        assert np.all(np.isnan(result.data[1:4]))
        assert result.n_imputed == 0

    def test_mask_marks_imputed(self):
        cfg = ImputationConfig(method="ffill", max_gap=5)
        imputer = TimeSeriesImputer(cfg)
        data = np.array([1.0, np.nan, np.nan, 4.0])
        result = imputer.impute(data)
        expected_mask = np.array([False, True, True, False])
        np.testing.assert_array_equal(result.mask, expected_mask)

    def test_counts_add_up(self):
        cfg = ImputationConfig(method="interpolate", max_gap=10)
        imputer = TimeSeriesImputer(cfg)
        data = np.array([1.0, np.nan, 3.0, np.nan, 5.0])
        result = imputer.impute(data)
        assert result.n_imputed + result.n_original == len(data)

    def test_quality_in_range(self):
        imputer = TimeSeriesImputer(ImputationConfig(max_gap=10))
        data = np.array([0.0, np.nan, np.nan, 3.0, np.nan, 5.0])
        result = imputer.impute(data)
        assert 0.0 <= result.imputation_quality <= 1.0

    def test_all_nan_minimal_imputation(self):
        cfg = ImputationConfig(method="ffill", max_gap=10)
        imputer = TimeSeriesImputer(cfg)
        data = np.array([np.nan, np.nan, np.nan])
        result = imputer.impute(data)
        # ffill with leading NaN → nothing can be filled
        assert result.n_imputed == 0
        assert result.imputation_quality == 0.0

    def test_single_value(self):
        imputer = TimeSeriesImputer(ImputationConfig(max_gap=5))
        data = np.array([42.0])
        result = imputer.impute(data)
        assert result.n_imputed == 0
        assert result.data[0] == 42.0

    def test_unknown_method_raises(self):
        cfg = ImputationConfig(method="unknown_method")
        imputer = TimeSeriesImputer(cfg)
        with pytest.raises(ValueError, match="Unknown imputation method"):
            imputer.impute(np.array([1.0, np.nan]))

    def test_seasonal_method(self):
        cfg = ImputationConfig(method="seasonal", seasonal_period=4, max_gap=10)
        imputer = TimeSeriesImputer(cfg)
        base = np.array([10.0, 20.0, 30.0, 40.0])
        data = np.tile(base, 5).astype(float)
        data[4] = np.nan  # period position 0 → ~10
        result = imputer.impute(data)
        assert result.n_imputed >= 1
        np.testing.assert_allclose(result.data[4], 10.0, atol=2.0)

    def test_result_is_dataclass(self):
        imputer = TimeSeriesImputer()
        result = imputer.impute(np.array([1.0, np.nan, 3.0]))
        assert isinstance(result, ImputationResult)
        assert isinstance(result.data, np.ndarray)
        assert isinstance(result.mask, np.ndarray)

    def test_does_not_mutate_input(self):
        imputer = TimeSeriesImputer(ImputationConfig(max_gap=5))
        data = np.array([1.0, np.nan, 3.0])
        original = data.copy()
        imputer.impute(data)
        # The original array should not be modified (we copy internally)
        np.testing.assert_array_equal(data, original)


# ------------------------------------------------------------------
# Quality score
# ------------------------------------------------------------------


class TestQualityScore:
    def test_perfect_linear(self):
        """Imputing the exact linear value should yield quality ~1.0."""
        imputer = TimeSeriesImputer()
        original = np.array([0.0, np.nan, 2.0])
        imputed = np.array([0.0, 1.0, 2.0])
        mask = np.array([False, True, False])
        score = imputer._quality_score(original, imputed, mask)
        assert score == pytest.approx(1.0)

    def test_no_mask_returns_one(self):
        imputer = TimeSeriesImputer()
        data = np.array([1.0, 2.0, 3.0])
        mask = np.array([False, False, False])
        score = imputer._quality_score(data, data, mask)
        assert score == 1.0

    def test_constant_series_exact(self):
        imputer = TimeSeriesImputer()
        original = np.array([5.0, np.nan, 5.0])
        imputed = np.array([5.0, 5.0, 5.0])
        mask = np.array([False, True, False])
        score = imputer._quality_score(original, imputed, mask)
        assert score == 1.0

    def test_bad_imputation_low_score(self):
        imputer = TimeSeriesImputer()
        original = np.array([0.0, np.nan, 2.0])
        imputed = np.array([0.0, 100.0, 2.0])  # way off
        mask = np.array([False, True, False])
        score = imputer._quality_score(original, imputed, mask)
        assert score < 0.5
