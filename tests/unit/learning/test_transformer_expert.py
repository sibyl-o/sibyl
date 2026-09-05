"""Tests for Transformer-XL expert with segment-level recurrence."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

try:
    import torch

    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

skipif_no_torch = pytest.mark.skipif(not HAS_TORCH, reason="torch required")


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@skipif_no_torch
class TestTransformerXLConfig:
    def test_config_defaults(self) -> None:
        from sibyl.learning.transformer_expert import TransformerXLConfig

        cfg = TransformerXLConfig()
        assert cfg.lookback == 30
        assert cfg.d_model == 64
        assert cfg.n_heads == 4
        assert cfg.n_layers == 2
        assert cfg.d_ff == 128
        assert cfg.memory_length == 30
        assert cfg.dropout == 0.1
        assert cfg.n_epochs == 50
        assert cfg.batch_size == 32
        assert cfg.lr == 1e-3


# ---------------------------------------------------------------------------
# Relative positional encoding
# ---------------------------------------------------------------------------


@skipif_no_torch
class TestRelativePositionalEncoding:
    def test_encoding_shape(self) -> None:
        from sibyl.learning.transformer_expert import _RelativePositionalEncoding

        enc = _RelativePositionalEncoding(d_model=32, max_len=100)
        out = enc(seq_len=20)
        assert out.shape == (20, 32)

    def test_encoding_deterministic(self) -> None:
        from sibyl.learning.transformer_expert import _RelativePositionalEncoding

        enc = _RelativePositionalEncoding(d_model=16, max_len=50)
        a = enc(10)
        b = enc(10)
        torch.testing.assert_close(a, b)


# ---------------------------------------------------------------------------
# Transformer-XL layer
# ---------------------------------------------------------------------------


@skipif_no_torch
class TestTransformerXLLayer:
    def test_output_shape_no_memory(self) -> None:
        """(B, L, D) input without memory returns (B, L, D) output."""
        from sibyl.learning.transformer_expert import (
            TransformerXLConfig,
            _RelativePositionalEncoding,
            _TransformerXLLayer,
        )

        cfg = TransformerXLConfig(d_model=16, n_heads=2, d_ff=32)
        layer = _TransformerXLLayer(cfg)
        pos_enc = _RelativePositionalEncoding(16, max_len=128)

        x = torch.randn(4, 10, 16)
        out, mem = layer(x, memory=None, pos_enc=pos_enc)
        assert out.shape == (4, 10, 16)
        assert mem.shape == (4, 10, 16)

    def test_output_shape_with_memory(self) -> None:
        """Memory extends attention context but output shape matches input."""
        from sibyl.learning.transformer_expert import (
            TransformerXLConfig,
            _RelativePositionalEncoding,
            _TransformerXLLayer,
        )

        cfg = TransformerXLConfig(d_model=16, n_heads=2, d_ff=32, memory_length=8)
        layer = _TransformerXLLayer(cfg)
        pos_enc = _RelativePositionalEncoding(16, max_len=128)

        x = torch.randn(4, 10, 16)
        mem_in = torch.randn(4, 8, 16)
        out, mem = layer(x, memory=mem_in, pos_enc=pos_enc)
        assert out.shape == (4, 10, 16)
        assert mem.shape == (4, 10, 16)

    def test_memory_changes_output(self) -> None:
        """Providing memory should change the output."""
        from sibyl.learning.transformer_expert import (
            TransformerXLConfig,
            _RelativePositionalEncoding,
            _TransformerXLLayer,
        )

        cfg = TransformerXLConfig(d_model=16, n_heads=2, d_ff=32)
        layer = _TransformerXLLayer(cfg)
        layer.eval()
        pos_enc = _RelativePositionalEncoding(16, max_len=128)

        torch.manual_seed(42)
        x = torch.randn(2, 6, 16)

        out_no_mem, _ = layer(x, memory=None, pos_enc=pos_enc)
        mem = torch.randn(2, 6, 16)
        out_with_mem, _ = layer(x, memory=mem, pos_enc=pos_enc)

        # Outputs should differ when memory is provided
        assert not torch.allclose(out_no_mem, out_with_mem, atol=1e-5)


# ---------------------------------------------------------------------------
# Full network
# ---------------------------------------------------------------------------


@skipif_no_torch
class TestTransformerXLNetwork:
    def test_forward_shape(self) -> None:
        """(B, L, F) -> (B, 1) probability + memory list."""
        from sibyl.learning.transformer_expert import (
            TransformerXLConfig,
            _TransformerXLNetwork,
        )

        cfg = TransformerXLConfig(
            lookback=10,
            d_model=16,
            n_heads=2,
            n_layers=2,
            d_ff=32,
        )
        net = _TransformerXLNetwork(input_dim=8, config=cfg)
        x = torch.randn(4, 10, 8)
        out, mems = net(x)
        assert out.shape == (4, 1)
        assert len(mems) == 2  # n_layers

    def test_output_range(self) -> None:
        from sibyl.learning.transformer_expert import (
            TransformerXLConfig,
            _TransformerXLNetwork,
        )

        cfg = TransformerXLConfig(
            lookback=10,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
        )
        net = _TransformerXLNetwork(input_dim=5, config=cfg)
        x = torch.randn(8, 10, 5)
        out, _ = net(x)
        assert (out >= 0).all() and (out <= 1).all()

    def test_forward_with_memory(self) -> None:
        """Network should accept memory from a previous forward pass."""
        from sibyl.learning.transformer_expert import (
            TransformerXLConfig,
            _TransformerXLNetwork,
        )

        cfg = TransformerXLConfig(
            lookback=10,
            d_model=16,
            n_heads=2,
            n_layers=2,
            d_ff=32,
        )
        net = _TransformerXLNetwork(input_dim=5, config=cfg)
        net.eval()

        x1 = torch.randn(2, 10, 5)
        out1, mems1 = net(x1)
        assert out1.shape == (2, 1)

        x2 = torch.randn(2, 10, 5)
        out2, mems2 = net(x2, memory=mems1)
        assert out2.shape == (2, 1)
        assert len(mems2) == 2


# ---------------------------------------------------------------------------
# Expert (public interface)
# ---------------------------------------------------------------------------


@skipif_no_torch
class TestTransformerXLExpert:
    def test_fit_and_predict(self) -> None:
        """Full training with tiny config."""
        from sibyl.learning.transformer_expert import (
            TransformerXLConfig,
            TransformerXLExpert,
        )

        cfg = TransformerXLConfig(
            lookback=10,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
            n_epochs=3,
            batch_size=8,
            lr=1e-3,
        )
        expert = TransformerXLExpert(input_dim=5, config=cfg)
        assert not expert.is_fitted

        rng = np.random.default_rng(42)
        X = rng.standard_normal((20, 10, 5)).astype(np.float32)
        y = rng.integers(0, 2, size=20).astype(np.float32)

        losses = expert.fit(X, y)
        assert len(losses) == 3
        assert expert.is_fitted

        prob = expert.predict_proba(X[0])
        assert isinstance(prob, float)
        assert 0 <= prob <= 1

        probs = expert.predict_proba(X[:4])
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (4,)

    def test_predict_before_fit_raises(self) -> None:
        from sibyl.learning.transformer_expert import TransformerXLExpert

        expert = TransformerXLExpert(input_dim=5)
        X = np.random.randn(30, 5).astype(np.float32)
        with pytest.raises(RuntimeError, match="not been trained"):
            expert.predict_proba(X)

    def test_predict_single_returns_float(self) -> None:
        from sibyl.learning.transformer_expert import (
            TransformerXLConfig,
            TransformerXLExpert,
        )

        cfg = TransformerXLConfig(
            lookback=8,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
            n_epochs=2,
            batch_size=8,
        )
        expert = TransformerXLExpert(input_dim=4, config=cfg)
        X = np.random.default_rng(0).standard_normal((16, 8, 4)).astype(np.float32)
        y = np.random.default_rng(0).integers(0, 2, size=16).astype(np.float32)
        expert.fit(X, y)

        prob = expert.predict_single(X[0])
        assert isinstance(prob, float)
        assert 0 <= prob <= 1

    def test_lookback_property(self) -> None:
        from sibyl.learning.transformer_expert import (
            TransformerXLConfig,
            TransformerXLExpert,
        )

        cfg = TransformerXLConfig(lookback=42)
        expert = TransformerXLExpert(input_dim=5, config=cfg)
        assert expert.lookback == 42

    def test_save_load_roundtrip(self, tmp_path) -> None:
        from sibyl.learning.transformer_expert import (
            TransformerXLConfig,
            TransformerXLExpert,
        )

        cfg = TransformerXLConfig(
            lookback=8,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
            n_epochs=2,
            batch_size=8,
        )
        expert = TransformerXLExpert(input_dim=4, config=cfg)
        expert._fitted = True

        X = np.random.default_rng(7).standard_normal((3, 8, 4)).astype(np.float32)
        orig = expert.predict_proba(X)

        save_path = str(tmp_path / "txl")
        expert.save(save_path)
        loaded = TransformerXLExpert.load(save_path)

        assert loaded.is_fitted
        assert loaded.lookback == 8
        loaded_probs = loaded.predict_proba(X)
        np.testing.assert_allclose(orig, loaded_probs, atol=1e-6)

    def test_nan_input_handled(self) -> None:
        from sibyl.learning.transformer_expert import (
            TransformerXLConfig,
            TransformerXLExpert,
        )

        cfg = TransformerXLConfig(
            lookback=8,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
        )
        expert = TransformerXLExpert(input_dim=4, config=cfg)
        expert._fitted = True

        X = np.random.randn(8, 4).astype(np.float32)
        X[0, 0] = np.nan
        prob = expert.predict_proba(X)
        assert not np.isnan(prob)


# ---------------------------------------------------------------------------
# Trainer
# ---------------------------------------------------------------------------


@skipif_no_torch
class TestTransformerXLTrainer:
    def test_build_sequences(self) -> None:
        from sibyl.learning.transformer_trainer import TransformerXLTrainer

        rng = np.random.default_rng(42)
        df = pd.DataFrame(
            {
                "as_of": pd.date_range("2024-01-01", periods=50, freq="h"),
                "f1": rng.standard_normal(50),
                "f2": rng.standard_normal(50),
                "label": rng.integers(0, 2, size=50),
            }
        )

        X, y = TransformerXLTrainer._build_sequences(
            df,
            ["f1", "f2"],
            "label",
            lookback=10,
        )
        assert X.shape == (40, 10, 2)
        assert y.shape == (40,)

    def test_train_produces_fitted_expert(self) -> None:
        from sibyl.learning.transformer_trainer import TransformerXLTrainer

        rng = np.random.default_rng(42)
        df = pd.DataFrame(
            {
                "as_of": pd.date_range("2024-01-01", periods=60, freq="h"),
                "f1": rng.standard_normal(60),
                "f2": rng.standard_normal(60),
                "label": rng.integers(0, 2, size=60).astype(float),
            }
        )

        trainer = TransformerXLTrainer()
        expert = trainer.train(
            df=df,
            feature_cols=["f1", "f2"],
            label_col="label",
            lookback=5,
            n_epochs=3,
            batch_size=8,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
            verbose=False,
        )
        assert expert.is_fitted
        prob = expert.predict_single(rng.standard_normal((5, 2)).astype(np.float32))
        assert 0 <= prob <= 1


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestTransformerXLCheckpointIntegrity:
    """CKPT-FU-2: weights-hash commit-marker checks for the atomic save()/load()."""

    def _make_expert(self):
        from sibyl.learning.transformer_expert import TransformerXLConfig, TransformerXLExpert

        cfg = TransformerXLConfig(
            lookback=8, d_model=16, n_heads=2, n_layers=1, d_ff=32, n_epochs=2, batch_size=8
        )
        expert = TransformerXLExpert(input_dim=4, config=cfg)
        expert._fitted = True
        return expert

    def test_save_load_records_matching_hash(self, tmp_path) -> None:
        import hashlib
        import json

        expert = self._make_expert()
        save_dir = tmp_path / "txl"
        expert.save(str(save_dir))

        config = json.loads((save_dir / "config.json").read_text())
        assert "weights_sha256" in config

        actual = hashlib.sha256((save_dir / "transformer_xl.pt").read_bytes()).hexdigest()
        assert config["weights_sha256"] == actual

        from sibyl.learning.transformer_expert import TransformerXLExpert

        loaded = TransformerXLExpert.load(str(save_dir))
        assert loaded.is_fitted

    def test_torn_pair_raises_checkpoint_integrity_error(self, tmp_path) -> None:
        from sibyl.atomic_io import CheckpointIntegrityError
        from sibyl.learning.transformer_expert import TransformerXLExpert

        expert = self._make_expert()
        other = self._make_expert()  # independently re-initialized weights

        save_dir = tmp_path / "txl"
        expert.save(str(save_dir))
        other_dir = tmp_path / "txl_other"
        other.save(str(other_dir))

        (save_dir / "transformer_xl.pt").write_bytes((other_dir / "transformer_xl.pt").read_bytes())

        with pytest.raises(CheckpointIntegrityError):
            TransformerXLExpert.load(str(save_dir))

    def test_legacy_artifact_without_hash_still_loads(self, tmp_path) -> None:
        import json

        from sibyl.learning.transformer_expert import TransformerXLExpert

        expert = self._make_expert()
        save_dir = tmp_path / "txl"
        expert.save(str(save_dir))

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["weights_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = TransformerXLExpert.load(str(save_dir))
        assert loaded.is_fitted
