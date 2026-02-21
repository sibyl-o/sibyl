"""Tests for PCADriftDetector — PCA-based feature drift detection."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from sibyl.learning.feature_drift import FeatureDriftResult, PCADriftDetector


def _make_training_data(
    n_samples: int = 100,
    n_features: int = 10,
    seed: int = 42,
) -> np.ndarray:
    """Generate well-structured training data."""
    rng = np.random.default_rng(seed)
    return rng.standard_normal((n_samples, n_features))


class TestInit:
    def test_default_construction(self):
        detector = PCADriftDetector()
        assert not detector._fitted

    def test_custom_params(self):
        detector = PCADriftDetector(n_components=3, threshold_k=2.0)
        assert detector._n_components_param == 3
        assert detector._threshold_k == 2.0


class TestFit:
    def test_fit_sets_state(self):
        detector = PCADriftDetector(n_components=0.95)
        X = _make_training_data()
        detector.fit(X)
        assert detector._fitted
        assert detector._n_features == 10
        assert detector._n_components > 0
        assert detector._threshold > 0

    def test_fit_with_int_components(self):
        detector = PCADriftDetector(n_components=3)
        X = _make_training_data()
        detector.fit(X)
        assert detector._n_components == 3

    def test_fit_with_float_components(self):
        detector = PCADriftDetector(n_components=0.90)
        X = _make_training_data()
        detector.fit(X)
        assert detector._n_components <= 10

    def test_fit_rejects_1d(self):
        detector = PCADriftDetector()
        with pytest.raises(ValueError, match="2D"):
            detector.fit(np.array([1.0, 2.0, 3.0]))

    def test_fit_rejects_single_sample(self):
        detector = PCADriftDetector()
        with pytest.raises(ValueError, match="at least 2"):
            detector.fit(np.array([[1.0, 2.0, 3.0]]))


class TestNoFitSafe:
    def test_check_before_fit_raises(self):
        detector = PCADriftDetector()
        with pytest.raises(RuntimeError, match="must call fit"):
            detector.check(np.array([[1.0, 2.0]]))

    def test_reconstruction_error_before_fit_raises(self):
        detector = PCADriftDetector()
        with pytest.raises(RuntimeError, match="must call fit"):
            detector.reconstruction_error(np.array([[1.0, 2.0]]))

    def test_save_before_fit_raises(self):
        detector = PCADriftDetector()
        with pytest.raises(RuntimeError, match="must call fit"):
            detector.save(Path("/tmp/test.json"))


class TestInDistribution:
    def test_training_data_not_drifting(self):
        detector = PCADriftDetector(n_components=0.95, threshold_k=3.0)
        X = _make_training_data()
        detector.fit(X)
        # Check a random sample from the same distribution
        rng = np.random.default_rng(99)
        X_test = rng.standard_normal((20, 10))
        result = detector.check(X_test)
        assert not result.is_drifting

    def test_single_sample_check(self):
        detector = PCADriftDetector(n_components=0.95, threshold_k=3.0)
        X = _make_training_data()
        detector.fit(X)
        rng = np.random.default_rng(99)
        sample = rng.standard_normal(10)
        result = detector.check(sample)
        assert isinstance(result, FeatureDriftResult)
        assert not result.is_drifting


class TestOutOfDistribution:
    def test_shifted_data_is_drifting(self):
        detector = PCADriftDetector(n_components=0.95, threshold_k=3.0)
        X = _make_training_data()
        detector.fit(X)
        # Shift features far from training distribution
        X_ood = _make_training_data(seed=99) + 100.0
        result = detector.check(X_ood)
        assert result.is_drifting
        assert result.reconstruction_error > result.threshold

    def test_scaled_data_is_drifting(self):
        detector = PCADriftDetector(n_components=0.95, threshold_k=3.0)
        X = _make_training_data()
        detector.fit(X)
        X_ood = _make_training_data(seed=99) * 50.0
        result = detector.check(X_ood)
        assert result.is_drifting

    def test_orthogonal_features_are_drifting(self):
        """Features in the null space of PCA should have high reconstruction error."""
        detector = PCADriftDetector(n_components=3, threshold_k=3.0)
        rng = np.random.default_rng(42)
        # Training data: mainly in first 3 dimensions
        X = np.zeros((100, 10))
        X[:, :3] = rng.standard_normal((100, 3)) * 10
        X[:, 3:] = rng.standard_normal((100, 7)) * 0.01
        detector.fit(X)

        # Test data: energy in dimensions 4-10 (orthogonal to principal subspace)
        X_ood = np.zeros((20, 10))
        X_ood[:, 3:] = rng.standard_normal((20, 7)) * 10
        result = detector.check(X_ood)
        assert result.is_drifting


class TestSingleFeature:
    def test_single_feature_works(self):
        detector = PCADriftDetector(n_components=1)
        rng = np.random.default_rng(42)
        X = rng.standard_normal((50, 1))
        detector.fit(X)
        assert detector._n_components == 1
        result = detector.check(rng.standard_normal((10, 1)))
        assert isinstance(result, FeatureDriftResult)


class TestExplainedVarianceRatio:
    def test_retains_enough_components(self):
        detector = PCADriftDetector(n_components=0.99)
        rng = np.random.default_rng(42)
        # Data with variance concentrated in first 2 dimensions
        X = np.zeros((100, 10))
        X[:, 0] = rng.standard_normal(100) * 100
        X[:, 1] = rng.standard_normal(100) * 50
        X[:, 2:] = rng.standard_normal((100, 8)) * 0.1
        detector.fit(X)
        # Should retain at most a few components
        assert detector._n_components <= 5

    def test_int_components_capped_at_min_dim(self):
        detector = PCADriftDetector(n_components=20)
        X = _make_training_data(n_samples=50, n_features=5)
        detector.fit(X)
        assert detector._n_components <= 5


class TestPersistence:
    def test_save_and_load_roundtrip(self, tmp_path: Path):
        detector = PCADriftDetector(n_components=0.95, threshold_k=2.5)
        X = _make_training_data()
        detector.fit(X)

        save_path = tmp_path / "pca_drift.json"
        detector.save(save_path)
        loaded = PCADriftDetector.load(save_path)

        assert loaded._fitted
        assert loaded._n_features == detector._n_features
        assert loaded._n_components == detector._n_components
        assert abs(loaded._threshold - detector._threshold) < 1e-10

        # Predictions should match
        rng = np.random.default_rng(99)
        X_test = rng.standard_normal((10, 10))
        orig_result = detector.check(X_test)
        loaded_result = loaded.check(X_test)
        assert abs(
            orig_result.reconstruction_error - loaded_result.reconstruction_error
        ) < 1e-8
        assert orig_result.is_drifting == loaded_result.is_drifting

    def test_save_produces_valid_json(self, tmp_path: Path):
        detector = PCADriftDetector(n_components=3)
        X = _make_training_data(n_samples=20, n_features=5)
        detector.fit(X)
        save_path = tmp_path / "pca_drift.json"
        detector.save(save_path)
        data = json.loads(save_path.read_text())
        assert "mean" in data
        assert "components" in data
        assert "threshold" in data
        assert data["n_components"] == 3
