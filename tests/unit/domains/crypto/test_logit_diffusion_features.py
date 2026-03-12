"""Tests for logit diffusion features in crypto extractor."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor


def _make_prices(n: int = 200, interval: str = "1h") -> pd.DataFrame:
    """Create synthetic OHLCV DataFrame."""
    now = datetime.now(UTC)
    timestamps = [now - timedelta(hours=n - i) for i in range(n)]
    rng = np.random.default_rng(42)
    close = 50000 + np.cumsum(rng.standard_normal(n) * 500)
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": close - rng.uniform(50, 200, n),
            "high": close + rng.uniform(0, 300, n),
            "low": close - rng.uniform(0, 300, n),
            "close": close,
            "volume": rng.uniform(100, 1000, n),
        }
    )


def _make_metadata() -> ContractMetadata:
    """Create a crypto contract metadata."""
    return ContractMetadata(
        domain="crypto",
        contract_type="price",
        raw_id="BTC-above-50000-24h",
        extra={
            "asset": "BTC",
            "direction": "above",
            "threshold": 50000,
            "expiry": (datetime.now(UTC) + timedelta(hours=24)).isoformat(),
        },
    )


class TestLogitDiffusionFeatures:
    """Verify logit diffusion features are extracted correctly."""

    def test_feature_names_include_logit(self):
        """Extractor should list all 4 logit diffusion features."""
        ext = CryptoFeatureExtractor(interval="1h")
        names = ext.feature_names()
        assert "logit_sigma" in names
        assert "logit_jump_intensity" in names
        assert "logit_total_vol" in names
        assert "logit_post_jump" in names

    def test_logit_features_nan_with_insufficient_data(self):
        """With too few bars, logit features should be NaN."""
        ext = CryptoFeatureExtractor(interval="1h")
        prices = _make_prices(n=5)
        metadata = _make_metadata()
        features = ext.extract(prices, metadata, datetime.now(UTC))
        assert math.isnan(features["logit_sigma"])
        assert math.isnan(features["logit_jump_intensity"])

    def test_logit_features_computed_with_sufficient_data(self):
        """With enough bars, logit features should be numeric."""
        ext = CryptoFeatureExtractor(interval="1h")
        prices = _make_prices(n=200)
        metadata = _make_metadata()
        features = ext.extract(prices, metadata, datetime.now(UTC))
        # logit_sigma should be a positive number (not NaN)
        assert not math.isnan(features["logit_sigma"])
        assert features["logit_sigma"] > 0
        assert features["logit_total_vol"] >= features["logit_sigma"]
        assert features["logit_post_jump"] in (0.0, 1.0)
