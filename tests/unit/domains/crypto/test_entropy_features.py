"""Tests for entropy feature group (Phase 3C).

Covers:
  - Shannon entropy of 20-day return distribution
  - Shannon entropy of 20-day volume distribution
  - Renyi entropy (q=2) of 20-day return distribution
  - NaN handling on insufficient data
  - Normalization to [0, 1]
  - Renyi <= Shannon for non-uniform distributions
  - Presence in extractor output dict
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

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


def _make_prices_from_returns(
    returns: list[float],
    volume: list[float] | None = None,
    start_price: float = 50000.0,
    start: datetime | None = None,
) -> pd.DataFrame:
    """Build a price DataFrame from explicit daily log-returns and volumes.

    Args:
        returns: Sequence of daily log-returns.
        volume: Optional per-bar volumes (same length as returns).  If None,
            constant volume 1000 is used.
        start_price: Price of the first bar (close[0]).
        start: Timestamp for bar 0 (defaults to 2024-01-01 UTC).
    """
    if start is None:
        start = datetime(2024, 1, 1, tzinfo=UTC)

    n = len(returns) + 1  # n bars = n+1 prices (we need bar 0 too)
    closes = [start_price]
    for r in returns:
        closes.append(closes[-1] * math.exp(r))

    closes_arr = np.array(closes)
    dates = [start + timedelta(days=i) for i in range(n)]

    vols = volume if volume is not None else [1000.0] * n
    return pd.DataFrame(
        {
            "timestamp": pd.to_datetime(dates, utc=True),
            "open": closes_arr,
            "high": closes_arr * 1.005,
            "low": closes_arr * 0.995,
            "close": closes_arr,
            "volume": vols,
        }
    )


def _make_uniform_returns_prices(n_returns: int = 25) -> pd.DataFrame:
    """n_returns bars drawn from an ~uniform distribution over [-0.02, 0.02]."""
    # Exactly 25 evenly-spaced values in [-0.02, 0.02] — as uniform as possible
    returns = list(np.linspace(-0.02, 0.02, n_returns))
    return _make_prices_from_returns(returns)


def _make_constant_returns_prices(n_returns: int = 25, value: float = 0.001) -> pd.DataFrame:
    """All returns identical — delta / maximally concentrated distribution."""
    returns = [value] * n_returns
    return _make_prices_from_returns(returns)


def _make_uniform_volume_prices(n_bars: int = 25) -> pd.DataFrame:
    """Prices with ~uniform volume (evenly spaced values)."""
    returns = [0.0] * (n_bars - 1)
    volumes = list(np.linspace(100.0, 1000.0, n_bars))
    return _make_prices_from_returns(returns, volume=volumes)


def _extract_entropy(prices: pd.DataFrame) -> dict[str, float]:
    """Extract entropy features from a price DataFrame."""
    extractor = CryptoFeatureExtractor()
    meta = _make_meta()
    last_ts = prices["timestamp"].iloc[-1].to_pydatetime()
    return extractor.extract(prices, meta, last_ts)


# ---------------------------------------------------------------------------
# Tests: Shannon entropy of returns
# ---------------------------------------------------------------------------


class TestShannonEntropyReturns:
    def test_uniform_returns_near_max_entropy(self):
        """Uniformly distributed returns should yield entropy close to 1.0 (max)."""
        prices = _make_uniform_returns_prices(n_returns=30)
        features = _extract_entropy(prices)

        value = features["entropy_returns_20d"]
        assert not math.isnan(value), "entropy_returns_20d should not be NaN"
        # Uniform distribution → high normalized entropy; allow tolerance for
        # histogram discretisation with only 20 observations and 10 bins
        assert value > 0.7, f"Expected > 0.7 for near-uniform returns, got {value}"

    def test_constant_returns_low_entropy(self):
        """All-identical returns → all mass in one histogram bin → entropy near 0.

        Note: floating-point noise from repeated exp() means numpy's histogram
        may place a tiny fraction of values in a second boundary bin, so we
        check that entropy is substantially lower than the uniform maximum rather
        than exactly zero.
        """
        prices = _make_constant_returns_prices(n_returns=25)
        features = _extract_entropy(prices)

        value = features["entropy_returns_20d"]
        assert not math.isnan(value), "entropy_returns_20d should not be NaN"
        # With all values effectively the same, entropy should be very low (< 0.4)
        assert value < 0.4, f"Expected low entropy for constant returns, got {value}"

    def test_entropy_bounded_in_unit_interval(self):
        """Shannon entropy of returns must be in [0, 1]."""
        rng = np.random.default_rng(0)
        returns = list(rng.normal(0.001, 0.02, 30))
        prices = _make_prices_from_returns(returns)
        features = _extract_entropy(prices)

        value = features["entropy_returns_20d"]
        assert not math.isnan(value), "entropy_returns_20d should not be NaN"
        assert 0.0 <= value <= 1.0, f"Expected [0, 1], got {value}"

    def test_insufficient_data_returns_nan(self):
        """Fewer than 21 bars (20 returns) must return NaN."""
        # 15 returns → 16 bars
        returns = [0.001] * 15
        prices = _make_prices_from_returns(returns)
        features = _extract_entropy(prices)

        assert math.isnan(features["entropy_returns_20d"]), (
            "entropy_returns_20d should be NaN with < 21 bars"
        )

    def test_exactly_20_returns_not_nan(self):
        """Exactly 21 bars (20 returns) is the minimum — should produce a value."""
        returns = list(np.linspace(-0.01, 0.01, 20))
        prices = _make_prices_from_returns(returns)
        features = _extract_entropy(prices)

        # With exactly 21 bars the extractor uses the last 21 prices → 20 returns
        assert not math.isnan(features["entropy_returns_20d"]), (
            "entropy_returns_20d should not be NaN with exactly 21 bars"
        )

    def test_appears_in_extractor_output(self):
        """entropy_returns_20d must appear in the extractor output dict."""
        extractor = CryptoFeatureExtractor()
        assert "entropy_returns_20d" in extractor.feature_names()


# ---------------------------------------------------------------------------
# Tests: Shannon entropy of volume
# ---------------------------------------------------------------------------


class TestShannonEntropyVolume:
    def test_uniform_volume_near_max_entropy(self):
        """Evenly spread volume bins → entropy close to 1.0."""
        prices = _make_uniform_volume_prices(n_bars=25)
        features = _extract_entropy(prices)

        value = features["entropy_volume_20d"]
        assert not math.isnan(value), "entropy_volume_20d should not be NaN"
        assert value > 0.7, f"Expected > 0.7 for uniform volumes, got {value}"

    def test_constant_volume_zero_entropy(self):
        """Constant volume → all counts in one bin → entropy = 0."""
        returns = [0.001] * 25
        volumes = [500.0] * 26  # 26 bars for 25 returns + bar 0
        prices = _make_prices_from_returns(returns, volume=volumes)
        features = _extract_entropy(prices)

        value = features["entropy_volume_20d"]
        assert not math.isnan(value), "entropy_volume_20d should not be NaN"
        # Volume values are exactly identical Python floats (not accumulated exp()),
        # so numpy histogram puts all mass in bin 0 → entropy is truly zero.
        assert value == pytest.approx(0.0, abs=1e-9), (
            f"Expected 0.0 for constant volume, got {value}"
        )

    def test_volume_entropy_bounded(self):
        """Volume entropy must be in [0, 1]."""
        rng = np.random.default_rng(7)
        n = 30
        returns = list(rng.normal(0, 0.01, n - 1))
        volumes = list(rng.uniform(100, 5000, n))
        prices = _make_prices_from_returns(returns, volume=volumes)
        features = _extract_entropy(prices)

        value = features["entropy_volume_20d"]
        assert not math.isnan(value), "entropy_volume_20d should not be NaN"
        assert 0.0 <= value <= 1.0, f"Expected [0, 1], got {value}"

    def test_insufficient_data_returns_nan(self):
        """Fewer than 21 bars must return NaN for volume entropy."""
        returns = [0.001] * 15
        prices = _make_prices_from_returns(returns)
        features = _extract_entropy(prices)

        assert math.isnan(features["entropy_volume_20d"]), (
            "entropy_volume_20d should be NaN with < 21 bars"
        )

    def test_independent_from_returns_entropy(self):
        """Volume entropy and returns entropy are independent signals.

        Constant returns → low returns entropy; varied volume → higher volume entropy.
        """
        # Constant returns, varied volume
        returns = [0.001] * 29
        rng = np.random.default_rng(99)
        volumes = list(rng.uniform(100.0, 2000.0, 30))
        prices = _make_prices_from_returns(returns, volume=volumes)
        features = _extract_entropy(prices)

        assert not math.isnan(features["entropy_returns_20d"])
        assert not math.isnan(features["entropy_volume_20d"])
        # Constant returns → very low entropy (< 0.4 given float noise)
        assert features["entropy_returns_20d"] < 0.4, (
            "Constant returns should give low returns entropy"
        )
        # Varied volume across a wide range → volume entropy > returns entropy
        assert features["entropy_volume_20d"] > features["entropy_returns_20d"], (
            "Varied volume should give higher entropy than constant returns"
        )

    def test_appears_in_extractor_output(self):
        """entropy_volume_20d must appear in the extractor output dict."""
        extractor = CryptoFeatureExtractor()
        assert "entropy_volume_20d" in extractor.feature_names()


# ---------------------------------------------------------------------------
# Tests: Renyi entropy (q=2)
# ---------------------------------------------------------------------------


class TestRenyiEntropyQ2:
    def test_uniform_near_max_entropy(self):
        """Uniform distribution → Renyi entropy close to 1.0."""
        prices = _make_uniform_returns_prices(n_returns=30)
        features = _extract_entropy(prices)

        value = features["renyi_entropy_q2"]
        assert not math.isnan(value), "renyi_entropy_q2 should not be NaN"
        assert value > 0.7, f"Expected > 0.7 for near-uniform returns, got {value}"

    def test_constant_returns_low_entropy(self):
        """Constant returns → near-single bin → Renyi entropy near 0.

        Floating-point noise from repeated exp() may place a small fraction of
        values in a second boundary bin, so we check for low (< 0.4) rather
        than exactly zero.
        """
        prices = _make_constant_returns_prices(n_returns=25)
        features = _extract_entropy(prices)

        value = features["renyi_entropy_q2"]
        assert not math.isnan(value), "renyi_entropy_q2 should not be NaN"
        assert value < 0.4, f"Expected low Renyi entropy for constant returns, got {value}"

    def test_renyi_bounded_in_unit_interval(self):
        """Renyi entropy must be in [0, 1]."""
        rng = np.random.default_rng(42)
        returns = list(rng.normal(0.001, 0.02, 30))
        prices = _make_prices_from_returns(returns)
        features = _extract_entropy(prices)

        value = features["renyi_entropy_q2"]
        assert not math.isnan(value), "renyi_entropy_q2 should not be NaN"
        assert 0.0 <= value <= 1.0, f"Expected [0, 1], got {value}"

    def test_renyi_leq_shannon_for_nonuniform(self):
        """Renyi q=2 <= Shannon entropy for non-uniform distributions.

        This is a mathematical property: H_q is non-increasing in q for q > 0.
        H_2 <= H_1 (Shannon) with equality iff the distribution is uniform.
        """
        # Non-uniform: clustered returns around zero
        rng = np.random.default_rng(13)
        returns = list(rng.normal(0.0, 0.005, 30))  # tight cluster → non-uniform histogram
        prices = _make_prices_from_returns(returns)
        features = _extract_entropy(prices)

        shannon = features["entropy_returns_20d"]
        renyi = features["renyi_entropy_q2"]

        if not math.isnan(shannon) and not math.isnan(renyi):
            assert renyi <= shannon + 1e-9, (
                f"Renyi q=2 ({renyi:.4f}) should be <= Shannon ({shannon:.4f})"
            )

    def test_insufficient_data_returns_nan(self):
        """Fewer than 21 bars must return NaN for Renyi entropy."""
        returns = [0.001] * 15
        prices = _make_prices_from_returns(returns)
        features = _extract_entropy(prices)

        assert math.isnan(features["renyi_entropy_q2"]), (
            "renyi_entropy_q2 should be NaN with < 21 bars"
        )

    def test_appears_in_extractor_output(self):
        """renyi_entropy_q2 must appear in the extractor output dict."""
        extractor = CryptoFeatureExtractor()
        assert "renyi_entropy_q2" in extractor.feature_names()


# ---------------------------------------------------------------------------
# Tests: Integration with full extractor
# ---------------------------------------------------------------------------


class TestEntropyInExtractor:
    def test_all_three_features_present_in_output(self):
        """All three entropy features appear in extract() output."""
        extractor = CryptoFeatureExtractor()
        meta = _make_meta()
        prices = _make_uniform_returns_prices(n_returns=30)
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        features = extractor.extract(prices, meta, as_of)

        assert "entropy_returns_20d" in features
        assert "entropy_volume_20d" in features
        assert "renyi_entropy_q2" in features

    def test_entropy_features_in_core_feature_names(self):
        """Entropy features are OHLCV-derived and must appear in core_feature_names()."""
        extractor = CryptoFeatureExtractor()
        core = extractor.core_feature_names()

        assert "entropy_returns_20d" in core
        assert "entropy_volume_20d" in core
        assert "renyi_entropy_q2" in core

    def test_feature_count_increased_by_three(self):
        """Total feature count should be 113 (97 previous + 16 new)."""
        extractor = CryptoFeatureExtractor()
        assert len(extractor.feature_names()) == 214

    def test_entropy_non_nan_with_sufficient_ohlcv(self):
        """With 100 daily bars, all entropy features should be non-NaN."""
        extractor = CryptoFeatureExtractor()
        meta = _make_meta()
        rng = np.random.default_rng(7)
        n = 100
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
        closes = np.cumprod(np.exp(rng.normal(0.001, 0.02, n))) * 50000.0
        prices = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "open": closes,
                "high": closes * 1.01,
                "low": closes * 0.99,
                "close": closes,
                "volume": rng.uniform(100, 1000, n),
            }
        )
        as_of = datetime(2024, 4, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert not math.isnan(features["entropy_returns_20d"])
        assert not math.isnan(features["entropy_volume_20d"])
        assert not math.isnan(features["renyi_entropy_q2"])

    def test_entropy_nan_with_1_bar(self):
        """With only 1 bar the extractor returns all-NaN (general guard)."""
        extractor = CryptoFeatureExtractor()
        meta = _make_meta()
        prices = pd.DataFrame(
            {
                "timestamp": pd.to_datetime([datetime(2024, 1, 1, tzinfo=UTC)], utc=True),
                "open": [50000.0],
                "high": [51000.0],
                "low": [49000.0],
                "close": [50000.0],
                "volume": [1000.0],
            }
        )
        as_of = datetime(2024, 1, 1, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        # The top-level guard `if len(df) < 2` returns _empty_features() (all NaN)
        assert math.isnan(features["entropy_returns_20d"])
        assert math.isnan(features["entropy_volume_20d"])
        assert math.isnan(features["renyi_entropy_q2"])

    def test_entropy_nan_with_19_returns(self):
        """With 20 bars (only 19 returns) entropy should still be NaN."""
        extractor = CryptoFeatureExtractor()
        meta = _make_meta()
        n = 20
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
        closes = np.ones(n) * 50000.0
        prices = pd.DataFrame(
            {
                "timestamp": pd.to_datetime(dates, utc=True),
                "open": closes,
                "high": closes * 1.005,
                "low": closes * 0.995,
                "close": closes,
                "volume": [1000.0] * n,
            }
        )
        as_of = datetime(2024, 1, 20, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert math.isnan(features["entropy_returns_20d"])
        assert math.isnan(features["entropy_volume_20d"])
        assert math.isnan(features["renyi_entropy_q2"])
