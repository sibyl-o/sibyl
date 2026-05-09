"""Tests for UWETFHoldingsFetcher."""

from __future__ import annotations

import math
from unittest.mock import AsyncMock

import pytest

from sibyl.domains.equities.data.uw_etf_holdings_fetcher import (
    UWETFHoldingsFetcher,
)


@pytest.fixture
def mock_client():
    client = AsyncMock()
    client.get = AsyncMock(return_value={})
    return client


@pytest.fixture
def fetcher(mock_client):
    return UWETFHoldingsFetcher(client=mock_client)


@pytest.mark.anyio
async def test_fetch_empty_response(fetcher, mock_client):
    mock_client.get.return_value = {}
    result = await fetcher.fetch("XLK")
    assert result == []


@pytest.mark.anyio
async def test_fetch_parses_holdings(fetcher, mock_client):
    mock_client.get.return_value = {
        "data": [
            {
                "ticker": "AAPL",
                "name": "APPLE INC",
                "sector": "Technology",
                "weight": "7.335",
                "shares": 169938760,
                "close": "194.84",
                "prev_price": "197.14",
                "volume": 12314310,
                "avg30_volume": "52433648",
                "call_premium": "45254976",
                "put_premium": "16338631",
                "bullish_premium": "22987045",
                "bearish_premium": "32565174",
                "type": "stock",
            },
        ]
    }
    rows = await fetcher.fetch("XLK")
    assert len(rows) == 1
    assert rows[0]["ticker"] == "AAPL"
    assert rows[0]["weight"] == 7.335
    assert rows[0]["call_premium"] == 45254976.0


def test_compute_signals_empty():
    out = UWETFHoldingsFetcher.compute_signals([])
    assert math.isnan(out["uw_etf_holdings_count"])


def test_compute_signals_concentration_and_skew():
    holdings = [
        {
            "ticker": "AAPL",
            "weight": 8.0,
            "call_premium": 100.0,
            "put_premium": 50.0,
            "bullish_premium": 80.0,
            "bearish_premium": 30.0,
        },
        {
            "ticker": "MSFT",
            "weight": 6.0,
            "call_premium": 50.0,
            "put_premium": 100.0,
            "bullish_premium": 30.0,
            "bearish_premium": 80.0,
        },
        {
            "ticker": "NVDA",
            "weight": 5.0,
            "call_premium": float("nan"),
            "put_premium": float("nan"),
            "bullish_premium": 40.0,
            "bearish_premium": 40.0,
        },
    ]
    out = UWETFHoldingsFetcher.compute_signals(holdings)
    assert out["uw_etf_holdings_count"] == 3.0
    assert math.isclose(out["uw_etf_top1_weight"], 8.0)
    assert math.isclose(out["uw_etf_top10_weight"], 19.0)  # all of them
    # Skew: AAPL +0.333, MSFT -0.333 → mean 0
    assert math.isclose(out["uw_etf_avg_call_put_skew"], 0.0)
    # Bullish share: AAPL bullish, MSFT bearish, NVDA tie (not bullish) → 1/3
    assert math.isclose(out["uw_etf_bullish_share"], 1.0 / 3.0)
    # Options coverage: 2 of 3 had valid call+put data
    assert math.isclose(out["uw_etf_options_coverage"], 2.0 / 3.0)


def test_aggregate_passive_exposure_finds_ticker_across_etfs():
    per_etf = {
        "XLK": [{"ticker": "AAPL", "weight": 7.5}, {"ticker": "MSFT", "weight": 6.0}],
        "QQQ": [{"ticker": "AAPL", "weight": 8.0}, {"ticker": "GOOG", "weight": 4.0}],
        "SPY": [{"ticker": "MSFT", "weight": 5.5}],
    }
    # AAPL appears in XLK + QQQ
    out = UWETFHoldingsFetcher.aggregate_passive_exposure(per_etf, "AAPL")
    assert math.isclose(out["uw_etf_passive_weight"], 15.5)
    assert out["uw_etf_passive_etf_count"] == 2.0


def test_aggregate_passive_exposure_missing_ticker_returns_nan():
    per_etf = {"XLK": [{"ticker": "AAPL", "weight": 7.5}]}
    out = UWETFHoldingsFetcher.aggregate_passive_exposure(per_etf, "TSLA")
    assert math.isnan(out["uw_etf_passive_weight"])
    assert out["uw_etf_passive_etf_count"] == 0.0
