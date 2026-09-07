"""Tests for DL factor alpha autoencoder (equities domain)."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.equities.dl_factor_alpha import DLFactorConfig

torch = pytest.importorskip("torch")

from sibyl.domains.equities.dl_factor_alpha import (  # noqa: E402
    DLFactorAlphaModel,
    _FactorAutoencoder,
)

# ------------------------------------------------------------------ #
#  Fixtures                                                           #
# ------------------------------------------------------------------ #


@pytest.fixture()
def small_config() -> DLFactorConfig:
    """Minimal config for fast tests."""
    return DLFactorConfig(
        n_factors=3,
        hidden_dims=(16, 8),
        dropout=0.0,
        learning_rate=1e-3,
        n_epochs=5,
        batch_size=32,
    )


@pytest.fixture()
def synthetic_returns() -> np.ndarray:
    """Synthetic cross-sectional returns: 100 stocks x 10 features."""
    rng = np.random.default_rng(42)
    return rng.normal(0.0, 0.02, size=(100, 10)).astype(np.float32)


@pytest.fixture()
def fitted_model(small_config: DLFactorConfig, synthetic_returns: np.ndarray) -> DLFactorAlphaModel:
    """A model that has already been fit on synthetic data."""
    model = DLFactorAlphaModel(config=small_config)
    model.fit(synthetic_returns)
    return model


# ------------------------------------------------------------------ #
#  Config tests                                                       #
# ------------------------------------------------------------------ #


class TestDLFactorConfig:
    """Tests for DLFactorConfig dataclass."""

    def test_defaults(self) -> None:
        cfg = DLFactorConfig()
        assert cfg.n_factors == 10
        assert cfg.hidden_dims == (128, 64)
        assert cfg.dropout == 0.1
        assert cfg.learning_rate == 1e-3
        assert cfg.n_epochs == 100
        assert cfg.batch_size == 256

    def test_custom_values(self) -> None:
        cfg = DLFactorConfig(
            n_factors=5,
            hidden_dims=(64, 32, 16),
            dropout=0.2,
            learning_rate=5e-4,
            n_epochs=50,
            batch_size=128,
        )
        assert cfg.n_factors == 5
        assert cfg.hidden_dims == (64, 32, 16)
        assert cfg.dropout == 0.2
        assert cfg.n_epochs == 50

    def test_frozen(self) -> None:
        cfg = DLFactorConfig()
        with pytest.raises(AttributeError):
            cfg.n_factors = 20  # type: ignore[misc]


# ------------------------------------------------------------------ #
#  Network tests                                                      #
# ------------------------------------------------------------------ #


class TestFactorAutoencoder:
    """Tests for the internal _FactorAutoencoder network."""

    def test_output_shapes(self) -> None:
        net = _FactorAutoencoder(input_dim=10, n_factors=3, hidden_dims=(16, 8), dropout=0.0)
        x = torch.randn(5, 10)
        reconstruction, factors = net(x)
        assert reconstruction.shape == (5, 10)
        assert factors.shape == (5, 3)

    def test_single_hidden_layer(self) -> None:
        net = _FactorAutoencoder(input_dim=20, n_factors=5, hidden_dims=(32,), dropout=0.0)
        x = torch.randn(8, 20)
        reconstruction, factors = net(x)
        assert reconstruction.shape == (8, 20)
        assert factors.shape == (8, 5)

    def test_deep_hidden_layers(self) -> None:
        net = _FactorAutoencoder(input_dim=15, n_factors=4, hidden_dims=(64, 32, 16), dropout=0.1)
        x = torch.randn(3, 15)
        net.eval()
        reconstruction, factors = net(x)
        assert reconstruction.shape == (3, 15)
        assert factors.shape == (3, 4)

    def test_single_sample(self) -> None:
        net = _FactorAutoencoder(input_dim=10, n_factors=3, hidden_dims=(16,), dropout=0.0)
        net.eval()
        x = torch.randn(1, 10)
        reconstruction, factors = net(x)
        assert reconstruction.shape == (1, 10)
        assert factors.shape == (1, 3)

    def test_gradients_flow(self) -> None:
        net = _FactorAutoencoder(input_dim=10, n_factors=3, hidden_dims=(16, 8), dropout=0.0)
        x = torch.randn(5, 10, requires_grad=True)
        reconstruction, _ = net(x)
        loss = reconstruction.sum()
        loss.backward()
        assert x.grad is not None
        assert x.grad.shape == (5, 10)


# ------------------------------------------------------------------ #
#  Model creation tests                                               #
# ------------------------------------------------------------------ #


class TestDLFactorAlphaModelCreation:
    """Tests for model instantiation and state."""

    def test_default_config(self) -> None:
        model = DLFactorAlphaModel()
        assert model.config == DLFactorConfig()
        assert not model.is_fitted

    def test_custom_config(self, small_config: DLFactorConfig) -> None:
        model = DLFactorAlphaModel(config=small_config)
        assert model.config.n_factors == 3
        assert not model.is_fitted

    def test_not_fitted_errors(self) -> None:
        model = DLFactorAlphaModel()
        x = np.random.randn(10, 5).astype(np.float32)
        with pytest.raises(RuntimeError, match="not fitted"):
            model.extract_factors(x)
        with pytest.raises(RuntimeError, match="not fitted"):
            model.alpha_signal(x)
        with pytest.raises(RuntimeError, match="not fitted"):
            model.predict_proba(x)


# ------------------------------------------------------------------ #
#  Training tests                                                     #
# ------------------------------------------------------------------ #


class TestFit:
    """Tests for the fit() method."""

    def test_fit_basic(self, small_config: DLFactorConfig, synthetic_returns: np.ndarray) -> None:
        model = DLFactorAlphaModel(config=small_config)
        model.fit(synthetic_returns)
        assert model.is_fitted

    def test_fit_stores_stats(
        self, small_config: DLFactorConfig, synthetic_returns: np.ndarray
    ) -> None:
        model = DLFactorAlphaModel(config=small_config)
        model.fit(synthetic_returns)
        assert model._train_mean is not None
        assert model._train_std is not None
        assert model._train_mean.shape == (10,)
        assert model._train_std.shape == (10,)

    def test_fit_rejects_1d(self, small_config: DLFactorConfig) -> None:
        model = DLFactorAlphaModel(config=small_config)
        with pytest.raises(ValueError, match="2-D"):
            model.fit(np.array([1.0, 2.0, 3.0]))

    def test_fit_handles_nan(self, small_config: DLFactorConfig) -> None:
        rng = np.random.default_rng(99)
        data = rng.normal(0, 0.02, (50, 10)).astype(np.float32)
        data[5, 3] = np.nan
        data[10, 7] = np.nan
        model = DLFactorAlphaModel(config=small_config)
        model.fit(data)
        assert model.is_fitted

    def test_fit_very_few_samples(self, small_config: DLFactorConfig) -> None:
        """Fit with fewer samples than batch_size."""
        rng = np.random.default_rng(0)
        data = rng.normal(0, 0.01, (5, 10)).astype(np.float32)
        config = DLFactorConfig(n_factors=2, hidden_dims=(8,), n_epochs=3, batch_size=256)
        model = DLFactorAlphaModel(config=config)
        model.fit(data)
        assert model.is_fitted


# ------------------------------------------------------------------ #
#  Factor extraction tests                                            #
# ------------------------------------------------------------------ #


class TestExtractFactors:
    """Tests for extract_factors()."""

    def test_output_shape(
        self, fitted_model: DLFactorAlphaModel, synthetic_returns: np.ndarray
    ) -> None:
        factors = fitted_model.extract_factors(synthetic_returns)
        assert factors.shape == (100, 3)

    def test_single_stock(self, fitted_model: DLFactorAlphaModel) -> None:
        rng = np.random.default_rng(1)
        single = rng.normal(0, 0.02, (1, 10)).astype(np.float32)
        factors = fitted_model.extract_factors(single)
        assert factors.shape == (1, 3)

    def test_factors_are_numpy(
        self, fitted_model: DLFactorAlphaModel, synthetic_returns: np.ndarray
    ) -> None:
        factors = fitted_model.extract_factors(synthetic_returns)
        assert isinstance(factors, np.ndarray)
        assert factors.dtype == np.float32 or factors.dtype == np.float64


# ------------------------------------------------------------------ #
#  Alpha signal tests                                                 #
# ------------------------------------------------------------------ #


class TestAlphaSignal:
    """Tests for alpha_signal() — the reconstruction residual."""

    def test_output_shape(
        self, fitted_model: DLFactorAlphaModel, synthetic_returns: np.ndarray
    ) -> None:
        alpha = fitted_model.alpha_signal(synthetic_returns)
        assert alpha.shape == (100,)

    def test_residual_is_finite(
        self, fitted_model: DLFactorAlphaModel, synthetic_returns: np.ndarray
    ) -> None:
        alpha = fitted_model.alpha_signal(synthetic_returns)
        assert np.all(np.isfinite(alpha))

    def test_mean_near_zero(
        self, fitted_model: DLFactorAlphaModel, synthetic_returns: np.ndarray
    ) -> None:
        """For the training data, mean residual should be near zero."""
        alpha = fitted_model.alpha_signal(synthetic_returns)
        assert abs(alpha.mean()) < 1.0  # reasonable bound after standardization

    def test_single_stock_alpha(self, fitted_model: DLFactorAlphaModel) -> None:
        rng = np.random.default_rng(7)
        single = rng.normal(0, 0.02, (1, 10)).astype(np.float32)
        alpha = fitted_model.alpha_signal(single)
        assert alpha.shape == (1,)
        assert np.isfinite(alpha[0])


# ------------------------------------------------------------------ #
#  predict_proba tests                                                #
# ------------------------------------------------------------------ #


class TestPredictProba:
    """Tests for predict_proba() — sigmoid-transformed alpha."""

    def test_output_range(
        self, fitted_model: DLFactorAlphaModel, synthetic_returns: np.ndarray
    ) -> None:
        probs = fitted_model.predict_proba(synthetic_returns)
        assert probs.shape == (100,)
        assert np.all(probs >= 0.0)
        assert np.all(probs <= 1.0)

    def test_sigmoid_monotone(self, fitted_model: DLFactorAlphaModel) -> None:
        """Higher alpha should produce higher probability."""
        rng = np.random.default_rng(42)
        X = rng.normal(0, 0.02, (50, 10)).astype(np.float32)
        probs = fitted_model.predict_proba(X)
        alpha = fitted_model.alpha_signal(X)
        # Allow for small numerical noise — check overall correlation
        correlation = np.corrcoef(alpha, probs)[0, 1]
        assert correlation > 0.99

    def test_output_is_numpy(
        self, fitted_model: DLFactorAlphaModel, synthetic_returns: np.ndarray
    ) -> None:
        probs = fitted_model.predict_proba(synthetic_returns)
        assert isinstance(probs, np.ndarray)


# ------------------------------------------------------------------ #
#  Determinism tests                                                  #
# ------------------------------------------------------------------ #


class TestDeterminism:
    """Tests for reproducible inference."""

    def test_same_output_twice(
        self, fitted_model: DLFactorAlphaModel, synthetic_returns: np.ndarray
    ) -> None:
        a1 = fitted_model.alpha_signal(synthetic_returns)
        a2 = fitted_model.alpha_signal(synthetic_returns)
        np.testing.assert_array_equal(a1, a2)

    def test_factors_deterministic(
        self, fitted_model: DLFactorAlphaModel, synthetic_returns: np.ndarray
    ) -> None:
        f1 = fitted_model.extract_factors(synthetic_returns)
        f2 = fitted_model.extract_factors(synthetic_returns)
        np.testing.assert_array_equal(f1, f2)


# ------------------------------------------------------------------ #
#  Save / Load tests                                                  #
# ------------------------------------------------------------------ #


class TestSaveLoad:
    """Tests for model serialization round-trip."""

    def test_save_load_roundtrip(
        self,
        fitted_model: DLFactorAlphaModel,
        synthetic_returns: np.ndarray,
        tmp_path: pytest.TempPathFactory,
    ) -> None:
        save_dir = str(tmp_path / "factor_ae")
        fitted_model.save(save_dir)

        loaded = DLFactorAlphaModel.load(save_dir)
        assert loaded.is_fitted
        assert loaded.config.n_factors == fitted_model.config.n_factors
        assert loaded.config.hidden_dims == fitted_model.config.hidden_dims

        # Outputs should match
        orig_alpha = fitted_model.alpha_signal(synthetic_returns)
        loaded_alpha = loaded.alpha_signal(synthetic_returns)
        np.testing.assert_allclose(orig_alpha, loaded_alpha, atol=1e-6)

    def test_save_unfitted_raises(
        self, small_config: DLFactorConfig, tmp_path: pytest.TempPathFactory
    ) -> None:
        model = DLFactorAlphaModel(config=small_config)
        with pytest.raises(RuntimeError, match="unfitted"):
            model.save(str(tmp_path / "should_not_exist"))

    def test_saved_files_exist(
        self,
        fitted_model: DLFactorAlphaModel,
        tmp_path: pytest.TempPathFactory,
    ) -> None:
        save_dir = tmp_path / "factor_ae"
        fitted_model.save(str(save_dir))

        assert (save_dir / "factor_ae.pt").exists()
        assert (save_dir / "config.json").exists()
        assert (save_dir / "stats.npz").exists()

    def test_load_preserves_stats(
        self,
        fitted_model: DLFactorAlphaModel,
        tmp_path: pytest.TempPathFactory,
    ) -> None:
        save_dir = str(tmp_path / "factor_ae")
        fitted_model.save(save_dir)

        loaded = DLFactorAlphaModel.load(save_dir)
        np.testing.assert_array_equal(loaded._train_mean, fitted_model._train_mean)
        np.testing.assert_array_equal(loaded._train_std, fitted_model._train_std)


# ------------------------------------------------------------------ #
#  Edge cases                                                         #
# ------------------------------------------------------------------ #


class TestEdgeCases:
    """Edge case and boundary tests."""

    def test_single_stock_single_feature(self) -> None:
        """Minimal dimensions: 1 feature, 1 factor."""
        config = DLFactorConfig(n_factors=1, hidden_dims=(4,), n_epochs=3, batch_size=8)
        model = DLFactorAlphaModel(config=config)
        data = np.array([[0.01], [0.02], [-0.01], [0.03]], dtype=np.float32)
        model.fit(data)
        alpha = model.alpha_signal(data)
        assert alpha.shape == (4,)

    def test_batch_size_larger_than_dataset(self) -> None:
        """batch_size > n_samples should still work."""
        config = DLFactorConfig(n_factors=2, hidden_dims=(8,), n_epochs=3, batch_size=1000)
        model = DLFactorAlphaModel(config=config)
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.01, (10, 5)).astype(np.float32)
        model.fit(data)
        assert model.is_fitted
        probs = model.predict_proba(data)
        assert probs.shape == (10,)

    def test_all_zeros_input(self) -> None:
        """All-zero input should produce valid output."""
        config = DLFactorConfig(n_factors=2, hidden_dims=(8,), n_epochs=3, batch_size=32)
        model = DLFactorAlphaModel(config=config)
        data = np.zeros((20, 5), dtype=np.float32)
        # std will be 0, but code handles it (sets to 1.0)
        model.fit(data)
        alpha = model.alpha_signal(data)
        assert np.all(np.isfinite(alpha))

    def test_constant_column(self) -> None:
        """One constant feature column should not crash."""
        config = DLFactorConfig(n_factors=2, hidden_dims=(8,), n_epochs=3, batch_size=32)
        model = DLFactorAlphaModel(config=config)
        rng = np.random.default_rng(42)
        data = rng.normal(0, 0.01, (30, 5)).astype(np.float32)
        data[:, 2] = 0.5  # constant column
        model.fit(data)
        alpha = model.alpha_signal(data)
        assert np.all(np.isfinite(alpha))


class TestDLFactorAlphaCheckpointIntegrity:
    """CKPT-FU-2: weights-hash commit-marker checks for the atomic save()/load().

    stats.npz is an atomic-but-unverified RESIDUAL extra file (see save()'s
    comment) — factor_ae.pt is the hash-verified PRIMARY paired with config.json.
    """

    def test_save_load_records_matching_hash(
        self, fitted_model: DLFactorAlphaModel, tmp_path: pytest.TempPathFactory
    ) -> None:
        import hashlib
        import json

        save_dir = tmp_path / "factor_ae"
        fitted_model.save(str(save_dir))

        config = json.loads((save_dir / "config.json").read_text())
        assert "weights_sha256" in config

        actual = hashlib.sha256((save_dir / "factor_ae.pt").read_bytes()).hexdigest()
        assert config["weights_sha256"] == actual

        loaded = DLFactorAlphaModel.load(str(save_dir))
        assert loaded.is_fitted

    def test_torn_pair_raises_checkpoint_integrity_error(
        self,
        small_config: DLFactorConfig,
        synthetic_returns: np.ndarray,
        tmp_path: pytest.TempPathFactory,
    ) -> None:
        from sibyl.atomic_io import CheckpointIntegrityError

        model = DLFactorAlphaModel(config=small_config)
        model.fit(synthetic_returns)
        other = DLFactorAlphaModel(config=small_config)
        other.fit(synthetic_returns)

        save_dir = tmp_path / "factor_ae"
        model.save(str(save_dir))
        other_dir = tmp_path / "factor_ae_other"
        other.save(str(other_dir))

        (save_dir / "factor_ae.pt").write_bytes((other_dir / "factor_ae.pt").read_bytes())

        with pytest.raises(CheckpointIntegrityError):
            DLFactorAlphaModel.load(str(save_dir))

    def test_legacy_artifact_without_hash_still_loads(
        self, fitted_model: DLFactorAlphaModel, tmp_path: pytest.TempPathFactory
    ) -> None:
        import json

        save_dir = tmp_path / "factor_ae"
        fitted_model.save(str(save_dir))

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["weights_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = DLFactorAlphaModel.load(str(save_dir))
        assert loaded.is_fitted

    def test_torn_residual_raises_checkpoint_integrity_error(
        self, fitted_model: DLFactorAlphaModel, tmp_path: pytest.TempPathFactory
    ) -> None:
        """Panel HIGH: a crash between the residual write and the pair commit
        must fail loud too, not just a torn PRIMARY. Corrupts the residual's
        bytes directly (flip the last byte) -- guarantees a hash mismatch
        with zero dependence on training randomness/determinism.
        """
        from sibyl.atomic_io import CheckpointIntegrityError

        save_dir = tmp_path / "factor_ae"
        fitted_model.save(str(save_dir))

        residual_path = save_dir / "stats.npz"
        original = residual_path.read_bytes()
        residual_path.write_bytes(original[:-1] + bytes([original[-1] ^ 0xFF]))

        with pytest.raises(CheckpointIntegrityError):
            DLFactorAlphaModel.load(str(save_dir))

    def test_legacy_residual_without_hash_still_loads(
        self, fitted_model: DLFactorAlphaModel, tmp_path: pytest.TempPathFactory
    ) -> None:
        """Back-compat: an artifact saved before stats_sha256 existed (but
        WITH weights_sha256 for the primary) still loads."""
        import json

        save_dir = tmp_path / "factor_ae"
        fitted_model.save(str(save_dir))

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["stats_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = DLFactorAlphaModel.load(str(save_dir))
        assert loaded.is_fitted
