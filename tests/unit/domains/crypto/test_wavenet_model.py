"""Tests for WaveNet dilated causal convolution crypto expert."""

import json

import numpy as np
import pytest

try:
    import torch

    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

skipif_no_torch = pytest.mark.skipif(not HAS_TORCH, reason="torch required")


@skipif_no_torch
class TestWaveNetConfigDefaults:
    """Test default configuration values."""

    def test_config_defaults(self):
        from sibyl.domains.crypto.wavenet_model import WaveNetConfig

        cfg = WaveNetConfig()
        assert cfg.lookback == 30
        assert cfg.residual_channels == 32
        assert cfg.skip_channels == 32
        assert cfg.n_blocks == 2
        assert cfg.n_layers == 4
        assert cfg.kernel_size == 2
        assert cfg.dropout == 0.1


@skipif_no_torch
class TestCausalConv1d:
    """Test causal convolution padding."""

    def test_causal_padding_preserves_length(self):
        """_CausalConv1d output length must equal input length."""
        from sibyl.domains.crypto.wavenet_model import _CausalConv1d

        for dilation in [1, 2, 4, 8]:
            conv = _CausalConv1d(
                in_channels=16,
                out_channels=16,
                kernel_size=2,
                dilation=dilation,
            )
            x = torch.randn(2, 16, 30)
            out = conv(x)
            assert out.shape == x.shape, f"dilation={dilation}: expected {x.shape}, got {out.shape}"

    def test_causal_no_future_leakage(self):
        """Changing future input should not affect past output."""
        from sibyl.domains.crypto.wavenet_model import _CausalConv1d

        conv = _CausalConv1d(in_channels=4, out_channels=4, kernel_size=2, dilation=2)
        conv.eval()

        x = torch.randn(1, 4, 10)
        out_orig = conv(x).clone()

        # Modify last 3 time steps
        x_mod = x.clone()
        x_mod[:, :, 7:] = torch.randn(1, 4, 3)
        out_mod = conv(x_mod)

        # First 5 time steps should be unaffected (receptive field = (2-1)*2 = 2)
        torch.testing.assert_close(
            out_orig[:, :, :5],
            out_mod[:, :, :5],
            atol=1e-6,
            rtol=1e-6,
        )


@skipif_no_torch
class TestWaveNetNetwork:
    """Test the full network forward pass."""

    def test_forward_shape_batch(self):
        from sibyl.domains.crypto.wavenet_model import WaveNetConfig, _WaveNetNetwork

        cfg = WaveNetConfig(
            lookback=30,
            residual_channels=16,
            skip_channels=16,
            n_blocks=1,
            n_layers=2,
            kernel_size=2,
        )
        net = _WaveNetNetwork(input_dim=10, config=cfg)
        x = torch.randn(16, 30, 10)
        out = net(x)
        assert out.shape == (16, 1)

    def test_forward_shape_single(self):
        from sibyl.domains.crypto.wavenet_model import WaveNetConfig, _WaveNetNetwork

        cfg = WaveNetConfig(
            lookback=30,
            residual_channels=16,
            skip_channels=16,
            n_blocks=1,
            n_layers=2,
            kernel_size=2,
        )
        net = _WaveNetNetwork(input_dim=10, config=cfg)
        x = torch.randn(1, 30, 10)
        out = net(x)
        assert out.shape == (1, 1)

    def test_output_range(self):
        from sibyl.domains.crypto.wavenet_model import WaveNetConfig, _WaveNetNetwork

        cfg = WaveNetConfig(
            lookback=20,
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
            kernel_size=2,
        )
        net = _WaveNetNetwork(input_dim=5, config=cfg)
        x = torch.randn(8, 20, 5)
        out = net(x)
        assert (out >= 0).all() and (out <= 1).all()


@skipif_no_torch
class TestWaveNetCryptoModel:
    """Test the public wrapper."""

    def test_forward_shape_single(self):
        """Single sequence (30, 97) should return scalar float."""
        from sibyl.domains.crypto.wavenet_model import WaveNetConfig, WaveNetCryptoModel

        cfg = WaveNetConfig(
            lookback=30,
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
        )
        model = WaveNetCryptoModel(input_dim=10, config=cfg)
        model._fitted = True
        X = np.random.randn(30, 10).astype(np.float32)
        prob = model.predict_proba(X)
        assert isinstance(prob, float)
        assert 0 <= prob <= 1

    def test_forward_shape_batch(self):
        """Batch (16, 30, 97) should return shape (16,)."""
        from sibyl.domains.crypto.wavenet_model import WaveNetConfig, WaveNetCryptoModel

        cfg = WaveNetConfig(
            lookback=30,
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
        )
        model = WaveNetCryptoModel(input_dim=10, config=cfg)
        model._fitted = True
        X = np.random.randn(16, 30, 10).astype(np.float32)
        probs = model.predict_proba(X)
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (16,)

    def test_output_range(self):
        """All outputs must be in [0, 1]."""
        from sibyl.domains.crypto.wavenet_model import WaveNetConfig, WaveNetCryptoModel

        cfg = WaveNetConfig(
            lookback=20,
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
        )
        model = WaveNetCryptoModel(input_dim=5, config=cfg)
        model._fitted = True
        X = np.random.randn(32, 20, 5).astype(np.float32)
        probs = model.predict_proba(X)
        assert (probs >= 0).all() and (probs <= 1).all()

    def test_not_fitted_raises(self):
        from sibyl.domains.crypto.wavenet_model import WaveNetCryptoModel

        model = WaveNetCryptoModel(input_dim=10)
        X = np.random.randn(30, 10).astype(np.float32)
        with pytest.raises(RuntimeError, match="not been trained"):
            model.predict_proba(X)

    def test_nan_input_handled(self):
        from sibyl.domains.crypto.wavenet_model import WaveNetConfig, WaveNetCryptoModel

        cfg = WaveNetConfig(
            lookback=10,
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
        )
        model = WaveNetCryptoModel(input_dim=5, config=cfg)
        model._fitted = True
        X = np.random.randn(10, 5).astype(np.float32)
        X[0, 0] = np.nan
        prob = model.predict_proba(X)
        assert not np.isnan(prob)

    def test_predict_single_returns_float(self):
        from sibyl.domains.crypto.wavenet_model import WaveNetConfig, WaveNetCryptoModel

        cfg = WaveNetConfig(
            lookback=10,
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
        )
        model = WaveNetCryptoModel(input_dim=5, config=cfg)
        model._fitted = True
        X = np.random.randn(10, 5).astype(np.float32)
        prob = model.predict_single(X)
        assert isinstance(prob, float)

    def test_is_fitted_property(self):
        from sibyl.domains.crypto.wavenet_model import WaveNetCryptoModel

        model = WaveNetCryptoModel(input_dim=5)
        assert not model.is_fitted
        model._fitted = True
        assert model.is_fitted

    def test_deterministic_eval(self):
        """Same input should give same output in eval mode."""
        from sibyl.domains.crypto.wavenet_model import WaveNetConfig, WaveNetCryptoModel

        cfg = WaveNetConfig(
            lookback=10,
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
        )
        model = WaveNetCryptoModel(input_dim=5, config=cfg)
        model._fitted = True
        X = np.random.randn(10, 5).astype(np.float32)
        p1 = model.predict_proba(X)
        p2 = model.predict_proba(X)
        assert p1 == p2


@skipif_no_torch
class TestWaveNetPersistence:
    """Test save/load roundtrip."""

    def test_save_load_roundtrip(self, tmp_path):
        from sibyl.domains.crypto.wavenet_model import WaveNetConfig, WaveNetCryptoModel

        cfg = WaveNetConfig(
            lookback=10,
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
        )
        model = WaveNetCryptoModel(input_dim=10, config=cfg)
        model._fitted = True
        X = np.random.randn(2, 10, 10).astype(np.float32)
        orig = model.predict_proba(X)

        model.save(str(tmp_path / "wavenet"))
        loaded = WaveNetCryptoModel.load(str(tmp_path / "wavenet"))
        loaded_probs = loaded.predict_proba(X)
        np.testing.assert_allclose(orig, loaded_probs, atol=1e-6)

    def test_save_creates_directory(self, tmp_path):
        from sibyl.domains.crypto.wavenet_model import WaveNetCryptoModel

        model = WaveNetCryptoModel(input_dim=10)
        save_dir = tmp_path / "nested" / "wavenet"
        model.save(str(save_dir))
        assert (save_dir / "wavenet.pt").exists()
        assert (save_dir / "config.json").exists()

    def test_config_json_contents(self, tmp_path):
        from sibyl.domains.crypto.wavenet_model import WaveNetConfig, WaveNetCryptoModel

        cfg = WaveNetConfig(
            lookback=20,
            residual_channels=64,
            skip_channels=48,
            n_blocks=3,
            n_layers=5,
            kernel_size=3,
            dropout=0.2,
        )
        model = WaveNetCryptoModel(input_dim=15, config=cfg)
        model.save(str(tmp_path / "model"))
        config = json.loads((tmp_path / "model" / "config.json").read_text())
        assert config["input_dim"] == 15
        assert config["lookback"] == 20
        assert config["residual_channels"] == 64
        assert config["skip_channels"] == 48
        assert config["n_blocks"] == 3
        assert config["n_layers"] == 5
        assert config["kernel_size"] == 3
        assert config["dropout"] == 0.2
        assert config["fitted"] is False

    def test_loaded_model_is_fitted(self, tmp_path):
        from sibyl.domains.crypto.wavenet_model import WaveNetCryptoModel

        model = WaveNetCryptoModel(input_dim=10)
        model._fitted = True
        model.save(str(tmp_path / "model"))
        loaded = WaveNetCryptoModel.load(str(tmp_path / "model"))
        assert loaded.is_fitted


@skipif_no_torch
class TestWaveNetImportGuard:
    """Import guard tests."""

    def test_import_succeeds(self):
        from sibyl.domains.crypto import wavenet_model

        assert hasattr(wavenet_model, "WaveNetCryptoModel")

    def test_check_torch_exists(self):
        from sibyl.domains.crypto.wavenet_model import _check_torch

        assert callable(_check_torch)
