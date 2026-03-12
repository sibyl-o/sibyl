"""Tests for target_permutation_test — null-distribution feature importance."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.shared.feature_testing import (
    PermutationResult,
    target_permutation_test,
)


@pytest.fixture
def rng():
    return np.random.RandomState(42)


@pytest.fixture
def dataset(rng):
    """100 samples, 5 features: 2 informative, 3 noise."""
    n = 100
    X = rng.randn(n, 5)
    y = (X[:, 0] + X[:, 1] > 0).astype(int)
    feature_names = ["signal_a", "signal_b", "noise_c", "noise_d", "noise_e"]
    return X, y, feature_names


class TestPermutationResult:
    def test_result_fields(self):
        r = PermutationResult(
            p_values={"a": 0.01, "b": 0.5},
            real_importances={"a": 0.8, "b": 0.1},
            n_permutations=20,
            significance_level=0.05,
        )
        assert r.significant == ["a"]
        assert r.insignificant == ["b"]

    def test_significant_empty_when_all_noise(self):
        r = PermutationResult(
            p_values={"a": 0.9, "b": 0.8},
            real_importances={"a": 0.01, "b": 0.02},
            n_permutations=20,
            significance_level=0.05,
        )
        assert r.significant == []
        assert set(r.insignificant) == {"a", "b"}


class TestTargetPermutationTest:
    def test_returns_permutation_result(self, dataset):
        X, y, names = dataset
        result = target_permutation_test(X, y, names, n_permutations=10)
        assert isinstance(result, PermutationResult)
        assert len(result.p_values) == 5
        assert result.n_permutations == 10

    def test_p_values_between_0_and_1(self, dataset):
        X, y, names = dataset
        result = target_permutation_test(X, y, names, n_permutations=10)
        for p in result.p_values.values():
            assert 0.0 <= p <= 1.0

    @pytest.mark.timeout(120)
    def test_signal_features_have_lower_p_values(self, dataset):
        X, y, names = dataset
        result = target_permutation_test(X, y, names, n_permutations=50)
        signal_p = max(result.p_values["signal_a"], result.p_values["signal_b"])
        noise_p = min(
            result.p_values["noise_c"],
            result.p_values["noise_d"],
            result.p_values["noise_e"],
        )
        assert noise_p >= signal_p

    def test_custom_significance_level(self, dataset):
        X, y, names = dataset
        result = target_permutation_test(
            X,
            y,
            names,
            n_permutations=20,
            significance_level=0.10,
        )
        assert result.significance_level == 0.10

    def test_respects_sample_weight(self, dataset, rng):
        X, y, names = dataset
        weights = rng.uniform(0.5, 1.5, size=len(y))
        result = target_permutation_test(
            X,
            y,
            names,
            n_permutations=10,
            sample_weight=weights,
        )
        assert len(result.p_values) == 5

    def test_minimum_permutations(self, dataset):
        X, y, names = dataset
        result = target_permutation_test(X, y, names, n_permutations=5)
        for p in result.p_values.values():
            assert p >= 0.0

    def test_real_importances_stored(self, dataset):
        X, y, names = dataset
        result = target_permutation_test(X, y, names, n_permutations=10)
        assert set(result.real_importances.keys()) == set(names)
        for v in result.real_importances.values():
            assert v >= 0.0

    def test_empty_features_raises(self):
        with pytest.raises(ValueError, match="features"):
            target_permutation_test(
                np.array([]).reshape(0, 0),
                np.array([]),
                [],
                n_permutations=5,
            )
