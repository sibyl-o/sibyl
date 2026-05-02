"""Tests for Category 8 calibration additions.

Covers Item 8.6 (Brier/ECE). Items 8.4 (cMDA), 8.8 (Bonferroni), 8.9 (BIC)
selectors were removed as dead code (no production callers).
"""

from __future__ import annotations

import numpy as np

from sibyl.learning.calibration_metrics import brier_score, expected_calibration_error


class TestBrierScore:
    """Item 8.6: Calibration-based model selection."""

    def test_perfect_prediction(self):
        y = np.array([1, 0, 1, 0, 1])
        p = np.array([1.0, 0.0, 1.0, 0.0, 1.0])
        assert brier_score(y, p) == 0.0

    def test_worst_prediction(self):
        y = np.array([1, 0, 1, 0])
        p = np.array([0.0, 1.0, 0.0, 1.0])
        assert brier_score(y, p) == 1.0

    def test_random_baseline(self):
        y = np.array([1, 0, 1, 0])
        p = np.array([0.5, 0.5, 0.5, 0.5])
        assert abs(brier_score(y, p) - 0.25) < 1e-6

    def test_calibrated_better_than_miscalibrated(self):
        # 60% positive base rate — calibrated predictions at 0.6 beat
        # overconfident 0.9 predictions that overstate true probability.
        y = np.array([1, 1, 1, 0, 0, 1, 1, 1, 0, 0])
        calibrated = np.array([0.6, 0.6, 0.6, 0.4, 0.4, 0.6, 0.6, 0.6, 0.4, 0.4])
        miscalibrated = np.array([0.9, 0.9, 0.9, 0.9, 0.9, 0.9, 0.9, 0.9, 0.9, 0.9])
        assert brier_score(y, calibrated) < brier_score(y, miscalibrated)


class TestECE:
    """Item 8.6: Expected Calibration Error."""

    def test_well_calibrated_low_ece(self):
        # Use 5 bins with 20 samples per bin for stable calibration
        np.random.default_rng(42)
        y = np.concatenate(
            [
                np.zeros(20),
                np.zeros(15),
                np.ones(5),
                np.zeros(10),
                np.ones(10),
                np.zeros(5),
                np.ones(15),
                np.ones(20),
            ]
        )
        p = np.concatenate(
            [
                np.full(20, 0.05),
                np.full(20, 0.25),
                np.full(20, 0.50),
                np.full(20, 0.75),
                np.full(20, 0.95),
            ]
        )
        ece = expected_calibration_error(y, p, n_bins=5)
        assert ece < 0.1  # Well calibrated with enough samples

    def test_empty_input(self):
        assert expected_calibration_error(np.array([]), np.array([]), 10) == 0.0

    def test_overconfident_positive_ece(self):
        y = np.array([1, 0, 1, 0, 1, 0])
        p = np.array([0.99, 0.01, 0.99, 0.01, 0.99, 0.01])
        ece = expected_calibration_error(y, p, n_bins=5)
        assert ece > 0.0
