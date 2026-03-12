"""Tests for Category 8 calibration & anti-overfitting additions.

Covers Items 8.4 (cMDA), 8.6 (Brier/ECE), 8.8 (Bonferroni), 8.9 (BIC).
"""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.learning.bic_stepwise import BICStepwiseConfig, BICStepwiseSelector
from sibyl.learning.bonferroni_screen import BonferroniScreen, BonferroniScreenConfig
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
        rng = np.random.default_rng(42)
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


class TestBonferroniScreen:
    """Item 8.8: Bonferroni-corrected pre-screening."""

    def test_rejects_random_features(self):
        rng = np.random.default_rng(42)
        X = rng.normal(0, 1, (200, 10))
        y = rng.binomial(1, 0.5, 200).astype(float)
        screen = BonferroniScreen()
        surviving = screen.screen(X, y, [f"f{i}" for i in range(10)])
        # Random features should mostly be rejected
        assert len(surviving) <= 3

    def test_keeps_correlated_feature(self):
        rng = np.random.default_rng(42)
        n = 500
        signal = rng.normal(0, 1, n)
        y = (signal > 0).astype(float)
        noise = rng.normal(0, 1, (n, 4))
        X = np.column_stack([signal, noise])
        screen = BonferroniScreen(
            BonferroniScreenConfig(
                require_consistent_direction=False,
            )
        )
        surviving = screen.screen(X, y, ["signal", "n1", "n2", "n3", "n4"])
        assert "signal" in surviving

    def test_direction_consistency(self):
        rng = np.random.default_rng(42)
        n = 300
        signal = rng.normal(0, 1, n)
        y = (signal > 0).astype(float)
        # Flip direction in second half → inconsistent
        flip_signal = signal.copy()
        flip_signal[n // 2 :] *= -1
        X = np.column_stack([signal, flip_signal])
        screen = BonferroniScreen(
            BonferroniScreenConfig(
                require_consistent_direction=True,
            )
        )
        surviving = screen.screen(X, y, ["consistent", "inconsistent"])
        assert "consistent" in surviving


class TestBICStepwise:
    """Item 8.9: BIC stepwise selection."""

    def test_selects_fewer_than_full(self):
        rng = np.random.default_rng(42)
        n = 200
        signal = rng.normal(0, 1, n)
        y = (signal > 0).astype(float)
        noise = rng.normal(0, 1, (n, 9))
        X = np.column_stack([signal, noise])
        names = ["signal"] + [f"noise_{i}" for i in range(9)]
        selector = BICStepwiseSelector()
        selected = selector.select(X, y, names)
        assert len(selected) < 10
        assert len(selected) >= 1

    def test_prefers_informative_feature(self):
        rng = np.random.default_rng(42)
        n = 300
        signal = rng.normal(0, 1, n)
        y = (signal > 0).astype(float)
        noise = rng.normal(0, 1, (n, 3))
        X = np.column_stack([signal, noise])
        names = ["signal", "noise_0", "noise_1", "noise_2"]
        selector = BICStepwiseSelector()
        selected = selector.select(X, y, names)
        assert "signal" in selected

    def test_max_features_cap(self):
        rng = np.random.default_rng(42)
        n = 200
        X = rng.normal(0, 1, (n, 20))
        y = rng.binomial(1, 0.5, n).astype(float)
        selector = BICStepwiseSelector(BICStepwiseConfig(max_features=3))
        selected = selector.select(X, y, [f"f{i}" for i in range(20)])
        assert len(selected) <= 3
