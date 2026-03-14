"""Tests for forecast dispersion extractor."""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.domains.equities.forecast_dispersion import (
    ForecastDispersionConfig,
    ForecastDispersionExtractor,
    ForecastDispersionResult,
)


# ============================================================
# ForecastDispersionConfig
# ============================================================


class TestForecastDispersionConfig:
    def test_default_values(self) -> None:
        cfg = ForecastDispersionConfig()
        assert cfg.lookback_quarters == 4
        assert cfg.min_analysts == 3
        assert cfg.cv_threshold == pytest.approx(0.5)
        assert cfg.zscore_lookback == 8

    def test_custom_values(self) -> None:
        cfg = ForecastDispersionConfig(
            lookback_quarters=8,
            min_analysts=5,
            cv_threshold=0.3,
            zscore_lookback=12,
        )
        assert cfg.lookback_quarters == 8
        assert cfg.min_analysts == 5
        assert cfg.cv_threshold == pytest.approx(0.3)
        assert cfg.zscore_lookback == 12

    def test_frozen(self) -> None:
        cfg = ForecastDispersionConfig()
        with pytest.raises(AttributeError):
            cfg.min_analysts = 10  # type: ignore[misc]


# ============================================================
# ForecastDispersionResult
# ============================================================


class TestForecastDispersionResult:
    def test_construction(self) -> None:
        result = ForecastDispersionResult(
            forecast_dispersion=0.15,
            forecast_cv=0.08,
            n_analysts=5,
            revision_momentum=0.4,
            uncertainty_z=1.2,
        )
        assert result.forecast_dispersion == pytest.approx(0.15)
        assert result.forecast_cv == pytest.approx(0.08)
        assert result.n_analysts == 5
        assert result.revision_momentum == pytest.approx(0.4)
        assert result.uncertainty_z == pytest.approx(1.2)

    def test_mutable(self) -> None:
        result = ForecastDispersionResult(
            forecast_dispersion=0.1,
            forecast_cv=0.05,
            n_analysts=3,
            revision_momentum=0.0,
            uncertainty_z=0.0,
        )
        result.forecast_dispersion = 0.2
        assert result.forecast_dispersion == pytest.approx(0.2)


# ============================================================
# ForecastDispersionExtractor — extract()
# ============================================================


class TestForecastDispersionExtractor:
    def test_normal_case(self) -> None:
        extractor = ForecastDispersionExtractor()
        estimates = np.array([2.10, 2.15, 1.95, 2.30, 2.05])
        result = extractor.extract(estimates)
        assert result.n_analysts == 5
        assert result.forecast_dispersion == pytest.approx(
            float(np.std(estimates, ddof=1))
        )
        assert result.forecast_cv > 0
        assert math.isnan(result.revision_momentum)  # no prior in extract()

    def test_few_analysts_returns_nan(self) -> None:
        extractor = ForecastDispersionExtractor()
        estimates = np.array([2.10, 2.15])  # only 2, need 3
        result = extractor.extract(estimates)
        assert result.n_analysts == 2
        assert math.isnan(result.forecast_dispersion)
        assert math.isnan(result.forecast_cv)
        assert math.isnan(result.revision_momentum)
        assert math.isnan(result.uncertainty_z)

    def test_custom_min_analysts(self) -> None:
        cfg = ForecastDispersionConfig(min_analysts=5)
        extractor = ForecastDispersionExtractor(config=cfg)
        estimates = np.array([2.10, 2.15, 1.95, 2.30])  # 4 < 5
        result = extractor.extract(estimates)
        assert result.n_analysts == 4
        assert math.isnan(result.forecast_dispersion)

    def test_empty_array(self) -> None:
        extractor = ForecastDispersionExtractor()
        result = extractor.extract(np.array([]))
        assert result.n_analysts == 0
        assert math.isnan(result.forecast_dispersion)

    def test_single_estimate(self) -> None:
        extractor = ForecastDispersionExtractor()
        result = extractor.extract(np.array([3.50]))
        assert result.n_analysts == 1
        assert math.isnan(result.forecast_dispersion)

    def test_cv_calculation(self) -> None:
        extractor = ForecastDispersionExtractor()
        estimates = np.array([10.0, 10.0, 20.0])
        result = extractor.extract(estimates)
        expected_std = float(np.std(estimates, ddof=1))
        expected_mean = float(np.mean(estimates))
        expected_cv = expected_std / abs(expected_mean)
        assert result.forecast_cv == pytest.approx(expected_cv)

    def test_cv_zero_mean(self) -> None:
        """CV is NaN when mean EPS is zero."""
        extractor = ForecastDispersionExtractor()
        estimates = np.array([-1.0, 0.0, 1.0])
        result = extractor.extract(estimates)
        assert math.isnan(result.forecast_cv)

    def test_uncertainty_z_with_history(self) -> None:
        extractor = ForecastDispersionExtractor()
        estimates = np.array([2.0, 2.5, 3.0])
        hist = np.array([0.10, 0.12, 0.08, 0.15])
        result = extractor.extract(estimates, historical_dispersions=hist)
        assert not math.isnan(result.uncertainty_z)
        # dispersion is ~0.5, much larger than historical ~0.11, z should be large
        assert result.uncertainty_z > 2.0

    def test_uncertainty_z_without_history(self) -> None:
        extractor = ForecastDispersionExtractor()
        result = extractor.extract(np.array([1.0, 2.0, 3.0]))
        assert math.isnan(result.uncertainty_z)

    def test_identical_estimates(self) -> None:
        """All analysts agree — zero dispersion."""
        extractor = ForecastDispersionExtractor()
        result = extractor.extract(np.array([5.0, 5.0, 5.0]))
        assert result.forecast_dispersion == pytest.approx(0.0)
        assert result.forecast_cv == pytest.approx(0.0)


# ============================================================
# ForecastDispersionExtractor — extract_features()
# ============================================================


class TestExtractFeatures:
    def test_dict_keys(self) -> None:
        extractor = ForecastDispersionExtractor()
        features = extractor.extract_features(np.array([1.0, 2.0, 3.0]))
        expected_keys = {
            "forecast_dispersion",
            "forecast_cv",
            "n_analysts",
            "revision_momentum",
            "uncertainty_z",
        }
        assert set(features.keys()) == expected_keys

    def test_all_values_are_float(self) -> None:
        extractor = ForecastDispersionExtractor()
        features = extractor.extract_features(np.array([1.0, 2.0, 3.0]))
        for key, val in features.items():
            assert isinstance(val, float), f"{key} is not float: {type(val)}"

    def test_revision_momentum_all_up(self) -> None:
        extractor = ForecastDispersionExtractor()
        current = np.array([2.2, 2.3, 2.4])
        prior = np.array([2.0, 2.1, 2.2])
        features = extractor.extract_features(current, prior_estimates=prior)
        assert features["revision_momentum"] == pytest.approx(1.0)

    def test_revision_momentum_all_down(self) -> None:
        extractor = ForecastDispersionExtractor()
        current = np.array([1.8, 1.9, 2.0])
        prior = np.array([2.0, 2.1, 2.2])
        features = extractor.extract_features(current, prior_estimates=prior)
        assert features["revision_momentum"] == pytest.approx(-1.0)

    def test_revision_momentum_mixed(self) -> None:
        extractor = ForecastDispersionExtractor()
        current = np.array([2.2, 1.9, 2.1])
        prior = np.array([2.0, 2.0, 2.0])
        features = extractor.extract_features(current, prior_estimates=prior)
        # 2 up, 1 down → (2-1)/3 = 1/3
        assert features["revision_momentum"] == pytest.approx(1.0 / 3.0)

    def test_revision_momentum_no_prior(self) -> None:
        extractor = ForecastDispersionExtractor()
        features = extractor.extract_features(np.array([2.0, 2.1, 2.2]))
        assert math.isnan(features["revision_momentum"])

    def test_revision_momentum_length_mismatch(self) -> None:
        extractor = ForecastDispersionExtractor()
        features = extractor.extract_features(
            np.array([2.0, 2.1, 2.2]),
            prior_estimates=np.array([1.9, 2.0]),  # length mismatch
        )
        assert math.isnan(features["revision_momentum"])

    def test_revision_momentum_no_change(self) -> None:
        extractor = ForecastDispersionExtractor()
        current = np.array([2.0, 2.0, 2.0])
        prior = np.array([2.0, 2.0, 2.0])
        features = extractor.extract_features(current, prior_estimates=prior)
        assert features["revision_momentum"] == pytest.approx(0.0)

    def test_few_analysts_returns_nan_features(self) -> None:
        extractor = ForecastDispersionExtractor()
        features = extractor.extract_features(np.array([1.0]))
        assert math.isnan(features["forecast_dispersion"])
        assert math.isnan(features["forecast_cv"])
        assert features["n_analysts"] == pytest.approx(1.0)

    def test_historical_z_integration(self) -> None:
        extractor = ForecastDispersionExtractor()
        current = np.array([2.0, 2.5, 3.0])
        hist = np.array([0.1, 0.2, 0.15, 0.12])
        features = extractor.extract_features(
            current, historical_dispersions=hist
        )
        assert not math.isnan(features["uncertainty_z"])

    def test_uncertainty_z_constant_history(self) -> None:
        """Z-score is NaN when historical std is zero."""
        extractor = ForecastDispersionExtractor()
        features = extractor.extract_features(
            np.array([1.0, 2.0, 3.0]),
            historical_dispersions=np.array([0.5, 0.5, 0.5]),
        )
        assert math.isnan(features["uncertainty_z"])

    def test_uncertainty_z_single_history(self) -> None:
        """Z-score requires >= 2 historical values."""
        extractor = ForecastDispersionExtractor()
        features = extractor.extract_features(
            np.array([1.0, 2.0, 3.0]),
            historical_dispersions=np.array([0.5]),
        )
        assert math.isnan(features["uncertainty_z"])
