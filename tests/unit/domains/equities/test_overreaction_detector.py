"""Tests for OverreactionDetector price-sentiment divergence module."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.equities.overreaction_detector import (
    OverreactionConfig,
    OverreactionDetector,
    OverreactionSignal,
)


# ---------------------------------------------------------------------------
# TestConfig
# ---------------------------------------------------------------------------
class TestConfig:
    def test_defaults(self):
        cfg = OverreactionConfig()
        assert cfg.price_window == 5
        assert cfg.sentiment_window == 5
        assert cfg.divergence_threshold == 2.0
        assert cfg.lookback_days == 60
        assert cfg.decay_rate == 0.95

    def test_custom_values(self):
        cfg = OverreactionConfig(
            price_window=10,
            sentiment_window=3,
            divergence_threshold=1.5,
            lookback_days=30,
            decay_rate=0.9,
        )
        assert cfg.price_window == 10
        assert cfg.sentiment_window == 3
        assert cfg.divergence_threshold == 1.5
        assert cfg.lookback_days == 30
        assert cfg.decay_rate == 0.9

    def test_frozen(self):
        cfg = OverreactionConfig()
        with pytest.raises(AttributeError):
            cfg.price_window = 10


# ---------------------------------------------------------------------------
# TestSignal
# ---------------------------------------------------------------------------
class TestSignal:
    def test_creation(self):
        sig = OverreactionSignal(
            divergence_score=2.5,
            price_z=1.8,
            sentiment_z=-0.7,
            is_overreaction=True,
            direction="bullish_overreaction",
            confidence=0.62,
        )
        assert sig.divergence_score == 2.5
        assert sig.price_z == 1.8
        assert sig.direction == "bullish_overreaction"

    def test_mutable(self):
        sig = OverreactionSignal(
            divergence_score=0.0,
            price_z=0.0,
            sentiment_z=0.0,
            is_overreaction=False,
            direction="none",
            confidence=0.0,
        )
        sig.direction = "bullish_overreaction"
        assert sig.direction == "bullish_overreaction"


# ---------------------------------------------------------------------------
# TestDetect
# ---------------------------------------------------------------------------
class TestDetect:
    """Core detection logic."""

    def _make_arrays(self, *, n: int = 70, price_tail: float = 5.0, sent_tail: float = -1.0):
        """Helper: create arrays with a controllable tail divergence."""
        rng = np.random.RandomState(42)
        prices = rng.normal(0.0, 1.0, n)
        sentiments = rng.normal(0.0, 1.0, n)
        # Inject extreme tail values to force divergence.
        prices[-5:] = price_tail
        sentiments[-5:] = sent_tail
        return prices, sentiments

    def test_normal_divergence(self):
        prices, sentiments = self._make_arrays(price_tail=5.0, sent_tail=-3.0)
        det = OverreactionDetector()
        sig = det.detect(prices, sentiments)
        # Price up, sentiment down → large positive divergence.
        assert sig.divergence_score > 0
        assert sig.price_z > 0
        assert sig.sentiment_z < 0

    def test_no_divergence(self):
        rng = np.random.RandomState(99)
        arr = rng.normal(0.0, 1.0, 70)
        det = OverreactionDetector()
        sig = det.detect(arr, arr.copy())
        # Same data → divergence ~0.
        assert abs(sig.divergence_score) < 1.0
        assert sig.direction == "none"
        assert sig.is_overreaction is False

    def test_bullish_overreaction(self):
        prices, sentiments = self._make_arrays(price_tail=6.0, sent_tail=-2.0)
        det = OverreactionDetector()
        sig = det.detect(prices, sentiments)
        assert sig.is_overreaction is True
        assert sig.direction == "bullish_overreaction"

    def test_bearish_overreaction(self):
        prices, sentiments = self._make_arrays(price_tail=-6.0, sent_tail=2.0)
        det = OverreactionDetector()
        sig = det.detect(prices, sentiments)
        assert sig.is_overreaction is True
        assert sig.direction == "bearish_overreaction"
        assert sig.divergence_score < 0

    def test_short_arrays_return_neutral(self):
        det = OverreactionDetector()
        sig = det.detect(np.array([1.0, 2.0]), np.array([0.5, 0.3]))
        assert sig.price_z == 0.0
        assert sig.sentiment_z == 0.0
        assert sig.divergence_score == 0.0
        assert sig.is_overreaction is False
        assert sig.direction == "none"

    def test_constant_values_return_neutral(self):
        det = OverreactionDetector()
        prices = np.ones(70)
        sentiments = np.ones(70)
        sig = det.detect(prices, sentiments)
        assert sig.price_z == 0.0
        assert sig.sentiment_z == 0.0
        assert sig.is_overreaction is False

    def test_nan_inputs_handled(self):
        det = OverreactionDetector()
        prices = np.full(70, np.nan)
        sentiments = np.full(70, np.nan)
        sig = det.detect(prices, sentiments)
        assert sig.price_z == 0.0
        assert sig.sentiment_z == 0.0
        assert sig.is_overreaction is False

    def test_partial_nan_still_works(self):
        """Arrays with some NaN but enough clean data should still work."""
        rng = np.random.RandomState(7)
        prices = rng.normal(0, 1, 70)
        sentiments = rng.normal(0, 1, 70)
        prices[:10] = np.nan
        sentiments[:10] = np.nan
        # Force divergence in tail.
        prices[-5:] = 5.0
        sentiments[-5:] = -3.0
        det = OverreactionDetector()
        sig = det.detect(prices, sentiments)
        assert sig.divergence_score > 0


# ---------------------------------------------------------------------------
# TestExtractFeatures
# ---------------------------------------------------------------------------
class TestExtractFeatures:
    def test_correct_keys(self):
        rng = np.random.RandomState(0)
        prices = rng.normal(0, 1, 70)
        sentiments = rng.normal(0, 1, 70)
        det = OverreactionDetector()
        feats = det.extract_features(prices, sentiments)
        expected_keys = {
            "overreaction_divergence",
            "overreaction_price_z",
            "overreaction_sentiment_z",
            "overreaction_confidence",
            "overreaction_is_flag",
        }
        assert set(feats.keys()) == expected_keys

    def test_values_are_float(self):
        rng = np.random.RandomState(0)
        prices = rng.normal(0, 1, 70)
        sentiments = rng.normal(0, 1, 70)
        det = OverreactionDetector()
        feats = det.extract_features(prices, sentiments)
        for v in feats.values():
            assert isinstance(v, float)

    def test_flag_matches_signal(self):
        det = OverreactionDetector()
        prices = np.zeros(70)
        sentiments = np.zeros(70)
        feats = det.extract_features(prices, sentiments)
        assert feats["overreaction_is_flag"] == 0.0


# ---------------------------------------------------------------------------
# TestZScore
# ---------------------------------------------------------------------------
class TestZScore:
    def test_positive_zscore_for_high_tail(self):
        rng = np.random.RandomState(1)
        values = rng.normal(0, 1, 70)
        values[-5:] = 5.0
        det = OverreactionDetector()
        z = det._compute_zscore(values, window=5)
        assert z > 0

    def test_negative_zscore_for_low_tail(self):
        rng = np.random.RandomState(1)
        values = rng.normal(0, 1, 70)
        values[-5:] = -5.0
        det = OverreactionDetector()
        z = det._compute_zscore(values, window=5)
        assert z < 0

    def test_zero_std_returns_zero(self):
        det = OverreactionDetector()
        z = det._compute_zscore(np.ones(20), window=5)
        assert z == 0.0

    def test_too_short_returns_zero(self):
        det = OverreactionDetector()
        z = det._compute_zscore(np.array([1.0]), window=5)
        assert z == 0.0


# ---------------------------------------------------------------------------
# TestDivergence
# ---------------------------------------------------------------------------
class TestDivergence:
    def test_positive(self):
        det = OverreactionDetector()
        assert det._compute_divergence(3.0, -1.0) == 4.0

    def test_negative(self):
        det = OverreactionDetector()
        assert det._compute_divergence(-2.0, 1.0) == -3.0

    def test_zero(self):
        det = OverreactionDetector()
        assert det._compute_divergence(1.5, 1.5) == 0.0


# ---------------------------------------------------------------------------
# TestConfidence
# ---------------------------------------------------------------------------
class TestConfidence:
    def test_at_threshold_is_half(self):
        det = OverreactionDetector()
        # |divergence| == threshold → sigmoid(0) == 0.5
        conf = det._compute_confidence(2.0)
        assert conf == pytest.approx(0.5, abs=1e-6)

    def test_far_above_threshold_near_one(self):
        det = OverreactionDetector()
        conf = det._compute_confidence(10.0)
        assert conf > 0.99

    def test_below_threshold(self):
        det = OverreactionDetector()
        conf = det._compute_confidence(0.5)
        assert conf < 0.5

    def test_symmetric(self):
        det = OverreactionDetector()
        assert det._compute_confidence(3.0) == pytest.approx(
            det._compute_confidence(-3.0),
        )
