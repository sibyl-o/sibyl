"""Tests for crypto feature extractor."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor


@pytest.fixture
def extractor():
    return CryptoFeatureExtractor()


def _make_prices(n: int = 100, start_price: float = 50000.0) -> pd.DataFrame:
    """Generate synthetic daily OHLCV data."""
    rng = np.random.default_rng(42)
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
    closes = [start_price]
    for _ in range(n - 1):
        ret = rng.normal(0.001, 0.02)  # Slight upward drift
        closes.append(closes[-1] * (1 + ret))

    closes_arr = np.array(closes)
    return pd.DataFrame({
        "timestamp": pd.to_datetime(dates, utc=True),
        "open": closes_arr * (1 + rng.normal(0, 0.005, n)),
        "high": closes_arr * (1 + abs(rng.normal(0, 0.01, n))),
        "low": closes_arr * (1 - abs(rng.normal(0, 0.01, n))),
        "close": closes_arr,
        "volume": rng.uniform(100, 1000, n),
    })


def _make_meta(strike: int = 50000, days_out: int = 7) -> ContractMetadata:
    """Create test metadata."""
    expiry = datetime(2024, 6, 1, tzinfo=UTC)
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id="TEST-BTC",
        extra={
            "asset": "BTC",
            "strike": strike,
            "expiry_year": expiry.year,
            "expiry_month": expiry.month,
            "expiry_day": expiry.day,
        },
    )


class TestExtract:
    def test_returns_all_features(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        expected_names = extractor.feature_names()
        assert set(features.keys()) == set(expected_names)

    def test_feature_count(self, extractor):
        assert len(extractor.feature_names()) == 28

    def test_insufficient_data_returns_nan(self, extractor):
        prices = _make_prices(1)
        meta = _make_meta()
        as_of = datetime(2024, 1, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)
        # All should be NaN with only 1 bar
        assert all(math.isnan(v) for v in features.values())


class TestMomentumFeatures:
    def test_returns_are_log(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        # Log returns should be bounded (not huge)
        ret_1d = features["ret_1d"]
        assert not math.isnan(ret_1d)
        assert -1.0 < ret_1d < 1.0

    def test_longer_lookbacks_available(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        # With 91 bars of history, 90d return should be available
        assert not math.isnan(features["ret_90d"])


class TestVolatilityFeatures:
    def test_vol_positive(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert features["vol_7d"] > 0
        assert features["vol_30d"] > 0

    def test_parkinson_vol(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert features["parkinson_vol"] > 0


class TestVolumeFeatures:
    def test_volume_ratios(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        # Ratios should be roughly around 1 for synthetic uniform data
        assert 0.01 < features["vol_ratio_1d"] < 100
        assert 0.01 < features["vol_ratio_7d"] < 100


class TestContractFeatures:
    def test_atm_moneyness_near_zero(self, extractor):
        prices = _make_prices(100, start_price=50000)
        meta = _make_meta(strike=50000)
        # Use a date where price should be near 50000
        as_of = datetime(2024, 1, 2, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        # ATM: moneyness should be near 0
        assert abs(features["moneyness"]) < 0.5

    def test_tte_positive(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 3, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert features["tte_days"] > 0


class TestRegimeFeatures:
    def test_rsi_bounded(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert 0 <= features["rsi_14"] <= 100

    def test_drawdown_negative_or_zero(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert features["drawdown_from_ath"] <= 0


class TestCalendarFeatures:
    def test_sin_bounded(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, 14, 30, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert -1 <= features["hour_sin"] <= 1
        assert -1 <= features["dow_sin"] <= 1
        assert -1 <= features["month_sin"] <= 1
