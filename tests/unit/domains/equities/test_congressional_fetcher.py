"""Tests for CongressionalFetcher."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from sibyl.domains.equities.data.congressional_fetcher import CongressionalFetcher


@pytest.fixture
def fetcher():
    return CongressionalFetcher()


# ------------------------------------------------------------------ #
#  Fetch                                                               #
# ------------------------------------------------------------------ #


class TestFetchCongressional:
    @pytest.mark.asyncio
    async def test_fetch_filters_by_ticker(self, fetcher):
        now = datetime.now(UTC)
        recent = (now - timedelta(days=10)).strftime("%Y-%m-%d")

        fetcher._cache = [
            {
                "ticker": "AAPL",
                "transaction_date": recent,
                "representative": "Nancy Pelosi",
                "type": "purchase",
                "amount": "$1,000,001 - $5,000,000",
                "party": "Democrat",
            },
            {
                "ticker": "MSFT",
                "transaction_date": recent,
                "representative": "Other Person",
                "type": "purchase",
                "amount": "$1,001 - $15,000",
                "party": "Republican",
            },
        ]

        trades = await fetcher.fetch_congressional_trades("AAPL", days_back=30)
        assert len(trades) == 1
        assert trades[0]["representative"] == "Nancy Pelosi"

    @pytest.mark.asyncio
    async def test_fetch_respects_lookback(self, fetcher):
        now = datetime.now(UTC)
        recent = (now - timedelta(days=10)).strftime("%Y-%m-%d")
        old = (now - timedelta(days=200)).strftime("%Y-%m-%d")

        fetcher._cache = [
            {
                "ticker": "AAPL",
                "transaction_date": recent,
                "representative": "A",
                "type": "purchase",
                "amount": "",
                "party": "",
            },
            {
                "ticker": "AAPL",
                "transaction_date": old,
                "representative": "B",
                "type": "purchase",
                "amount": "",
                "party": "",
            },
        ]

        trades = await fetcher.fetch_congressional_trades("AAPL", days_back=30)
        assert len(trades) == 1

    @pytest.mark.asyncio
    async def test_ticker_normalization(self, fetcher):
        now = datetime.now(UTC)
        recent = (now - timedelta(days=5)).strftime("%Y-%m-%d")

        fetcher._cache = [
            {
                "ticker": "BRK-B",
                "transaction_date": recent,
                "representative": "Test",
                "type": "purchase",
                "amount": "",
                "party": "",
            },
        ]

        trades = await fetcher.fetch_congressional_trades("BRK.B", days_back=30)
        assert len(trades) == 1

    @pytest.mark.asyncio
    async def test_fetch_handles_api_error(self, fetcher):
        import httpx

        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("timeout"),
        )
        trades = await fetcher.fetch_congressional_trades("AAPL")
        assert trades == []


# ------------------------------------------------------------------ #
#  Signal computation                                                  #
# ------------------------------------------------------------------ #


class TestComputeCongressionalSignals:
    def test_empty_trades(self):
        signals = CongressionalFetcher.compute_congressional_signals([])
        assert signals["congress_net_buys_90d"] == 0
        assert signals["congress_buyer_count"] == 0
        assert signals["congress_bipartisan_flag"] == 0.0

    def test_bipartisan_buying(self):
        now = datetime.now(UTC)
        recent = (now - timedelta(days=5)).strftime("%Y-%m-%d")

        trades = [
            {
                "date": recent,
                "representative": "Person A",
                "transaction_type": "purchase",
                "party": "Democrat",
            },
            {
                "date": recent,
                "representative": "Person B",
                "transaction_type": "purchase",
                "party": "Republican",
            },
        ]
        signals = CongressionalFetcher.compute_congressional_signals(trades)
        assert signals["congress_net_buys_90d"] == 2
        assert signals["congress_buyer_count"] == 2
        assert signals["congress_bipartisan_flag"] == 1.0

    def test_net_buys_calculation(self):
        now = datetime.now(UTC)
        recent = (now - timedelta(days=5)).strftime("%Y-%m-%d")

        trades = [
            {"date": recent, "representative": "A", "transaction_type": "purchase", "party": "D"},
            {"date": recent, "representative": "B", "transaction_type": "sale_full", "party": "R"},
            {"date": recent, "representative": "C", "transaction_type": "purchase", "party": "D"},
        ]
        signals = CongressionalFetcher.compute_congressional_signals(trades)
        assert signals["congress_net_buys_90d"] == 1  # 2 buys - 1 sell
