"""Tests for AutoencoderDriftDetector — non-linear OOD detection."""

from __future__ import annotations

import json

import numpy as np
import pytest

from sibyl.learning.autoencoder_drift import (
    AutoencoderDriftDetector,
    AutoencoderDriftResult,
)

# ── Fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
def train_features():
    """Normal training data: 200 samples, 20 features."""
    rng = np.random.RandomState(42)
    return rng.randn(200, 20)


@pytest.fixture
def normal_features():
    """In-distribution test data (same distribution as training)."""
    rng = np.random.RandomState(43)
    return rng.randn(50, 20)


@pytest.fixture
def drifted_features():
    """Out-of-distribution data (shifted mean + different variance)."""
    rng = np.random.RandomState(44)
    return rng.randn(50, 20) * 5.0 + 10.0


@pytest.fixture
def fitted_detector(train_features):
    """Pre-fitted detector for tests that don't test fit itself."""
    detector = AutoencoderDriftDetector(
        n_epochs=50,
        threshold_k=3.0,
        seed=42,
    )
    detector.fit(train_features)
    return detector


# ── Constructor ───────────────────────────────────────────────────────


class TestInit:
    def test_defaults(self):
        d = AutoencoderDriftDetector()
        assert not d.fitted

    def test_custom_params(self):
        d = AutoencoderDriftDetector(
            latent_dim=8,
            hidden_dim=16,
            threshold_k=2.0,
            n_epochs=50,
            batch_size=32,
            lr=0.01,
            seed=99,
        )
        assert not d.fitted


# ── Fit ───────────────────────────────────────────────────────────────


class TestFit:
    def test_fit_basic(self, train_features):
        d = AutoencoderDriftDetector(n_epochs=20, seed=42)
        d.fit(train_features)
        assert d.fitted

    def test_fit_1d_raises(self):
        d = AutoencoderDriftDetector()
        with pytest.raises(ValueError, match="2D array"):
            d.fit(np.array([1.0, 2.0, 3.0]))

    def test_fit_too_few_samples(self):
        d = AutoencoderDriftDetector()
        with pytest.raises(ValueError, match="at least 2"):
            d.fit(np.array([[1.0, 2.0]]))

    def test_fit_sets_threshold(self, train_features):
        d = AutoencoderDriftDetector(n_epochs=20, seed=42)
        d.fit(train_features)
        assert d._threshold > 0

    def test_fit_architecture_auto(self, train_features):
        """Hidden/latent dims should auto-compute from input dim."""
        d = AutoencoderDriftDetector(n_epochs=20, seed=42)
        d.fit(train_features)
        assert d._hidden_dim == 10  # 20 // 2
        assert d._latent_dim == 5  # 20 // 4

    def test_fit_custom_dims(self, train_features):
        d = AutoencoderDriftDetector(
            latent_dim=3,
            hidden_dim=8,
            n_epochs=20,
            seed=42,
        )
        d.fit(train_features)
        assert d._hidden_dim == 8
        assert d._latent_dim == 3

    def test_fit_small_features(self):
        """Should handle very small feature dimensions."""
        rng = np.random.RandomState(42)
        X = rng.randn(50, 4)
        d = AutoencoderDriftDetector(n_epochs=20, seed=42)
        d.fit(X)
        assert d.fitted
        assert d._latent_dim >= 1
        assert d._hidden_dim >= 2


# ── Check ─────────────────────────────────────────────────────────────


class TestCheck:
    def test_no_drift_normal_data(self, fitted_detector, normal_features):
        result = fitted_detector.check(normal_features)
        assert isinstance(result, AutoencoderDriftResult)
        assert not result.is_drifting

    def test_drift_shifted_data(self, fitted_detector, drifted_features):
        result = fitted_detector.check(drifted_features)
        assert result.is_drifting
        assert result.reconstruction_error > result.threshold

    def test_check_not_fitted(self, normal_features):
        d = AutoencoderDriftDetector()
        with pytest.raises(RuntimeError, match="must call fit"):
            d.check(normal_features)

    def test_result_fields(self, fitted_detector, normal_features):
        result = fitted_detector.check(normal_features)
        assert result.n_features == 20
        assert result.latent_dim == 5
        assert result.threshold > 0
        assert result.reconstruction_error >= 0

    def test_check_single_sample(self, fitted_detector):
        """Should handle single sample (1D input)."""
        rng = np.random.RandomState(45)
        single = rng.randn(20)
        result = fitted_detector.check(single)
        assert isinstance(result, AutoencoderDriftResult)


# ── Reconstruction Error ──────────────────────────────────────────────


class TestReconstructionError:
    def test_normal_low_error(self, fitted_detector, normal_features):
        error = fitted_detector.reconstruction_error(normal_features)
        assert error < fitted_detector._threshold

    def test_drifted_high_error(self, fitted_detector, drifted_features):
        error = fitted_detector.reconstruction_error(drifted_features)
        assert error > fitted_detector._threshold

    def test_error_single_sample(self, fitted_detector):
        rng = np.random.RandomState(45)
        single = rng.randn(20)
        error = fitted_detector.reconstruction_error(single)
        assert error >= 0

    def test_error_not_fitted(self):
        d = AutoencoderDriftDetector()
        with pytest.raises(RuntimeError, match="must call fit"):
            d.reconstruction_error(np.array([[1.0, 2.0]]))

    def test_training_data_low_error(self, train_features):
        """Reconstruction error on training data should be below threshold."""
        d = AutoencoderDriftDetector(n_epochs=50, seed=42)
        d.fit(train_features)
        error = d.reconstruction_error(train_features)
        assert error < d._threshold


# ── Persistence ───────────────────────────────────────────────────────


class TestPersistence:
    def test_save_load_roundtrip(self, fitted_detector, normal_features, tmp_path):
        path = tmp_path / "ae_drift.json"
        fitted_detector.save(path)

        loaded = AutoencoderDriftDetector.load(path)
        assert loaded.fitted

        # Same predictions
        err1 = fitted_detector.reconstruction_error(normal_features)
        err2 = loaded.reconstruction_error(normal_features)
        assert err1 == pytest.approx(err2, rel=1e-6)

    def test_save_not_fitted(self, tmp_path):
        d = AutoencoderDriftDetector()
        with pytest.raises(RuntimeError, match="must call fit"):
            d.save(tmp_path / "ae.json")

    def test_load_preserves_params(self, fitted_detector, tmp_path):
        path = tmp_path / "ae_drift.json"
        fitted_detector.save(path)

        loaded = AutoencoderDriftDetector.load(path)
        assert loaded._threshold == pytest.approx(fitted_detector._threshold)
        assert loaded._n_features == fitted_detector._n_features
        assert loaded._latent_dim == fitted_detector._latent_dim
        assert loaded._hidden_dim == fitted_detector._hidden_dim

    def test_save_file_format(self, fitted_detector, tmp_path):
        path = tmp_path / "ae_drift.json"
        fitted_detector.save(path)
        data = json.loads(path.read_text())
        assert "weights" in data
        assert "biases" in data
        assert "mean" in data
        assert "std" in data
        assert "threshold" in data


# ── AutoencoderDriftResult Dataclass ──────────────────────────────────


class TestAutoencoderDriftResult:
    def test_frozen(self):
        r = AutoencoderDriftResult(
            is_drifting=False,
            reconstruction_error=0.1,
            threshold=0.5,
            n_features=20,
            latent_dim=5,
        )
        with pytest.raises(AttributeError):
            r.is_drifting = True  # type: ignore[misc]


# ── Edge Cases ────────────────────────────────────────────────────────


class TestEdgeCases:
    def test_constant_features(self):
        """Features with zero variance should not crash."""
        X = np.ones((50, 10))
        d = AutoencoderDriftDetector(n_epochs=20, seed=42)
        d.fit(X)
        assert d.fitted
        result = d.check(X)
        assert isinstance(result, AutoencoderDriftResult)

    def test_two_samples(self):
        """Minimum samples should work."""
        rng = np.random.RandomState(42)
        X = rng.randn(2, 5)
        d = AutoencoderDriftDetector(n_epochs=10, seed=42)
        d.fit(X)
        assert d.fitted
