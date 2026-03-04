"""Tests for ShortInterestFetcher (FMP Premium)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from sibyl.domains.equities.data.short_interest_fetcher import ShortInterestFetcher


@pytest.fixture
def fetcher():
    return ShortInterestFetcher(api_key="test-key")


# ------------------------------------------------------------------ #
#  Fetch tests with mocked HTTP                                       #
# ------------------------------------------------------------------ #


class TestFetchShortInterest:
    @pytest.mark.asyncio
    async def test_fetch_returns_parsed_data(self, fetcher):
        """Parses FMP shares-float response into normalized dict."""
        mock_data = [
            {
                "date": "2026-02-28",
                "floatShares": 14_000_000_000,
                "outstandingShares": 15_000_000_000,
                "shortPercentFloat": 1.25,
                "shortInterest": 175_000_000,
                "daysToCover": 1.8,
            },
        ]
        mock_resp = MagicMock()
        mock_resp.json.return_value = mock_data
        mock_resp.raise_for_status.return_value = None
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_short_interest("AAPL")
        assert len(result) == 1
        r = result[0]
        assert r["date"] == "2026-02-28"
        assert r["short_interest"] == 175_000_000
        assert r["short_pct_float"] == 1.25
        assert r["days_to_cover"] == 1.8
        assert r["float_shares"] == 14_000_000_000
        assert r["outstanding_shares"] == 15_000_000_000

    @pytest.mark.asyncio
    async def test_fetch_computes_short_pct_from_interest(self, fetcher):
        """When shortPercentFloat is missing, compute from shortInterest/floatShares."""
        mock_data = [
            {
                "date": "2026-02-28",
                "floatShares": 10_000_000,
                "outstandingShares": 12_000_000,
                "shortInterest": 500_000,
                "daysToCover": 2.0,
            },
        ]
        mock_resp = MagicMock()
        mock_resp.json.return_value = mock_data
        mock_resp.raise_for_status.return_value = None
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_short_interest("TEST")
        assert len(result) == 1
        # 500k / 10M * 100 = 5.0%
        assert result[0]["short_pct_float"] == 5.0

    @pytest.mark.asyncio
    async def test_fetch_empty_response(self, fetcher):
        """Empty API response returns []."""
        mock_resp = AsyncMock()
        mock_resp.json.return_value = []
        mock_resp.raise_for_status = lambda: None
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_short_interest("XYZ")
        assert result == []

    @pytest.mark.asyncio
    async def test_fetch_handles_http_error(self, fetcher):
        """HTTP errors return [] gracefully."""
        fetcher._client = AsyncMock()
        fetcher._client.get = AsyncMock(
            side_effect=httpx.TimeoutException("timeout"),
        )

        result = await fetcher.fetch_short_interest("AAPL")
        assert result == []

    @pytest.mark.asyncio
    async def test_requires_api_key(self):
        """Raises ValueError when no API key is set."""
        with patch.dict("os.environ", {}, clear=True):
            f = ShortInterestFetcher(api_key="")
            with pytest.raises(ValueError, match="FMP_API_KEY"):
                await f.fetch_short_interest("AAPL")

    @pytest.mark.asyncio
    async def test_close(self, fetcher):
        fetcher._client = AsyncMock()
        await fetcher.close()
        fetcher._client.aclose.assert_called_once()


# ------------------------------------------------------------------ #
#  Signal computation                                                  #
# ------------------------------------------------------------------ #


class TestComputeShortSignals:
    def test_empty_history(self):
        signals = ShortInterestFetcher.compute_short_signals([])
        assert signals["short_pct_float"] == 0.0
        assert signals["short_change_30d"] == 0.0
        assert signals["days_to_cover"] == 0.0

    def test_with_data(self):
        history = [
            {"short_interest": 10_000_000, "short_pct_float": 10.0, "days_to_cover": 2.0},
            {"short_interest": 8_000_000, "short_pct_float": 8.0, "days_to_cover": 1.6},
        ]
        signals = ShortInterestFetcher.compute_short_signals(history)
        assert signals["short_pct_float"] == 10.0
        assert signals["short_change_30d"] == 25.0
        assert signals["days_to_cover"] == 2.0

    def test_single_report(self):
        history = [
            {"short_interest": 5_000_000, "short_pct_float": 5.0, "days_to_cover": 1.0},
        ]
        signals = ShortInterestFetcher.compute_short_signals(history)
        assert signals["short_change_30d"] == 0.0
