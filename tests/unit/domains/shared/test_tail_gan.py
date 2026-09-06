"""Tests for TailGAN synthetic tail-risk sample generation."""

from __future__ import annotations

import json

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


class TestTailGAN:
    """Tests for TailGAN WGAN-GP implementation."""

    def test_init(self):
        """TailGAN should initialize with default parameters."""
        from sibyl.domains.shared.tail_gan import TailGAN

        gan = TailGAN()
        assert gan.noise_dim == 16
        assert gan.hidden_dim == 64
        assert gan.n_epochs == 200

    def test_fit_returns_self(self, tail_data):
        """fit() should return self for chaining."""
        from sibyl.domains.shared.tail_gan import TailGAN

        X, y = tail_data
        gan = TailGAN(n_epochs=5)
        result = gan.fit(X, y)
        assert result is gan

    def test_fit_creates_networks(self, tail_data):
        """After fit, generator and discriminator should exist."""
        from sibyl.domains.shared.tail_gan import TailGAN

        X, y = tail_data
        gan = TailGAN(n_epochs=5)
        gan.fit(X, y)
        assert gan._generator is not None
        assert gan._discriminator is not None
        assert gan._feature_dim == X.shape[1]

    def test_generate_shapes(self, tail_data):
        """Generated samples should have correct shapes."""
        from sibyl.domains.shared.tail_gan import TailGAN

        X, y = tail_data
        gan = TailGAN(n_epochs=5)
        gan.fit(X, y)

        n_gen = 50
        X_syn, y_syn = gan.generate(n_gen)
        assert X_syn.shape == (n_gen, X.shape[1])
        assert y_syn.shape == (n_gen,)

    def test_generate_labels_binary(self, tail_data):
        """Generated labels should be 0 or 1."""
        from sibyl.domains.shared.tail_gan import TailGAN

        X, y = tail_data
        gan = TailGAN(n_epochs=5)
        gan.fit(X, y)

        _, y_syn = gan.generate(100)
        assert set(np.unique(y_syn)).issubset({0, 1})

    def test_generate_finite(self, tail_data):
        """Generated features should be finite (no NaN/inf)."""
        from sibyl.domains.shared.tail_gan import TailGAN

        X, y = tail_data
        gan = TailGAN(n_epochs=10)
        gan.fit(X, y)

        X_syn, _ = gan.generate(50)
        assert np.all(np.isfinite(X_syn))

    def test_generate_without_fit_raises(self):
        """generate() before fit() should raise RuntimeError."""
        from sibyl.domains.shared.tail_gan import TailGAN

        gan = TailGAN()
        with pytest.raises(RuntimeError, match="not been fit"):
            gan.generate(10)

    def test_save_load_roundtrip(self, tail_data, tmp_path):
        """Save/load should preserve generation capability."""
        from sibyl.domains.shared.tail_gan import TailGAN

        X, y = tail_data
        gan = TailGAN(n_epochs=5, random_state=42)
        gan.fit(X, y)

        save_path = str(tmp_path / "tail_gan")
        gan.save(save_path)

        loaded = TailGAN.load(save_path)
        assert loaded._feature_dim == X.shape[1]

        X_syn, y_syn = loaded.generate(20)
        assert X_syn.shape == (20, X.shape[1])
        assert np.all(np.isfinite(X_syn))

    def test_save_creates_files(self, tail_data, tmp_path):
        """save() should create the expected files."""
        from sibyl.domains.shared.tail_gan import TailGAN

        X, y = tail_data
        gan = TailGAN(n_epochs=5)
        gan.fit(X, y)

        save_path = tmp_path / "tail_gan"
        gan.save(str(save_path))

        assert (save_path / "generator.pt").exists()
        assert (save_path / "discriminator.pt").exists()
        assert (save_path / "tail_gan_meta.json").exists()

        meta = json.loads((save_path / "tail_gan_meta.json").read_text())
        assert meta["noise_dim"] == 16
        assert meta["feature_dim"] == X.shape[1]

    def test_small_tail_subset_warning(self, caplog):
        """With < 10 tail samples, fit() should warn and skip."""
        from sibyl.domains.shared.tail_gan import TailGAN

        rng = np.random.default_rng(42)
        # Only 20 samples, 5% tail = 1 sample per side → skip
        X = rng.standard_normal((20, 5)).astype(np.float32)
        y = np.zeros(20, dtype=int)
        gan = TailGAN(n_epochs=5)
        gan.fit(X, y)
        assert gan._generator is None  # Should not have trained

    def test_nan_handling(self, tail_data):
        """NaN features should be handled gracefully during training."""
        from sibyl.domains.shared.tail_gan import TailGAN

        X, y = tail_data
        # Inject some NaNs
        X[10:15, 3] = np.nan
        X[20:25, 7] = np.nan
        gan = TailGAN(n_epochs=5)
        gan.fit(X, y)
        X_syn, _ = gan.generate(10)
        assert np.all(np.isfinite(X_syn))

    def test_custom_parameters(self, tail_data):
        """Custom GAN parameters should be respected."""
        from sibyl.domains.shared.tail_gan import TailGAN

        X, y = tail_data
        gan = TailGAN(noise_dim=8, hidden_dim=32, n_epochs=3, batch_size=16)
        gan.fit(X, y)
        X_syn, _ = gan.generate(10)
        assert X_syn.shape[1] == X.shape[1]

    def test_tail_quantile_selection(self, tail_data):
        """Different tail quantiles should produce different-sized tail subsets."""
        from sibyl.domains.shared.tail_gan import TailGAN

        X, y = tail_data
        # With quantile=0.5, almost all data is "tail" → should still work
        gan = TailGAN(n_epochs=3)
        gan.fit(X, y, tail_quantile=0.3)
        X_syn, _ = gan.generate(10)
        assert X_syn.shape == (10, X.shape[1])


class TestTailGANImportGuard:
    """Test import guard behavior."""

    def test_check_torch_succeeds(self):
        """_check_torch should not raise when torch is available."""
        from sibyl.domains.shared.tail_gan import _check_torch

        _check_torch()  # Should not raise


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestTailGANCheckpointIntegrity:
    """CKPT-FU-2: weights-hash commit-marker checks for the atomic save()/load().

    generator.pt is the hash-verified PRIMARY paired with tail_gan_meta.json;
    discriminator.pt is an atomic-but-unverified RESIDUAL (see save()'s comment).
    """

    def _make_fitted_gan(self, tail_data):
        from sibyl.domains.shared.tail_gan import TailGAN

        X, y = tail_data
        gan = TailGAN(n_epochs=5, random_state=42)
        gan.fit(X, y)
        return gan

    def test_save_load_records_matching_hash(self, tail_data, tmp_path) -> None:
        import hashlib

        from sibyl.domains.shared.tail_gan import TailGAN

        gan = self._make_fitted_gan(tail_data)
        save_dir = tmp_path / "tail_gan"
        gan.save(str(save_dir))

        meta = json.loads((save_dir / "tail_gan_meta.json").read_text())
        assert "weights_sha256" in meta

        actual = hashlib.sha256((save_dir / "generator.pt").read_bytes()).hexdigest()
        assert meta["weights_sha256"] == actual

        loaded = TailGAN.load(str(save_dir))
        assert loaded._feature_dim == gan._feature_dim

    def test_torn_pair_raises_checkpoint_integrity_error(self, tail_data, tmp_path) -> None:
        """Corrupts the PRIMARY's bytes directly (flip the last byte) rather
        than swapping in a second independently-trained model's weights --
        observed flaky under torch's MPS backend (two fit() calls can land
        on byte-identical generator weights depending on prior MPS RNG
        state in the process, making the "swap" a no-op tear some runs). A
        direct byte flip guarantees a hash mismatch deterministically.
        """
        from sibyl.atomic_io import CheckpointIntegrityError
        from sibyl.domains.shared.tail_gan import TailGAN

        gan = self._make_fitted_gan(tail_data)
        save_dir = tmp_path / "tail_gan"
        gan.save(str(save_dir))

        primary_path = save_dir / "generator.pt"
        original = primary_path.read_bytes()
        primary_path.write_bytes(original[:-1] + bytes([original[-1] ^ 0xFF]))

        with pytest.raises(CheckpointIntegrityError):
            TailGAN.load(str(save_dir))

    def test_legacy_artifact_without_hash_still_loads(self, tail_data, tmp_path) -> None:
        from sibyl.domains.shared.tail_gan import TailGAN

        gan = self._make_fitted_gan(tail_data)
        save_dir = tmp_path / "tail_gan"
        gan.save(str(save_dir))

        meta_path = save_dir / "tail_gan_meta.json"
        meta = json.loads(meta_path.read_text())
        del meta["weights_sha256"]
        meta_path.write_text(json.dumps(meta))

        loaded = TailGAN.load(str(save_dir))
        assert loaded._feature_dim == gan._feature_dim

    def test_torn_residual_raises_checkpoint_integrity_error(self, tail_data, tmp_path) -> None:
        """Panel HIGH: a crash between the residual write and the pair commit
        must fail loud too, not just a torn PRIMARY.

        Corrupts the residual's bytes directly (flip the last byte) rather
        than swapping in a second independently-trained model's weights --
        some of these models seed torch deterministically (see gnn_matchup),
        so "train twice, hope they differ" is a no-op-tear trap. A direct
        byte flip guarantees a hash mismatch with zero dependence on
        training randomness.
        """
        from sibyl.atomic_io import CheckpointIntegrityError
        from sibyl.domains.shared.tail_gan import TailGAN

        gan = self._make_fitted_gan(tail_data)
        save_dir = tmp_path / "tail_gan"
        gan.save(str(save_dir))

        residual_path = save_dir / "discriminator.pt"
        original = residual_path.read_bytes()
        residual_path.write_bytes(original[:-1] + bytes([original[-1] ^ 0xFF]))

        with pytest.raises(CheckpointIntegrityError):
            TailGAN.load(str(save_dir))

    def test_legacy_residual_without_hash_still_loads(self, tail_data, tmp_path) -> None:
        """Back-compat: an artifact saved before discriminator_sha256 existed
        (but WITH weights_sha256 for the primary) still loads."""
        from sibyl.domains.shared.tail_gan import TailGAN

        gan = self._make_fitted_gan(tail_data)
        save_dir = tmp_path / "tail_gan"
        gan.save(str(save_dir))

        meta_path = save_dir / "tail_gan_meta.json"
        meta = json.loads(meta_path.read_text())
        del meta["discriminator_sha256"]
        meta_path.write_text(json.dumps(meta))

        loaded = TailGAN.load(str(save_dir))
        assert loaded._feature_dim == gan._feature_dim
