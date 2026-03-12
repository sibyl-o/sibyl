"""Tests for Category 6 crypto feature additions.

Covers Items 6.3 (BTC seasonality), 6.5 (log-odds), 6.6 (turn-of-month),
6.7 (pre-holiday + futures expiry), 6.10 (cross-asset stress).
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

UTC = timezone.utc


@pytest.fixture
def extractor():
    return CryptoFeatureExtractor(interval="1d")


def _make_prices(n: int = 100, base: float = 50.0) -> pd.DataFrame:
    """Create a simple OHLCV DataFrame with n bars."""
    rng = np.random.default_rng(42)
    dates = pd.date_range("2024-01-01", periods=n, freq="D", tz="UTC")
    close = base + np.cumsum(rng.normal(0, 0.5, n))
    close = np.clip(close, 1, 99)
    return pd.DataFrame(
        {
            "timestamp": dates,
            "open": close - 0.3,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": rng.uniform(100, 1000, n),
        }
    )


def _make_meta() -> ContractMetadata:
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id="KXBTC-test-T50000",
        extra={"asset": "BTC", "strike": 50000, "expiry_year": 2026, "expiry_month": 6},
    )


def _extract(extractor, prices, as_of, **kw):
    """Shorthand to call extract with default metadata."""
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=UTC)
    return extractor.extract(prices, _make_meta(), as_of, **kw)


class TestCat6FeatureNames:
    """Verify all Cat 6 features are registered."""

    def test_new_features_in_feature_names(self, extractor):
        names = extractor.feature_names()
        expected = [
            "hour_utc_22_to_24",
            "hour_of_week",
            "logit_price",
            "logit_return",
            "days_to_month_end",
            "days_to_us_holiday",
            "btc_at_5d_high",
            "days_to_btc_futures_expiry",
            "cross_asset_stress_flag",
        ]
        for feat in expected:
            assert feat in names, f"{feat} missing from feature_names()"

    def test_feature_count_192(self, extractor):
        """Crypto extractor should now have 192 features."""
        assert len(extractor.feature_names()) == 197

    def test_core_excludes_external_cat6(self, extractor):
        """External Cat 6 features should be in supplementary set."""
        core = extractor.core_feature_names()
        # These require external data → supplementary
        assert "days_to_us_holiday" not in core
        assert "cross_asset_stress_flag" not in core
        # These are OHLCV/calendar-derived → core
        assert "hour_utc_22_to_24" in core
        assert "hour_of_week" in core
        assert "logit_price" in core
        assert "days_to_month_end" in core


class TestBTCSeasonality:
    """Item 6.3: BTC intraday seasonality features."""

    def test_hour_utc_22_active(self, extractor):
        features = _extract(extractor, _make_prices(), datetime(2026, 3, 10, 22, 30))
        assert features["hour_utc_22_to_24"] == 1.0

    def test_hour_utc_23_active(self, extractor):
        features = _extract(extractor, _make_prices(), datetime(2026, 3, 10, 23, 0))
        assert features["hour_utc_22_to_24"] == 1.0

    def test_hour_utc_14_inactive(self, extractor):
        features = _extract(extractor, _make_prices(), datetime(2026, 3, 10, 14, 0))
        assert features["hour_utc_22_to_24"] == 0.0

    def test_hour_of_week_monday_noon(self, extractor):
        # Monday = weekday 0, hour 12 → 0*24 + 12 = 12
        features = _extract(extractor, _make_prices(), datetime(2026, 3, 9, 12, 0))
        assert features["hour_of_week"] == 12.0

    def test_hour_of_week_sunday_23(self, extractor):
        # Sunday = weekday 6, hour 23 → 6*24 + 23 = 167
        features = _extract(extractor, _make_prices(), datetime(2026, 3, 8, 23, 0))
        assert features["hour_of_week"] == 167.0


class TestLogOdds:
    """Item 6.5: Log-odds invariant features."""

    def test_logit_price_at_50(self, extractor):
        """logit(50/100) = logit(0.5) = 0.0."""
        prices = _make_prices(n=10, base=50.0)
        prices.iloc[-1, prices.columns.get_loc("close")] = 50.0
        features = _extract(extractor, prices, datetime(2026, 3, 10, 12, 0))
        assert abs(features["logit_price"]) < 0.01

    def test_logit_price_at_80(self, extractor):
        """logit(0.8) > 0 (positive log-odds)."""
        prices = _make_prices(n=10, base=80.0)
        prices.iloc[-1, prices.columns.get_loc("close")] = 80.0
        features = _extract(extractor, prices, datetime(2026, 3, 10, 12, 0))
        assert features["logit_price"] > 1.0  # logit(0.8) ≈ 1.386

    def test_logit_return_nonnan(self, extractor):
        """logit_return should be non-NaN with ≥2 bars."""
        prices = _make_prices(n=10, base=50.0)
        features = _extract(extractor, prices, datetime(2026, 3, 10, 12, 0))
        assert not math.isnan(features["logit_return"])


class TestTurnOfMonth:
    """Item 6.6: Turn-of-month effect."""

    def test_days_to_month_end_last_day(self, extractor):
        features = _extract(extractor, _make_prices(), datetime(2026, 3, 31, 12, 0))
        assert features["days_to_month_end"] == 0.0

    def test_days_to_month_end_first_day(self, extractor):
        features = _extract(extractor, _make_prices(), datetime(2026, 3, 1, 12, 0))
        assert features["days_to_month_end"] == 30.0  # March has 31 days


class TestPreHoliday:
    """Item 6.7: Pre-holiday and futures expiry features."""

    def test_days_to_us_holiday_july_1(self, extractor):
        """July 1 → 3 days to July 4."""
        features = _extract(extractor, _make_prices(), datetime(2026, 7, 1, 12, 0))
        assert features["days_to_us_holiday"] == 3.0

    def test_btc_at_5d_high_true(self, extractor):
        """Close at 5-day max → 1.0."""
        prices = _make_prices(n=10, base=50.0)
        prices.iloc[-1, prices.columns.get_loc("close")] = 99.0
        features = _extract(extractor, prices, datetime(2026, 3, 10, 12, 0))
        assert features["btc_at_5d_high"] == 1.0

    def test_btc_at_5d_high_false(self, extractor):
        """Close below 5-day max → 0.0."""
        prices = _make_prices(n=10, base=50.0)
        prices.iloc[-1, prices.columns.get_loc("close")] = 40.0
        prices.iloc[-3, prices.columns.get_loc("close")] = 60.0
        features = _extract(extractor, prices, datetime(2026, 3, 10, 12, 0))
        assert features["btc_at_5d_high"] == 0.0

    def test_btc_futures_expiry_range(self, extractor):
        """days_to_btc_futures_expiry should be 0-30."""
        features = _extract(extractor, _make_prices(), datetime(2026, 3, 10, 12, 0))
        val = features["days_to_btc_futures_expiry"]
        assert 0 <= val <= 30


class TestCrossAssetStress:
    """Item 6.10: Cross-asset stress flag."""

    def test_no_macro_is_nan(self, extractor):
        """Without macro data, stress flag should be NaN."""
        features = _extract(extractor, _make_prices(), datetime(2026, 3, 10, 12, 0))
        assert math.isnan(features["cross_asset_stress_flag"])
