"""Tests for options IV fetcher."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.data.options_iv_fetcher import (
    IV_FEATURE_NAMES,
    OptionsIVFetcher,
)


@dataclass
class MockContract:
    symbol: str
    underlying_symbol: str
    expiration_date: str
    strike_price: float
    option_type: str
    status: str = "active"


@dataclass
class MockSnapshot:
    symbol: str
    implied_volatility: float
    volume: int
    open_interest: int
    bid_price: float = 1.0
    ask_price: float = 1.5
    bid_size: int = 10
    ask_size: int = 10
    last_price: float = 1.25


def _make_chain(spot: float = 100.0) -> tuple[list, list, dict]:
    """Create mock options chain around spot price."""
    from datetime import date, timedelta

    today = date.today()
    exp_30d = (today + timedelta(days=30)).isoformat()
    exp_60d = (today + timedelta(days=60)).isoformat()

    calls = [
        MockContract(f"X{exp_30d}C00095000", "X", exp_30d, 95.0, "call"),
        MockContract(f"X{exp_30d}C00100000", "X", exp_30d, 100.0, "call"),  # ATM
        MockContract(f"X{exp_30d}C00105000", "X", exp_30d, 105.0, "call"),
        MockContract(f"X{exp_60d}C00100000", "X", exp_60d, 100.0, "call"),  # 60d ATM
    ]
    puts = [
        MockContract(f"X{exp_30d}P00095000", "X", exp_30d, 95.0, "put"),
        MockContract(f"X{exp_30d}P00100000", "X", exp_30d, 100.0, "put"),
        MockContract(f"X{exp_30d}P00105000", "X", exp_30d, 105.0, "put"),
    ]

    snapshots = {}
    for c in calls:
        iv = 0.25 if c.strike_price == 100.0 else 0.28
        snapshots[c.symbol] = MockSnapshot(
            c.symbol, iv, volume=1000, open_interest=5000
        )
    for p in puts:
        iv = 0.30 if p.strike_price == 95.0 else 0.26
        snapshots[p.symbol] = MockSnapshot(
            p.symbol, iv, volume=800, open_interest=4000
        )

    return calls, puts, snapshots


class TestOptionsIVFetcher:
    def test_feature_names(self) -> None:
        assert len(IV_FEATURE_NAMES) == 7
        assert "iv_atm_30d" in IV_FEATURE_NAMES
        assert "iv_realized_spread" in IV_FEATURE_NAMES

    def test_empty_when_no_client(self) -> None:
        fetcher = OptionsIVFetcher()
        # Can't fetch without client, but compute_features_from_prices works
        prices = pd.DataFrame({
            "close": np.random.default_rng(42).uniform(90, 110, 30)
        })
        result = OptionsIVFetcher.compute_features_from_prices(prices)
        assert "realized_vol_21d" in result
        assert not np.isnan(result["realized_vol_21d"])

    def test_realized_vol_from_prices(self) -> None:
        rng = np.random.default_rng(42)
        prices = pd.DataFrame({
            "close": 100.0 + np.cumsum(rng.standard_normal(60) * 0.5)
        })
        result = OptionsIVFetcher.compute_features_from_prices(prices)
        vol = result["realized_vol_21d"]
        # Annualized vol should be reasonable (5-50%)
        assert 0.01 < vol < 1.0

    def test_realized_vol_insufficient_data(self) -> None:
        prices = pd.DataFrame({"close": [100.0, 101.0]})
        result = OptionsIVFetcher.compute_features_from_prices(prices)
        assert np.isnan(result["realized_vol_21d"])

    @pytest.mark.asyncio
    async def test_fetch_iv_features(self) -> None:
        calls, puts, snapshots = _make_chain()

        fetcher = OptionsIVFetcher()
        mock_client = AsyncMock()
        mock_client.get_options_chain = AsyncMock(side_effect=[calls, puts])
        mock_client.get_options_snapshot = AsyncMock(return_value=snapshots)
        fetcher._client = mock_client

        result = await fetcher.fetch_iv_features(
            "X", spot_price=100.0, realized_vol_21d=0.20
        )

        # ATM IV should be ~0.25 (the 100-strike call IV)
        assert not np.isnan(result["iv_atm_30d"])
        assert 0.20 < result["iv_atm_30d"] < 0.35

        # VRP: IV - realized vol
        assert not np.isnan(result["iv_realized_spread"])
        assert result["iv_realized_spread"] > 0  # IV > realized

        # Put-call ratios
        assert not np.isnan(result["pc_ratio_volume"])
        assert result["pc_ratio_volume"] > 0

    @pytest.mark.asyncio
    async def test_fetch_empty_chain(self) -> None:
        fetcher = OptionsIVFetcher()
        mock_client = AsyncMock()
        mock_client.get_options_chain = AsyncMock(return_value=[])
        fetcher._client = mock_client

        result = await fetcher.fetch_iv_features("NOPE", spot_price=50.0)
        assert all(np.isnan(result[k]) for k in IV_FEATURE_NAMES)

    @pytest.mark.asyncio
    async def test_iv_percentile(self) -> None:
        calls, puts, snapshots = _make_chain()

        fetcher = OptionsIVFetcher()
        mock_client = AsyncMock()
        mock_client.get_options_chain = AsyncMock(side_effect=[calls, puts])
        mock_client.get_options_snapshot = AsyncMock(return_value=snapshots)
        fetcher._client = mock_client

        # Provide IV history where current IV is above most
        iv_history = [0.15, 0.18, 0.20, 0.22, 0.24]
        result = await fetcher.fetch_iv_features(
            "X", spot_price=100.0, iv_history=iv_history
        )
        # Current ATM IV ~0.25 is above all 5 history values
        assert result["iv_percentile_252d"] >= 0.8

    def test_find_atm_iv(self) -> None:
        fetcher = OptionsIVFetcher()
        options = [
            {"strike": 95.0, "dte": 30, "iv": 0.28, "moneyness": -0.05},
            {"strike": 100.0, "dte": 30, "iv": 0.25, "moneyness": 0.0},
            {"strike": 105.0, "dte": 30, "iv": 0.27, "moneyness": 0.05},
        ]
        atm = fetcher._find_atm_iv(options, target_dte=30)
        # Should average the 3 closest-to-ATM (all within tolerance)
        assert atm is not None
        assert 0.24 < atm < 0.28

    def test_compute_skew(self) -> None:
        fetcher = OptionsIVFetcher()
        calls = [
            {"strike": 105.0, "dte": 30, "iv": 0.22, "moneyness": 0.049},
        ]
        puts = [
            {"strike": 95.0, "dte": 30, "iv": 0.30, "moneyness": -0.051},
        ]
        skew = fetcher._compute_skew(calls, puts, spot=100.0)
        # Put IV (0.30) - Call IV (0.22) = 0.08
        assert skew is not None
        assert abs(skew - 0.08) < 0.01

    @pytest.mark.asyncio
    async def test_fetch_and_cache(self, tmp_path: Path) -> None:
        calls, puts, snapshots = _make_chain()

        fetcher = OptionsIVFetcher(cache_dir=str(tmp_path / "iv_cache"))
        mock_client = AsyncMock()
        mock_client.get_options_chain = AsyncMock(side_effect=[calls, puts])
        mock_client.get_options_snapshot = AsyncMock(return_value=snapshots)
        fetcher._client = mock_client

        result = await fetcher.fetch_and_cache("X", spot_price=100.0)
        assert not np.isnan(result["iv_atm_30d"])

        # Check cache file exists
        cache_path = tmp_path / "iv_cache" / "X.parquet"
        assert cache_path.exists()

        # Load and verify
        df = pd.read_parquet(cache_path)
        assert len(df) == 1
        assert "iv_atm_30d" in df.columns

    def test_load_cached_empty(self, tmp_path: Path) -> None:
        fetcher = OptionsIVFetcher(cache_dir=str(tmp_path / "empty"))
        df = fetcher.load_cached("AAPL")
        assert df.empty
