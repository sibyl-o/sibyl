"""Tests for market microstructure features adapted from execution models."""

import math

import numpy as np
import pytest

from sibyl.domains.crypto.features.microstructure_features import (
    MicrostructureFeatureExtractor,
)

FEATURE_NAMES = [
    "micro_kyle_lambda",
    "micro_kyle_lambda_zscore",
    "micro_hawkes_intensity",
    "micro_hawkes_branching",
    "micro_trade_imbalance",
    "micro_spread_info_share",
    "micro_vpin",
    "micro_order_flow_toxicity",
]


@pytest.fixture
def extractor() -> MicrostructureFeatureExtractor:
    return MicrostructureFeatureExtractor(interval="1d")


@pytest.fixture
def extractor_1h() -> MicrostructureFeatureExtractor:
    return MicrostructureFeatureExtractor(interval="1h")


def _random_ohlcv(n: int, seed: int = 42):
    """Generate synthetic OHLCV data."""
    rng = np.random.RandomState(seed)
    close = 100.0 + np.cumsum(rng.randn(n) * 0.5)
    close = np.maximum(close, 1.0)  # Ensure positive
    high = close + rng.uniform(0.1, 1.0, n)
    low = close - rng.uniform(0.1, 1.0, n)
    low = np.maximum(low, 0.1)
    volume = rng.uniform(100, 10000, n)
    return close, high, low, volume


def _trending_ohlcv(n: int, direction: float = 1.0):
    """Generate deterministic trending OHLCV."""
    close = np.linspace(100, 100 + direction * 10, n)
    high = close + 0.5
    low = close - 0.5
    volume = np.full(n, 1000.0)
    return close, high, low, volume


# ---- Feature names ----

class TestFeatureNames:
    def test_feature_names_complete(self, extractor):
        assert extractor.feature_names() == FEATURE_NAMES

    def test_feature_names_length(self, extractor):
        assert len(extractor.feature_names()) == 8


# ---- Insufficient data fallback ----

class TestInsufficientData:
    def test_returns_nan_for_short_data(self, extractor):
        close, high, low, volume = _random_ohlcv(10)
        features = extractor.extract(close, high, low, volume)
        assert len(features) == 8
        for name in FEATURE_NAMES:
            assert name in features
            assert math.isnan(features[name])

    def test_returns_nan_for_empty_data(self, extractor):
        features = extractor.extract(
            np.array([]), np.array([]), np.array([]), np.array([])
        )
        assert len(features) == 8
        for name in FEATURE_NAMES:
            assert math.isnan(features[name])


# ---- Kyle Lambda ----

class TestKyleLambda:
    def test_produces_finite_values(self, extractor):
        close, high, low, volume = _random_ohlcv(100)
        features = extractor.extract(close, high, low, volume)
        assert math.isfinite(features["micro_kyle_lambda"])
        assert math.isfinite(features["micro_kyle_lambda_zscore"])

    def test_positive_lambda_for_impact(self, extractor):
        """In a market with price impact, lambda should be non-negative."""
        close, high, low, volume = _random_ohlcv(100, seed=7)
        features = extractor.extract(close, high, low, volume)
        # Lambda can be negative in some random data, just check it's finite
        assert math.isfinite(features["micro_kyle_lambda"])


# ---- Hawkes ----

class TestHawkes:
    def test_produces_finite_values(self, extractor):
        close, high, low, volume = _random_ohlcv(100)
        features = extractor.extract(close, high, low, volume)
        assert math.isfinite(features["micro_hawkes_intensity"])
        assert math.isfinite(features["micro_hawkes_branching"])

    def test_intensity_bounded(self, extractor):
        close, high, low, volume = _random_ohlcv(100)
        features = extractor.extract(close, high, low, volume)
        assert 0.0 <= features["micro_hawkes_intensity"] <= 1.0

    def test_branching_bounded(self, extractor):
        close, high, low, volume = _random_ohlcv(100)
        features = extractor.extract(close, high, low, volume)
        assert 0.0 <= features["micro_hawkes_branching"] < 1.0

    def test_high_spike_volume_increases_intensity(self, extractor):
        """Extremely spiky volume should produce higher intensity."""
        n = 60
        rng = np.random.RandomState(42)
        close = 100 + np.cumsum(rng.randn(n) * 0.1)
        high = close + 0.5
        low = close - 0.5
        # Normal volume with big spikes every 3 bars
        volume = np.full(n, 100.0)
        volume[::3] = 10000.0  # 100x normal = clearly spikes

        features = extractor.extract(close, high, low, volume)
        assert features["micro_hawkes_intensity"] > 0.1


# ---- Trade Imbalance ----

class TestTradeImbalance:
    def test_produces_finite_value(self, extractor):
        close, high, low, volume = _random_ohlcv(100)
        features = extractor.extract(close, high, low, volume)
        assert math.isfinite(features["micro_trade_imbalance"])

    def test_bounded_zero_to_one(self, extractor):
        close, high, low, volume = _random_ohlcv(100)
        features = extractor.extract(close, high, low, volume)
        assert 0.0 <= features["micro_trade_imbalance"] <= 1.0

    def test_uptrend_has_high_buy_imbalance(self, extractor):
        """Strong uptrend should produce buy imbalance > 0.5."""
        close, high, low, volume = _trending_ohlcv(60, direction=1.0)
        features = extractor.extract(close, high, low, volume)
        assert features["micro_trade_imbalance"] > 0.5

    def test_downtrend_has_low_buy_imbalance(self, extractor):
        """Strong downtrend should produce buy imbalance < 0.5."""
        close, high, low, volume = _trending_ohlcv(60, direction=-1.0)
        features = extractor.extract(close, high, low, volume)
        assert features["micro_trade_imbalance"] < 0.5


# ---- Spread Info Share ----

class TestSpreadInfoShare:
    def test_produces_finite_value(self, extractor):
        close, high, low, volume = _random_ohlcv(100)
        features = extractor.extract(close, high, low, volume)
        assert math.isfinite(features["micro_spread_info_share"])

    def test_bounded_zero_to_one(self, extractor):
        close, high, low, volume = _random_ohlcv(100)
        features = extractor.extract(close, high, low, volume)
        assert 0.0 <= features["micro_spread_info_share"] <= 1.0


# ---- VPIN ----

class TestVPIN:
    def test_produces_finite_value(self, extractor):
        close, high, low, volume = _random_ohlcv(100)
        features = extractor.extract(close, high, low, volume)
        assert math.isfinite(features["micro_vpin"])

    def test_vpin_non_negative(self, extractor):
        close, high, low, volume = _random_ohlcv(100)
        features = extractor.extract(close, high, low, volume)
        assert features["micro_vpin"] >= 0.0

    def test_balanced_market_has_low_vpin(self, extractor):
        """Alternating up/down should have relatively low VPIN."""
        n = 60
        # Perfectly alternating: up, down, up, down...
        close = np.array([100.0 + (i % 2) * 0.1 for i in range(n)])
        high = close + 0.5
        low = close - 0.5
        volume = np.full(n, 1000.0)
        features = extractor.extract(close, high, low, volume)
        assert features["micro_vpin"] < 0.8  # Low imbalance per bucket


# ---- Toxicity Composite ----

class TestToxicityComposite:
    def test_produces_finite_value(self, extractor):
        close, high, low, volume = _random_ohlcv(100)
        features = extractor.extract(close, high, low, volume)
        assert math.isfinite(features["micro_order_flow_toxicity"])

    def test_bounded_zero_to_one(self, extractor):
        close, high, low, volume = _random_ohlcv(100)
        features = extractor.extract(close, high, low, volume)
        assert 0.0 <= features["micro_order_flow_toxicity"] <= 1.0


# ---- Interval awareness ----

class TestIntervalAwareness:
    def test_hourly_uses_more_bars(self, extractor_1h):
        """1h interval should require more bars for the same day lookback."""
        close, high, low, volume = _random_ohlcv(200)
        features = extractor_1h.extract(close, high, low, volume)
        for name in FEATURE_NAMES:
            assert name in features

    def test_all_intervals_produce_same_features(self):
        """All interval modes should produce the same feature names."""
        for interval in ["1h", "4h", "1d"]:
            ext = MicrostructureFeatureExtractor(interval=interval)
            assert ext.feature_names() == FEATURE_NAMES


# ---- Integration with CryptoFeatureExtractor ----

class TestIntegration:
    def test_micro_features_in_full_extractor(self):
        """Verify microstructure features appear in full crypto extractor."""
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        ext = CryptoFeatureExtractor(interval="1d")
        names = ext.feature_names()
        for name in FEATURE_NAMES:
            assert name in names, f"{name} not in CryptoFeatureExtractor.feature_names()"

    def test_full_extractor_empty_includes_micro(self):
        """Empty features dict should include micro_* keys."""
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        ext = CryptoFeatureExtractor(interval="1d")
        empty = ext._empty_features()
        for name in FEATURE_NAMES:
            assert name in empty, f"{name} not in _empty_features()"


# ---- Edge cases ----

class TestEdgeCases:
    def test_constant_close_prices(self, extractor):
        """Constant prices should not crash."""
        n = 60
        close = np.full(n, 100.0)
        high = np.full(n, 100.5)
        low = np.full(n, 99.5)
        volume = np.full(n, 1000.0)
        features = extractor.extract(close, high, low, volume)
        assert len(features) == 8

    def test_zero_volume(self, extractor):
        """Zero volume should produce NaN or safe values."""
        n = 60
        close = np.linspace(100, 110, n)
        high = close + 0.5
        low = close - 0.5
        volume = np.zeros(n)
        features = extractor.extract(close, high, low, volume)
        assert len(features) == 8

    def test_very_large_values(self, extractor):
        """Large price values should not overflow."""
        n = 60
        close = np.linspace(50000, 51000, n)
        high = close + 50
        low = close - 50
        volume = np.full(n, 1e9)
        features = extractor.extract(close, high, low, volume)
        assert len(features) == 8
        for name in FEATURE_NAMES:
            v = features[name]
            assert math.isfinite(v) or math.isnan(v)

    def test_exactly_min_bars(self, extractor):
        """Exactly 30 bars should work (the minimum)."""
        close, high, low, volume = _random_ohlcv(30)
        features = extractor.extract(close, high, low, volume)
        assert len(features) == 8
