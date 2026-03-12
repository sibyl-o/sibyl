"""Tests for CalibrationTracker — pure logic methods.

Tests focus on calculate_coverage, calculate_quantile_calibration,
and detect_calibration_drift. DB-dependent methods are not tested here
(they require a live database and the NFL predictions schema).

The module's heavy imports (plotly, scipy, psycopg2) are now deferred,
so these pure-logic tests run without those dependencies.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from sibyl.monitoring.calibration_tracker import CalibrationMetrics, CalibrationTracker


@pytest.fixture
def tracker():
    """Create CalibrationTracker with explicit config (no DB needed)."""
    return CalibrationTracker(db_config={"host": "localhost"})


@pytest.fixture
def sample_predictions():
    """Create sample predictions DataFrame with quantile columns."""
    rng = np.random.RandomState(42)
    n = 100
    predictions = rng.uniform(180, 300, n)
    uncertainty = rng.uniform(20, 50, n)
    actuals = predictions + rng.normal(0, 30, n)
    dates = [datetime(2024, 1, 1) + timedelta(days=i) for i in range(n)]

    df = pd.DataFrame(
        {
            "prediction": predictions,
            "uncertainty": uncertainty,
            "actual": actuals,
            "prediction_date": dates,
            "q05": predictions - 1.645 * uncertainty,
            "q25": predictions - 0.674 * uncertainty,
            "q50": predictions,
            "q75": predictions + 0.674 * uncertainty,
            "q95": predictions + 1.645 * uncertainty,
        }
    )
    return df


class TestCalibrationMetrics:
    def test_dataclass_fields(self):
        m = CalibrationMetrics(
            expected_confidence=0.90,
            observed_coverage=0.88,
            calibration_error=0.02,
            n_predictions=100,
            confidence_level="90%",
        )
        assert m.expected_confidence == 0.90
        assert m.observed_coverage == 0.88
        assert m.calibration_error == 0.02
        assert m.n_predictions == 100


class TestCalculateCoverage:
    def test_returns_metrics_for_50_and_90(self, tracker, sample_predictions):
        metrics = tracker.calculate_coverage(sample_predictions, [0.50, 0.90])

        assert 0.50 in metrics
        assert 0.90 in metrics
        for m in metrics.values():
            assert 0.0 <= m.observed_coverage <= 1.0
            assert m.calibration_error >= 0.0
            assert m.n_predictions == 100

    def test_50_coverage_uses_q25_q75(self, tracker):
        """50% CI should use q25/q75 columns."""
        df = pd.DataFrame(
            {
                "prediction": [100.0] * 10,
                "uncertainty": [10.0] * 10,
                "actual": [95.0, 97.0, 99.0, 101.0, 103.0, 80.0, 85.0, 115.0, 120.0, 125.0],
                "q25": [93.0] * 10,
                "q75": [107.0] * 10,
            }
        )
        metrics = tracker.calculate_coverage(df, [0.50])
        m = metrics[0.50]
        # actuals in [93, 107]: 95, 97, 99, 101, 103 = 5/10
        assert m.observed_coverage == 0.5

    def test_90_coverage_uses_q05_q95(self, tracker):
        """90% CI should use q05/q95 columns."""
        df = pd.DataFrame(
            {
                "prediction": [100.0] * 10,
                "uncertainty": [10.0] * 10,
                "actual": [81.0, 85.0, 90.0, 95.0, 100.0, 105.0, 110.0, 115.0, 119.0, 130.0],
                "q05": [80.0] * 10,
                "q95": [120.0] * 10,
            }
        )
        metrics = tracker.calculate_coverage(df, [0.90])
        m = metrics[0.90]
        # actuals in [80, 120]: 81, 85, 90, 95, 100, 105, 110, 115, 119 = 9/10
        assert m.observed_coverage == 0.9

    def test_empty_dataframe(self, tracker):
        df = pd.DataFrame(columns=["prediction", "uncertainty", "actual"])
        metrics = tracker.calculate_coverage(df, [0.50])
        assert len(metrics) == 0


class TestCalculateQuantileCalibration:
    def test_returns_all_quantiles(self, tracker, sample_predictions):
        result = tracker.calculate_quantile_calibration(sample_predictions)

        assert isinstance(result, pd.DataFrame)
        assert len(result) == 5
        assert list(result["expected"]) == [0.05, 0.25, 0.50, 0.75, 0.95]

    def test_observed_bounded_0_1(self, tracker, sample_predictions):
        result = tracker.calculate_quantile_calibration(sample_predictions)
        assert (result["observed"] >= 0.0).all()
        assert (result["observed"] <= 1.0).all()

    def test_observed_generally_increasing(self, tracker, sample_predictions):
        """Observed proportions should increase with quantile level."""
        result = tracker.calculate_quantile_calibration(sample_predictions)
        observed = result["observed"].values
        # Allow noise tolerance
        for i in range(len(observed) - 1):
            assert observed[i] <= observed[i + 1] + 0.15

    def test_missing_quantile_columns_skipped(self, tracker):
        df = pd.DataFrame(
            {
                "actual": [1.0, 2.0, 3.0],
                "q50": [1.5, 2.5, 3.5],
            }
        )
        result = tracker.calculate_quantile_calibration(df)
        assert len(result) == 1
        assert result.iloc[0]["quantile"] == 0.50

    def test_error_is_observed_minus_expected(self, tracker):
        """Error column should be observed - expected."""
        df = pd.DataFrame(
            {
                "actual": [0.5, 1.0, 1.5, 2.0, 2.5],
                "q50": [1.0, 1.0, 1.0, 1.0, 1.0],
            }
        )
        result = tracker.calculate_quantile_calibration(df)
        row = result.iloc[0]
        assert abs(row["error"] - (row["observed"] - row["expected"])) < 1e-10


class TestDetectCalibrationDrift:
    def test_returns_drift_data(self, tracker, sample_predictions):
        result = tracker.detect_calibration_drift(sample_predictions, window_size=20)

        assert isinstance(result, pd.DataFrame)
        assert "date" in result.columns
        assert "coverage_90" in result.columns
        assert "calibration_error" in result.columns
        assert len(result) > 0

    def test_small_dataset_returns_empty(self, tracker):
        df = pd.DataFrame(
            {
                "prediction_date": [datetime(2024, 1, 1)],
                "actual": [100.0],
                "q05": [80.0],
                "q95": [120.0],
            }
        )
        result = tracker.detect_calibration_drift(df, window_size=50)
        assert result.empty

    def test_coverage_values_bounded(self, tracker, sample_predictions):
        result = tracker.detect_calibration_drift(sample_predictions, window_size=20)
        assert (result["coverage_90"] >= 0.0).all()
        assert (result["coverage_90"] <= 1.0).all()
        assert (result["calibration_error"] >= 0.0).all()

    def test_window_step_spacing(self, tracker, sample_predictions):
        """Windows should advance in steps of 10."""
        result = tracker.detect_calibration_drift(sample_predictions, window_size=20)
        # With 100 data points, window=20, step=10: indices 20,30,40,...,90 = 8 windows
        assert len(result) == 8
