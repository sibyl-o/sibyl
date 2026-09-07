"""Tests for TS2Vec temporal contrastive learning."""

from __future__ import annotations

import numpy as np
import pytest

# All tests skip if torch not installed
torch = pytest.importorskip("torch")

from sibyl.learning.temporal_contrastive import (  # noqa: E402
    TS2VecConfig,
    TS2VecEncoder,
    _DilatedConvBlock,
    _hierarchical_contrastive_loss,
    _random_crop,
    _timestamp_mask,
    _TS2VecNetwork,
)


class TestTS2VecConfig:
    def test_defaults(self):
        cfg = TS2VecConfig()
        assert cfg.embed_dim == 64
        assert cfg.n_layers == 10
        assert cfg.n_epochs == 200
        assert cfg.mask_ratio == 0.5


class TestDilatedConvBlock:
    def test_forward_shape(self):
        block = _DilatedConvBlock(channels=32, dilation=2)
        x = torch.randn(4, 32, 20)  # (B, C, L)
        out = block(x)
        assert out.shape == (4, 32, 20), "Output shape should match input"

    def test_causal_padding(self):
        """Output length matches input length regardless of dilation."""
        for dilation in [1, 2, 4, 8]:
            block = _DilatedConvBlock(channels=16, dilation=dilation)
            x = torch.randn(2, 16, 30)
            out = block(x)
            assert out.shape[-1] == 30


class TestTS2VecNetwork:
    def test_forward_shape(self):
        cfg = TS2VecConfig(hidden_dim=32, embed_dim=16, n_layers=3)
        net = _TS2VecNetwork(input_dim=10, config=cfg)
        x = torch.randn(4, 20, 10)  # (B, L, F)
        out = net(x)
        assert out.shape == (4, 20, 16), "Should be (B, L, embed_dim)"

    def test_different_sequence_lengths(self):
        cfg = TS2VecConfig(hidden_dim=16, embed_dim=8, n_layers=2)
        net = _TS2VecNetwork(input_dim=5, config=cfg)
        for L in [10, 20, 50]:
            x = torch.randn(2, L, 5)
            out = net(x)
            assert out.shape == (2, L, 8)


class TestAugmentations:
    def test_random_crop_shapes(self):
        x = torch.randn(4, 30, 10)
        c1, c2 = _random_crop(x)
        assert c1.shape == c2.shape
        assert c1.shape[0] == 4
        assert c1.shape[2] == 10
        assert 2 <= c1.shape[1] <= 30

    def test_timestamp_mask_shape(self):
        x = torch.randn(4, 30, 10)
        masked = _timestamp_mask(x, mask_ratio=0.5)
        assert masked.shape == x.shape

    def test_timestamp_mask_zeros_some(self):
        x = torch.ones(4, 100, 10)
        masked = _timestamp_mask(x, mask_ratio=0.5)
        # Some values should be zeroed
        assert (masked == 0).any()
        # But not all
        assert (masked > 0).any()


class TestHierarchicalLoss:
    def test_loss_is_scalar(self):
        z1 = torch.randn(4, 16, 8)
        z2 = torch.randn(4, 16, 8)
        loss = _hierarchical_contrastive_loss(z1, z2)
        assert loss.ndim == 0, "Loss should be scalar"
        assert loss.item() > 0, "Loss should be positive"

    def test_identical_views_low_loss(self):
        """Same representations should give lower loss than random."""
        z = torch.randn(4, 8, 8)
        loss_same = _hierarchical_contrastive_loss(z, z).item()
        z_rand = torch.randn(4, 8, 8)
        loss_rand = _hierarchical_contrastive_loss(z, z_rand).item()
        # Same views should have lower loss
        assert loss_same < loss_rand


class TestTS2VecEncoder:
    def test_pretrain_and_encode(self):
        """Full training loop with tiny config."""
        cfg = TS2VecConfig(
            embed_dim=8,
            hidden_dim=8,
            n_layers=2,
            n_epochs=3,
            batch_size=4,
            lr=1e-3,
        )
        encoder = TS2VecEncoder(input_dim=5, config=cfg)

        X = np.random.randn(16, 20, 5).astype(np.float32)
        losses = encoder.pretrain(X, verbose=False)

        assert len(losses) == 3
        assert encoder.is_fitted

        embeddings = encoder.encode(X)
        assert embeddings.shape == (16, 8)

    def test_encode_before_pretrain_raises(self):
        encoder = TS2VecEncoder(input_dim=5)
        X = np.random.randn(4, 10, 5).astype(np.float32)
        with pytest.raises(RuntimeError, match="not fitted"):
            encoder.encode(X)

    def test_save_load_roundtrip(self, tmp_path):
        cfg = TS2VecConfig(
            embed_dim=8,
            hidden_dim=8,
            n_layers=2,
            n_epochs=2,
            batch_size=4,
        )
        encoder = TS2VecEncoder(input_dim=5, config=cfg)
        X = np.random.randn(8, 10, 5).astype(np.float32)
        encoder.pretrain(X, verbose=False)

        save_dir = str(tmp_path / "ts2vec")
        encoder.save(save_dir)

        loaded = TS2VecEncoder.load(save_dir)
        assert loaded.is_fitted
        assert loaded.embed_dim == 8

        # Embeddings should match
        emb_original = encoder.encode(X)
        emb_loaded = loaded.encode(X)
        np.testing.assert_allclose(emb_original, emb_loaded, atol=1e-5)

    def test_embed_dim_property(self):
        cfg = TS2VecConfig(embed_dim=32)
        encoder = TS2VecEncoder(input_dim=10, config=cfg)
        assert encoder.embed_dim == 32


class TestTS2VecCheckpointIntegrity:
    """CKPT-FU-2: weights-hash commit-marker checks for the atomic save()/load()."""

    def _make_fitted_encoder(self) -> TS2VecEncoder:
        cfg = TS2VecConfig(embed_dim=8, hidden_dim=8, n_layers=2, n_epochs=2, batch_size=4)
        encoder = TS2VecEncoder(input_dim=5, config=cfg)
        X = np.random.default_rng(3).standard_normal((8, 10, 5)).astype(np.float32)
        encoder.pretrain(X, verbose=False)
        return encoder

    def test_save_load_records_matching_hash(self, tmp_path) -> None:
        import hashlib
        import json

        encoder = self._make_fitted_encoder()
        save_dir = str(tmp_path / "ts2vec")
        encoder.save(save_dir)

        config = json.loads((tmp_path / "ts2vec" / "config.json").read_text())
        assert "weights_sha256" in config

        actual = hashlib.sha256((tmp_path / "ts2vec" / "encoder.pt").read_bytes()).hexdigest()
        assert config["weights_sha256"] == actual

        loaded = TS2VecEncoder.load(save_dir)
        assert loaded.is_fitted

    def test_torn_pair_raises_checkpoint_integrity_error(self, tmp_path) -> None:
        from sibyl.atomic_io import CheckpointIntegrityError

        encoder = self._make_fitted_encoder()
        other = self._make_fitted_encoder()

        save_dir = tmp_path / "ts2vec"
        encoder.save(str(save_dir))
        other_dir = tmp_path / "ts2vec_other"
        other.save(str(other_dir))

        (save_dir / "encoder.pt").write_bytes((other_dir / "encoder.pt").read_bytes())

        with pytest.raises(CheckpointIntegrityError):
            TS2VecEncoder.load(str(save_dir))

    def test_legacy_artifact_without_hash_still_loads(self, tmp_path) -> None:
        import json

        encoder = self._make_fitted_encoder()
        save_dir = tmp_path / "ts2vec"
        encoder.save(str(save_dir))

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["weights_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = TS2VecEncoder.load(str(save_dir))
        assert loaded.is_fitted
