"""Tests for FinCast financial foundation model expert."""

from __future__ import annotations

import json

import numpy as np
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
class TestFinCastConfig:
    def test_config_defaults(self) -> None:
        from sibyl.domains.crypto.fincast_expert import FinCastConfig

        cfg = FinCastConfig()
        assert cfg.lookback == 30
        assert cfg.d_model == 64
        assert cfg.n_layers == 4
        assert cfg.n_heads == 4
        assert cfg.d_ff == 128
        assert cfg.dropout == 0.1
        assert cfg.n_epochs == 30
        assert cfg.batch_size == 32
        assert cfg.lr == 1e-4
        assert cfg.model_source == "local"
        assert cfg.hf_model_name == ""
        assert cfg.checkpoint_path == ""
        assert cfg.use_lora is False
        assert cfg.lora_rank == 8


# ---------------------------------------------------------------------------
# Local decoder transformer
# ---------------------------------------------------------------------------


@skipif_no_torch
class TestLocalDecoderTransformer:
    def test_forward_shape(self) -> None:
        """(B, L, F) -> (B, 1) probability output."""
        from sibyl.domains.crypto.fincast_expert import (
            FinCastConfig,
            _LocalDecoderTransformer,
        )

        cfg = FinCastConfig(lookback=10, d_model=16, n_heads=2, n_layers=1, d_ff=32)
        net = _LocalDecoderTransformer(input_dim=8, config=cfg)
        x = torch.randn(4, 10, 8)
        out = net(x)
        assert out.shape == (4, 1)

    def test_output_range(self) -> None:
        """All outputs must be in [0, 1]."""
        from sibyl.domains.crypto.fincast_expert import (
            FinCastConfig,
            _LocalDecoderTransformer,
        )

        cfg = FinCastConfig(lookback=10, d_model=16, n_heads=2, n_layers=1, d_ff=32)
        net = _LocalDecoderTransformer(input_dim=5, config=cfg)
        x = torch.randn(16, 10, 5)
        out = net(x)
        assert (out >= 0).all() and (out <= 1).all()


# ---------------------------------------------------------------------------
# Expert (public interface)
# ---------------------------------------------------------------------------


@skipif_no_torch
class TestFinCastExpert:
    def test_fit_and_predict(self) -> None:
        """Full training with tiny local model."""
        from sibyl.domains.crypto.fincast_expert import (
            FinCastConfig,
            FinCastExpert,
        )

        cfg = FinCastConfig(
            lookback=10,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
            n_epochs=2,
            batch_size=8,
            lr=1e-3,
        )
        expert = FinCastExpert(input_dim=5, config=cfg)
        assert not expert.is_fitted

        rng = np.random.default_rng(42)
        X = rng.standard_normal((20, 10, 5)).astype(np.float32)
        y = rng.integers(0, 2, size=20).astype(np.float32)

        losses = expert.fit(X, y)
        assert len(losses) == 2
        assert expert.is_fitted

        prob = expert.predict_proba(X[0])
        assert isinstance(prob, float)
        assert 0 <= prob <= 1

        probs = expert.predict_proba(X[:4])
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (4,)

    def test_predict_before_fit_raises(self) -> None:
        from sibyl.domains.crypto.fincast_expert import FinCastConfig, FinCastExpert

        cfg = FinCastConfig(
            lookback=10,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
        )
        expert = FinCastExpert(input_dim=5, config=cfg)
        X = np.random.randn(10, 5).astype(np.float32)
        with pytest.raises(RuntimeError, match="not been trained"):
            expert.predict_proba(X)

    def test_save_load_roundtrip(self, tmp_path) -> None:
        from sibyl.domains.crypto.fincast_expert import (
            FinCastConfig,
            FinCastExpert,
        )

        cfg = FinCastConfig(
            lookback=8,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
            n_epochs=2,
            batch_size=8,
        )
        expert = FinCastExpert(input_dim=4, config=cfg)
        expert._fitted = True

        X = np.random.default_rng(7).standard_normal((3, 8, 4)).astype(np.float32)
        orig = expert.predict_proba(X)

        save_path = str(tmp_path / "fincast")
        expert.save(save_path)
        loaded = FinCastExpert.load(save_path)

        assert loaded.is_fitted
        assert loaded.lookback == 8
        loaded_probs = loaded.predict_proba(X)
        np.testing.assert_allclose(orig, loaded_probs, atol=1e-6)

    def test_predict_single_returns_float(self) -> None:
        from sibyl.domains.crypto.fincast_expert import (
            FinCastConfig,
            FinCastExpert,
        )

        cfg = FinCastConfig(
            lookback=8,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
            n_epochs=2,
            batch_size=8,
        )
        expert = FinCastExpert(input_dim=4, config=cfg)
        rng = np.random.default_rng(0)
        X = rng.standard_normal((16, 8, 4)).astype(np.float32)
        y = rng.integers(0, 2, size=16).astype(np.float32)
        expert.fit(X, y)

        prob = expert.predict_single(X[0])
        assert isinstance(prob, float)
        assert 0 <= prob <= 1

    def test_lookback_property(self) -> None:
        from sibyl.domains.crypto.fincast_expert import (
            FinCastConfig,
            FinCastExpert,
        )

        cfg = FinCastConfig(
            lookback=42,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
        )
        expert = FinCastExpert(input_dim=5, config=cfg)
        assert expert.lookback == 42

    def test_local_model_source(self) -> None:
        """Config source='local' uses the local decoder transformer."""
        from sibyl.domains.crypto.fincast_expert import (
            FinCastConfig,
            FinCastExpert,
            _LocalDecoderTransformer,
        )

        cfg = FinCastConfig(
            model_source="local",
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
        )
        expert = FinCastExpert(input_dim=5, config=cfg)
        assert isinstance(expert._net, _LocalDecoderTransformer)

    def test_nan_input_handled(self) -> None:
        from sibyl.domains.crypto.fincast_expert import (
            FinCastConfig,
            FinCastExpert,
        )

        cfg = FinCastConfig(
            lookback=8,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
        )
        expert = FinCastExpert(input_dim=4, config=cfg)
        expert._fitted = True

        X = np.random.randn(8, 4).astype(np.float32)
        X[0, 0] = np.nan
        prob = expert.predict_proba(X)
        assert not np.isnan(prob)
