"""Tests for WaveNet model and trainer."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

# Skip the entire module if torch is not installed
torch = pytest.importorskip("torch")

from sibyl.domains.crypto.wavenet_model import (  # noqa: E402
    WaveNetConfig,
    WaveNetCryptoModel,
    _WaveNetNetwork,
)
from sibyl.domains.crypto.wavenet_trainer import WaveNetTrainer  # noqa: E402

# -- Helpers ---------------------------------------------------------------


def _make_df(
    n: int = 200,
    n_features: int = 5,
) -> tuple[pd.DataFrame, list[str]]:
    """Create a synthetic time-sorted DataFrame for training."""
    rng = np.random.RandomState(42)
    feature_cols = [f"feat_{i}" for i in range(n_features)]
    data = {col: rng.randn(n).astype(np.float32) for col in feature_cols}
    data["label"] = (rng.rand(n) > 0.5).astype(np.float32)
    data["as_of"] = pd.date_range("2024-01-01", periods=n, freq="h")
    return pd.DataFrame(data), feature_cols


# -- _WaveNetNetwork tests ------------------------------------------------


class TestWaveNetNetwork:
    """Unit tests for the raw nn.Module network."""

    def test_forward_shape(self) -> None:
        config = WaveNetConfig(
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
        )
        net = _WaveNetNetwork(input_dim=5, config=config)
        x = torch.randn(4, 8, 5)  # (B, L, F)
        out = net(x)
        assert out.shape == (4, 1)

    def test_output_range(self) -> None:
        config = WaveNetConfig(
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
        )
        net = _WaveNetNetwork(input_dim=5, config=config)
        x = torch.randn(8, 6, 5)
        out = net(x)
        assert (out >= 0.0).all() and (out <= 1.0).all()

    def test_deterministic_eval(self) -> None:
        config = WaveNetConfig(
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
        )
        net = _WaveNetNetwork(input_dim=5, config=config)
        net.eval()
        x = torch.randn(2, 6, 5)
        with torch.no_grad():
            out1 = net(x).clone()
            out2 = net(x).clone()
        assert torch.allclose(out1, out2)


# -- WaveNetCryptoModel tests --------------------------------------------


class TestWaveNetCryptoModel:
    def test_not_fitted_raises(self) -> None:
        model = WaveNetCryptoModel(input_dim=5)
        assert not model.is_fitted
        with pytest.raises(RuntimeError, match="not been trained"):
            model.predict_proba(np.zeros((6, 5)))

    def test_predict_single_returns_float(self) -> None:
        config = WaveNetConfig(
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
            lookback=6,
        )
        model = WaveNetCryptoModel(input_dim=5, config=config)
        model._fitted = True
        seq = np.random.randn(6, 5).astype(np.float32)
        p = model.predict_single(seq)
        assert isinstance(p, float)
        assert 0.0 <= p <= 1.0

    def test_predict_proba_batch_shape(self) -> None:
        config = WaveNetConfig(
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
            lookback=6,
        )
        model = WaveNetCryptoModel(input_dim=5, config=config)
        model._fitted = True
        batch = np.random.randn(8, 6, 5).astype(np.float32)
        probs = model.predict_proba(batch)
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (8,)
        assert all(0.0 <= p <= 1.0 for p in probs)

    def test_save_and_load(self, tmp_path: Path) -> None:
        config = WaveNetConfig(
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
            lookback=6,
        )
        model = WaveNetCryptoModel(input_dim=5, config=config)
        model._fitted = True

        save_dir = tmp_path / "wavenet"
        model.save(str(save_dir))

        assert (save_dir / "wavenet.pt").exists()
        assert (save_dir / "config.json").exists()

        loaded = WaveNetCryptoModel.load(str(save_dir))
        assert loaded.is_fitted
        assert loaded.input_dim == 5

        # Same predictions
        seq = np.random.randn(6, 5).astype(np.float32)
        p1 = model.predict_single(seq)
        p2 = loaded.predict_single(seq)
        assert abs(p1 - p2) < 1e-5

    def test_config_json_contents(self, tmp_path: Path) -> None:
        config = WaveNetConfig(
            residual_channels=16,
            skip_channels=16,
            n_blocks=2,
            n_layers=3,
            lookback=10,
        )
        model = WaveNetCryptoModel(input_dim=10, config=config)
        model._fitted = True
        model.save(str(tmp_path / "model"))

        meta = json.loads((tmp_path / "model" / "config.json").read_text())
        assert meta["input_dim"] == 10
        assert meta["lookback"] == 10
        assert meta["residual_channels"] == 16
        assert meta["skip_channels"] == 16
        assert meta["n_blocks"] == 2
        assert meta["n_layers"] == 3
        assert meta["fitted"] is True


# -- WaveNetTrainer tests -------------------------------------------------


class TestWaveNetTrainer:
    def test_train_and_predict(self) -> None:
        df, feat_cols = _make_df(n=100, n_features=5)
        trainer = WaveNetTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=3,
            patience=2,
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
        )
        assert model.is_fitted
        seq = np.random.randn(8, 5).astype(np.float32)
        p = model.predict_single(seq)
        assert 0.0 <= p <= 1.0

    def test_train_early_stopping(self) -> None:
        df, feat_cols = _make_df(n=200, n_features=5)
        trainer = WaveNetTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=100,
            patience=2,
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
        )
        assert model.is_fitted

    def test_train_too_few_samples(self) -> None:
        df, feat_cols = _make_df(n=5, n_features=3)
        trainer = WaveNetTrainer()
        with pytest.raises(ValueError, match="sequences"):
            trainer.train(
                df=df,
                feature_cols=feat_cols,
                lookback=4,
                n_epochs=2,
            )

    def test_build_sequences_correct_shapes(self) -> None:
        df, feat_cols = _make_df(n=50, n_features=3)
        X, y = WaveNetTrainer._build_sequences(df, feat_cols, "label", lookback=10)
        assert X.shape == (40, 10, 3)
        assert y.shape == (40,)

    def test_build_sequences_too_short(self) -> None:
        df, feat_cols = _make_df(n=5, n_features=3)
        X, y = WaveNetTrainer._build_sequences(df, feat_cols, "label", lookback=10)
        assert X.shape[0] == 0

    def test_save_and_reload_trained(self, tmp_path: Path) -> None:
        df, feat_cols = _make_df(n=100, n_features=5)
        trainer = WaveNetTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=3,
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
        )
        model.save(str(tmp_path / "wavenet"))
        loaded = WaveNetCryptoModel.load(str(tmp_path / "wavenet"))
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
        trainer = WaveNetTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=3,
            residual_channels=8,
            skip_channels=8,
            n_blocks=1,
            n_layers=2,
        )
        assert model.is_fitted
