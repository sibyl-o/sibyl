"""Tests for KAN model and trainer."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

# Skip the entire module if torch is not installed
torch = pytest.importorskip("torch")

from sibyl.domains.crypto.kan_model import (  # noqa: E402
    KANModel,
    _KANLinear,
    _KANNetwork,
)
from sibyl.domains.crypto.kan_trainer import KANTrainer  # noqa: E402

# -- _KANLinear tests ------------------------------------------------


class TestKANLinear:
    """Unit tests for the B-spline KAN layer."""

    def test_forward_shape(self) -> None:
        layer = _KANLinear(in_features=10, out_features=8, grid_size=5, spline_order=3)
        x = torch.randn(4, 10)
        out = layer(x)
        assert out.shape == (4, 8)

    def test_bspline_basis_shape(self) -> None:
        layer = _KANLinear(in_features=5, out_features=3, grid_size=5, spline_order=3)
        x = torch.randn(4, 5)
        bases = layer._b_spline_basis(x)
        # n_bases = grid_size + spline_order = 5 + 3 = 8
        assert bases.shape == (4, 5, 8)

    def test_output_range_bounded(self) -> None:
        """Output should be finite (no NaN/inf) for normal input."""
        layer = _KANLinear(in_features=5, out_features=3, grid_size=5, spline_order=3)
        x = torch.randn(8, 5)
        out = layer(x)
        assert torch.isfinite(out).all()

    def test_different_grid_sizes(self) -> None:
        """Different grid sizes should produce different n_bases."""
        for gs in [3, 5, 8]:
            layer = _KANLinear(in_features=4, out_features=2, grid_size=gs, spline_order=3)
            x = torch.randn(2, 4)
            out = layer(x)
            assert out.shape == (2, 2)
            assert layer.n_bases == gs + 3


# -- _KANNetwork tests -----------------------------------------------


class TestKANNetwork:
    """Unit tests for the raw nn.Module network."""

    def test_forward_shape(self) -> None:
        net = _KANNetwork(input_dim=10, lookback=12, grid_size=5, hidden_dims=[32, 16])
        x = torch.randn(4, 12, 10)
        out = net(x)
        assert out.shape == (4, 1)

    def test_output_range(self) -> None:
        net = _KANNetwork(input_dim=5, lookback=6, grid_size=3, hidden_dims=[16, 8])
        x = torch.randn(8, 6, 5)
        out = net(x)
        assert (out >= 0.0).all() and (out <= 1.0).all()

    def test_nan_handling(self) -> None:
        net = _KANNetwork(input_dim=5, lookback=6, grid_size=3, hidden_dims=[16, 8])
        x = torch.randn(2, 6, 5)
        x[0, 0, 0] = float("nan")
        x = torch.nan_to_num(x, nan=0.0)
        out = net(x)
        assert not torch.isnan(out).any()

    def test_deterministic_eval(self) -> None:
        net = _KANNetwork(input_dim=5, lookback=6, grid_size=3, hidden_dims=[16, 8])
        net.eval()
        x = torch.randn(2, 6, 5)
        with torch.no_grad():
            out1 = net(x).clone()
            out2 = net(x).clone()
        assert torch.allclose(out1, out2)

    def test_custom_hidden_dims(self) -> None:
        net = _KANNetwork(input_dim=5, lookback=6, hidden_dims=[128, 64, 32])
        x = torch.randn(2, 6, 5)
        out = net(x)
        assert out.shape == (2, 1)

    def test_parameter_count(self) -> None:
        net = _KANNetwork(
            input_dim=32,
            lookback=30,
            grid_size=5,
            hidden_dims=[64, 32],
        )
        n_params = sum(p.numel() for p in net.parameters())
        # KAN has more params than MLP due to spline coefficients
        assert 10_000 < n_params < 10_000_000


# -- KANModel tests ---------------------------------------------------


class TestKANModel:
    def test_not_fitted_raises(self) -> None:
        model = KANModel(input_dim=5, lookback=6, grid_size=3)
        assert not model.is_fitted
        with pytest.raises(RuntimeError, match="not.*trained"):
            model.predict_proba(np.zeros((6, 5)))

    def test_predict_single(self) -> None:
        model = KANModel(input_dim=5, lookback=6, grid_size=3, hidden_dims=[16, 8])
        model._fitted = True
        seq = np.random.randn(6, 5).astype(np.float32)
        p = model.predict_single(seq)
        assert isinstance(p, float)
        assert 0.0 <= p <= 1.0

    def test_predict_proba_single_sample(self) -> None:
        model = KANModel(input_dim=5, lookback=6, grid_size=3, hidden_dims=[16, 8])
        model._fitted = True
        seq = np.random.randn(6, 5).astype(np.float32)
        p = model.predict_proba(seq)
        assert isinstance(p, float)

    def test_predict_proba_batch(self) -> None:
        model = KANModel(input_dim=5, lookback=6, grid_size=3, hidden_dims=[16, 8])
        model._fitted = True
        batch = np.random.randn(8, 6, 5).astype(np.float32)
        probs = model.predict_proba(batch)
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (8,)
        assert all(0.0 <= p <= 1.0 for p in probs)

    def test_save_and_load(self, tmp_path: Path) -> None:
        model = KANModel(input_dim=5, lookback=6, grid_size=3, hidden_dims=[16, 8])
        model._fitted = True

        save_dir = tmp_path / "kan"
        model.save(str(save_dir))

        assert (save_dir / "kan.pt").exists()
        assert (save_dir / "config.json").exists()

        loaded = KANModel.load(str(save_dir))
        assert loaded.is_fitted
        assert loaded.input_dim == 5
        assert loaded.lookback == 6
        assert loaded.grid_size == 3

        # Same predictions
        seq = np.random.randn(6, 5).astype(np.float32)
        p1 = model.predict_single(seq)
        p2 = loaded.predict_single(seq)
        assert abs(p1 - p2) < 1e-5

    def test_config_json_contents(self, tmp_path: Path) -> None:
        model = KANModel(input_dim=10, lookback=12, grid_size=5)
        model._fitted = True
        model.save(str(tmp_path / "model"))

        meta = json.loads((tmp_path / "model" / "config.json").read_text())
        assert meta["input_dim"] == 10
        assert meta["lookback"] == 12
        assert meta["grid_size"] == 5
        assert meta["spline_order"] == 3
        assert meta["fitted"] is True

    def test_not_fitted_flag(self) -> None:
        model = KANModel(input_dim=5, lookback=6, grid_size=3)
        assert not model.is_fitted
        model._fitted = True
        assert model.is_fitted


# -- KANTrainer tests -------------------------------------------------


def _make_df(n: int = 200, n_features: int = 5) -> tuple[pd.DataFrame, list[str]]:
    """Create a synthetic time-sorted DataFrame for training."""
    rng = np.random.RandomState(42)
    feature_cols = [f"feat_{i}" for i in range(n_features)]
    data = {col: rng.randn(n).astype(np.float32) for col in feature_cols}
    data["label"] = (rng.rand(n) > 0.5).astype(np.float32)
    data["as_of"] = pd.date_range("2024-01-01", periods=n, freq="h")
    return pd.DataFrame(data), feature_cols


class TestKANTrainer:
    def test_train_returns_fitted_model(self) -> None:
        df, feat_cols = _make_df(n=100, n_features=5)
        trainer = KANTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=3,
            patience=2,
            grid_size=3,
            hidden_dims=[16, 8],
        )
        assert model.is_fitted

    def test_train_predict_cycle(self) -> None:
        df, feat_cols = _make_df(n=100, n_features=5)
        trainer = KANTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=3,
            patience=2,
            grid_size=3,
            hidden_dims=[16, 8],
        )
        seq = np.random.randn(8, 5).astype(np.float32)
        p = model.predict_single(seq)
        assert 0.0 <= p <= 1.0

    def test_early_stopping(self) -> None:
        df, feat_cols = _make_df(n=200, n_features=5)
        trainer = KANTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=100,
            patience=2,
            grid_size=3,
            hidden_dims=[16, 8],
        )
        assert model.is_fitted

    def test_build_sequences_shape(self) -> None:
        df, feat_cols = _make_df(n=50, n_features=3)
        X, y = KANTrainer._build_sequences(df, feat_cols, "label", lookback=10)
        assert X.shape == (40, 10, 3)
        assert y.shape == (40,)

    def test_build_sequences_short_df(self) -> None:
        df, feat_cols = _make_df(n=5, n_features=3)
        X, y = KANTrainer._build_sequences(df, feat_cols, "label", lookback=10)
        assert X.shape[0] == 0

    def test_nan_handling(self) -> None:
        df, feat_cols = _make_df(n=100, n_features=5)
        # Inject NaN values
        df.iloc[10, 0] = float("nan")
        df.iloc[20, 1] = float("nan")
        trainer = KANTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=3,
            grid_size=3,
            hidden_dims=[16, 8],
        )
        assert model.is_fitted

    def test_custom_hidden_dims(self) -> None:
        df, feat_cols = _make_df(n=100, n_features=5)
        trainer = KANTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=2,
            hidden_dims=[32, 16, 8],
            grid_size=3,
        )
        assert model.is_fitted
        assert model.hidden_dims == [32, 16, 8]

    def test_min_sequences_error(self) -> None:
        df, feat_cols = _make_df(n=12, n_features=3)
        trainer = KANTrainer()
        with pytest.raises(ValueError, match="sequences"):
            trainer.train(
                df=df,
                feature_cols=feat_cols,
                lookback=10,
                n_epochs=2,
            )

    def test_val_frac_respected(self) -> None:
        """Large val_frac should still train (just fewer train sequences)."""
        df, feat_cols = _make_df(n=100, n_features=5)
        trainer = KANTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=2,
            val_frac=0.5,
            grid_size=3,
            hidden_dims=[16, 8],
        )
        assert model.is_fitted
