"""Tests for HardwareAwareEnsemblePruner — latency-budgeted ensemble pruning."""

from __future__ import annotations

import time

import numpy as np
import pytest

from sibyl.learning.ensemble_pruning import (
    EnsemblePruningConfig,
    ExpertProfile,
    HardwareAwareEnsemblePruner,
    PruningResult,
)


# ===========================================================================
# Config
# ===========================================================================


class TestConfig:
    def test_defaults(self):
        cfg = EnsemblePruningConfig()
        assert cfg.latency_budget_ms == 100.0
        assert cfg.min_experts == 2
        assert cfg.profiling_samples == 50
        assert cfg.accuracy_weight == 0.7
        assert cfg.latency_weight == 0.3

    def test_custom_values(self):
        cfg = EnsemblePruningConfig(
            latency_budget_ms=50.0,
            min_experts=1,
            profiling_samples=10,
            accuracy_weight=0.6,
            latency_weight=0.4,
        )
        assert cfg.latency_budget_ms == 50.0
        assert cfg.min_experts == 1
        assert cfg.profiling_samples == 10
        assert cfg.accuracy_weight == 0.6
        assert cfg.latency_weight == 0.4

    def test_frozen(self):
        cfg = EnsemblePruningConfig()
        with pytest.raises(AttributeError):
            cfg.latency_budget_ms = 200.0  # type: ignore[misc]


# ===========================================================================
# ExpertProfile
# ===========================================================================


class TestExpertProfile:
    def test_creation(self):
        ep = ExpertProfile(name="xgb", latency_ms=10.0, accuracy=0.85)
        assert ep.name == "xgb"
        assert ep.latency_ms == 10.0
        assert ep.accuracy == 0.85
        assert ep.predictions is None

    def test_with_predictions(self):
        preds = np.array([0.1, 0.9, 0.5])
        ep = ExpertProfile(name="tft", latency_ms=20.0, accuracy=0.88, predictions=preds)
        assert ep.predictions is not None
        np.testing.assert_array_equal(ep.predictions, preds)

    def test_mutable(self):
        ep = ExpertProfile(name="a", latency_ms=1.0, accuracy=0.5)
        ep.latency_ms = 2.0
        assert ep.latency_ms == 2.0


# ===========================================================================
# PruningResult
# ===========================================================================


class TestPruningResult:
    def test_creation(self):
        result = PruningResult(
            kept_experts=["a", "b"],
            dropped_experts=["c"],
            total_latency_ms=50.0,
            accuracy_delta=-0.01,
            speedup_ratio=2.0,
            kept_profiles=[],
        )
        assert result.kept_experts == ["a", "b"]
        assert result.dropped_experts == ["c"]
        assert result.total_latency_ms == 50.0
        assert result.accuracy_delta == pytest.approx(-0.01)
        assert result.speedup_ratio == pytest.approx(2.0)

    def test_mutable(self):
        result = PruningResult(
            kept_experts=[],
            dropped_experts=[],
            total_latency_ms=0.0,
            accuracy_delta=0.0,
            speedup_ratio=1.0,
            kept_profiles=[],
        )
        result.kept_experts = ["x"]
        assert result.kept_experts == ["x"]


# ===========================================================================
# Prune — main method
# ===========================================================================


class TestPrune:
    def test_three_experts_within_budget(self):
        """All fit — nothing pruned."""
        experts = [
            ExpertProfile(name="a", latency_ms=10.0, accuracy=0.90),
            ExpertProfile(name="b", latency_ms=20.0, accuracy=0.85),
            ExpertProfile(name="c", latency_ms=15.0, accuracy=0.88),
        ]
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(latency_budget_ms=100.0)
        )
        result = pruner.prune(experts)
        assert len(result.kept_experts) == 3
        assert result.dropped_experts == []
        assert result.total_latency_ms == pytest.approx(45.0)
        assert result.speedup_ratio == pytest.approx(1.0)

    def test_five_experts_over_budget_prunes_to_budget(self):
        """Budget forces pruning — total latency must decrease."""
        experts = [
            ExpertProfile(name="a", latency_ms=10.0, accuracy=0.90),
            ExpertProfile(name="b", latency_ms=30.0, accuracy=0.70),
            ExpertProfile(name="c", latency_ms=25.0, accuracy=0.75),
            ExpertProfile(name="d", latency_ms=40.0, accuracy=0.65),
            ExpertProfile(name="e", latency_ms=15.0, accuracy=0.88),
        ]
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(latency_budget_ms=50.0, min_experts=2)
        )
        result = pruner.prune(experts)
        assert result.total_latency_ms <= 50.0
        assert len(result.kept_experts) >= 2
        assert len(result.dropped_experts) > 0
        assert result.speedup_ratio > 1.0

    def test_min_experts_respected(self):
        """Even if budget cannot be met, min_experts are kept."""
        experts = [
            ExpertProfile(name="a", latency_ms=80.0, accuracy=0.90),
            ExpertProfile(name="b", latency_ms=70.0, accuracy=0.85),
            ExpertProfile(name="c", latency_ms=60.0, accuracy=0.80),
        ]
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(latency_budget_ms=10.0, min_experts=2)
        )
        result = pruner.prune(experts)
        assert len(result.kept_experts) == 2
        # Budget NOT met, but min_experts honoured
        assert result.total_latency_ms > 10.0

    def test_all_fast_no_pruning(self):
        """Everything is fast — nothing to prune."""
        experts = [
            ExpertProfile(name="a", latency_ms=1.0, accuracy=0.90),
            ExpertProfile(name="b", latency_ms=2.0, accuracy=0.85),
            ExpertProfile(name="c", latency_ms=3.0, accuracy=0.80),
        ]
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(latency_budget_ms=100.0)
        )
        result = pruner.prune(experts)
        assert len(result.kept_experts) == 3
        assert result.dropped_experts == []


# ===========================================================================
# Profile expert
# ===========================================================================


class TestProfileExpert:
    def test_timing_works(self):
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(profiling_samples=5)
        )
        X = np.random.default_rng(42).standard_normal((10, 3))

        def fast_fn(x: np.ndarray) -> np.ndarray:
            return x.mean(axis=1)

        profile = pruner.profile_expert(fast_fn, X, name="fast")
        assert profile.name == "fast"
        assert profile.latency_ms >= 0.0
        assert profile.predictions is not None
        assert len(profile.predictions) == 10

    def test_fast_function(self):
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(profiling_samples=10)
        )
        X = np.ones((5, 2))

        profile = pruner.profile_expert(lambda x: x.sum(axis=1), X, name="sum")
        # Should be very fast (< 10 ms typically)
        assert profile.latency_ms < 100.0

    def test_slow_function(self):
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(profiling_samples=3)
        )
        X = np.ones((5, 2))

        def slow_fn(x: np.ndarray) -> np.ndarray:
            time.sleep(0.005)  # 5 ms
            return x.mean(axis=1)

        profile = pruner.profile_expert(slow_fn, X, name="slow")
        # Must be at least ~5 ms
        assert profile.latency_ms >= 3.0


# ===========================================================================
# Value score
# ===========================================================================


class TestValueScore:
    def test_high_accuracy_fast_is_high(self):
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(latency_budget_ms=100.0)
        )
        profile = ExpertProfile(name="good", latency_ms=5.0, accuracy=0.95)
        score = pruner._compute_value_score(profile)
        # 0.7*0.95 - 0.3*(5/100) = 0.665 - 0.015 = 0.65
        assert score == pytest.approx(0.65, abs=1e-6)

    def test_low_accuracy_slow_is_low(self):
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(latency_budget_ms=100.0)
        )
        profile = ExpertProfile(name="bad", latency_ms=90.0, accuracy=0.50)
        score = pruner._compute_value_score(profile)
        # 0.7*0.50 - 0.3*(90/100) = 0.35 - 0.27 = 0.08
        assert score == pytest.approx(0.08, abs=1e-6)

    def test_higher_accuracy_scores_higher(self):
        pruner = HardwareAwareEnsemblePruner()
        fast_good = ExpertProfile(name="fg", latency_ms=10.0, accuracy=0.95)
        fast_bad = ExpertProfile(name="fb", latency_ms=10.0, accuracy=0.50)
        assert pruner._compute_value_score(fast_good) > pruner._compute_value_score(fast_bad)


# ===========================================================================
# Greedy prune internals
# ===========================================================================


class TestGreedyPrune:
    def test_removes_worst_first(self):
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(latency_budget_ms=30.0, min_experts=1)
        )
        profiles = [
            ExpertProfile(name="best", latency_ms=10.0, accuracy=0.95),
            ExpertProfile(name="mid", latency_ms=15.0, accuracy=0.80),
            ExpertProfile(name="worst", latency_ms=20.0, accuracy=0.50),
        ]
        kept, dropped = pruner._greedy_prune(list(profiles))
        # "worst" has lowest value score and should be dropped first
        dropped_names = [d.name for d in dropped]
        assert "worst" in dropped_names

    def test_stops_at_min_experts(self):
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(latency_budget_ms=1.0, min_experts=3)
        )
        profiles = [
            ExpertProfile(name="a", latency_ms=50.0, accuracy=0.90),
            ExpertProfile(name="b", latency_ms=40.0, accuracy=0.85),
            ExpertProfile(name="c", latency_ms=30.0, accuracy=0.80),
            ExpertProfile(name="d", latency_ms=20.0, accuracy=0.70),
        ]
        kept, dropped = pruner._greedy_prune(list(profiles))
        assert len(kept) == 3
        assert len(dropped) == 1


# ===========================================================================
# Ensemble accuracy
# ===========================================================================


class TestEnsembleAccuracy:
    def test_with_predictions_majority_vote(self):
        pruner = HardwareAwareEnsemblePruner()
        y_val = np.array([1, 0, 1, 0, 1])
        experts = [
            ExpertProfile(name="a", latency_ms=1.0, accuracy=0.0,
                          predictions=np.array([0.9, 0.1, 0.8, 0.2, 0.7])),
            ExpertProfile(name="b", latency_ms=1.0, accuracy=0.0,
                          predictions=np.array([0.8, 0.3, 0.9, 0.1, 0.6])),
            ExpertProfile(name="c", latency_ms=1.0, accuracy=0.0,
                          predictions=np.array([0.7, 0.2, 0.6, 0.4, 0.8])),
        ]
        acc = pruner._compute_ensemble_accuracy(experts, y_val)
        # Majority vote: all predict [1, 0, 1, 0, 1] → 100% accuracy
        assert acc == pytest.approx(1.0)

    def test_without_predictions_uses_mean(self):
        pruner = HardwareAwareEnsemblePruner()
        experts = [
            ExpertProfile(name="a", latency_ms=1.0, accuracy=0.80),
            ExpertProfile(name="b", latency_ms=1.0, accuracy=0.90),
        ]
        acc = pruner._compute_ensemble_accuracy(experts, y_val=None)
        assert acc == pytest.approx(0.85)

    def test_partial_predictions_uses_mean(self):
        """If only some experts have predictions, fall back to mean."""
        pruner = HardwareAwareEnsemblePruner()
        experts = [
            ExpertProfile(name="a", latency_ms=1.0, accuracy=0.80,
                          predictions=np.array([0.9, 0.1])),
            ExpertProfile(name="b", latency_ms=1.0, accuracy=0.90),
        ]
        acc = pruner._compute_ensemble_accuracy(experts, y_val=np.array([1, 0]))
        # Partial preds → falls back to mean accuracy
        assert acc == pytest.approx(0.85)


# ===========================================================================
# Edge cases
# ===========================================================================


class TestEdgeCases:
    def test_single_expert(self):
        """Single expert is kept regardless of budget."""
        experts = [
            ExpertProfile(name="solo", latency_ms=200.0, accuracy=0.90),
        ]
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(latency_budget_ms=10.0, min_experts=1)
        )
        result = pruner.prune(experts)
        assert result.kept_experts == ["solo"]
        assert result.dropped_experts == []

    def test_empty_list(self):
        pruner = HardwareAwareEnsemblePruner()
        result = pruner.prune([])
        assert result.kept_experts == []
        assert result.dropped_experts == []
        assert result.total_latency_ms == 0.0
        assert result.speedup_ratio == 1.0

    def test_all_same_latency(self):
        """When latency is identical, lowest accuracy is pruned first."""
        experts = [
            ExpertProfile(name="high", latency_ms=30.0, accuracy=0.95),
            ExpertProfile(name="mid", latency_ms=30.0, accuracy=0.80),
            ExpertProfile(name="low", latency_ms=30.0, accuracy=0.60),
        ]
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(latency_budget_ms=50.0, min_experts=1)
        )
        result = pruner.prune(experts)
        # "low" accuracy → lowest value score → dropped first
        assert "low" in result.dropped_experts
        assert "high" in result.kept_experts

    def test_accuracy_delta_when_best_kept(self):
        """Dropping a lower-accuracy expert can raise mean accuracy."""
        experts = [
            ExpertProfile(name="a", latency_ms=10.0, accuracy=0.95),
            ExpertProfile(name="b", latency_ms=80.0, accuracy=0.90),
        ]
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(latency_budget_ms=20.0, min_experts=1)
        )
        result = pruner.prune(experts)
        assert len(result.kept_experts) == 1
        assert result.kept_experts == ["a"]
        # Original mean = 0.925, kept mean = 0.95 → positive delta
        assert result.accuracy_delta == pytest.approx(0.025, abs=1e-6)

    def test_prune_returns_correct_profiles(self):
        experts = [
            ExpertProfile(name="a", latency_ms=5.0, accuracy=0.90),
            ExpertProfile(name="b", latency_ms=10.0, accuracy=0.85),
        ]
        pruner = HardwareAwareEnsemblePruner(
            EnsemblePruningConfig(latency_budget_ms=100.0)
        )
        result = pruner.prune(experts)
        assert len(result.kept_profiles) == 2
        assert result.kept_profiles[0].name in ("a", "b")
