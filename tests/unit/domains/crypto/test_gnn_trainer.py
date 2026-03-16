"""Tests for GNN model and trainer."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

# Skip the entire module if torch is not installed
torch = pytest.importorskip("torch")

from sibyl.domains.crypto.gnn_model import (  # noqa: E402
    GNNConfig,
    GNNCryptoModel,
    _GNNNetwork,
)
from sibyl.domains.crypto.gnn_trainer import GNNTrainer  # noqa: E402

# -- Helpers ---------------------------------------------------------------


def _make_multi_asset_dfs(
    n: int = 100,
    n_features: int = 5,
    n_assets: int = 3,
    seed: int = 42,
) -> tuple[dict[str, pd.DataFrame], list[str]]:
    """Create dict of synthetic DataFrames for multi-asset GNN tests."""
    rng = np.random.RandomState(seed)
    asset_names = ["BTC", "ETH", "SOL"][:n_assets]
    feature_cols = [f"feat_{i}" for i in range(n_features)]
    dfs: dict[str, pd.DataFrame] = {}
    for name in asset_names:
        data = {col: rng.randn(n).astype(np.float32) for col in feature_cols}
        data["close"] = np.abs(rng.randn(n).astype(np.float32)) * 100 + 1
        data["label"] = (rng.rand(n) > 0.5).astype(np.float32)
        data["as_of"] = pd.date_range("2024-01-01", periods=n, freq="h")
        dfs[name] = pd.DataFrame(data)
    return dfs, feature_cols


# -- _GNNNetwork tests ----------------------------------------------------


class TestGNNNetwork:
    """Unit tests for the raw nn.Module network."""

    def test_forward_shape(self) -> None:
        config = GNNConfig(
            n_assets=3,
            hidden_dim=8,
            n_gnn_layers=1,
            n_temporal_layers=1,
            node_embed_dim=4,
        )
        net = _GNNNetwork(input_dim=5, config=config)
        x = torch.randn(4, 3, 8, 5)  # (B, N, L, F)
        out = net(x)
        assert out.shape == (4, 1)

    def test_output_range(self) -> None:
        config = GNNConfig(
            n_assets=3,
            hidden_dim=8,
            n_gnn_layers=1,
            n_temporal_layers=1,
            node_embed_dim=4,
        )
        net = _GNNNetwork(input_dim=5, config=config)
        x = torch.randn(8, 3, 6, 5)
        out = net(x)
        assert (out >= 0.0).all() and (out <= 1.0).all()

    def test_deterministic_eval(self) -> None:
        config = GNNConfig(
            n_assets=3,
            hidden_dim=8,
            n_gnn_layers=1,
            n_temporal_layers=1,
            node_embed_dim=4,
        )
        net = _GNNNetwork(input_dim=5, config=config)
        net.eval()
        x = torch.randn(2, 3, 6, 5)
        with torch.no_grad():
            out1 = net(x).clone()
            out2 = net(x).clone()
        assert torch.allclose(out1, out2)


# -- GNNCryptoModel tests ------------------------------------------------


class TestGNNCryptoModel:
    def test_not_fitted_raises(self) -> None:
        config = GNNConfig(n_assets=3)
        model = GNNCryptoModel(input_dim=5, config=config)
        assert not model.is_fitted
        with pytest.raises(RuntimeError, match="not been trained"):
            model.predict_proba(np.zeros((3, 6, 5)))

    def test_predict_single_returns_float(self) -> None:
        config = GNNConfig(
            n_assets=3,
            hidden_dim=8,
            n_gnn_layers=1,
            n_temporal_layers=1,
            node_embed_dim=4,
            lookback=6,
        )
        model = GNNCryptoModel(input_dim=5, config=config)
        model._fitted = True
        seq = np.random.randn(3, 6, 5).astype(np.float32)
        p = model.predict_single(seq)
        assert isinstance(p, float)
        assert 0.0 <= p <= 1.0

    def test_predict_proba_batch_shape(self) -> None:
        config = GNNConfig(
            n_assets=3,
            hidden_dim=8,
            n_gnn_layers=1,
            n_temporal_layers=1,
            node_embed_dim=4,
            lookback=6,
        )
        model = GNNCryptoModel(input_dim=5, config=config)
        model._fitted = True
        batch = np.random.randn(8, 3, 6, 5).astype(np.float32)
        probs = model.predict_proba(batch)
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (8,)
        assert all(0.0 <= p <= 1.0 for p in probs)

    def test_save_and_load(self, tmp_path: Path) -> None:
        config = GNNConfig(
            n_assets=3,
            hidden_dim=8,
            n_gnn_layers=1,
            n_temporal_layers=1,
            node_embed_dim=4,
            lookback=6,
        )
        model = GNNCryptoModel(input_dim=5, config=config)
        model._fitted = True

        # Set an adjacency init to verify it round-trips
        adj = np.eye(3, dtype=np.float32) * 0.8
        adj[0, 1] = adj[1, 0] = 0.5
        model._net.set_adj_init(adj)

        save_dir = tmp_path / "gnn"
        model.save(str(save_dir))

        assert (save_dir / "gnn_model.pt").exists()
        assert (save_dir / "config.json").exists()
        assert (save_dir / "adj_init.npy").exists()

        loaded = GNNCryptoModel.load(str(save_dir))
        assert loaded.is_fitted
        assert loaded.input_dim == 5
        assert loaded.config.n_assets == 3

        # Same predictions
        seq = np.random.randn(3, 6, 5).astype(np.float32)
        p1 = model.predict_single(seq)
        p2 = loaded.predict_single(seq)
        assert abs(p1 - p2) < 1e-5

    def test_config_json_contents(self, tmp_path: Path) -> None:
        config = GNNConfig(
            n_assets=3,
            hidden_dim=16,
            n_gnn_layers=2,
            lookback=10,
        )
        model = GNNCryptoModel(input_dim=10, config=config)
        model._fitted = True
        model.save(str(tmp_path / "model"))

        meta = json.loads((tmp_path / "model" / "config.json").read_text())
        assert meta["input_dim"] == 10
        assert meta["lookback"] == 10
        assert meta["hidden_dim"] == 16
        assert meta["n_gnn_layers"] == 2
        assert meta["fitted"] is True


# -- GNNTrainer static helpers --------------------------------------------


class TestGNNTrainerHelpers:
    def test_build_multi_asset_sequences_shape(self) -> None:
        dfs, feat_cols = _make_multi_asset_dfs(n=50, n_features=5, n_assets=3)
        X, y = GNNTrainer._build_multi_asset_sequences(
            dfs,
            feat_cols,
            "label",
            lookback=10,
            target_asset="BTC",
        )
        assert X.shape == (40, 3, 10, 5)
        assert y.shape == (40,)

    def test_target_asset_at_index_zero(self) -> None:
        """Target asset should be placed at node index 0."""
        dfs, feat_cols = _make_multi_asset_dfs(n=50, n_features=5, n_assets=3)
        # Use ETH as target, which is originally at index 1
        X, y = GNNTrainer._build_multi_asset_sequences(
            dfs,
            feat_cols,
            "label",
            lookback=10,
            target_asset="ETH",
        )
        # Labels should come from ETH
        eth_df = dfs["ETH"].tail(50).reset_index(drop=True)
        expected_labels = eth_df["label"].values[10:]
        np.testing.assert_array_equal(y, expected_labels.astype(np.float32))

    def test_too_short_data_returns_empty(self) -> None:
        dfs, feat_cols = _make_multi_asset_dfs(n=5, n_features=3, n_assets=2)
        X, y = GNNTrainer._build_multi_asset_sequences(
            dfs,
            feat_cols,
            "label",
            lookback=10,
            target_asset="BTC",
        )
        assert X.shape[0] == 0
        assert y.shape[0] == 0

    def test_compute_correlation_matrix_shape(self) -> None:
        dfs, _ = _make_multi_asset_dfs(n=100, n_features=5, n_assets=3)
        corr = GNNTrainer._compute_correlation_matrix(dfs, window=30)
        assert corr.shape == (3, 3)

    def test_correlation_diagonal_is_one(self) -> None:
        dfs, _ = _make_multi_asset_dfs(n=100, n_features=5, n_assets=3)
        corr = GNNTrainer._compute_correlation_matrix(dfs, window=30)
        np.testing.assert_array_almost_equal(np.diag(corr), np.ones(3))

    def test_insufficient_data_returns_identity(self) -> None:
        dfs, _ = _make_multi_asset_dfs(n=5, n_features=3, n_assets=3)
        corr = GNNTrainer._compute_correlation_matrix(dfs, window=30)
        np.testing.assert_array_equal(corr, np.eye(3, dtype=np.float32))


# -- GNNTrainer training tests --------------------------------------------


class TestGNNTrainer:
    def test_train_and_predict(self) -> None:
        dfs, feat_cols = _make_multi_asset_dfs(n=100, n_features=5, n_assets=3)
        trainer = GNNTrainer()
        model = trainer.train(
            dfs=dfs,
            feature_cols=feat_cols,
            target_asset="BTC",
            lookback=8,
            n_epochs=3,
            patience=2,
            hidden_dim=8,
            n_gnn_layers=1,
            n_temporal_layers=1,
            node_embed_dim=4,
            verbose=False,
        )
        assert model.is_fitted
        seq = np.random.randn(3, 8, 5).astype(np.float32)
        p = model.predict_single(seq)
        assert 0.0 <= p <= 1.0

    def test_train_early_stopping(self) -> None:
        dfs, feat_cols = _make_multi_asset_dfs(n=200, n_features=5, n_assets=3)
        trainer = GNNTrainer()
        model = trainer.train(
            dfs=dfs,
            feature_cols=feat_cols,
            target_asset="BTC",
            lookback=8,
            n_epochs=100,
            patience=2,
            hidden_dim=8,
            n_gnn_layers=1,
            n_temporal_layers=1,
            node_embed_dim=4,
            verbose=False,
        )
        assert model.is_fitted

    def test_train_too_few_samples(self) -> None:
        dfs, feat_cols = _make_multi_asset_dfs(n=10, n_features=3, n_assets=2)
        trainer = GNNTrainer()
        with pytest.raises(ValueError, match="sequences"):
            trainer.train(
                dfs=dfs,
                feature_cols=feat_cols,
                target_asset="BTC",
                lookback=8,
                n_epochs=2,
                hidden_dim=8,
                n_gnn_layers=1,
                n_temporal_layers=1,
                node_embed_dim=4,
                verbose=False,
            )

    def test_save_and_reload_trained(self, tmp_path: Path) -> None:
        dfs, feat_cols = _make_multi_asset_dfs(n=100, n_features=5, n_assets=3)
        trainer = GNNTrainer()
        model = trainer.train(
            dfs=dfs,
            feature_cols=feat_cols,
            target_asset="BTC",
            lookback=8,
            n_epochs=3,
            hidden_dim=8,
            n_gnn_layers=1,
            n_temporal_layers=1,
            node_embed_dim=4,
            verbose=False,
        )
        model.save(str(tmp_path / "gnn"))
        loaded = GNNCryptoModel.load(str(tmp_path / "gnn"))
        assert loaded.is_fitted

        seq = np.random.randn(3, 8, 5).astype(np.float32)
        p1 = model.predict_single(seq)
        p2 = loaded.predict_single(seq)
        assert abs(p1 - p2) < 1e-5

    def test_train_with_learn_adjacency_false(self) -> None:
        dfs, feat_cols = _make_multi_asset_dfs(n=100, n_features=5, n_assets=3)
        trainer = GNNTrainer()
        model = trainer.train(
            dfs=dfs,
            feature_cols=feat_cols,
            target_asset="BTC",
            lookback=8,
            n_epochs=3,
            hidden_dim=8,
            n_gnn_layers=1,
            n_temporal_layers=1,
            node_embed_dim=4,
            learn_adjacency=False,
            verbose=False,
        )
        assert model.is_fitted
        assert model._net.node_embeddings is None

    def test_config_defaults_and_post_init(self) -> None:
        """GNNConfig __post_init__ fills asset_names from _DEFAULT_ASSETS."""
        config = GNNConfig(n_assets=5)
        assert len(config.asset_names) == 5
        assert config.asset_names[0] == "BTC"
        assert config.n_assets == 5

        # Empty asset_names triggers auto-fill
        config2 = GNNConfig(n_assets=3, asset_names=[])
        assert len(config2.asset_names) == 3
