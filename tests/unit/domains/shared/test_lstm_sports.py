"""Tests for LSTM sports momentum model."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

try:
    import torch  # noqa: F401

    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

pytestmark = pytest.mark.skipif(not HAS_TORCH, reason="torch not installed")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def rng():
    return np.random.default_rng(42)


@pytest.fixture
def synth_sequences(rng):
    """Synthetic (N, seq_len, input_dim) sequences with binary labels."""
    n, seq_len, dim = 100, 10, 20
    X = rng.standard_normal((n, seq_len, dim)).astype(np.float32)
    y = rng.integers(0, 2, size=n).astype(np.float32)
    return X, y


@pytest.fixture
def games_df(rng):
    """DataFrame of game-by-game stats for two teams."""
    rows = []
    for team in ["A", "B"]:
        for i in range(25):
            row = {"team_id": team, "win": rng.integers(0, 2)}
            for f in range(5):
                row[f"feat_{f}"] = float(rng.standard_normal())
            rows.append(row)
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------


class TestLSTMSportsConfig:
    def test_defaults(self):
        from sibyl.domains.shared.lstm_sports import LSTMSportsConfig

        cfg = LSTMSportsConfig()
        assert cfg.input_dim == 20
        assert cfg.hidden_dim == 64
        assert cfg.n_layers == 2
        assert cfg.dropout == 0.2
        assert cfg.seq_length == 10
        assert cfg.learning_rate == 1e-3
        assert cfg.n_epochs == 50
        assert cfg.bidirectional is False

    def test_custom(self):
        from sibyl.domains.shared.lstm_sports import LSTMSportsConfig

        cfg = LSTMSportsConfig(input_dim=15, hidden_dim=32, bidirectional=True)
        assert cfg.input_dim == 15
        assert cfg.hidden_dim == 32
        assert cfg.bidirectional is True

    def test_frozen(self):
        from sibyl.domains.shared.lstm_sports import LSTMSportsConfig

        cfg = LSTMSportsConfig()
        with pytest.raises(AttributeError):
            cfg.input_dim = 5  # type: ignore[misc]

    def test_roundtrip_dict(self):
        from sibyl.domains.shared.lstm_sports import LSTMSportsConfig

        cfg = LSTMSportsConfig(hidden_dim=128, bidirectional=True)
        d = cfg.to_dict()
        cfg2 = LSTMSportsConfig.from_dict(d)
        assert cfg == cfg2

    def test_from_dict_ignores_extra_keys(self):
        from sibyl.domains.shared.lstm_sports import LSTMSportsConfig

        d = {"input_dim": 10, "extra_key": "ignored"}
        cfg = LSTMSportsConfig.from_dict(d)
        assert cfg.input_dim == 10


# ---------------------------------------------------------------------------
# Model creation
# ---------------------------------------------------------------------------


class TestModelCreation:
    def test_init_default(self):
        from sibyl.domains.shared.lstm_sports import LSTMSportsModel

        model = LSTMSportsModel()
        assert not model.is_fitted
        assert model.config.input_dim == 20

    def test_init_custom_config(self):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        cfg = LSTMSportsConfig(input_dim=8, hidden_dim=16)
        model = LSTMSportsModel(cfg)
        assert model.config.input_dim == 8
        assert model.config.hidden_dim == 16

    def test_check_torch_succeeds(self):
        from sibyl.domains.shared.lstm_sports import _check_torch

        _check_torch()  # Should not raise


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------


class TestFit:
    def test_fit_returns_history(self, synth_sequences):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        X, y = synth_sequences
        cfg = LSTMSportsConfig(input_dim=20, n_epochs=3)
        model = LSTMSportsModel(cfg)
        history = model.fit(X, y, random_state=42)

        assert "train_loss" in history
        assert "val_loss" in history
        assert len(history["train_loss"]) > 0
        assert len(history["val_loss"]) > 0
        assert model.is_fitted

    def test_fit_loss_decreases(self, synth_sequences):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        X, y = synth_sequences
        cfg = LSTMSportsConfig(input_dim=20, n_epochs=20)
        model = LSTMSportsModel(cfg)
        history = model.fit(X, y, random_state=42, patience=100)
        # Train loss should generally decrease over 20 epochs
        assert history["train_loss"][-1] <= history["train_loss"][0] + 0.1

    def test_fit_empty_sequences(self):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        cfg = LSTMSportsConfig(input_dim=5, n_epochs=3)
        model = LSTMSportsModel(cfg)
        X = np.empty((0, 10, 5), dtype=np.float32)
        y = np.empty((0,), dtype=np.float32)
        history = model.fit(X, y)
        assert history["train_loss"] == []
        assert history["val_loss"] == []

    def test_deterministic_with_seed(self, synth_sequences):
        """Two runs with the same seed should produce similar loss curves."""
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        X, y = synth_sequences
        cfg = LSTMSportsConfig(input_dim=20, n_epochs=3)

        torch.manual_seed(99)
        m1 = LSTMSportsModel(cfg)
        h1 = m1.fit(X, y, random_state=99)

        torch.manual_seed(99)
        m2 = LSTMSportsModel(cfg)
        h2 = m2.fit(X, y, random_state=99)

        np.testing.assert_allclose(h1["train_loss"], h2["train_loss"], atol=1e-4)


# ---------------------------------------------------------------------------
# Inference
# ---------------------------------------------------------------------------


class TestPredict:
    def test_predict_proba_shape_and_range(self, synth_sequences):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        X, y = synth_sequences
        cfg = LSTMSportsConfig(input_dim=20, n_epochs=3)
        model = LSTMSportsModel(cfg)
        model.fit(X, y, random_state=42)

        probs = model.predict_proba(X)
        assert probs.shape == (len(X),)
        assert np.all(probs >= 0.0)
        assert np.all(probs <= 1.0)

    def test_predict_single_scalar(self, synth_sequences):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        X, y = synth_sequences
        cfg = LSTMSportsConfig(input_dim=20, n_epochs=3)
        model = LSTMSportsModel(cfg)
        model.fit(X, y, random_state=42)

        p = model.predict_single(X[0])
        assert isinstance(p, float)
        assert 0.0 <= p <= 1.0

    def test_predict_proba_empty(self):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        cfg = LSTMSportsConfig(input_dim=5, n_epochs=3)
        model = LSTMSportsModel(cfg)
        X = np.empty((0, 10, 5), dtype=np.float32)
        probs = model.predict_proba(X)
        assert len(probs) == 0

    def test_predict_single_feature(self, rng):
        """Model works with a single input feature."""
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        cfg = LSTMSportsConfig(input_dim=1, n_epochs=3, seq_length=5)
        model = LSTMSportsModel(cfg)
        X = rng.standard_normal((30, 5, 1)).astype(np.float32)
        y = rng.integers(0, 2, size=30).astype(np.float32)
        model.fit(X, y, random_state=42)

        probs = model.predict_proba(X)
        assert probs.shape == (30,)

    def test_single_sequence(self, rng):
        """Model handles batch size of 1."""
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        cfg = LSTMSportsConfig(input_dim=5, n_epochs=3, seq_length=5)
        model = LSTMSportsModel(cfg)
        X = rng.standard_normal((10, 5, 5)).astype(np.float32)
        y = rng.integers(0, 2, size=10).astype(np.float32)
        model.fit(X, y, random_state=42)

        probs = model.predict_proba(X[:1])
        assert probs.shape == (1,)


# ---------------------------------------------------------------------------
# Hidden state extraction
# ---------------------------------------------------------------------------


class TestExtractHidden:
    def test_hidden_shape_unidirectional(self, synth_sequences):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        X, y = synth_sequences
        cfg = LSTMSportsConfig(input_dim=20, hidden_dim=64, n_epochs=3)
        model = LSTMSportsModel(cfg)
        model.fit(X, y, random_state=42)

        hidden = model.extract_hidden(X)
        assert hidden.shape == (len(X), 64)

    def test_hidden_shape_bidirectional(self, synth_sequences):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        X, y = synth_sequences
        cfg = LSTMSportsConfig(input_dim=20, hidden_dim=64, n_epochs=3, bidirectional=True)
        model = LSTMSportsModel(cfg)
        model.fit(X, y, random_state=42)

        hidden = model.extract_hidden(X)
        # Bidirectional doubles the hidden dim
        assert hidden.shape == (len(X), 128)

    def test_hidden_empty(self):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        cfg = LSTMSportsConfig(input_dim=5, hidden_dim=32)
        model = LSTMSportsModel(cfg)
        X = np.empty((0, 10, 5), dtype=np.float32)
        hidden = model.extract_hidden(X)
        assert hidden.shape == (0, 32)

    def test_hidden_finite(self, synth_sequences):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        X, y = synth_sequences
        cfg = LSTMSportsConfig(input_dim=20, n_epochs=3)
        model = LSTMSportsModel(cfg)
        model.fit(X, y, random_state=42)

        hidden = model.extract_hidden(X)
        assert np.all(np.isfinite(hidden))


# ---------------------------------------------------------------------------
# prepare_sequences
# ---------------------------------------------------------------------------


class TestPrepareSequences:
    def test_shapes(self, games_df):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        feat_cols = [f"feat_{i}" for i in range(5)]
        cfg = LSTMSportsConfig(input_dim=5, seq_length=5)
        model = LSTMSportsModel(cfg)

        seqs, labels = model.prepare_sequences(games_df, feat_cols)
        assert seqs.ndim == 3
        assert seqs.shape[1] == 5  # seq_length
        assert seqs.shape[2] == 5  # n_features
        assert labels.shape == (seqs.shape[0],)
        # 2 teams * (25 - 5) = 40 sequences
        assert seqs.shape[0] == 40

    def test_short_history(self, rng):
        """Teams with fewer games than seq_length produce no sequences."""
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        df = pd.DataFrame(
            {
                "team_id": ["A"] * 3,
                "win": [1, 0, 1],
                "f1": rng.standard_normal(3),
            }
        )
        cfg = LSTMSportsConfig(input_dim=1, seq_length=5)
        model = LSTMSportsModel(cfg)
        seqs, labels = model.prepare_sequences(df, ["f1"])
        assert len(seqs) == 0
        assert len(labels) == 0

    def test_custom_seq_length(self, games_df):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        feat_cols = [f"feat_{i}" for i in range(5)]
        cfg = LSTMSportsConfig(input_dim=5, seq_length=10)
        model = LSTMSportsModel(cfg)

        # Override seq_length via parameter
        seqs, labels = model.prepare_sequences(games_df, feat_cols, seq_length=3)
        assert seqs.shape[1] == 3
        # 2 teams * (25 - 3) = 44 sequences
        assert seqs.shape[0] == 44

    def test_labels_binary(self, games_df):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        feat_cols = [f"feat_{i}" for i in range(5)]
        cfg = LSTMSportsConfig(input_dim=5, seq_length=5)
        model = LSTMSportsModel(cfg)
        _, labels = model.prepare_sequences(games_df, feat_cols)
        assert set(np.unique(labels)).issubset({0, 1})


# ---------------------------------------------------------------------------
# Multi-layer
# ---------------------------------------------------------------------------


class TestLayers:
    def test_single_layer(self, synth_sequences):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        X, y = synth_sequences
        cfg = LSTMSportsConfig(input_dim=20, n_layers=1, n_epochs=3)
        model = LSTMSportsModel(cfg)
        history = model.fit(X, y, random_state=42)
        assert len(history["train_loss"]) > 0

    def test_three_layers(self, synth_sequences):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        X, y = synth_sequences
        cfg = LSTMSportsConfig(input_dim=20, n_layers=3, n_epochs=3)
        model = LSTMSportsModel(cfg)
        history = model.fit(X, y, random_state=42)
        assert len(history["train_loss"]) > 0


# ---------------------------------------------------------------------------
# Save / load
# ---------------------------------------------------------------------------


class TestSaveLoad:
    def test_roundtrip(self, synth_sequences, tmp_path):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        X, y = synth_sequences
        cfg = LSTMSportsConfig(input_dim=20, hidden_dim=32, n_epochs=3)
        model = LSTMSportsModel(cfg)
        model.fit(X, y, random_state=42)

        save_dir = tmp_path / "lstm_sports_test"
        model.save(str(save_dir))

        loaded = LSTMSportsModel.load(str(save_dir))
        assert loaded.is_fitted
        assert loaded.config.hidden_dim == 32
        assert loaded.config.input_dim == 20

        # Predictions should match
        p_orig = model.predict_proba(X[:5])
        p_loaded = loaded.predict_proba(X[:5])
        np.testing.assert_allclose(p_orig, p_loaded, atol=1e-6)

    def test_save_creates_files(self, synth_sequences, tmp_path):
        from sibyl.domains.shared.lstm_sports import (
            LSTMSportsConfig,
            LSTMSportsModel,
        )

        X, y = synth_sequences
        cfg = LSTMSportsConfig(input_dim=20, n_epochs=3)
        model = LSTMSportsModel(cfg)
        model.fit(X, y, random_state=42)

        save_dir = tmp_path / "lstm_save"
        model.save(str(save_dir))

        assert (save_dir / "lstm_sports.pt").exists()
        assert (save_dir / "config.json").exists()

        meta = json.loads((save_dir / "config.json").read_text())
        assert meta["input_dim"] == 20
        assert meta["fitted"] is True


@pytest.mark.skipif(not HAS_TORCH, reason="torch required")
class TestLSTMSportsCheckpointIntegrity:
    """CKPT-FU-2: weights-hash commit-marker checks for the atomic save()/load()."""

    def _make_model(self):
        from sibyl.domains.shared.lstm_sports import LSTMSportsConfig, LSTMSportsModel

        model = LSTMSportsModel(LSTMSportsConfig(input_dim=8, hidden_dim=16))
        model._fitted = True
        return model

    def test_save_load_records_matching_hash(self, tmp_path) -> None:
        import hashlib

        from sibyl.domains.shared.lstm_sports import LSTMSportsModel

        model = self._make_model()
        save_dir = tmp_path / "lstm_sports"
        model.save(str(save_dir))

        config = json.loads((save_dir / "config.json").read_text())
        assert "weights_sha256" in config

        actual = hashlib.sha256((save_dir / "lstm_sports.pt").read_bytes()).hexdigest()
        assert config["weights_sha256"] == actual

        loaded = LSTMSportsModel.load(str(save_dir))
        assert loaded.is_fitted

    def test_torn_pair_raises_checkpoint_integrity_error(self, tmp_path) -> None:
        from sibyl.atomic_io import CheckpointIntegrityError
        from sibyl.domains.shared.lstm_sports import LSTMSportsModel

        model = self._make_model()
        other = self._make_model()

        save_dir = tmp_path / "lstm_sports"
        model.save(str(save_dir))
        other_dir = tmp_path / "lstm_sports_other"
        other.save(str(other_dir))

        (save_dir / "lstm_sports.pt").write_bytes((other_dir / "lstm_sports.pt").read_bytes())

        with pytest.raises(CheckpointIntegrityError):
            LSTMSportsModel.load(str(save_dir))

    def test_legacy_artifact_without_hash_still_loads(self, tmp_path) -> None:
        from sibyl.domains.shared.lstm_sports import LSTMSportsModel

        model = self._make_model()
        save_dir = tmp_path / "lstm_sports"
        model.save(str(save_dir))

        config_path = save_dir / "config.json"
        config = json.loads(config_path.read_text())
        del config["weights_sha256"]
        config_path.write_text(json.dumps(config, indent=2))

        loaded = LSTMSportsModel.load(str(save_dir))
        assert loaded.is_fitted
