"""Tests for cross-domain economics features in crypto extractor."""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor


_ECON_FEATURES = [
    "econ_rate_momentum",
    "econ_yield_spread_change",
    "econ_inflation_momentum",
    "econ_hawkish_prob",
    "econ_cpi_surprise_z",
    "econ_fed_sentiment",
]


@pytest.fixture
def extractor():
    return CryptoFeatureExtractor(interval="1d")


@pytest.fixture
def sample_prices():
    """Minimal OHLCV DataFrame for feature extraction."""
    n = 100
    rng = np.random.default_rng(42)
    close = 50000 + np.cumsum(rng.normal(0, 100, n))
    ts = pd.date_range("2025-01-01", periods=n, freq="D", tz=timezone.utc)
    return pd.DataFrame(
        {
            "timestamp": ts,
            "open": close - 50,
            "high": close + 100,
            "low": close - 100,
            "close": close,
            "volume": rng.uniform(1e8, 1e9, n),
        }
    )


@pytest.fixture
def sample_metadata():
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id="KXBTC-260601-T50000",
        extra={
            "asset": "BTC",
            "strike": 50000,
            "expiry_year": 2026,
            "expiry_month": 6,
            "expiry_day": 1,
            "direction": "above",
        },
    )


class TestCrossDomainEconFeatures:
    """Tests for econ→crypto cross-domain features."""

    def test_features_in_feature_names(self, extractor):
        """All 6 econ features should be in the feature name list."""
        names = extractor.feature_names()
        for feat in _ECON_FEATURES:
            assert feat in names, f"Missing feature: {feat}"

    def test_features_are_supplementary(self, extractor):
        """Econ features should NOT be in core features."""
        core = extractor.core_feature_names()
        for feat in _ECON_FEATURES:
            assert feat not in core

    def test_no_econ_data_gives_nan(self, extractor, sample_prices, sample_metadata):
        """Without cross_domain_econ, all 6 features should be NaN."""
        features = extractor.extract(
            sample_prices,
            sample_metadata,
            datetime(2025, 4, 1, tzinfo=timezone.utc),
        )
        for feat in _ECON_FEATURES:
            assert np.isnan(features[feat]), f"{feat} should be NaN"

    def test_econ_data_populates_features(self, extractor, sample_prices, sample_metadata):
        """Providing cross_domain_econ should populate features."""
        econ_data = {
            "econ_rate_momentum": -0.25,
            "econ_yield_spread_change": 0.1,
            "econ_inflation_momentum": 0.05,
            "econ_hawkish_prob": 0.7,
            "econ_cpi_surprise_z": 1.2,
            "econ_fed_sentiment": -0.3,
        }
        features = extractor.extract(
            sample_prices,
            sample_metadata,
            datetime(2025, 4, 1, tzinfo=timezone.utc),
            cross_domain_econ=econ_data,
        )
        for feat, val in econ_data.items():
            assert features[feat] == val

    def test_partial_econ_data_fills_missing_with_nan(
        self,
        extractor,
        sample_prices,
        sample_metadata,
    ):
        """Partial econ data should give NaN for missing keys."""
        econ_data = {"econ_rate_momentum": 0.5}
        features = extractor.extract(
            sample_prices,
            sample_metadata,
            datetime(2025, 4, 1, tzinfo=timezone.utc),
            cross_domain_econ=econ_data,
        )
        assert features["econ_rate_momentum"] == 0.5
        assert np.isnan(features["econ_hawkish_prob"])

    def test_feature_count_increased(self, extractor):
        """Total feature count should include the 6 new econ features."""
        names = extractor.feature_names()
        for feat in _ECON_FEATURES:
            assert feat in names
        # Sanity: should be >= 170 (base count is 170)
        assert len(names) >= 170
