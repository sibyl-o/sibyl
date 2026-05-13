"""Tests for FinnhubEarningsCalendarFetcher."""

from __future__ import annotations

import math
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.equities.data.finnhub_earnings_calendar_fetcher import (
    FinnhubEarningsCalendarFetcher,
)


def _resp(json_data, status: int = 200):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = json_data
    r.raise_for_status = MagicMock()
    return r


@pytest.fixture
def fetcher():
    f = FinnhubEarningsCalendarFetcher(api_key="testkey")
    f._client = AsyncMock()
    return f


@pytest.mark.anyio
async def test_no_api_key_returns_empty(monkeypatch):
    monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
    f = FinnhubEarningsCalendarFetcher(api_key="")
    f._client = AsyncMock()
    rows = await f.fetch_calendar(days_ahead=14)
    assert rows == []
    f._client.get.assert_not_called()


@pytest.mark.anyio
async def test_fetch_calendar_parses(fetcher):
    fetcher._client.get = AsyncMock(
        return_value=_resp(
            {
                "earningsCalendar": [
                    {
                        "symbol": "AAPL",
                        "date": "2026-05-15",
                        "hour": "amc",
                        "epsEstimate": 1.45,
                        "epsActual": None,
                        "revenueEstimate": 95000000000,
                        "revenueActual": None,
                        "year": 2026,
                        "quarter": 2,
                    },
                    {
                        "symbol": "MSFT",
                        "date": "2026-05-20",
                        "hour": "BMO",
                        "epsEstimate": 3.10,
                        "revenueEstimate": 65000000000,
                        "year": 2026,
                        "quarter": 2,
                    },
                ]
            }
        )
    )
    rows = await fetcher.fetch_calendar(days_ahead=14)
    assert len(rows) == 2
    assert rows[0]["symbol"] == "AAPL"
    assert rows[0]["hour"] == "amc"
    assert rows[1]["hour"] == "bmo"  # lowercased


@pytest.mark.anyio
async def test_403_locks_endpoint(fetcher):
    fetcher._client.get = AsyncMock(return_value=_resp({}, status=403))
    rows1 = await fetcher.fetch_calendar(days_ahead=14)
    assert rows1 == []
    assert fetcher._tier_locked is True

    fetcher._client.get.reset_mock()
    rows2 = await fetcher.fetch_calendar(days_ahead=14)
    assert rows2 == []
    fetcher._client.get.assert_not_called()


@pytest.mark.anyio
async def test_malformed_response_returns_empty(fetcher):
    fetcher._client.get = AsyncMock(return_value=_resp({"unexpected": []}))
    rows = await fetcher.fetch_calendar(days_ahead=14)
    assert rows == []


def test_index_by_ticker():
    rows = [
        {"symbol": "AAPL", "date": "2026-05-15"},
        {"symbol": "MSFT", "date": "2026-05-20"},
        {"symbol": "AAPL", "date": "2026-08-15"},
    ]
    idx = FinnhubEarningsCalendarFetcher.index_by_ticker(rows)
    assert len(idx["AAPL"]) == 2
    assert len(idx["MSFT"]) == 1


# ---- compute_signals --------------------------------------------------


def test_compute_signals_empty():
    out = FinnhubEarningsCalendarFetcher.compute_signals([])
    assert math.isnan(out["finnhub_earn_days_until_next"])


def test_compute_signals_picks_imminent_print():
    today = date(2026, 5, 9)
    rows = [
        {
            "symbol": "AAPL",
            "date": "2026-05-15",
            "hour": "amc",
            "eps_estimate": 1.45,
            "revenue_estimate": 9.5e10,
        },
        {
            "symbol": "AAPL",
            "date": "2026-08-12",
            "hour": "bmo",
            "eps_estimate": 1.55,
            "revenue_estimate": 1.0e11,
        },
    ]
    out = FinnhubEarningsCalendarFetcher.compute_signals(rows, as_of=today)
    assert out["finnhub_earn_days_until_next"] == 6.0
    assert out["finnhub_earn_eps_estimate"] == 1.45
    assert out["finnhub_earn_revenue_estimate"] == 9.5e10
    assert out["finnhub_earn_is_bmo"] == 0.0  # AMC
    assert out["finnhub_earn_in_window_count"] == 2.0


def test_compute_signals_bmo_classification():
    today = date(2026, 5, 9)
    rows = [
        {
            "symbol": "MSFT",
            "date": "2026-05-15",
            "hour": "bmo",
            "eps_estimate": 3.0,
            "revenue_estimate": 6.5e10,
        }
    ]
    out = FinnhubEarningsCalendarFetcher.compute_signals(rows, as_of=today)
    assert out["finnhub_earn_is_bmo"] == 1.0


def test_compute_signals_unknown_hour_is_half():
    today = date(2026, 5, 9)
    rows = [
        {
            "symbol": "X",
            "date": "2026-05-15",
            "hour": "",
            "eps_estimate": 1.0,
            "revenue_estimate": 1e9,
        }
    ]
    out = FinnhubEarningsCalendarFetcher.compute_signals(rows, as_of=today)
    assert out["finnhub_earn_is_bmo"] == 0.5


def test_compute_signals_all_past_no_upcoming():
    today = date(2026, 5, 9)
    rows = [
        {
            "symbol": "X",
            "date": "2026-04-15",
            "hour": "amc",
            "eps_estimate": 1.0,
            "revenue_estimate": 1e9,
        }
    ]
    out = FinnhubEarningsCalendarFetcher.compute_signals(rows, as_of=today)
    assert out["finnhub_earn_in_window_count"] == 0.0
    assert math.isnan(out["finnhub_earn_days_until_next"])
