"""Tests for retroactive HMM regime labeling and regime-MOE training in CryptoModelTrainer."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

catboost = pytest.importorskip("catboost")
hmmlearn = pytest.importorskip("hmmlearn")


class TestComputeRegimeLabels:
    """Test _compute_regime_labels helper on the trainer."""

    def _make_trainer(self, tmp_path):
        from sibyl.domains.crypto.trainer import CryptoModelTrainer

        return CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "output"),
        )

    def test_returns_regime_array(self, tmp_path):
        """Should return an array of regime labels matching sample count."""
        trainer = self._make_trainer(tmp_path)
        rng = np.random.RandomState(42)
        n = 200
        # Simulate returns with clear regimes (positive, then negative)
        returns = np.concatenate(
            [
                rng.normal(0.02, 0.01, 100),  # Positive returns
                rng.normal(-0.02, 0.03, 100),  # Negative returns
            ]
        )
        df = pd.DataFrame({"ret_1d": returns})
        labels = trainer._compute_regime_labels(df)
        assert len(labels) == n
        # Should have some non-NaN values
        assert not np.all(np.isnan(labels))
        # Valid values should be 0, 1, or 2
        valid = labels[~np.isnan(labels)]
        assert set(valid.astype(int)).issubset({0, 1, 2})

    def test_missing_ret_1d_returns_nan(self, tmp_path):
        """No ret_1d column → all NaN."""
        trainer = self._make_trainer(tmp_path)
        df = pd.DataFrame({"some_other": np.random.rand(50)})
        labels = trainer._compute_regime_labels(df)
        assert np.all(np.isnan(labels))

    def test_too_few_returns_returns_nan(self, tmp_path):
        """Fewer than 30 valid returns → all NaN."""
        trainer = self._make_trainer(tmp_path)
        df = pd.DataFrame({"ret_1d": np.random.rand(10)})
        labels = trainer._compute_regime_labels(df)
        assert np.all(np.isnan(labels))

    def test_nan_returns_skipped(self, tmp_path):
        """NaN returns should be handled — non-NaN positions get labels."""
        trainer = self._make_trainer(tmp_path)
        rng = np.random.RandomState(42)
        returns = np.concatenate(
            [
                rng.normal(0, 0.02, 100),
                [float("nan")] * 20,
            ]
        )
        df = pd.DataFrame({"ret_1d": returns})
        labels = trainer._compute_regime_labels(df)
        assert len(labels) == 120
        # NaN positions should remain NaN
        assert np.all(np.isnan(labels[100:]))


class TestFitRegimeMOEStacker:
    """Test _fit_regime_moe_stacker helper."""

    def _make_trainer(self, tmp_path):
        from sibyl.domains.crypto.trainer import CryptoModelTrainer

        return CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "output"),
        )

    def test_returns_fitted_moe(self, tmp_path):
        """Should return a fitted RegimeMOEStacker when regime labels are valid."""
        trainer = self._make_trainer(tmp_path)
        rng = np.random.RandomState(42)
        n = 150

        ml_probs = rng.uniform(0.3, 0.7, n)
        bs_probs = rng.uniform(0.3, 0.7, n)
        y_val = rng.randint(0, 2, n)
        regime_labels = np.array([0] * 50 + [1] * 50 + [2] * 50, dtype=float)

        val_df = pd.DataFrame(
            {
                "expiry_days": rng.choice([1, 3, 7, 14], n),
            }
        )

        moe = trainer._fit_regime_moe_stacker(
            ml_probs,
            bs_probs,
            y_val,
            None,
            val_df,
            regime_labels,
        )
        assert moe is not None
        assert moe.fitted
        assert len(moe.regime_stackers) == 3

    def test_returns_none_on_all_nan_regimes(self, tmp_path):
        """All-NaN regime labels → None (fallback to global stacker)."""
        trainer = self._make_trainer(tmp_path)
        rng = np.random.RandomState(42)
        n = 50

        ml_probs = rng.uniform(0.3, 0.7, n)
        bs_probs = rng.uniform(0.3, 0.7, n)
        y_val = rng.randint(0, 2, n)
        regime_labels = np.full(n, float("nan"))

        val_df = pd.DataFrame(
            {
                "expiry_days": rng.choice([1, 3, 7, 14], n),
            }
        )

        moe = trainer._fit_regime_moe_stacker(
            ml_probs,
            bs_probs,
            y_val,
            None,
            val_df,
            regime_labels,
        )
        # With all-NaN regimes, no per-regime stackers can be trained
        # but global stacker should still work
        assert moe is not None
        assert moe.fitted
        assert len(moe.regime_stackers) == 0
