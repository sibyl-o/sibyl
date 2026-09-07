"""Tests for TabPFNExpert — all tests use mocks since tabpfn is not installed."""

from __future__ import annotations

import json
import sys
import types
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

# ---------------------------------------------------------------------------
# Helpers: mock tabpfn module so TabPFNExpert can be imported
# ---------------------------------------------------------------------------


def _make_mock_tabpfn_module():
    """Create a mock tabpfn module with TabPFNClassifier."""
    mock_module = types.ModuleType("tabpfn")

    class MockTabPFNClassifier:
        def __init__(self, n_ensemble: int = 16):
            self.n_ensemble = n_ensemble
            self._X_train = None
            self._y_train = None

        def fit(self, X, y):
            self._X_train = np.asarray(X)
            self._y_train = np.asarray(y)

        def predict_proba(self, X):
            X = np.asarray(X)
            n = X.shape[0]
            # Return deterministic probabilities based on first feature
            p1 = np.clip(X[:, 0] if X.shape[1] > 0 else np.full(n, 0.5), 0, 1)
            return np.column_stack([1 - p1, p1])

    mock_module.TabPFNClassifier = MockTabPFNClassifier
    return mock_module


@pytest.fixture(autouse=False)
def mock_tabpfn():
    """Inject a mock tabpfn module into sys.modules."""
    mock_module = _make_mock_tabpfn_module()
    with patch.dict(sys.modules, {"tabpfn": mock_module}):
        yield mock_module


@pytest.fixture()
def expert(mock_tabpfn):
    """Return a fresh TabPFNExpert with mocked tabpfn."""
    from sibyl.learning.tabpfn_expert import TabPFNExpert

    return TabPFNExpert(n_ensemble=8)


# ---------------------------------------------------------------------------
# Core functionality
# ---------------------------------------------------------------------------


class TestTabPFNExpertCore:
    """Core fit/predict tests."""

    def test_fit_and_predict_synthetic(self, expert):
        """Fit on synthetic data, predict returns probabilities."""
        X = np.array([[0.2, 0.3], [0.8, 0.1], [0.5, 0.5]])
        y = np.array([0, 1, 1])
        expert.fit(X, y)

        assert expert.is_fitted
        proba = expert.predict_proba(X)
        assert proba.shape == (3,)
        assert all(0.0 <= p <= 1.0 for p in proba)

    def test_predict_proba_range(self, expert):
        """All outputs in [0, 1]."""
        X_train = np.random.RandomState(42).rand(50, 5)
        y_train = (X_train[:, 0] > 0.5).astype(int)
        expert.fit(X_train, y_train)

        X_test = np.random.RandomState(99).rand(20, 5)
        proba = expert.predict_proba(X_test)
        assert proba.shape == (20,)
        assert np.all(proba >= 0.0)
        assert np.all(proba <= 1.0)

    def test_predict_single_matches_batch(self, expert):
        """predict_single consistent with batch predict_proba."""
        X = np.random.RandomState(42).rand(10, 3)
        y = np.array([0, 1, 0, 1, 0, 1, 0, 1, 0, 1])
        expert.fit(X, y)

        feature_names = ["f0", "f1", "f2"]
        features = {"f0": 0.4, "f1": 0.6, "f2": 0.2}
        single = expert.predict_single(features, feature_names)

        X_single = np.array([[0.4, 0.6, 0.2]])
        batch = float(expert.predict_proba(X_single)[0])

        assert abs(single - batch) < 1e-10

    def test_predict_single_missing_features(self, expert):
        """Missing features default to NaN."""
        X = np.random.RandomState(42).rand(10, 3)
        y = np.array([0, 1, 0, 1, 0, 1, 0, 1, 0, 1])
        expert.fit(X, y)

        feature_names = ["f0", "f1", "f2"]
        features = {"f0": 0.5}  # f1, f2 missing → NaN
        result = expert.predict_single(features, feature_names)
        assert isinstance(result, float)

    def test_predict_before_fit_raises(self, mock_tabpfn):
        """predict_proba before fit raises ValueError."""
        from sibyl.learning.tabpfn_expert import TabPFNExpert

        expert = TabPFNExpert(n_ensemble=4)

        with pytest.raises(ValueError, match="has not been fitted"):
            expert.predict_proba(np.array([[1.0, 2.0]]))

    def test_is_fitted_property(self, expert):
        """is_fitted tracks fit state."""
        assert not expert.is_fitted
        X = np.array([[1.0, 2.0]])
        y = np.array([1])
        expert.fit(X, y)
        assert expert.is_fitted

    def test_n_ensemble_property(self, expert):
        """n_ensemble stores the configured value."""
        assert expert.n_ensemble == 8

    def test_fit_stores_training_data(self, expert):
        """Training data is stored for in-context learning."""
        X = np.array([[0.1, 0.2], [0.3, 0.4]])
        y = np.array([0, 1])
        expert.fit(X, y)

        assert expert._X_train is not None
        assert expert._y_train is not None
        np.testing.assert_array_equal(expert._y_train, y)

    def test_fit_empty_raises(self, expert):
        """Fitting with empty data raises ValueError."""
        with pytest.raises(ValueError, match="must not be empty"):
            expert.fit(np.array([]).reshape(0, 3), np.array([]))


# ---------------------------------------------------------------------------
# Persistence: save / load
# ---------------------------------------------------------------------------


class TestTabPFNExpertPersistence:
    """Save/load round-trip tests."""

    def test_save_load_round_trip(self, mock_tabpfn, tmp_path):
        """Save then load reproduces predictions."""
        from sibyl.learning.tabpfn_expert import TabPFNExpert

        X = np.random.RandomState(42).rand(20, 4)
        y = (X[:, 0] > 0.5).astype(int)

        original = TabPFNExpert(n_ensemble=8)
        original.fit(X, y)

        save_dir = tmp_path / "tabpfn"
        original.save(save_dir)

        loaded = TabPFNExpert.load(save_dir)

        X_test = np.random.RandomState(99).rand(5, 4)
        np.testing.assert_array_almost_equal(
            original.predict_proba(X_test),
            loaded.predict_proba(X_test),
        )

    def test_save_creates_files(self, expert, tmp_path):
        """Save creates X_train.npy, y_train.npy, config.json."""
        X = np.array([[1.0, 2.0], [3.0, 4.0]])
        y = np.array([0, 1])
        expert.fit(X, y)

        save_dir = tmp_path / "tabpfn"
        expert.save(save_dir)

        assert (save_dir / "X_train.npy").exists()
        assert (save_dir / "y_train.npy").exists()
        assert (save_dir / "config.json").exists()

        config = json.loads((save_dir / "config.json").read_text())
        assert config["n_ensemble"] == 8

    def test_save_atomic_no_orphan_tmp(self, expert, tmp_path):
        """CKPT-FU-2: atomic writes leave only the three final files."""
        X = np.array([[1.0, 2.0], [3.0, 4.0]])
        y = np.array([0, 1])
        expert.fit(X, y)

        save_dir = tmp_path / "tabpfn"
        expert.save(save_dir)

        assert {p.name for p in save_dir.iterdir()} == {
            "X_train.npy",
            "y_train.npy",
            "config.json",
        }

    def test_save_unfitted_raises(self, expert, tmp_path):
        """Cannot save before fitting."""
        with pytest.raises(ValueError, match="Cannot save unfitted"):
            expert.save(tmp_path / "tabpfn")

    def test_load_preserves_n_ensemble(self, mock_tabpfn, tmp_path):
        """Loaded expert has correct n_ensemble from config."""
        from sibyl.learning.tabpfn_expert import TabPFNExpert

        expert = TabPFNExpert(n_ensemble=32)
        expert.fit(np.array([[1.0]]), np.array([1]))
        expert.save(tmp_path / "tabpfn")

        loaded = TabPFNExpert.load(tmp_path / "tabpfn")
        assert loaded.n_ensemble == 32

    def test_load_is_fitted(self, mock_tabpfn, tmp_path):
        """Loaded expert is already fitted."""
        from sibyl.learning.tabpfn_expert import TabPFNExpert

        expert = TabPFNExpert(n_ensemble=16)
        expert.fit(np.array([[1.0, 2.0]]), np.array([1]))
        expert.save(tmp_path / "tabpfn")

        loaded = TabPFNExpert.load(tmp_path / "tabpfn")
        assert loaded.is_fitted

    def test_save_load_training_data_integrity(self, mock_tabpfn, tmp_path):
        """Saved/loaded training data matches original."""
        from sibyl.learning.tabpfn_expert import TabPFNExpert

        X = np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0], [7.0, 8.0, 9.0]])
        y = np.array([0, 1, 0])

        expert = TabPFNExpert()
        expert.fit(X, y)
        expert.save(tmp_path / "tabpfn")

        loaded = TabPFNExpert.load(tmp_path / "tabpfn")
        np.testing.assert_array_equal(loaded._X_train, X)
        np.testing.assert_array_equal(loaded._y_train, y)


# ---------------------------------------------------------------------------
# Import error handling
# ---------------------------------------------------------------------------


class TestTabPFNImportError:
    """Graceful degradation when tabpfn is not installed."""

    def test_graceful_import_error(self):
        """ImportError raised when tabpfn is not importable."""
        # Remove tabpfn from sys.modules if present, and block import
        with patch.dict(sys.modules, {"tabpfn": None}):
            from sibyl.learning.tabpfn_expert import TabPFNExpert

            with pytest.raises(ImportError, match="tabpfn is required"):
                TabPFNExpert()

    def test_load_without_tabpfn_raises(self, tmp_path):
        """Loading when tabpfn is not installed raises ImportError."""
        # Create valid save files
        save_dir = tmp_path / "tabpfn"
        save_dir.mkdir()
        np.save(save_dir / "X_train.npy", np.array([[1.0]]))
        np.save(save_dir / "y_train.npy", np.array([1]))
        (save_dir / "config.json").write_text('{"n_ensemble": 16}')

        with patch.dict(sys.modules, {"tabpfn": None}):
            from sibyl.learning.tabpfn_expert import TabPFNExpert

            with pytest.raises(ImportError, match="tabpfn is required"):
                TabPFNExpert.load(save_dir)


# ---------------------------------------------------------------------------
# DirichletStacker integration
# ---------------------------------------------------------------------------


class TestStackerIntegration:
    """TabPFN as a DirichletStacker expert."""

    def test_stacker_with_tabpfn_4_experts(self, mock_tabpfn):
        """DirichletStacker works with 4 experts including tabpfn."""
        from sibyl.learning.dirichlet_stacker import DirichletStacker

        stacker = DirichletStacker(expert_names=["ml", "bs", "catboost", "tabpfn"])
        expert_probs = {
            "ml": 0.7,
            "bs": 0.6,
            "catboost": 0.65,
            "tabpfn": 0.72,
        }
        combined = stacker.combine(expert_probs, "test-contract-1")
        assert 0.01 <= combined <= 0.99

        # All experts contribute to weights
        w = stacker.weights()
        assert "tabpfn" in w
        assert len(w) == 4

    def test_stacker_without_tabpfn_3_experts(self):
        """DirichletStacker works with 3 experts when tabpfn unavailable."""
        from sibyl.learning.dirichlet_stacker import DirichletStacker

        stacker = DirichletStacker(expert_names=["ml", "bs", "catboost"])
        expert_probs = {"ml": 0.7, "bs": 0.6, "catboost": 0.65}
        combined = stacker.combine(expert_probs, "test-contract-2")
        assert 0.01 <= combined <= 0.99

        w = stacker.weights()
        assert "tabpfn" not in w
        assert len(w) == 3

    def test_stacker_partial_experts_tabpfn_missing(self):
        """Stacker configured with 4 experts works when tabpfn prob is absent."""
        from sibyl.learning.dirichlet_stacker import DirichletStacker

        stacker = DirichletStacker(expert_names=["ml", "bs", "catboost", "tabpfn"])
        # TabPFN expert not present in probs (graceful degradation)
        expert_probs = {"ml": 0.7, "bs": 0.6, "catboost": 0.65}
        combined = stacker.combine(expert_probs, "test-contract-3")
        assert 0.01 <= combined <= 0.99

    def test_stacker_fit_with_tabpfn(self, mock_tabpfn):
        """Batch fit with 4 experts updates all alphas."""
        from sibyl.learning.dirichlet_stacker import DirichletStacker

        stacker = DirichletStacker(expert_names=["ml", "bs", "catboost", "tabpfn"])
        n = 20
        labels = [int(i % 2 == 0) for i in range(n)]
        expert_preds = {
            "ml": [0.6 + 0.1 * (lab == 1) for lab in labels],
            "bs": [0.5 + 0.05 * (lab == 1) for lab in labels],
            "catboost": [0.55 + 0.1 * (lab == 1) for lab in labels],
            "tabpfn": [0.65 + 0.1 * (lab == 1) for lab in labels],
        }
        stacker.fit(expert_preds, labels)
        assert stacker.fitted

        w = stacker.weights()
        assert all(w[name] > 0 for name in ["ml", "bs", "catboost", "tabpfn"])


# ---------------------------------------------------------------------------
# CryptoPredictionModel integration
# ---------------------------------------------------------------------------


class TestModelIntegration:
    """CryptoPredictionModel uses tabpfn when available."""

    def test_model_loads_tabpfn_expert(self, mock_tabpfn, tmp_path):
        """Model loads TabPFN expert from model dir."""
        from sibyl.learning.tabpfn_expert import TabPFNExpert

        # Create a mock TabPFN save directory
        tabpfn_dir = tmp_path / "tabpfn"
        expert = TabPFNExpert(n_ensemble=8)
        expert.fit(np.array([[0.5, 0.3], [0.1, 0.9]]), np.array([0, 1]))
        expert.save(tabpfn_dir)

        # Verify it can be loaded
        loaded = TabPFNExpert.load(tabpfn_dir)
        assert loaded.is_fitted
        assert loaded.n_ensemble == 8

    def test_model_skips_tabpfn_when_no_artifacts(self, tmp_path):
        """Model gracefully skips when no TabPFN artifacts exist."""
        from sibyl.domains.crypto.model import CryptoPredictionModel

        model = CryptoPredictionModel(model_dir=str(tmp_path))
        # No model.json → baseline mode, no tabpfn loaded
        model.load()
        assert model._tabpfn_expert is None

    def test_model_unload_clears_tabpfn(self, mock_tabpfn):
        """unload() resets _tabpfn_expert to None."""
        from sibyl.domains.crypto.model import CryptoPredictionModel

        model = CryptoPredictionModel()
        model._tabpfn_expert = MagicMock()
        model.unload()
        assert model._tabpfn_expert is None


# ---------------------------------------------------------------------------
# Trainer integration
# ---------------------------------------------------------------------------


class TestTrainerIntegration:
    """Trainer fits and saves TabPFN expert."""

    def test_fit_tabpfn_expert_with_mock(self, mock_tabpfn):
        """Trainer helper creates TabPFNExpert on validation data."""
        from sibyl.domains.crypto.trainer import CryptoModelTrainer

        trainer = CryptoModelTrainer.__new__(CryptoModelTrainer)
        X_val = np.random.RandomState(42).rand(30, 5)
        y_val = (X_val[:, 0] > 0.5).astype(int)

        result = trainer._fit_tabpfn_expert(X_val, y_val)
        assert result is not None
        assert result.is_fitted

    def test_fit_tabpfn_expert_without_tabpfn(self):
        """Trainer helper returns None when tabpfn is not installed."""
        from sibyl.domains.crypto.trainer import CryptoModelTrainer

        trainer = CryptoModelTrainer.__new__(CryptoModelTrainer)
        X_val = np.random.RandomState(42).rand(30, 5)
        y_val = (X_val[:, 0] > 0.5).astype(int)

        # tabpfn is not installed in the test env, so this should return None
        with patch.dict(sys.modules, {"tabpfn": None}):
            result = trainer._fit_tabpfn_expert(X_val, y_val)
        assert result is None


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    """Edge cases and boundary conditions."""

    def test_single_sample_training(self, expert):
        """Fit with single sample."""
        X = np.array([[0.5, 0.5]])
        y = np.array([1])
        expert.fit(X, y)
        assert expert.is_fitted

        proba = expert.predict_proba(X)
        assert proba.shape == (1,)

    def test_single_class_training(self, expert):
        """Fit with all same labels."""
        X = np.array([[0.1, 0.2], [0.3, 0.4], [0.5, 0.6]])
        y = np.array([1, 1, 1])
        expert.fit(X, y)
        assert expert.is_fitted

    def test_nan_in_features(self, expert):
        """Predict with NaN features does not crash."""
        X_train = np.array([[0.1, 0.2], [0.3, 0.4], [0.5, 0.6]])
        y_train = np.array([0, 1, 0])
        expert.fit(X_train, y_train)

        X_test = np.array([[float("nan"), 0.3]])
        # Should not raise — NaN handling depends on the model
        proba = expert.predict_proba(X_test)
        assert proba.shape == (1,)

    def test_large_n_ensemble(self, mock_tabpfn):
        """Large n_ensemble value accepted."""
        from sibyl.learning.tabpfn_expert import TabPFNExpert

        expert = TabPFNExpert(n_ensemble=128)
        assert expert.n_ensemble == 128

    def test_default_n_ensemble(self, mock_tabpfn):
        """Default n_ensemble is 16."""
        from sibyl.learning.tabpfn_expert import TabPFNExpert

        expert = TabPFNExpert()
        assert expert.n_ensemble == 16

    def test_predict_proba_1d_output(self, mock_tabpfn):
        """Handles model returning 1D array (edge case)."""
        from sibyl.learning.tabpfn_expert import TabPFNExpert

        expert = TabPFNExpert(n_ensemble=4)
        X = np.array([[0.5, 0.3]])
        y = np.array([1])
        expert.fit(X, y)

        # Override model to return 1D
        original_predict = expert._model.predict_proba

        def mock_1d_predict(X):
            result = original_predict(X)
            return result[:, 1]  # Return 1D

        expert._model.predict_proba = mock_1d_predict
        proba = expert.predict_proba(X)
        assert proba.ndim == 1

    def test_many_features(self, expert):
        """Works with high-dimensional input."""
        n_features = 100
        X = np.random.RandomState(42).rand(50, n_features)
        y = (X[:, 0] > 0.5).astype(int)
        expert.fit(X, y)

        X_test = np.random.RandomState(99).rand(5, n_features)
        proba = expert.predict_proba(X_test)
        assert proba.shape == (5,)

    def test_float32_input(self, expert):
        """Accepts float32 arrays."""
        X = np.array([[0.1, 0.2], [0.3, 0.4]], dtype=np.float32)
        y = np.array([0, 1])
        expert.fit(X, y)

        # Training data stored as float64
        assert expert._X_train.dtype == np.float64

    def test_predict_single_empty_features(self, expert):
        """predict_single with all features missing returns NaN-based result."""
        X = np.array([[0.1, 0.2], [0.3, 0.4]])
        y = np.array([0, 1])
        expert.fit(X, y)

        feature_names = ["f0", "f1"]
        features: dict[str, float] = {}  # All missing
        result = expert.predict_single(features, feature_names)
        assert isinstance(result, float)
