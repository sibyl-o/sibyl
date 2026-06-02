"""Cross-arch normalization wiring tests for the crypto DL cohort.

The Mamba saturation root-cause (no feature standardization) applied to ALL 5
sequence experts; the deep diagnosis + saturation proof live in
test_mamba_trainer.py. This file pins the SHARED guarantee for the other 4
archs (TFT / iTransformer / KAN / WaveNet): each trainer fits a
SequenceNormalizer, attaches it to the model, and it round-trips through
save/load so inference standardizes identically (no train/serve skew).

torch-gated — runs in the `test-deep` CI shard.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

torch = pytest.importorskip("torch")


def _large_scale_df(n: int = 200, n_features: int = 6):
    """Wildly-different feature scales — the unnormalized-input bug trigger."""
    rng = np.random.RandomState(11)
    cols = [f"feat_{i}" for i in range(n_features)]
    scales = [5e4, 1e9, 1e-2, 1e6, 1.0, 1e-3][:n_features]
    data: dict[str, np.ndarray] = {}
    for col, sc in zip(cols, scales):
        data[col] = (rng.randn(n).astype(np.float64) * sc + sc).astype(np.float32)
    data["label"] = (rng.rand(n) > 0.5).astype(np.float32)
    data["as_of"] = pd.date_range("2024-01-01", periods=n, freq="h")
    return pd.DataFrame(data), cols


def _train(arch: str, df: pd.DataFrame, cols: list[str]):
    """Train one arch with small dims for speed; return the fitted model."""
    if arch == "tft":
        from sibyl.domains.crypto.tft_trainer import TFTTrainer as T

        kw = dict(hidden_dim=8, n_heads=1, n_layers=1)
    elif arch == "itransformer":
        from sibyl.domains.crypto.itransformer_trainer import ITransformerTrainer as T

        kw = dict(d_model=8, n_heads=1, n_layers=1, d_ff=16)
    elif arch == "kan":
        from sibyl.domains.crypto.kan_trainer import KANTrainer as T

        kw = dict(grid_size=3, hidden_dims=[8])
    elif arch == "wavenet":
        from sibyl.domains.crypto.wavenet_trainer import WaveNetTrainer as T

        kw = dict(residual_channels=4, skip_channels=4, n_blocks=1, n_layers=2)
    else:
        raise ValueError(arch)
    return T().train(df=df, feature_cols=cols, lookback=8, n_epochs=3, patience=2, **kw)


ARCHS = ["tft", "itransformer", "kan", "wavenet"]


@pytest.mark.parametrize("arch", ARCHS)
def test_trainer_fits_normalizer(arch: str) -> None:
    df, cols = _large_scale_df()
    model = _train(arch, df, cols)
    assert model._normalizer is not None, f"{arch} trainer did not fit a normalizer"
    assert model._normalizer.mean.shape == (len(cols),)
    # A large-scale feature's std must be captured (proves it saw raw scale).
    assert model._normalizer.std.max() > 1e3


@pytest.mark.parametrize("arch", ARCHS)
def test_normalizer_round_trips_save_load(arch: str, tmp_path) -> None:
    """The skew-prevention guarantee: same input → same prediction across
    save/load, because the normalizer stats persist + apply identically."""
    df, cols = _large_scale_df()
    model = _train(arch, df, cols)
    save_dir = tmp_path / arch
    model.save(str(save_dir))

    import json

    assert "normalizer" in json.loads((save_dir / "config.json").read_text())

    reloaded = type(model).load(str(save_dir))
    assert reloaded._normalizer is not None
    np.testing.assert_allclose(reloaded._normalizer.mean, model._normalizer.mean, rtol=1e-5)
    seq = df[cols].values[:8].astype(np.float32)
    assert abs(model.predict_single(seq) - reloaded.predict_single(seq)) < 1e-5


@pytest.mark.parametrize("arch", ARCHS)
def test_predictions_finite_and_in_range(arch: str) -> None:
    """Sanity: large-scale inputs no longer produce NaN/inf or out-of-range
    probabilities once standardized."""
    df, cols = _large_scale_df()
    model = _train(arch, df, cols)
    feats = df[cols].values.astype(np.float32)
    probs = np.array([model.predict_single(feats[i - 8 : i]) for i in range(8, 30)])
    assert np.isfinite(probs).all()
    assert (probs >= 0.0).all() and (probs <= 1.0).all()
