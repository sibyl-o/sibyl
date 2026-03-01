"""Fetch equity news and sentiment from Polygon.io REST API.

Requires ``POLYGON_API_KEY`` env var (free tier: 5 calls/min).

Usage:
    fetcher = EquityNewsFetcher()
    articles = await fetcher.fetch_news("AAPL", limit=50, days_back=90)
    signals = EquityNewsFetcher.compute_news_signals(articles)
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta

import httpx

logger = logging.getLogger(__name__)

POLYGON_BASE = "https://api.polygon.io"


class EquityNewsFetcher:
    """Fetch news headlines and sentiment from Polygon.io."""

    def __init__(
        self,
        api_key: str = "",
        base_url: str = POLYGON_BASE,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("POLYGON_API_KEY", "")
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout)

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    def _require_key(self) -> str:
        if not self._api_key:
            raise ValueError(
                "POLYGON_API_KEY is required. "
                "Get a free key at https://polygon.io"
            )
        return self._api_key

    async def fetch_news(
        self,
        ticker: str,
        limit: int = 50,
        days_back: int = 90,
    ) -> list[dict]:
        """Fetch news articles for a ticker.

        Args:
            ticker: Stock ticker symbol (e.g. "AAPL").
            limit: Max number of articles to return.
            days_back: How many days back to search.

        Returns:
            List of dicts with keys: date, title, source, description,
            sentiment, keywords.
        """
        key = self._require_key()
        ticker = ticker.upper()
        cutoff = (datetime.now(UTC) - timedelta(days=days_back)).strftime(
            "%Y-%m-%d"
        )

        try:
            resp = await self._client.get(
                "/v2/reference/news",
                params={
                    "ticker": ticker,
                    "published_utc.gte": cutoff,
                    "limit": str(limit),
                    "order": "desc",
                    "apiKey": key,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Polygon news fetch failed for %s: %s", ticker, exc)
            return []

        results_raw = data.get("results", [])
        articles = []
        for article in results_raw:
            # Polygon includes per-ticker sentiment in insights array.
            sentiment = 0.0
            insights = article.get("insights", [])
            for insight in insights:
                if insight.get("ticker", "").upper() == ticker:
                    sent = insight.get("sentiment", "neutral")
                    if sent == "positive":
                        sentiment = 1.0
                    elif sent == "negative":
                        sentiment = -1.0
                    elif sent == "neutral":
                        sentiment = 0.0
                    break

            pub = article.get("published_utc", "")
            if pub:
                # Normalize to date string.
                try:
                    pub = datetime.fromisoformat(pub.replace("Z", "+00:00")).strftime(
                        "%Y-%m-%d"
                    )
                except (ValueError, AttributeError):
                    pass

            articles.append({
                "date": pub,
                "title": article.get("title", ""),
                "source": article.get("publisher", {}).get("name", ""),
                "description": (article.get("description", "") or "")[:500],
                "sentiment": sentiment,
                "keywords": ",".join(article.get("keywords", []) or []),
            })

        logger.info("Fetched %d news articles for %s", len(articles), ticker)
        return articles

    @staticmethod
    def compute_news_signals(articles: list[dict], days_short: int = 7) -> dict:
        """Compute aggregate news signals from article list.

        Args:
            articles: List of article dicts from fetch_news().
            days_short: Short window for momentum calculation.

        Returns:
            Dict with keys:
                news_sentiment_avg_30d: Average sentiment over 30 days.
                news_volume_zscore_30d: Z-score of recent article count.
                news_sentiment_momentum: Short-term minus long-term sentiment.
        """
        if not articles:
            return {
                "news_sentiment_avg_30d": 0.0,
                "news_volume_zscore_30d": 0.0,
                "news_sentiment_momentum": 0.0,
            }

        now = datetime.now(UTC)

        def _parse_date(d: str) -> datetime | None:
            try:
                dt = datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=UTC)
                return dt
            except (ValueError, TypeError):
                return None

        # Split into 30-day and 7-day windows.
        cutoff_30 = now - timedelta(days=30)
        cutoff_short = now - timedelta(days=days_short)
        cutoff_90 = now - timedelta(days=90)

        sent_30 = []
        sent_short = []
        count_30 = 0
        count_90 = 0

        for a in articles:
            dt = _parse_date(a.get("date", ""))
            if dt is None:
                continue
            sent = a.get("sentiment", 0.0)
            if dt >= cutoff_90:
                count_90 += 1
            if dt >= cutoff_30:
                count_30 += 1
                sent_30.append(sent)
            if dt >= cutoff_short:
                sent_short.append(sent)

        avg_30 = sum(sent_30) / len(sent_30) if sent_30 else 0.0
        avg_short = sum(sent_short) / len(sent_short) if sent_short else 0.0

        # Z-score: recent 30-day count vs 90-day average (monthly rate).
        avg_monthly = count_90 / 3.0 if count_90 > 0 else 1.0
        # Use simple relative deviation (no std available from single observation).
        zscore = (count_30 - avg_monthly) / max(avg_monthly, 1.0)

        return {
            "news_sentiment_avg_30d": avg_30,
            "news_volume_zscore_30d": zscore,
            "news_sentiment_momentum": avg_short - avg_30,
        }
