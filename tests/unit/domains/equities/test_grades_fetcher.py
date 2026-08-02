"""Tests for GradesFetcher (FMP Premium)."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from sibyl.domains.equities.data.grades_fetcher import GradesFetcher


@pytest.fixture
def fetcher():
    return GradesFetcher(api_key="test-key")


class TestFetchGrades:
    @pytest.mark.asyncio
    async def test_fetch_returns_parsed_data(self, fetcher):
        mock_data = [
            {
                "date": "2026-02-15",
                "symbol": "AAPL",
                "gradingCompany": "Morgan Stanley",
                "previousGrade": "Hold",
                "newGrade": "Buy",
            },
            {
                "date": "2026-01-20",
                "symbol": "AAPL",
                "gradingCompany": "Goldman Sachs",
                "previousGrade": "Neutral",
                "newGrade": "Buy",
            },
        ]
        mock_resp = MagicMock()
        mock_resp.json.return_value = mock_data
        mock_resp.raise_for_status.return_value = None
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_grades("AAPL")
        assert len(result) == 2
        assert result[0]["grading_company"] == "Morgan Stanley"
        assert result[0]["new_grade"] == "Buy"

    @pytest.mark.asyncio
    async def test_fetch_empty_response(self, fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = []
        mock_resp.raise_for_status = lambda: None
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_grades("XYZ")
        assert result == []

    @pytest.mark.asyncio
    async def test_fetch_handles_http_error(self, fetcher):
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(
            side_effect=httpx.TimeoutException("timeout"),
        )
        result = await fetcher.fetch_grades("AAPL")
        assert result == []

    @pytest.mark.asyncio
    async def test_requires_api_key(self):
        with patch.dict("os.environ", {}, clear=True):
            f = GradesFetcher(api_key="")
            with pytest.raises(ValueError, match="FMP_API_KEY"):
                await f.fetch_grades("AAPL")


class TestComputeGradesSignals:
    def test_empty_grades(self):
        signals = GradesFetcher.compute_grades_signals([])
        assert signals["consensus_rating"] == 3.0
        assert signals["rating_change_30d"] == 0
        assert signals["upgrade_pct"] == 0.0

    def test_recent_upgrades(self):
        today = date.today()
        grades = [
            {
                "date": (today - timedelta(days=5)).isoformat(),
                "previous_grade": "Hold",
                "new_grade": "Buy",
            },
            {
                "date": (today - timedelta(days=10)).isoformat(),
                "previous_grade": "Hold",
                "new_grade": "Strong Buy",
            },
            {
                "date": (today - timedelta(days=15)).isoformat(),
                "previous_grade": "Buy",
                "new_grade": "Hold",
            },
        ]
        signals = GradesFetcher.compute_grades_signals(grades)
        # 2 upgrades, 1 downgrade → upgrade_pct = 2/3
        assert abs(signals["upgrade_pct"] - 0.6667) < 0.01
        # Net 30d: +2 upgrades - 1 downgrade = +1
        assert signals["rating_change_30d"] == 1
        # Average of Buy(4), Strong Buy(5), Hold(3) = 4.0
        assert abs(signals["consensus_rating"] - 4.0) < 0.01

    def test_old_grades_excluded(self):
        today = date.today()
        grades = [
            {
                "date": (today - timedelta(days=180)).isoformat(),
                "previous_grade": "Hold",
                "new_grade": "Strong Buy",
            },
        ]
        # Default window is 90 days, so this grade is excluded
        signals = GradesFetcher.compute_grades_signals(grades)
        assert signals["consensus_rating"] == 3.0  # default

    def test_all_downgrades(self):
        today = date.today()
        grades = [
            {
                "date": (today - timedelta(days=5)).isoformat(),
                "previous_grade": "Buy",
                "new_grade": "Hold",
            },
            {
                "date": (today - timedelta(days=10)).isoformat(),
                "previous_grade": "Strong Buy",
                "new_grade": "Sell",
            },
        ]
        signals = GradesFetcher.compute_grades_signals(grades)
        assert signals["upgrade_pct"] == 0.0
        assert signals["rating_change_30d"] == -2


class TestEndpointPathIsCorrect:
    """Lock the request shape: the legacy path 404s and the 404 is swallowed.

    `fetch_grades` catches HTTPStatusError and returns `[]`, so a wrong path is
    indistinguishable from "this ticker has no analyst actions" — the failure is
    silent and permanent. A live probe on 2026-08-01 confirmed
    `/stable/grade/AAPL` -> 404 while `/stable/grades?symbol=AAPL` -> 1,784 rows.
    `grades_signals` is a live context key, so the 404 left a real feature block
    NaN while spending ~440 requests/day.
    """

    @pytest.mark.asyncio
    async def test_requests_grades_with_symbol_as_a_query_param(self, fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = []
        mock_resp.raise_for_status.return_value = None
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        await fetcher.fetch_grades("AAPL")

        path = fetcher._client.get.await_args.args[0]
        params = fetcher._client.get.await_args.kwargs["params"]
        assert path == "/grades", "legacy /grade/{ticker} 404s on the /stable base"
        assert "AAPL" not in path, "the symbol belongs in params, not the path"
        assert params["symbol"] == "AAPL"

    @pytest.mark.asyncio
    async def test_a_404_still_yields_no_fabricated_grades(self, fetcher):
        """The swallow is why this bug was invisible; absence must stay absent."""
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(
            side_effect=httpx.HTTPStatusError(
                "404", request=MagicMock(), response=MagicMock(status_code=404)
            )
        )
        assert await fetcher.fetch_grades("AAPL") == []
