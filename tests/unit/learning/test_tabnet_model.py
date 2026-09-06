"""Tests for TabNet sequential attention prediction model."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from sibyl.learning.tabnet_model import TabNetConfig, TabNetModel

try:
    import torch

    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_data(n: int = 200, n_features: int = 10, seed: int = 42) -> tuple[np.ndarray, np.ndarray]:
    """Synthetic dataset: label depends on first 3 features."""
    rng = np.random.default_rng(seed)
    X = rng.standard_normal((n, n_features)).astype(np.float32)
    logits = X[:, 0] * 1.5 + X[:, 1] - X[:, 2] * 0.8
    y = (logits > 0).astype(np.float32)
    return X, y


def _small_config(**overrides: object) -> TabNetConfig:
    """Small config for fast tests."""
    defaults = {
        "n_steps": 3,
        "n_shared": 1,
        "n_independent": 1,
        "hidden_dim": 16,
        "attention_dim": 16,
        "n_epochs": 10,
        "batch_size": 64,
    }
    defaults.update(overrides)
    return TabNetConfig(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------


class TestTabNetConfig:
    def test_defaults(self) -> None:
        cfg = TabNetConfig()
        assert cfg.n_steps == 5
        assert cfg.n_shared == 2
        assert cfg.n_independent == 2
        assert cfg.hidden_dim == 64
        assert cfg.attention_dim == 64
        assert cfg.relaxation_factor == 1.5
        assert cfg.sparsity_coefficient == 1e-3
        assert cfg.learning_rate == 2e-2
        assert cfg.n_epochs == 100
        assert cfg.batch_size == 256

    def test_frozen(self) -> None:
        cfg = TabNetConfig()
        with pytest.raises(AttributeError):
            cfg.n_steps = 10  # type: ignore[misc]

    def test_custom_values(self) -> None:
        cfg = TabNetConfig(n_steps=3, hidden_dim=32, n_epochs=50)
        assert cfg.n_steps == 3
        assert cfg.hidden_dim == 32
        assert cfg.n_epochs == 50


# ---------------------------------------------------------------------------
# Sparsemax tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestSparsemax:
    def test_output_sums_to_one(self) -> None:
        from sibyl.learning.tabnet_model import _Sparsemax

        sparsemax = _Sparsemax()
        z = torch.tensor([[2.0, 1.0, 0.1, -0.5]])
        out = sparsemax(z)
        assert abs(out.sum().item() - 1.0) < 1e-5

    def test_output_is_sparse(self) -> None:
        from sibyl.learning.tabnet_model import _Sparsemax

        sparsemax = _Sparsemax()
        z = torch.tensor([[3.0, 0.1, -1.0, -2.0]])
        out = sparsemax(z)
        # At least one element should be exactly zero
        assert (out == 0.0).any()

    def test_output_nonnegative(self) -> None:
        from sibyl.learning.tabnet_model import _Sparsemax

        sparsemax = _Sparsemax()
        z = torch.randn(5, 10)
        out = sparsemax(z)
        assert (out >= 0.0).all()

    def test_batch_independence(self) -> None:
        from sibyl.learning.tabnet_model import _Sparsemax

        sparsemax = _Sparsemax()
        z = torch.tensor([[2.0, 1.0, 0.0], [0.0, 0.0, 3.0]])
        out = sparsemax(z)
        # Each row sums to 1 independently
        assert abs(out[0].sum().item() - 1.0) < 1e-5
        assert abs(out[1].sum().item() - 1.0) < 1e-5


# ---------------------------------------------------------------------------
# GLU block tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestGLUBlock:
    def test_output_shape(self) -> None:
        from sibyl.learning.tabnet_model import _GLUBlock

        block = _GLUBlock(10, 8)
        x = torch.randn(4, 10)
        out = block(x)
        assert out.shape == (4, 8)

    def test_output_finite(self) -> None:
        from sibyl.learning.tabnet_model import _GLUBlock

        block = _GLUBlock(5, 3)
        x = torch.randn(2, 5)
        out = block(x)
        assert torch.isfinite(out).all()


# ---------------------------------------------------------------------------
# Attentive transformer tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestAttentiveTransformer:
    def test_produces_valid_masks(self) -> None:
        from sibyl.learning.tabnet_model import _AttentiveTransformer

        attn = _AttentiveTransformer(16, 8)
        x = torch.randn(4, 16)
        prior = torch.ones(4, 8)
        mask = attn(x, prior)
        assert mask.shape == (4, 8)
        # Masks should be non-negative (sparsemax output)
        assert (mask >= 0.0).all()

    def test_mask_sums_close_to_one(self) -> None:
        from sibyl.learning.tabnet_model import _AttentiveTransformer

        attn = _AttentiveTransformer(16, 8)
        x = torch.randn(4, 16)
        prior = torch.ones(4, 8)
        mask = attn(x, prior)
        # Each sample's mask should sum to ~1
        sums = mask.sum(dim=-1)
        for s in sums:
            assert abs(s.item() - 1.0) < 1e-4


# ---------------------------------------------------------------------------
# TabNet encoder tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestTabNetEncoder:
    def test_output_shapes(self) -> None:
        from sibyl.learning.tabnet_model import _TabNetEncoder

        enc = _TabNetEncoder(
            input_dim=8,
            hidden_dim=16,
            attention_dim=16,
            n_steps=3,
            n_shared=1,
            n_independent=1,
            relaxation_factor=1.5,
        )
        x = torch.randn(4, 8)
        output, importance, masks = enc(x)
        assert output.shape == (4, 16)
        assert importance.shape == (4, 8)
        assert len(masks) == 3
        for m in masks:
            assert m.shape == (4, 8)

    def test_importance_nonnegative(self) -> None:
        from sibyl.learning.tabnet_model import _TabNetEncoder

        enc = _TabNetEncoder(
            input_dim=6,
            hidden_dim=8,
            attention_dim=8,
            n_steps=2,
            n_shared=1,
            n_independent=1,
            relaxation_factor=1.5,
        )
        x = torch.randn(3, 6)
        _, importance, _ = enc(x)
        assert (importance >= 0.0).all()


# ---------------------------------------------------------------------------
# TabNetModel fit / predict tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestTabNetModelFit:
    def test_fit_returns_loss_history(self) -> None:
        X, y = _make_data()
        model = TabNetModel(config=_small_config())
        result = model.fit(X, y)
        assert "loss" in result
        assert len(result["loss"]) == 10  # n_epochs

    def test_loss_decreases(self) -> None:
        X, y = _make_data()
        model = TabNetModel(config=_small_config(n_epochs=30))
        result = model.fit(X, y)
        losses = result["loss"]
        # First loss > last loss (general trend)
        assert losses[-1] < losses[0]

    def test_predict_proba_range(self) -> None:
        X, y = _make_data()
        model = TabNetModel(config=_small_config())
        model.fit(X, y)
        probs = model.predict_proba(X)
        assert probs.shape == (len(X),)
        assert np.all(probs >= 0.0)
        assert np.all(probs <= 1.0)

    def test_predict_before_fit_raises(self) -> None:
        model = TabNetModel()
        with pytest.raises(RuntimeError, match="fit"):
            model.predict_proba(np.zeros((5, 3)))

    def test_feature_importance_shape(self) -> None:
        X, y = _make_data(n=50, n_features=6)
        model = TabNetModel(config=_small_config())
        model.fit(X, y)
        imp = model.feature_importance(X)
        assert imp.shape == (50, 6)

    def test_feature_importance_nonnegative(self) -> None:
        X, y = _make_data(n=50, n_features=6)
        model = TabNetModel(config=_small_config())
        model.fit(X, y)
        imp = model.feature_importance(X)
        assert np.all(imp >= 0.0)

    def test_feature_importance_before_fit_raises(self) -> None:
        model = TabNetModel()
        with pytest.raises(RuntimeError, match="fit"):
            model.feature_importance(np.zeros((5, 3)))


# ---------------------------------------------------------------------------
# Save / load tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestTabNetSaveLoad:
    def test_round_trip(self, tmp_path: Path) -> None:
        X, y = _make_data(n=80, n_features=6)
        model = TabNetModel(config=_small_config())
        model.fit(X, y)
        probs_before = model.predict_proba(X)

        save_dir = tmp_path / "tabnet_test"
        model.save(save_dir)

        loaded = TabNetModel.load(save_dir)
        probs_after = loaded.predict_proba(X)

        np.testing.assert_allclose(probs_before, probs_after, atol=1e-5)

    def test_save_unfitted_raises(self, tmp_path: Path) -> None:
        model = TabNetModel()
        with pytest.raises(RuntimeError, match="unfitted"):
            model.save(tmp_path / "nope")

    def test_config_preserved(self, tmp_path: Path) -> None:
        cfg = _small_config(relaxation_factor=2.0, sparsity_coefficient=0.01)
        X, y = _make_data(n=80, n_features=6)
        model = TabNetModel(config=cfg)
        model.fit(X, y)

        save_dir = tmp_path / "tabnet_cfg"
        model.save(save_dir)
        loaded = TabNetModel.load(save_dir)

        assert loaded.config.relaxation_factor == 2.0
        assert loaded.config.sparsity_coefficient == 0.01
        assert loaded.config.n_steps == 3


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestTabNetEdgeCases:
    def test_single_feature(self) -> None:
        rng = np.random.default_rng(42)
        X = rng.standard_normal((100, 1)).astype(np.float32)
        y = (X[:, 0] > 0).astype(np.float32)
        model = TabNetModel(config=_small_config())
        result = model.fit(X, y)
        assert len(result["loss"]) == 10
        probs = model.predict_proba(X)
        assert probs.shape == (100,)

    def test_few_samples(self) -> None:
        X, y = _make_data(n=10, n_features=4)
        model = TabNetModel(config=_small_config(batch_size=5))
        result = model.fit(X, y)
        assert len(result["loss"]) == 10

    def test_batch_larger_than_data(self) -> None:
        X, y = _make_data(n=20, n_features=4)
        model = TabNetModel(config=_small_config(batch_size=256))
        model.fit(X, y)
        probs = model.predict_proba(X)
        assert probs.shape == (20,)


# ---------------------------------------------------------------------------
# Torch unavailable
# ---------------------------------------------------------------------------


class TestTorchUnavailable:
    def test_fit_raises_without_torch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import sibyl.learning.tabnet_model as mod

        monkeypatch.setattr(mod, "torch", None)
        model = TabNetModel()
        with pytest.raises(ImportError, match="PyTorch"):
            model.fit(np.zeros((10, 5)), np.zeros(10))

    def test_predict_raises_without_torch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import sibyl.learning.tabnet_model as mod

        monkeypatch.setattr(mod, "torch", None)
        model = TabNetModel()
        with pytest.raises(ImportError, match="PyTorch"):
            model.predict_proba(np.zeros((10, 5)))


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestTabNetCheckpointIntegrity:
    """CKPT-FU-2: weights-hash commit-marker checks for the atomic save()/load()."""

    def _make_fitted_model(self) -> TabNetModel:
        X, y = _make_data(n=40, n_features=4)
        model = TabNetModel(config=_small_config(n_epochs=2))
        model.fit(X, y)
        return model

    def test_save_load_records_matching_hash(self, tmp_path: Path) -> None:
        import hashlib
        import json

        model = self._make_fitted_model()
        save_dir = tmp_path / "tabnet"
        model.save(save_dir)

        config = json.loads((save_dir / "config.json").read_text())
        assert "weights_sha256" in config

        actual = hashlib.sha256((save_dir / "tabnet.pt").read_bytes()).hexdigest()
        assert config["weights_sha256"] == actual

        loaded = TabNetModel.load(save_dir)
        assert loaded._fitted

    def test_torn_pair_raises_checkpoint_integrity_error(self, tmp_path: Path) -> None:
        from sibyl.atomic_io import CheckpointIntegrityError

        model = self._make_fitted_model()
        other = self._make_fitted_model()

        save_dir = tmp_path / "tabnet"
        model.save(save_dir)
        other_dir = tmp_path / "tabnet_other"
        other.save(other_dir)

        (save_dir / "tabnet.pt").write_bytes((other_dir / "tabnet.pt").read_bytes())

        with pytest.raises(CheckpointIntegrityError):
            TabNetModel.load(save_dir)

    def test_legacy_artifact_without_hash_still_loads(self, tmp_path: Path) -> None:
        import json

        model = self._make_fitted_model()
        save_dir = tmp_path / "tabnet"
        model.save(save_dir)

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["weights_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = TabNetModel.load(save_dir)
        assert loaded._fitted
