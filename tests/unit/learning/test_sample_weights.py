"""Tests for sample uniqueness weights and sequential bootstrap (De Prado AFML Ch.4)."""

import numpy as np
import pytest

from sibyl.learning.sample_weights import compute_uniqueness, sequential_bootstrap


class TestComputeUniqueness:
    """Test compute_uniqueness: inverse average concurrency weighting."""

    def test_non_overlapping_samples_all_unique(self):
        """Non-overlapping labels should all have uniqueness ~= 1.0."""
        starts = np.array([0, 10, 20])
        ends = np.array([10, 20, 30])
        weights = compute_uniqueness(starts, ends)
        assert weights.shape == (3,)
        np.testing.assert_allclose(weights, [1.0, 1.0, 1.0], atol=0.01)

    def test_fully_overlapping_samples_equal_weight(self):
        """Fully overlapping labels should all have equal weight.

        Raw uniqueness is 1/3 each, but after normalization (sum=n=3)
        each gets weight 1.0.  The key property: they're all equal.
        """
        starts = np.array([0, 0, 0])
        ends = np.array([100, 100, 100])
        weights = compute_uniqueness(starts, ends)
        # All equal after normalization
        np.testing.assert_allclose(weights, [1.0, 1.0, 1.0], atol=0.01)
        assert abs(weights.sum() - 3) < 0.01

    def test_partial_overlap(self):
        """Partially overlapping: first overlaps second, third is isolated."""
        starts = np.array([0, 5, 20])
        ends = np.array([10, 15, 30])
        weights = compute_uniqueness(starts, ends)
        # Samples 0 and 1 overlap in [5,10), so their uniqueness < 1
        # Sample 2 is isolated, uniqueness = 1
        assert weights[2] > weights[0]
        assert weights[2] > weights[1]

    def test_weights_sum_to_n(self):
        """Weights should be normalized so sum = n."""
        rng = np.random.RandomState(42)
        n = 50
        starts = rng.randint(0, 100, n)
        ends = starts + rng.randint(5, 30, n)
        weights = compute_uniqueness(starts, ends)
        assert abs(weights.sum() - n) < 0.01

    def test_single_sample(self):
        """Single sample should have weight 1.0."""
        weights = compute_uniqueness(np.array([0]), np.array([10]))
        assert weights.shape == (1,)
        np.testing.assert_allclose(weights, [1.0])

    def test_empty_raises(self):
        """Empty arrays should raise ValueError."""
        with pytest.raises(ValueError, match="at least 1"):
            compute_uniqueness(np.array([]), np.array([]))

    def test_mismatched_lengths_raises(self):
        """Mismatched start/end lengths should raise ValueError."""
        with pytest.raises(ValueError, match="same length"):
            compute_uniqueness(np.array([0, 1]), np.array([10]))


class TestSequentialBootstrap:
    """Test sequential_bootstrap: uniqueness-weighted resampling (AFML Eq. 4.5)."""

    def test_returns_correct_shape(self):
        """Bootstrap should return n_samples indices."""
        starts = np.array([0, 10, 20, 30, 40])
        ends = np.array([15, 25, 35, 45, 55])
        idx = sequential_bootstrap(starts, ends, n_samples=5, random_state=42)
        assert idx.shape == (5,)
        assert idx.dtype in (np.int64, np.int32, np.intp)

    def test_indices_in_range(self):
        """All returned indices should be in [0, n)."""
        starts = np.array([0, 5, 10, 15, 20])
        ends = np.array([10, 15, 20, 25, 30])
        idx = sequential_bootstrap(starts, ends, random_state=42)
        assert np.all(idx >= 0)
        assert np.all(idx < 5)

    def test_non_overlapping_uniform(self):
        """Non-overlapping samples: bootstrap should approximate uniform."""
        starts = np.array([0, 100, 200, 300, 400])
        ends = np.array([50, 150, 250, 350, 450])
        counts = np.zeros(5)
        for seed in range(100):
            idx = sequential_bootstrap(starts, ends, random_state=seed)
            for i in idx:
                counts[i] += 1
        assert np.all(counts > 20), f"Some indices never drawn: {counts}"

    def test_custom_n_samples(self):
        """Custom n_samples should work."""
        starts = np.array([0, 10, 20])
        ends = np.array([10, 20, 30])
        idx = sequential_bootstrap(starts, ends, n_samples=10, random_state=42)
        assert idx.shape == (10,)

    def test_deterministic_with_seed(self):
        """Same random_state should produce same result."""
        starts = np.array([0, 5, 10, 15])
        ends = np.array([10, 15, 20, 25])
        idx1 = sequential_bootstrap(starts, ends, random_state=42)
        idx2 = sequential_bootstrap(starts, ends, random_state=42)
        np.testing.assert_array_equal(idx1, idx2)

    def test_single_sample(self):
        """Single sample bootstrap should return [0]."""
        idx = sequential_bootstrap(np.array([0]), np.array([10]))
        np.testing.assert_array_equal(idx, [0])
