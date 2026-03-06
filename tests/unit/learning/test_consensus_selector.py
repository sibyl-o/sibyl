"""Tests for ConsensusFeatureSelector."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.learning.consensus_selector import ConsensusFeatureSelector, ConsensusResult


class TestConsensusResult:
    """Tests for the ConsensusResult dataclass."""

    def test_rejected_complement(self):
        """Rejected features should be those below threshold."""
        result = ConsensusResult(
            selected=["f1", "f3"],
            scores={"f1": 0.9, "f2": 0.3, "f3": 0.7, "f4": 0.1},
            n_models=10,
            threshold=0.7,
            rank_cutoff_pct=0.5,
        )
        assert set(result.rejected) == {"f2", "f4"}

    def test_selected_and_rejected_partition(self):
        """Selected + rejected should cover all features."""
        scores = {"f1": 0.9, "f2": 0.5, "f3": 0.7}
        result = ConsensusResult(
            selected=["f1", "f3"],
            scores=scores,
            n_models=10,
            threshold=0.7,
            rank_cutoff_pct=0.5,
        )
        all_features = set(scores.keys())
        assert set(result.selected) | set(result.rejected) == all_features


# Minimal XGB params to stay under 30s timeout with parallel workers
_FAST = dict(n_models=2, n_estimators=5, max_depth=2, random_state=42, subsample_frac=0.8)


@pytest.mark.timeout(60)
class TestConsensusFeatureSelector:
    """Tests for the consensus selection algorithm."""

    @pytest.fixture
    def strong_signal_data(self):
        """Create data where f0 and f1 are strong, f2-f4 are noise."""
        rng = np.random.default_rng(42)
        n = 60
        X = rng.normal(size=(n, 5))
        logits = 3.0 * X[:, 0] + 2.0 * X[:, 1]
        y = (logits > 0).astype(np.float64)
        names = [f"f{i}" for i in range(5)]
        return X, y, names

    def test_selects_informative_features(self, strong_signal_data):
        """Strong features should have high consensus scores."""
        X, y, names = strong_signal_data
        selector = ConsensusFeatureSelector(threshold=0.5, rank_cutoff_pct=0.5, **_FAST)
        result = selector.run(X, y, names)
        assert "f0" in result.selected
        assert result.scores["f0"] > 0.5

    def test_noise_features_lower_than_signal(self, strong_signal_data):
        """Signal features should score higher than noise average."""
        X, y, names = strong_signal_data
        selector = ConsensusFeatureSelector(threshold=0.5, rank_cutoff_pct=0.4, **_FAST)
        result = selector.run(X, y, names)
        noise_avg = np.mean([result.scores[f"f{i}"] for i in range(2, 5)])
        assert result.scores["f0"] >= noise_avg

    def test_threshold_controls_stringency(self, strong_signal_data):
        """Higher threshold should select fewer or equal features."""
        X, y, names = strong_signal_data
        loose = ConsensusFeatureSelector(threshold=0.0, rank_cutoff_pct=0.5, **_FAST)
        strict = ConsensusFeatureSelector(threshold=1.0, rank_cutoff_pct=0.5, **_FAST)
        loose_result = loose.run(X, y, names)
        strict_result = strict.run(X, y, names)
        assert len(strict_result.selected) <= len(loose_result.selected)

    def test_scores_in_unit_interval(self, strong_signal_data):
        """All consensus scores should be between 0 and 1."""
        X, y, names = strong_signal_data
        selector = ConsensusFeatureSelector(**_FAST)
        result = selector.run(X, y, names)
        for score in result.scores.values():
            assert 0.0 <= score <= 1.0

    def test_n_models_stored(self, strong_signal_data):
        """Result should record the number of models used."""
        X, y, names = strong_signal_data
        selector = ConsensusFeatureSelector(**_FAST)
        result = selector.run(X, y, names)
        assert result.n_models == 2

    def test_deterministic_with_same_seed(self, strong_signal_data):
        """Same random_state should produce identical results."""
        X, y, names = strong_signal_data
        kw = dict(n_models=2, n_estimators=5, max_depth=2, random_state=123)
        r1 = ConsensusFeatureSelector(**kw).run(X, y, names)
        r2 = ConsensusFeatureSelector(**kw).run(X, y, names)
        assert r1.selected == r2.selected
        assert r1.scores == r2.scores

    def test_regression_mode(self):
        """Regression mode should work with continuous targets."""
        rng = np.random.default_rng(42)
        X = rng.normal(size=(60, 4))
        y = 5.0 * X[:, 0] + rng.normal(scale=0.1, size=60)
        names = [f"f{i}" for i in range(4)]
        selector = ConsensusFeatureSelector(threshold=0.5, mode="regression", **_FAST)
        result = selector.run(X, y, names)
        assert result.scores["f0"] == max(result.scores.values())

    def test_sample_weight_accepted(self, strong_signal_data):
        """Sample weights should be forwarded to XGBoost."""
        X, y, names = strong_signal_data
        weights = np.ones(len(y))
        selector = ConsensusFeatureSelector(**_FAST)
        result = selector.run(X, y, names, sample_weight=weights)
        assert len(result.scores) == 5

    def test_feature_name_mismatch_raises(self):
        """Mismatched X columns and feature_names should raise ValueError."""
        X = np.zeros((10, 5))
        y = np.zeros(10)
        with pytest.raises(ValueError, match="5 columns but 3 feature names"):
            ConsensusFeatureSelector().run(X, y, ["f1", "f2", "f3"])

    def test_single_feature(self):
        """Should work with a single feature."""
        rng = np.random.default_rng(42)
        X = rng.normal(size=(40, 1))
        y = (X[:, 0] > 0).astype(float)
        selector = ConsensusFeatureSelector(threshold=0.5, **_FAST)
        result = selector.run(X, y, ["only_feature"])
        assert result.scores["only_feature"] == 1.0
        assert "only_feature" in result.selected

    def test_zero_threshold_selects_all(self, strong_signal_data):
        """threshold=0.0 should select all features."""
        X, y, names = strong_signal_data
        selector = ConsensusFeatureSelector(threshold=0.0, **_FAST)
        result = selector.run(X, y, names)
        assert len(result.selected) == len(names)
