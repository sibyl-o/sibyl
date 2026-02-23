"""Tests for RegimeMOEStacker — regime-routed CatBoost meta-stacker ensemble."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.learning.regime_moe_stacker import RegimeMOEConfig, RegimeMOEStacker

catboost = pytest.importorskip("catboost")


class TestRegimeMOEConfig:
    def test_default_config(self):
        cfg = RegimeMOEConfig()
        assert cfg.min_samples_per_regime == 20
        assert len(cfg.regime_alphas) == 3  # 0, 1, 2

    def test_custom_min_samples(self):
        cfg = RegimeMOEConfig(min_samples_per_regime=50)
        assert cfg.min_samples_per_regime == 50


class TestRegimeMOEStacker:
    @pytest.fixture
    def sample_data(self):
        """Meta-features + regime labels for 150 samples (50 per regime)."""
        rng = np.random.RandomState(42)
        n = 150
        regimes = np.array([0] * 50 + [1] * 50 + [2] * 50)
        meta_df = pd.DataFrame(
            {
                "ml_prob": rng.uniform(0.2, 0.8, n),
                "bs_prob": rng.uniform(0.2, 0.8, n),
                "options_prob": [float("nan")] * n,
                "ensemble_std": rng.uniform(0.01, 0.1, n),
                "interval_width": rng.uniform(0.05, 0.3, n),
                "time_to_expiry": rng.uniform(0.01, 0.1, n),
                "vol": rng.uniform(0.3, 0.9, n),
                "hmm_regime": regimes.astype(float),
            }
        )
        labels = rng.randint(0, 2, n)
        return meta_df, labels, regimes

    def test_fit_creates_per_regime_stackers(self, sample_data):
        meta_df, labels, regimes = sample_data
        moe = RegimeMOEStacker()
        moe.fit(meta_df, labels, regimes)
        assert moe.fitted
        assert len(moe.regime_stackers) == 3
        assert moe.global_stacker is not None

    def test_predict_routes_by_regime(self, sample_data):
        meta_df, labels, regimes = sample_data
        moe = RegimeMOEStacker()
        moe.fit(meta_df, labels, regimes)
        feats = {
            "ml_prob": 0.6,
            "bs_prob": 0.5,
            "options_prob": float("nan"),
            "ensemble_std": 0.05,
            "interval_width": 0.15,
            "time_to_expiry": 0.05,
            "vol": 0.6,
            "hmm_regime": 1.0,
        }
        prob = moe.predict(feats)
        assert 0.01 <= prob <= 0.99

    def test_predict_nan_regime_uses_global(self, sample_data):
        meta_df, labels, regimes = sample_data
        moe = RegimeMOEStacker()
        moe.fit(meta_df, labels, regimes)
        feats = {
            "ml_prob": 0.6,
            "bs_prob": 0.5,
            "options_prob": float("nan"),
            "ensemble_std": 0.05,
            "interval_width": 0.15,
            "time_to_expiry": 0.05,
            "vol": 0.6,
            "hmm_regime": float("nan"),
        }
        prob = moe.predict(feats)
        assert 0.01 <= prob <= 0.99

    def test_sparse_regime_skipped(self):
        """Regime with < min_samples_per_regime uses global fallback."""
        rng = np.random.RandomState(42)
        # 50 bear, 50 neutral, only 5 bull
        n = 105
        regimes = np.array([0] * 50 + [1] * 50 + [2] * 5)
        meta_df = pd.DataFrame(
            {
                "ml_prob": rng.uniform(0.2, 0.8, n),
                "bs_prob": rng.uniform(0.2, 0.8, n),
                "options_prob": [float("nan")] * n,
                "ensemble_std": rng.uniform(0.01, 0.1, n),
                "interval_width": rng.uniform(0.05, 0.3, n),
                "time_to_expiry": rng.uniform(0.01, 0.1, n),
                "vol": rng.uniform(0.3, 0.9, n),
                "hmm_regime": regimes.astype(float),
            }
        )
        labels = rng.randint(0, 2, n)
        moe = RegimeMOEStacker()
        moe.fit(meta_df, labels, regimes)
        # Regime 2 (bull) should NOT have a specialist
        assert 2 not in moe.regime_stackers
        assert 0 in moe.regime_stackers
        assert 1 in moe.regime_stackers

    def test_save_load_roundtrip(self, sample_data, tmp_path):
        meta_df, labels, regimes = sample_data
        moe = RegimeMOEStacker()
        moe.fit(meta_df, labels, regimes)
        moe.save(tmp_path / "regime_moe")
        loaded = RegimeMOEStacker.load(tmp_path / "regime_moe")
        assert loaded.fitted
        assert len(loaded.regime_stackers) == len(moe.regime_stackers)
        # Predictions should match
        feats = {
            "ml_prob": 0.6,
            "bs_prob": 0.5,
            "options_prob": float("nan"),
            "ensemble_std": 0.05,
            "interval_width": 0.15,
            "time_to_expiry": 0.05,
            "vol": 0.6,
            "hmm_regime": 1.0,
        }
        assert abs(moe.predict(feats) - loaded.predict(feats)) < 1e-6

    def test_per_regime_features_exclude_hmm_regime(self, sample_data):
        """Per-regime stackers should use 7 features (no hmm_regime)."""
        meta_df, labels, regimes = sample_data
        moe = RegimeMOEStacker()
        moe.fit(meta_df, labels, regimes)
        # Global uses 8 features (includes hmm_regime)
        assert len(moe._global_features) == 8
        # Per-regime uses 7 features (excludes hmm_regime)
        assert len(moe._regime_features) == 7
        assert "hmm_regime" not in moe._regime_features

    def test_predict_unknown_regime_uses_global(self, sample_data):
        """Regime id not in trained stackers falls back to global."""
        meta_df, labels, regimes = sample_data
        moe = RegimeMOEStacker(config=RegimeMOEConfig(min_samples_per_regime=100))
        moe.fit(meta_df, labels, regimes)
        # All regimes have 50 samples < 100 min, so no specialists
        assert len(moe.regime_stackers) == 0
        feats = {
            "ml_prob": 0.6,
            "bs_prob": 0.5,
            "options_prob": float("nan"),
            "ensemble_std": 0.05,
            "interval_width": 0.15,
            "time_to_expiry": 0.05,
            "vol": 0.6,
            "hmm_regime": 1.0,
        }
        prob = moe.predict(feats)
        assert 0.01 <= prob <= 0.99

    def test_predict_not_fitted(self):
        moe = RegimeMOEStacker()
        with pytest.raises(RuntimeError, match="must call fit"):
            moe.predict({"ml_prob": 0.5})
