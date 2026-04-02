"""Fetch equity news from Finnhub company-news API.

Requires ``FINNHUB_API_KEY`` env var (free tier: 60 calls/min).

Finnhub company-news does not include sentiment scores, so we compute
a simple keyword-based sentiment from headlines (same approach as the
FOMCRoBERTaAnalyzer keyword fallback).

Usage:
    fetcher = EquityFinnhubNewsFetcher()
    articles = await fetcher.fetch_news("AAPL", days_back=90)
    signals = EquityNewsFetcher.compute_news_signals(articles)  # same interface
"""

from __future__ import annotations

import logging
import os
import re
from datetime import UTC, datetime, timedelta

import httpx

logger = logging.getLogger(__name__)

FINNHUB_BASE = "https://finnhub.io/api/v1"

# Keyword lists for simple headline sentiment classification.
_POSITIVE = re.compile(
    r"\b(beat[s]?|surge[sd]?|soar[sed]?|upgrade[sd]?|outperform\w*|raise[sd]?"
    r"|record high|bullish|strong|positive|growth|rally|gain[sed]?"
    r"|exceed[sed]?|upbeat|optimis\w*|boom\w*|accelerat\w*)"
    r"\b",
    re.IGNORECASE,
)
_NEGATIVE = re.compile(
    r"\b(miss[sed]?|plunge[sd]?|crash[sed]?|downgrade[sd]?|underperform\w*"
    r"|cut[s]?|warn[sed]?|bearish|weak|negative|decline[sd]?|drop(?:s|ped)?"
    r"|disappoint\w*|fall[s]?|fell|loss|slump|slowdown|recession|lawsuit"
    r"|investig\w+|fraud|layoff[s]?|bankrupt\w*)"
    r"\b",
    re.IGNORECASE,
)


def _headline_sentiment(title: str) -> float:
    """Score headline sentiment from keywords. Returns -1.0, 0.0, or 1.0."""
    pos = len(_POSITIVE.findall(title))
    neg = len(_NEGATIVE.findall(title))
    if pos > neg:
        return 1.0
    if neg > pos:
        return -1.0
    return 0.0


class EquityFinnhubNewsFetcher:
    """Fetch company news from Finnhub with keyword-based sentiment."""

    def __init__(
        self,
        api_key: str = "",
        *,
        timeout: float = 30.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("FINNHUB_API_KEY", "")
        self._client = httpx.AsyncClient(timeout=timeout)

    async def close(self) -> None:
        await self._client.aclose()

    def _require_key(self) -> str:
        if not self._api_key:
            raise ValueError(
                "FINNHUB_API_KEY is required. Get a free key at https://finnhub.io"
            )
        return self._api_key

    async def fetch_news(
        self,
        ticker: str,
        limit: int = 50,
        days_back: int = 90,
    ) -> list[dict]:
        """Fetch news articles for a ticker from Finnhub.

        Args:
            ticker: Stock ticker symbol.
            limit: Max articles to return.
            days_back: How many days back to search.

        Returns:
            List of dicts matching the Polygon schema:
            date, title, source, description, sentiment, keywords.
        """
        key = self._require_key()
        ticker = ticker.upper()
        today = datetime.now(UTC).date()
        from_date = today - timedelta(days=days_back)

        try:
            resp = await self._client.get(
                f"{FINNHUB_BASE}/company-news",
                params={
                    "symbol": ticker,
                    "from": from_date.isoformat(),
                    "to": today.isoformat(),
                    "token": key,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Finnhub news fetch failed for %s: %s", ticker, exc)
            return []

        if not isinstance(data, list):
            return []

        articles = []
        for entry in data[:limit]:
            # Finnhub uses unix timestamps for datetime
            ts = entry.get("datetime", 0)
            try:
                dt_str = datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")
            except (ValueError, TypeError, OSError):
                dt_str = ""

            title = entry.get("headline", "")
            sentiment = _headline_sentiment(title)

            articles.append(
                {
                    "date": dt_str,
                    "title": title,
                    "source": entry.get("source", ""),
                    "description": (entry.get("summary", "") or "")[:500],
                    "sentiment": sentiment,
                    "keywords": entry.get("category", ""),
                }
            )

        logger.info("Fetched %d news articles for %s (finnhub)", len(articles), ticker)
        return articles
