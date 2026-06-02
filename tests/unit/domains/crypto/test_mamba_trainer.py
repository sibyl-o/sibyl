"""Tests for Mamba model and trainer."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

# Skip the entire module if torch is not installed
torch = pytest.importorskip("torch")

from sibyl.domains.crypto.mamba_model import (  # noqa: E402
    MambaCryptoModel,
    _MambaNetwork,
)
from sibyl.domains.crypto.mamba_trainer import MambaTrainer  # noqa: E402

# -- _MambaNetwork tests -----------------------------------------------


class TestMambaNetwork:
    """Unit tests for the raw nn.Module network."""

    def test_forward_shape(self) -> None:
        net = _MambaNetwork(input_dim=10, d_model=16, d_inner=32, d_state=8, n_layers=1)
        x = torch.randn(4, 8, 10)
        out = net(x)
        assert out.shape == (4, 1)

    def test_output_range(self) -> None:
        net = _MambaNetwork(input_dim=5, d_model=8, d_inner=16, d_state=8, n_layers=1)
        x = torch.randn(8, 6, 5)
        out = net(x)
        assert (out >= 0.0).all() and (out <= 1.0).all()

    def test_variable_sequence_length(self) -> None:
        """Mamba handles variable-length sequences natively."""
        net = _MambaNetwork(input_dim=5, d_model=8, d_inner=16, d_state=8, n_layers=1)
        x_short = torch.randn(2, 3, 5)
        x_long = torch.randn(2, 20, 5)
        out_short = net(x_short)
        out_long = net(x_long)
        assert out_short.shape == (2, 1)
        assert out_long.shape == (2, 1)

    def test_single_feature(self) -> None:
        net = _MambaNetwork(input_dim=1, d_model=8, d_inner=16, d_state=8, n_layers=1)
        x = torch.randn(2, 6, 1)
        out = net(x)
        assert out.shape == (2, 1)

    def test_nan_handling(self) -> None:
        net = _MambaNetwork(input_dim=5, d_model=8, d_inner=16, d_state=8, n_layers=1)
        x = torch.randn(2, 6, 5)
        x[0, 0, 0] = float("nan")
        x = torch.nan_to_num(x, nan=0.0)
        out = net(x)
        assert not torch.isnan(out).any()

    def test_deterministic_eval(self) -> None:
        net = _MambaNetwork(input_dim=5, d_model=8, d_inner=16, d_state=8, n_layers=1)
        net.eval()
        x = torch.randn(2, 6, 5)
        with torch.no_grad():
            out1 = net(x).clone()
            out2 = net(x).clone()
        assert torch.allclose(out1, out2)

    def test_parameter_count(self) -> None:
        net = _MambaNetwork(
            input_dim=32,
            d_model=64,
            d_inner=128,
            d_state=16,
            n_layers=4,
        )
        n_params = sum(p.numel() for p in net.parameters())
        assert 10_000 < n_params < 1_000_000


# -- MambaCryptoModel tests -------------------------------------------


class TestMambaCryptoModel:
    def test_not_fitted_raises(self) -> None:
        model = MambaCryptoModel(input_dim=5, lookback=6)
        assert not model.is_fitted
        with pytest.raises(RuntimeError, match="not.*trained"):
            model.predict_proba(np.zeros((6, 5)))

    def test_predict_single(self) -> None:
        model = MambaCryptoModel(
            input_dim=5, lookback=6, d_model=8, d_inner=16, d_state=8, n_layers=1
        )
        model._fitted = True
        seq = np.random.randn(6, 5).astype(np.float32)
        p = model.predict_single(seq)
        assert isinstance(p, float)
        assert 0.0 <= p <= 1.0

    def test_predict_proba_single_sample(self) -> None:
        model = MambaCryptoModel(
            input_dim=5, lookback=6, d_model=8, d_inner=16, d_state=8, n_layers=1
        )
        model._fitted = True
        seq = np.random.randn(6, 5).astype(np.float32)
        p = model.predict_proba(seq)
        assert isinstance(p, float)

    def test_predict_proba_batch(self) -> None:
        model = MambaCryptoModel(
            input_dim=5, lookback=6, d_model=8, d_inner=16, d_state=8, n_layers=1
        )
        model._fitted = True
        batch = np.random.randn(8, 6, 5).astype(np.float32)
        probs = model.predict_proba(batch)
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (8,)
        assert all(0.0 <= p <= 1.0 for p in probs)

    def test_predict_with_nans(self) -> None:
        model = MambaCryptoModel(
            input_dim=5, lookback=6, d_model=8, d_inner=16, d_state=8, n_layers=1
        )
        model._fitted = True
        seq = np.random.randn(6, 5).astype(np.float32)
        seq[0, 0] = float("nan")
        p = model.predict_single(seq)
        assert 0.0 <= p <= 1.0
        assert not np.isnan(p)

    def test_save_and_load(self, tmp_path: Path) -> None:
        model = MambaCryptoModel(
            input_dim=5, lookback=6, d_model=16, d_inner=32, d_state=8, n_layers=1
        )
        model._fitted = True

        save_dir = tmp_path / "mamba"
        model.save(str(save_dir))

        assert (save_dir / "mamba_model.pt").exists()
        assert (save_dir / "config.json").exists()

        loaded = MambaCryptoModel.load(str(save_dir))
        assert loaded.is_fitted
        assert loaded.input_dim == 5
        assert loaded.lookback == 6

        # Same predictions
        seq = np.random.randn(6, 5).astype(np.float32)
        p1 = model.predict_single(seq)
        p2 = loaded.predict_single(seq)
        assert abs(p1 - p2) < 1e-5

    def test_config_json_contents(self, tmp_path: Path) -> None:
        model = MambaCryptoModel(input_dim=10, lookback=8)
        model._fitted = True
        model.save(str(tmp_path / "model"))

        meta = json.loads((tmp_path / "model" / "config.json").read_text())
        assert meta["input_dim"] == 10
        assert meta["lookback"] == 8
        assert meta["d_model"] == 64  # default
        assert meta["d_inner"] == 128  # default
        assert meta["fitted"] is True


# -- MambaTrainer tests ------------------------------------------------


def _make_df(n: int = 200, n_features: int = 5) -> tuple[pd.DataFrame, list[str]]:
    """Create a synthetic time-sorted DataFrame for training."""
    rng = np.random.RandomState(42)
    feature_cols = [f"feat_{i}" for i in range(n_features)]
    data = {col: rng.randn(n).astype(np.float32) for col in feature_cols}
    data["label"] = (rng.rand(n) > 0.5).astype(np.float32)
    data["as_of"] = pd.date_range("2024-01-01", periods=n, freq="h")
    return pd.DataFrame(data), feature_cols


class TestMambaTrainer:
    def test_train_and_predict(self) -> None:
        df, feat_cols = _make_df(n=100, n_features=5)
        trainer = MambaTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=3,
            patience=2,
            d_model=8,
            d_inner=16,
            d_state=8,
            n_layers=1,
        )
        assert model.is_fitted
        seq = np.random.randn(8, 5).astype(np.float32)
        p = model.predict_single(seq)
        assert 0.0 <= p <= 1.0

    def test_train_early_stopping(self) -> None:
        df, feat_cols = _make_df(n=200, n_features=5)
        trainer = MambaTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=100,
            patience=2,
            d_model=8,
            d_inner=16,
            d_state=8,
            n_layers=1,
        )
        assert model.is_fitted

    def test_train_too_few_samples(self) -> None:
        df, feat_cols = _make_df(n=5, n_features=3)
        trainer = MambaTrainer()
        with pytest.raises(ValueError, match="sequences"):
            trainer.train(
                df=df,
                feature_cols=feat_cols,
                lookback=4,
                n_epochs=2,
            )

    def test_build_sequences(self) -> None:
        df, feat_cols = _make_df(n=50, n_features=3)
        X, y = MambaTrainer._build_sequences(df, feat_cols, "label", lookback=10)
        assert X.shape == (40, 10, 3)
        assert y.shape == (40,)

    def test_build_sequences_too_short(self) -> None:
        df, feat_cols = _make_df(n=5, n_features=3)
        X, y = MambaTrainer._build_sequences(df, feat_cols, "label", lookback=10)
        assert X.shape[0] == 0

    def test_save_and_reload_trained(self, tmp_path: Path) -> None:
        df, feat_cols = _make_df(n=100, n_features=5)
        trainer = MambaTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=3,
            d_model=8,
            d_inner=16,
            d_state=8,
            n_layers=1,
        )
        model.save(str(tmp_path / "mamba"))
        loaded = MambaCryptoModel.load(str(tmp_path / "mamba"))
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
        trainer = MambaTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=8,
            n_epochs=3,
            d_model=8,
            d_inner=16,
            d_state=8,
            n_layers=1,
        )
        assert model.is_fitted


def _make_large_scale_df(n: int = 240, n_features: int = 8):
    """Synthetic panel with wildly different feature scales — the bug trigger.

    Mixes price-like (~5e4), volume-like (~1e9), and return-like (~1e-2)
    features the way the real crypto panel does. Unnormalized, these saturate
    the Mamba SSM scan.
    """
    rng = np.random.RandomState(7)
    cols = [f"feat_{i}" for i in range(n_features)]
    data: dict[str, np.ndarray] = {}
    scales = [5e4, 1e9, 1e-2, 1e6, 1.0, 5e4, 1e-3, 1e8][:n_features]
    # Label weakly depends on a normalized combination so there IS learnable
    # signal once scales are removed (so a healthy model can spread its probs).
    z = np.zeros(n)
    for col, sc in zip(cols, scales):
        x = rng.randn(n).astype(np.float64) * sc + sc
        data[col] = x.astype(np.float32)
        z += (x - x.mean()) / (x.std() + 1e-9)
    prob = 1.0 / (1.0 + np.exp(-z / np.sqrt(n_features)))
    data["label"] = (rng.rand(n) < prob).astype(np.float32)
    data["as_of"] = pd.date_range("2024-01-01", periods=n, freq="h")
    return pd.DataFrame(data), cols


class TestMambaNormalization:
    """Regression: unnormalized large-scale inputs saturated the SSM → output
    pinned at ~0 (crypto_mamba_v17 emitted ~0.0 over 89k live decisions,
    2026-06-02). The trainer now fits a SequenceNormalizer."""

    def test_normalizer_fitted_and_attached(self) -> None:
        df, cols = _make_large_scale_df()
        model = MambaTrainer().train(
            df=df,
            feature_cols=cols,
            lookback=8,
            n_epochs=4,
            patience=3,
            d_model=8,
            d_inner=16,
            d_state=8,
            n_layers=1,
        )
        assert model._normalizer is not None
        assert model._normalizer.mean.shape == (len(cols),)
        # The large-scale feature's fitted mean must reflect the raw scale.
        assert model._normalizer.std.max() > 1e3  # captured a big-scale feature

    def test_predictions_not_pinned_on_large_scale_inputs(self) -> None:
        """With normalization, varied large-scale inputs yield varied probs —
        NOT a single saturated value."""
        df, cols = _make_large_scale_df()
        model = MambaTrainer().train(
            df=df,
            feature_cols=cols,
            lookback=8,
            n_epochs=8,
            patience=4,
            d_model=16,
            d_inner=32,
            d_state=8,
            n_layers=2,
        )
        # Score many DISTINCT large-scale sequences from the panel.
        feats = df[cols].values.astype(np.float32)
        probs = np.array([model.predict_single(feats[i - 8 : i]) for i in range(8, len(feats))])
        assert np.isfinite(probs).all()
        # All in (0,1) and NOT collapsed to a single value (the bug signature).
        assert probs.min() >= 0.0 and probs.max() <= 1.0
        assert len(np.unique(np.round(probs, 3))) >= 5, (
            f"predictions collapsed to {len(np.unique(np.round(probs, 3)))} distinct "
            f"values (std={probs.std():.4f}) — saturation not fixed"
        )
        assert probs.std() > 0.01, f"std={probs.std():.4f} too low — still pinned"

    def test_normalizer_survives_save_load(self, tmp_path) -> None:
        df, cols = _make_large_scale_df()
        model = MambaTrainer().train(
            df=df,
            feature_cols=cols,
            lookback=8,
            n_epochs=3,
            patience=2,
            d_model=8,
            d_inner=16,
            d_state=8,
            n_layers=1,
        )
        save_dir = tmp_path / "mamba"
        model.save(str(save_dir))
        assert "normalizer" in json.loads((save_dir / "config.json").read_text())
        reloaded = MambaCryptoModel.load(str(save_dir))
        assert reloaded._normalizer is not None
        np.testing.assert_allclose(reloaded._normalizer.mean, model._normalizer.mean, rtol=1e-5)
        # Same input → same prediction across save/load (stats applied identically).
        seq = df[cols].values[:8].astype(np.float32)
        assert abs(model.predict_single(seq) - reloaded.predict_single(seq)) < 1e-5

    def test_legacy_model_without_normalizer_still_loads(self, tmp_path) -> None:
        """A model saved before normalization (no 'normalizer' key) loads with
        _normalizer=None and runs as identity — backward compatible."""
        df, cols = _make_large_scale_df(n=120)
        model = MambaTrainer().train(
            df=df,
            feature_cols=cols,
            lookback=8,
            n_epochs=2,
            patience=2,
            d_model=8,
            d_inner=16,
            d_state=8,
            n_layers=1,
        )
        save_dir = tmp_path / "mamba_legacy"
        model.save(str(save_dir))
        # Strip the normalizer key to simulate a legacy artifact.
        cfg = json.loads((save_dir / "config.json").read_text())
        cfg.pop("normalizer", None)
        (save_dir / "config.json").write_text(json.dumps(cfg))
        reloaded = MambaCryptoModel.load(str(save_dir))
        assert reloaded._normalizer is None
        p = reloaded.predict_single(df[cols].values[:8].astype(np.float32))
        assert 0.0 <= p <= 1.0
