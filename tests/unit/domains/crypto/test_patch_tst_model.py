"""Tests for PatchTST crypto expert."""

import json

import numpy as np
import pytest


class TestPatchTSTNetwork:
    """Test the internal network architecture."""

    def test_forward_shape_batch(self):
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import _PatchTSTNetwork

        net = _PatchTSTNetwork(
            input_dim=10,
            lookback=12,
            patch_size=4,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
        )
        x = torch.randn(4, 12, 10)
        out = net(x)
        assert out.shape == (4, 1)

    def test_forward_shape_single(self):
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import _PatchTSTNetwork

        net = _PatchTSTNetwork(
            input_dim=10,
            lookback=12,
            patch_size=4,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
        )
        x = torch.randn(1, 12, 10)
        out = net(x)
        assert out.shape == (1, 1)

    def test_output_range_zero_to_one(self):
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import _PatchTSTNetwork

        net = _PatchTSTNetwork(
            input_dim=10,
            lookback=12,
            patch_size=4,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
        )
        x = torch.randn(8, 12, 10)
        out = net(x)
        assert (out >= 0).all() and (out <= 1).all()

    def test_padding_when_lookback_not_divisible(self):
        """lookback=14, patch_size=4 -> need padding to 16."""
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import _PatchTSTNetwork

        net = _PatchTSTNetwork(
            input_dim=5,
            lookback=14,
            patch_size=4,
            d_model=8,
            n_heads=2,
            n_layers=1,
            d_ff=16,
        )
        x = torch.randn(2, 14, 5)
        out = net(x)
        assert out.shape == (2, 1)

    def test_nan_handled(self):
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import _PatchTSTNetwork

        net = _PatchTSTNetwork(
            input_dim=5,
            lookback=6,
            patch_size=3,
            d_model=8,
            n_heads=2,
            n_layers=1,
            d_ff=16,
        )
        x = torch.randn(2, 6, 5)
        x[0, 0, 0] = float("nan")
        x = torch.nan_to_num(x, nan=0.0)
        out = net(x)
        assert not torch.isnan(out).any()

    def test_large_patch_size(self):
        """patch_size == lookback -> single patch per channel."""
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import _PatchTSTNetwork

        net = _PatchTSTNetwork(
            input_dim=5,
            lookback=6,
            patch_size=6,
            d_model=8,
            n_heads=2,
            n_layers=1,
            d_ff=16,
        )
        x = torch.randn(3, 6, 5)
        out = net(x)
        assert out.shape == (3, 1)

    def test_patch_size_one(self):
        """patch_size=1 -> each timestep is its own patch."""
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import _PatchTSTNetwork

        net = _PatchTSTNetwork(
            input_dim=4,
            lookback=8,
            patch_size=1,
            d_model=8,
            n_heads=2,
            n_layers=1,
            d_ff=16,
        )
        x = torch.randn(2, 8, 4)
        out = net(x)
        assert out.shape == (2, 1)

    def test_n_patches_computed_correctly(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import _PatchTSTNetwork

        # 14 / 4 = 3.5 -> ceil = 4 patches, padded_len = 16
        net = _PatchTSTNetwork(
            input_dim=5,
            lookback=14,
            patch_size=4,
            d_model=8,
            n_heads=2,
            n_layers=1,
            d_ff=16,
        )
        assert net.n_patches == 4
        assert net.padded_len == 16

    def test_no_padding_when_divisible(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import _PatchTSTNetwork

        # 12 / 4 = 3 exactly, no padding needed
        net = _PatchTSTNetwork(
            input_dim=5,
            lookback=12,
            patch_size=4,
            d_model=8,
            n_heads=2,
            n_layers=1,
            d_ff=16,
        )
        assert net.n_patches == 3
        assert net.padded_len == 12

    def test_gradient_flows(self):
        """Verify gradients propagate back through entire network."""
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import _PatchTSTNetwork

        net = _PatchTSTNetwork(
            input_dim=5,
            lookback=6,
            patch_size=3,
            d_model=8,
            n_heads=2,
            n_layers=1,
            d_ff=16,
        )
        x = torch.randn(2, 6, 5, requires_grad=False)
        out = net(x)
        loss = out.sum()
        loss.backward()
        assert net.patch_embed.weight.grad is not None


class TestPatchTSTModel:
    """Test the public wrapper."""

    def test_predict_proba_batch(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

        model = PatchTSTModel(
            input_dim=10,
            lookback=12,
            patch_size=4,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
        )
        model._fitted = True
        X = np.random.randn(4, 12, 10).astype(np.float32)
        probs = model.predict_proba(X)
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (4,)
        assert all(0 <= p <= 1 for p in probs)

    def test_predict_proba_single(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

        model = PatchTSTModel(
            input_dim=10,
            lookback=12,
            patch_size=4,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
        )
        model._fitted = True
        X = np.random.randn(12, 10).astype(np.float32)
        prob = model.predict_proba(X)
        assert isinstance(prob, float)
        assert 0 <= prob <= 1

    def test_predict_single_returns_float(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

        model = PatchTSTModel(
            input_dim=10,
            lookback=12,
            patch_size=4,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
        )
        model._fitted = True
        X = np.random.randn(12, 10).astype(np.float32)
        prob = model.predict_single(X)
        assert isinstance(prob, float)

    def test_not_fitted_raises(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

        model = PatchTSTModel(input_dim=10, lookback=6, patch_size=3)
        X = np.random.randn(6, 10).astype(np.float32)
        with pytest.raises(RuntimeError, match="not been trained"):
            model.predict_proba(X)

    def test_nan_input_handled(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

        model = PatchTSTModel(
            input_dim=10,
            lookback=6,
            patch_size=3,
            d_model=8,
            n_heads=2,
            n_layers=1,
            d_ff=16,
        )
        model._fitted = True
        X = np.random.randn(6, 10).astype(np.float32)
        X[0, 0] = np.nan
        prob = model.predict_proba(X)
        assert isinstance(prob, float)
        assert not np.isnan(prob)

    def test_is_fitted_property(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

        model = PatchTSTModel(input_dim=10, lookback=6, patch_size=3)
        assert not model.is_fitted
        model._fitted = True
        assert model.is_fitted

    def test_default_hyperparams(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

        model = PatchTSTModel()
        assert model.input_dim == 97
        assert model.lookback == 30
        assert model.patch_size == 6
        assert model.d_model == 32
        assert model.n_heads == 4
        assert model.n_layers == 3
        assert model.d_ff == 64
        assert model.dropout == 0.1

    def test_predict_proba_deterministic_eval(self):
        """Same input should give same output in eval mode."""
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

        model = PatchTSTModel(
            input_dim=5,
            lookback=6,
            patch_size=3,
            d_model=8,
            n_heads=2,
            n_layers=1,
            d_ff=16,
        )
        model._fitted = True
        X = np.random.randn(6, 5).astype(np.float32)
        p1 = model.predict_proba(X)
        p2 = model.predict_proba(X)
        assert p1 == p2


class TestPatchTSTPersistence:
    """Test save/load roundtrip."""

    def test_save_load_roundtrip(self, tmp_path):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

        model = PatchTSTModel(
            input_dim=10,
            lookback=12,
            patch_size=4,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
        )
        model._fitted = True
        X = np.random.randn(2, 12, 10).astype(np.float32)
        original_probs = model.predict_proba(X)

        save_dir = str(tmp_path / "patch_tst")
        model.save(save_dir)

        loaded = PatchTSTModel.load(save_dir)
        loaded_probs = loaded.predict_proba(X)
        np.testing.assert_allclose(original_probs, loaded_probs, atol=1e-6)

    def test_save_creates_directory(self, tmp_path):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

        model = PatchTSTModel(input_dim=10, lookback=6, patch_size=3)
        save_dir = tmp_path / "nested" / "dir"
        model.save(str(save_dir))
        assert (save_dir / "patch_tst_model.pt").exists()
        assert (save_dir / "config.json").exists()

    def test_config_json_contents(self, tmp_path):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

        model = PatchTSTModel(
            input_dim=10,
            lookback=12,
            patch_size=4,
            d_model=16,
            n_heads=2,
            n_layers=1,
            d_ff=32,
        )
        model.save(str(tmp_path / "model"))
        config = json.loads((tmp_path / "model" / "config.json").read_text())
        assert config["input_dim"] == 10
        assert config["patch_size"] == 4
        assert config["d_model"] == 16
        assert config["n_heads"] == 2
        assert config["n_layers"] == 1
        assert config["d_ff"] == 32
        assert config["lookback"] == 12
        assert config["dropout"] == 0.1
        assert config["fitted"] is False

    def test_loaded_model_is_fitted(self, tmp_path):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

        model = PatchTSTModel(input_dim=10, lookback=6, patch_size=3)
        model._fitted = True
        model.save(str(tmp_path / "model"))
        loaded = PatchTSTModel.load(str(tmp_path / "model"))
        assert loaded.is_fitted

    def test_loaded_model_hyperparams_preserved(self, tmp_path):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import PatchTSTModel

        model = PatchTSTModel(
            input_dim=15,
            lookback=20,
            patch_size=5,
            d_model=24,
            n_heads=3,
            n_layers=2,
            d_ff=48,
            dropout=0.2,
        )
        model.save(str(tmp_path / "model"))
        loaded = PatchTSTModel.load(str(tmp_path / "model"))
        assert loaded.input_dim == 15
        assert loaded.lookback == 20
        assert loaded.patch_size == 5
        assert loaded.d_model == 24
        assert loaded.n_heads == 3
        assert loaded.n_layers == 2
        assert loaded.d_ff == 48
        assert loaded.dropout == 0.2


class TestPatchTSTImportGuard:
    """Test behavior when torch is not installed."""

    def test_module_importable_with_torch(self):
        """Module imports successfully when torch is available."""
        pytest.importorskip("torch")
        from sibyl.domains.crypto import patch_tst_model

        assert hasattr(patch_tst_model, "PatchTSTModel")

    def test_check_torch_function_exists(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.patch_tst_model import _check_torch

        assert callable(_check_torch)
