"""Tests for Category 11 signal combination additions.

Covers Items 11.3 (NNLS combiner).
"""

from __future__ import annotations

import numpy as np

from sibyl.learning.constrained_combine import NNLSCombiner


class TestNNLSCombiner:
    """Item 11.3: NNLS with sign constraints."""

    def test_weights_non_negative(self):
        rng = np.random.default_rng(42)
        X = rng.normal(0, 1, (100, 5))
        y = X @ np.array([0.3, 0.2, 0.5, 0.0, 0.0]) + rng.normal(0, 0.1, 100)
        combiner = NNLSCombiner()
        weights = combiner.fit(X, y)
        assert (weights >= 0).all()

    def test_weights_sum_to_one(self):
        rng = np.random.default_rng(42)
        X = rng.normal(0, 1, (100, 3))
        y = X @ np.array([0.5, 0.3, 0.2]) + rng.normal(0, 0.1, 100)
        combiner = NNLSCombiner()
        weights = combiner.fit(X, y)
        assert abs(weights.sum() - 1.0) < 1e-6

    def test_correct_number_of_weights(self):
        rng = np.random.default_rng(42)
        X = rng.normal(0, 1, (100, 7))
        y = rng.normal(0, 1, 100)
        combiner = NNLSCombiner()
        weights = combiner.fit(X, y)
        assert len(weights) == 7

    def test_prefers_informative_signal(self):
        rng = np.random.default_rng(42)
        n = 500
        signal = rng.normal(0, 1, n)
        y = signal + rng.normal(0, 0.1, n)
        noise = rng.normal(0, 1, (n, 3))
        X = np.column_stack([signal, noise])
        combiner = NNLSCombiner()
        weights = combiner.fit(X, y)
        # Signal should get highest weight
        assert weights[0] > weights[1]
