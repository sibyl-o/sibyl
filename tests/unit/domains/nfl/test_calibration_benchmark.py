"""Tests for NFL calibration benchmark."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.nfl.calibration_benchmark import (
    BenchmarkConfig,
    CalibrationBenchmark,
)

# ---------------------------------------------------------------------------
# TestBenchmarkConfig
# ---------------------------------------------------------------------------


class TestBenchmarkConfig:
    def test_defaults(self):
        cfg = BenchmarkConfig()
        assert cfg.n_bins == 10
        assert cfg.bootstrap_n == 1000
        assert cfg.confidence_level == 0.95

    def test_custom(self):
        cfg = BenchmarkConfig(n_bins=20, bootstrap_n=500, confidence_level=0.90)
        assert cfg.n_bins == 20
        assert cfg.bootstrap_n == 500
        assert cfg.confidence_level == 0.90


# ---------------------------------------------------------------------------
# TestEvaluateModel
# ---------------------------------------------------------------------------


class TestEvaluateModel:
    def test_perfect_calibration(self):
        """Predictions exactly equal outcomes -> Brier=0, ECE=0."""
        outcomes = np.array([0.0, 1.0, 0.0, 1.0, 1.0])
        preds = np.array([0.0, 1.0, 0.0, 1.0, 1.0])
        bench = CalibrationBenchmark()
        score = bench.evaluate_model(preds, outcomes, name="perfect")
        assert score.model_name == "perfect"
        assert score.n_predictions == 5
        assert score.brier == pytest.approx(0.0)
        assert score.ece == pytest.approx(0.0)

    def test_random_predictions(self):
        """Random predictions should have non-trivial Brier score."""
        rng = np.random.RandomState(42)
        outcomes = rng.randint(0, 2, size=200).astype(float)
        preds = rng.uniform(0, 1, size=200)
        bench = CalibrationBenchmark()
        score = bench.evaluate_model(preds, outcomes, name="random")
        assert score.brier > 0.1
        assert score.ece >= 0.0
        assert score.log_loss > 0.0

    def test_all_same_predictions(self):
        """All predictions the same value -> single populated bin."""
        outcomes = np.array([0.0, 1.0, 0.0, 1.0])
        preds = np.full(4, 0.5)
        bench = CalibrationBenchmark()
        score = bench.evaluate_model(preds, outcomes, name="constant")
        # Brier = mean((0.5 - y)^2) = 0.25
        assert score.brier == pytest.approx(0.25)
        # All preds in one bin, mean_actual=0.5, mean_pred=0.5 -> ECE=0
        assert score.ece == pytest.approx(0.0, abs=1e-7)


# ---------------------------------------------------------------------------
# TestReliabilityDiagram
# ---------------------------------------------------------------------------


class TestReliabilityDiagram:
    def test_known_bins(self):
        """Predictions spread across known bins."""
        preds = np.array([0.05, 0.15, 0.55, 0.95])
        outcomes = np.array([0.0, 0.0, 1.0, 1.0])
        bench = CalibrationBenchmark(BenchmarkConfig(n_bins=10))
        bins = bench.reliability_diagram_data(preds, outcomes)
        # Should have 4 populated bins
        assert len(bins) == 4
        for mean_pred, mean_actual, count in bins:
            assert count == 1

    def test_empty_bins_excluded(self):
        """Bins with no predictions should not appear in output."""
        preds = np.array([0.05, 0.95])
        outcomes = np.array([0.0, 1.0])
        bench = CalibrationBenchmark(BenchmarkConfig(n_bins=10))
        bins = bench.reliability_diagram_data(preds, outcomes)
        assert len(bins) == 2

    def test_single_bin(self):
        """All predictions in one bin."""
        preds = np.array([0.41, 0.42, 0.43, 0.44])
        outcomes = np.array([1.0, 0.0, 1.0, 0.0])
        bench = CalibrationBenchmark(BenchmarkConfig(n_bins=10))
        bins = bench.reliability_diagram_data(preds, outcomes)
        assert len(bins) == 1
        mean_pred, mean_actual, count = bins[0]
        assert count == 4
        assert mean_pred == pytest.approx(0.425)
        assert mean_actual == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# TestBootstrapBrier
# ---------------------------------------------------------------------------


class TestBootstrapBrier:
    def test_ci_contains_true_brier(self):
        """Bootstrap CI should contain the point estimate Brier score."""
        rng = np.random.RandomState(42)
        outcomes = rng.randint(0, 2, size=300).astype(float)
        preds = rng.uniform(0, 1, size=300)
        bench = CalibrationBenchmark(BenchmarkConfig(bootstrap_n=2000))
        from sibyl.learning.calibration_metrics import brier_score

        true_brier = brier_score(outcomes, preds)
        ci_lower, ci_upper = bench.bootstrap_brier(preds, outcomes)
        assert ci_lower <= true_brier <= ci_upper

    def test_ci_width_reasonable(self):
        """CI width should be positive but not excessively wide."""
        rng = np.random.RandomState(99)
        outcomes = rng.randint(0, 2, size=500).astype(float)
        preds = rng.uniform(0.3, 0.7, size=500)
        bench = CalibrationBenchmark(BenchmarkConfig(bootstrap_n=1000))
        ci_lower, ci_upper = bench.bootstrap_brier(preds, outcomes)
        width = ci_upper - ci_lower
        assert width > 0
        assert width < 0.15  # shouldn't be huge for 500 samples


# ---------------------------------------------------------------------------
# TestCompareModels
# ---------------------------------------------------------------------------


class TestCompareModels:
    def test_sorted_by_brier(self):
        """Results should be sorted by Brier score ascending."""
        rng = np.random.RandomState(42)
        outcomes = rng.randint(0, 2, size=100).astype(float)

        # Good model: predictions close to outcomes
        good_preds = outcomes * 0.8 + (1 - outcomes) * 0.2
        # Bad model: uniform random
        bad_preds = rng.uniform(0, 1, size=100)

        bench = CalibrationBenchmark(BenchmarkConfig(bootstrap_n=100))
        results = bench.compare_models(
            {
                "bad": (bad_preds, outcomes),
                "good": (good_preds, outcomes),
            }
        )
        assert len(results) == 2
        assert results[0].model_name == "good"
        assert results[1].model_name == "bad"
        assert results[0].brier < results[1].brier

    def test_three_models(self):
        """Compare three models of varying quality."""
        rng = np.random.RandomState(7)
        outcomes = rng.randint(0, 2, size=200).astype(float)

        perfect = outcomes.copy()
        decent = outcomes * 0.7 + 0.15
        random_ = np.full(200, 0.5)

        bench = CalibrationBenchmark(BenchmarkConfig(bootstrap_n=50))
        results = bench.compare_models(
            {
                "random": (random_, outcomes),
                "decent": (decent, outcomes),
                "perfect": (perfect, outcomes),
            }
        )
        assert len(results) == 3
        assert results[0].model_name == "perfect"
        # Verify ascending Brier order
        assert results[0].brier <= results[1].brier <= results[2].brier


# ---------------------------------------------------------------------------
# TestComputeMCE
# ---------------------------------------------------------------------------


class TestComputeMCE:
    def test_uniform_error(self):
        """When error is uniform across bins, MCE should equal ECE."""
        # All predictions at 0.5, half outcomes 0 half 1 -> uniform cal error
        preds = np.full(100, 0.55)
        outcomes = np.zeros(100)
        bench = CalibrationBenchmark(BenchmarkConfig(n_bins=10))
        mce = bench._compute_mce(preds, outcomes)
        ece = bench._compute_ece(preds, outcomes)
        # Single populated bin -> MCE == ECE
        assert mce == pytest.approx(ece, abs=1e-7)

    def test_one_bad_bin(self):
        """MCE should capture the worst bin even if others are well-calibrated."""
        # 90 predictions at 0.05 with outcome 0 (well calibrated)
        # 10 predictions at 0.95 with outcome 0 (badly calibrated)
        preds = np.concatenate([np.full(90, 0.05), np.full(10, 0.95)])
        outcomes = np.zeros(100)
        bench = CalibrationBenchmark(BenchmarkConfig(n_bins=10))
        mce = bench._compute_mce(preds, outcomes)
        ece = bench._compute_ece(preds, outcomes)
        # MCE should be ~0.95 (the bad bin), ECE much lower
        assert mce > ece
        assert mce == pytest.approx(0.95, abs=0.01)


# ---------------------------------------------------------------------------
# TestComputeLogLoss
# ---------------------------------------------------------------------------


class TestComputeLogLoss:
    def test_perfect_predictions(self):
        """Near-perfect predictions should yield very low log-loss."""
        outcomes = np.array([1.0, 0.0, 1.0, 0.0])
        preds = np.array([0.999, 0.001, 0.999, 0.001])
        bench = CalibrationBenchmark()
        ll = bench._compute_log_loss(preds, outcomes)
        assert ll < 0.01

    def test_random_predictions_higher(self):
        """Random predictions should yield higher log-loss than good ones."""
        rng = np.random.RandomState(42)
        outcomes = rng.randint(0, 2, size=200).astype(float)
        good_preds = outcomes * 0.9 + (1 - outcomes) * 0.1
        random_preds = np.full(200, 0.5)
        bench = CalibrationBenchmark()
        ll_good = bench._compute_log_loss(good_preds, outcomes)
        ll_random = bench._compute_log_loss(random_preds, outcomes)
        assert ll_good < ll_random

    def test_clip_edge_cases(self):
        """Predictions of exactly 0 and 1 should not cause errors."""
        outcomes = np.array([1.0, 0.0])
        preds = np.array([1.0, 0.0])
        bench = CalibrationBenchmark()
        ll = bench._compute_log_loss(preds, outcomes)
        assert np.isfinite(ll)
        assert ll >= 0.0


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_single_prediction(self):
        """Single prediction should work without error."""
        bench = CalibrationBenchmark(BenchmarkConfig(bootstrap_n=50))
        score = bench.evaluate_model(
            np.array([0.7]), np.array([1.0]), name="single"
        )
        assert score.n_predictions == 1
        assert score.brier == pytest.approx(0.09)

    def test_all_outcomes_same_class(self):
        """All outcomes 1 (or 0) should still produce valid metrics."""
        outcomes = np.ones(50)
        preds = np.full(50, 0.8)
        bench = CalibrationBenchmark(BenchmarkConfig(bootstrap_n=50))
        score = bench.evaluate_model(preds, outcomes, name="all_ones")
        assert score.n_predictions == 50
        assert score.brier == pytest.approx(0.04)  # (0.8-1)^2 = 0.04
        assert np.isfinite(score.log_loss)

    def test_empty_arrays(self):
        """Empty inputs should return zeroed score."""
        bench = CalibrationBenchmark()
        score = bench.evaluate_model(np.array([]), np.array([]), name="empty")
        assert score.n_predictions == 0
        assert score.brier == 0.0
        assert score.ece == 0.0
        assert score.mce == 0.0
        assert score.log_loss == 0.0
        assert score.reliability_bins == []
        assert score.ci_lower == 0.0
        assert score.ci_upper == 0.0
