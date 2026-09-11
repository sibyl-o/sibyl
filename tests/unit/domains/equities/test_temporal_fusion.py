"""Tests for EquitiesTFTModel — Temporal Fusion Transformer for equities."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from sibyl.domains.equities.temporal_fusion import EquitiesTFTConfig

# ---------------------------------------------------------------------------
# Config tests (no torch required)
# ---------------------------------------------------------------------------


class TestEquitiesTFTConfig:
    """Test config defaults and overrides."""

    def test_defaults(self) -> None:
        cfg = EquitiesTFTConfig()
        assert cfg.static_dim == 11
        assert cfg.temporal_dim == 20
        assert cfg.hidden_dim == 64
        assert cfg.n_heads == 4
        assert cfg.n_temporal_layers == 2
        assert cfg.dropout == 0.1
        assert cfg.learning_rate == 1e-3
        assert cfg.n_epochs == 50
        assert cfg.seq_length == 60
        assert cfg.batch_size == 64
        assert cfg.patience == 8

    def test_custom_values(self) -> None:
        cfg = EquitiesTFTConfig(static_dim=5, temporal_dim=10, hidden_dim=32)
        assert cfg.static_dim == 5
        assert cfg.temporal_dim == 10
        assert cfg.hidden_dim == 32

    def test_frozen(self) -> None:
        cfg = EquitiesTFTConfig()
        with pytest.raises(AttributeError):
            cfg.static_dim = 99  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Torch-dependent tests
# ---------------------------------------------------------------------------

torch = pytest.importorskip("torch")

from sibyl.domains.equities.temporal_fusion import (  # noqa: E402
    EquitiesTFTModel,
    _GatedResidualNetwork,
    _TemporalFusionNetwork,
)


def _make_data(
    n: int = 40,
    static_dim: int = 11,
    temporal_dim: int = 20,
    seq_length: int = 10,
    *,
    rng: np.random.Generator | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Helper: create random (static, temporal, labels) arrays."""
    rng = rng or np.random.default_rng(42)
    static = rng.standard_normal((n, static_dim)).astype(np.float32)
    temporal = rng.standard_normal((n, seq_length, temporal_dim)).astype(np.float32)
    labels = rng.integers(0, 2, size=n).astype(np.float32)
    return static, temporal, labels


# -- GatedResidualNetwork ---------------------------------------------------


class TestGatedResidualNetwork:
    """Unit tests for the _GatedResidualNetwork building block."""

    def test_forward_shape(self) -> None:
        grn = _GatedResidualNetwork(8, 16, 8, dropout=0.0)
        x = torch.randn(4, 8)
        out = grn(x)
        assert out.shape == (4, 8)

    def test_forward_shape_different_output(self) -> None:
        grn = _GatedResidualNetwork(8, 16, 12, dropout=0.0)
        x = torch.randn(4, 8)
        out = grn(x)
        assert out.shape == (4, 12)

    def test_forward_with_context(self) -> None:
        grn = _GatedResidualNetwork(8, 16, 8, dropout=0.0, context_dim=4)
        x = torch.randn(4, 8)
        ctx = torch.randn(4, 4)
        out = grn(x, context=ctx)
        assert out.shape == (4, 8)

    def test_forward_3d_input(self) -> None:
        """Batch + sequence dimension."""
        grn = _GatedResidualNetwork(8, 16, 8, dropout=0.0)
        x = torch.randn(4, 10, 8)
        out = grn(x)
        assert out.shape == (4, 10, 8)

    def test_skip_connection_identity(self) -> None:
        """When input_dim == output_dim, skip linear is None."""
        grn = _GatedResidualNetwork(8, 16, 8)
        assert grn.skip is None

    def test_skip_connection_projection(self) -> None:
        """When input_dim != output_dim, a skip projection is created."""
        grn = _GatedResidualNetwork(8, 16, 12)
        assert grn.skip is not None


# -- TemporalFusionNetwork --------------------------------------------------


class TestTemporalFusionNetwork:
    """Unit tests for the _TemporalFusionNetwork."""

    def test_forward_shape(self) -> None:
        net = _TemporalFusionNetwork(
            static_dim=11,
            temporal_dim=20,
            hidden_dim=32,
            n_heads=4,
            n_temporal_layers=1,
            dropout=0.0,
        )
        s = torch.randn(4, 11)
        t = torch.randn(4, 10, 20)
        out = net(s, t)
        assert out.shape == (4, 1)

    def test_attention_weights_shape(self) -> None:
        net = _TemporalFusionNetwork(
            static_dim=5,
            temporal_dim=8,
            hidden_dim=16,
            n_heads=2,
            n_temporal_layers=1,
            dropout=0.0,
        )
        s = torch.randn(3, 5)
        t = torch.randn(3, 7, 8)
        w = net.get_attention_weights(s, t)
        assert w.shape == (3, 2, 7, 7)

    def test_output_range(self) -> None:
        """Output should be in [0, 1] (sigmoid head)."""
        net = _TemporalFusionNetwork(
            static_dim=5,
            temporal_dim=8,
            hidden_dim=16,
            n_heads=2,
            n_temporal_layers=1,
            dropout=0.0,
        )
        net.eval()
        s = torch.randn(10, 5)
        t = torch.randn(10, 7, 8)
        with torch.no_grad():
            out = net(s, t)
        assert (out >= 0).all()
        assert (out <= 1).all()


# -- EquitiesTFTModel -------------------------------------------------------


class TestEquitiesTFTModel:
    """Integration tests for the public EquitiesTFTModel wrapper."""

    @pytest.fixture()
    def small_config(self) -> EquitiesTFTConfig:
        return EquitiesTFTConfig(
            static_dim=5,
            temporal_dim=8,
            hidden_dim=16,
            n_heads=2,
            n_temporal_layers=1,
            dropout=0.0,
            n_epochs=3,
            seq_length=10,
            batch_size=16,
            patience=50,
        )

    def test_creation(self, small_config: EquitiesTFTConfig) -> None:
        model = EquitiesTFTModel(config=small_config)
        assert not model.is_fitted
        assert model.config is small_config

    def test_default_creation(self) -> None:
        model = EquitiesTFTModel()
        assert model.config.static_dim == 11
        assert not model.is_fitted

    def test_predict_before_fit_raises(self, small_config: EquitiesTFTConfig) -> None:
        model = EquitiesTFTModel(config=small_config)
        s, t, _ = _make_data(5, static_dim=5, temporal_dim=8, seq_length=10)
        with pytest.raises(RuntimeError, match="has not been trained"):
            model.predict_proba(s, t)

    def test_attention_before_fit_raises(self, small_config: EquitiesTFTConfig) -> None:
        model = EquitiesTFTModel(config=small_config)
        s, t, _ = _make_data(5, static_dim=5, temporal_dim=8, seq_length=10)
        with pytest.raises(RuntimeError, match="has not been trained"):
            model.attention_weights(s, t)

    def test_fit_returns_loss_history(self, small_config: EquitiesTFTConfig) -> None:
        s, t, y = _make_data(40, static_dim=5, temporal_dim=8, seq_length=10)
        model = EquitiesTFTModel(config=small_config)
        history = model.fit(s, t, y)
        assert "train_loss" in history
        assert "val_loss" in history
        assert len(history["train_loss"]) == 3  # n_epochs=3
        assert len(history["val_loss"]) == 3
        assert model.is_fitted

    def test_predict_proba_shape(self, small_config: EquitiesTFTConfig) -> None:
        s, t, y = _make_data(40, static_dim=5, temporal_dim=8, seq_length=10)
        model = EquitiesTFTModel(config=small_config)
        model.fit(s, t, y)
        probs = model.predict_proba(s, t)
        assert probs.shape == (40,)

    def test_predict_proba_range(self, small_config: EquitiesTFTConfig) -> None:
        s, t, y = _make_data(40, static_dim=5, temporal_dim=8, seq_length=10)
        model = EquitiesTFTModel(config=small_config)
        model.fit(s, t, y)
        probs = model.predict_proba(s, t)
        assert np.all(probs >= 0.0)
        assert np.all(probs <= 1.0)

    def test_predict_proba_single_sample(self, small_config: EquitiesTFTConfig) -> None:
        """Single sample: static (D,), temporal (L, T) -> (1,) array."""
        s, t, y = _make_data(40, static_dim=5, temporal_dim=8, seq_length=10)
        model = EquitiesTFTModel(config=small_config)
        model.fit(s, t, y)
        probs = model.predict_proba(s[0], t[0])
        assert probs.shape == (1,)

    def test_attention_weights_shape(self, small_config: EquitiesTFTConfig) -> None:
        s, t, y = _make_data(40, static_dim=5, temporal_dim=8, seq_length=10)
        model = EquitiesTFTModel(config=small_config)
        model.fit(s, t, y)
        w = model.attention_weights(s[:5], t[:5])
        assert w.shape == (5, 2, 10, 10)  # (N, n_heads, L, L)

    def test_attention_weights_single_sample(
        self,
        small_config: EquitiesTFTConfig,
    ) -> None:
        s, t, y = _make_data(40, static_dim=5, temporal_dim=8, seq_length=10)
        model = EquitiesTFTModel(config=small_config)
        model.fit(s, t, y)
        w = model.attention_weights(s[0], t[0])
        assert w.shape == (1, 2, 10, 10)

    def test_save_load_roundtrip(
        self,
        small_config: EquitiesTFTConfig,
        tmp_path: Path,
    ) -> None:
        s, t, y = _make_data(40, static_dim=5, temporal_dim=8, seq_length=10)
        model = EquitiesTFTModel(config=small_config)
        model.fit(s, t, y)

        save_dir = str(tmp_path / "tft_model")
        model.save(save_dir)

        # Verify saved files exist
        assert (tmp_path / "tft_model" / "equities_tft.pt").exists()
        assert (tmp_path / "tft_model" / "config.json").exists()

        # Load and compare predictions
        loaded = EquitiesTFTModel.load(save_dir)
        assert loaded.is_fitted
        assert loaded.config.static_dim == 5
        assert loaded.config.temporal_dim == 8

        p1 = model.predict_proba(s[:5], t[:5])
        p2 = loaded.predict_proba(s[:5], t[:5])
        np.testing.assert_allclose(p1, p2, atol=1e-6)

    def test_save_config_json_contents(
        self,
        small_config: EquitiesTFTConfig,
        tmp_path: Path,
    ) -> None:
        model = EquitiesTFTModel(config=small_config)
        s, t, y = _make_data(40, static_dim=5, temporal_dim=8, seq_length=10)
        model.fit(s, t, y)
        model.save(str(tmp_path / "m"))
        meta = json.loads((tmp_path / "m" / "config.json").read_text())
        assert meta["static_dim"] == 5
        assert meta["temporal_dim"] == 8
        assert meta["fitted"] is True

    def test_fit_with_nan_features(self, small_config: EquitiesTFTConfig) -> None:
        """NaN values in features should be replaced with 0."""
        s, t, y = _make_data(40, static_dim=5, temporal_dim=8, seq_length=10)
        s[0, 0] = np.nan
        t[1, 2, 3] = np.nan
        model = EquitiesTFTModel(config=small_config)
        history = model.fit(s, t, y)
        # Should not raise and loss values should be finite
        assert all(np.isfinite(v) for v in history["train_loss"])
        assert all(np.isfinite(v) for v in history["val_loss"])

    def test_different_dims(self) -> None:
        """Model works with non-default static/temporal dims."""
        cfg = EquitiesTFTConfig(
            static_dim=3,
            temporal_dim=6,
            hidden_dim=16,
            n_heads=2,
            n_temporal_layers=1,
            n_epochs=2,
            seq_length=5,
            batch_size=8,
            patience=50,
        )
        model = EquitiesTFTModel(config=cfg)
        s, t, y = _make_data(20, static_dim=3, temporal_dim=6, seq_length=5)
        history = model.fit(s, t, y)
        assert model.is_fitted
        assert len(history["train_loss"]) == 2

    def test_early_stopping(self) -> None:
        """With patience=1 and large enough data, training may stop early."""
        cfg = EquitiesTFTConfig(
            static_dim=3,
            temporal_dim=6,
            hidden_dim=8,
            n_heads=2,
            n_temporal_layers=1,
            n_epochs=100,  # high limit
            seq_length=5,
            batch_size=8,
            patience=1,  # very aggressive
        )
        model = EquitiesTFTModel(config=cfg)
        s, t, y = _make_data(40, static_dim=3, temporal_dim=6, seq_length=5)
        history = model.fit(s, t, y)
        # Should stop before 100 epochs with patience=1
        assert len(history["train_loss"]) < 100

    def test_single_sample_fit(self, small_config: EquitiesTFTConfig) -> None:
        """Degenerate case: only 1 sample (val gets 1 sample too)."""
        s, t, y = _make_data(2, static_dim=5, temporal_dim=8, seq_length=10)
        model = EquitiesTFTModel(config=small_config)
        history = model.fit(s, t, y)
        assert model.is_fitted
        assert len(history["train_loss"]) > 0


class TestEquitiesTFTCheckpointIntegrity:
    """CKPT-FU-2: weights-hash commit-marker checks for the atomic save()/load()."""

    def _make_model(self) -> EquitiesTFTModel:
        cfg = EquitiesTFTConfig(
            static_dim=5, temporal_dim=8, hidden_dim=16, n_heads=2, n_temporal_layers=1
        )
        model = EquitiesTFTModel(config=cfg)
        model._fitted = True
        return model

    def test_save_load_records_matching_hash(self, tmp_path: Path) -> None:
        import hashlib

        model = self._make_model()
        save_dir = tmp_path / "tft_model"
        model.save(str(save_dir))

        config = json.loads((save_dir / "config.json").read_text())
        assert "weights_sha256" in config

        actual = hashlib.sha256((save_dir / "equities_tft.pt").read_bytes()).hexdigest()
        assert config["weights_sha256"] == actual

        loaded = EquitiesTFTModel.load(str(save_dir))
        assert loaded.is_fitted

    def test_torn_pair_raises_checkpoint_integrity_error(self, tmp_path: Path) -> None:
        from sibyl.atomic_io import CheckpointIntegrityError

        model = self._make_model()
        other = self._make_model()

        save_dir = tmp_path / "tft_model"
        model.save(str(save_dir))
        other_dir = tmp_path / "tft_model_other"
        other.save(str(other_dir))

        (save_dir / "equities_tft.pt").write_bytes((other_dir / "equities_tft.pt").read_bytes())

        with pytest.raises(CheckpointIntegrityError):
            EquitiesTFTModel.load(str(save_dir))

    def test_legacy_artifact_without_hash_still_loads(self, tmp_path: Path) -> None:
        model = self._make_model()
        save_dir = tmp_path / "tft_model"
        model.save(str(save_dir))

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["weights_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = EquitiesTFTModel.load(str(save_dir))
        assert loaded.is_fitted
