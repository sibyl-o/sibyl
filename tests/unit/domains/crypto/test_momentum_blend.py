"""Tests for momentum speed mixing in crypto extractor (Cat 14.4)."""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor


@pytest.fixture()
def extractor():
    return CryptoFeatureExtractor(interval="1d")


class TestCryptoMomentumBlend:
    """_momentum_blend_features for crypto domain."""

    def test_sufficient_data(self, extractor):
        """With 253+ bars, should produce valid features."""
        n = 300
        close = np.linspace(100.0, 150.0, n)
        features = extractor._momentum_blend_features(close, None)
        assert not np.isnan(features["momentum_blend_3m_12m"])
        assert features["momentum_speed_regime"] in (0.0, 1.0, 2.0)

    def test_insufficient_data(self, extractor):
        """Fewer than 253 bars → NaN."""
        close = np.linspace(100.0, 150.0, 100)
        features = extractor._momentum_blend_features(close, None)
        assert np.isnan(features["momentum_blend_3m_12m"])
        assert np.isnan(features["momentum_speed_regime"])

    def test_high_vol_fast_regime(self, extractor):
        """High realized vol → fast regime (regime=2)."""
        rng = np.random.RandomState(42)
        n = 300
        # Create highly volatile series
        log_returns = rng.normal(0.001, 0.08, n - 1)
        prices = np.exp(np.concatenate([[np.log(100)], np.cumsum(log_returns)]))
        features = extractor._momentum_blend_features(prices, None)
        assert features["momentum_speed_regime"] == 2.0

    def test_low_vol_slow_regime(self, extractor):
        """Low realized vol → slow regime (regime=0)."""
        n = 300
        # Near-flat series with tiny noise
        close = 100.0 + np.arange(n) * 0.001
        features = extractor._momentum_blend_features(close, None)
        assert features["momentum_speed_regime"] == 0.0
