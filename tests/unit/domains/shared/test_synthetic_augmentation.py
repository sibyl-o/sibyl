"""Tests for VAE-based synthetic data augmentation."""

from __future__ import annotations

import numpy as np
import pytest

try:
    import torch  # noqa: F401

    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

pytestmark = pytest.mark.skipif(not HAS_TORCH, reason="torch not installed")


@pytest.fixture
def tail_data():
    """Generate synthetic training data with heavy tails."""
    rng = np.random.default_rng(42)
    n = 500
    n_features = 10
    X = rng.standard_normal((n, n_features)).astype(np.float32)
    # Create a return-like first feature with fat tails
    X[:, 0] = rng.standard_t(df=3, size=n).astype(np.float32)
    y = (X[:, 0] > 0).astype(int)
    return X, y


class TestVAEAugmentor:
    """Tests for VAEAugmentor beta-VAE implementation."""

    def test_vae_config_defaults(self):
        """VAEConfig should have expected default values."""
        from sibyl.domains.shared.synthetic_augmentation import VAEConfig

        cfg = VAEConfig()
        assert cfg.latent_dim == 8
        assert cfg.hidden_dim == 64
        assert cfg.n_epochs == 200
        assert cfg.lr == 1e-3
        assert cfg.beta == 1.0
        assert cfg.tail_quantile == 0.05

    def test_fit_and_generate(self, tail_data):
        """fit() then generate() should produce correctly shaped samples."""
        from sibyl.domains.shared.synthetic_augmentation import VAEAugmentor, VAEConfig

        X, y = tail_data
        aug = VAEAugmentor(VAEConfig(n_epochs=5))
        aug.fit(X, y)

        n_gen = 50
        X_syn, y_syn = aug.generate(n_gen)
        assert X_syn.shape == (n_gen, X.shape[1])
        assert y_syn.shape == (n_gen,)
        assert set(np.unique(y_syn)).issubset({0, 1})
        assert np.all(np.isfinite(X_syn))

    def test_generate_before_fit_raises(self):
        """generate() before fit() should raise RuntimeError."""
        from sibyl.domains.shared.synthetic_augmentation import VAEAugmentor

        aug = VAEAugmentor()
        with pytest.raises(RuntimeError, match="not been fit"):
            aug.generate(10)

    def test_save_load_roundtrip(self, tail_data, tmp_path):
        """Save/load should preserve generation capability."""
        from sibyl.domains.shared.synthetic_augmentation import VAEAugmentor, VAEConfig

        X, y = tail_data
        aug = VAEAugmentor(VAEConfig(n_epochs=5))
        aug.fit(X, y)

        save_path = str(tmp_path / "vae_aug")
        aug.save(save_path)

        loaded = VAEAugmentor.load(save_path)
        assert loaded._feature_dim == X.shape[1]
        assert loaded.config.latent_dim == 8

        X_syn, y_syn = loaded.generate(20)
        assert X_syn.shape == (20, X.shape[1])
        assert y_syn.shape == (20,)
        assert np.all(np.isfinite(X_syn))

    def test_custom_tail_quantile(self, tail_data):
        """fit() with tail_quantile=0.1 should work and select more data."""
        from sibyl.domains.shared.synthetic_augmentation import VAEAugmentor, VAEConfig

        X, y = tail_data
        aug = VAEAugmentor(VAEConfig(n_epochs=5))
        aug.fit(X, y, tail_quantile=0.1)

        assert aug._vae is not None
        assert aug._feature_dim == X.shape[1]

        X_syn, y_syn = aug.generate(30)
        assert X_syn.shape == (30, X.shape[1])
        assert y_syn.shape == (30,)

    def test_torch_unavailable(self, monkeypatch):
        """When torch is None, constructor should raise ImportError."""
        import sibyl.domains.shared.synthetic_augmentation as mod

        monkeypatch.setattr(mod, "torch", None)
        with pytest.raises(ImportError, match="PyTorch"):
            mod.VAEAugmentor()


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestVAEAugmentorCheckpointIntegrity:
    """CKPT-FU-2: weights-hash commit-marker checks for the atomic save()/load()."""

    def _make_fitted_aug(self, tail_data):
        from sibyl.domains.shared.synthetic_augmentation import VAEAugmentor, VAEConfig

        X, y = tail_data
        aug = VAEAugmentor(VAEConfig(n_epochs=2))
        aug.fit(X, y)
        return aug

    def test_save_load_records_matching_hash(self, tail_data, tmp_path) -> None:
        import hashlib
        import json

        from sibyl.domains.shared.synthetic_augmentation import VAEAugmentor

        aug = self._make_fitted_aug(tail_data)
        save_dir = tmp_path / "vae_aug"
        aug.save(str(save_dir))

        meta = json.loads((save_dir / "vae_meta.json").read_text())
        assert "weights_sha256" in meta

        actual = hashlib.sha256((save_dir / "vae.pt").read_bytes()).hexdigest()
        assert meta["weights_sha256"] == actual

        loaded = VAEAugmentor.load(str(save_dir))
        assert loaded._feature_dim is not None

    def test_torn_pair_raises_checkpoint_integrity_error(self, tail_data, tmp_path) -> None:
        from sibyl.atomic_io import CheckpointIntegrityError
        from sibyl.domains.shared.synthetic_augmentation import VAEAugmentor

        aug = self._make_fitted_aug(tail_data)
        other = self._make_fitted_aug(tail_data)

        save_dir = tmp_path / "vae_aug"
        aug.save(str(save_dir))
        other_dir = tmp_path / "vae_aug_other"
        other.save(str(other_dir))

        (save_dir / "vae.pt").write_bytes((other_dir / "vae.pt").read_bytes())

        with pytest.raises(CheckpointIntegrityError):
            VAEAugmentor.load(str(save_dir))

    def test_legacy_artifact_without_hash_still_loads(self, tail_data, tmp_path) -> None:
        import json

        from sibyl.domains.shared.synthetic_augmentation import VAEAugmentor

        aug = self._make_fitted_aug(tail_data)
        save_dir = tmp_path / "vae_aug"
        aug.save(str(save_dir))

        meta_path = save_dir / "vae_meta.json"
        meta = json.loads(meta_path.read_text())
        del meta["weights_sha256"]
        meta_path.write_text(json.dumps(meta))

        loaded = VAEAugmentor.load(str(save_dir))
        assert loaded._feature_dim is not None
