"""Tests for EquityNewsFetcher."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.equities.data.news_fetcher import EquityNewsFetcher


@pytest.fixture
def fetcher():
    return EquityNewsFetcher(api_key="test-key")


# ------------------------------------------------------------------ #
#  Fetch                                                               #
# ------------------------------------------------------------------ #


class TestFetchNews:
    @pytest.mark.asyncio
    async def test_fetch_parses_articles(self, fetcher):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.raise_for_status = lambda: None
        mock_resp.json.return_value = {
            "results": [
                {
                    "published_utc": "2026-02-15T12:00:00Z",
                    "title": "AAPL beats earnings",
                    "publisher": {"name": "Reuters"},
                    "description": "Apple beat Q1 estimates",
                    "insights": [
                        {"ticker": "AAPL", "sentiment": "positive"},
                    ],
                    "keywords": ["earnings", "tech"],
                },
                {
                    "published_utc": "2026-02-14T12:00:00Z",
                    "title": "AAPL supply chain",
                    "publisher": {"name": "Bloomberg"},
                    "description": "Supply chain issues",
                    "insights": [
                        {"ticker": "AAPL", "sentiment": "negative"},
                    ],
                    "keywords": [],
                },
            ],
        }
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        articles = await fetcher.fetch_news("AAPL", limit=10)
        assert len(articles) == 2
        assert articles[0]["title"] == "AAPL beats earnings"
        assert articles[0]["sentiment"] == 1.0
        assert articles[1]["sentiment"] == -1.0
        assert articles[0]["source"] == "Reuters"

    @pytest.mark.asyncio
    async def test_fetch_empty_response(self, fetcher):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = lambda: None
        mock_resp.json.return_value = {"results": []}
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        articles = await fetcher.fetch_news("AAPL")
        assert articles == []

    @pytest.mark.asyncio
    async def test_fetch_handles_error(self, fetcher):
        import httpx

        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("timeout"),
        )
        articles = await fetcher.fetch_news("AAPL")
        assert articles == []

    @pytest.mark.asyncio
    async def test_requires_api_key(self, monkeypatch):
        monkeypatch.delenv("POLYGON_API_KEY", raising=False)
        f = EquityNewsFetcher(api_key="")
        with pytest.raises(ValueError, match="POLYGON_API_KEY"):
            await f.fetch_news("AAPL")


# ------------------------------------------------------------------ #
#  Signal computation                                                  #
# ------------------------------------------------------------------ #


class TestComputeNewsSignals:
    def test_empty_articles(self):
        signals = EquityNewsFetcher.compute_news_signals([])
        assert signals["news_sentiment_avg_30d"] == 0.0

    def test_positive_sentiment(self):
        now = datetime.now(UTC)
        articles = [
            {"date": (now - timedelta(days=i)).strftime("%Y-%m-%d"), "sentiment": 1.0}
            for i in range(10)
        ]
        signals = EquityNewsFetcher.compute_news_signals(articles)
        assert signals["news_sentiment_avg_30d"] == 1.0

    def test_momentum_positive(self):
        now = datetime.now(UTC)
        # Recent articles positive, older negative
        articles = [
            {"date": (now - timedelta(days=1)).strftime("%Y-%m-%d"), "sentiment": 1.0},
            {"date": (now - timedelta(days=2)).strftime("%Y-%m-%d"), "sentiment": 1.0},
            {"date": (now - timedelta(days=25)).strftime("%Y-%m-%d"), "sentiment": -1.0},
            {"date": (now - timedelta(days=26)).strftime("%Y-%m-%d"), "sentiment": -1.0},
        ]
        signals = EquityNewsFetcher.compute_news_signals(articles, days_short=7)
        # Short-term avg is 1.0, long-term includes negatives
        assert signals["news_sentiment_momentum"] > 0
