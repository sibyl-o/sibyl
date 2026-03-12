"""Tests for CryptoVolatilityBridge."""

from __future__ import annotations

import math
import time
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.shared.crypto_vol_bridge import CryptoVolatilityBridge


@pytest.fixture
def tmp_data_dir(tmp_path: Path) -> Path:
    """Create temp dir with synthetic BTC and fear_greed parquets."""
    n = 200
    rng = np.random.RandomState(42)
    close = 40000.0 + np.cumsum(rng.randn(n) * 500)
    close = np.maximum(close, 1000.0)
    high = close + rng.uniform(100, 500, size=n)
    low = close - rng.uniform(100, 500, size=n)
    low = np.maximum(low, 500.0)
    ts = pd.date_range("2025-06-01", periods=n, freq="D")

    btc_df = pd.DataFrame(
        {
            "timestamp": ts,
            "close": close,
            "high": high,
            "low": low,
        }
    )
    btc_df.to_parquet(tmp_path / "BTC_1d.parquet", index=False)

    fg_df = pd.DataFrame(
        {
            "timestamp": ts[-30:],
            "value": rng.randint(10, 90, size=30),
            "classification": ["neutral"] * 30,
        }
    )
    fg_df.to_parquet(tmp_path / "fear_greed.parquet", index=False)

    return tmp_path


@pytest.fixture
def bridge(tmp_data_dir: Path) -> CryptoVolatilityBridge:
    return CryptoVolatilityBridge(data_dir=tmp_data_dir)


class TestComputeSignals:
    def test_returns_seven_keys(self, bridge: CryptoVolatilityBridge) -> None:
        signals = bridge.compute_signals()
        expected = {
            "btc_vol_zscore_30d",
            "btc_vol_term_structure",
            "btc_jump_ratio",
            "btc_regime_conviction",
            "btc_vol_of_vol",
            "crypto_vol_spillover",
            "btc_vol_momentum",
        }
        assert expected == set(signals.keys())

    def test_values_are_finite(self, bridge: CryptoVolatilityBridge) -> None:
        signals = bridge.compute_signals()
        for key, val in signals.items():
            assert isinstance(val, float), f"{key} is not float"
            assert math.isfinite(val), f"{key} is not finite: {val}"

    def test_vol_zscore_reasonable(self, bridge: CryptoVolatilityBridge) -> None:
        signals = bridge.compute_signals()
        z = signals["btc_vol_zscore_30d"]
        assert -5.0 < z < 5.0

    def test_term_structure_positive(self, bridge: CryptoVolatilityBridge) -> None:
        signals = bridge.compute_signals()
        ts = signals["btc_vol_term_structure"]
        assert ts > 0.0

    def test_jump_ratio_bounded(self, bridge: CryptoVolatilityBridge) -> None:
        signals = bridge.compute_signals()
        jr = signals["btc_jump_ratio"]
        assert 0.0 <= jr <= 1.0

    def test_cache_returns_same_object(self, bridge: CryptoVolatilityBridge) -> None:
        s1 = bridge.compute_signals()
        s2 = bridge.compute_signals()
        assert s1 is s2

    def test_invalidate_clears_cache(self, bridge: CryptoVolatilityBridge) -> None:
        s1 = bridge.compute_signals()
        bridge.invalidate()
        s2 = bridge.compute_signals()
        assert s1 is not s2

    def test_missing_parquet_returns_nan(self, tmp_path: Path) -> None:
        bridge = CryptoVolatilityBridge(data_dir=tmp_path)
        signals = bridge.compute_signals()
        assert all(math.isnan(v) for v in signals.values())

    def test_short_data_returns_nan(self, tmp_path: Path) -> None:
        """Less than 100 bars → all NaN."""
        n = 50
        ts = pd.date_range("2025-01-01", periods=n, freq="D")
        df = pd.DataFrame(
            {
                "timestamp": ts,
                "close": [100.0] * n,
                "high": [101.0] * n,
                "low": [99.0] * n,
            }
        )
        df.to_parquet(tmp_path / "BTC_1d.parquet", index=False)

        bridge = CryptoVolatilityBridge(data_dir=tmp_path)
        signals = bridge.compute_signals()
        assert all(math.isnan(v) for v in signals.values())


class TestGetFearGreed:
    def test_returns_normalized_value(self, bridge: CryptoVolatilityBridge) -> None:
        fg = bridge.get_fear_greed()
        assert fg is not None
        assert 0.0 <= fg <= 1.0

    def test_missing_parquet_returns_none(self, tmp_path: Path) -> None:
        bridge = CryptoVolatilityBridge(data_dir=tmp_path)
        assert bridge.get_fear_greed() is None

    def test_cache_returns_same(self, bridge: CryptoVolatilityBridge) -> None:
        v1 = bridge.get_fear_greed()
        v2 = bridge.get_fear_greed()
        assert v1 == v2

    def test_invalidate_clears_fg_cache(self, bridge: CryptoVolatilityBridge) -> None:
        bridge.get_fear_greed()
        assert bridge._fg_cache is not None
        bridge.invalidate()
        assert bridge._fg_cache is None

    def test_empty_parquet_returns_none(self, tmp_path: Path) -> None:
        df = pd.DataFrame(
            {"timestamp": pd.Series(dtype="datetime64[ns]"), "value": pd.Series(dtype="float64")}
        )
        df.to_parquet(tmp_path / "fear_greed.parquet", index=False)
        bridge = CryptoVolatilityBridge(data_dir=tmp_path)
        assert bridge.get_fear_greed() is None
