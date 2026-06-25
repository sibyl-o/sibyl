"""Tests for RFE stability selection."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.learning.rfe_stability import RFEStabilityResult, RFEStabilitySelector

# RFE fits XGBoost + sklearn estimators repeatedly. Under pytest-xdist `-n 4` on a
# contended box, concurrent trains starve cores / oversubscribe native thread pools
# and crash an xdist worker (execnet IOError) — a spurious red that surfaces as a
# different test each run. Same fix as tests/unit/risk/test_drawdown_predictor.py:
# `serial` runs these on a single worker (`-n 0`, split out of the `-n 4` pass by
# CI nightly.yml + pre-push pytest_changed.sh); `slow` grants timeout(180) headroom.
pytestmark = [pytest.mark.slow, pytest.mark.serial]

# Light XGBoost params for fast tests
_FAST_KWARGS = dict(n_estimators=10, max_depth=3)


class TestRFEStabilityResult:
    def test_importable(self) -> None:
        """Module loads and classes are accessible."""
        assert RFEStabilityResult is not None
        assert RFEStabilitySelector is not None

    def test_learning_init_export(self) -> None:
        """Available from sibyl.learning top-level import."""
        from sibyl.learning import RFEStabilityResult as R
        from sibyl.learning import RFEStabilitySelector as S

        assert R is RFEStabilityResult
        assert S is RFEStabilitySelector

    def test_result_selected_property(self) -> None:
        result = RFEStabilityResult(
            selected=["a", "b"],
            stability_scores={"a": 0.9, "b": 0.8, "c": 0.3},
            n_bootstrap=10,
            threshold=0.7,
        )
        assert result.selected == ["a", "b"]

    def test_result_empty_when_none_stable(self) -> None:
        result = RFEStabilityResult(
            selected=[],
            stability_scores={"a": 0.1, "b": 0.2},
            n_bootstrap=10,
            threshold=0.7,
        )
        assert result.selected == []


@pytest.mark.timeout(120)
class TestRFEStabilitySelector:
    def test_selector_init_defaults(self) -> None:
        selector = RFEStabilitySelector()
        assert selector._n_bootstrap == 30
        assert selector._stability_threshold == 0.7
        assert selector._n_features_to_select == 0.5
        assert selector._step == 0.1
        assert selector._random_state == 42

    def test_run_returns_result(self) -> None:
        """Synthetic data with informative + noise features."""
        rng = np.random.RandomState(42)
        n = 200
        # 3 informative features, 2 pure noise
        X_informative = rng.randn(n, 3)
        y = (X_informative[:, 0] + X_informative[:, 1] > 0).astype(float)
        X_noise = rng.randn(n, 2)
        X = np.hstack([X_informative, X_noise])
        feature_names = ["info_0", "info_1", "info_2", "noise_0", "noise_1"]

        selector = RFEStabilitySelector(
            n_bootstrap=3,
            n_features_to_select=0.5,
            stability_threshold=0.6,
            random_state=42,
            **_FAST_KWARGS,
        )
        result = selector.run(X, y, feature_names)

        assert isinstance(result, RFEStabilityResult)
        assert len(result.selected) > 0
        assert result.n_bootstrap == 3
        assert result.threshold == 0.6

    def test_stability_scores_range(self) -> None:
        """All stability scores should be in [0, 1]."""
        rng = np.random.RandomState(42)
        n = 100
        X = rng.randn(n, 5)
        y = (X[:, 0] > 0).astype(float)
        feature_names = [f"f{i}" for i in range(5)]

        selector = RFEStabilitySelector(
            n_bootstrap=3,
            random_state=42,
            **_FAST_KWARGS,
        )
        result = selector.run(X, y, feature_names)

        for score in result.stability_scores.values():
            assert 0.0 <= score <= 1.0

    def test_sample_weight_accepted(self) -> None:
        """Should run without error when sample_weight is provided."""
        rng = np.random.RandomState(42)
        n = 100
        X = rng.randn(n, 4)
        y = (X[:, 0] > 0).astype(float)
        weights = rng.uniform(0.5, 1.5, size=n)
        feature_names = [f"f{i}" for i in range(4)]

        selector = RFEStabilitySelector(
            n_bootstrap=3,
            random_state=42,
            **_FAST_KWARGS,
        )
        result = selector.run(X, y, feature_names, sample_weight=weights)
        assert isinstance(result, RFEStabilityResult)

    def test_fewer_than_5_features(self) -> None:
        """Edge case: very few features should still work."""
        rng = np.random.RandomState(42)
        n = 80
        X = rng.randn(n, 2)
        y = (X[:, 0] > 0).astype(float)
        feature_names = ["a", "b"]

        selector = RFEStabilitySelector(
            n_bootstrap=3,
            n_features_to_select=1,
            random_state=42,
            **_FAST_KWARGS,
        )
        result = selector.run(X, y, feature_names)
        assert isinstance(result, RFEStabilityResult)
        assert len(result.stability_scores) == 2

    def test_deterministic_with_seed(self) -> None:
        """Same seed should produce identical results."""
        rng = np.random.RandomState(42)
        n = 100
        X = rng.randn(n, 5)
        y = (X[:, 0] + X[:, 1] > 0).astype(float)
        feature_names = [f"f{i}" for i in range(5)]

        selector1 = RFEStabilitySelector(
            n_bootstrap=3,
            random_state=123,
            **_FAST_KWARGS,
        )
        result1 = selector1.run(X, y, feature_names)

        selector2 = RFEStabilitySelector(
            n_bootstrap=3,
            random_state=123,
            **_FAST_KWARGS,
        )
        result2 = selector2.run(X, y, feature_names)

        assert result1.selected == result2.selected
        assert result1.stability_scores == result2.stability_scores
