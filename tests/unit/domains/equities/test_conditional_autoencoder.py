"""Tests for the conditional autoencoder asset pricing model."""

from __future__ import annotations

import json

import numpy as np
import pytest

# All tests skip if torch not installed
torch = pytest.importorskip("torch")

from sibyl.domains.equities.conditional_autoencoder import (  # noqa: E402
    ConditionalAEConfig,
    ConditionalAutoencoder,
    _CharacteristicNetwork,
    _FactorNetwork,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _synthetic_data(
    T: int = 20,
    N: int = 10,
    P: int = 8,
    K: int = 3,
    *,
    seed: int = 42,
) -> tuple[np.ndarray, np.ndarray]:
    """Create synthetic characteristics and returns.

    Returns (characteristics, returns) with shapes (T, N, P) and (T, N).
    The returns are generated from a true factor model so the autoencoder
    has signal to learn.
    """
    rng = np.random.RandomState(seed)
    characteristics = rng.randn(T, N, P).astype(np.float32)

    # True factor loadings from characteristics (linear projection)
    true_betas = characteristics[..., :K]  # (T, N, K) — use first K chars
    # True factors per period
    true_factors = rng.randn(T, K).astype(np.float32) * 0.1

    # Returns = betas @ factors + noise
    returns = np.einsum("tnk,tk->tn", true_betas, true_factors)
    returns += rng.randn(T, N).astype(np.float32) * 0.01

    return characteristics, returns


# ===================================================================
# TestConditionalAEConfig
# ===================================================================


class TestConditionalAEConfig:
    def test_defaults(self):
        cfg = ConditionalAEConfig()
        assert cfg.n_factors == 5
        assert cfg.char_hidden_dims == (64, 32)
        assert cfg.factor_hidden_dims == (32,)
        assert cfg.dropout == 0.1
        assert cfg.learning_rate == 5e-4
        assert cfg.n_epochs == 100
        assert cfg.batch_size == 256
        assert cfg.weight_decay == 1e-5
        assert cfg.patience == 10

    def test_custom_values(self):
        cfg = ConditionalAEConfig(
            n_factors=3,
            char_hidden_dims=(128, 64, 32),
            factor_hidden_dims=(64, 16),
            dropout=0.2,
            learning_rate=1e-3,
            n_epochs=50,
            batch_size=64,
            weight_decay=1e-4,
            patience=5,
        )
        assert cfg.n_factors == 3
        assert cfg.char_hidden_dims == (128, 64, 32)
        assert cfg.factor_hidden_dims == (64, 16)
        assert cfg.dropout == 0.2
        assert cfg.learning_rate == 1e-3
        assert cfg.n_epochs == 50
        assert cfg.batch_size == 64
        assert cfg.weight_decay == 1e-4
        assert cfg.patience == 5

    def test_frozen(self):
        cfg = ConditionalAEConfig()
        with pytest.raises(AttributeError):
            cfg.n_factors = 10  # type: ignore[misc]


# ===================================================================
# TestCharacteristicNetwork
# ===================================================================


class TestCharacteristicNetwork:
    def test_output_shape(self):
        net = _CharacteristicNetwork(n_characteristics=8, n_factors=5)
        x = torch.randn(10, 8)
        out = net(x)
        assert out.shape == (10, 5)

    def test_custom_hidden_dims(self):
        net = _CharacteristicNetwork(
            n_characteristics=12,
            n_factors=3,
            hidden_dims=(128, 64, 32),
        )
        x = torch.randn(20, 12)
        out = net(x)
        assert out.shape == (20, 3)

    def test_single_asset(self):
        net = _CharacteristicNetwork(n_characteristics=4, n_factors=2)
        # BatchNorm1d needs at least 2 samples for training mode
        net.eval()
        x = torch.randn(1, 4)
        out = net(x)
        assert out.shape == (1, 2)

    def test_gradients_flow(self):
        net = _CharacteristicNetwork(n_characteristics=6, n_factors=3)
        x = torch.randn(8, 6, requires_grad=True)
        out = net(x)
        loss = out.sum()
        loss.backward()
        assert x.grad is not None


# ===================================================================
# TestFactorNetwork
# ===================================================================


class TestFactorNetwork:
    def test_output_shape(self):
        net = _FactorNetwork(n_assets=10, n_factors=5)
        x = torch.randn(4, 10)  # 4 time periods, 10 assets
        out = net(x)
        assert out.shape == (4, 5)

    def test_custom_hidden_dims(self):
        net = _FactorNetwork(
            n_assets=20,
            n_factors=3,
            hidden_dims=(64, 32),
        )
        x = torch.randn(8, 20)
        out = net(x)
        assert out.shape == (8, 3)

    def test_single_period(self):
        net = _FactorNetwork(n_assets=5, n_factors=2)
        x = torch.randn(1, 5)
        out = net(x)
        assert out.shape == (1, 2)

    def test_gradients_flow(self):
        net = _FactorNetwork(n_assets=8, n_factors=3)
        x = torch.randn(4, 8, requires_grad=True)
        out = net(x)
        loss = out.sum()
        loss.backward()
        assert x.grad is not None


# ===================================================================
# TestConditionalAutoencoder
# ===================================================================


class TestConditionalAutoencoder:
    def test_creation_default_config(self):
        model = ConditionalAutoencoder()
        assert model.config.n_factors == 5
        assert not model.is_fitted

    def test_creation_custom_config(self):
        cfg = ConditionalAEConfig(n_factors=3, n_epochs=10)
        model = ConditionalAutoencoder(cfg)
        assert model.config.n_factors == 3
        assert model.config.n_epochs == 10

    def test_fit_returns_history(self):
        chars, rets = _synthetic_data(T=15, N=6, P=4, K=3)
        cfg = ConditionalAEConfig(n_factors=3, n_epochs=5, batch_size=8)
        model = ConditionalAutoencoder(cfg)

        history = model.fit(chars, rets)
        assert "loss" in history
        assert len(history["loss"]) == 5
        assert all(isinstance(v, float) for v in history["loss"])

    def test_fit_loss_decreases(self):
        chars, rets = _synthetic_data(T=30, N=8, P=6, K=3)
        cfg = ConditionalAEConfig(
            n_factors=3,
            n_epochs=30,
            batch_size=16,
            learning_rate=1e-3,
            patience=50,  # disable early stopping
        )
        model = ConditionalAutoencoder(cfg)
        history = model.fit(chars, rets)
        # Loss should generally decrease (first > last)
        assert history["loss"][0] > history["loss"][-1]

    def test_fit_marks_fitted(self):
        chars, rets = _synthetic_data(T=10, N=5, P=4, K=2)
        cfg = ConditionalAEConfig(n_factors=2, n_epochs=2, batch_size=8)
        model = ConditionalAutoencoder(cfg)
        assert not model.is_fitted
        model.fit(chars, rets)
        assert model.is_fitted

    def test_predict_returns_shape_3d(self):
        chars, rets = _synthetic_data(T=10, N=5, P=4, K=2)
        cfg = ConditionalAEConfig(n_factors=2, n_epochs=3, batch_size=8)
        model = ConditionalAutoencoder(cfg)
        model.fit(chars, rets)

        predicted = model.predict_returns(chars)
        assert predicted.shape == (10, 5)

    def test_predict_returns_shape_2d(self):
        chars, rets = _synthetic_data(T=10, N=5, P=4, K=2)
        cfg = ConditionalAEConfig(n_factors=2, n_epochs=3, batch_size=8)
        model = ConditionalAutoencoder(cfg)
        model.fit(chars, rets)

        # Single period: (N, P)
        predicted = model.predict_returns(chars[0])
        assert predicted.shape == (5,)

    def test_predict_returns_not_fitted_raises(self):
        model = ConditionalAutoencoder()
        chars = np.random.randn(5, 4).astype(np.float32)
        with pytest.raises(RuntimeError, match="not fitted"):
            model.predict_returns(chars)

    def test_extract_factors_shape(self):
        chars, rets = _synthetic_data(T=10, N=5, P=4, K=3)
        cfg = ConditionalAEConfig(n_factors=3, n_epochs=3, batch_size=8)
        model = ConditionalAutoencoder(cfg)
        model.fit(chars, rets)

        factors = model.extract_factors(rets)
        assert factors.shape == (10, 3)

    def test_extract_factors_single_period(self):
        chars, rets = _synthetic_data(T=10, N=5, P=4, K=3)
        cfg = ConditionalAEConfig(n_factors=3, n_epochs=3, batch_size=8)
        model = ConditionalAutoencoder(cfg)
        model.fit(chars, rets)

        factors = model.extract_factors(rets[0])
        assert factors.shape == (3,)

    def test_extract_factors_not_fitted_raises(self):
        model = ConditionalAutoencoder()
        rets = np.random.randn(5).astype(np.float32)
        with pytest.raises(RuntimeError, match="not fitted"):
            model.extract_factors(rets)

    def test_factor_loadings_shape(self):
        chars, rets = _synthetic_data(T=10, N=5, P=4, K=3)
        cfg = ConditionalAEConfig(n_factors=3, n_epochs=3, batch_size=8)
        model = ConditionalAutoencoder(cfg)
        model.fit(chars, rets)

        loadings = model.factor_loadings(chars[0])
        assert loadings.shape == (5, 3)

    def test_factor_loadings_not_fitted_raises(self):
        model = ConditionalAutoencoder()
        chars = np.random.randn(5, 4).astype(np.float32)
        with pytest.raises(RuntimeError, match="not fitted"):
            model.factor_loadings(chars)

    def test_factor_loadings_vary_with_characteristics(self):
        """Factor loadings should change when characteristics change."""
        chars, rets = _synthetic_data(T=10, N=5, P=4, K=3)
        cfg = ConditionalAEConfig(n_factors=3, n_epochs=5, batch_size=8)
        model = ConditionalAutoencoder(cfg)
        model.fit(chars, rets)

        loadings_t0 = model.factor_loadings(chars[0])
        loadings_t1 = model.factor_loadings(chars[1])
        # Different characteristics should produce different loadings
        assert not np.allclose(loadings_t0, loadings_t1, atol=1e-6)

    def test_nan_characteristics_handled(self):
        chars, rets = _synthetic_data(T=10, N=5, P=4, K=2)
        # Inject NaNs
        chars[0, 0, 0] = np.nan
        chars[2, 1, 3] = np.nan

        cfg = ConditionalAEConfig(n_factors=2, n_epochs=3, batch_size=8)
        model = ConditionalAutoencoder(cfg)
        history = model.fit(chars, rets)
        # Should train without error and produce finite losses
        assert all(np.isfinite(v) for v in history["loss"])

        # Prediction with NaN should also work
        predicted = model.predict_returns(chars)
        assert np.all(np.isfinite(predicted))

    def test_nan_returns_handled(self):
        chars, rets = _synthetic_data(T=10, N=5, P=4, K=2)
        rets[0, 0] = np.nan

        cfg = ConditionalAEConfig(n_factors=2, n_epochs=3, batch_size=8)
        model = ConditionalAutoencoder(cfg)
        history = model.fit(chars, rets)
        assert all(np.isfinite(v) for v in history["loss"])

    def test_single_asset(self):
        """Model should handle a single asset."""
        chars, rets = _synthetic_data(T=10, N=1, P=4, K=1)
        cfg = ConditionalAEConfig(n_factors=1, n_epochs=3, batch_size=8)
        model = ConditionalAutoencoder(cfg)
        history = model.fit(chars, rets)
        assert len(history["loss"]) > 0

        predicted = model.predict_returns(chars)
        assert predicted.shape == (10, 1)

    def test_single_time_step(self):
        """Model should handle a single time period."""
        chars, rets = _synthetic_data(T=1, N=5, P=4, K=2)
        cfg = ConditionalAEConfig(n_factors=2, n_epochs=3, batch_size=8)
        model = ConditionalAutoencoder(cfg)
        history = model.fit(chars, rets)
        assert len(history["loss"]) > 0

    def test_very_small_dataset(self):
        """Should not crash on very small data."""
        chars = np.random.randn(2, 3, 2).astype(np.float32)
        rets = np.random.randn(2, 3).astype(np.float32)
        cfg = ConditionalAEConfig(
            n_factors=1,
            n_epochs=2,
            batch_size=4,
            char_hidden_dims=(4,),
            factor_hidden_dims=(4,),
        )
        model = ConditionalAutoencoder(cfg)
        history = model.fit(chars, rets)
        assert len(history["loss"]) == 2

    def test_early_stopping(self):
        """With a tiny patience and bad learning rate, early stop fires."""
        chars, rets = _synthetic_data(T=10, N=5, P=4, K=2)
        cfg = ConditionalAEConfig(
            n_factors=2,
            n_epochs=100,
            batch_size=8,
            learning_rate=1e-8,  # too small to learn
            patience=3,
        )
        model = ConditionalAutoencoder(cfg)
        history = model.fit(chars, rets)
        # Should stop well before 100 epochs
        assert len(history["loss"]) < 100


# ===================================================================
# TestSaveLoad
# ===================================================================


class TestSaveLoad:
    def test_save_creates_files(self, tmp_path):
        chars, rets = _synthetic_data(T=10, N=5, P=4, K=2)
        cfg = ConditionalAEConfig(n_factors=2, n_epochs=2, batch_size=8)
        model = ConditionalAutoencoder(cfg)
        model.fit(chars, rets)

        save_dir = str(tmp_path / "cae_model")
        model.save(save_dir)

        assert (tmp_path / "cae_model" / "config.json").exists()
        assert (tmp_path / "cae_model" / "char_net.pt").exists()
        assert (tmp_path / "cae_model" / "factor_net.pt").exists()

    def test_save_config_contents(self, tmp_path):
        cfg = ConditionalAEConfig(n_factors=3, n_epochs=5)
        model = ConditionalAutoencoder(cfg)
        chars, rets = _synthetic_data(T=10, N=5, P=4, K=3)
        model.fit(chars, rets)

        save_dir = str(tmp_path / "cae_model")
        model.save(save_dir)

        meta = json.loads((tmp_path / "cae_model" / "config.json").read_text())
        assert meta["n_factors"] == 3
        assert meta["n_epochs"] == 5
        assert meta["fitted"] is True
        assert meta["n_characteristics"] == 4
        assert meta["n_assets"] == 5

    def test_load_roundtrip(self, tmp_path):
        chars, rets = _synthetic_data(T=10, N=5, P=4, K=2)
        cfg = ConditionalAEConfig(n_factors=2, n_epochs=5, batch_size=8)
        model = ConditionalAutoencoder(cfg)
        model.fit(chars, rets)

        pred_before = model.predict_returns(chars)
        loadings_before = model.factor_loadings(chars[0])
        factors_before = model.extract_factors(rets)

        save_dir = str(tmp_path / "cae_roundtrip")
        model.save(save_dir)
        loaded = ConditionalAutoencoder.load(save_dir)

        assert loaded.is_fitted
        assert loaded.config.n_factors == 2

        pred_after = loaded.predict_returns(chars)
        loadings_after = loaded.factor_loadings(chars[0])
        factors_after = loaded.extract_factors(rets)

        np.testing.assert_allclose(pred_before, pred_after, atol=1e-6)
        np.testing.assert_allclose(loadings_before, loadings_after, atol=1e-6)
        np.testing.assert_allclose(factors_before, factors_after, atol=1e-6)


class TestConditionalAutoencoderCheckpointIntegrity:
    """CKPT-FU-2: weights-hash commit-marker checks for the atomic save()/load().

    char_net.pt is the hash-verified PRIMARY paired with config.json;
    factor_net.pt is an atomic-but-unverified RESIDUAL (see save()'s comment).
    """

    def _make_fitted_model(self):
        chars, rets = _synthetic_data(T=10, N=5, P=4, K=2)
        cfg = ConditionalAEConfig(n_factors=2, n_epochs=2, batch_size=8)
        model = ConditionalAutoencoder(cfg)
        model.fit(chars, rets)
        return model

    def test_save_load_records_matching_hash(self, tmp_path) -> None:
        import hashlib

        model = self._make_fitted_model()
        save_dir = tmp_path / "cae"
        model.save(str(save_dir))

        config = json.loads((save_dir / "config.json").read_text())
        assert "weights_sha256" in config

        actual = hashlib.sha256((save_dir / "char_net.pt").read_bytes()).hexdigest()
        assert config["weights_sha256"] == actual

        loaded = ConditionalAutoencoder.load(str(save_dir))
        assert loaded.is_fitted

    def test_torn_pair_raises_checkpoint_integrity_error(self, tmp_path) -> None:
        from sibyl.atomic_io import CheckpointIntegrityError

        model = self._make_fitted_model()
        other = self._make_fitted_model()

        save_dir = tmp_path / "cae"
        model.save(str(save_dir))
        other_dir = tmp_path / "cae_other"
        other.save(str(other_dir))

        # Tear the PRIMARY (char_net.pt) — the one hash-verified by config.json.
        (save_dir / "char_net.pt").write_bytes((other_dir / "char_net.pt").read_bytes())

        with pytest.raises(CheckpointIntegrityError):
            ConditionalAutoencoder.load(str(save_dir))

    def test_legacy_artifact_without_hash_still_loads(self, tmp_path) -> None:
        model = self._make_fitted_model()
        save_dir = tmp_path / "cae"
        model.save(str(save_dir))

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["weights_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = ConditionalAutoencoder.load(str(save_dir))
        assert loaded.is_fitted

    def test_torn_residual_raises_checkpoint_integrity_error(self, tmp_path) -> None:
        """Panel HIGH: a crash between the residual write and the pair commit
        must fail loud too, not just a torn PRIMARY. Corrupts the residual's
        bytes directly (flip the last byte) -- guarantees a hash mismatch
        with zero dependence on training randomness/determinism.
        """
        from sibyl.atomic_io import CheckpointIntegrityError

        model = self._make_fitted_model()
        save_dir = tmp_path / "cae"
        model.save(str(save_dir))

        residual_path = save_dir / "factor_net.pt"
        original = residual_path.read_bytes()
        residual_path.write_bytes(original[:-1] + bytes([original[-1] ^ 0xFF]))

        with pytest.raises(CheckpointIntegrityError):
            ConditionalAutoencoder.load(str(save_dir))

    def test_legacy_residual_without_hash_still_loads(self, tmp_path) -> None:
        """Back-compat: an artifact saved before factor_net_sha256 existed
        (but WITH weights_sha256 for the primary) still loads."""
        model = self._make_fitted_model()
        save_dir = tmp_path / "cae"
        model.save(str(save_dir))

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["factor_net_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = ConditionalAutoencoder.load(str(save_dir))
        assert loaded.is_fitted
