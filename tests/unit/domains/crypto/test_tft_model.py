"""Tests for TFTCryptoModel (Temporal Fusion Transformer)."""

from __future__ import annotations

import json

import numpy as np
import pytest

try:
    import torch
    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

pytestmark = pytest.mark.skipif(not HAS_TORCH, reason="torch not installed")


class TestTFTCryptoModel:
    """Tests for TFT model forward pass, save/load, prediction."""

    def test_init(self):
        from sibyl.domains.crypto.tft_model import TFTCryptoModel
        model = TFTCryptoModel(input_dim=10, lookback=30)
        assert model.input_dim == 10
        assert model.lookback == 30
        assert not model.is_fitted

    def test_forward_pass_shape(self):
        """Forward pass should produce (batch,) probabilities."""
        from sibyl.domains.crypto.tft_model import TFTCryptoModel
        model = TFTCryptoModel(input_dim=10, lookback=20)
        model._fitted = True

        X = np.random.randn(5, 20, 10).astype(np.float32)
        probs = model.predict_proba(X)
        assert probs.shape == (5,)
        assert np.all((probs >= 0) & (probs <= 1))

    def test_single_sample_prediction(self):
        """Single sample (2D array) should return a scalar."""
        from sibyl.domains.crypto.tft_model import TFTCryptoModel
        model = TFTCryptoModel(input_dim=10, lookback=20)
        model._fitted = True

        X = np.random.randn(20, 10).astype(np.float32)
        prob = model.predict_proba(X)
        assert isinstance(prob, float)
        assert 0 <= prob <= 1

    def test_predict_single_method(self):
        """predict_single() should return a float."""
        from sibyl.domains.crypto.tft_model import TFTCryptoModel
        model = TFTCryptoModel(input_dim=10, lookback=20)
        model._fitted = True

        X = np.random.randn(20, 10).astype(np.float32)
        prob = model.predict_single(X)
        assert isinstance(prob, float)
        assert 0 <= prob <= 1

    def test_predict_without_fit_raises(self):
        """predict_proba() before training should raise RuntimeError."""
        from sibyl.domains.crypto.tft_model import TFTCryptoModel
        model = TFTCryptoModel(input_dim=10)
        X = np.random.randn(5, 30, 10).astype(np.float32)
        with pytest.raises(RuntimeError, match="not been trained"):
            model.predict_proba(X)

    def test_nan_handling(self):
        """NaN input features should be handled (replaced with 0)."""
        from sibyl.domains.crypto.tft_model import TFTCryptoModel
        model = TFTCryptoModel(input_dim=10, lookback=20)
        model._fitted = True

        X = np.random.randn(3, 20, 10).astype(np.float32)
        X[0, 5, 3] = np.nan
        X[1, 10, 7] = np.nan
        probs = model.predict_proba(X)
        assert np.all(np.isfinite(probs))

    def test_save_load_roundtrip(self, tmp_path):
        """Save and load should preserve model capability."""
        from sibyl.domains.crypto.tft_model import TFTCryptoModel
        model = TFTCryptoModel(input_dim=10, lookback=20, hidden_dim=32)
        model._fitted = True

        save_path = str(tmp_path / "tft")
        model.save(save_path)

        loaded = TFTCryptoModel.load(save_path)
        assert loaded.input_dim == 10
        assert loaded.lookback == 20
        assert loaded.is_fitted

        X = np.random.randn(3, 20, 10).astype(np.float32)
        probs = loaded.predict_proba(X)
        assert probs.shape == (3,)

    def test_save_creates_config(self, tmp_path):
        """save() should create config.json and model file."""
        from sibyl.domains.crypto.tft_model import TFTCryptoModel
        model = TFTCryptoModel(input_dim=10, lookback=20)

        save_path = tmp_path / "tft"
        model.save(str(save_path))

        assert (save_path / "config.json").exists()
        assert (save_path / "tft_model.pt").exists()

        config = json.loads((save_path / "config.json").read_text())
        assert config["input_dim"] == 10
        assert config["lookback"] == 20

    def test_different_architectures(self):
        """Model should work with different hidden dims and heads."""
        from sibyl.domains.crypto.tft_model import TFTCryptoModel
        for hidden, heads in [(32, 2), (64, 4), (128, 8)]:
            model = TFTCryptoModel(
                input_dim=10, lookback=20,
                hidden_dim=hidden, n_heads=heads,
            )
            model._fitted = True
            X = np.random.randn(2, 20, 10).astype(np.float32)
            probs = model.predict_proba(X)
            assert probs.shape == (2,)


class TestTFTNetwork:
    """Tests for the internal _TFTNetwork module."""

    def test_network_output_shape(self):
        from sibyl.domains.crypto.tft_model import _TFTNetwork
        net = _TFTNetwork(input_dim=10, hidden_dim=32, n_heads=2)
        x = torch.randn(4, 20, 10)
        out = net(x)
        assert out.shape == (4, 1)

    def test_network_output_range(self):
        """Output should be in [0, 1] due to sigmoid."""
        from sibyl.domains.crypto.tft_model import _TFTNetwork
        net = _TFTNetwork(input_dim=10)
        x = torch.randn(8, 30, 10)
        out = net(x)
        assert (out >= 0).all() and (out <= 1).all()
