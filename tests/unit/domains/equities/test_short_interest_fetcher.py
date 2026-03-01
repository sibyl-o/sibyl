"""Tests for ShortInterestFetcher."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.equities.data.short_interest_fetcher import ShortInterestFetcher


@pytest.fixture
def fetcher():
    return ShortInterestFetcher(api_key="test-key")


# ------------------------------------------------------------------ #
#  Fetch                                                               #
# ------------------------------------------------------------------ #


class TestFetchShortInterest:
    @pytest.mark.asyncio
    async def test_fetch_computes_derived_fields(self, fetcher):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = lambda: None
        mock_resp.json.return_value = [
            {
                "date": "2026-02-15",
                "shortInterest": 10_000_000,
                "floatShares": 100_000_000,
                "averageDailyVolume": 5_000_000,
            },
            {
                "date": "2026-01-31",
                "shortInterest": 8_000_000,
                "floatShares": 100_000_000,
                "averageDailyVolume": 5_000_000,
            },
        ]
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        history = await fetcher.fetch_short_interest("AAPL", limit=2)
        assert len(history) == 2
        assert history[0]["short_pct_float"] == 10.0  # 10M / 100M * 100
        assert history[0]["days_to_cover"] == 2.0  # 10M / 5M
        assert history[0]["short_change_pct"] == 25.0  # (10M - 8M) / 8M * 100

    @pytest.mark.asyncio
    async def test_fetch_empty(self, fetcher):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = lambda: None
        mock_resp.json.return_value = []
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        history = await fetcher.fetch_short_interest("AAPL")
        assert history == []

    @pytest.mark.asyncio
    async def test_fetch_handles_error(self, fetcher):
        import httpx
        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("timeout"),
        )
        history = await fetcher.fetch_short_interest("AAPL")
        assert history == []

    @pytest.mark.asyncio
    async def test_zero_float_shares(self, fetcher):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = lambda: None
        mock_resp.json.return_value = [
            {
                "date": "2026-02-15",
                "shortInterest": 1000,
                "floatShares": 0,
                "averageDailyVolume": 0,
            },
        ]
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        history = await fetcher.fetch_short_interest("AAPL", limit=1)
        assert history[0]["short_pct_float"] == 0.0
        assert history[0]["days_to_cover"] == 0.0


# ------------------------------------------------------------------ #
#  Signal computation                                                  #
# ------------------------------------------------------------------ #


class TestComputeShortSignals:
    def test_empty_history(self):
        signals = ShortInterestFetcher.compute_short_signals([])
        assert signals["short_pct_float"] == 0.0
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
