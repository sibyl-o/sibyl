"""Tests for DiscreteTokenizer -- continuous-to-discrete time series encoding."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.learning.discrete_tokenizer import (
    DiscreteTokenizer,
    TokenizerConfig,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_data(n: int = 500, d: int = 1, seed: int = 42) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.standard_normal((n, d)) if d > 1 else rng.standard_normal(n)


# ---------------------------------------------------------------------------
# TokenizerConfig
# ---------------------------------------------------------------------------


class TestTokenizerConfig:
    def test_defaults(self) -> None:
        cfg = TokenizerConfig()
        assert cfg.vocab_size == 256
        assert cfg.method == "quantile"
        assert cfg.embedding_dim == 32
        assert cfg.commitment_cost == 0.25
        assert cfg.n_epochs == 50
        assert cfg.ema_decay == 0.999

    def test_frozen(self) -> None:
        cfg = TokenizerConfig()
        with pytest.raises(AttributeError):
            cfg.vocab_size = 64  # type: ignore[misc]

    def test_custom_values(self) -> None:
        cfg = TokenizerConfig(vocab_size=64, method="kmeans", embedding_dim=16)
        assert cfg.vocab_size == 64
        assert cfg.method == "kmeans"
        assert cfg.embedding_dim == 16


# ---------------------------------------------------------------------------
# Quantile tokenizer
# ---------------------------------------------------------------------------


class TestQuantileTokenizer:
    def test_tokens_in_range(self) -> None:
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=32, method="quantile"))
        data = _make_data(200)
        tok.fit(data)
        tokens = tok.encode(data)
        assert tokens.dtype in (np.int64, np.int32)
        assert tokens.min() >= 0
        assert tokens.max() < 32

    def test_decode_approx(self) -> None:
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=256, method="quantile"))
        data = _make_data(500)
        tok.fit(data)
        tokens = tok.encode(data)
        recon = tok.decode(tokens)
        # Reconstruction should be close to original within bin width
        assert recon.shape == tokens.shape
        # Mean absolute error should be small (< 0.1 for 256 bins on std normal)
        mae = np.mean(np.abs(recon - data))
        assert mae < 0.1, f"MAE={mae} too large for 256 bins"

    def test_encode_is_integer(self) -> None:
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=16, method="quantile"))
        data = _make_data(100)
        tok.fit(data)
        tokens = tok.encode(data)
        assert np.issubdtype(tokens.dtype, np.integer)

    def test_small_vocab(self) -> None:
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=4, method="quantile"))
        data = _make_data(200)
        tok.fit(data)
        tokens = tok.encode(data)
        assert tokens.min() >= 0
        assert tokens.max() < 4

    def test_2d_data(self) -> None:
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=32, method="quantile"))
        data = _make_data(100, d=3)
        tok.fit(data)
        tokens = tok.encode(data)
        assert tokens.dtype in (np.int64, np.int32)
        assert len(tokens) == 300  # 100 * 3 flattened

    def test_constant_data(self) -> None:
        """Constant data should produce a single unique token."""
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=16, method="quantile"))
        data = np.ones(100)
        tok.fit(data)
        tokens = tok.encode(data)
        assert len(np.unique(tokens)) == 1


# ---------------------------------------------------------------------------
# KMeans tokenizer
# ---------------------------------------------------------------------------


class TestKMeansTokenizer:
    def test_tokens_in_range(self) -> None:
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=16, method="kmeans"))
        data = _make_data(200)
        tok.fit(data)
        tokens = tok.encode(data)
        assert tokens.dtype in (np.int64, np.int32)
        assert tokens.min() >= 0
        assert tokens.max() < 16

    def test_decode_returns_centroids(self) -> None:
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=8, method="kmeans"))
        data = _make_data(300)
        tok.fit(data)
        tokens = tok.encode(data)
        recon = tok.decode(tokens)
        # Each reconstructed value should equal a centroid
        assert tok._centroids is not None
        for v in np.unique(recon):
            assert np.any(np.isclose(tok._centroids.ravel(), v, atol=1e-10))

    def test_encode_is_integer(self) -> None:
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=8, method="kmeans"))
        data = _make_data(100)
        tok.fit(data)
        tokens = tok.encode(data)
        assert np.issubdtype(tokens.dtype, np.integer)

    def test_small_vocab(self) -> None:
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=4, method="kmeans"))
        data = _make_data(200)
        tok.fit(data)
        tokens = tok.encode(data)
        assert tokens.min() >= 0
        unique = np.unique(tokens)
        assert len(unique) <= 4

    def test_2d_data(self) -> None:
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=8, method="kmeans"))
        data = _make_data(100, d=3)
        tok.fit(data)
        tokens = tok.encode(data)
        assert len(tokens) == 100  # one token per sample
        recon = tok.decode(tokens)
        assert recon.shape == (100, 3)

    def test_constant_data(self) -> None:
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=8, method="kmeans"))
        data = np.ones(100)
        tok.fit(data)
        tokens = tok.encode(data)
        assert len(np.unique(tokens)) == 1


# ---------------------------------------------------------------------------
# VQ-VAE tokenizer (torch required)
# ---------------------------------------------------------------------------


class TestVQVAETokenizer:
    @pytest.fixture(autouse=True)
    def _require_torch(self) -> None:
        pytest.importorskip("torch")

    def test_tokens_in_range(self) -> None:
        tok = DiscreteTokenizer(
            TokenizerConfig(vocab_size=16, method="vqvae", n_epochs=5, embedding_dim=8)
        )
        data = _make_data(200)
        tok.fit(data)
        tokens = tok.encode(data)
        assert tokens.dtype in (np.int64, np.int32)
        assert tokens.min() >= 0
        assert tokens.max() < 16

    def test_encode_decode_roundtrip(self) -> None:
        tok = DiscreteTokenizer(
            TokenizerConfig(vocab_size=16, method="vqvae", n_epochs=10, embedding_dim=8)
        )
        data = _make_data(200)
        tok.fit(data)
        tokens = tok.encode(data)
        recon = tok.decode(tokens)
        # VQ-VAE reconstruction is lossy but should have finite values
        assert recon.shape == (200,)
        assert np.all(np.isfinite(recon))

    def test_encode_is_integer(self) -> None:
        tok = DiscreteTokenizer(
            TokenizerConfig(vocab_size=16, method="vqvae", n_epochs=3, embedding_dim=8)
        )
        data = _make_data(100)
        tok.fit(data)
        tokens = tok.encode(data)
        assert np.issubdtype(tokens.dtype, np.integer)

    def test_2d_data(self) -> None:
        tok = DiscreteTokenizer(
            TokenizerConfig(vocab_size=8, method="vqvae", n_epochs=5, embedding_dim=8)
        )
        data = _make_data(100, d=3)
        tok.fit(data)
        tokens = tok.encode(data)
        assert len(tokens) == 100
        recon = tok.decode(tokens)
        assert recon.shape == (100, 3)


# ---------------------------------------------------------------------------
# General / cross-method tests
# ---------------------------------------------------------------------------


class TestGeneralBehavior:
    def test_fit_required_before_encode(self) -> None:
        tok = DiscreteTokenizer()
        with pytest.raises(RuntimeError, match="not fitted"):
            tok.encode(np.array([1.0, 2.0, 3.0]))

    def test_fit_required_before_decode(self) -> None:
        tok = DiscreteTokenizer()
        with pytest.raises(RuntimeError, match="not fitted"):
            tok.decode(np.array([0, 1, 2]))

    def test_unknown_method_raises(self) -> None:
        tok = DiscreteTokenizer(TokenizerConfig(method="invalid"))
        with pytest.raises(ValueError, match="Unknown tokenizer method"):
            tok.fit(np.array([1.0, 2.0, 3.0]))

    def test_vocab_utilization_quantile(self) -> None:
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=256, method="quantile"))
        data = _make_data(1000)
        tok.fit(data)
        tok.encode(data)
        util = tok.vocab_utilization()
        assert 0.0 < util <= 1.0

    def test_vocab_utilization_constant(self) -> None:
        """Constant data should yield very low utilization."""
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=64, method="quantile"))
        data = np.ones(100)
        tok.fit(data)
        tok.encode(data)
        util = tok.vocab_utilization()
        # Only 1 unique token out of 64
        assert util == pytest.approx(1 / 64, abs=0.02)

    def test_vocab_utilization_before_encode(self) -> None:
        tok = DiscreteTokenizer()
        assert tok.vocab_utilization() == 0.0


class TestSaveLoad:
    def test_quantile_save_load(self, tmp_path: object) -> None:
        path = str(tmp_path)
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=32, method="quantile"))
        data = _make_data(200)
        tok.fit(data)
        original_tokens = tok.encode(data)
        tok.save(path)

        loaded = DiscreteTokenizer.load(path)
        loaded_tokens = loaded.encode(data)
        np.testing.assert_array_equal(original_tokens, loaded_tokens)

    def test_kmeans_save_load(self, tmp_path: object) -> None:
        path = str(tmp_path)
        tok = DiscreteTokenizer(TokenizerConfig(vocab_size=8, method="kmeans"))
        data = _make_data(200)
        tok.fit(data)
        original_tokens = tok.encode(data)
        tok.save(path)

        loaded = DiscreteTokenizer.load(path)
        loaded_tokens = loaded.encode(data)
        np.testing.assert_array_equal(original_tokens, loaded_tokens)

    def test_vqvae_save_load(self, tmp_path: object) -> None:
        pytest.importorskip("torch")
        path = str(tmp_path)
        tok = DiscreteTokenizer(
            TokenizerConfig(vocab_size=8, method="vqvae", n_epochs=3, embedding_dim=8)
        )
        data = _make_data(100)
        tok.fit(data)
        original_tokens = tok.encode(data)
        tok.save(path)

        loaded = DiscreteTokenizer.load(path)
        loaded_tokens = loaded.encode(data)
        np.testing.assert_array_equal(original_tokens, loaded_tokens)

    def test_save_not_fitted_raises(self, tmp_path: object) -> None:
        tok = DiscreteTokenizer()
        with pytest.raises(RuntimeError, match="not fitted"):
            tok.save(str(tmp_path))


class TestVQVAECheckpointIntegrity:
    """CKPT-FU-2: weights-hash commit-marker checks for the vqvae save()/load()
    branch — the only DiscreteTokenizer method backed by torch weights."""

    def _make_fitted_tokenizer(self) -> DiscreteTokenizer:
        pytest.importorskip("torch")
        tok = DiscreteTokenizer(
            TokenizerConfig(vocab_size=8, method="vqvae", n_epochs=3, embedding_dim=8)
        )
        tok.fit(_make_data(100))
        return tok

    def test_save_load_records_matching_hash(self, tmp_path: object) -> None:
        import hashlib
        import json

        tok = self._make_fitted_tokenizer()
        path = str(tmp_path)
        tok.save(path)

        config = json.loads((tmp_path / "meta.json").read_text())
        assert "weights_sha256" in config

        actual = hashlib.sha256((tmp_path / "vqvae.pt").read_bytes()).hexdigest()
        assert config["weights_sha256"] == actual

        loaded = DiscreteTokenizer.load(path)
        assert loaded._fitted

    def test_torn_pair_raises_checkpoint_integrity_error(self, tmp_path: object) -> None:
        from sibyl.atomic_io import CheckpointIntegrityError

        tok = self._make_fitted_tokenizer()
        other = self._make_fitted_tokenizer()

        save_dir = tmp_path / "tok"
        save_dir.mkdir()
        tok.save(str(save_dir))
        other_dir = tmp_path / "tok_other"
        other_dir.mkdir()
        other.save(str(other_dir))

        (save_dir / "vqvae.pt").write_bytes((other_dir / "vqvae.pt").read_bytes())

        with pytest.raises(CheckpointIntegrityError):
            DiscreteTokenizer.load(str(save_dir))

    def test_legacy_artifact_without_hash_still_loads(self, tmp_path: object) -> None:
        import json

        tok = self._make_fitted_tokenizer()
        path = str(tmp_path)
        tok.save(path)

        config_path = tmp_path / "meta.json"
        config = json.loads(config_path.read_text())
        del config["weights_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = DiscreteTokenizer.load(path)
        assert loaded._fitted
