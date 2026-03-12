"""Tests for CatBoostMetaStacker — non-linear expert combination."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from sibyl.learning.catboost_stacker import _STACKER_FEATURES, CatBoostMetaStacker

# Skip all tests if catboost is not installed
catboost = pytest.importorskip("catboost")


# ── Fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
def meta_df():
    """Training meta-features DataFrame (200 samples)."""
    rng = np.random.RandomState(42)
    n = 200
    data = {
        "ml_prob": rng.rand(n),
        "bs_prob": rng.rand(n),
        "options_prob": rng.choice([rng.rand(), float("nan")], n),
        "ensemble_std": rng.rand(n) * 0.1,
        "interval_width": rng.rand(n) * 0.3,
        "time_to_expiry": rng.rand(n) * 0.5,
        "vol": rng.rand(n) * 0.5 + 0.3,
        "hmm_regime": rng.choice([0, 1, 2, float("nan")], n),
    }
    return pd.DataFrame(data)


@pytest.fixture
def labels(meta_df):
    """Binary labels correlated with ml_prob."""
    rng = np.random.RandomState(43)
    noise = rng.rand(len(meta_df))
    return (meta_df["ml_prob"].values * 0.7 + noise * 0.3 > 0.5).astype(int)


@pytest.fixture
def fitted_stacker(meta_df, labels):
    """Pre-fitted stacker for tests."""
    s = CatBoostMetaStacker(n_estimators=50, max_depth=3, seed=42)
    s.fit(meta_df, labels)
    return s


# ── Constructor ───────────────────────────────────────────────────────


class TestInit:
    def test_defaults(self):
        s = CatBoostMetaStacker()
        assert not s.fitted

    def test_custom_params(self):
        s = CatBoostMetaStacker(
            n_estimators=100,
            max_depth=3,
            lr=0.05,
            seed=99,
            l2_leaf_reg=5.0,
        )
        assert not s.fitted


# ── Extract Meta-Features ────────────────────────────────────────────


class TestExtractMetaFeatures:
    def test_basic(self):
        feats = CatBoostMetaStacker.extract_meta_features(
            ml_prob=0.7,
            bs_prob=0.65,
            options_prob=0.72,
            full_output={
                "ensemble_std": 0.05,
                "prob_lower": 0.6,
                "prob_upper": 0.8,
                "tte_years": 0.02,
                "vol": 0.55,
                "hmm_regime": 1,
            },
        )
        assert feats["ml_prob"] == 0.7
        assert feats["bs_prob"] == 0.65
        assert feats["options_prob"] == 0.72
        assert feats["interval_width"] == pytest.approx(0.2)

    def test_none_options(self):
        feats = CatBoostMetaStacker.extract_meta_features(
            ml_prob=0.5,
            bs_prob=0.5,
            options_prob=None,
            full_output={},
        )
        assert np.isnan(feats["options_prob"])

    def test_conformal_preferred(self):
        """Conformal interval should be preferred over Venn-ABERS."""
        feats = CatBoostMetaStacker.extract_meta_features(
            ml_prob=0.5,
            bs_prob=0.5,
            options_prob=None,
            full_output={
                "conformal_lower": 0.3,
                "conformal_upper": 0.7,
                "prob_lower": 0.2,
                "prob_upper": 0.8,
            },
        )
        assert feats["interval_width"] == pytest.approx(0.4)  # conformal, not VA

    def test_all_features_present(self):
        feats = CatBoostMetaStacker.extract_meta_features(
            ml_prob=0.5,
            bs_prob=0.5,
            options_prob=0.5,
            full_output={},
        )
        assert set(feats.keys()) == set(_STACKER_FEATURES)


# ── Fit ───────────────────────────────────────────────────────────────


class TestFit:
    def test_fit_basic(self, meta_df, labels):
        s = CatBoostMetaStacker(n_estimators=50, max_depth=3, seed=42)
        result = s.fit(meta_df, labels)
        assert s.fitted
        assert result is s  # Returns self for chaining

    def test_fit_with_eval_set(self, meta_df, labels):
        n = len(meta_df)
        train_n = int(n * 0.8)
        s = CatBoostMetaStacker(n_estimators=100, max_depth=3, seed=42)
        s.fit(
            meta_df.iloc[:train_n],
            labels[:train_n],
            eval_set=(meta_df.iloc[train_n:], labels[train_n:]),
        )
        assert s.fitted

    def test_fit_numpy_input(self, meta_df, labels):
        """Should accept numpy array as well as DataFrame."""
        s = CatBoostMetaStacker(n_estimators=50, max_depth=3, seed=42)
        s.fit(meta_df.values, labels)
        assert s.fitted


# ── Predict ───────────────────────────────────────────────────────────


class TestPredict:
    def test_predict_basic(self, fitted_stacker):
        feats = {
            "ml_prob": 0.7,
            "bs_prob": 0.65,
            "options_prob": float("nan"),
            "ensemble_std": 0.05,
            "interval_width": 0.2,
            "time_to_expiry": 0.02,
            "vol": 0.55,
            "hmm_regime": 1,
        }
        prob = fitted_stacker.predict(feats)
        assert 0.01 <= prob <= 0.99

    def test_predict_not_fitted(self):
        s = CatBoostMetaStacker()
        with pytest.raises(RuntimeError, match="must call fit"):
            s.predict({"ml_prob": 0.5})

    def test_predict_missing_features(self, fitted_stacker):
        """Missing features should be filled with NaN (CatBoost handles NaN)."""
        prob = fitted_stacker.predict({"ml_prob": 0.7, "bs_prob": 0.65})
        assert 0.01 <= prob <= 0.99

    def test_predict_batch(self, fitted_stacker, meta_df):
        probs = fitted_stacker.predict_batch(meta_df)
        assert probs.shape == (len(meta_df),)
        assert np.all(probs >= 0.01)
        assert np.all(probs <= 0.99)

    def test_predict_batch_not_fitted(self, meta_df):
        s = CatBoostMetaStacker()
        with pytest.raises(RuntimeError, match="must call fit"):
            s.predict_batch(meta_df)


# ── Settlement Bus ────────────────────────────────────────────────────


class TestSettlement:
    def test_on_settlement_caches(self, fitted_stacker):
        event = MagicMock()
        event.meta_features = {
            "ml_prob": 0.7,
            "bs_prob": 0.6,
            "options_prob": float("nan"),
            "ensemble_std": 0.05,
            "interval_width": 0.2,
            "time_to_expiry": 0.02,
            "vol": 0.55,
            "hmm_regime": 1,
        }
        event.outcome = 1
        fitted_stacker.on_settlement(event)
        assert len(fitted_stacker._settlement_cache.labels) == 1

    def test_on_settlement_missing_fields(self, fitted_stacker):
        event = MagicMock()
        event.meta_features = None
        event.outcome = None
        fitted_stacker.on_settlement(event)
        assert len(fitted_stacker._settlement_cache.labels) == 0

    def test_retrain_insufficient_data(self, fitted_stacker):
        # Only 5 samples — should return False
        for i in range(5):
            event = MagicMock()
            event.meta_features = {
                "ml_prob": 0.5 + i * 0.01,
                "bs_prob": 0.5,
            }
            event.outcome = i % 2
            fitted_stacker.on_settlement(event)
        assert not fitted_stacker.retrain()


# ── Persistence ───────────────────────────────────────────────────────


class TestPersistence:
    def test_save_load_roundtrip(self, fitted_stacker, tmp_path):
        path = tmp_path / "catboost_stacker.cbm"
        fitted_stacker.save(path)

        loaded = CatBoostMetaStacker.load(path)
        assert loaded.fitted

        # Same predictions
        feats = {"ml_prob": 0.7, "bs_prob": 0.65}
        p1 = fitted_stacker.predict(feats)
        p2 = loaded.predict(feats)
        assert p1 == pytest.approx(p2, abs=0.01)

    def test_save_not_fitted(self, tmp_path):
        s = CatBoostMetaStacker()
        with pytest.raises(RuntimeError, match="must call fit"):
            s.save(tmp_path / "stacker.cbm")

    def test_save_creates_sidecar(self, fitted_stacker, tmp_path):
        path = tmp_path / "stacker.cbm"
        fitted_stacker.save(path)
        meta_path = path.with_suffix(".meta.json")
        assert meta_path.exists()
        meta = json.loads(meta_path.read_text())
        assert meta["type"] == "catboost_meta_stacker"
        assert "features" in meta


# ── Custom feature_names ─────────────────────────────────────────────


class TestCustomFeatureNames:
    def test_custom_feature_names_fit_predict(self):
        """CatBoostMetaStacker should accept a custom feature subset."""
        custom = ["ml_prob", "bs_prob", "vol"]
        rng = np.random.RandomState(42)
        n = 100
        df = pd.DataFrame(
            {
                "ml_prob": rng.rand(n),
                "bs_prob": rng.rand(n),
                "vol": rng.rand(n) * 0.5 + 0.3,
            }
        )
        labels = rng.randint(0, 2, n)
        stacker = CatBoostMetaStacker(n_estimators=50, feature_names=custom)
        stacker.fit(df, labels)
        assert stacker.fitted

        prob = stacker.predict({"ml_prob": 0.7, "bs_prob": 0.5, "vol": 0.6})
        assert 0.01 <= prob <= 0.99

    def test_custom_feature_names_batch(self):
        """predict_batch should work with custom features."""
        custom = ["ml_prob", "bs_prob", "vol"]
        rng = np.random.RandomState(42)
        n = 100
        df = pd.DataFrame(
            {
                "ml_prob": rng.rand(n),
                "bs_prob": rng.rand(n),
                "vol": rng.rand(n) * 0.5 + 0.3,
            }
        )
        labels = rng.randint(0, 2, n)
        stacker = CatBoostMetaStacker(n_estimators=50, feature_names=custom)
        stacker.fit(df, labels)

        probs = stacker.predict_batch(df)
        assert probs.shape == (n,)
        assert np.all(probs >= 0.01)
        assert np.all(probs <= 0.99)

    def test_default_feature_names_unchanged(self):
        """Default (None) should use standard 8 features."""
        stacker = CatBoostMetaStacker()
        assert stacker._feature_names == list(_STACKER_FEATURES)

    def test_save_load_custom_features(self, tmp_path):
        """Save/load should preserve custom feature_names."""
        custom = ["ml_prob", "bs_prob", "vol"]
        rng = np.random.RandomState(42)
        n = 100
        df = pd.DataFrame(
            {
                "ml_prob": rng.rand(n),
                "bs_prob": rng.rand(n),
                "vol": rng.rand(n) * 0.5 + 0.3,
            }
        )
        labels = rng.randint(0, 2, n)
        stacker = CatBoostMetaStacker(n_estimators=50, feature_names=custom)
        stacker.fit(df, labels)

        path = tmp_path / "custom_stacker"
        stacker.save(path)

        loaded = CatBoostMetaStacker.load(path)
        assert loaded._feature_names == custom
        p1 = stacker.predict({"ml_prob": 0.7, "bs_prob": 0.5, "vol": 0.6})
        p2 = loaded.predict({"ml_prob": 0.7, "bs_prob": 0.5, "vol": 0.6})
        assert p1 == pytest.approx(p2, abs=0.01)
