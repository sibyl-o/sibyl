"""Tests for multi-task cross-domain learning."""

from __future__ import annotations

import numpy as np
import pytest

try:
    import torch

    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

from sibyl.learning.multi_task import MultiTaskConfig

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Two fake domains: "alpha" (5 features), "beta" (8 features)
DOMAIN_DIMS = {"alpha": 5, "beta": 8}
TINY_CONFIG = MultiTaskConfig(
    shared_dim=16,
    n_layers=1,
    n_heads=2,
    d_ff=32,
    dropout=0.0,
    n_epochs=3,
    batch_size=16,
    lr=1e-3,
)


def _make_domain_data(
    n: int = 50, n_features: int = 5, seed: int = 42
) -> tuple[np.ndarray, np.ndarray]:
    """Generate random (X, y) for a fake domain."""
    rng = np.random.default_rng(seed)
    X = rng.standard_normal((n, n_features)).astype(np.float32)
    y = (X[:, 0] > 0).astype(np.float32)
    return X, y


def _make_all_domain_data() -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Generate data for both fake domains."""
    return {
        "alpha": _make_domain_data(50, 5, seed=42),
        "beta": _make_domain_data(50, 8, seed=99),
    }


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class TestConfig:
    def test_config_defaults(self) -> None:
        cfg = MultiTaskConfig()
        assert cfg.shared_dim == 128
        assert cfg.n_layers == 2
        assert cfg.n_heads == 4
        assert cfg.d_ff == 256
        assert cfg.dropout == 0.1
        assert cfg.n_epochs == 50
        assert cfg.batch_size == 32
        assert cfg.lr == 1e-3
        assert cfg.domain_weights == {}
        assert cfg.freeze_backbone is False

    def test_config_custom(self) -> None:
        cfg = MultiTaskConfig(shared_dim=64, n_layers=3, n_heads=8)
        assert cfg.shared_dim == 64
        assert cfg.n_layers == 3
        assert cfg.n_heads == 8


# ---------------------------------------------------------------------------
# Network components (require torch)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestDomainProjection:
    def test_domain_projection_shape(self) -> None:
        from sibyl.learning.multi_task import _DomainProjection

        proj = _DomainProjection(input_dim=10, shared_dim=16, dropout=0.0)
        x = torch.randn(4, 10)
        out = proj(x)
        assert out.shape == (4, 16)

    def test_domain_projection_different_dims(self) -> None:
        from sibyl.learning.multi_task import _DomainProjection

        for in_dim in [5, 89, 197, 418]:
            proj = _DomainProjection(input_dim=in_dim, shared_dim=32)
            x = torch.randn(2, in_dim)
            out = proj(x)
            assert out.shape == (2, 32)


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestDomainHead:
    def test_domain_head_shape(self) -> None:
        from sibyl.learning.multi_task import _DomainHead

        head = _DomainHead(shared_dim=16, dropout=0.0)
        x = torch.randn(4, 16)
        out = head(x)
        assert out.shape == (4, 1)

    def test_domain_head_output_range(self) -> None:
        from sibyl.learning.multi_task import _DomainHead

        head = _DomainHead(shared_dim=16, dropout=0.0)
        x = torch.randn(20, 16)
        out = head(x)
        # Sigmoid output must be in [0, 1]
        assert (out >= 0.0).all()
        assert (out <= 1.0).all()


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestMultiTaskNetwork:
    def test_network_forward_shape(self) -> None:
        from sibyl.learning.multi_task import _MultiTaskNetwork

        net = _MultiTaskNetwork(DOMAIN_DIMS, TINY_CONFIG)
        for domain, dim in DOMAIN_DIMS.items():
            x = torch.randn(4, dim)
            out = net(x, domain)
            assert out.shape == (4, 1), f"Failed for domain {domain}"

    def test_network_forward_shared(self) -> None:
        from sibyl.learning.multi_task import _MultiTaskNetwork

        net = _MultiTaskNetwork(DOMAIN_DIMS, TINY_CONFIG)
        x = torch.randn(4, 5)
        h = net.forward_shared(x, "alpha")
        assert h.shape == (4, TINY_CONFIG.shared_dim)


# ---------------------------------------------------------------------------
# MultiTaskModel (require torch)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestMultiTaskModel:
    def test_model_fit_and_predict(self) -> None:
        from sibyl.learning.multi_task import MultiTaskModel

        model = MultiTaskModel(DOMAIN_DIMS, TINY_CONFIG)
        assert not model.is_fitted
        assert set(model.domains) == {"alpha", "beta"}

        data = _make_all_domain_data()
        losses = model.fit(data, verbose=False)

        assert model.is_fitted
        # Loss histories have one entry per epoch
        for domain in data:
            assert len(losses[domain]) == TINY_CONFIG.n_epochs

        # Predict on both domains
        for domain, dim in DOMAIN_DIMS.items():
            X_test = np.random.randn(10, dim).astype(np.float32)
            probs = model.predict(domain, X_test)
            assert probs.shape == (10,)
            assert np.all(probs >= 0.0)
            assert np.all(probs <= 1.0)

    def test_model_predict_before_fit_raises(self) -> None:
        from sibyl.learning.multi_task import MultiTaskModel

        model = MultiTaskModel(DOMAIN_DIMS, TINY_CONFIG)
        with pytest.raises(RuntimeError, match="not fitted"):
            model.predict("alpha", np.zeros((1, 5), dtype=np.float32))

    def test_model_predict_unknown_domain_raises(self) -> None:
        from sibyl.learning.multi_task import MultiTaskModel

        model = MultiTaskModel(DOMAIN_DIMS, TINY_CONFIG)
        data = _make_all_domain_data()
        model.fit(data, verbose=False)

        with pytest.raises(ValueError, match="Unknown domain"):
            model.predict("nonexistent", np.zeros((1, 5), dtype=np.float32))

    def test_model_predict_single(self) -> None:
        from sibyl.learning.multi_task import MultiTaskModel

        model = MultiTaskModel(DOMAIN_DIMS, TINY_CONFIG)
        model.fit(_make_all_domain_data(), verbose=False)

        x = np.random.randn(5).astype(np.float32)
        prob = model.predict_single("alpha", x)
        assert isinstance(prob, float)
        assert 0.0 <= prob <= 1.0

    def test_model_save_load_roundtrip(self, tmp_path: str) -> None:
        from sibyl.learning.multi_task import MultiTaskModel

        model = MultiTaskModel(DOMAIN_DIMS, TINY_CONFIG)
        model.fit(_make_all_domain_data(), verbose=False)

        save_dir = str(tmp_path)
        model.save(save_dir)

        loaded = MultiTaskModel.load(save_dir)
        assert loaded.is_fitted
        assert set(loaded.domains) == set(model.domains)

        # Predictions should match
        X_test = np.random.randn(5, 5).astype(np.float32)
        orig = model.predict("alpha", X_test)
        restored = loaded.predict("alpha", X_test)
        np.testing.assert_allclose(orig, restored, atol=1e-5)

    def test_model_freeze_unfreeze_backbone(self) -> None:
        from sibyl.learning.multi_task import MultiTaskModel

        model = MultiTaskModel(DOMAIN_DIMS, TINY_CONFIG)
        model.fit(_make_all_domain_data(), verbose=False)

        # Freeze
        model.freeze_backbone()
        for param in model._network.backbone.parameters():
            assert not param.requires_grad

        # Heads should still be trainable
        for param in model._network.heads["alpha"].parameters():
            assert param.requires_grad

        # Unfreeze
        model.unfreeze_backbone()
        for param in model._network.backbone.parameters():
            assert param.requires_grad

    def test_model_shared_representation(self) -> None:
        from sibyl.learning.multi_task import MultiTaskModel

        model = MultiTaskModel(DOMAIN_DIMS, TINY_CONFIG)
        model.fit(_make_all_domain_data(), verbose=False)

        X = np.random.randn(10, 5).astype(np.float32)
        h = model.get_shared_representation("alpha", X)
        assert h.shape == (10, TINY_CONFIG.shared_dim)

    def test_model_shared_representation_before_fit_raises(self) -> None:
        from sibyl.learning.multi_task import MultiTaskModel

        model = MultiTaskModel(DOMAIN_DIMS, TINY_CONFIG)
        with pytest.raises(RuntimeError, match="not fitted"):
            model.get_shared_representation("alpha", np.zeros((1, 5), dtype=np.float32))

    def test_model_handles_nan_input(self) -> None:
        from sibyl.learning.multi_task import MultiTaskModel

        model = MultiTaskModel(DOMAIN_DIMS, TINY_CONFIG)
        model.fit(_make_all_domain_data(), verbose=False)

        X = np.full((3, 5), np.nan, dtype=np.float32)
        probs = model.predict("alpha", X)
        assert probs.shape == (3,)
        assert not np.any(np.isnan(probs))

    def test_model_custom_domain_weights(self) -> None:
        from sibyl.learning.multi_task import MultiTaskModel

        cfg = MultiTaskConfig(
            shared_dim=16,
            n_layers=1,
            n_heads=2,
            d_ff=32,
            dropout=0.0,
            n_epochs=2,
            batch_size=16,
            domain_weights={"alpha": 0.8, "beta": 0.2},
        )
        model = MultiTaskModel(DOMAIN_DIMS, cfg)
        losses = model.fit(_make_all_domain_data(), verbose=False)
        # Should complete without error
        assert len(losses["alpha"]) == 2
        assert len(losses["beta"]) == 2


# ---------------------------------------------------------------------------
# Trainer
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestMultiTaskTrainer:
    def test_trainer_extract_features(self) -> None:
        import pandas as pd

        from sibyl.learning.multi_task_trainer import MultiTaskTrainer

        df = pd.DataFrame(
            {
                "f1": [1.0, 2.0, 3.0, np.nan],
                "f2": [4.0, 5.0, 6.0, 7.0],
                "label": [0.0, 1.0, 1.0, 0.0],
            }
        )
        X, y = MultiTaskTrainer._extract_features(df, ["f1", "f2"], "label")
        assert X.shape == (4, 2)
        assert y.shape == (4,)
        assert X.dtype == np.float32
        # NaN should be filled with 0
        assert X[3, 0] == 0.0

    def test_trainer_train(self) -> None:
        import pandas as pd

        from sibyl.learning.multi_task_trainer import MultiTaskTrainer

        rng = np.random.default_rng(42)
        n = 60

        df_a = pd.DataFrame(
            {
                **{f"f{i}": rng.standard_normal(n) for i in range(5)},
                "label": rng.integers(0, 2, size=n).astype(float),
            }
        )
        df_b = pd.DataFrame(
            {
                **{f"g{i}": rng.standard_normal(n) for i in range(8)},
                "label": rng.integers(0, 2, size=n).astype(float),
            }
        )

        trainer = MultiTaskTrainer()
        model, losses = trainer.train(
            domain_dfs={
                "alpha": (df_a, [f"f{i}" for i in range(5)]),
                "beta": (df_b, [f"g{i}" for i in range(8)]),
            },
            config=TINY_CONFIG,
            val_frac=0.2,
            verbose=False,
        )

        assert model.is_fitted
        assert "alpha" in losses
        assert "beta" in losses

    def test_trainer_skips_small_domains(self) -> None:
        import pandas as pd

        from sibyl.learning.multi_task_trainer import MultiTaskTrainer

        rng = np.random.default_rng(42)

        # alpha has enough data, beta is too small after split
        df_a = pd.DataFrame(
            {
                **{f"f{i}": rng.standard_normal(60) for i in range(5)},
                "label": rng.integers(0, 2, size=60).astype(float),
            }
        )
        df_b = pd.DataFrame(
            {
                **{f"g{i}": rng.standard_normal(5) for i in range(3)},
                "label": rng.integers(0, 2, size=5).astype(float),
            }
        )

        trainer = MultiTaskTrainer(min_samples=10)
        model, losses = trainer.train(
            domain_dfs={
                "alpha": (df_a, [f"f{i}" for i in range(5)]),
                "beta": (df_b, [f"g{i}" for i in range(3)]),
            },
            config=TINY_CONFIG,
            verbose=False,
        )

        # Only alpha should be trained
        assert model.is_fitted
        assert "alpha" in losses
        assert "beta" not in losses

    def test_trainer_all_small_raises(self) -> None:
        import pandas as pd

        from sibyl.learning.multi_task_trainer import MultiTaskTrainer

        rng = np.random.default_rng(42)
        df = pd.DataFrame(
            {
                "f0": rng.standard_normal(3),
                "label": [0.0, 1.0, 0.0],
            }
        )

        trainer = MultiTaskTrainer(min_samples=10)
        with pytest.raises(ValueError, match="No domains"):
            trainer.train(
                domain_dfs={"tiny": (df, ["f0"])},
                config=TINY_CONFIG,
                verbose=False,
            )

    def test_trainer_from_arrays(self) -> None:
        from sibyl.learning.multi_task_trainer import MultiTaskTrainer

        trainer = MultiTaskTrainer()
        data = _make_all_domain_data()
        model, losses = trainer.train_from_arrays(
            data,
            config=TINY_CONFIG,
            verbose=False,
        )
        assert model.is_fitted
        assert "alpha" in losses
        assert "beta" in losses


# ---------------------------------------------------------------------------
# Torch unavailable
# ---------------------------------------------------------------------------


class TestTorchUnavailable:
    def test_torch_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When torch is None, MultiTaskModel raises ImportError."""
        import sibyl.learning.multi_task as mod

        monkeypatch.setattr(mod, "torch", None)
        with pytest.raises(ImportError, match="PyTorch"):
            from sibyl.learning.multi_task import MultiTaskModel

            MultiTaskModel({"x": 5})


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestMultiTaskCheckpointIntegrity:
    """CKPT-FU-2: weights-hash commit-marker checks for the atomic save()/load()."""

    def _make_fitted_model(self):
        from sibyl.learning.multi_task import MultiTaskModel

        model = MultiTaskModel(DOMAIN_DIMS, TINY_CONFIG)
        model.fit(_make_all_domain_data(), verbose=False)
        return model

    def test_save_load_records_matching_hash(self, tmp_path) -> None:
        import hashlib
        import json

        from sibyl.learning.multi_task import MultiTaskModel

        model = self._make_fitted_model()
        save_dir = tmp_path / "multi_task"
        model.save(str(save_dir))

        config = json.loads((save_dir / "config.json").read_text())
        assert "weights_sha256" in config

        actual = hashlib.sha256((save_dir / "model.pt").read_bytes()).hexdigest()
        assert config["weights_sha256"] == actual

        loaded = MultiTaskModel.load(str(save_dir))
        assert loaded.is_fitted

    def test_torn_pair_raises_checkpoint_integrity_error(self, tmp_path) -> None:
        from sibyl.atomic_io import CheckpointIntegrityError
        from sibyl.learning.multi_task import MultiTaskModel

        model = self._make_fitted_model()
        other = self._make_fitted_model()

        save_dir = tmp_path / "multi_task"
        model.save(str(save_dir))
        other_dir = tmp_path / "multi_task_other"
        other.save(str(other_dir))

        (save_dir / "model.pt").write_bytes((other_dir / "model.pt").read_bytes())

        with pytest.raises(CheckpointIntegrityError):
            MultiTaskModel.load(str(save_dir))

    def test_legacy_artifact_without_hash_still_loads(self, tmp_path) -> None:
        import json

        from sibyl.learning.multi_task import MultiTaskModel

        model = self._make_fitted_model()
        save_dir = tmp_path / "multi_task"
        model.save(str(save_dir))

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["weights_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = MultiTaskModel.load(str(save_dir))
        assert loaded.is_fitted
