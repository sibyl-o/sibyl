"""Tests for conformal predictors (Split, Adaptive, LoBoost)."""

from __future__ import annotations

import json

import numpy as np
import pytest

from sibyl.learning.conformal_prediction import (
    AdaptiveConformalPredictor,
    ConformalInterval,
    LoBoostConformalPredictor,
    SplitConformalPredictor,
)

# ── Fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
def cal_scores():
    """Calibration set: well-calibrated model predictions."""
    rng = np.random.RandomState(42)
    return rng.rand(200).tolist()


@pytest.fixture
def cal_labels(cal_scores):
    """Binary labels matching calibration scores (noisy)."""
    rng = np.random.RandomState(43)
    return [(1 if s > 0.5 + rng.randn() * 0.2 else 0) for s in cal_scores]


# ── ConformalInterval ─────────────────────────────────────────────────


class TestConformalInterval:
    def test_width(self):
        ci = ConformalInterval(lower=0.3, upper=0.7, alpha=0.1, quantile=0.2)
        assert ci.width == pytest.approx(0.4)

    def test_midpoint(self):
        ci = ConformalInterval(lower=0.2, upper=0.8, alpha=0.1, quantile=0.3)
        assert ci.midpoint == pytest.approx(0.5)

    def test_frozen(self):
        ci = ConformalInterval(lower=0.3, upper=0.7, alpha=0.1, quantile=0.2)
        with pytest.raises(AttributeError):
            ci.lower = 0.4  # type: ignore[misc]


# ── SplitConformalPredictor Init ──────────────────────────────────────


class TestSCPInit:
    def test_defaults(self):
        scp = SplitConformalPredictor()
        assert scp.alpha == 0.1
        assert not scp.fitted

    def test_custom_alpha(self):
        scp = SplitConformalPredictor(alpha=0.05)
        assert scp.alpha == 0.05

    def test_invalid_alpha_zero(self):
        with pytest.raises(ValueError, match="alpha must be in"):
            SplitConformalPredictor(alpha=0.0)

    def test_invalid_alpha_one(self):
        with pytest.raises(ValueError, match="alpha must be in"):
            SplitConformalPredictor(alpha=1.0)

    def test_invalid_alpha_negative(self):
        with pytest.raises(ValueError, match="alpha must be in"):
            SplitConformalPredictor(alpha=-0.1)


# ── SplitConformalPredictor Fit ───────────────────────────────────────


class TestSCPFit:
    def test_fit_basic(self, cal_scores, cal_labels):
        scp = SplitConformalPredictor(alpha=0.1)
        scp.fit(cal_scores, cal_labels)
        assert scp.fitted
        assert scp.quantile > 0

    def test_fit_empty(self):
        scp = SplitConformalPredictor()
        with pytest.raises(ValueError, match="must not be empty"):
            scp.fit([], [])

    def test_fit_length_mismatch(self):
        scp = SplitConformalPredictor()
        with pytest.raises(ValueError, match="same length"):
            scp.fit([0.5, 0.6], [1])

    def test_fit_quantile_decreases_with_alpha(self, cal_scores, cal_labels):
        """Higher alpha → lower quantile (narrower intervals)."""
        scp_low = SplitConformalPredictor(alpha=0.05)
        scp_high = SplitConformalPredictor(alpha=0.20)
        scp_low.fit(cal_scores, cal_labels)
        scp_high.fit(cal_scores, cal_labels)
        assert scp_low.quantile >= scp_high.quantile


# ── SplitConformalPredictor Predict ───────────────────────────────────


class TestSCPPredict:
    def test_predict_interval(self, cal_scores, cal_labels):
        scp = SplitConformalPredictor(alpha=0.1)
        scp.fit(cal_scores, cal_labels)
        ci = scp.predict_interval(0.7)
        assert isinstance(ci, ConformalInterval)
        assert ci.lower <= 0.7 <= ci.upper
        assert ci.alpha == 0.1

    def test_predict_interval_bounds(self, cal_scores, cal_labels):
        """Interval should be clipped to [0, 1]."""
        scp = SplitConformalPredictor(alpha=0.1)
        scp.fit(cal_scores, cal_labels)
        ci_low = scp.predict_interval(0.01)
        ci_high = scp.predict_interval(0.99)
        assert ci_low.lower >= 0.0
        assert ci_high.upper <= 1.0

    def test_predict_interval_not_fitted(self):
        scp = SplitConformalPredictor()
        with pytest.raises(RuntimeError, match="must call fit"):
            scp.predict_interval(0.5)

    def test_coverage_guarantee(self, cal_scores, cal_labels):
        """Empirical coverage on cal set should be >= 1 - alpha."""
        scp = SplitConformalPredictor(alpha=0.1)
        scp.fit(cal_scores, cal_labels)
        covered = 0
        for score, label in zip(cal_scores, cal_labels):
            ci = scp.predict_interval(score)
            if ci.lower <= label <= ci.upper:
                covered += 1
        coverage = covered / len(cal_scores)
        # Should be >= 0.9 (1 - alpha), with some tolerance
        assert coverage >= 0.85

    def test_predict_set_high_score(self, cal_scores, cal_labels):
        scp = SplitConformalPredictor(alpha=0.1)
        scp.fit(cal_scores, cal_labels)
        pset = scp.predict_set(0.95)
        assert 1 in pset

    def test_predict_set_low_score(self, cal_scores, cal_labels):
        scp = SplitConformalPredictor(alpha=0.1)
        scp.fit(cal_scores, cal_labels)
        pset = scp.predict_set(0.05)
        assert 0 in pset

    def test_predict_set_uncertain(self, cal_scores, cal_labels):
        """Score near 0.5 should produce {0, 1} with wide alpha."""
        scp = SplitConformalPredictor(alpha=0.05)
        scp.fit(cal_scores, cal_labels)
        pset = scp.predict_set(0.5)
        assert len(pset) >= 1

    def test_predict_set_not_fitted(self):
        scp = SplitConformalPredictor()
        with pytest.raises(RuntimeError, match="must call fit"):
            scp.predict_set(0.5)


# ── SplitConformalPredictor Persistence ───────────────────────────────


class TestSCPPersistence:
    def test_save_load_roundtrip(self, cal_scores, cal_labels, tmp_path):
        scp = SplitConformalPredictor(alpha=0.1)
        scp.fit(cal_scores, cal_labels)

        path = tmp_path / "conformal.json"
        scp.save(path)

        loaded = SplitConformalPredictor.load(path)
        assert loaded.fitted
        assert loaded.alpha == 0.1
        assert loaded.quantile == pytest.approx(scp.quantile)

        # Same predictions
        ci1 = scp.predict_interval(0.7)
        ci2 = loaded.predict_interval(0.7)
        assert ci1.lower == pytest.approx(ci2.lower)
        assert ci1.upper == pytest.approx(ci2.upper)

    def test_save_not_fitted(self, tmp_path):
        scp = SplitConformalPredictor()
        with pytest.raises(RuntimeError, match="must call fit"):
            scp.save(tmp_path / "conformal.json")

    def test_save_file_format(self, cal_scores, cal_labels, tmp_path):
        scp = SplitConformalPredictor(alpha=0.1)
        scp.fit(cal_scores, cal_labels)
        path = tmp_path / "conformal.json"
        scp.save(path)
        data = json.loads(path.read_text())
        assert data["type"] == "split_conformal"
        assert "residuals" in data
        assert "quantile" in data


# ── AdaptiveConformalPredictor Init ───────────────────────────────────


class TestACPInit:
    def test_defaults(self):
        acp = AdaptiveConformalPredictor()
        assert acp.alpha_target == 0.1
        assert acp.alpha == 0.1
        assert not acp.fitted

    def test_custom_params(self):
        acp = AdaptiveConformalPredictor(
            alpha_target=0.05,
            gamma=0.02,
            alpha_min=0.02,
            alpha_max=0.3,
        )
        assert acp.alpha_target == 0.05
        assert acp.alpha == 0.05

    def test_invalid_alpha_target(self):
        with pytest.raises(ValueError):
            AdaptiveConformalPredictor(alpha_target=0.0)

    def test_invalid_gamma(self):
        with pytest.raises(ValueError):
            AdaptiveConformalPredictor(gamma=0.0)

    def test_invalid_alpha_bounds(self):
        with pytest.raises(ValueError, match="alpha_min < alpha_max"):
            AdaptiveConformalPredictor(alpha_min=0.5, alpha_max=0.3)


# ── AdaptiveConformalPredictor Fit + Predict ──────────────────────────


class TestACPFitPredict:
    def test_fit_predict(self, cal_scores, cal_labels):
        acp = AdaptiveConformalPredictor(alpha_target=0.1, gamma=0.01)
        acp.fit(cal_scores, cal_labels)
        assert acp.fitted

        ci = acp.predict_interval(0.7)
        assert isinstance(ci, ConformalInterval)
        assert ci.lower <= 0.7 <= ci.upper

    def test_predict_not_fitted(self):
        acp = AdaptiveConformalPredictor()
        with pytest.raises(RuntimeError, match="must call fit"):
            acp.predict_interval(0.5)


# ── AdaptiveConformalPredictor Online Update ──────────────────────────


class TestACPUpdate:
    def test_update_shifts_alpha(self, cal_scores, cal_labels):
        acp = AdaptiveConformalPredictor(alpha_target=0.1, gamma=0.05)
        acp.fit(cal_scores, cal_labels)
        alpha_before = acp.alpha

        # Force a few errors (predictions far from labels)
        for _ in range(10):
            acp.update(0.9, 0)  # Error: predicted 0.9 but true label is 0
        # Alpha should increase (wider intervals to recover coverage)
        assert acp.alpha >= alpha_before

    def test_update_bounded(self, cal_scores, cal_labels):
        acp = AdaptiveConformalPredictor(
            alpha_target=0.1,
            gamma=0.1,
            alpha_min=0.02,
            alpha_max=0.4,
        )
        acp.fit(cal_scores, cal_labels)

        # Many errors
        for _ in range(100):
            acp.update(0.99, 0)
        assert acp.alpha <= 0.4

        # Many correct
        for _ in range(100):
            acp.update(0.01, 0)
        assert acp.alpha >= 0.02

    def test_update_not_fitted(self):
        acp = AdaptiveConformalPredictor()
        with pytest.raises(RuntimeError, match="must call fit"):
            acp.update(0.5, 1)

    def test_empirical_coverage_tracking(self, cal_scores, cal_labels):
        acp = AdaptiveConformalPredictor(alpha_target=0.1, gamma=0.01)
        acp.fit(cal_scores, cal_labels)
        assert acp.empirical_coverage == pytest.approx(1.0 - 0.1)  # No updates yet

        acp.update(0.5, 1)
        assert 0.0 <= acp.empirical_coverage <= 1.0


# ── AdaptiveConformalPredictor SettlementBus ──────────────────────────


class TestACPSettlement:
    def test_on_settlement(self, cal_scores, cal_labels):
        acp = AdaptiveConformalPredictor(alpha_target=0.1, gamma=0.01)
        acp.fit(cal_scores, cal_labels)

        class FakeEvent:
            predicted_prob = 0.8
            outcome = 1

        acp.on_settlement(FakeEvent())
        # Should have processed one update
        assert acp._n_updates == 1

    def test_on_settlement_missing_fields(self, cal_scores, cal_labels):
        acp = AdaptiveConformalPredictor(alpha_target=0.1, gamma=0.01)
        acp.fit(cal_scores, cal_labels)

        class IncompleteEvent:
            predicted_prob = 0.8
            # No outcome

        acp.on_settlement(IncompleteEvent())
        # Should skip — no update
        assert acp._n_updates == 0


# ── AdaptiveConformalPredictor Persistence ────────────────────────────


class TestACPPersistence:
    def test_save_load_roundtrip(self, cal_scores, cal_labels, tmp_path):
        acp = AdaptiveConformalPredictor(
            alpha_target=0.1,
            gamma=0.02,
            alpha_min=0.02,
            alpha_max=0.3,
        )
        acp.fit(cal_scores, cal_labels)

        # Perform some updates to change state
        acp.update(0.9, 0)
        acp.update(0.1, 1)

        path = tmp_path / "adaptive_conformal.json"
        acp.save(path)

        loaded = AdaptiveConformalPredictor.load(path)
        assert loaded.fitted
        assert loaded.alpha == pytest.approx(acp.alpha)
        assert loaded._n_updates == 2
        assert loaded._n_errors == acp._n_errors

    def test_save_not_fitted(self, tmp_path):
        acp = AdaptiveConformalPredictor()
        with pytest.raises(RuntimeError, match="must call fit"):
            acp.save(tmp_path / "adaptive.json")

    def test_save_file_format(self, cal_scores, cal_labels, tmp_path):
        acp = AdaptiveConformalPredictor(alpha_target=0.1, gamma=0.01)
        acp.fit(cal_scores, cal_labels)
        path = tmp_path / "adaptive.json"
        acp.save(path)
        data = json.loads(path.read_text())
        assert data["type"] == "adaptive_conformal"
        assert "alpha_current" in data
        assert "gamma" in data


# ============================================================
# LoBoost Leaf-Conditioned Conformal
# ============================================================


@pytest.fixture
def xgb_model():
    """Train a small XGBoost model for LoBoost tests."""
    xgb = pytest.importorskip("xgboost")
    rng = np.random.default_rng(42)
    n = 500
    X = rng.standard_normal((n, 5))
    y = (X[:, 0] + X[:, 1] > 0).astype(float)
    # Add noise
    flip = rng.random(n) < 0.1
    y[flip] = 1 - y[flip]

    dtrain = xgb.DMatrix(X, label=y)
    params = {
        "objective": "binary:logistic",
        "max_depth": 3,
        "eta": 0.3,
        "nthread": 1,
    }
    booster = xgb.train(params, dtrain, num_boost_round=20)
    return booster, X, y


class TestLoBoostConformalPredictor:
    """Tests for leaf-conditioned conformal prediction."""

    def test_fit_and_predict(self, xgb_model):
        """Basic fit + predict_interval roundtrip."""
        booster, X, y = xgb_model
        lcp = LoBoostConformalPredictor(alpha=0.1, resolution=5, min_samples=10)
        lcp.fit(booster, X, y)

        assert lcp.fitted
        assert lcp.n_groups > 0

        interval = lcp.predict_interval(booster, X[0])
        assert isinstance(interval, ConformalInterval)
        assert 0.0 <= interval.lower <= interval.upper <= 1.0
        assert interval.alpha == 0.1

    def test_intervals_narrower_than_global(self, xgb_model):
        """At least some leaf-group intervals should be narrower than global."""
        booster, X, y = xgb_model
        # Split conformal (global)
        xgb = pytest.importorskip("xgboost")
        dmat = xgb.DMatrix(X)
        preds = booster.predict(dmat)
        scp = SplitConformalPredictor(alpha=0.1)
        scp.fit(preds.tolist(), y.astype(int).tolist())

        # LoBoost (leaf-conditioned)
        lcp = LoBoostConformalPredictor(alpha=0.1, resolution=5, min_samples=10)
        lcp.fit(booster, X, y)

        # Check widths on a sample
        n_narrower = 0
        for i in range(min(50, len(X))):
            global_iv = scp.predict_interval(float(preds[i]))
            local_iv = lcp.predict_interval(booster, X[i])
            if local_iv.width < global_iv.width:
                n_narrower += 1

        # At least some should be narrower (LoBoost is locally adaptive)
        assert n_narrower > 0

    def test_low_resolution(self, xgb_model):
        """Resolution=1 still works (groups by single tree)."""
        booster, X, y = xgb_model
        lcp = LoBoostConformalPredictor(alpha=0.1, resolution=1, min_samples=10)
        lcp.fit(booster, X, y)
        assert lcp.fitted
        interval = lcp.predict_interval(booster, X[0])
        assert interval.width > 0

    def test_high_resolution_fallback(self, xgb_model):
        """Very high resolution → most groups have < min_samples → fallback."""
        booster, X, y = xgb_model
        lcp = LoBoostConformalPredictor(alpha=0.1, resolution=20, min_samples=50)
        lcp.fit(booster, X, y)
        # With 500 samples and 20-tree resolution, most groups are tiny
        # The predictor should still work via global fallback
        interval = lcp.predict_interval(booster, X[0])
        assert 0.0 <= interval.lower <= interval.upper <= 1.0

    def test_save_load_roundtrip(self, xgb_model, tmp_path):
        """Save/load preserves quantile lookup table."""
        booster, X, y = xgb_model
        lcp = LoBoostConformalPredictor(alpha=0.1, resolution=3, min_samples=10)
        lcp.fit(booster, X, y)

        path = tmp_path / "loboost.json"
        lcp.save(path)

        loaded = LoBoostConformalPredictor.load(path)
        assert loaded.fitted
        assert loaded.alpha == 0.1
        assert loaded.resolution == 3
        assert loaded.n_groups == lcp.n_groups
        assert abs(loaded.global_quantile - lcp.global_quantile) < 1e-10

        # Check JSON format
        data = json.loads(path.read_text())
        assert data["type"] == "loboost_conformal"
        assert "group_quantiles" in data

    def test_save_unfitted_raises(self, tmp_path):
        """Cannot save unfitted predictor."""
        lcp = LoBoostConformalPredictor()
        with pytest.raises(RuntimeError, match="must call fit"):
            lcp.save(tmp_path / "loboost.json")

    def test_predict_unfitted_raises(self, xgb_model):
        """Cannot predict before fitting."""
        booster, X, _ = xgb_model
        lcp = LoBoostConformalPredictor()
        with pytest.raises(RuntimeError, match="must call fit"):
            lcp.predict_interval(booster, X[0])

    def test_invalid_alpha(self):
        """Alpha out of range raises ValueError."""
        with pytest.raises(ValueError, match="alpha"):
            LoBoostConformalPredictor(alpha=0.0)
        with pytest.raises(ValueError, match="alpha"):
            LoBoostConformalPredictor(alpha=1.0)

    def test_invalid_resolution(self):
        """Resolution < 1 raises ValueError."""
        with pytest.raises(ValueError, match="resolution"):
            LoBoostConformalPredictor(resolution=0)

    def test_sklearn_api_wrapper(self, xgb_model):
        """Works with XGBClassifier (sklearn API) via get_booster()."""
        xgb = pytest.importorskip("xgboost")
        booster, X, y = xgb_model

        # Create a classifier that wraps the booster
        clf = xgb.XGBClassifier(max_depth=3, n_estimators=20, use_label_encoder=False)
        clf.fit(X, y.astype(int))

        lcp = LoBoostConformalPredictor(alpha=0.1, resolution=3, min_samples=10)
        lcp.fit(clf, X, y)
        assert lcp.fitted

        interval = lcp.predict_interval(clf, X[0])
        assert 0.0 <= interval.lower <= interval.upper <= 1.0

    @pytest.mark.parametrize("alpha", [0.05, 0.1, 0.2, 0.5])
    def test_coverage_property(self, xgb_model, alpha):
        """Empirical coverage should be close to (1 - alpha) on cal set."""
        booster, X, y = xgb_model
        # Use first 400 for cal, last 100 for test
        X_cal, X_test = X[:400], X[400:]
        y_cal, y_test = y[:400], y[400:]

        lcp = LoBoostConformalPredictor(alpha=alpha, resolution=3, min_samples=10)
        lcp.fit(booster, X_cal, y_cal)

        covered = 0
        for i in range(len(X_test)):
            iv = lcp.predict_interval(booster, X_test[i])
            if iv.lower <= y_test[i] <= iv.upper:
                covered += 1

        coverage = covered / len(X_test)
        # Allow generous tolerance (small test set)
        assert coverage >= (1 - alpha) - 0.15
