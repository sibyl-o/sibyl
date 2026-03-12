"""Tests for TFTTrainer (Temporal Fusion Transformer training pipeline)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

try:
    import torch  # noqa: F401

    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

pytestmark = pytest.mark.skipif(not HAS_TORCH, reason="torch not installed")


def _make_sample_df(n: int = 200, n_features: int = 10) -> pd.DataFrame:
    """Create a synthetic sample DataFrame matching trainer output format."""
    rng = np.random.default_rng(42)
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]

    data: dict = {"as_of": dates}
    feat_cols = [f"feat_{i}" for i in range(n_features)]
    for col in feat_cols:
        data[col] = rng.standard_normal(n).astype(np.float32)

    # Binary label correlated with first feature
    data["label"] = (data["feat_0"] > 0).astype(int)

    return pd.DataFrame(data), feat_cols


class TestTFTTrainer:
    """Tests for TFTTrainer training pipeline."""

    def test_train_returns_model(self):
        """train() should return a fitted TFTCryptoModel."""
        from sibyl.domains.crypto.tft_trainer import TFTTrainer

        df, feat_cols = _make_sample_df(100)
        trainer = TFTTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=10,
            n_epochs=3,
            patience=2,
        )
        assert model.is_fitted
        assert model.input_dim == len(feat_cols)

    def test_train_produces_predictions(self):
        """Trained model should produce valid predictions."""
        from sibyl.domains.crypto.tft_trainer import TFTTrainer

        df, feat_cols = _make_sample_df(100)
        trainer = TFTTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=10,
            n_epochs=3,
        )

        X = np.random.randn(5, 10, len(feat_cols)).astype(np.float32)
        probs = model.predict_proba(X)
        assert probs.shape == (5,)
        assert np.all((probs >= 0) & (probs <= 1))

    def test_early_stopping(self):
        """Training should stop early if val loss doesn't improve."""
        from sibyl.domains.crypto.tft_trainer import TFTTrainer

        df, feat_cols = _make_sample_df(100)
        trainer = TFTTrainer()
        # Very aggressive patience should stop quickly
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=10,
            n_epochs=100,
            patience=2,
        )
        assert model.is_fitted

    def test_insufficient_data_raises(self):
        """Should raise ValueError with too few samples."""
        from sibyl.domains.crypto.tft_trainer import TFTTrainer

        df, feat_cols = _make_sample_df(5)  # Only 5 rows
        trainer = TFTTrainer()
        with pytest.raises(ValueError, match="sequences"):
            trainer.train(
                df=df,
                feature_cols=feat_cols,
                lookback=10,
                n_epochs=3,
            )

    def test_build_sequences(self):
        """_build_sequences should produce correct shapes."""
        from sibyl.domains.crypto.tft_trainer import TFTTrainer

        df, feat_cols = _make_sample_df(50)
        trainer = TFTTrainer()
        X_seq, y_seq = trainer._build_sequences(
            df,
            feat_cols,
            "label",
            lookback=10,
        )
        # 50 rows, lookback=10 → 40 sequences
        assert X_seq.shape == (40, 10, len(feat_cols))
        assert y_seq.shape == (40,)

    def test_build_sequences_too_short(self):
        """Should return empty arrays if data shorter than lookback."""
        from sibyl.domains.crypto.tft_trainer import TFTTrainer

        df, feat_cols = _make_sample_df(5)
        trainer = TFTTrainer()
        X_seq, y_seq = trainer._build_sequences(
            df,
            feat_cols,
            "label",
            lookback=10,
        )
        assert X_seq.shape[0] == 0
        assert y_seq.shape[0] == 0

    def test_custom_lookback(self):
        """Different lookback values should change sequence length."""
        from sibyl.domains.crypto.tft_trainer import TFTTrainer

        df, feat_cols = _make_sample_df(100)
        trainer = TFTTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=5,
            n_epochs=2,
        )
        assert model.lookback == 5

    def test_nan_in_features(self):
        """NaN in features should be handled without crashing."""
        from sibyl.domains.crypto.tft_trainer import TFTTrainer

        df, feat_cols = _make_sample_df(100)
        # Inject NaN
        df.loc[10:15, "feat_3"] = np.nan
        trainer = TFTTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=10,
            n_epochs=3,
        )
        assert model.is_fitted

    def test_save_load_after_train(self, tmp_path):
        """Trained model should be saveable and loadable."""
        from sibyl.domains.crypto.tft_model import TFTCryptoModel
        from sibyl.domains.crypto.tft_trainer import TFTTrainer

        df, feat_cols = _make_sample_df(100)
        trainer = TFTTrainer()
        model = trainer.train(
            df=df,
            feature_cols=feat_cols,
            lookback=10,
            n_epochs=3,
        )

        save_path = str(tmp_path / "tft")
        model.save(save_path)

        loaded = TFTCryptoModel.load(save_path)
        assert loaded.is_fitted

        X = np.random.randn(3, 10, len(feat_cols)).astype(np.float32)
        probs = loaded.predict_proba(X)
        assert probs.shape == (3,)
