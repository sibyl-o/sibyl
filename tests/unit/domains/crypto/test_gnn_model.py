"""Tests for GNN cross-asset dependency model."""

import json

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
# Config tests
# ---------------------------------------------------------------------------


@skipif_no_torch
class TestGNNConfig:
    """Test GNNConfig defaults and auto-generation."""

    def test_config_defaults(self):
        from sibyl.domains.crypto.gnn_model import GNNConfig

        cfg = GNNConfig()
        assert cfg.lookback == 30
        assert cfg.n_assets == 10
        assert cfg.hidden_dim == 32
        assert cfg.n_gnn_layers == 2
        assert cfg.n_temporal_layers == 1
        assert cfg.dropout == 0.1
        assert cfg.learn_adjacency is True
        assert cfg.node_embed_dim == 16
        assert cfg.n_epochs == 50
        assert cfg.batch_size == 32
        assert cfg.lr == 1e-3
        assert cfg.target_asset == "BTC"

    def test_config_asset_names_auto(self):
        """Asset names auto-generated from _DEFAULT_ASSETS[:n_assets]."""
        from sibyl.domains.crypto.gnn_model import GNNConfig

        cfg = GNNConfig(n_assets=3)
        assert len(cfg.asset_names) == 3
        assert cfg.asset_names[0] == "BTC"
        assert cfg.asset_names[1] == "ETH"
        assert cfg.asset_names[2] == "SOL"
        # n_assets synced
        assert cfg.n_assets == 3

    def test_config_custom_asset_names(self):
        from sibyl.domains.crypto.gnn_model import GNNConfig

        cfg = GNNConfig(asset_names=["BTC", "ETH"])
        assert cfg.n_assets == 2
        assert cfg.asset_names == ["BTC", "ETH"]


# ---------------------------------------------------------------------------
# Layer / network tests
# ---------------------------------------------------------------------------


@skipif_no_torch
class TestPureGCNLayer:
    """Test pure PyTorch GCN layer."""

    def test_shape(self):
        """Output shape is (B, N, D_out)."""
        from sibyl.domains.crypto.gnn_model import _PureGCNLayer

        layer = _PureGCNLayer(in_dim=8, out_dim=16)
        B, N = 4, 3
        x = torch.randn(B, N, 8)
        adj = torch.ones(N, N)  # fully connected
        out = layer(x, adj)
        assert out.shape == (B, N, 16)

    def test_message_passing_identity(self):
        """Identity adjacency = self-loop only, no aggregation from others."""
        from sibyl.domains.crypto.gnn_model import _PureGCNLayer

        layer = _PureGCNLayer(in_dim=4, out_dim=4)
        layer.eval()

        B, N = 1, 3
        x = torch.randn(B, N, 4)
        adj_identity = torch.eye(N)

        out1 = layer(x, adj_identity)

        # With identity adjacency, D^{-1/2} I D^{-1/2} = I,
        # so output = ReLU(x @ W + b) regardless of other nodes.
        # Changing node 1 should not affect node 0.
        x_mod = x.clone()
        x_mod[0, 1, :] = torch.randn(4)
        out2 = layer(x_mod, adj_identity)

        torch.testing.assert_close(out1[0, 0], out2[0, 0])

    def test_batched_adjacency(self):
        """Supports (B, N, N) adjacency."""
        from sibyl.domains.crypto.gnn_model import _PureGCNLayer

        layer = _PureGCNLayer(in_dim=4, out_dim=4)
        B, N = 2, 3
        x = torch.randn(B, N, 4)
        adj = torch.eye(N).unsqueeze(0).expand(B, -1, -1)
        out = layer(x, adj)
        assert out.shape == (B, N, 4)


@skipif_no_torch
class TestTemporalEncoder:
    """Test per-node GRU temporal encoder."""

    def test_shape(self):
        """(B, N, L, F) -> (B, N, H)."""
        from sibyl.domains.crypto.gnn_model import _TemporalEncoder

        encoder = _TemporalEncoder(input_dim=5, hidden_dim=8, n_layers=1)
        B, N, L, F = 4, 3, 10, 5
        x = torch.randn(B, N, L, F)
        h = encoder(x)
        assert h.shape == (B, N, 8)


@skipif_no_torch
class TestGNNNetwork:
    """Test the full GNN network."""

    def _tiny_config(self):
        from sibyl.domains.crypto.gnn_model import GNNConfig

        return GNNConfig(
            lookback=10,
            n_assets=3,
            hidden_dim=8,
            n_gnn_layers=1,
            n_temporal_layers=1,
            dropout=0.0,
            learn_adjacency=True,
            node_embed_dim=4,
            asset_names=["BTC", "ETH", "SOL"],
        )

    def test_forward_shape(self):
        """(B, N, L, F) -> (B, 1) probability."""
        from sibyl.domains.crypto.gnn_model import _GNNNetwork

        cfg = self._tiny_config()
        net = _GNNNetwork(input_dim=5, config=cfg)
        x = torch.randn(4, 3, 10, 5)
        out = net(x)
        assert out.shape == (4, 1)

    def test_output_range(self):
        """Outputs must be in [0, 1] (sigmoid)."""
        from sibyl.domains.crypto.gnn_model import _GNNNetwork

        cfg = self._tiny_config()
        net = _GNNNetwork(input_dim=5, config=cfg)
        x = torch.randn(8, 3, 10, 5)
        out = net(x)
        assert (out >= 0).all() and (out <= 1).all()

    def test_learned_adjacency_is_valid(self):
        """A = softmax(E @ E.T) should be a valid row-stochastic matrix."""
        from sibyl.domains.crypto.gnn_model import _GNNNetwork

        cfg = self._tiny_config()
        net = _GNNNetwork(input_dim=5, config=cfg)
        adj = net._compute_adjacency(B=1)

        assert adj.shape == (1, 3, 3)
        # Row-stochastic: each row sums to ~1
        row_sums = adj[0].sum(dim=-1)
        torch.testing.assert_close(
            row_sums,
            torch.ones(3),
            atol=1e-5,
            rtol=1e-5,
        )
        # All non-negative (softmax guarantees)
        assert (adj >= 0).all()

    def test_adj_init_blending(self):
        """When adj_init is set, adjacency blends learned + init 50/50."""
        from sibyl.domains.crypto.gnn_model import _GNNNetwork

        cfg = self._tiny_config()
        net = _GNNNetwork(input_dim=5, config=cfg)

        # Without adj_init
        adj_no_init = net._compute_adjacency(1).clone()

        # Set correlation init
        corr = np.eye(3, dtype=np.float32) * 0.5
        corr += 0.5
        net.set_adj_init(corr)

        adj_with_init = net._compute_adjacency(1)

        # Should differ from pure learned adjacency
        assert not torch.allclose(adj_no_init, adj_with_init)


# ---------------------------------------------------------------------------
# Model wrapper tests
# ---------------------------------------------------------------------------


@skipif_no_torch
class TestGNNCryptoModel:
    """Test the public GNNCryptoModel wrapper."""

    def _tiny_config(self):
        from sibyl.domains.crypto.gnn_model import GNNConfig

        return GNNConfig(
            lookback=10,
            n_assets=3,
            hidden_dim=8,
            n_gnn_layers=1,
            n_temporal_layers=1,
            n_epochs=2,
            batch_size=4,
            lr=1e-3,
            asset_names=["BTC", "ETH", "SOL"],
        )

    def test_model_fit_and_predict(self):
        """Full training loop with tiny config."""
        from sibyl.domains.crypto.gnn_model import GNNCryptoModel

        cfg = self._tiny_config()
        model = GNNCryptoModel(input_dim=5, config=cfg)

        assert not model.is_fitted

        # Synthetic data: (N, 3, 10, 5)
        np.random.seed(42)
        N = 20
        X = np.random.randn(N, 3, 10, 5).astype(np.float32)
        y = np.random.randint(0, 2, size=N).astype(np.float32)
        corr = np.eye(3, dtype=np.float32)

        val_losses = model.fit(X, y, correlation_matrix=corr)
        assert model.is_fitted
        assert len(val_losses) > 0
        assert all(isinstance(v, float) for v in val_losses)

        # Batch prediction
        probs = model.predict_proba(X[:4])
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (4,)
        assert all(0 <= p <= 1 for p in probs)

    def test_predict_before_fit_raises(self):
        from sibyl.domains.crypto.gnn_model import GNNCryptoModel

        model = GNNCryptoModel(input_dim=5, config=self._tiny_config())
        X = np.random.randn(3, 10, 5).astype(np.float32)
        with pytest.raises(RuntimeError, match="not been trained"):
            model.predict_proba(X)

    def test_predict_single(self):
        """predict_single returns float in [0, 1]."""
        from sibyl.domains.crypto.gnn_model import GNNCryptoModel

        model = GNNCryptoModel(input_dim=5, config=self._tiny_config())
        model._fitted = True

        X = np.random.randn(3, 10, 5).astype(np.float32)
        prob = model.predict_single(X)
        assert isinstance(prob, float)
        assert 0 <= prob <= 1

    def test_is_fitted_property(self):
        from sibyl.domains.crypto.gnn_model import GNNCryptoModel

        model = GNNCryptoModel(input_dim=5, config=self._tiny_config())
        assert not model.is_fitted
        model._fitted = True
        assert model.is_fitted

    def test_lookback_property(self):
        from sibyl.domains.crypto.gnn_model import GNNCryptoModel

        cfg = self._tiny_config()
        model = GNNCryptoModel(input_dim=5, config=cfg)
        assert model.lookback == 10

    def test_save_load_roundtrip(self, tmp_path):
        """Save and load produce identical predictions."""
        from sibyl.domains.crypto.gnn_model import GNNCryptoModel

        cfg = self._tiny_config()
        model = GNNCryptoModel(input_dim=5, config=cfg)
        model._fitted = True

        # Set adjacency init to test its persistence
        corr = np.array([[1, 0.8, 0.3], [0.8, 1, 0.5], [0.3, 0.5, 1]], dtype=np.float32)
        model._net.set_adj_init(corr)

        X = np.random.randn(4, 3, 10, 5).astype(np.float32)
        orig = model.predict_proba(X)

        save_dir = str(tmp_path / "gnn")
        model.save(save_dir)

        loaded = GNNCryptoModel.load(save_dir)
        assert loaded.is_fitted
        assert loaded.input_dim == 5
        assert loaded.config.n_assets == 3
        assert loaded.config.asset_names == ["BTC", "ETH", "SOL"]

        loaded_probs = loaded.predict_proba(X)
        np.testing.assert_allclose(orig, loaded_probs, atol=1e-6)

    def test_save_creates_files(self, tmp_path):
        """Save creates gnn_model.pt, config.json, and adj_init.npy."""
        from sibyl.domains.crypto.gnn_model import GNNCryptoModel

        model = GNNCryptoModel(input_dim=5, config=self._tiny_config())

        # Set adj init
        corr = np.eye(3, dtype=np.float32)
        model._net.set_adj_init(corr)

        save_dir = tmp_path / "gnn"
        model.save(str(save_dir))
        assert (save_dir / "gnn_model.pt").exists()
        assert (save_dir / "config.json").exists()
        assert (save_dir / "adj_init.npy").exists()

        config = json.loads((save_dir / "config.json").read_text())
        assert config["input_dim"] == 5
        assert config["n_assets"] == 3
        assert config["fitted"] is False

    def test_nan_input_handled(self):
        """NaN inputs are replaced with zero."""
        from sibyl.domains.crypto.gnn_model import GNNCryptoModel

        model = GNNCryptoModel(input_dim=5, config=self._tiny_config())
        model._fitted = True

        X = np.random.randn(3, 10, 5).astype(np.float32)
        X[0, 0, 0] = np.nan
        prob = model.predict_proba(X)
        assert not np.isnan(prob)

    def test_deterministic_eval(self):
        """Same input gives same output in eval mode."""
        from sibyl.domains.crypto.gnn_model import GNNCryptoModel

        model = GNNCryptoModel(input_dim=5, config=self._tiny_config())
        model._fitted = True

        X = np.random.randn(3, 10, 5).astype(np.float32)
        p1 = model.predict_proba(X)
        p2 = model.predict_proba(X)
        assert p1 == p2


# ---------------------------------------------------------------------------
# Trainer tests
# ---------------------------------------------------------------------------


@skipif_no_torch
class TestGNNTrainer:
    """Test trainer helpers."""

    def _make_dfs(self, n_rows=50, n_features=5, n_assets=3):
        """Generate synthetic multi-asset DataFrames."""
        np.random.seed(42)
        names = ["BTC", "ETH", "SOL"][:n_assets]
        dfs = {}
        for name in names:
            df = pd.DataFrame(
                np.random.randn(n_rows, n_features).astype(np.float32),
                columns=[f"f{i}" for i in range(n_features)],
            )
            df["close"] = np.cumsum(np.random.randn(n_rows)) + 100
            df["label"] = np.random.randint(0, 2, size=n_rows).astype(np.float32)
            df["as_of"] = pd.date_range("2024-01-01", periods=n_rows, freq="h")
            dfs[name] = df
        return dfs

    def test_compute_correlation(self):
        """Returns (N, N) matrix with values in [0, 1]."""
        from sibyl.domains.crypto.gnn_trainer import GNNTrainer

        dfs = self._make_dfs()
        corr = GNNTrainer._compute_correlation_matrix(dfs, window=10)

        assert corr.shape == (3, 3)
        assert corr.dtype == np.float32
        # Diagonal should be 1.0
        np.testing.assert_allclose(np.diag(corr), 1.0, atol=1e-5)
        # All values in [0, 1] (absolute correlation)
        assert (corr >= 0).all() and (corr <= 1 + 1e-6).all()

    def test_build_multi_asset_sequences(self):
        """Produces correct shapes."""
        from sibyl.domains.crypto.gnn_trainer import GNNTrainer

        dfs = self._make_dfs(n_rows=50, n_features=5)
        feature_cols = [f"f{i}" for i in range(5)]

        X, y = GNNTrainer._build_multi_asset_sequences(
            dfs,
            feature_cols,
            "label",
            lookback=10,
            target_asset="BTC",
        )

        assert X.ndim == 4
        assert X.shape[1] == 3  # n_assets
        assert X.shape[2] == 10  # lookback
        assert X.shape[3] == 5  # features
        assert y.ndim == 1
        assert len(y) == len(X)
        assert len(X) == 50 - 10  # min_len - lookback

    def test_full_train_roundtrip(self):
        """Full training with tiny config produces a fitted model."""
        from sibyl.domains.crypto.gnn_trainer import GNNTrainer

        dfs = self._make_dfs(n_rows=60, n_features=5)
        feature_cols = [f"f{i}" for i in range(5)]

        trainer = GNNTrainer()
        model = trainer.train(
            dfs=dfs,
            feature_cols=feature_cols,
            label_col="label",
            lookback=10,
            target_asset="BTC",
            n_epochs=2,
            batch_size=8,
            hidden_dim=8,
            n_gnn_layers=1,
            patience=5,
            verbose=False,
        )

        assert model.is_fitted
        assert model.config.n_assets == 3
        assert model.config.target_asset == "BTC"

        # Predict
        X_test = np.random.randn(3, 10, 5).astype(np.float32)
        prob = model.predict_single(X_test)
        assert isinstance(prob, float)
        assert 0 <= prob <= 1
