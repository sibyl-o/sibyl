"""Tests for cross-domain model diagnostics toolkit."""

from __future__ import annotations

import numpy as np
import pytest
from sklearn.metrics import roc_auc_score as sk_auc

from sibyl.domains.shared.model_diagnostics import (
    DiagnosticReport,
    DiagnosticsConfig,
    ModelDiagnostics,
)


@pytest.fixture
def diag():
    return ModelDiagnostics()


@pytest.fixture
def rng():
    return np.random.RandomState(42)


# ------------------------------------------------------------------
# Config defaults
# ------------------------------------------------------------------


class TestDiagnosticsConfig:
    def test_defaults(self):
        cfg = DiagnosticsConfig()
        assert cfg.n_bins == 10
        assert cfg.bootstrap_n == 500
        assert cfg.stability_windows == (50, 100, 200)
        assert cfg.significance_level == 0.05

    def test_frozen(self):
        cfg = DiagnosticsConfig()
        with pytest.raises(AttributeError):
            cfg.n_bins = 20  # type: ignore[misc]


# ------------------------------------------------------------------
# Brier score
# ------------------------------------------------------------------


class TestBrierScore:
    def test_perfect_predictions(self, diag):
        preds = np.array([1.0, 0.0, 1.0, 0.0])
        outcomes = np.array([1, 0, 1, 0])
        report = diag.evaluate(preds, outcomes)
        assert report.brier == pytest.approx(0.0)

    def test_worst_predictions(self, diag):
        preds = np.array([0.0, 1.0, 0.0, 1.0])
        outcomes = np.array([1, 0, 1, 0])
        report = diag.evaluate(preds, outcomes)
        assert report.brier == pytest.approx(1.0)

    def test_known_value(self, diag):
        preds = np.array([0.8, 0.3, 0.6])
        outcomes = np.array([1, 0, 1])
        expected = np.mean((preds - outcomes) ** 2)
        report = diag.evaluate(preds, outcomes)
        assert report.brier == pytest.approx(expected)


# ------------------------------------------------------------------
# ECE & MCE
# ------------------------------------------------------------------


class TestCalibrationErrors:
    def test_well_calibrated_low_ece(self, diag, rng):
        """Well-calibrated predictions should have low ECE."""
        n = 1000
        true_probs = rng.uniform(0.1, 0.9, n)
        outcomes = (rng.uniform(size=n) < true_probs).astype(float)
        report = diag.evaluate(true_probs, outcomes)
        assert report.ece < 0.05

    def test_miscalibrated_high_ece(self, diag):
        """Constant 0.9 predictions vs 50/50 outcomes = high ECE."""
        preds = np.full(200, 0.9)
        outcomes = np.array([1, 0] * 100, dtype=float)
        report = diag.evaluate(preds, outcomes)
        assert report.ece > 0.3

    def test_mce_at_least_ece(self, diag, rng):
        preds = rng.uniform(0.0, 1.0, 200)
        outcomes = rng.randint(0, 2, 200).astype(float)
        report = diag.evaluate(preds, outcomes)
        assert report.mce >= report.ece


# ------------------------------------------------------------------
# Log loss
# ------------------------------------------------------------------


class TestLogLoss:
    def test_perfect_near_zero(self, diag):
        preds = np.array([0.999, 0.001, 0.999])
        outcomes = np.array([1, 0, 1])
        report = diag.evaluate(preds, outcomes)
        assert report.log_loss < 0.01

    def test_random_near_ln2(self, diag):
        preds = np.full(1000, 0.5)
        outcomes = np.array([1, 0] * 500, dtype=float)
        report = diag.evaluate(preds, outcomes)
        assert report.log_loss == pytest.approx(np.log(2), abs=0.01)


# ------------------------------------------------------------------
# AUC
# ------------------------------------------------------------------


class TestAUC:
    def test_perfect_discrimination(self, diag):
        preds = np.array([0.9, 0.8, 0.7, 0.2, 0.1, 0.05])
        outcomes = np.array([1, 1, 1, 0, 0, 0])
        report = diag.evaluate(preds, outcomes)
        assert report.auc == pytest.approx(1.0)

    def test_random_near_half(self, diag, rng):
        n = 2000
        preds = rng.uniform(0, 1, n)
        outcomes = rng.randint(0, 2, n).astype(float)
        report = diag.evaluate(preds, outcomes)
        assert 0.4 < report.auc < 0.6

    def test_matches_sklearn(self, diag, rng):
        n = 300
        preds = rng.uniform(0, 1, n)
        outcomes = rng.randint(0, 2, n).astype(float)
        report = diag.evaluate(preds, outcomes)
        expected = sk_auc(outcomes, preds)
        assert report.auc == pytest.approx(expected)


# ------------------------------------------------------------------
# Rank IC (Spearman correlation)
# ------------------------------------------------------------------


class TestRankIC:
    def test_positive_correlation(self, diag):
        preds = np.array([0.1, 0.3, 0.5, 0.7, 0.9])
        outcomes = np.array([0, 0, 0, 1, 1])
        report = diag.evaluate(preds, outcomes)
        assert report.rank_ic > 0.5

    def test_zero_for_constant(self, diag):
        """All same prediction gives zero rank IC."""
        preds = np.full(50, 0.5)
        outcomes = np.array([1, 0] * 25, dtype=float)
        report = diag.evaluate(preds, outcomes)
        assert report.rank_ic == pytest.approx(0.0)


# ------------------------------------------------------------------
# Rolling Brier
# ------------------------------------------------------------------


class TestRollingBrier:
    def test_correct_number_of_chunks(self, diag, rng):
        preds = rng.uniform(0, 1, 250)
        outcomes = rng.randint(0, 2, 250).astype(float)
        rb = diag.rolling_brier(preds, outcomes, window=50)
        assert len(rb) == 5  # 250 // 50

    def test_values_are_brier_scores(self, diag):
        preds = np.array([0.8, 0.2, 0.9, 0.1])
        outcomes = np.array([1, 0, 1, 0])
        rb = diag.rolling_brier(preds, outcomes, window=2)
        assert len(rb) == 2
        expected_0 = np.mean((np.array([0.8, 0.2]) - np.array([1, 0])) ** 2)
        expected_1 = np.mean((np.array([0.9, 0.1]) - np.array([1, 0])) ** 2)
        assert rb[0] == pytest.approx(expected_0)
        assert rb[1] == pytest.approx(expected_1)

    def test_partial_chunk_ignored(self, diag, rng):
        preds = rng.uniform(0, 1, 75)
        outcomes = rng.randint(0, 2, 75).astype(float)
        rb = diag.rolling_brier(preds, outcomes, window=50)
        assert len(rb) == 1  # 75 // 50 = 1


# ------------------------------------------------------------------
# Brier trend
# ------------------------------------------------------------------


class TestBrierTrend:
    def test_improving_model_negative_slope(self, diag):
        """Decreasing rolling Brier = negative trend."""
        preds_good = np.concatenate(
            [
                np.full(100, 0.5),  # early: mediocre
                np.array([0.9, 0.1] * 50),  # late: accurate
            ]
        )
        outcomes = np.array([1, 0] * 100, dtype=float)
        report = diag.evaluate(preds_good, outcomes)
        assert report.brier_trend < 0

    def test_worsening_model_positive_slope(self, diag):
        """Increasing rolling Brier = positive trend."""
        preds_bad = np.concatenate(
            [
                np.array([0.9, 0.1] * 50),  # early: accurate
                np.full(100, 0.5),  # late: mediocre
            ]
        )
        outcomes = np.array([1, 0] * 100, dtype=float)
        report = diag.evaluate(preds_bad, outcomes)
        assert report.brier_trend > 0


# ------------------------------------------------------------------
# Edge bin analysis
# ------------------------------------------------------------------


class TestEdgeBinAnalysis:
    def test_with_market_prices(self, diag):
        preds = np.array([0.7, 0.3, 0.55, 0.85])
        outcomes = np.array([1, 0, 1, 1])
        market = np.array([0.5, 0.5, 0.5, 0.5])
        result = diag.edge_bin_analysis(preds, outcomes, market)
        # edges: 0.2, -0.2, 0.05, 0.35
        assert any(">" in k for k in result)  # 0.35 edge in >10%
        for bucket_data in result.values():
            assert "n" in bucket_data
            assert "brier" in bucket_data
            assert "hit_rate" in bucket_data

    def test_without_market_prices(self, diag):
        preds = np.array([0.1, 0.5, 0.9, 0.6])
        outcomes = np.array([0, 1, 1, 0])
        result = diag.edge_bin_analysis(preds, outcomes)
        # confidence: |0.1-0.5|=0.4, |0.5-0.5|=0.0, |0.9-0.5|=0.4, |0.6-0.5|=0.1
        total_n = sum(v["n"] for v in result.values())
        assert total_n == 4


# ------------------------------------------------------------------
# Compare domains
# ------------------------------------------------------------------


class TestCompareDomains:
    def test_compare_two_domains(self, diag, rng):
        preds1 = rng.uniform(0, 1, 200)
        out1 = rng.randint(0, 2, 200).astype(float)
        preds2 = rng.uniform(0, 1, 200)
        out2 = rng.randint(0, 2, 200).astype(float)

        r1 = diag.evaluate(preds1, out1, name="nfl_v3", domain="nfl")
        r2 = diag.evaluate(preds2, out2, name="crypto_v11", domain="crypto")
        comparison = diag.compare_domains([r1, r2])

        assert "brier" in comparison
        assert "nfl" in comparison["brier"]
        assert "crypto" in comparison["brier"]
        assert "auc" in comparison
        assert "ece" in comparison
        assert "log_loss" in comparison
        assert "rank_ic" in comparison


# ------------------------------------------------------------------
# Stability score
# ------------------------------------------------------------------


class TestStabilityScore:
    def test_constant_rolling_is_stable(self, diag):
        rolling = [0.25, 0.25, 0.25, 0.25]
        assert diag.stability_score(rolling) == pytest.approx(1.0)

    def test_variable_rolling_less_stable(self, diag):
        rolling = [0.10, 0.40, 0.15, 0.35]
        score = diag.stability_score(rolling)
        assert 0.0 < score < 1.0

    def test_single_value_returns_one(self, diag):
        assert diag.stability_score([0.25]) == 1.0


# ------------------------------------------------------------------
# Full evaluate report
# ------------------------------------------------------------------


class TestEvaluateReport:
    def test_report_completeness(self, diag, rng):
        preds = rng.uniform(0, 1, 500)
        outcomes = rng.randint(0, 2, 500).astype(float)
        report = diag.evaluate(preds, outcomes, name="test_model", domain="test")

        assert isinstance(report, DiagnosticReport)
        assert report.model_name == "test_model"
        assert report.domain == "test"
        assert report.n_predictions == 500
        assert 0 <= report.brier <= 1
        assert 0 <= report.ece <= 1
        assert 0 <= report.mce <= 1
        assert report.log_loss > 0
        assert 0 <= report.auc <= 1
        assert isinstance(report.rolling_brier, dict)
        assert isinstance(report.edge_bin_performance, dict)


# ------------------------------------------------------------------
# Edge cases
# ------------------------------------------------------------------


class TestEdgeCases:
    def test_all_same_prediction(self, diag):
        preds = np.full(100, 0.6)
        outcomes = np.array([1, 0] * 50, dtype=float)
        report = diag.evaluate(preds, outcomes)
        assert report.auc == pytest.approx(0.5)

    def test_all_same_outcome(self, diag):
        preds = np.array([0.3, 0.5, 0.7, 0.9])
        outcomes = np.ones(4)
        report = diag.evaluate(preds, outcomes)
        # AUC undefined with single class — falls back to 0.5
        assert report.auc == pytest.approx(0.5)

    def test_single_prediction(self, diag):
        report = diag.evaluate(np.array([0.7]), np.array([1.0]))
        assert report.n_predictions == 1
        assert report.brier == pytest.approx(0.09)

    def test_empty_arrays_raises(self, diag):
        with pytest.raises(ValueError, match="empty"):
            diag.evaluate(np.array([]), np.array([]))
