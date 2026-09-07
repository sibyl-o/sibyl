"""Tests for GNN matchup model (cross-asset and team network graphs)."""

from __future__ import annotations

import json

import numpy as np
import pytest

try:
    import torch  # noqa: F401

    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

try:
    import pandas as pd

    HAS_PANDAS = True
except ImportError:
    HAS_PANDAS = False


# ---------------------------------------------------------------------------
# Config tests (no torch needed)
# ---------------------------------------------------------------------------


class TestGNNMatchupConfig:
    """Tests for GNNMatchupConfig dataclass."""

    def test_defaults(self):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupConfig

        cfg = GNNMatchupConfig()
        assert cfg.hidden_dim == 64
        assert cfg.n_layers == 3
        assert cfg.n_heads == 4
        assert cfg.dropout == 0.1
        assert cfg.graph_type == "correlation"
        assert cfg.correlation_threshold == 0.3
        assert cfg.learning_rate == 1e-3
        assert cfg.n_epochs == 50

    def test_custom_values(self):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupConfig

        cfg = GNNMatchupConfig(
            hidden_dim=128,
            n_layers=5,
            n_heads=8,
            dropout=0.2,
            graph_type="matchup",
            correlation_threshold=0.5,
            learning_rate=5e-4,
            n_epochs=100,
        )
        assert cfg.hidden_dim == 128
        assert cfg.n_layers == 5
        assert cfg.n_heads == 8
        assert cfg.graph_type == "matchup"

    def test_frozen(self):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupConfig

        cfg = GNNMatchupConfig()
        with pytest.raises(AttributeError):
            cfg.hidden_dim = 128  # type: ignore[misc]


class TestCheckTorch:
    """Tests for _check_torch guard."""

    def test_check_torch_available(self):
        """When torch IS available, _check_torch should not raise."""
        if not HAS_TORCH:
            pytest.skip("torch not installed")
        from sibyl.domains.shared.gnn_matchup import _check_torch

        _check_torch()  # Should not raise


# ---------------------------------------------------------------------------
# Torch-dependent tests
# ---------------------------------------------------------------------------

pytestmark_torch = pytest.mark.skipif(not HAS_TORCH, reason="torch not installed")


@pytest.fixture
def rng():
    return np.random.default_rng(42)


@pytest.fixture
def synthetic_graph(rng):
    """Synthetic node features, edges, and labels for 20 nodes."""
    n_nodes = 20
    n_features = 8
    node_features = rng.standard_normal((n_nodes, n_features)).astype(np.float32)
    labels = rng.integers(0, 2, size=n_nodes).astype(np.float32)

    # Create some edges (random subset of pairs)
    src, tgt = [], []
    for i in range(n_nodes):
        for j in range(i + 1, n_nodes):
            if rng.random() < 0.3:
                src.extend([i, j])
                tgt.extend([j, i])
    edge_index = np.array([src, tgt], dtype=np.int64)

    return node_features, edge_index, labels


@pytest.fixture
def returns_data(rng):
    """Synthetic returns for 5 assets over 100 time steps."""
    n_time = 100
    n_assets = 5
    returns = rng.standard_normal((n_time, n_assets)).astype(np.float32)
    # Make assets 0 and 1 highly correlated
    returns[:, 1] = returns[:, 0] * 0.9 + rng.standard_normal(n_time).astype(np.float32) * 0.1
    return returns


@pytest.fixture
def matchup_df():
    """Synthetic matchup history DataFrame."""
    if not HAS_PANDAS:
        pytest.skip("pandas not installed")
    data = {
        "home_team": ["NYY", "BOS", "NYY", "LAD", "BOS", "LAD"],
        "away_team": ["BOS", "NYY", "LAD", "NYY", "LAD", "BOS"],
        "game_date": [
            "2025-04-01",
            "2025-04-15",
            "2025-05-01",
            "2025-05-15",
            "2025-06-01",
            "2025-06-15",
        ],
    }
    return pd.DataFrame(data)


@pytestmark_torch
class TestGNNMatchupModelCreation:
    """Tests for model initialisation."""

    def test_init_default(self):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        assert not model.is_fitted

    def test_init_custom_config(self):
        from sibyl.domains.shared.gnn_matchup import (
            GNNMatchupConfig,
            GNNMatchupModel,
        )

        cfg = GNNMatchupConfig(hidden_dim=32, n_layers=2)
        model = GNNMatchupModel(config=cfg)
        assert model.config.hidden_dim == 32
        assert model.config.n_layers == 2


@pytestmark_torch
class TestGATLayer:
    """Tests for the _GATLayer implementation."""

    def test_output_shape(self):
        from sibyl.domains.shared.gnn_matchup import _GATLayer

        layer = _GATLayer(in_dim=8, out_dim=16, n_heads=4, dropout=0.0)
        x = torch.randn(10, 8)
        # Some edges
        edge_index = torch.tensor([[0, 1, 2, 3], [1, 2, 3, 0]], dtype=torch.long)
        out = layer(x, edge_index)
        assert out.shape == (10, 16)

    def test_single_node(self):
        from sibyl.domains.shared.gnn_matchup import _GATLayer

        layer = _GATLayer(in_dim=4, out_dim=8, n_heads=2, dropout=0.0)
        x = torch.randn(1, 4)
        edge_index = torch.zeros((2, 0), dtype=torch.long)
        out = layer(x, edge_index)
        assert out.shape == (1, 8)

    def test_empty_edges(self):
        from sibyl.domains.shared.gnn_matchup import _GATLayer

        layer = _GATLayer(in_dim=4, out_dim=8, n_heads=2, dropout=0.0)
        x = torch.randn(5, 4)
        edge_index = torch.zeros((2, 0), dtype=torch.long)
        out = layer(x, edge_index)
        assert out.shape == (5, 8)

    def test_complete_graph(self):
        from sibyl.domains.shared.gnn_matchup import _GATLayer

        layer = _GATLayer(in_dim=4, out_dim=8, n_heads=2, dropout=0.0)
        n = 5
        x = torch.randn(n, 4)
        src, tgt = [], []
        for i in range(n):
            for j in range(n):
                if i != j:
                    src.append(i)
                    tgt.append(j)
        edge_index = torch.tensor([src, tgt], dtype=torch.long)
        out = layer(x, edge_index)
        assert out.shape == (n, 8)


@pytestmark_torch
class TestGNNEncoder:
    """Tests for the _GNNEncoder stack."""

    def test_output_shape(self):
        from sibyl.domains.shared.gnn_matchup import _GNNEncoder

        encoder = _GNNEncoder(input_dim=8, hidden_dim=16, n_layers=3, n_heads=4, dropout=0.0)
        x = torch.randn(10, 8)
        edge_index = torch.tensor([[0, 1, 2], [1, 2, 0]], dtype=torch.long)
        out = encoder(x, edge_index)
        assert out.shape == (10, 16)

    def test_preserves_node_count(self):
        from sibyl.domains.shared.gnn_matchup import _GNNEncoder

        encoder = _GNNEncoder(input_dim=4, hidden_dim=8, n_layers=2, n_heads=2, dropout=0.0)
        x = torch.randn(7, 4)
        edge_index = torch.tensor([[0, 1], [1, 0]], dtype=torch.long)
        out = encoder(x, edge_index)
        assert out.shape[0] == 7

    def test_single_layer(self):
        from sibyl.domains.shared.gnn_matchup import _GNNEncoder

        encoder = _GNNEncoder(input_dim=8, hidden_dim=16, n_layers=1, n_heads=2, dropout=0.0)
        x = torch.randn(5, 8)
        edge_index = torch.tensor([[0, 1], [1, 0]], dtype=torch.long)
        out = encoder(x, edge_index)
        assert out.shape == (5, 16)


@pytestmark_torch
class TestCorrelationGraph:
    """Tests for correlation-based graph construction."""

    def test_correlated_assets_connected(self, returns_data):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        edge_index, weights = model.build_graph(returns_data, method="correlation")

        # Assets 0 and 1 are highly correlated, should have edges
        edges = set(zip(edge_index[0].tolist(), edge_index[1].tolist()))
        assert (0, 1) in edges or (1, 0) in edges

    def test_high_threshold_fewer_edges(self, returns_data):
        from sibyl.domains.shared.gnn_matchup import (
            GNNMatchupConfig,
            GNNMatchupModel,
        )

        low = GNNMatchupModel(config=GNNMatchupConfig(correlation_threshold=0.1))
        high = GNNMatchupModel(config=GNNMatchupConfig(correlation_threshold=0.8))
        ei_low, _ = low.build_graph(returns_data, method="correlation")
        ei_high, _ = high.build_graph(returns_data, method="correlation")
        assert ei_high.shape[1] <= ei_low.shape[1]

    def test_edge_weights_positive(self, returns_data):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        _, weights = model.build_graph(returns_data, method="correlation")
        if len(weights) > 0:
            assert np.all(weights > 0)

    def test_build_correlation_graph_returns_tickers(self, returns_data):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        tickers = ["BTC", "ETH", "SOL", "BNB", "XRP"]
        edge_index, out_tickers = model.build_correlation_graph(returns_data, tickers)
        assert out_tickers == tickers
        assert edge_index.shape[0] == 2

    def test_constant_column_no_crash(self, rng):
        """Constant-valued columns produce NaN correlations -- handled gracefully."""
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        data = rng.standard_normal((50, 3)).astype(np.float32)
        data[:, 2] = 1.0  # constant column
        edge_index, weights = model.build_graph(data, method="correlation")
        assert edge_index.shape[0] == 2


@pytestmark_torch
class TestMatchupGraph:
    """Tests for matchup-based graph construction."""

    def test_build_matchup_graph(self, matchup_df):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        teams = ["NYY", "BOS", "LAD"]
        edge_index, out_teams = model.build_matchup_graph(teams, matchup_df)
        assert out_teams == teams
        assert edge_index.shape[0] == 2
        # All 3 teams played each other
        assert edge_index.shape[1] > 0

    def test_matchup_bidirectional(self, matchup_df):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        teams = ["NYY", "BOS", "LAD"]
        edge_index, _ = model.build_matchup_graph(teams, matchup_df)
        edges = set(zip(edge_index[0].tolist(), edge_index[1].tolist()))
        # If (0, 1) exists, (1, 0) should also exist (bidirectional)
        for s, t in list(edges):
            assert (t, s) in edges

    def test_matchup_unknown_team_ignored(self, matchup_df):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        # Only include 2 of 3 teams
        teams = ["NYY", "BOS"]
        edge_index, _ = model.build_matchup_graph(teams, matchup_df)
        # Should still have edges for NYY-BOS games
        assert edge_index.shape[1] > 0
        # No edge should reference index 2 (LAD not in list)
        assert np.all(edge_index < 2)

    def test_matchup_no_date_column(self):
        if not HAS_PANDAS:
            pytest.skip("pandas not installed")
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        df = pd.DataFrame({"home_team": ["A", "B"], "away_team": ["B", "A"]})
        edge_index, teams = model.build_matchup_graph(["A", "B"], df)
        assert edge_index.shape[1] > 0

    def test_matchup_empty_history(self):
        if not HAS_PANDAS:
            pytest.skip("pandas not installed")
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        df = pd.DataFrame({"home_team": [], "away_team": [], "game_date": []})
        edge_index, _ = model.build_matchup_graph(["A", "B"], df)
        assert edge_index.shape[1] == 0


@pytestmark_torch
class TestBuildGraph:
    """Tests for the build_graph dispatcher."""

    def test_invalid_method_raises(self, returns_data):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        with pytest.raises(ValueError, match="Unknown graph_type"):
            model.build_graph(returns_data, method="invalid")

    def test_matchup_method_raises(self, returns_data):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        with pytest.raises(ValueError, match="build_matchup_graph"):
            model.build_graph(returns_data, method="matchup")

    def test_custom_fully_connected(self, rng):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        data = rng.standard_normal((50, 4)).astype(np.float32)
        edge_index, weights = model.build_graph(data, method="custom")
        # 4 nodes, fully connected (no self-loops) = 4*3 = 12 edges
        assert edge_index.shape[1] == 12

    def test_correlation_1d_raises(self, rng):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        with pytest.raises(ValueError, match="2D"):
            model.build_graph(rng.standard_normal(10), method="correlation")


@pytestmark_torch
class TestFitAndPredict:
    """Tests for training and inference."""

    def test_fit_returns_losses(self, synthetic_graph):
        from sibyl.domains.shared.gnn_matchup import (
            GNNMatchupConfig,
            GNNMatchupModel,
        )

        node_features, edge_index, labels = synthetic_graph
        model = GNNMatchupModel(config=GNNMatchupConfig(n_epochs=5, hidden_dim=16, n_layers=2))
        history = model.fit(node_features, edge_index, labels)
        assert "train_loss" in history
        assert "val_loss" in history
        assert len(history["train_loss"]) > 0
        assert len(history["val_loss"]) > 0
        assert model.is_fitted

    def test_predict_proba_shape(self, synthetic_graph):
        from sibyl.domains.shared.gnn_matchup import (
            GNNMatchupConfig,
            GNNMatchupModel,
        )

        node_features, edge_index, labels = synthetic_graph
        model = GNNMatchupModel(config=GNNMatchupConfig(n_epochs=5, hidden_dim=16, n_layers=2))
        model.fit(node_features, edge_index, labels)
        probs = model.predict_proba(node_features, edge_index)
        assert probs.shape == (node_features.shape[0],)

    def test_predict_proba_range(self, synthetic_graph):
        from sibyl.domains.shared.gnn_matchup import (
            GNNMatchupConfig,
            GNNMatchupModel,
        )

        node_features, edge_index, labels = synthetic_graph
        model = GNNMatchupModel(config=GNNMatchupConfig(n_epochs=5, hidden_dim=16, n_layers=2))
        model.fit(node_features, edge_index, labels)
        probs = model.predict_proba(node_features, edge_index)
        assert np.all(probs >= 0.0)
        assert np.all(probs <= 1.0)

    def test_predict_before_fit_raises(self, synthetic_graph):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        node_features, edge_index, _ = synthetic_graph
        model = GNNMatchupModel()
        with pytest.raises(RuntimeError, match="not been trained"):
            model.predict_proba(node_features, edge_index)

    def test_fit_with_nan_features(self, synthetic_graph, rng):
        from sibyl.domains.shared.gnn_matchup import (
            GNNMatchupConfig,
            GNNMatchupModel,
        )

        node_features, edge_index, labels = synthetic_graph
        # Inject NaN
        node_features[3, 2] = np.nan
        node_features[7, 0] = np.nan
        model = GNNMatchupModel(config=GNNMatchupConfig(n_epochs=3, hidden_dim=16, n_layers=2))
        history = model.fit(node_features, edge_index, labels)
        assert len(history["train_loss"]) > 0

    def test_fit_empty_graph(self, rng):
        """Training with zero edges should still work."""
        from sibyl.domains.shared.gnn_matchup import (
            GNNMatchupConfig,
            GNNMatchupModel,
        )

        n_nodes = 10
        node_features = rng.standard_normal((n_nodes, 4)).astype(np.float32)
        edge_index = np.zeros((2, 0), dtype=np.int64)
        labels = rng.integers(0, 2, size=n_nodes).astype(np.float32)

        model = GNNMatchupModel(config=GNNMatchupConfig(n_epochs=3, hidden_dim=16, n_layers=2))
        model.fit(node_features, edge_index, labels)
        assert model.is_fitted
        probs = model.predict_proba(node_features, edge_index)
        assert probs.shape == (n_nodes,)

    def test_fit_disconnected_graph(self, rng):
        """Graph with two disconnected components."""
        from sibyl.domains.shared.gnn_matchup import (
            GNNMatchupConfig,
            GNNMatchupModel,
        )

        n_nodes = 10
        node_features = rng.standard_normal((n_nodes, 4)).astype(np.float32)
        # Two disconnected cliques: {0,1,2} and {5,6,7}
        src = [0, 1, 2, 0, 1, 2, 5, 6, 7, 5, 6, 7]
        tgt = [1, 2, 0, 2, 0, 1, 6, 7, 5, 7, 5, 6]
        edge_index = np.array([src, tgt], dtype=np.int64)
        labels = rng.integers(0, 2, size=n_nodes).astype(np.float32)

        model = GNNMatchupModel(config=GNNMatchupConfig(n_epochs=3, hidden_dim=16, n_layers=2))
        model.fit(node_features, edge_index, labels)
        assert model.is_fitted

    def test_early_stopping(self, synthetic_graph):
        """Early stopping should cap epochs."""
        from sibyl.domains.shared.gnn_matchup import (
            GNNMatchupConfig,
            GNNMatchupModel,
        )

        node_features, edge_index, labels = synthetic_graph
        model = GNNMatchupModel(config=GNNMatchupConfig(n_epochs=200, hidden_dim=16, n_layers=2))
        history = model.fit(node_features, edge_index, labels, patience=2)
        # Should stop well before 200 epochs
        assert len(history["train_loss"]) < 200


@pytestmark_torch
class TestSaveLoad:
    """Tests for model persistence."""

    def test_save_load_roundtrip(self, synthetic_graph, tmp_path):
        from sibyl.domains.shared.gnn_matchup import (
            GNNMatchupConfig,
            GNNMatchupModel,
        )

        node_features, edge_index, labels = synthetic_graph
        cfg = GNNMatchupConfig(n_epochs=3, hidden_dim=16, n_layers=2)
        model = GNNMatchupModel(config=cfg)
        model.fit(node_features, edge_index, labels)

        probs_before = model.predict_proba(node_features, edge_index)

        save_path = str(tmp_path / "gnn_matchup_test")
        model.save(save_path)

        # Verify files exist
        assert (tmp_path / "gnn_matchup_test" / "encoder.pt").exists()
        assert (tmp_path / "gnn_matchup_test" / "classifier.pt").exists()
        assert (tmp_path / "gnn_matchup_test" / "config.json").exists()

        # Load and compare
        loaded = GNNMatchupModel.load(save_path)
        assert loaded.is_fitted
        assert loaded.config.hidden_dim == 16
        assert loaded.config.n_layers == 2

        probs_after = loaded.predict_proba(node_features, edge_index)
        np.testing.assert_allclose(probs_before, probs_after, atol=1e-5)

    def test_save_unfitted_raises(self, tmp_path):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = GNNMatchupModel()
        with pytest.raises(RuntimeError, match="unfitted"):
            model.save(str(tmp_path / "unfitted"))

    def test_config_json_contents(self, synthetic_graph, tmp_path):
        from sibyl.domains.shared.gnn_matchup import (
            GNNMatchupConfig,
            GNNMatchupModel,
        )

        node_features, edge_index, labels = synthetic_graph
        cfg = GNNMatchupConfig(hidden_dim=32, n_layers=4, n_heads=8)
        model = GNNMatchupModel(config=cfg)
        model.fit(node_features, edge_index, labels)

        save_path = str(tmp_path / "cfg_test")
        model.save(save_path)

        meta = json.loads((tmp_path / "cfg_test" / "config.json").read_text())
        assert meta["hidden_dim"] == 32
        assert meta["n_layers"] == 4
        assert meta["n_heads"] == 8
        assert meta["fitted"] is True
        assert meta["input_dim"] == node_features.shape[1]


@pytestmark_torch
@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestGNNMatchupCheckpointIntegrity:
    """CKPT-FU-2: weights-hash commit-marker checks for the atomic save()/load().

    encoder.pt is the hash-verified PRIMARY paired with config.json;
    classifier.pt is an atomic-but-unverified RESIDUAL (see save()'s comment).
    """

    def _make_fitted_model(self, synthetic_graph):
        from sibyl.domains.shared.gnn_matchup import GNNMatchupConfig, GNNMatchupModel

        node_features, edge_index, labels = synthetic_graph
        model = GNNMatchupModel(config=GNNMatchupConfig(n_epochs=3, hidden_dim=16, n_layers=2))
        model.fit(node_features, edge_index, labels)
        return model

    def test_save_load_records_matching_hash(self, synthetic_graph, tmp_path) -> None:
        import hashlib

        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = self._make_fitted_model(synthetic_graph)
        save_dir = tmp_path / "gnn_matchup"
        model.save(str(save_dir))

        config = json.loads((save_dir / "config.json").read_text())
        assert "weights_sha256" in config

        actual = hashlib.sha256((save_dir / "encoder.pt").read_bytes()).hexdigest()
        assert config["weights_sha256"] == actual

        loaded = GNNMatchupModel.load(str(save_dir))
        assert loaded.is_fitted

    def test_torn_pair_raises_checkpoint_integrity_error(self, synthetic_graph, tmp_path) -> None:
        from sibyl.atomic_io import CheckpointIntegrityError
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = self._make_fitted_model(synthetic_graph)
        other = self._make_fitted_model(synthetic_graph)

        save_dir = tmp_path / "gnn_matchup"
        model.save(str(save_dir))
        other_dir = tmp_path / "gnn_matchup_other"
        other.save(str(other_dir))

        # Tear the PRIMARY (encoder.pt) — the one hash-verified by config.json.
        (save_dir / "encoder.pt").write_bytes((other_dir / "encoder.pt").read_bytes())

        with pytest.raises(CheckpointIntegrityError):
            GNNMatchupModel.load(str(save_dir))

    def test_legacy_artifact_without_hash_still_loads(self, synthetic_graph, tmp_path) -> None:
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = self._make_fitted_model(synthetic_graph)
        save_dir = tmp_path / "gnn_matchup"
        model.save(str(save_dir))

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["weights_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = GNNMatchupModel.load(str(save_dir))
        assert loaded.is_fitted

    def test_torn_residual_raises_checkpoint_integrity_error(
        self, synthetic_graph, tmp_path
    ) -> None:
        """Panel HIGH: a crash between the residual write and the pair commit
        must fail loud too, not just a torn PRIMARY.

        Corrupts the residual's bytes directly (flip the last byte) rather
        than swapping in a second independently-trained model's weights --
        fit() calls a hard-coded torch.manual_seed(42), so "train twice,
        hope they differ" is a no-op-tear trap here (confirmed: two fits on
        identical data can produce byte-identical classifier weights). A
        direct byte flip guarantees a hash mismatch with zero dependence on
        training determinism.
        """
        from sibyl.atomic_io import CheckpointIntegrityError
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = self._make_fitted_model(synthetic_graph)
        save_dir = tmp_path / "gnn_matchup"
        model.save(str(save_dir))

        residual_path = save_dir / "classifier.pt"
        original = residual_path.read_bytes()
        residual_path.write_bytes(original[:-1] + bytes([original[-1] ^ 0xFF]))

        with pytest.raises(CheckpointIntegrityError):
            GNNMatchupModel.load(str(save_dir))

    def test_legacy_residual_without_hash_still_loads(self, synthetic_graph, tmp_path) -> None:
        """Back-compat: an artifact saved before classifier_sha256 existed
        (but WITH weights_sha256 for the primary) still loads."""
        from sibyl.domains.shared.gnn_matchup import GNNMatchupModel

        model = self._make_fitted_model(synthetic_graph)
        save_dir = tmp_path / "gnn_matchup"
        model.save(str(save_dir))

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["classifier_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = GNNMatchupModel.load(str(save_dir))
        assert loaded.is_fitted
