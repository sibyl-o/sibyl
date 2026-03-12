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
                input_dim=10,
                lookback=20,
                hidden_dim=hidden,
                n_heads=heads,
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


class TestGRN:
    """Tests for the Gated Residual Network (Lim et al. 2021)."""

    def test_output_shape(self):
        from sibyl.domains.crypto.tft_model import _GRN

        grn = _GRN(10, 32, 16)
        x = torch.randn(4, 20, 10)
        out = grn(x)
        assert out.shape == (4, 20, 16)

    def test_with_context(self):
        from sibyl.domains.crypto.tft_model import _GRN

        grn = _GRN(10, 32, 16, context_dim=8)
        x = torch.randn(4, 20, 10)
        ctx = torch.randn(4, 20, 8)
        out = grn(x, ctx)
        assert out.shape == (4, 20, 16)

    def test_skip_connection_same_dim(self):
        """When input_dim == output_dim, skip is identity (no learned projection)."""
        from sibyl.domains.crypto.tft_model import _GRN

        grn = _GRN(16, 32, 16)
        assert grn.skip is None
        x = torch.randn(2, 5, 16)
        out = grn(x)
        assert out.shape == (2, 5, 16)


class TestVariableSelectionNetwork:
    """Tests for the Variable Selection Network."""

    def test_output_shape(self):
        from sibyl.domains.crypto.tft_model import _VariableSelectionNetwork

        vsn = _VariableSelectionNetwork(n_features=10, hidden_dim=16)
        x = torch.randn(4, 20, 10)
        selected, weights = vsn(x)
        assert selected.shape == (4, 20, 16)
        assert weights.shape == (4, 20, 10)

    def test_weights_sum_to_one(self):
        from sibyl.domains.crypto.tft_model import _VariableSelectionNetwork

        vsn = _VariableSelectionNetwork(n_features=5, hidden_dim=8)
        x = torch.randn(2, 10, 5)
        _, weights = vsn(x)
        sums = weights.sum(dim=-1)
        assert torch.allclose(sums, torch.ones_like(sums), atol=1e-5)

    def test_with_context(self):
        from sibyl.domains.crypto.tft_model import _VariableSelectionNetwork

        vsn = _VariableSelectionNetwork(n_features=5, hidden_dim=8, context_dim=4)
        x = torch.randn(2, 10, 5)
        ctx = torch.randn(2, 10, 4)
        selected, weights = vsn(x, ctx)
        assert selected.shape == (2, 10, 8)
        assert weights.shape == (2, 10, 5)


class TestTFTV2:
    """Tests for TFT V2 features: GRN variable selection, multi-horizon, quantiles."""

    def test_backward_compatible(self):
        """Default TFT (no V2 flags) works identically to V1."""
        from sibyl.domains.crypto.tft_model import _TFTNetwork

        net = _TFTNetwork(input_dim=10, hidden_dim=16, n_heads=2, n_layers=1)
        net.eval()
        x = torch.randn(4, 20, 10)
        out = net(x)
        assert isinstance(out, torch.Tensor)
        assert out.shape == (4, 1)

    def test_with_variable_selection_eval(self):
        """VSN model in eval mode returns (B, 1) tensor."""
        from sibyl.domains.crypto.tft_model import _TFTNetwork

        net = _TFTNetwork(
            input_dim=10,
            hidden_dim=16,
            n_heads=2,
            n_layers=1,
            use_variable_selection=True,
        )
        net.eval()
        x = torch.randn(4, 20, 10)
        out = net(x)
        assert isinstance(out, torch.Tensor)
        assert out.shape == (4, 1)

    def test_with_variable_selection_train(self):
        """VSN model in train mode returns dict with var_weights."""
        from sibyl.domains.crypto.tft_model import _TFTNetwork

        net = _TFTNetwork(
            input_dim=10,
            hidden_dim=16,
            n_heads=2,
            n_layers=1,
            use_variable_selection=True,
        )
        net.train()
        x = torch.randn(4, 20, 10)
        out = net(x)
        assert isinstance(out, dict)
        assert "probability" in out
        assert out["probability"].shape == (4, 1)
        assert "var_weights" in out
        assert out["var_weights"].shape == (4, 20, 10)

    def test_with_multi_horizon_train(self):
        """Multi-horizon model in train mode returns horizon heads."""
        from sibyl.domains.crypto.tft_model import _TFTNetwork

        net = _TFTNetwork(
            input_dim=10,
            hidden_dim=16,
            n_heads=2,
            n_layers=1,
            multi_horizon=True,
        )
        net.train()
        x = torch.randn(4, 20, 10)
        out = net(x)
        assert isinstance(out, dict)
        assert "probability" in out
        for key in ("horizon_1d", "horizon_3d", "horizon_7d"):
            assert key in out
            assert out[key].shape == (4, 1)
            # Horizon outputs should be in [0, 1] (sigmoid)
            assert (out[key] >= 0).all() and (out[key] <= 1).all()

    def test_with_quantiles(self):
        """Quantile model in eval mode returns (B, 1) tensor."""
        from sibyl.domains.crypto.tft_model import _TFTNetwork

        net = _TFTNetwork(
            input_dim=10,
            hidden_dim=16,
            n_heads=2,
            n_layers=1,
            use_quantiles=True,
        )
        net.eval()
        x = torch.randn(4, 20, 10)
        out = net(x)
        # Eval mode: returns plain tensor
        assert isinstance(out, torch.Tensor)
        assert out.shape == (4, 1)

    def test_with_quantiles_train(self):
        """Quantile model in train mode returns dict with quantiles."""
        from sibyl.domains.crypto.tft_model import _TFTNetwork

        net = _TFTNetwork(
            input_dim=10,
            hidden_dim=16,
            n_heads=2,
            n_layers=1,
            use_quantiles=True,
        )
        net.train()
        x = torch.randn(4, 20, 10)
        out = net(x)
        assert isinstance(out, dict)
        assert "quantiles" in out
        assert out["quantiles"].shape == (4, 3)

    def test_quantile_loss(self):
        from sibyl.domains.crypto.tft_trainer import _quantile_loss

        pred = torch.randn(4, 3)
        target = torch.randn(4)
        loss = _quantile_loss(pred, target)
        assert loss.ndim == 0
        assert loss.item() >= 0

    def test_variable_importance_property(self):
        """TFTCryptoModel.variable_importance returns weights after predict."""
        from sibyl.domains.crypto.tft_model import TFTCryptoModel

        model = TFTCryptoModel(
            input_dim=5,
            lookback=10,
            hidden_dim=16,
            n_heads=2,
            use_variable_selection=True,
        )
        model._fitted = True
        assert model.variable_importance is None  # Before prediction

        X = np.random.randn(3, 10, 5).astype(np.float32)
        model.predict_proba(X)
        vi = model.variable_importance
        assert vi is not None
        assert len(vi) == 5
        assert all(isinstance(v, float) for v in vi.values())
        # Weights should sum approximately to 1
        total = sum(vi.values())
        assert abs(total - 1.0) < 0.01

    def test_save_load_v2_roundtrip(self, tmp_path):
        """Save/load preserves V2 flags."""
        from sibyl.domains.crypto.tft_model import TFTCryptoModel

        model = TFTCryptoModel(
            input_dim=10,
            lookback=20,
            hidden_dim=16,
            n_heads=2,
            use_variable_selection=True,
            multi_horizon=True,
            use_quantiles=True,
        )
        model._fitted = True

        save_path = str(tmp_path / "tft_v2")
        model.save(save_path)

        loaded = TFTCryptoModel.load(save_path)
        assert loaded.use_variable_selection is True
        assert loaded.multi_horizon is True
        assert loaded.use_quantiles is True
        assert loaded.is_fitted

        X = np.random.randn(2, 20, 10).astype(np.float32)
        probs = loaded.predict_proba(X)
        assert probs.shape == (2,)

    def test_all_v2_combined(self):
        """All V2 features enabled together work correctly."""
        from sibyl.domains.crypto.tft_model import _TFTNetwork

        net = _TFTNetwork(
            input_dim=8,
            hidden_dim=16,
            n_heads=2,
            n_layers=1,
            use_variable_selection=True,
            multi_horizon=True,
            use_quantiles=True,
        )
        net.train()
        x = torch.randn(4, 15, 8)
        out = net(x)
        assert isinstance(out, dict)
        assert "probability" in out
        assert "var_weights" in out
        assert "horizon_1d" in out
        assert "quantiles" in out
