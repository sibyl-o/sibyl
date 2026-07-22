"""News sentiment analyzer for crypto headlines.

Fetches news articles from CryptoCompare News API and scores headlines
for bullish/bearish sentiment using keyword matching.  The analyzer is
designed for graceful degradation: any fetch or parse failure returns a
default snapshot (all zeros) rather than raising.

Orthogonal to ``CryptoSentimentFetcher`` which targets social media volume.
This module targets news article headlines from the same API host but a
different endpoint.

Usage:
    analyzer = NewsSentimentAnalyzer(NewsSentimentConfig(api_key="..."))
    snapshot = analyzer.fetch("BTC")
    print(snapshot.news_sentiment_score, snapshot.news_sentiment_volume)
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import httpx

from sibyl.domains.crypto.data.rate_limiter import SyncRateLimiter
from sibyl.log_config import log_timing

logger = logging.getLogger(__name__)

CRYPTOCOMPARE_NEWS_URL = "https://min-api.cryptocompare.com/data/v2/news/"

# ── Keyword dictionaries ────────────────────────────────────────────

BULLISH_TERMS: list[str] = [
    "bullish",
    "rally",
    "surge",
    "breakout",
    "all-time high",
    "ath",
    "moon",
    "pump",
    "adoption",
    "institutional buying",
    "accumulation",
    "halving",
    "upgrade",
    "partnership",
    "etf approved",
]

BEARISH_TERMS: list[str] = [
    "bearish",
    "crash",
    "dump",
    "plunge",
    "sell-off",
    "selloff",
    "hack",
    "exploit",
    "regulation",
    "ban",
    "lawsuit",
    "ponzi",
    "rug pull",
    "liquidation",
    "bankruptcy",
]


@dataclass(frozen=True)
class NewsSentimentSnapshot:
    """Aggregated news sentiment metrics.

    All fields default to 0.0/0 so that a failed fetch returns a "neutral"
    snapshot rather than crashing downstream consumers.
    """

    news_sentiment_score: float = 0.0  # Mean headline score [-1, 1]
    news_sentiment_volume: float = 0.0  # Normalized article count [0, 1]
    article_count: int = 0

    @property
    def is_default(self) -> bool:
        """True if this snapshot contains only default/zero values."""
        return (
            self.news_sentiment_score == 0.0
            and self.news_sentiment_volume == 0.0
            and self.article_count == 0
        )


@dataclass
class NewsSentimentConfig:
    """Configuration for ``NewsSentimentAnalyzer``."""

    api_key: str = ""
    timeout: float = 10.0
    max_articles: int = 50
    lookback_hours: int = 24
    base_url: str = CRYPTOCOMPARE_NEWS_URL


class NewsSentimentAnalyzer:
    """Fetch and score crypto news headlines from CryptoCompare.

    Uses the free CryptoCompare News v2 endpoint.  An API key is optional
    but recommended for higher rate limits.

    The analyzer is designed for graceful degradation: if the API is
    unreachable, the response is malformed, or any other error occurs, it
    returns a default ``NewsSentimentSnapshot`` (all zeros) rather than
    raising.
    """

    def __init__(self, config: NewsSentimentConfig | None = None) -> None:
        self._config = config or NewsSentimentConfig()
        self._limiter = SyncRateLimiter(requests_per_second=10)

    # ── Public API ──────────────────────────────────────────────────

    def fetch(self, asset: str = "BTC") -> NewsSentimentSnapshot:
        """Fetch news articles and return an aggregated sentiment snapshot.

        Args:
            asset: Ticker symbol used as CryptoCompare category filter
                   (e.g. ``"BTC"``, ``"ETH"``).

        Returns:
            ``NewsSentimentSnapshot`` with defaults if fetch fails.
        """
        with log_timing(logger, "news_sentiment_fetch", asset=asset):
            try:
                params: dict[str, str] = {
                    "lang": "EN",
                    "categories": asset.upper(),
                }
                if self._config.api_key:
                    params["api_key"] = self._config.api_key

                with httpx.Client(timeout=self._config.timeout) as client:
                    self._limiter.acquire()
                    resp = client.get(self._config.base_url, params=params)
                    if self._limiter.handle_response(resp):
                        self._limiter.acquire()
                        resp = client.get(self._config.base_url, params=params)
                    resp.raise_for_status()
                    data = resp.json()

                return self._parse_response(data)
            except Exception:
                logger.warning(
                    "News sentiment fetch failed for %s",
                    asset,
                    exc_info=True,
                )
                return NewsSentimentSnapshot()

    def fetch_headlines(self, asset: str = "BTC", limit: int = 20) -> list[str]:
        """Fetch recent raw headline titles (lookback-filtered, capped).

        WS2-A: the LLM signal pipeline (``llm_signals/refresh.py``) needs the
        raw titles for :class:`ClaudeNewsAnalyzer` — ``fetch`` aggregates and
        discards them. Same endpoint, same fail-soft contract: any error →
        ``[]`` (the analyzer then returns its neutral default), never raises.
        """
        try:
            params: dict[str, str] = {"lang": "EN", "categories": asset.upper()}
            if self._config.api_key:
                params["api_key"] = self._config.api_key
            with httpx.Client(timeout=self._config.timeout) as client:
                self._limiter.acquire()
                resp = client.get(self._config.base_url, params=params)
                if self._limiter.handle_response(resp):
                    self._limiter.acquire()
                    resp = client.get(self._config.base_url, params=params)
                resp.raise_for_status()
                data = resp.json()
            articles = data.get("Data", [])
            if not isinstance(articles, list):
                return []
            cutoff = time.time() - self._config.lookback_hours * 3600
            titles: list[str] = []
            for a in articles:
                if not isinstance(a, dict) or a.get("published_on", 0) < cutoff:
                    continue
                title = a.get("title", "")
                if isinstance(title, str) and title:
                    titles.append(title)
                if len(titles) >= limit:
                    break
            return titles
        except Exception:
            logger.warning("News headline fetch failed for %s", asset, exc_info=True)
            return []

    # ── Scoring ─────────────────────────────────────────────────────

    @staticmethod
    def _score_headline(headline: str) -> float:
        """Score a single headline for bullish/bearish sentiment.

        Counts bullish and bearish keyword matches in the lowered headline
        and returns a score normalized to ``[-1, 1]``.  If no keywords
        match, the score is ``0.0`` (neutral).

        Args:
            headline: Article headline text.

        Returns:
            Sentiment score in ``[-1, 1]``.
        """
        lower = headline.lower()
        bullish = sum(1 for term in BULLISH_TERMS if term in lower)
        bearish = sum(1 for term in BEARISH_TERMS if term in lower)
        total = bullish + bearish
        if total == 0:
            return 0.0
        return (bullish - bearish) / total

    # ── Internals ───────────────────────────────────────────────────

    def _parse_response(self, data: dict) -> NewsSentimentSnapshot:
        """Parse CryptoCompare News v2 response into a snapshot.

        Applies a lookback filter based on ``published_on`` timestamps and
        caps the number of scored articles to ``max_articles``.
        """
        articles = data.get("Data", [])
        if not isinstance(articles, list):
            return NewsSentimentSnapshot()

        # Filter by lookback window
        cutoff = time.time() - self._config.lookback_hours * 3600
        recent = [a for a in articles if isinstance(a, dict) and a.get("published_on", 0) >= cutoff]

        # Cap to max_articles
        recent = recent[: self._config.max_articles]

        if not recent:
            return NewsSentimentSnapshot()

        # Score each headline
        scores: list[float] = []
        for article in recent:
            title = article.get("title", "")
            if isinstance(title, str) and title:
                scores.append(self._score_headline(title))

        if not scores:
            return NewsSentimentSnapshot()

        mean_score = sum(scores) / len(scores)
        # Clamp to [-1, 1] (should already be in range, but be safe)
        mean_score = max(-1.0, min(1.0, mean_score))

        # Normalize article count to [0, 1]: divide by max_articles
        volume = min(1.0, len(scores) / max(1, self._config.max_articles))

        return NewsSentimentSnapshot(
            news_sentiment_score=mean_score,
            news_sentiment_volume=volume,
            article_count=len(scores),
        )
