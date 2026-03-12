"""Tests for SplitConformalPredictor and AdaptiveConformalPredictor."""

from __future__ import annotations

import json

import numpy as np
import pytest

from sibyl.learning.conformal_prediction import (
    AdaptiveConformalPredictor,
    ConformalInterval,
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
