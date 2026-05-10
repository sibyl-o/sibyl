"""Smoke tests for the equities PatchTST DL expert trainer (torch required).

Non-torch utility tests for the shared scaffolding live in ``test_shared.py``.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

torch = pytest.importorskip("torch")

from sibyl.domains.equities.dl_experts._shared import (  # noqa: E402
    EquitiesDLExpertConfig,
    load_expert_checkpoint,
)
from sibyl.domains.equities.dl_experts.patch_tst_trainer import (  # noqa: E402
    PatchTSTEquitiesModel,
    PatchTSTEquitiesTrainer,
)


def _make_panel(
    n_tickers: int = 5,
    n_days: int = 200,
    n_features: int = 8,
    *,
    rng: np.random.Generator | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """Build a synthetic cross-sectional panel for tests."""
    rng = rng or np.random.default_rng(42)
    tickers = [f"T{i:02d}" for i in range(n_tickers)]
    base_dates = pd.date_range("2024-01-01", periods=n_days, freq="B")
    rows: list[dict[str, float | str | pd.Timestamp]] = []
    for ticker in tickers:
        prices = 100.0 * np.exp(np.cumsum(rng.standard_normal(n_days) * 0.01))
        feats = rng.standard_normal((n_days, n_features))
        for i, dt in enumerate(base_dates):
            row: dict[str, float | str | pd.Timestamp] = {
                "as_of": dt,
                "ticker": ticker,
                "close": float(prices[i]),
            }
            for j in range(n_features):
                row[f"f{j}"] = float(feats[i, j])
            rows.append(row)
    panel = pd.DataFrame(rows)
    feature_cols = [f"f{j}" for j in range(n_features)]
    return panel, feature_cols


class TestPatchTSTEquitiesModel:
    def test_predict_unfitted_raises(self) -> None:
        model = PatchTSTEquitiesModel(input_dim=4, lookback=20, patch_size=4, d_model=8)
        with pytest.raises(RuntimeError, match="has not been trained"):
            model.predict(np.zeros((3, 20, 4), dtype=np.float32))

    def test_architecture_config_keys(self) -> None:
        model = PatchTSTEquitiesModel(input_dim=4, lookback=20, patch_size=4, d_model=8)
        cfg = model.architecture_config()
        assert cfg["input_dim"] == 4
        assert cfg["lookback"] == 20
        assert cfg["patch_size"] == 4
        assert cfg["d_model"] == 8


class TestPatchTSTEquitiesTrainerSmoke:
    """Two-epoch training run on synthetic data to verify the full pipeline."""

    def test_train_persist_reload(self, tmp_path: Path) -> None:
        panel, feature_cols = _make_panel(n_tickers=5, n_days=180, n_features=4)
        cfg = EquitiesDLExpertConfig(
            lookback=20,
            horizon_days=5,
            n_epochs=2,
            patience=2,
            batch_size=32,
            val_frac=0.25,
        )
        trainer = PatchTSTEquitiesTrainer()
        model = trainer.train(
            panel,
            feature_cols=feature_cols,
            config=cfg,
            patch_size=4,
            d_model=8,
            n_heads=2,
            n_layers=1,
            d_ff=16,
            dropout=0.0,
        )
        assert model.is_fitted

        rng = np.random.default_rng(7)
        synthetic_seq = rng.standard_normal((10, cfg.lookback, len(feature_cols))).astype(
            np.float32,
        )
        preds = model.predict(synthetic_seq)
        assert preds.shape == (10,)
        assert np.isfinite(preds).all()

        out_dir = tmp_path / "patch_tst"
        trainer.persist(model, out_dir, training_config=cfg)
        assert (out_dir / "model.pt").is_file()
        assert (out_dir / "config.json").is_file()
        config_loaded = json.loads((out_dir / "config.json").read_text())
        assert config_loaded["expert"] == "patch_tst"
        assert config_loaded["fitted"] is True
        assert config_loaded["architecture"]["input_dim"] == len(feature_cols)
        assert config_loaded["architecture"]["lookback"] == cfg.lookback
        assert "training" in config_loaded
        assert config_loaded["training"]["horizon_days"] == 5

        state_dict, loaded_config = load_expert_checkpoint(out_dir)
        reloaded = PatchTSTEquitiesModel.from_checkpoint(state_dict, loaded_config)
        preds_reload = reloaded.predict(synthetic_seq)
        np.testing.assert_allclose(preds, preds_reload, rtol=1e-5, atol=1e-6)

    def test_train_too_few_sequences_raises(self) -> None:
        panel, feature_cols = _make_panel(n_tickers=1, n_days=20, n_features=4)
        trainer = PatchTSTEquitiesTrainer()
        with pytest.raises(ValueError, match="sequences"):
            trainer.train(
                panel,
                feature_cols=feature_cols,
                config=EquitiesDLExpertConfig(lookback=15, horizon_days=3, n_epochs=1),
            )

    def test_persist_unfitted_raises(self, tmp_path: Path) -> None:
        model = PatchTSTEquitiesModel(input_dim=4, lookback=20, patch_size=4, d_model=8)
        with pytest.raises(RuntimeError, match="unfitted"):
            PatchTSTEquitiesTrainer.persist(model, tmp_path / "patch_tst")
