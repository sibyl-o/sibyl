"""Tests for SECEventsFetcher (8-K + Schedule 13D)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.equities.data.sec_events_fetcher import (
    SECEventsFetcher,
    _parse_items,
)


def _resp(json_data, status: int = 200):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = json_data
    r.raise_for_status = MagicMock()
    return r


@pytest.fixture
def mock_filing_fetcher():
    f = MagicMock()
    f.get_cik = AsyncMock(return_value="0000320193")
    f._client = AsyncMock()
    f.close = AsyncMock()
    return f


@pytest.fixture
def fetcher(mock_filing_fetcher):
    return SECEventsFetcher(fetcher=mock_filing_fetcher)


# --- _parse_items helper -----------------------------------------------


def test_parse_items_comma_string():
    assert _parse_items("5.02,8.01") == ["5.02", "8.01"]


def test_parse_items_dedupes_and_sorts():
    assert _parse_items("8.01,5.02,8.01") == ["5.02", "8.01"]


def test_parse_items_empty():
    assert _parse_items("") == []
    assert _parse_items(None) == []


def test_parse_items_list():
    assert _parse_items(["5.02", "8.01"]) == ["5.02", "8.01"]


# --- 8-K fetch ---------------------------------------------------------


@pytest.mark.anyio
async def test_fetch_8k_no_cik_returns_empty(fetcher, mock_filing_fetcher):
    mock_filing_fetcher.get_cik = AsyncMock(return_value="")
    rows = await fetcher.fetch_8k_events("FAKE")
    assert rows == []


@pytest.mark.anyio
async def test_fetch_8k_classifies_high_impact(fetcher, mock_filing_fetcher):
    mock_filing_fetcher._client.get = AsyncMock(
        return_value=_resp(
            {
                "filings": {
                    "recent": {
                        "form": ["8-K", "10-K", "8-K"],
                        "filingDate": ["2026-04-15", "2026-03-30", "2026-04-01"],
                        "accessionNumber": ["a1", "a2", "a3"],
                        "items": ["2.02,9.01", "", "5.02"],
                    }
                }
            }
        )
    )
    rows = await fetcher.fetch_8k_events("AAPL")
    assert len(rows) == 2
    # Earnings release
    assert "earnings_release" in rows[0]["categories"]
    assert rows[0]["is_high_impact"]
    # Officer departure
    assert "officer_departure" in rows[1]["categories"]


@pytest.mark.anyio
async def test_fetch_8k_low_impact_filing(fetcher, mock_filing_fetcher):
    """An 8-K with only non-tracked items should not be flagged high-impact."""
    mock_filing_fetcher._client.get = AsyncMock(
        return_value=_resp(
            {
                "filings": {
                    "recent": {
                        "form": ["8-K"],
                        "filingDate": ["2026-04-15"],
                        "accessionNumber": ["a1"],
                        "items": ["9.01"],  # exhibits only — not in our high-impact set
                    }
                }
            }
        )
    )
    rows = await fetcher.fetch_8k_events("AAPL")
    assert len(rows) == 1
    assert rows[0]["is_high_impact"] is False
    assert rows[0]["categories"] == []


# --- 13D fetch ---------------------------------------------------------


@pytest.mark.anyio
async def test_fetch_13d_includes_amendments_only_excludes_13g(
    fetcher, mock_filing_fetcher
):
    mock_filing_fetcher._client.get = AsyncMock(
        return_value=_resp(
            {
                "filings": {
                    "recent": {
                        "form": ["SC 13D", "SC 13D/A", "SC 13G", "10-K"],
                        "filingDate": [
                            "2026-04-15",
                            "2026-04-20",
                            "2026-04-22",
                            "2026-03-30",
                        ],
                        "accessionNumber": ["a1", "a2", "a3", "a4"],
                    }
                }
            }
        )
    )
    rows = await fetcher.fetch_13d_filings("AAPL")
    forms = [r["form_type"] for r in rows]
    assert "SC 13D" in forms
    assert "SC 13D/A" in forms
    assert "SC 13G" not in forms
    assert any(r["is_amendment"] for r in rows)


# --- 8-K signals -------------------------------------------------------


def test_8k_signals_empty():
    out = SECEventsFetcher.compute_8k_signals([])
    assert math.isnan(out["sec_8k_count_90d"])


def test_8k_signals_basic():
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    events = [
        {
            "filing_date": today,
            "item_codes": ["2.02", "9.01"],
            "categories": ["earnings_release"],
            "is_high_impact": True,
        },
        {
            "filing_date": today,
            "item_codes": ["5.02"],
            "categories": ["officer_departure"],
            "is_high_impact": True,
        },
        {
            "filing_date": today,
            "item_codes": ["4.02"],
            "categories": ["restatement"],
            "is_high_impact": True,
        },
    ]
    out = SECEventsFetcher.compute_8k_signals(events)
    assert out["sec_8k_count_90d"] == 3.0
    assert out["sec_8k_high_impact_count"] == 3.0
    assert out["sec_8k_earnings_releases"] == 1.0
    assert out["sec_8k_officer_departures"] == 1.0
    assert out["sec_8k_restatement_flag"] == 1.0
    assert math.isclose(out["sec_8k_avg_items_per_filing"], 4 / 3)


def test_8k_signals_lookback_filters_old():
    old = (datetime.now(UTC) - timedelta(days=200)).strftime("%Y-%m-%d")
    events = [
        {
            "filing_date": old,
            "item_codes": ["2.02"],
            "categories": ["earnings_release"],
            "is_high_impact": True,
        }
    ]
    out = SECEventsFetcher.compute_8k_signals(events, lookback_days=90)
    assert out["sec_8k_count_90d"] == 0.0


# --- 13D signals -------------------------------------------------------


def test_13d_signals_empty():
    out = SECEventsFetcher.compute_13d_signals([])
    assert math.isnan(out["sec_13d_active_filers"])


def test_13d_signals_recent_arrival():
    recent = (datetime.now(UTC) - timedelta(days=10)).strftime("%Y-%m-%d")
    older = (datetime.now(UTC) - timedelta(days=100)).strftime("%Y-%m-%d")
    filings = [
        {"filing_date": recent, "form_type": "SC 13D", "is_amendment": False},
        {"filing_date": older, "form_type": "SC 13D/A", "is_amendment": True},
    ]
    out = SECEventsFetcher.compute_13d_signals(filings)
    assert out["sec_13d_active_filers"] == 2.0
    assert out["sec_13d_recent_amendment_count"] == 1.0
    assert out["sec_13d_recent_arrival_flag"] == 1.0
    assert out["sec_13d_days_since_last"] == 10.0


def test_13d_signals_no_recent_arrival():
    older = (datetime.now(UTC) - timedelta(days=60)).strftime("%Y-%m-%d")
    filings = [
        {"filing_date": older, "form_type": "SC 13D", "is_amendment": False},
    ]
    out = SECEventsFetcher.compute_13d_signals(filings)
    assert out["sec_13d_recent_arrival_flag"] == 0.0
    assert out["sec_13d_days_since_last"] == 60.0
