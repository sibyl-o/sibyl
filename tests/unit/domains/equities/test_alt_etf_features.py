"""Tests for Cat 13.4 Alt-ETF 5-day reversal features."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.extractor import EquitiesFeatureExtractor


@pytest.fixture()
def extractor():
    return EquitiesFeatureExtractor()


class TestAltETFFeatures:
    """Alt-ETF 5-day high/low reversal features."""

    def test_at_5d_high(self, extractor):
        """Close at 5-day max → flag=1."""
        close = [100.0, 101.0, 102.0, 101.0, 103.0]
        prices = pd.DataFrame({"close": close})
        features = extractor._cat13_alt_etf_features(prices)
        assert features["alt_etf_at_5d_high"] == 1.0
        assert features["alt_etf_at_5d_low"] == 0.0

    def test_at_5d_low(self, extractor):
        """Close at 5-day min → flag=1."""
        close = [103.0, 102.0, 101.0, 100.5, 99.0]
        prices = pd.DataFrame({"close": close})
        features = extractor._cat13_alt_etf_features(prices)
        assert features["alt_etf_at_5d_high"] == 0.0
        assert features["alt_etf_at_5d_low"] == 1.0

    def test_middle_of_range(self, extractor):
        """Close in middle of 5-day range → both 0."""
        close = [100.0, 105.0, 102.0, 99.0, 101.0]
        prices = pd.DataFrame({"close": close})
        features = extractor._cat13_alt_etf_features(prices)
        assert features["alt_etf_at_5d_high"] == 0.0
        assert features["alt_etf_at_5d_low"] == 0.0

    def test_insufficient_data(self, extractor):
        """Fewer than 5 bars → NaN."""
        close = [100.0, 101.0, 102.0]
        prices = pd.DataFrame({"close": close})
        features = extractor._cat13_alt_etf_features(prices)
        assert np.isnan(features["alt_etf_at_5d_high"])
        assert np.isnan(features["alt_etf_at_5d_low"])

    def test_none_prices(self, extractor):
        """None prices → NaN."""
        features = extractor._cat13_alt_etf_features(None)
        assert np.isnan(features["alt_etf_at_5d_high"])
        assert np.isnan(features["alt_etf_at_5d_low"])
