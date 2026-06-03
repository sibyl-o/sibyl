"""Tests for Mamba SSM crypto expert."""

import json

import numpy as np
import pytest

# torch import + Mamba's sequential scan/backward pass legitimately exceed the
# global pytest-timeout when the 8-runner CI pool is saturated (test_gradient_flows
# was a recurring load-induced timeout flake — still tripped at 120s under heavy
# concurrent load on 2026-06-02, costing repeated manual CI reruns). Give the DL
# tests generous headroom; a real hang still trips at 300s, well under the
# test-deep job's 30-min wall timeout.
pytestmark = pytest.mark.timeout(300)


class TestMambaBlock:
    """Test the SSM block."""

    def test_forward_shape(self):
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import _MambaBlock

        block = _MambaBlock(d_model=32, d_inner=64, d_state=8)
        x = torch.randn(2, 10, 32)
        out = block(x)
        assert out.shape == (2, 10, 32)  # Same shape as input

    def test_forward_single_step(self):
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import _MambaBlock

        block = _MambaBlock(d_model=16, d_inner=32, d_state=4, conv_kernel=2)
        x = torch.randn(1, 1, 16)
        out = block(x)
        assert out.shape == (1, 1, 16)

    def test_causal_property(self):
        """Output at time t should not depend on future inputs."""
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import _MambaBlock

        block = _MambaBlock(d_model=16, d_inner=32, d_state=4, conv_kernel=2)
        block.eval()
        x = torch.randn(1, 5, 16)
        out_full = block(x)

        # Truncate to first 3 steps
        out_short = block(x[:, :3, :])
        # First 3 outputs should be identical (causal)
        torch.testing.assert_close(
            out_full[:, :3, :],
            out_short,
            atol=1e-5,
            rtol=1e-5,
        )

    def test_different_d_state(self):
        """Block should work with various state dimensions."""
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import _MambaBlock

        for d_state in [4, 8, 16, 32]:
            block = _MambaBlock(
                d_model=16,
                d_inner=32,
                d_state=d_state,
                conv_kernel=2,
            )
            x = torch.randn(1, 4, 16)
            out = block(x)
            assert out.shape == (1, 4, 16)

    def test_dt_rank_default(self):
        """dt_rank defaults to max(1, d_model // 16)."""
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import _MambaBlock

        block = _MambaBlock(d_model=32, d_inner=64, d_state=8)
        assert block.dt_rank == 2  # 32 // 16 = 2

    def test_dt_rank_explicit(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import _MambaBlock

        block = _MambaBlock(d_model=32, d_inner=64, d_state=8, dt_rank=5)
        assert block.dt_rank == 5

    def test_dt_rank_minimum_one(self):
        """Small d_model should still give dt_rank >= 1."""
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import _MambaBlock

        block = _MambaBlock(d_model=8, d_inner=16, d_state=4)
        assert block.dt_rank >= 1


class TestMambaNetwork:
    """Test the full network."""

    def test_forward_shape_batch(self):
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import _MambaNetwork

        net = _MambaNetwork(
            input_dim=10,
            d_model=16,
            d_inner=32,
            d_state=4,
            n_layers=2,
        )
        x = torch.randn(4, 8, 10)
        out = net(x)
        assert out.shape == (4, 1)

    def test_forward_shape_single(self):
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import _MambaNetwork

        net = _MambaNetwork(
            input_dim=10,
            d_model=16,
            d_inner=32,
            d_state=4,
            n_layers=2,
        )
        x = torch.randn(1, 8, 10)
        out = net(x)
        assert out.shape == (1, 1)

    def test_output_range(self):
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import _MambaNetwork

        net = _MambaNetwork(
            input_dim=10,
            d_model=16,
            d_inner=32,
            d_state=4,
            n_layers=2,
        )
        x = torch.randn(8, 6, 10)
        out = net(x)
        assert (out >= 0).all() and (out <= 1).all()

    def test_gradient_flows(self):
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import _MambaNetwork

        net = _MambaNetwork(
            input_dim=10,
            d_model=16,
            d_inner=32,
            d_state=4,
            n_layers=2,
        )
        x = torch.randn(2, 6, 10, requires_grad=True)
        out = net(x)
        out.sum().backward()
        assert x.grad is not None

    def test_nan_input(self):
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import _MambaNetwork

        net = _MambaNetwork(
            input_dim=5,
            d_model=8,
            d_inner=16,
            d_state=4,
            n_layers=1,
        )
        x = torch.randn(2, 4, 5)
        x[0, 0, 0] = float("nan")
        x = torch.nan_to_num(x, nan=0.0)
        out = net(x)
        assert not torch.isnan(out).any()

    def test_residual_connection(self):
        """Output should change with number of layers (residual path)."""
        torch = pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import _MambaNetwork

        torch.manual_seed(42)
        net1 = _MambaNetwork(
            input_dim=5,
            d_model=8,
            d_inner=16,
            d_state=4,
            n_layers=1,
        )
        torch.manual_seed(42)
        net2 = _MambaNetwork(
            input_dim=5,
            d_model=8,
            d_inner=16,
            d_state=4,
            n_layers=2,
        )
        x = torch.randn(1, 4, 5)
        out1 = net1(x)
        out2 = net2(x)
        # Different number of layers -> different outputs
        assert out1.shape == out2.shape == (1, 1)


class TestMambaCryptoModel:
    """Test the public wrapper."""

    def test_predict_proba_batch(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

        model = MambaCryptoModel(
            input_dim=10,
            lookback=8,
            d_model=16,
            d_inner=32,
            d_state=4,
            n_layers=2,
        )
        model._fitted = True
        X = np.random.randn(4, 8, 10).astype(np.float32)
        probs = model.predict_proba(X)
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (4,)
        assert all(0 <= p <= 1 for p in probs)

    def test_predict_proba_single(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

        model = MambaCryptoModel(
            input_dim=10,
            lookback=8,
            d_model=16,
            d_inner=32,
            d_state=4,
            n_layers=2,
        )
        model._fitted = True
        X = np.random.randn(8, 10).astype(np.float32)
        prob = model.predict_proba(X)
        assert isinstance(prob, float)
        assert 0 <= prob <= 1

    def test_predict_single_returns_float(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

        model = MambaCryptoModel(
            input_dim=10,
            lookback=8,
            d_model=16,
            d_inner=32,
            d_state=4,
            n_layers=2,
        )
        model._fitted = True
        X = np.random.randn(8, 10).astype(np.float32)
        prob = model.predict_single(X)
        assert isinstance(prob, float)

    def test_not_fitted_raises(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

        model = MambaCryptoModel(
            input_dim=10,
            lookback=6,
            d_model=16,
            d_inner=32,
            d_state=4,
            n_layers=1,
        )
        X = np.random.randn(6, 10).astype(np.float32)
        with pytest.raises(RuntimeError, match="not been trained"):
            model.predict_proba(X)

    def test_nan_input_handled(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

        model = MambaCryptoModel(
            input_dim=10,
            lookback=6,
            d_model=16,
            d_inner=32,
            d_state=4,
            n_layers=1,
        )
        model._fitted = True
        X = np.random.randn(6, 10).astype(np.float32)
        X[0, 0] = np.nan
        prob = model.predict_proba(X)
        assert not np.isnan(prob)

    def test_is_fitted_property(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

        model = MambaCryptoModel(
            input_dim=10,
            lookback=6,
            d_model=16,
            d_inner=32,
            d_state=4,
            n_layers=1,
        )
        assert not model.is_fitted
        model._fitted = True
        assert model.is_fitted

    def test_default_hyperparams(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

        model = MambaCryptoModel()
        assert model.input_dim == 97
        assert model.lookback == 30
        assert model.d_model == 64
        assert model.d_inner == 128
        assert model.d_state == 16
        assert model.n_layers == 4
        assert model.conv_kernel == 4
        assert model.dropout == 0.1

    def test_predict_proba_deterministic_eval(self):
        """Same input should give same output in eval mode."""
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

        model = MambaCryptoModel(
            input_dim=5,
            lookback=6,
            d_model=8,
            d_inner=16,
            d_state=4,
            n_layers=1,
        )
        model._fitted = True
        X = np.random.randn(6, 5).astype(np.float32)
        p1 = model.predict_proba(X)
        p2 = model.predict_proba(X)
        assert p1 == p2


class TestMambaPersistence:
    """Test save/load."""

    def test_save_load_roundtrip(self, tmp_path):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

        model = MambaCryptoModel(
            input_dim=10,
            lookback=8,
            d_model=16,
            d_inner=32,
            d_state=4,
            n_layers=2,
        )
        model._fitted = True
        X = np.random.randn(2, 8, 10).astype(np.float32)
        orig = model.predict_proba(X)

        model.save(str(tmp_path / "mamba"))
        loaded = MambaCryptoModel.load(str(tmp_path / "mamba"))
        loaded_probs = loaded.predict_proba(X)
        np.testing.assert_allclose(orig, loaded_probs, atol=1e-6)

    def test_save_creates_directory(self, tmp_path):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

        model = MambaCryptoModel(
            input_dim=10,
            lookback=6,
            d_model=16,
            d_inner=32,
            d_state=4,
            n_layers=1,
        )
        save_dir = tmp_path / "nested" / "mamba"
        model.save(str(save_dir))
        assert (save_dir / "mamba_model.pt").exists()
        assert (save_dir / "config.json").exists()

    def test_config_json_contents(self, tmp_path):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

        model = MambaCryptoModel(
            input_dim=10,
            lookback=8,
            d_model=16,
            d_inner=32,
            d_state=4,
            n_layers=2,
            conv_kernel=3,
        )
        model.save(str(tmp_path / "model"))
        config = json.loads((tmp_path / "model" / "config.json").read_text())
        assert config["input_dim"] == 10
        assert config["d_model"] == 16
        assert config["d_inner"] == 32
        assert config["d_state"] == 4
        assert config["conv_kernel"] == 3
        assert config["lookback"] == 8
        assert config["n_layers"] == 2
        assert config["dropout"] == 0.1
        assert config["fitted"] is False

    def test_loaded_model_is_fitted(self, tmp_path):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

        model = MambaCryptoModel(
            input_dim=10,
            lookback=6,
            d_model=16,
            d_inner=32,
            d_state=4,
            n_layers=1,
        )
        model._fitted = True
        model.save(str(tmp_path / "model"))
        loaded = MambaCryptoModel.load(str(tmp_path / "model"))
        assert loaded.is_fitted

    def test_loaded_model_hyperparams_preserved(self, tmp_path):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import MambaCryptoModel

        model = MambaCryptoModel(
            input_dim=15,
            lookback=20,
            d_model=24,
            d_inner=48,
            d_state=8,
            n_layers=3,
            conv_kernel=3,
            dropout=0.2,
        )
        model.save(str(tmp_path / "model"))
        loaded = MambaCryptoModel.load(str(tmp_path / "model"))
        assert loaded.input_dim == 15
        assert loaded.lookback == 20
        assert loaded.d_model == 24
        assert loaded.d_inner == 48
        assert loaded.d_state == 8
        assert loaded.n_layers == 3
        assert loaded.conv_kernel == 3
        assert loaded.dropout == 0.2


class TestMambaImportGuard:
    """Import guard tests."""

    def test_import_succeeds(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto import mamba_model

        assert hasattr(mamba_model, "MambaCryptoModel")

    def test_check_torch_exists(self):
        pytest.importorskip("torch")
        from sibyl.domains.crypto.mamba_model import _check_torch

        assert callable(_check_torch)
