"""Tests for momentum speed mixing in equities extractor (Cat 14.4)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.extractor import EquitiesFeatureExtractor


@pytest.fixture()
def extractor():
    return EquitiesFeatureExtractor()


class TestEquitiesMomentumBlend:
    """_momentum_blend_features for equities domain."""

    def test_sufficient_data(self, extractor):
        """With 253+ bars, should produce valid features."""
        n = 300
        close = np.linspace(100.0, 150.0, n)
        prices = pd.DataFrame({"close": close})
        features = extractor._momentum_blend_features(prices, None)
        assert not np.isnan(features["momentum_blend_3m_12m"])
        assert features["momentum_speed_regime"] in (0.0, 1.0, 2.0)

    def test_insufficient_data(self, extractor):
        """Fewer than 253 bars → NaN."""
        close = np.linspace(100.0, 150.0, 100)
        prices = pd.DataFrame({"close": close})
        features = extractor._momentum_blend_features(prices, None)
        assert np.isnan(features["momentum_blend_3m_12m"])
        assert np.isnan(features["momentum_speed_regime"])

    def test_vix_high_fast_regime(self, extractor):
        """VIX > 25 → fast regime (regime=2)."""
        n = 300
        close = np.linspace(100.0, 150.0, n)
        prices = pd.DataFrame({"close": close})
        # H9 FIX: Use "VIXCLS" key (FRED series ID), not "vix".
        macro = {"VIXCLS": pd.DataFrame({"value": [30.0]})}
        features = extractor._momentum_blend_features(prices, macro)
        assert features["momentum_speed_regime"] == 2.0

    def test_vix_low_slow_regime(self, extractor):
        """VIX < 15 → slow regime (regime=0)."""
        n = 300
        close = np.linspace(100.0, 150.0, n)
        prices = pd.DataFrame({"close": close})
        # H9 FIX: Use "VIXCLS" key (FRED series ID), not "vix".
        macro = {"VIXCLS": pd.DataFrame({"value": [12.0]})}
        features = extractor._momentum_blend_features(prices, macro)
        assert features["momentum_speed_regime"] == 0.0

    def test_none_prices(self, extractor):
        """None prices → NaN."""
        features = extractor._momentum_blend_features(None, None)
        assert np.isnan(features["momentum_blend_3m_12m"])
        assert np.isnan(features["momentum_speed_regime"])
