"""Tests for ActiveLearner — pool-based active learning query strategies."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.learning.active_learning import (
    ActiveLearner,
    ActiveLearnerConfig,
    QueryResult,
)


# ===========================================================================
# Config defaults
# ===========================================================================


class TestActiveLearnerConfig:
    def test_config_defaults(self):
        cfg = ActiveLearnerConfig()
        assert cfg.strategy == "entropy"
        assert cfg.query_budget == 50
        assert cfg.min_uncertainty == 0.3

    def test_invalid_budget_raises(self):
        with pytest.raises(ValueError, match="query_budget"):
            ActiveLearnerConfig(query_budget=0)

    def test_negative_min_uncertainty_raises(self):
        with pytest.raises(ValueError, match="min_uncertainty"):
            ActiveLearnerConfig(min_uncertainty=-0.1)


# ===========================================================================
# Entropy sampling
# ===========================================================================


class TestEntropySampling:
    def test_entropy_at_half(self):
        learner = ActiveLearner()
        result = learner.entropy_sampling(np.array([0.5]))
        assert result[0] == pytest.approx(np.log(2), abs=1e-6)  # ln(2) ~ 0.693

    def test_entropy_at_extremes(self):
        learner = ActiveLearner()
        result = learner.entropy_sampling(np.array([0.0, 1.0]))
        assert result[0] == pytest.approx(0.0, abs=1e-6)
        assert result[1] == pytest.approx(0.0, abs=1e-6)

    def test_entropy_symmetric(self):
        learner = ActiveLearner()
        result = learner.entropy_sampling(np.array([0.3, 0.7]))
        assert result[0] == pytest.approx(result[1], abs=1e-10)


# ===========================================================================
# Margin sampling
# ===========================================================================


class TestMarginSampling:
    def test_margin_at_half(self):
        learner = ActiveLearner()
        result = learner.margin_sampling(np.array([0.5]))
        assert result[0] == pytest.approx(1.0)

    def test_margin_at_extremes(self):
        learner = ActiveLearner()
        result = learner.margin_sampling(np.array([0.0, 1.0]))
        assert result[0] == pytest.approx(0.0)
        assert result[1] == pytest.approx(0.0)

    def test_margin_symmetric(self):
        learner = ActiveLearner()
        result = learner.margin_sampling(np.array([0.2, 0.8]))
        assert result[0] == pytest.approx(result[1])


# ===========================================================================
# Least confident sampling
# ===========================================================================


class TestLeastConfidentSampling:
    def test_least_confident_at_half(self):
        learner = ActiveLearner()
        result = learner.least_confident_sampling(np.array([0.5]))
        assert result[0] == pytest.approx(0.5)

    def test_least_confident_near_certain(self):
        learner = ActiveLearner()
        result = learner.least_confident_sampling(np.array([0.9]))
        assert result[0] == pytest.approx(0.1)

    def test_least_confident_at_extremes(self):
        learner = ActiveLearner()
        result = learner.least_confident_sampling(np.array([0.0, 1.0]))
        assert result[0] == pytest.approx(0.0)
        assert result[1] == pytest.approx(0.0)


# ===========================================================================
# Query respects budget
# ===========================================================================


class TestQueryBudget:
    def test_query_respects_budget(self):
        rng = np.random.default_rng(42)
        probs = rng.uniform(0.0, 1.0, size=100)
        learner = ActiveLearner(ActiveLearnerConfig(query_budget=10, min_uncertainty=0.0))
        result = learner.query(probs, budget=10)
        assert len(result.indices) == 10
        assert len(result.uncertainties) == 10

    def test_budget_override(self):
        rng = np.random.default_rng(42)
        probs = rng.uniform(0.0, 1.0, size=100)
        learner = ActiveLearner(ActiveLearnerConfig(query_budget=50, min_uncertainty=0.0))
        result = learner.query(probs, budget=5)
        assert len(result.indices) == 5

    def test_budget_larger_than_pool(self):
        probs = np.array([0.5, 0.5, 0.5])
        learner = ActiveLearner(ActiveLearnerConfig(query_budget=100, min_uncertainty=0.0))
        result = learner.query(probs)
        assert len(result.indices) == 3

    def test_result_sorted_by_descending_uncertainty(self):
        probs = np.array([0.1, 0.3, 0.5, 0.7, 0.9])
        learner = ActiveLearner(ActiveLearnerConfig(strategy="entropy", min_uncertainty=0.0))
        result = learner.query(probs)
        # Uncertainties should be in descending order
        for i in range(len(result.uncertainties) - 1):
            assert result.uncertainties[i] >= result.uncertainties[i + 1]


# ===========================================================================
# Min uncertainty filtering
# ===========================================================================


class TestMinUncertaintyFilter:
    def test_query_filters_min_uncertainty(self):
        # Probabilities near 0 or 1 have low uncertainty; near 0.5 have high
        probs = np.array([0.01, 0.99, 0.5, 0.5, 0.02, 0.98])
        learner = ActiveLearner(
            ActiveLearnerConfig(
                strategy="margin",
                query_budget=100,
                min_uncertainty=0.9,
            )
        )
        result = learner.query(probs)
        # Only p=0.5 samples have margin=1.0 >= 0.9
        assert len(result.indices) == 2
        assert all(u >= 0.9 for u in result.uncertainties)

    def test_high_threshold_excludes_all(self):
        probs = np.array([0.0, 0.1, 0.9, 1.0])
        learner = ActiveLearner(
            ActiveLearnerConfig(
                strategy="least_confident",
                min_uncertainty=0.99,
            )
        )
        result = learner.query(probs)
        assert len(result.indices) == 0

    def test_zero_threshold_includes_all(self):
        rng = np.random.default_rng(99)
        probs = rng.uniform(0.0, 1.0, size=20)
        learner = ActiveLearner(
            ActiveLearnerConfig(
                query_budget=100,
                min_uncertainty=0.0,
            )
        )
        result = learner.query(probs)
        assert len(result.indices) == 20


# ===========================================================================
# Edge cases
# ===========================================================================


class TestEdgeCases:
    def test_empty_array(self):
        learner = ActiveLearner()
        result = learner.query(np.array([]))
        assert result.indices == []
        assert result.uncertainties == []
        assert result.strategy_used == "entropy"

    def test_single_sample(self):
        learner = ActiveLearner(ActiveLearnerConfig(min_uncertainty=0.0))
        result = learner.query(np.array([0.5]))
        assert len(result.indices) == 1
        assert result.indices[0] == 0

    def test_strategy_recorded_in_result(self):
        learner = ActiveLearner(ActiveLearnerConfig(strategy="margin", min_uncertainty=0.0))
        result = learner.query(np.array([0.5]))
        assert result.strategy_used == "margin"

    def test_query_result_is_frozen(self):
        result = QueryResult(indices=[0], uncertainties=[0.5], strategy_used="entropy")
        with pytest.raises(AttributeError):
            result.indices = [1]  # type: ignore[misc]

    def test_all_strategies_produce_results(self):
        rng = np.random.default_rng(7)
        probs = rng.uniform(0.0, 1.0, size=50)
        for strategy in ("entropy", "margin", "least_confident"):
            learner = ActiveLearner(
                ActiveLearnerConfig(
                    strategy=strategy,
                    min_uncertainty=0.0,  # type: ignore[arg-type]
                )
            )
            result = learner.query(probs, budget=5)
            assert len(result.indices) == 5
            assert result.strategy_used == strategy
