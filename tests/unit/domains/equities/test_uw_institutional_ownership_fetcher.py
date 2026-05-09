"""Tests for UWInstitutionalOwnershipFetcher."""

from __future__ import annotations

import math
from unittest.mock import AsyncMock

import pytest

from sibyl.domains.equities.data.uw_institutional_ownership_fetcher import (
    UWInstitutionalOwnershipFetcher,
)


@pytest.fixture
def mock_client():
    client = AsyncMock()
    client.get = AsyncMock(return_value={})
    return client


@pytest.fixture
def fetcher(mock_client):
    return UWInstitutionalOwnershipFetcher(client=mock_client)


@pytest.mark.anyio
async def test_fetch_empty_response(fetcher, mock_client):
    mock_client.get.return_value = {}
    result = await fetcher.fetch("AAPL")
    assert result == []


@pytest.mark.anyio
async def test_fetch_parses_holders(fetcher, mock_client):
    mock_client.get.return_value = {
        "data": [
            {
                "name": "VANGUARD GROUP INC",
                "short_name": "Vanguard",
                "units": 5000,
                "units_change": -500,
                "value": "2934823.0",
                "inst_value": "1095205923.0",
                "inst_share_value": "582093953.0",
                "shares_outstanding": "148239423.0",
                "report_date": "2024-09-30",
                "filing_date": "2024-12-23",
                "first_buy": "2021-02-25",
                "tags": ["value_investor"],
            },
        ]
    }
    rows = await fetcher.fetch("AAPL")
    assert len(rows) == 1
    assert rows[0]["short_name"] == "Vanguard"
    assert rows[0]["units"] == 5000
    assert rows[0]["units_change"] == -500
    assert rows[0]["value"] == 2934823.0
    assert "value_investor" in rows[0]["tags"]


def test_compute_signals_empty():
    out = UWInstitutionalOwnershipFetcher.compute_signals([])
    assert math.isnan(out["uw_inst_holder_count"])
    assert math.isnan(out["uw_inst_top10_concentration"])


def test_compute_signals_basic_concentration():
    holders = [
        {
            "value": 1000.0,
            "units_change": 100,
            "tags": ["value_investor"],
            "shares_outstanding": 10000.0,
            "inst_value": 5000.0,
        },
        {
            "value": 500.0,
            "units_change": -50,
            "tags": [],
            "shares_outstanding": 0.0,
            "inst_value": float("nan"),
        },
        {
            "value": 250.0,
            "units_change": 0,
            "tags": ["activist"],
            "shares_outstanding": 0.0,
            "inst_value": float("nan"),
        },
    ]
    out = UWInstitutionalOwnershipFetcher.compute_signals(holders)
    assert out["uw_inst_holder_count"] == 3.0
    # Top-10 == all of them when only 3 holders
    assert math.isclose(out["uw_inst_top10_concentration"], 1.0)
    # Smart money: 1000 (value_investor) + 250 (activist) = 1250 / 1750
    assert math.isclose(out["uw_inst_smart_money_share"], 1250.0 / 1750.0)
    # Net change: +100 - 50 = +50, only counting non-zero
    assert out["uw_inst_net_units_change"] == 50.0
    # Buy ratio: 1 of 2 non-zero changes is positive
    assert math.isclose(out["uw_inst_buy_holder_ratio"], 0.5)
    assert out["uw_inst_total_inst_value"] == 1750.0
    # First holder with valid shares_outstanding wins: 5000 / 10000 = 0.5
    assert math.isclose(out["uw_inst_pct_of_float"], 0.5)
