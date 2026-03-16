"""Tests for Diffusion trainer."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

# Skip the entire module if torch is not installed
torch = pytest.importorskip("torch")

from sibyl.domains.crypto.diffusion_model import DiffusionConfig, DiffusionForecaster  # noqa: E402
from sibyl.domains.crypto.diffusion_trainer import DiffusionTrainer  # noqa: E402

# -- DiffusionForecaster model tests -----------------------------------------


class TestDiffusionForecasterModel:
    """Tests for the DiffusionForecaster wrapper via trainer pattern."""

    def test_not_fitted_raises(self) -> None:
        config = DiffusionConfig(
            lookback=10,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
            n_inference_steps=5,
            n_samples=3,
        )
        model = DiffusionForecaster(input_dim=5, config=config)
        assert not model.is_fitted
        with pytest.raises(RuntimeError, match="not been trained"):
            model.predict_proba(np.zeros((10, 5)))

    def test_config_defaults(self) -> None:
        cfg = DiffusionConfig()
        assert cfg.lookback == 30
        assert cfg.hidden_dim == 64
        assert cfg.n_gru_layers == 2
        assert cfg.n_diffusion_steps == 100
        assert cfg.n_inference_steps == 50
        assert cfg.n_samples == 100
        assert cfg.beta_start == 0.0001
        assert cfg.beta_end == 0.02
        assert cfg.dropout == 0.1

    def test_predict_single_returns_float(self) -> None:
        config = DiffusionConfig(
            lookback=10,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
            n_inference_steps=5,
            n_samples=3,
            n_epochs=2,
            batch_size=4,
        )
        model = DiffusionForecaster(input_dim=5, config=config)
        X = np.random.randn(20, 10, 5).astype(np.float32)
        y = np.random.rand(20).astype(np.float32)
        model.fit(X, y)
        p = model.predict_single(X[0])
        assert isinstance(p, float)
        assert 0.0 <= p <= 1.0

    def test_predict_proba_batch_shape(self) -> None:
        config = DiffusionConfig(
            lookback=10,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
            n_inference_steps=5,
            n_samples=3,
            n_epochs=2,
            batch_size=4,
        )
        model = DiffusionForecaster(input_dim=5, config=config)
        X = np.random.randn(20, 10, 5).astype(np.float32)
        y = np.random.rand(20).astype(np.float32)
        model.fit(X, y)
        probs = model.predict_proba(X[:6])
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (6,)
        assert (probs >= 0.0).all() and (probs <= 1.0).all()

    def test_fit_method_works(self) -> None:
        """Lower-level fit() method trains the model."""
        config = DiffusionConfig(
            lookback=10,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
            n_inference_steps=5,
            n_samples=3,
            n_epochs=2,
            batch_size=4,
        )
        model = DiffusionForecaster(input_dim=5, config=config)
        X = np.random.randn(20, 10, 5).astype(np.float32)
        y = np.random.rand(20).astype(np.float32)
        losses = model.fit(X, y)
        assert model.is_fitted
        assert len(losses) == 2
        assert all(isinstance(lo, float) for lo in losses)

    def test_predictions_in_valid_range(self) -> None:
        """All predictions from a trained model are in [0, 1]."""
        config = DiffusionConfig(
            lookback=10,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
            n_inference_steps=5,
            n_samples=5,
            n_epochs=3,
            batch_size=8,
        )
        model = DiffusionForecaster(input_dim=5, config=config)
        X = np.random.randn(30, 10, 5).astype(np.float32)
        y = np.random.rand(30).astype(np.float32)
        model.fit(X, y)

        # Test single predictions
        for i in range(5):
            p = model.predict_single(X[i])
            assert 0.0 <= p <= 1.0, f"Prediction {p} out of range for sample {i}"

        # Test batch predictions
        probs = model.predict_proba(X[:10])
        assert (probs >= 0.0).all() and (probs <= 1.0).all()


# -- DiffusionTrainer tests --------------------------------------------------


def _make_df(n: int = 200, n_features: int = 5) -> tuple[pd.DataFrame, list[str]]:
    """Create a synthetic time-sorted DataFrame for training."""
    rng = np.random.RandomState(42)
    feature_cols = [f"feat_{i}" for i in range(n_features)]
    data = {col: rng.randn(n).astype(np.float32) for col in feature_cols}
    data["label"] = (rng.rand(n) > 0.5).astype(np.float32)
    data["as_of"] = pd.date_range("2024-01-01", periods=n, freq="h")
    return pd.DataFrame(data), feature_cols


class TestDiffusionTrainer:
    def test_train_and_predict(self) -> None:
        df, feat_cols = _make_df(n=100, n_features=5)
        trainer = DiffusionTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=10,
            n_epochs=3,
            patience=10,
            batch_size=8,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
            n_inference_steps=5,
            n_samples=3,
            verbose=False,
        )
        assert model.is_fitted
        seq = np.random.randn(10, 5).astype(np.float32)
        p = model.predict_single(seq)
        assert 0.0 <= p <= 1.0

    def test_train_early_stopping(self) -> None:
        df, feat_cols = _make_df(n=200, n_features=5)
        trainer = DiffusionTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=10,
            n_epochs=100,
            patience=2,
            batch_size=8,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
            n_inference_steps=5,
            n_samples=3,
            verbose=False,
        )
        assert model.is_fitted

    def test_train_too_few_samples(self) -> None:
        df, feat_cols = _make_df(n=5, n_features=3)
        trainer = DiffusionTrainer()
        with pytest.raises(ValueError, match="sequences"):
            trainer.train(
                df=df,
                feature_cols=feat_cols,
                lookback=4,
                n_epochs=2,
                hidden_dim=16,
                n_gru_layers=1,
                n_diffusion_steps=10,
                n_inference_steps=5,
                n_samples=3,
                verbose=False,
            )

    def test_build_sequences(self) -> None:
        df, feat_cols = _make_df(n=50, n_features=3)
        X, y = DiffusionTrainer._build_sequences(df, feat_cols, "label", lookback=10)
        assert X.shape == (40, 10, 3)
        assert y.shape == (40,)

    def test_build_sequences_too_short(self) -> None:
        df, feat_cols = _make_df(n=5, n_features=3)
        X, y = DiffusionTrainer._build_sequences(df, feat_cols, "label", lookback=10)
        assert X.shape[0] == 0

    def test_save_and_reload_trained(self, tmp_path: Path) -> None:
        df, feat_cols = _make_df(n=100, n_features=5)
        trainer = DiffusionTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=10,
            n_epochs=3,
            patience=10,
            batch_size=8,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
            n_inference_steps=5,
            n_samples=3,
            verbose=False,
        )
        model.save(str(tmp_path / "diffusion"))
        loaded = DiffusionForecaster.load(str(tmp_path / "diffusion"))
        assert loaded.is_fitted
        assert loaded.input_dim == 5
        assert loaded.config.hidden_dim == 16

        # Deterministic check: set same seed for sampling
        seq = np.random.randn(10, 5).astype(np.float32)
        torch.manual_seed(99)
        p1 = model.predict_single(seq)
        torch.manual_seed(99)
        p2 = loaded.predict_single(seq)
        assert abs(p1 - p2) < 1e-5

    def test_train_with_nans(self) -> None:
        df, feat_cols = _make_df(n=100, n_features=5)
        # Inject some NaN values
        df.iloc[10, 0] = float("nan")
        df.iloc[20, 1] = float("nan")
        trainer = DiffusionTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=10,
            n_epochs=3,
            patience=10,
            batch_size=8,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
            n_inference_steps=5,
            n_samples=3,
            verbose=False,
        )
        assert model.is_fitted
