"""Tests for liquidity features: Amihud illiquidity and Roll spread.

Covers:
  - Amihud: basic computation, higher impact = less liquid, zero volume,
    insufficient data, 60d window, interval-aware lookbacks
  - Roll: negative autocov -> positive spread, positive autocov -> 0,
    insufficient data, 60d window, interval-aware lookbacks
  - Integration: features present in CryptoFeatureExtractor output,
    feature_names list correct, total count = 97
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
from sibyl.domains.crypto.features.liquidity_features import LiquidityFeatureExtractor

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_meta() -> ContractMetadata:
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id="TEST-BTC",
        extra={
            "asset": "BTC",
            "strike": 50000,
            "expiry_year": 2025,
            "expiry_month": 6,
            "expiry_day": 15,
        },
    )


def _make_prices(
    n: int = 100,
    *,
    start_price: float = 50000.0,
    daily_return: float = 0.001,
    volume: float | list[float] | np.ndarray = 1000.0,
    seed: int = 42,
) -> tuple[np.ndarray, np.ndarray]:
    """Build close and volume arrays for standalone extractor tests.

    Returns:
        (close, volume) as numpy arrays of length n.
    """
    rng = np.random.default_rng(seed)
    log_returns = rng.normal(daily_return, 0.02, n - 1)
    close = np.empty(n)
    close[0] = start_price
    for i in range(1, n):
        close[i] = close[i - 1] * math.exp(log_returns[i - 1])

    if isinstance(volume, (int, float)):
        vol = np.full(n, volume)
    else:
        vol = np.asarray(volume, dtype=float)

    return close, vol


def _make_prices_df(
    n: int = 100,
    *,
    seed: int = 42,
    volume: float = 1000.0,
) -> pd.DataFrame:
    """Build a full OHLCV DataFrame for integration tests."""
    rng = np.random.default_rng(seed)
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
    log_returns = rng.normal(0.001, 0.02, n)
    closes = np.cumprod(np.exp(log_returns)) * 50000.0
    return pd.DataFrame({
        "timestamp": pd.to_datetime(dates, utc=True),
        "open": closes * 0.999,
        "high": closes * 1.005,
        "low": closes * 0.995,
        "close": closes,
        "volume": np.full(n, volume),
    })


# ===========================================================================
# Amihud illiquidity
# ===========================================================================


class TestAmihudBasic:
    def test_basic_computation(self):
        """Amihud should produce a positive finite value with normal data."""
        close, volume = _make_prices(50, volume=1000.0)
        ext = LiquidityFeatureExtractor()
        features = ext.extract(close, volume)

        value = features["amihud_illiquidity_20d"]
        assert not math.isnan(value), "Expected non-NaN for 50 bars"
        assert value > 0, "Amihud illiquidity should be positive"
        assert math.isfinite(value), "Should be finite"

    def test_higher_impact_less_liquid(self):
        """Lower volume with same price moves should give higher Amihud."""
        close, _ = _make_prices(50, volume=1000.0)
        vol_high = np.full(50, 10000.0)
        vol_low = np.full(50, 100.0)

        ext = LiquidityFeatureExtractor()
        amihud_liquid = ext.extract(close, vol_high)["amihud_illiquidity_20d"]
        amihud_illiquid = ext.extract(close, vol_low)["amihud_illiquidity_20d"]

        assert amihud_illiquid > amihud_liquid, (
            f"Lower volume should give higher Amihud: {amihud_illiquid} vs {amihud_liquid}"
        )

    def test_zero_volume_all_bars_returns_nan(self):
        """All-zero volume in the window should return NaN."""
        close, _ = _make_prices(30, volume=0.0)
        volume = np.zeros(30)
        ext = LiquidityFeatureExtractor()
        features = ext.extract(close, volume)

        assert math.isnan(features["amihud_illiquidity_20d"]), (
            "All-zero volume should return NaN"
        )

    def test_zero_volume_some_bars_skipped(self):
        """Some zero-volume bars should be skipped, not cause NaN."""
        close, _ = _make_prices(30, volume=1000.0)
        volume = np.full(30, 1000.0)
        # Zero out half the bars
        volume[::2] = 0.0

        ext = LiquidityFeatureExtractor()
        features = ext.extract(close, volume)
        value = features["amihud_illiquidity_20d"]

        assert not math.isnan(value), "Should compute from non-zero volume bars"
        assert value > 0

    def test_insufficient_data_returns_nan(self):
        """Fewer than 2 close prices should return NaN."""
        close = np.array([50000.0])
        volume = np.array([1000.0])
        ext = LiquidityFeatureExtractor()
        features = ext.extract(close, volume)

        assert math.isnan(features["amihud_illiquidity_20d"])

    def test_60d_window(self):
        """60d Amihud should use a longer lookback."""
        close, volume = _make_prices(100, volume=1000.0)
        ext = LiquidityFeatureExtractor()
        features = ext.extract(close, volume)

        value = features["amihud_illiquidity_60d"]
        assert not math.isnan(value), "Expected non-NaN for 100 bars"
        assert value > 0

    def test_interval_aware_1h(self):
        """At 1h interval, 20d = 480 bars lookback."""
        # Create enough bars for 1h interval (need > 480)
        close, volume = _make_prices(500, volume=1000.0, seed=7)
        ext = LiquidityFeatureExtractor(interval="1h")
        features = ext.extract(close, volume)

        # With 500 bars and 1h interval, 20d = 480 bars which is within range
        value = features["amihud_illiquidity_20d"]
        assert not math.isnan(value), "Should compute at 1h interval with enough bars"

    def test_interval_aware_4h(self):
        """At 4h interval, 20d = 120 bars lookback."""
        close, volume = _make_prices(150, volume=1000.0, seed=13)
        ext = LiquidityFeatureExtractor(interval="4h")
        features = ext.extract(close, volume)

        value = features["amihud_illiquidity_20d"]
        assert not math.isnan(value), "Should compute at 4h interval with enough bars"

    def test_scale_factor_1e6(self):
        """Amihud includes the 1e6 scaling factor."""
        # With known values: |return| ~ 0.02, volume = 1e6
        # ratio ~ 0.02 / 1e6 = 2e-8, * 1e6 = 0.02
        close = np.array([100.0, 102.0, 100.0])  # ~2% moves
        volume = np.array([1e6, 1e6, 1e6])
        ext = LiquidityFeatureExtractor()
        features = ext.extract(close, volume)

        value = features["amihud_illiquidity_20d"]
        assert not math.isnan(value)
        # The scaling should make the value reasonable (not microscopic)
        assert value > 0.001, f"Expected non-trivial value with 1e6 scale, got {value}"


# ===========================================================================
# Roll spread
# ===========================================================================


class TestRollBasic:
    def test_negative_autocov_positive_spread(self):
        """Bid-ask bounce (alternating up/down) should give positive spread."""
        # Alternating returns create negative autocovariance
        prices = [100.0]
        for i in range(40):
            if i % 2 == 0:
                prices.append(prices[-1] * 1.01)  # +1%
            else:
                prices.append(prices[-1] * 0.99)  # -1%
        close = np.array(prices)
        volume = np.full(len(close), 1000.0)

        ext = LiquidityFeatureExtractor()
        features = ext.extract(close, volume)

        value = features["roll_spread_20d"]
        assert not math.isnan(value), "Expected non-NaN for alternating returns"
        assert value > 0, f"Negative autocov should give positive Roll spread, got {value}"

    def test_positive_autocov_zero_spread(self):
        """Trending returns (positive autocov) should give spread ~ 0."""
        # Monotonically increasing prices = positive autocov
        close = np.exp(np.linspace(0, 0.5, 50)) * 50000.0
        volume = np.full(50, 1000.0)

        ext = LiquidityFeatureExtractor()
        features = ext.extract(close, volume)

        value = features["roll_spread_20d"]
        # Floating-point noise may produce a tiny negative autocov; check near-zero
        assert value == pytest.approx(0.0, abs=1e-10), (
            f"Positive autocov should give Roll spread ~ 0, got {value}"
        )

    def test_insufficient_data_returns_nan(self):
        """Fewer than 3 prices (2 returns) should return NaN."""
        close = np.array([50000.0, 50100.0])
        volume = np.array([1000.0, 1000.0])
        ext = LiquidityFeatureExtractor()
        features = ext.extract(close, volume)

        assert math.isnan(features["roll_spread_20d"]), (
            "Need >= 3 prices for Roll spread"
        )

    def test_single_price_returns_nan(self):
        """Single price should return NaN."""
        close = np.array([50000.0])
        volume = np.array([1000.0])
        ext = LiquidityFeatureExtractor()
        features = ext.extract(close, volume)

        assert math.isnan(features["roll_spread_20d"])

    def test_60d_window(self):
        """60d Roll spread should use a longer lookback."""
        # Alternating returns for negative autocov
        prices = [100.0]
        for i in range(80):
            if i % 2 == 0:
                prices.append(prices[-1] * 1.005)
            else:
                prices.append(prices[-1] * 0.995)
        close = np.array(prices)
        volume = np.full(len(close), 1000.0)

        ext = LiquidityFeatureExtractor()
        features = ext.extract(close, volume)

        value = features["roll_spread_60d"]
        assert not math.isnan(value), "Expected non-NaN for 81 bars"
        assert value > 0

    def test_interval_aware_1h(self):
        """At 1h interval, 20d = 480 bars lookback for Roll."""
        # Build alternating returns for enough bars
        prices = [100.0]
        for i in range(500):
            if i % 2 == 0:
                prices.append(prices[-1] * 1.002)
            else:
                prices.append(prices[-1] * 0.998)
        close = np.array(prices)
        volume = np.full(len(close), 1000.0)

        ext = LiquidityFeatureExtractor(interval="1h")
        features = ext.extract(close, volume)

        value = features["roll_spread_20d"]
        assert not math.isnan(value), "Should compute at 1h interval"
        assert value > 0

    def test_roll_non_negative(self):
        """Roll spread is always >= 0 by construction."""
        rng = np.random.default_rng(99)
        for seed in range(5):
            close = np.cumprod(np.exp(rng.normal(0, 0.02, 50))) * 50000
            volume = np.full(50, 1000.0)
            ext = LiquidityFeatureExtractor()
            features = ext.extract(close, volume)

            for name in ["roll_spread_20d", "roll_spread_60d"]:
                val = features[name]
                if not math.isnan(val):
                    assert val >= 0, f"{name} should be non-negative, got {val}"


# ===========================================================================
# LiquidityFeatureExtractor standalone
# ===========================================================================


class TestLiquidityExtractorStandalone:
    def test_feature_names(self):
        """feature_names() returns the 4 expected names in order."""
        ext = LiquidityFeatureExtractor()
        names = ext.feature_names()
        assert names == [
            "amihud_illiquidity_20d",
            "amihud_illiquidity_60d",
            "roll_spread_20d",
            "roll_spread_60d",
        ]

    def test_extract_returns_all_four_keys(self):
        """extract() always returns exactly 4 keys."""
        close, volume = _make_prices(50)
        ext = LiquidityFeatureExtractor()
        features = ext.extract(close, volume)
        assert set(features.keys()) == set(ext.feature_names())

    def test_empty_arrays(self):
        """Empty arrays should return all NaN."""
        ext = LiquidityFeatureExtractor()
        features = ext.extract(np.array([]), np.array([]))
        for name in ext.feature_names():
            assert math.isnan(features[name]), f"{name} should be NaN for empty input"

    def test_default_interval_1d(self):
        """Default interval is 1d (bars per day = 1)."""
        ext = LiquidityFeatureExtractor()
        assert ext._bpd == 1
        assert ext._bars(20) == 20

    def test_interval_1h_scaling(self):
        """1h interval scales lookback windows correctly."""
        ext = LiquidityFeatureExtractor(interval="1h")
        assert ext._bpd == 24
        assert ext._bars(20) == 480
        assert ext._bars(60) == 1440


# ===========================================================================
# Integration with CryptoFeatureExtractor
# ===========================================================================


class TestLiquidityInExtractor:
    def test_all_four_features_present(self):
        """All 4 liquidity features appear in extract() output."""
        extractor = CryptoFeatureExtractor()
        meta = _make_meta()
        prices = _make_prices_df(n=100)
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)

        for name in [
            "amihud_illiquidity_20d",
            "amihud_illiquidity_60d",
            "roll_spread_20d",
            "roll_spread_60d",
        ]:
            assert name in features, f"{name} missing from extractor output"

    def test_feature_names_include_liquidity(self):
        """feature_names() includes all 4 liquidity features."""
        extractor = CryptoFeatureExtractor()
        names = extractor.feature_names()
        for name in [
            "amihud_illiquidity_20d",
            "amihud_illiquidity_60d",
            "roll_spread_20d",
            "roll_spread_60d",
        ]:
            assert name in names, f"{name} missing from feature_names()"

    def test_feature_count_97(self):
        """Total feature count should be 97 (93 previous + 4 liquidity)."""
        extractor = CryptoFeatureExtractor()
        assert len(extractor.feature_names()) == 97

    def test_liquidity_in_supplementary(self):
        """Liquidity features should NOT be in core_feature_names()."""
        extractor = CryptoFeatureExtractor()
        core = extractor.core_feature_names()
        for name in [
            "amihud_illiquidity_20d",
            "amihud_illiquidity_60d",
            "roll_spread_20d",
            "roll_spread_60d",
        ]:
            assert name not in core, (
                f"{name} should be supplementary (volume quality dependent)"
            )

    def test_non_nan_with_sufficient_data(self):
        """With 100 daily bars and non-zero volume, liquidity features are non-NaN."""
        extractor = CryptoFeatureExtractor()
        meta = _make_meta()
        prices = _make_prices_df(n=100, volume=5000.0)
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)

        for name in ["amihud_illiquidity_20d", "roll_spread_20d"]:
            assert not math.isnan(features[name]), (
                f"{name} should be non-NaN with 100 bars"
            )

    def test_nan_with_insufficient_data(self):
        """With only 1 bar, all features including liquidity are NaN."""
        extractor = CryptoFeatureExtractor()
        meta = _make_meta()
        prices = pd.DataFrame({
            "timestamp": pd.to_datetime([datetime(2024, 1, 1, tzinfo=UTC)], utc=True),
            "open": [50000.0],
            "high": [51000.0],
            "low": [49000.0],
            "close": [50000.0],
            "volume": [1000.0],
        })
        as_of = datetime(2024, 1, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        for name in [
            "amihud_illiquidity_20d",
            "amihud_illiquidity_60d",
            "roll_spread_20d",
            "roll_spread_60d",
        ]:
            assert math.isnan(features[name]), f"{name} should be NaN with 1 bar"
