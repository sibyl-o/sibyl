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
        assert len(extractor.feature_names()) == 38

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


# ── Supplementary feature tests ────────────────────────


def _make_funding_rates(n: int = 30) -> pd.DataFrame:
    """Create synthetic funding rate data (8h intervals)."""
    dates = [
        datetime(2024, 1, 1, tzinfo=UTC) + timedelta(hours=8 * i) for i in range(n)
    ]
    rng = np.random.default_rng(42)
    return pd.DataFrame({
        "timestamp": pd.to_datetime(dates, utc=True),
        "rate": rng.normal(0.0001, 0.0003, n),
    })


def _make_oi(n: int = 30) -> pd.DataFrame:
    """Create synthetic open interest data (daily)."""
    dates = [
        datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)
    ]
    return pd.DataFrame({
        "timestamp": pd.to_datetime(dates, utc=True),
        "oi": [50000 + i * 100 for i in range(n)],
    })


def _make_macro() -> dict[str, pd.DataFrame]:
    """Create synthetic macro data."""
    dates = [
        datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(30)
    ]
    ts = pd.to_datetime(dates, utc=True)
    return {
        "VIXCLS": pd.DataFrame({"timestamp": ts, "value": [13.5 + i * 0.1 for i in range(30)]}),
        "DTWEXBGS": pd.DataFrame({"timestamp": ts, "value": [104.0] * 30}),
        "DGS10": pd.DataFrame({"timestamp": ts, "value": [4.5] * 30}),
        "DGS2": pd.DataFrame({"timestamp": ts, "value": [4.2] * 30}),
        "DFF": pd.DataFrame({"timestamp": ts, "value": [5.3] * 30}),
    }


class TestDerivativesFeatures:
    def test_funding_rate_features(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 1, 10, tzinfo=UTC)
        funding = _make_funding_rates(30)

        features = extractor.extract(prices, meta, as_of, funding_rates=funding)
        assert not math.isnan(features["funding_rate"])
        assert not math.isnan(features["funding_rate_7d_avg"])

    def test_oi_change_features(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 1, 20, tzinfo=UTC)
        oi = _make_oi(30)

        features = extractor.extract(prices, meta, as_of, open_interest=oi)
        assert not math.isnan(features["oi_change_1d"])
        assert not math.isnan(features["oi_change_7d"])
        # OI is monotonically increasing, so changes should be positive
        assert features["oi_change_1d"] > 0
        assert features["oi_change_7d"] > 0


class TestIVRVGap:
    def test_iv_rv_gap_with_live_iv(self, extractor):
        """When implied_vol is provided, iv_rv_gap = IV - 30d realized vol."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        features = extractor.extract(prices, meta, as_of, implied_vol=0.65)
        # Should be IV - vol_30d, not 0.0 or NaN
        assert not math.isnan(features["iv_rv_gap"])
        assert features["iv_rv_gap"] != 0.0  # Very unlikely to be exactly 0

    def test_iv_rv_gap_without_iv(self, extractor):
        """Without implied_vol, iv_rv_gap should be NaN."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        features = extractor.extract(prices, meta, as_of)
        assert math.isnan(features["iv_rv_gap"])


class TestMacroFeatures:
    def test_macro_features(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 1, 20, tzinfo=UTC)
        macro = _make_macro()

        features = extractor.extract(prices, meta, as_of, macro=macro)
        assert not math.isnan(features["vix"])
        assert not math.isnan(features["dxy"])
        assert not math.isnan(features["yield_10y"])
        assert not math.isnan(features["yield_curve"])
        assert features["yield_curve"] == pytest.approx(4.5 - 4.2, abs=0.01)

    def test_vix_change(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 1, 20, tzinfo=UTC)
        macro = _make_macro()

        features = extractor.extract(prices, meta, as_of, macro=macro)
        # VIX increases by 0.1/day, so 5-day change should be ~0.5
        assert not math.isnan(features["vix_change_7d"])
        assert features["vix_change_7d"] == pytest.approx(0.5, abs=0.01)


class TestBackwardCompat:
    def test_no_new_data_returns_nan_for_new_features(self, extractor):
        """When no supplementary data is provided, new features are NaN
        but old features remain unchanged."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        features = extractor.extract(prices, meta, as_of)

        # Old features should still work
        assert not math.isnan(features["ret_1d"])
        assert not math.isnan(features["vol_30d"])
        assert not math.isnan(features["rsi_14"])

        # New features should be NaN
        assert math.isnan(features["funding_rate"])
        assert math.isnan(features["oi_change_1d"])
        assert math.isnan(features["implied_vol"])
        assert math.isnan(features["vix"])
        assert math.isnan(features["dxy"])
