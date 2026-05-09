"""Tests for UWInsiderTickerFlowFetcher."""

from __future__ import annotations

import math
from unittest.mock import AsyncMock

import pytest

from sibyl.domains.equities.data.uw_insider_ticker_flow_fetcher import (
    UWInsiderTickerFlowFetcher,
)


@pytest.fixture
def mock_client():
    client = AsyncMock()
    client.get = AsyncMock(return_value={})
    return client


@pytest.fixture
def fetcher(mock_client):
    return UWInsiderTickerFlowFetcher(client=mock_client)


@pytest.mark.anyio
async def test_fetch_empty_response(fetcher, mock_client):
    mock_client.get.return_value = {}
    result = await fetcher.fetch("AAPL")
    assert result == []


@pytest.mark.anyio
async def test_fetch_parses_flows(fetcher, mock_client):
    mock_client.get.return_value = {
        "data": [
            {
                "date": "2024-12-12",
                "buy_sell": "sell",
                "premium": "664386",
                "transactions": 54,
                "uniq_insiders": 10,
                "volume": 244331,
                "avg_price": 162.32,
            }
        ]
    }
    rows = await fetcher.fetch("AAPL")
    assert len(rows) == 1
    assert rows[0]["buy_sell"] == "sell"
    assert rows[0]["premium"] == 664386.0
    assert rows[0]["uniq_insiders"] == 10


def test_compute_signals_empty():
    out = UWInsiderTickerFlowFetcher.compute_signals([])
    assert math.isnan(out["uw_insiderflow_buy_premium_total"])


def test_compute_signals_basic():
    # API returns descending date — newest first
    flows = [
        {"date": "2024-12-15", "buy_sell": "buy", "premium": 200.0, "uniq_insiders": 4},
        {"date": "2024-12-14", "buy_sell": "buy", "premium": 100.0, "uniq_insiders": 1},
        {"date": "2024-12-13", "buy_sell": "sell", "premium": 50.0, "uniq_insiders": 2},
        {"date": "2024-12-12", "buy_sell": "buy", "premium": 50.0, "uniq_insiders": 3},
        {"date": "2024-12-11", "buy_sell": "sell", "premium": 100.0, "uniq_insiders": 5},
        {"date": "2024-12-10", "buy_sell": "buy", "premium": 25.0, "uniq_insiders": 1},
    ]
    out = UWInsiderTickerFlowFetcher.compute_signals(flows)

    # 4 buy days: 200 + 100 + 50 + 25 = 375
    assert out["uw_insiderflow_buy_premium_total"] == 375.0
    # 2 sell days: 50 + 100 = 150
    assert out["uw_insiderflow_sell_premium_total"] == 150.0
    # Ratio
    assert math.isclose(out["uw_insiderflow_buy_sell_premium_ratio"], 375.0 / 150.0)
    # Avg unique insiders on buy days: (4+1+3+1)/4 = 2.25
    assert math.isclose(out["uw_insiderflow_avg_uniq_insiders_buy"], 2.25)
    # Max single-day buy premium
    assert out["uw_insiderflow_max_buy_premium_day"] == 200.0
    # Recent 5: indices 0..4 → buys at 0,1,3 → premium 200+100+50 = 350
    # Share = 350 / 375
    assert math.isclose(out["uw_insiderflow_recent_5d_buy_share"], 350.0 / 375.0)
    # Cluster days (≥3 unique insiders): index 0 (4) + index 3 (3) = 2
    assert out["uw_insiderflow_cluster_day_count"] == 2.0


def test_compute_signals_buy_only_caps_ratio():
    flows = [{"date": "x", "buy_sell": "buy", "premium": 100.0, "uniq_insiders": 1}]
    out = UWInsiderTickerFlowFetcher.compute_signals(flows)
    assert out["uw_insiderflow_buy_sell_premium_ratio"] == 10.0
