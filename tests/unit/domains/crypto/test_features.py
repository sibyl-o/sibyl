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
    return pd.DataFrame(
        {
            "timestamp": pd.to_datetime(dates, utc=True),
            "open": closes_arr * (1 + rng.normal(0, 0.005, n)),
            "high": closes_arr * (1 + abs(rng.normal(0, 0.01, n))),
            "low": closes_arr * (1 - abs(rng.normal(0, 0.01, n))),
            "close": closes_arr,
            "volume": rng.uniform(100, 1000, n),
        }
    )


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
        # 214 + 3 options-implied bracket-prior features (S5a)
        # + 6 CEX LOB features (S5b)
        assert len(extractor.feature_names()) == 223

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


class TestMicrostructureFeatures:
    """Tests for IBS, return skewness, and SMA cross (151 Trading Strategies)."""

    def test_ibs_bounded(self, extractor):
        """IBS should be in [0, 1]."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert not math.isnan(features["ibs"])
        assert 0.0 <= features["ibs"] <= 1.0

    def test_ibs_at_low(self):
        """When close == low, IBS should be 0."""
        extractor = CryptoFeatureExtractor()
        n = 5
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
        prices = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "open": [100.0] * n,
                "high": [110.0] * n,
                "low": [90.0] * n,
                "close": [90.0] * n,  # Close at low
                "volume": [1000.0] * n,
            }
        )
        meta = _make_meta()
        as_of = datetime(2024, 1, 5, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)
        assert features["ibs"] == pytest.approx(0.0)

    def test_ibs_at_high(self):
        """When close == high, IBS should be 1."""
        extractor = CryptoFeatureExtractor()
        n = 5
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
        prices = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "open": [100.0] * n,
                "high": [110.0] * n,
                "low": [90.0] * n,
                "close": [110.0] * n,  # Close at high
                "volume": [1000.0] * n,
            }
        )
        meta = _make_meta()
        as_of = datetime(2024, 1, 5, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)
        assert features["ibs"] == pytest.approx(1.0)

    def test_ibs_zero_range(self):
        """Zero-range bar (high==low) should return 0.5 (neutral)."""
        extractor = CryptoFeatureExtractor()
        n = 5
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
        prices = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "open": [100.0] * n,
                "high": [100.0] * n,
                "low": [100.0] * n,
                "close": [100.0] * n,
                "volume": [1000.0] * n,
            }
        )
        meta = _make_meta()
        as_of = datetime(2024, 1, 5, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)
        assert features["ibs"] == pytest.approx(0.5)

    def test_return_skewness_finite(self, extractor):
        """Return skewness should be a finite number with enough data."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert not math.isnan(features["return_skewness"])
        assert math.isfinite(features["return_skewness"])

    def test_return_skewness_insufficient_data(self, extractor):
        """Return skewness needs 21 bars; should be NaN with fewer."""
        prices = _make_prices(15)
        meta = _make_meta()
        as_of = datetime(2024, 1, 15, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert math.isnan(features["return_skewness"])

    def test_sma_cross_binary(self, extractor):
        """SMA cross should be 0 or 1."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert features["sma_cross"] in (0.0, 1.0)

    def test_sma_cross_uptrend(self):
        """Monotonically rising prices should give sma_cross=1."""
        extractor = CryptoFeatureExtractor()
        n = 250
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
        closes = np.array([50000.0 + i * 100 for i in range(n)])
        prices = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "open": closes,
                "high": closes + 50,
                "low": closes - 50,
                "close": closes,
                "volume": [1000.0] * n,
            }
        )
        meta = _make_meta()
        as_of = datetime(2024, 9, 7, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)
        assert features["sma_cross"] == 1.0

    def test_sma_cross_downtrend(self):
        """Monotonically falling prices should give sma_cross=0."""
        extractor = CryptoFeatureExtractor()
        n = 250
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
        closes = np.array([100000.0 - i * 100 for i in range(n)])
        prices = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "open": closes,
                "high": closes + 50,
                "low": closes - 50,
                "close": closes,
                "volume": [1000.0] * n,
            }
        )
        meta = _make_meta()
        as_of = datetime(2024, 9, 7, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)
        assert features["sma_cross"] == 0.0


# ── Supplementary feature tests ────────────────────────


def _make_funding_rates(n: int = 30) -> pd.DataFrame:
    """Create synthetic funding rate data (8h intervals)."""
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(hours=8 * i) for i in range(n)]
    rng = np.random.default_rng(42)
    return pd.DataFrame(
        {
            "timestamp": pd.to_datetime(dates, utc=True),
            "rate": rng.normal(0.0001, 0.0003, n),
        }
    )


def _make_oi(n: int = 30) -> pd.DataFrame:
    """Create synthetic open interest data (daily)."""
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
    return pd.DataFrame(
        {
            "timestamp": pd.to_datetime(dates, utc=True),
            "oi": [50000 + i * 100 for i in range(n)],
        }
    )


def _make_macro() -> dict[str, pd.DataFrame]:
    """Create synthetic macro data."""
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(30)]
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


# ── New feature group tests (151 Trading Strategies) ──


class TestVRPFeatures:
    def test_vrp_features_with_iv(self, extractor):
        """VRP features should be computed when IV is provided."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        features = extractor.extract(prices, meta, as_of, implied_vol=0.65)
        assert not math.isnan(features["vrp_regime"])
        assert features["vrp_regime"] in (0.0, 1.0, 2.0)

    def test_vrp_regime_high(self, extractor):
        """High IV relative to RV should give regime=2 (fearful)."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        # Very high implied vol (65%) vs ~2% daily vol → ratio >> 1.3
        features = extractor.extract(prices, meta, as_of, implied_vol=0.65)
        assert features["vrp_regime"] == 2.0

    def test_vrp_regime_low(self, extractor):
        """Low IV relative to RV should give regime=0 (complacent)."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        # Extract first to get vol_30d
        features_base = extractor.extract(prices, meta, as_of, implied_vol=0.001)
        # vol_30d is ~0.02 for synthetic data, IV=0.001 → ratio < 0.8
        assert features_base["vrp_regime"] == 0.0

    def test_vrp_zscore_bounded(self, extractor):
        """VRP z-score should be a reasonable z-score value."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        features = extractor.extract(prices, meta, as_of, implied_vol=0.65)
        if not math.isnan(features["vrp_zscore"]):
            # Z-scores should rarely exceed ±5 for reasonable data
            assert -10 < features["vrp_zscore"] < 10

    def test_vrp_momentum(self, extractor):
        """VRP momentum should measure change in VRP ratio."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        features = extractor.extract(prices, meta, as_of, implied_vol=0.65)
        if not math.isnan(features["vrp_momentum"]):
            # Should be a finite number
            assert math.isfinite(features["vrp_momentum"])

    def test_vrp_nan_without_iv(self, extractor):
        """VRP features should be NaN without implied vol."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        features = extractor.extract(prices, meta, as_of)
        assert math.isnan(features["vrp_regime"])
        assert math.isnan(features["vrp_zscore"])
        assert math.isnan(features["vrp_momentum"])


class TestEventCalendarFeatures:
    def test_fomc_day_features(self, extractor):
        """On an FOMC day, days_to_fomc should be 0, is_fomc_week should be 1."""
        prices = _make_prices(100)
        meta = _make_meta()
        # Jan 31, 2024 was an FOMC day
        as_of = datetime(2024, 1, 31, 14, 0, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert features["days_to_fomc"] == 0
        assert features["is_fomc_week"] == 1.0

    def test_post_fomc_hours(self, extractor):
        """Hours since last FOMC should be small shortly after announcement."""
        prices = _make_prices(100)
        meta = _make_meta()
        # 1 hour after Jan 31 FOMC (19:00 UTC announcement)
        as_of = datetime(2024, 1, 31, 20, 0, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert features["post_fomc_hours"] == pytest.approx(1.0, abs=0.1)

    def test_days_to_cpi(self, extractor):
        """CPI days should be correctly computed."""
        prices = _make_prices(100)
        meta = _make_meta()
        # Jan 10, 2024 is 1 day before CPI (Jan 11)
        as_of = datetime(2024, 1, 10, 12, 0, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert features["days_to_cpi"] <= 2  # ~1 day before

    def test_fomc_features_capped(self, extractor):
        """Feature values should be capped at reasonable bounds."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert features["days_to_fomc"] <= 30
        assert features["days_to_cpi"] <= 30
        assert features["post_fomc_hours"] <= 720

    def test_non_fomc_week(self, extractor):
        """A week with no FOMC should have is_fomc_week=0."""
        prices = _make_prices(100)
        meta = _make_meta()
        # Feb 15, 2024 is NOT an FOMC week (next: Mar 20)
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert features["is_fomc_week"] == 0.0


class TestCrossAssetFeatures:
    def test_spread_with_cross_data(self, extractor):
        """Cross-asset spread should be computed when cross_asset_prices given."""
        prices_btc = _make_prices(100, start_price=50000)
        prices_eth = _make_prices(100, start_price=2700)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        features = extractor.extract(
            prices_btc,
            meta,
            as_of,
            cross_asset_prices=prices_eth,
        )
        assert not math.isnan(features["btc_eth_spread"])

    def test_spread_zscore_with_sufficient_data(self, extractor):
        """Z-score should be computable with enough history."""
        prices_btc = _make_prices(100, start_price=50000)
        prices_eth = _make_prices(100, start_price=2700)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        features = extractor.extract(
            prices_btc,
            meta,
            as_of,
            cross_asset_prices=prices_eth,
        )
        # With 91 bars of history, z-score should be available
        if not math.isnan(features["btc_eth_spread_zscore"]):
            assert -10 < features["btc_eth_spread_zscore"] < 10

    def test_spread_nan_without_cross_data(self, extractor):
        """Cross-asset features should be NaN when no cross data provided."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        features = extractor.extract(prices, meta, as_of)
        assert math.isnan(features["btc_eth_spread"])
        assert math.isnan(features["btc_eth_spread_zscore"])


class TestSupportResistanceFeatures:
    def test_pivot_distance(self, extractor):
        """Pivot distance should be a reasonable value."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert not math.isnan(features["pivot_distance"])
        # Distance in ATR units — should be within a few ATRs
        assert -10 < features["pivot_distance"] < 10

    def test_donchian_position_bounded(self, extractor):
        """Donchian position should be in [0, 1]."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert not math.isnan(features["donchian_position"])
        assert 0.0 <= features["donchian_position"] <= 1.0

    def test_insufficient_data(self, extractor):
        """With very little data, S/R features should be NaN."""
        prices = _make_prices(2)
        meta = _make_meta()
        as_of = datetime(2024, 1, 2, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        # pivot_distance needs 15 bars for ATR
        assert math.isnan(features["pivot_distance"])


class TestContrarianFeatures:
    def test_contrarian_with_oi(self, extractor):
        """Contrarian signal should be computable with volume + OI."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 1, 20, tzinfo=UTC)
        oi = _make_oi(30)

        features = extractor.extract(prices, meta, as_of, open_interest=oi)
        assert not math.isnan(features["contrarian_signal"])
        assert not math.isnan(features["smart_money_indicator"])

    def test_contrarian_without_oi(self, extractor):
        """Without OI, contrarian_signal should be 0 (no vol spike × 0 OI growth)."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        features = extractor.extract(prices, meta, as_of)
        # contrarian_signal = mean_rev * max(0, vol_spike) * max(0, 0)
        # = 0 when oi_growth is 0
        assert features["contrarian_signal"] == 0.0
        # smart_money_indicator needs OI
        assert math.isnan(features["smart_money_indicator"])

    def test_smart_money_direction(self, extractor):
        """Smart money indicator sign: OI up + price down → positive (accumulation)."""
        rng = np.random.default_rng(99)
        n = 20
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
        # Create declining price series
        closes = [50000 - i * 500 for i in range(n)]
        closes_arr = np.array(closes, dtype=float)
        prices = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "open": closes_arr,
                "high": closes_arr + 200,
                "low": closes_arr - 200,
                "close": closes_arr,
                "volume": rng.uniform(100, 1000, n),
            }
        )

        # Rising OI while price declining = accumulation
        oi_dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
        oi = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(oi_dates, utc=True),
                "oi": [50000 + i * 1000 for i in range(n)],
            }
        )

        meta = _make_meta()
        as_of = datetime(2024, 1, 15, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of, open_interest=oi)

        # OI rising + price falling → accumulation → positive
        assert features["smart_money_indicator"] > 0


class TestFearGreedFeatures:
    def test_fear_greed_basic(self, extractor):
        """value=25 → 0.25 normalized."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        fg = pd.DataFrame(
            {
                "timestamp": pd.date_range("2024-03-01", periods=30, freq="D", tz=UTC),
                "value": [25] * 30,
                "classification": ["Extreme Fear"] * 30,
            }
        )

        features = extractor.extract(prices, meta, as_of, fear_greed=fg)
        assert features["fear_greed_index"] == pytest.approx(0.25)

    def test_fear_greed_7d_change(self, extractor):
        """Verify 7-day change computation."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        values = [30] * 23 + [50] * 7  # 30 for first 23 days, then 50
        fg = pd.DataFrame(
            {
                "timestamp": pd.date_range("2024-03-03", periods=30, freq="D", tz=UTC),
                "value": values,
                "classification": ["Fear"] * 30,
            }
        )

        features = extractor.extract(prices, meta, as_of, fear_greed=fg)
        # Latest = 50, 7 days ago (iloc[-8]) = 30
        assert features["fear_greed_change_7d"] == pytest.approx(20.0)

    def test_fear_greed_missing(self, extractor):
        """No data → NaN."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        features = extractor.extract(prices, meta, as_of)
        assert math.isnan(features["fear_greed_index"])
        assert math.isnan(features["fear_greed_change_7d"])

    def test_fear_greed_empty_df(self, extractor):
        """Empty DataFrame → NaN."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)

        fg = pd.DataFrame(columns=["timestamp", "value", "classification"])
        features = extractor.extract(prices, meta, as_of, fear_greed=fg)
        assert math.isnan(features["fear_greed_index"])
        assert math.isnan(features["fear_greed_change_7d"])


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

        # New Tier 1 supplementary features should be NaN
        assert math.isnan(features["vrp_regime"])
        assert math.isnan(features["btc_eth_spread"])
        assert math.isnan(features["smart_money_indicator"])

        # Fear & Greed features should be NaN (no data provided)
        assert math.isnan(features["fear_greed_index"])
        assert math.isnan(features["fear_greed_change_7d"])

        # OHLCV-derived features should NOT be NaN
        assert not math.isnan(features["pivot_distance"])
        assert not math.isnan(features["donchian_position"])

        # Event calendar features should NOT be NaN (static calendar data)
        assert not math.isnan(features["days_to_fomc"])
        assert not math.isnan(features["is_fomc_week"])
        assert not math.isnan(features["days_to_cpi"])
        assert not math.isnan(features["post_fomc_hours"])

    def test_core_feature_names_excludes_supplementary(self, extractor):
        """Core features should not include any supplementary features."""
        core = set(extractor.core_feature_names())
        supplementary_expected = {
            "funding_rate",
            "funding_rate_7d_avg",
            "oi_change_1d",
            "oi_change_7d",
            "funding_term_premium",
            "funding_annualized_basis",
            "funding_extreme",
            "liquidation_risk_score",
            "post_liquidation_bounce",
            "implied_vol",
            "iv_rv_gap",
            "vix",
            "vix_change_7d",
            "dxy",
            "yield_10y",
            "yield_curve",
            "yield_curve_spread",
            "fed_balance_sheet_change_4w",
            "m2_growth_rate",
            "hy_spread_change_4w",
            "vrp_regime",
            "vrp_zscore",
            "vrp_momentum",
            "btc_eth_spread",
            "btc_eth_spread_zscore",
            "contrarian_signal",
            "smart_money_indicator",
            "fear_greed_index",
            "fear_greed_change_7d",
            # Phase 2B: options expiry
            "days_to_deribit_expiry",
            "expiry_week_flag",
            "iv_term_structure_slope",
            # Phase 2D: IV skew
            "iv_skew_25d",
            "btc_eth_iv_divergence",
            "iv_term_structure",
            # Phase 2A: GEX
            "dealer_gamma_net",
            "gamma_flip_distance",
            "max_pain_distance",
            "total_options_oi",
            # Phase 2C: HMM regime
            "hmm_regime",
            "hmm_bull_prob",
            "hmm_bear_prob",
            # Network health (Coin Metrics)
            "nvt_ratio",
            "mvrv_zscore",
            "active_addresses_change_7d",
            "realized_cap_change_30d",
            "supply_active_pct",
            # Exchange flows (CryptoQuant)
            "exchange_reserve_change_pct",
            "exchange_netflow_ratio",
            "exchange_inflow_zscore_7d",
            "miner_outflow_zscore_7d",
            "exchange_whale_ratio",
        }
        assert core.isdisjoint(supplementary_expected)

    def test_all_features_accounted_for(self, extractor):
        """Every feature is either core or supplementary (nothing falls through)."""
        all_features = set(extractor.feature_names())
        core = set(extractor.core_feature_names())
        supplementary = all_features - core

        # supplementary features should match what we expect
        expected_supplementary = {
            "funding_rate",
            "funding_rate_7d_avg",
            "oi_change_1d",
            "oi_change_7d",
            "funding_term_premium",
            "funding_annualized_basis",
            "funding_extreme",
            "liquidation_risk_score",
            "post_liquidation_bounce",
            "implied_vol",
            "iv_rv_gap",
            "vix",
            "vix_change_7d",
            "dxy",
            "yield_10y",
            "yield_curve",
            "yield_curve_spread",
            "fed_balance_sheet_change_4w",
            "m2_growth_rate",
            "hy_spread_change_4w",
            "vrp_regime",
            "vrp_zscore",
            "vrp_momentum",
            "btc_eth_spread",
            "btc_eth_spread_zscore",
            "contrarian_signal",
            "smart_money_indicator",
            "fear_greed_index",
            "fear_greed_change_7d",
            # Phase 2B: options expiry
            "days_to_deribit_expiry",
            "expiry_week_flag",
            "iv_term_structure_slope",
            # Phase 2D: IV skew
            "iv_skew_25d",
            "btc_eth_iv_divergence",
            "iv_term_structure",
            # Phase 2A: GEX
            "dealer_gamma_net",
            "gamma_flip_distance",
            "max_pain_distance",
            "total_options_oi",
            # Phase 2C: HMM regime
            "hmm_regime",
            "hmm_bull_prob",
            "hmm_bear_prob",
            # Vol surface (SVI)
            "vol_surface_atm_level",
            "vol_surface_skew",
            "vol_surface_curvature",
            "vol_surface_min_variance_moneyness",
            "vol_surface_smile_width",
            # Liquidity (Amihud + Roll)
            "amihud_illiquidity_20d",
            "amihud_illiquidity_60d",
            "roll_spread_20d",
            "roll_spread_60d",
            # Network health (Coin Metrics)
            "nvt_ratio",
            "mvrv_zscore",
            "active_addresses_change_7d",
            "realized_cap_change_30d",
            "supply_active_pct",
            # Exchange flows (CryptoQuant)
            "exchange_reserve_change_pct",
            "exchange_netflow_ratio",
            "exchange_inflow_zscore_7d",
            "miner_outflow_zscore_7d",
            "exchange_whale_ratio",
            # FOMC sentiment
            "fomc_hawkish_score",
            "fomc_surprise_delta",
            # News sentiment
            "news_sentiment_score",
            "news_sentiment_volume",
            # LLM signals (Claude API)
            "llm_news_sentiment",
            "llm_news_confidence",
            "llm_event_count",
            "llm_regime_risk_on",
            "llm_regime_risk_off",
            "llm_regime_regulatory_fear",
            "llm_regime_neutral",
            "llm_event_severity",
            "llm_event_type_encoded",
            "llm_event_recency_hours",
            "llm_social_sentiment",
            "llm_social_momentum",
            # Phase 1: Fed Funds Rate
            "fed_funds_rate",
            "fed_funds_rate_change_60d",
            # Phase 1: Options Vega/Theta
            "net_vega",
            "atm_theta_avg",
            # Phase 1: DeFi Liquidity
            "stablecoin_supply_change_7d",
            "stablecoin_supply_zscore_30d",
            "eth_tvl_change_7d",
            "stablecoin_tvl_ratio",
            # Phase 1: OnChain Mempool/HashRate
            "hash_rate_change_30d",
            "mempool_size_zscore_7d",
            "tx_count_change_7d",
            # Phase 1: Social Sentiment
            "reddit_engagement_ratio",
            "social_volume_change_pct",
            "social_volume",
            # Phase 2: Adverse Selection
            "adverse_selection_5m",
            # Phase 2: Dollar Bar
            "dollar_bar_duration_var",
            "dollar_bar_volume_clock",
            "dollar_bar_return_autocorr",
            "dollar_bar_buy_imbalance",
            # Phase 2: OCaml DX IPC
            "ocaml_vol_regime",
            "ocaml_vol_percentile",
            "vol_arb_mean_zscore",
            "vol_arb_net_skew",
            # eSSVI vol surface
            "vol_surface_term_slope",
            "vol_surface_power_law_gamma",
            "vol_surface_vol_of_vol",
            # Logit jump-diffusion
            "logit_sigma",
            "logit_jump_intensity",
            "logit_total_vol",
            "logit_post_jump",
            # Economics cross-domain signals
            "econ_cpi_surprise_z",
            "econ_inflation_momentum",
            "econ_yield_spread_change",
            "econ_rate_momentum",
            "econ_fed_sentiment",
            "econ_hawkish_prob",
            # Implied skewness
            "implied_skewness_25d",
            # Options-implied bracket priors (S5a)
            "implied_bracket_prob",
            "implied_ladder_entropy",
            "implied_vs_market_prob_gap",
            # Bar portion (Stoikov 2024)
            "bar_portion",
            # Cat 6: Calendar & external features
            "days_to_us_holiday",
            "days_to_btc_futures_expiry",
            "cross_asset_stress_flag",
            # SCOF + Dollar Speed (Cat 15.1)
            "scof_autocorr",
            "dollar_speed",
            "scof_regime",
            # KOL signals (require Twitter scraping + NLP)
            "kol_consensus_sentiment",
            "kol_consensus_confidence",
            "kol_bullish_ratio",
            "kol_regime_shift",
            "kol_shift_direction_enc",
            "kol_n_kols",
            # Kalshi prediction market microstructure
            "kalshi_spread_cents",
            "kalshi_book_imbalance",
            "kalshi_mid_distance",
            "kalshi_volume_rank",
            "kalshi_oi_ratio",
            "kalshi_spread_tightness",
            # MEV / DEX flow (Pillar 5)
            "mev_sandwich_share_7d",
            "mev_liquidation_share_7d",
            "mev_total_usd_zscore_30d",
            "dex_aggregate_volume_zscore_30d",
            "dex_aggregate_tvl_pct_change_7d",
            # CEX LOB (S5b) — requires the sibyl-lob-capture
            # daemon; forward-accruing (no historical corpus)
            "lob_cex_depth_imbalance",
            "lob_cex_book_slope",
            "lob_cex_book_curvature",
            "lob_cex_relative_spread",
            "lob_cex_microprice_dev",
            "lob_cex_near_touch_depth",
        }
        assert supplementary == expected_supplementary


# ── Calendar module tests ──────────────────────────────


class TestCalendarModule:
    """These pin the INSTANT contract, which is what crypto's own model was
    trained on — its trainer builds features through the same extractor these
    functions serve. The economics posterior was trained in R on civil dates and
    uses ``ET_CIVIL_DAY`` instead; that contract is exercised in
    ``tests/unit/domains/shared/test_fomc_train_serve_parity.py``. Naming the
    contract here is the point: the argument is required precisely so a test
    cannot silently assert one model's semantics while another model's path
    changes underneath it."""

    def test_days_until_fomc_on_fomc_day(self):
        from sibyl.domains.shared.calendar import CalendarContract, days_until_next_fomc

        # Jan 31, 2024 FOMC at 19:00 UTC — before the announcement
        dt = datetime(2024, 1, 31, 12, 0, tzinfo=UTC)
        days = days_until_next_fomc(dt, contract=CalendarContract.INSTANT)
        assert days == 0

    def test_days_until_fomc_between_meetings(self):
        from sibyl.domains.shared.calendar import CalendarContract, days_until_next_fomc

        # Feb 15, 2024 — between Jan 31 and Mar 20
        dt = datetime(2024, 2, 15, 12, 0, tzinfo=UTC)
        days = days_until_next_fomc(dt, contract=CalendarContract.INSTANT)
        # Should be about 34 days to Mar 20
        assert 30 <= days <= 30  # Capped at 30

    def test_hours_since_last_fomc(self):
        from sibyl.domains.shared.calendar import CalendarContract, hours_since_last_fomc

        # 3 hours after Jan 31 announcement (19:00 UTC)
        dt = datetime(2024, 1, 31, 22, 0, tzinfo=UTC)
        hours = hours_since_last_fomc(dt, contract=CalendarContract.INSTANT)
        assert hours == pytest.approx(3.0, abs=0.1)

    def test_is_fomc_week_true(self):
        from sibyl.domains.shared.calendar import CalendarContract, is_fomc_week

        # Jan 31, 2024 (Wed) — FOMC week
        dt = datetime(2024, 1, 29, 12, 0, tzinfo=UTC)  # Monday of that week
        assert is_fomc_week(dt, contract=CalendarContract.INSTANT)

    def test_is_fomc_week_false(self):
        from sibyl.domains.shared.calendar import CalendarContract, is_fomc_week

        # Feb 5, 2024 — NOT an FOMC week
        dt = datetime(2024, 2, 5, 12, 0, tzinfo=UTC)
        assert not is_fomc_week(dt, contract=CalendarContract.INSTANT)

    def test_days_until_cpi(self):
        from sibyl.domains.shared.calendar import CalendarContract, days_until_next_cpi

        # Jan 10, 2024 — day before CPI (Jan 11)
        dt = datetime(2024, 1, 10, 10, 0, tzinfo=UTC)
        days = days_until_next_cpi(dt, contract=CalendarContract.INSTANT)
        assert days <= 1

    def test_far_future_caps_at_30(self):
        from sibyl.domains.shared.calendar import CalendarContract, days_until_next_fomc

        # Way past all known dates
        dt = datetime(2030, 1, 1, tzinfo=UTC)
        assert days_until_next_fomc(dt, contract=CalendarContract.INSTANT) == 30


class TestCUSUMFeatures:
    """Tests for CUSUM structural break features."""

    def test_cusum_features_present(self, extractor):
        """CUSUM features should be in the feature set."""
        names = extractor.feature_names()
        expected = [
            "cusum_pos",
            "cusum_neg",
            "cusum_break_count",
            "cusum_time_since_break_pct",
            "cusum_max_stat",
        ]
        for feat in expected:
            assert feat in names, f"Missing CUSUM feature: {feat}"

    def test_cusum_features_extracted(self, extractor):
        """CUSUM features should have finite values with sufficient data."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)

        for feat in [
            "cusum_pos",
            "cusum_neg",
            "cusum_break_count",
            "cusum_time_since_break_pct",
            "cusum_max_stat",
        ]:
            assert feat in features
            assert math.isfinite(features[feat]), f"{feat} should be finite"

    def test_cusum_break_count_non_negative(self, extractor):
        """Break count should always be >= 0."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)
        assert features["cusum_break_count"] >= 0

    def test_cusum_time_since_break_range(self, extractor):
        """Time since break should be in (0, 1]."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)
        val = features["cusum_time_since_break_pct"]
        assert 0 < val <= 1.0

    def test_cusum_nan_with_insufficient_data(self, extractor):
        """Should return NaN features with < 2 data points."""
        prices = _make_prices(1)
        meta = _make_meta()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)
        for feat in [
            "cusum_pos",
            "cusum_neg",
            "cusum_break_count",
            "cusum_time_since_break_pct",
            "cusum_max_stat",
        ]:
            assert math.isnan(features[feat])

    def test_cusum_with_constant_prices(self, extractor):
        """Constant prices → zero returns → no breaks."""
        n = 50
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
        prices = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "open": [50000.0] * n,
                "high": [50000.0] * n,
                "low": [50000.0] * n,
                "close": [50000.0] * n,
                "volume": [100.0] * n,
            }
        )
        meta = _make_meta()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)
        assert features["cusum_break_count"] == 0
        assert features["cusum_time_since_break_pct"] == 1.0

    def test_cusum_detects_break_with_sustained_shift(self, extractor):
        """A sustained mean shift should trigger at least one break."""
        n = 100
        rng = np.random.default_rng(42)
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
        # First 50 bars: stable around 50k; next 50: consistent +3% daily growth
        closes = [50000.0]
        for i in range(1, n):
            if i < 50:
                closes.append(closes[-1] * (1 + rng.normal(0, 0.005)))
            else:
                closes.append(closes[-1] * (1 + 0.03 + rng.normal(0, 0.005)))
        closes_arr = np.array(closes, dtype=float)
        prices = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "open": closes_arr,
                "high": closes_arr * 1.01,
                "low": closes_arr * 0.99,
                "close": closes_arr,
                "volume": rng.uniform(100, 1000, n),
            }
        )
        meta = _make_meta()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)
        assert features["cusum_break_count"] >= 1

    def test_cusum_max_stat_nonnegative(self, extractor):
        """Max CUSUM statistic should be >= 0."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)
        assert features["cusum_max_stat"] >= 0

    def test_cusum_accumulators_nonnegative(self, extractor):
        """Both pos and neg accumulators should be >= 0."""
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)
        assert features["cusum_pos"] >= 0
        assert features["cusum_neg"] >= 0

    def test_empty_features_includes_cusum(self, extractor):
        """_empty_features() should include all 5 CUSUM keys."""
        empty = extractor._empty_features()
        for feat in [
            "cusum_pos",
            "cusum_neg",
            "cusum_break_count",
            "cusum_time_since_break_pct",
            "cusum_max_stat",
        ]:
            assert feat in empty
            assert math.isnan(empty[feat])


class TestFrequencyAwareExtraction:
    """Tests for interval-aware lookback scaling."""

    def test_default_interval_is_daily(self):
        ext = CryptoFeatureExtractor()
        assert ext._interval == "1d"
        assert ext._bpd == 1

    def test_hourly_interval_scales_bars(self):
        ext = CryptoFeatureExtractor(interval="1h")
        assert ext._bpd == 24
        assert ext._bars(7) == 168  # 7 days × 24 bars/day
        assert ext._bars(30) == 720

    def test_four_hourly_interval_scales_bars(self):
        ext = CryptoFeatureExtractor(interval="4h")
        assert ext._bpd == 6
        assert ext._bars(7) == 42

    def test_daily_bars_minimum_one(self):
        """_bars(0) should clamp to 1."""
        ext = CryptoFeatureExtractor(interval="1d")
        assert ext._bars(0) == 1

    def test_momentum_features_differ_by_interval(self):
        """Same data but different intervals should produce different ret_7d."""
        meta = ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-test",
            extra={
                "asset": "BTC",
                "strike": 50000,
                "expiry_year": 2027,
                "expiry_month": 1,
                "expiry_day": 1,
                "direction": "above",
            },
        )

        # Generate 200 bars of data (enough for daily lookbacks)
        prices = _make_prices(n=200)
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()

        ext_daily = CryptoFeatureExtractor(interval="1d")
        ext_hourly = CryptoFeatureExtractor(interval="1h")

        feats_daily = ext_daily.extract(prices, meta, as_of)
        feats_hourly = ext_hourly.extract(prices, meta, as_of)

        # ret_7d uses 7 bars for daily, 168 bars for hourly
        # With 200 bars and different lookbacks, values should differ
        if not math.isnan(feats_daily["ret_7d"]):
            # hourly expects 168 bars for ret_7d — with only 200 bars
            # it should still compute but yield a different value
            if not math.isnan(feats_hourly["ret_7d"]):
                assert feats_daily["ret_7d"] != feats_hourly["ret_7d"]

    def test_unknown_interval_defaults_to_daily(self):
        """Unrecognized interval should default to 1 bar per day."""
        ext = CryptoFeatureExtractor(interval="15m")
        assert ext._bpd == 1


# --- Phase 1 "Free Money" feature tests ---


class TestFedFundsFeatures:
    """Fed funds rate features from FRED DFF series."""

    def test_fed_funds_rate_level(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        # Create mock macro data with DFF
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(100)]
        dff_df = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "value": [5.33] * 100,  # Constant fed funds rate
            }
        )
        features = extractor.extract(prices, meta, as_of, macro={"DFF": dff_df})
        assert features["fed_funds_rate"] == pytest.approx(5.33)

    def test_fed_funds_rate_change(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(100)]
        # Rate goes from 4.5 to 5.5 over 100 days
        values = [4.5 + i * 0.01 for i in range(100)]
        dff_df = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "value": values,
            }
        )
        features = extractor.extract(prices, meta, as_of, macro={"DFF": dff_df})
        assert not math.isnan(features["fed_funds_rate_change_60d"])
        # Change over 60 business days should be about 0.60
        assert features["fed_funds_rate_change_60d"] == pytest.approx(0.60, abs=0.05)

    def test_fed_funds_nan_without_macro(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)
        assert math.isnan(features["fed_funds_rate"])
        assert math.isnan(features["fed_funds_rate_change_60d"])


class TestOptionsVegaThetaFeatures:
    """Options vega/theta features from Deribit chain data."""

    def test_net_vega_from_chain(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        chain_df = pd.DataFrame(
            {
                "timestamp": [pd.Timestamp(as_of)],
                "net_vega": [150.5],
                "atm_theta_avg": [-0.025],
                "total_oi": [50000.0],
                "max_pain_strike": [50000.0],
                "net_gamma": [0.01],
                "put_call_oi_ratio": [0.8],
            }
        )
        features = extractor.extract(prices, meta, as_of, options_chain=chain_df)
        assert features["net_vega"] == pytest.approx(150.5)

    def test_atm_theta_from_chain(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        chain_df = pd.DataFrame(
            {
                "timestamp": [pd.Timestamp(as_of)],
                "net_vega": [100.0],
                "atm_theta_avg": [-0.03],
                "total_oi": [50000.0],
                "max_pain_strike": [50000.0],
                "net_gamma": [0.01],
                "put_call_oi_ratio": [0.8],
            }
        )
        features = extractor.extract(prices, meta, as_of, options_chain=chain_df)
        assert features["atm_theta_avg"] == pytest.approx(-0.03)

    def test_nan_without_chain(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)
        assert math.isnan(features["net_vega"])
        assert math.isnan(features["atm_theta_avg"])

    def test_nan_with_empty_chain(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of, options_chain=pd.DataFrame())
        assert math.isnan(features["net_vega"])
        assert math.isnan(features["atm_theta_avg"])


class TestDeFiFeatures:
    """DeFi liquidity features from DeFi Llama data."""

    def _make_defi_data(self) -> dict[str, pd.DataFrame]:
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(100)]
        supply_df = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "total_supply_usd": [1e11 + i * 1e8 for i in range(100)],
            }
        )
        tvl_df = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "tvl_usd": [5e10 + i * 5e7 for i in range(100)],
            }
        )
        return {"stablecoin_supply": supply_df, "tvl": tvl_df}

    def test_all_four_features(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        defi = self._make_defi_data()
        features = extractor.extract(prices, meta, as_of, defi_data=defi)
        assert not math.isnan(features["stablecoin_supply_change_7d"])
        assert not math.isnan(features["stablecoin_supply_zscore_30d"])
        assert not math.isnan(features["eth_tvl_change_7d"])
        assert not math.isnan(features["stablecoin_tvl_ratio"])

    def test_nan_without_data(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)
        assert math.isnan(features["stablecoin_supply_change_7d"])
        assert math.isnan(features["stablecoin_tvl_ratio"])

    def test_supply_change_positive(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        defi = self._make_defi_data()
        features = extractor.extract(prices, meta, as_of, defi_data=defi)
        # Supply is monotonically increasing, so 7d change should be positive
        assert features["stablecoin_supply_change_7d"] > 0

    def test_tvl_ratio_reasonable(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        defi = self._make_defi_data()
        features = extractor.extract(prices, meta, as_of, defi_data=defi)
        # supply ~1.1e11, tvl ~5.5e10, ratio ~2.0
        assert 1.0 < features["stablecoin_tvl_ratio"] < 3.0


class TestOnChainFeatures:
    """On-chain features from Blockchain.com data."""

    def _make_onchain_data(self) -> dict[str, pd.DataFrame]:
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(100)]
        result: dict[str, pd.DataFrame] = {}
        for metric in ["hash-rate", "mempool-size", "n-transactions"]:
            result[metric] = pd.DataFrame(
                {
                    "timestamp": pd.to_datetime(dates, utc=True),
                    "value": [100.0 + i * 0.5 for i in range(100)],
                }
            )
        return result

    def test_all_three_features(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        onchain = self._make_onchain_data()
        features = extractor.extract(prices, meta, as_of, onchain_data=onchain)
        assert not math.isnan(features["hash_rate_change_30d"])
        assert not math.isnan(features["mempool_size_zscore_7d"])
        assert not math.isnan(features["tx_count_change_7d"])

    def test_nan_without_data(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)
        assert math.isnan(features["hash_rate_change_30d"])
        assert math.isnan(features["mempool_size_zscore_7d"])
        assert math.isnan(features["tx_count_change_7d"])

    def test_hash_rate_positive_growth(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        onchain = self._make_onchain_data()
        features = extractor.extract(prices, meta, as_of, onchain_data=onchain)
        # Monotonically increasing hash rate → positive 30d change
        assert features["hash_rate_change_30d"] > 0


class TestSocialSentimentFeatures:
    """Social sentiment features from CryptoCompare data."""

    def test_engagement_ratio(self, extractor):
        from types import SimpleNamespace

        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        sentiment = SimpleNamespace(
            reddit_subscribers=100000,
            reddit_active_users=5000,
            social_volume_change_pct=0.15,
            reddit_engagement_ratio=0.6,
            social_volume=0.75,
        )
        features = extractor.extract(prices, meta, as_of, social_sentiment=sentiment)
        assert features["reddit_engagement_ratio"] == pytest.approx(0.05)
        assert features["social_volume_change_pct"] == pytest.approx(0.15)
        assert features["social_volume"] == pytest.approx(0.75)

    def test_nan_without_sentiment(self, extractor):
        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)
        assert math.isnan(features["reddit_engagement_ratio"])
        assert math.isnan(features["social_volume_change_pct"])
        assert math.isnan(features["social_volume"])

    def test_zero_subscribers_gives_nan(self, extractor):
        from types import SimpleNamespace

        prices = _make_prices(100)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        sentiment = SimpleNamespace(
            reddit_subscribers=0,
            reddit_active_users=0,
            social_volume_change_pct=0.0,
            reddit_engagement_ratio=0.0,
        )
        features = extractor.extract(prices, meta, as_of, social_sentiment=sentiment)
        # Zero subscribers → NaN engagement ratio (division by zero guard)
        assert math.isnan(features["reddit_engagement_ratio"])


class TestAdverseSelectionFeature:
    """Adverse selection score as extractor feature."""

    def test_adverse_score_from_value(self, extractor):
        """Non-None adverse_selection_score populates feature."""
        prices = _make_prices(200)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(
            prices,
            meta,
            as_of,
            adverse_selection_score=0.35,
        )
        assert features["adverse_selection_5m"] == pytest.approx(0.35)

    def test_adverse_score_nan_when_none(self, extractor):
        """No adverse selection data → NaN."""
        prices = _make_prices(200)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)
        assert math.isnan(features["adverse_selection_5m"])


class TestDollarBarFeatures:
    """Dollar bar features wired through extractor for live inference."""

    def test_dollar_bar_features_from_data(self, extractor):
        """Pre-computed dollar bar features populate extractor output."""
        prices = _make_prices(200)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        dollar_bar_data = {
            "dollar_bar_duration_var": 0.15,
            "dollar_bar_volume_clock": 2.3,
            "dollar_bar_return_autocorr": -0.12,
            "dollar_bar_buy_imbalance": 0.55,
        }
        features = extractor.extract(
            prices,
            meta,
            as_of,
            dollar_bar_data=dollar_bar_data,
        )
        assert features["dollar_bar_duration_var"] == pytest.approx(0.15)
        assert features["dollar_bar_volume_clock"] == pytest.approx(2.3)
        assert features["dollar_bar_return_autocorr"] == pytest.approx(-0.12)
        assert features["dollar_bar_buy_imbalance"] == pytest.approx(0.55)

    def test_dollar_bar_nan_when_none(self, extractor):
        """No dollar bar data → all 4 features NaN."""
        prices = _make_prices(200)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)
        assert math.isnan(features["dollar_bar_duration_var"])
        assert math.isnan(features["dollar_bar_volume_clock"])
        assert math.isnan(features["dollar_bar_return_autocorr"])
        assert math.isnan(features["dollar_bar_buy_imbalance"])

    def test_partial_dollar_bar_data(self, extractor):
        """Missing keys in dollar_bar_data → those features stay NaN."""
        prices = _make_prices(200)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(
            prices,
            meta,
            as_of,
            dollar_bar_data={"dollar_bar_duration_var": 0.15},
        )
        assert features["dollar_bar_duration_var"] == pytest.approx(0.15)
        assert math.isnan(features["dollar_bar_volume_clock"])


class TestIPCFeatures:
    """OCaml DX IPC features (vol regime + vol arb) in extractor."""

    def test_vol_regime_features(self, extractor):
        """Vol regime IPC data populates 2 features."""
        prices = _make_prices(200)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        ipc_vol_regime = {"vol_regime": "high", "vol_percentile": 0.85}
        features = extractor.extract(
            prices,
            meta,
            as_of,
            ipc_vol_regime=ipc_vol_regime,
        )
        # Regime encoded as ordinal: low=0, medium=1, high=2
        assert features["ocaml_vol_regime"] == 2.0
        assert features["ocaml_vol_percentile"] == pytest.approx(0.85)

    def test_vol_arb_features(self, extractor):
        """Vol arb IPC data populates 2 features."""
        prices = _make_prices(200)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        ipc_vol_arb = {"mean_zscore": 1.42, "net_skew": -0.35}
        features = extractor.extract(
            prices,
            meta,
            as_of,
            ipc_vol_arb=ipc_vol_arb,
        )
        assert features["vol_arb_mean_zscore"] == pytest.approx(1.42)
        assert features["vol_arb_net_skew"] == pytest.approx(-0.35)

    def test_ipc_features_nan_when_none(self, extractor):
        """No IPC data → all 4 IPC features NaN."""
        prices = _make_prices(200)
        meta = _make_meta()
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)
        assert math.isnan(features["ocaml_vol_regime"])
        assert math.isnan(features["ocaml_vol_percentile"])
        assert math.isnan(features["vol_arb_mean_zscore"])
        assert math.isnan(features["vol_arb_net_skew"])


class TestRVRatioFeatures:
    """RV ratio and normalized momentum features (Item 2.5)."""

    def test_rv_ratio_computed(self, extractor):
        """With sufficient data, rv_ratio should be finite."""
        prices = _make_prices(200)
        meta = _make_meta()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)
        assert not math.isnan(features["rv_ratio"])
        assert features["rv_ratio"] > 0

    def test_rv_regime_in_range(self, extractor):
        """rv_regime should be 0, 1, or 2 when computed."""
        prices = _make_prices(200)
        meta = _make_meta()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)
        if not math.isnan(features["rv_regime"]):
            assert features["rv_regime"] in {0.0, 1.0, 2.0}

    def test_short_data_nan(self, extractor):
        """Insufficient data → NaN for all RV features."""
        prices = _make_prices(5)
        meta = _make_meta()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)
        assert math.isnan(features["rv_ratio"])
        assert math.isnan(features["norm_momentum"])
        assert math.isnan(features["rv_regime"])

    def test_norm_momentum_computed(self, extractor):
        """Normalized momentum should be finite with sufficient data."""
        prices = _make_prices(200)
        meta = _make_meta()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)
        if not math.isnan(features["rv_ratio"]):
            assert not math.isnan(features["norm_momentum"])

    def test_rv_features_in_feature_names(self, extractor):
        """RV features should be in the feature name list."""
        names = extractor.feature_names()
        assert "rv_ratio" in names
        assert "norm_momentum" in names
        assert "rv_regime" in names


class TestImpliedSkewnessFeature:
    """Tests for implied_skewness_25d feature (SVI-based)."""

    def test_in_feature_names(self, extractor):
        assert "implied_skewness_25d" in extractor.feature_names()

    def test_nan_without_options_chain(self, extractor):
        """Without options chain → NaN."""
        prices = _make_prices(200)
        meta = _make_meta()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)
        assert math.isnan(features["implied_skewness_25d"])

    def test_supplementary_not_core(self, extractor):
        """Should be supplementary, not core."""
        core = extractor.core_feature_names()
        assert "implied_skewness_25d" not in core

    def test_positive_for_negative_rho(self):
        """With negative rho (typical equity/crypto skew), put vol > call vol."""
        from sibyl.domains.crypto.vol_surface import SVIParams, _svi_total_variance

        params = SVIParams(a=0.04, b=0.15, rho=-0.5, m=0.0, sigma=0.1)
        w_put = float(_svi_total_variance(-0.25, params))
        w_call = float(_svi_total_variance(0.25, params))
        skew = w_put - w_call
        assert skew > 0, "Negative rho should produce positive skew"

    def test_near_zero_for_zero_rho(self):
        """With rho=0 (symmetric), skew should be near zero."""
        from sibyl.domains.crypto.vol_surface import SVIParams, _svi_total_variance

        params = SVIParams(a=0.04, b=0.15, rho=0.0, m=0.0, sigma=0.1)
        w_put = float(_svi_total_variance(-0.25, params))
        w_call = float(_svi_total_variance(0.25, params))
        skew = w_put - w_call
        assert abs(skew) < 0.01, "Zero rho should produce near-zero skew"
