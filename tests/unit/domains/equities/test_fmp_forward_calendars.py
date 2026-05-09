"""Tests for FMPForwardCalendarsFetcher (dividends/splits/IPO)."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.equities.data.fmp_forward_calendars import (
    FMPForwardCalendarsFetcher,
)


def _resp(status: int, json_data):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = json_data
    r.raise_for_status = MagicMock()
    return r


@pytest.fixture
def fetcher():
    f = FMPForwardCalendarsFetcher(api_key="testkey")
    f._client = AsyncMock()
    return f


@pytest.mark.anyio
async def test_dividends_calendar_parses(fetcher):
    fetcher._client.get = AsyncMock(
        return_value=_resp(
            200,
            [
                {
                    "symbol": "aapl",
                    "date": "2026-05-15",
                    "dividend": "0.24",
                    "adjDividend": "0.24",
                    "recordDate": "2026-05-12",
                    "paymentDate": "2026-05-22",
                    "declarationDate": "2026-04-30",
                    "frequency": "Quarterly",
                    "yield": "0.0049",
                }
            ],
        )
    )
    rows = await fetcher.fetch_dividends_calendar(days_ahead=30)
    assert len(rows) == 1
    assert rows[0]["symbol"] == "AAPL"
    assert rows[0]["dividend"] == 0.24
    assert rows[0]["yield"] == 0.0049
    assert rows[0]["frequency"] == "Quarterly"


@pytest.mark.anyio
async def test_splits_calendar_computes_ratio(fetcher):
    fetcher._client.get = AsyncMock(
        return_value=_resp(
            200,
            [
                {"symbol": "NVDA", "date": "2026-06-01", "numerator": 10, "denominator": 1},
                {"symbol": "TSLA", "date": "2026-07-15", "numerator": 3, "denominator": 1},
            ],
        )
    )
    rows = await fetcher.fetch_splits_calendar(days_ahead=60)
    assert len(rows) == 2
    assert rows[0]["ratio"] == 10.0
    assert rows[1]["ratio"] == 3.0


@pytest.mark.anyio
async def test_ipo_calendar_parses(fetcher):
    fetcher._client.get = AsyncMock(
        return_value=_resp(
            200,
            [
                {
                    "symbol": "FOOBAR",
                    "date": "2026-05-20",
                    "company": "FooBar Inc",
                    "exchange": "NASDAQ",
                    "priceRange": "18-22",
                    "shares": 5000000,
                    "marketCap": 100000000,
                }
            ],
        )
    )
    rows = await fetcher.fetch_ipo_calendar(days_ahead=30)
    assert len(rows) == 1
    assert rows[0]["company"] == "FooBar Inc"
    assert rows[0]["exchange"] == "NASDAQ"
    assert rows[0]["shares"] == 5_000_000


@pytest.mark.anyio
async def test_402_locks_only_that_endpoint(fetcher, caplog):
    fetcher._client.get = AsyncMock(return_value=_resp(402, {}))
    rows = await fetcher.fetch_splits_calendar(days_ahead=30)
    assert rows == []
    assert fetcher._locked["splits"] is True
    assert fetcher._locked["dividends"] is False
    assert fetcher._locked["ipos"] is False

    # Second call short-circuits and never hits the network
    fetcher._client.get.reset_mock()
    rows2 = await fetcher.fetch_splits_calendar(days_ahead=30)
    assert rows2 == []
    fetcher._client.get.assert_not_called()


@pytest.mark.anyio
async def test_no_api_key_returns_empty(monkeypatch):
    # Constructor falls back to FMP_API_KEY env — null both sources.
    monkeypatch.delenv("FMP_API_KEY", raising=False)
    f = FMPForwardCalendarsFetcher(api_key="")
    f._client = AsyncMock()
    rows = await f.fetch_dividends_calendar(days_ahead=30)
    assert rows == []
    f._client.get.assert_not_called()


@pytest.mark.anyio
async def test_from_date_passed_to_request(fetcher):
    fetcher._client.get = AsyncMock(return_value=_resp(200, []))
    await fetcher.fetch_dividends_calendar(
        days_ahead=10, from_date=date(2026, 6, 1)
    )
    call = fetcher._client.get.call_args
    assert call.kwargs["params"]["from"] == "2026-06-01"
    assert call.kwargs["params"]["to"] == "2026-06-11"


@pytest.mark.anyio
async def test_malformed_response_returns_empty(fetcher):
    fetcher._client.get = AsyncMock(return_value=_resp(200, {"error": "bad"}))
    rows = await fetcher.fetch_dividends_calendar(days_ahead=30)
    assert rows == []
