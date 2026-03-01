"""Tests for InstitutionalFetcher."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.equities.data.institutional_fetcher import InstitutionalFetcher


@pytest.fixture
def fetcher():
    return InstitutionalFetcher(api_key="test-key")


# ------------------------------------------------------------------ #
#  Fetch                                                               #
# ------------------------------------------------------------------ #


class TestFetchInstitutional:
    @pytest.mark.asyncio
    async def test_fetch_aggregates_by_date(self, fetcher):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = lambda: None
        mock_resp.json.return_value = [
            {"dateReported": "2025-12-31", "shares": 1_000_000, "change": 50_000},
            {"dateReported": "2025-12-31", "shares": 500_000, "change": -10_000},
            {"dateReported": "2025-09-30", "shares": 800_000, "change": 20_000},
        ]
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        holdings = await fetcher.fetch_institutional_holdings("AAPL", limit=2)
        assert len(holdings) == 2
        # Most recent first
        assert holdings[0]["date"] == "2025-12-31"
        assert holdings[0]["institution_count"] == 2
        assert holdings[0]["shares_held_total"] == 1_500_000

    @pytest.mark.asyncio
    async def test_fetch_empty(self, fetcher):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = lambda: None
        mock_resp.json.return_value = []
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        holdings = await fetcher.fetch_institutional_holdings("AAPL")
        assert holdings == []

    @pytest.mark.asyncio
    async def test_fetch_handles_error(self, fetcher):
        import httpx
        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("timeout"),
        )
        holdings = await fetcher.fetch_institutional_holdings("AAPL")
        assert holdings == []

    @pytest.mark.asyncio
    async def test_concentration_calculation(self, fetcher):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = lambda: None
        # All holders on same date, varied sizes
        mock_resp.json.return_value = [
            {"dateReported": "2025-12-31", "shares": 1000, "change": 0},
            {"dateReported": "2025-12-31", "shares": 500, "change": 0},
        ]
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        holdings = await fetcher.fetch_institutional_holdings("AAPL", limit=1)
        assert len(holdings) == 1
        # Both are in top 10, so concentration = 1500/1500 = 1.0
        assert holdings[0]["top10_concentration"] == 1.0


# ------------------------------------------------------------------ #
#  Signal computation                                                  #
# ------------------------------------------------------------------ #


class TestComputeInstitutionalSignals:
    def test_empty_holdings(self):
        signals = InstitutionalFetcher.compute_institutional_signals([])
        assert signals["institutional_ownership_pct"] == 0.0
        assert signals["institutional_holders_change"] == 0

    def test_with_two_periods(self):
        holdings = [
            {"institution_count": 120, "shares_change_pct": 5.0, "top10_concentration": 0.45},
            {"institution_count": 115, "shares_change_pct": 2.0, "top10_concentration": 0.42},
        ]
        signals = InstitutionalFetcher.compute_institutional_signals(holdings)
        assert signals["institutional_holders_change"] == 5
        assert signals["institutional_shares_change"] == 5.0
        assert signals["institutional_concentration"] == 0.45

    def test_single_period(self):
        holdings = [
            {"institution_count": 100, "shares_change_pct": 0.0, "top10_concentration": 0.5},
        ]
        signals = InstitutionalFetcher.compute_institutional_signals(holdings)
        assert signals["institutional_holders_change"] == 0
