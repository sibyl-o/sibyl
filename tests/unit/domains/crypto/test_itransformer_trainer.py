"""Tests for iTransformer trainer."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

# Skip the entire module if torch is not installed
torch = pytest.importorskip("torch")

from sibyl.domains.crypto.itransformer_model import ITransformerModel, _ITransformerNetwork
from sibyl.domains.crypto.itransformer_trainer import ITransformerTrainer


# -- _ITransformerNetwork tests -----------------------------------------------


class TestITransformerNetwork:
    """Unit tests for the raw nn.Module network."""

    def test_forward_shape(self) -> None:
        net = _ITransformerNetwork(input_dim=10, lookback=8, d_model=16, n_heads=2, n_layers=1)
        x = torch.randn(4, 8, 10)
        out = net(x)
        assert out.shape == (4, 1)

    def test_output_range(self) -> None:
        net = _ITransformerNetwork(input_dim=5, lookback=4, d_model=8, n_heads=2, n_layers=1)
        x = torch.randn(8, 4, 5)
        out = net(x)
        assert (out >= 0.0).all() and (out <= 1.0).all()

    def test_variable_sequence_length_short(self) -> None:
        """Short sequences are padded to lookback."""
        net = _ITransformerNetwork(input_dim=5, lookback=10, d_model=8, n_heads=2, n_layers=1)
        x_short = torch.randn(2, 3, 5)
        out = net(x_short)
        assert out.shape == (2, 1)

    def test_variable_sequence_length_long(self) -> None:
        """Long sequences are truncated to lookback."""
        net = _ITransformerNetwork(input_dim=5, lookback=4, d_model=8, n_heads=2, n_layers=1)
        x_long = torch.randn(2, 20, 5)
        out = net(x_long)
        assert out.shape == (2, 1)

    def test_deterministic_eval(self) -> None:
        net = _ITransformerNetwork(input_dim=5, lookback=4, d_model=8, n_heads=2, n_layers=1)
        net.eval()
        x = torch.randn(2, 4, 5)
        with torch.no_grad():
            out1 = net(x).clone()
            out2 = net(x).clone()
        assert torch.allclose(out1, out2)


# -- ITransformerModel tests -------------------------------------------


class TestITransformerModel:
    def test_not_fitted_raises(self) -> None:
        model = ITransformerModel(input_dim=5, lookback=6)
        assert not model.is_fitted
        with pytest.raises(RuntimeError, match="not trained"):
            model.predict_proba(np.zeros((6, 5)))

    def test_predict_single_returns_float_in_range(self) -> None:
        model = ITransformerModel(
            input_dim=5, lookback=6, d_model=8, n_heads=2, n_layers=1
        )
        model._fitted = True
        seq = np.random.randn(6, 5).astype(np.float32)
        p = model.predict_single(seq)
        assert isinstance(p, float)
        assert 0.0 <= p <= 1.0

    def test_predict_proba_batch_returns_ndarray(self) -> None:
        model = ITransformerModel(
            input_dim=5, lookback=6, d_model=8, n_heads=2, n_layers=1
        )
        model._fitted = True
        batch = np.random.randn(8, 6, 5).astype(np.float32)
        probs = model.predict_proba(batch)
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (8,)
        assert all(0.0 <= p <= 1.0 for p in probs)

    def test_save_and_load(self, tmp_path: Path) -> None:
        model = ITransformerModel(
            input_dim=5, lookback=6, d_model=16, n_heads=2, n_layers=1
        )
        model._fitted = True

        save_dir = tmp_path / "itransformer"
        model.save(str(save_dir))

        assert (save_dir / "itransformer_model.pt").exists()
        assert (save_dir / "config.json").exists()

        loaded = ITransformerModel.load(str(save_dir))
        assert loaded.is_fitted
        assert loaded.input_dim == 5
        assert loaded.lookback == 6

        # Same predictions
        seq = np.random.randn(6, 5).astype(np.float32)
        p1 = model.predict_single(seq)
        p2 = loaded.predict_single(seq)
        assert abs(p1 - p2) < 1e-5

    def test_config_json_contents(self, tmp_path: Path) -> None:
        model = ITransformerModel(input_dim=10, lookback=8)
        model._fitted = True
        model.save(str(tmp_path / "model"))

        meta = json.loads((tmp_path / "model" / "config.json").read_text())
        assert meta["input_dim"] == 10
        assert meta["lookback"] == 8
        assert meta["d_model"] == 64  # default
        assert meta["fitted"] is True


# -- ITransformerTrainer tests ------------------------------------------------


def _make_df(n: int = 200, n_features: int = 5) -> tuple[pd.DataFrame, list[str]]:
    """Create a synthetic time-sorted DataFrame for training."""
    rng = np.random.RandomState(42)
    feature_cols = [f"feat_{i}" for i in range(n_features)]
    data = {col: rng.randn(n).astype(np.float32) for col in feature_cols}
    data["label"] = (rng.rand(n) > 0.5).astype(np.float32)
    data["as_of"] = pd.date_range("2024-01-01", periods=n, freq="h")
    return pd.DataFrame(data), feature_cols


class TestITransformerTrainer:
    def test_train_and_predict(self) -> None:
        df, feat_cols = _make_df(n=100, n_features=5)
        trainer = ITransformerTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=3,
            patience=2,
            d_model=8,
            n_heads=2,
            n_layers=1,
        )
        assert model.is_fitted
        seq = np.random.randn(8, 5).astype(np.float32)
        p = model.predict_single(seq)
        assert 0.0 <= p <= 1.0

    def test_train_early_stopping(self) -> None:
        df, feat_cols = _make_df(n=200, n_features=5)
        trainer = ITransformerTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=100,
            patience=2,
            d_model=8,
            n_heads=2,
            n_layers=1,
        )
        assert model.is_fitted

    def test_train_too_few_samples(self) -> None:
        df, feat_cols = _make_df(n=5, n_features=3)
        trainer = ITransformerTrainer()
        with pytest.raises(ValueError, match="sequences"):
            trainer.train(
                df=df,
                feature_cols=feat_cols,
                lookback=4,
                n_epochs=2,
            )

    def test_build_sequences(self) -> None:
        df, feat_cols = _make_df(n=50, n_features=3)
        X, y = ITransformerTrainer._build_sequences(df, feat_cols, "label", lookback=10)
        assert X.shape == (40, 10, 3)
        assert y.shape == (40,)

    def test_build_sequences_too_short(self) -> None:
        df, feat_cols = _make_df(n=5, n_features=3)
        X, y = ITransformerTrainer._build_sequences(df, feat_cols, "label", lookback=10)
        assert X.shape[0] == 0

    def test_save_and_reload_trained(self, tmp_path: Path) -> None:
        df, feat_cols = _make_df(n=100, n_features=5)
        trainer = ITransformerTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=3,
            d_model=8,
            n_heads=2,
            n_layers=1,
        )
        model.save(str(tmp_path / "itf"))
        loaded = ITransformerModel.load(str(tmp_path / "itf"))
        assert loaded.is_fitted

        seq = np.random.randn(8, 5).astype(np.float32)
        p1 = model.predict_single(seq)
        p2 = loaded.predict_single(seq)
        assert abs(p1 - p2) < 1e-5

    def test_train_with_nans(self) -> None:
        df, feat_cols = _make_df(n=100, n_features=5)
        # Inject some NaN values
        df.iloc[10, 0] = float("nan")
        df.iloc[20, 1] = float("nan")
        trainer = ITransformerTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=3,
            d_model=8,
            n_heads=2,
            n_layers=1,
        )
        assert model.is_fitted
