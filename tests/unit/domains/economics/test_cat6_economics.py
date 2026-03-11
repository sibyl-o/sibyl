"""Tests for Category 6 economics feature additions.

Covers Items 6.2 (FOMC pre-drift), 6.4 (2Y Treasury ROC),
6.8 (LEI proxy), 6.13 (market price of risk).
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.economics.features import EconomicsFeatureExtractor


@pytest.fixture
def extractor():
    return EconomicsFeatureExtractor()


def _make_macro() -> dict[str, pd.DataFrame]:
    """Create mock FRED macro data with 300 observations."""
    dates = pd.date_range("2025-01-01", periods=300, freq="D", tz="UTC")
    rng = np.random.default_rng(42)

    def _series(base, noise=0.1):
        vals = base + np.cumsum(rng.normal(0, noise, 300))
        return pd.DataFrame({"timestamp": dates, "value": vals})

    return {
        "DFF": _series(5.0, 0.01),
        "DGS10": _series(4.0, 0.05),
        "DGS2": _series(3.5, 0.05),
        "VIXCLS": _series(20.0, 1.0),
        "DTWEXBGS": _series(100.0, 0.5),
        "ICSA": _series(220_000, 5000),
        "CCSA": _series(1_800_000, 10000),
        "MANEMP": _series(12_800, 10),
        "IPMAN": _series(100, 0.5),
        "T10YIE": _series(2.3, 0.05),
        "T5YIFR": _series(2.2, 0.05),
        "BAMLH0A0HYM2": _series(4.0, 0.1),
        "UNRATE": _series(3.7, 0.05),
        "CPIAUCSL": _series(310, 0.3),
        "GDPC1": _series(22_000, 50),
        "PAYEMS": _series(157_000, 100),
        "PCE": _series(280, 0.3),
    }


class TestCat6EconomicsFeatureNames:
    def test_new_features_in_names(self, extractor):
        names = extractor.feature_names()
        for feat in ["fomc_pre_drift_24h", "tnote_2y_roc_12m",
                      "market_price_of_risk", "lei_proxy"]:
            assert feat in names, f"{feat} missing"

    def test_feature_count_71(self, extractor):
        assert len(extractor.feature_names()) == 75


class TestFOMCPreDrift:
    """Item 6.2: FOMC pre-announcement drift."""

    def test_24h_before_fomc(self, extractor):
        """Within 24h before FOMC → 1.0."""
        # FOMC meeting Jan 28, 2026 at 18:00 UTC
        # 12h before → Jan 28, 2026, 06:00 UTC
        as_of = datetime(2026, 1, 28, 6, 0, tzinfo=timezone.utc)
        macro = _make_macro()
        features = extractor.extract(macro, as_of)
        assert features["fomc_pre_drift_24h"] == 1.0

    def test_48h_before_fomc(self, extractor):
        """More than 24h before FOMC → 0.0."""
        as_of = datetime(2026, 1, 26, 6, 0, tzinfo=timezone.utc)
        macro = _make_macro()
        features = extractor.extract(macro, as_of)
        assert features["fomc_pre_drift_24h"] == 0.0


class TestTreasuryMomentum:
    """Item 6.4: 2Y Treasury 12M rate of change."""

    def test_tnote_2y_roc_with_data(self, extractor):
        """With 260+ obs, ROC should be non-NaN."""
        macro = _make_macro()
        as_of = datetime(2025, 10, 27, 12, 0, tzinfo=timezone.utc)
        features = extractor.extract(macro, as_of)
        assert not math.isnan(features["tnote_2y_roc_12m"])

    def test_tnote_2y_roc_no_data(self, extractor):
        """Without macro data, should be NaN."""
        features = extractor.extract(None, datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc))
        assert math.isnan(features["tnote_2y_roc_12m"])


class TestMarketPriceOfRisk:
    """Item 6.13: MPR from yield curve."""

    def test_mpr_with_data(self, extractor):
        macro = _make_macro()
        as_of = datetime(2025, 10, 27, 12, 0, tzinfo=timezone.utc)
        features = extractor.extract(macro, as_of)
        # MPR = (10Y - 2Y) / vol(10Y) — should be finite
        assert not math.isnan(features["market_price_of_risk"])

    def test_mpr_no_data(self, extractor):
        features = extractor.extract(None, datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc))
        assert math.isnan(features["market_price_of_risk"])


class TestLEIProxy:
    """Item 6.8: LEI proxy from FRED leading indicators."""

    def test_lei_proxy_with_data(self, extractor):
        macro = _make_macro()
        as_of = datetime(2025, 10, 27, 12, 0, tzinfo=timezone.utc)
        features = extractor.extract(macro, as_of)
        assert not math.isnan(features["lei_proxy"])

    def test_lei_proxy_no_data(self, extractor):
        features = extractor.extract(None, datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc))
        assert math.isnan(features["lei_proxy"])
