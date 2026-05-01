"""Unit tests for USPTOPatentsFetcher (Pillar 4 Wedge 4C)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from sibyl.domains.equities.data.uspto_patents_fetcher import (
    DEFAULT_ASSIGNEES,
    PATENTSVIEW_BASE,
    USPTOPatentsFetcher,
    _aggregate_grants,
    _as_float,
    _extract_patents,
    _median,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestMedian:
    def test_empty_list(self) -> None:
        assert _median([]) == 0.0

    def test_odd_count(self) -> None:
        assert _median([1.0, 5.0, 3.0]) == 3.0

    def test_even_count(self) -> None:
        assert _median([1.0, 5.0, 3.0, 7.0]) == 4.0

    def test_single(self) -> None:
        assert _median([42.0]) == 42.0


class TestAsFloat:
    def test_none(self) -> None:
        assert _as_float(None) is None

    def test_int(self) -> None:
        assert _as_float(7) == 7.0

    def test_str(self) -> None:
        assert _as_float("3.14") == pytest.approx(3.14)

    def test_garbage(self) -> None:
        assert _as_float("xyz") is None


# ---------------------------------------------------------------------------
# Default catalog
# ---------------------------------------------------------------------------


class TestDefaultAssignees:
    def test_at_least_ten_tickers(self) -> None:
        assert len(DEFAULT_ASSIGNEES) >= 10

    def test_includes_apple_microsoft_nvidia(self) -> None:
        tickers = {t for t, _ in DEFAULT_ASSIGNEES}
        assert {"AAPL", "MSFT", "NVDA"} <= tickers

    def test_no_duplicate_tickers(self) -> None:
        tickers = [t for t, _ in DEFAULT_ASSIGNEES]
        assert len(tickers) == len(set(tickers))


# ---------------------------------------------------------------------------
# _extract_patents
# ---------------------------------------------------------------------------


class TestExtractPatents:
    def test_normal_payload(self) -> None:
        data = {
            "patents": [
                {"patent_id": "11000001", "patent_date": "2026-03-01"},
                {"patent_id": "11000002", "patent_date": "2026-03-15"},
            ],
            "count": 2,
        }
        out = _extract_patents(data)
        assert len(out) == 2

    def test_missing_patents_returns_empty(self) -> None:
        assert _extract_patents({"count": 0}) == []

    def test_non_list_returns_empty(self) -> None:
        assert _extract_patents({"patents": "garbage"}) == []
        assert _extract_patents({"patents": None}) == []


# ---------------------------------------------------------------------------
# _aggregate_grants
# ---------------------------------------------------------------------------


class TestAggregateGrants:
    def test_empty_returns_zeros(self) -> None:
        out = _aggregate_grants([])
        assert out == {
            "n_grants": 0.0,
            "mean_citations": 0.0,
            "median_grant_age_days": 0.0,
        }

    def test_aggregates_citations_and_ages(self) -> None:
        # Use ages relative to "now" so the test is deterministic.
        old = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%d")
        new = (datetime.now(UTC) - timedelta(days=10)).strftime("%Y-%m-%d")
        grants = [
            {"patent_id": "1", "patent_date": old, "cited_by_count": 5},
            {"patent_id": "2", "patent_date": new, "cited_by_count": 3},
            {"patent_id": "3", "patent_date": new, "cited_by_count": 1},
        ]
        out = _aggregate_grants(grants)
        assert out["n_grants"] == 3.0
        assert out["mean_citations"] == pytest.approx((5 + 3 + 1) / 3)
        # Ages: 30, 10, 10 → median 10
        assert out["median_grant_age_days"] == pytest.approx(10.0, abs=1.0)

    def test_handles_missing_citation_counts(self) -> None:
        grants = [
            {"patent_id": "1", "patent_date": "2026-04-01", "cited_by_count": None},
            {"patent_id": "2", "patent_date": "2026-04-10", "cited_by_count": 4},
        ]
        out = _aggregate_grants(grants)
        assert out["n_grants"] == 2.0
        # Only one valid citation count → mean is just that one value.
        assert out["mean_citations"] == 4.0

    def test_handles_malformed_dates(self) -> None:
        grants = [
            {"patent_id": "1", "patent_date": "not-a-date"},
            {"patent_id": "2", "patent_date": "2026-04-10", "cited_by_count": 2},
        ]
        out = _aggregate_grants(grants)
        # n_grants counts all rows; ages skip the malformed one.
        assert out["n_grants"] == 2.0


# ---------------------------------------------------------------------------
# fetch() — mocked HTTP
# ---------------------------------------------------------------------------


@pytest.fixture
def fetcher() -> USPTOPatentsFetcher:
    return USPTOPatentsFetcher(lookback_days=90)


def _ok_response(patents: list[dict[str, Any]]) -> httpx.Response:
    request = httpx.Request("POST", f"{PATENTSVIEW_BASE}/patent")
    return httpx.Response(200, request=request, json={"patents": patents, "count": len(patents)})


class TestFetchHappyPath:
    @pytest.mark.asyncio
    async def test_returns_per_ticker_aggregates(self, fetcher: USPTOPatentsFetcher) -> None:
        recent_date = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%d")

        async def _post(*args: Any, **kwargs: Any) -> httpx.Response:
            body = kwargs.get("json", {})
            q = body.get("q", {})
            assignee_clause = next(
                (
                    c.get("assignees.assignee_organization")
                    for c in q.get("_and", [])
                    if "assignees.assignee_organization" in c
                ),
                None,
            )
            # Apple gets 3 grants, Microsoft gets 1.
            if assignee_clause == "APPLE INC":
                return _ok_response(
                    [
                        {
                            "patent_id": "11000001",
                            "patent_date": recent_date,
                            "cited_by_count": 5,
                        },
                        {
                            "patent_id": "11000002",
                            "patent_date": recent_date,
                            "cited_by_count": 3,
                        },
                        {
                            "patent_id": "11000003",
                            "patent_date": recent_date,
                            "cited_by_count": 1,
                        },
                    ]
                )
            return _ok_response(
                [
                    {
                        "patent_id": "11000099",
                        "patent_date": recent_date,
                        "cited_by_count": 7,
                    }
                ]
            )

        with patch.object(fetcher._client, "post", side_effect=_post):
            df = await fetcher.fetch(
                assignees=(("AAPL", "APPLE INC"), ("MSFT", "MICROSOFT CORPORATION"))
            )

        assert len(df) == 2
        aapl = df[df["ticker"] == "AAPL"].iloc[0]
        msft = df[df["ticker"] == "MSFT"].iloc[0]
        assert aapl["n_grants"] == 3
        assert msft["n_grants"] == 1
        assert aapl["mean_citations"] == pytest.approx(3.0)


class TestFetchErrorPaths:
    @pytest.mark.asyncio
    async def test_5xx_returns_empty(self, fetcher: USPTOPatentsFetcher) -> None:
        async def _post(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("POST", f"{PATENTSVIEW_BASE}/patent")
            return httpx.Response(503, request=request, text="boom")

        with patch.object(fetcher._client, "post", side_effect=_post):
            df = await fetcher.fetch(assignees=(("AAPL", "APPLE INC"),))

        assert df.empty
        # Empty contract preserved
        assert "ticker" in df.columns

    @pytest.mark.asyncio
    async def test_network_error_returns_empty(self, fetcher: USPTOPatentsFetcher) -> None:
        async def _raise(*args: Any, **kwargs: Any) -> None:
            raise httpx.ConnectError("network down")

        with patch.object(fetcher._client, "post", side_effect=_raise):
            df = await fetcher.fetch(assignees=(("AAPL", "APPLE INC"),))

        assert df.empty

    @pytest.mark.asyncio
    async def test_non_json_returns_empty(self, fetcher: USPTOPatentsFetcher) -> None:
        async def _post(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("POST", f"{PATENTSVIEW_BASE}/patent")
            return httpx.Response(200, request=request, text="<html>")

        with patch.object(fetcher._client, "post", side_effect=_post):
            df = await fetcher.fetch(assignees=(("AAPL", "APPLE INC"),))

        assert df.empty
