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
    # Raw-response TTL (per asset): one HTTP call per asset per window serves BOTH
    # fetch() and fetch_headlines(), bounding daily quota regardless of caller cadence.
    # Quota incident 2026-07-23: the 5-min signal-cache refresh drove 484 calls/day
    # against the account's 100/day cap. 1800s x 2 assets = 96 calls/day — fits.
    # 0 disables the cache (tests / ad-hoc CLI).
    ttl_seconds: float = 1800.0


def _rate_limit_message(data) -> str | None:
    """CryptoCompare signals rate limiting as an HTTP **200** body (Type=99) —
    invisible to raise_for_status/429 handling. Return its message, else None."""
    if not isinstance(data, dict):
        return None
    if data.get("Type") == 99 or (
        data.get("Response") == "Error" and "rate limit" in str(data.get("Message", "")).lower()
    ):
        return str(data.get("Message") or "rate limited")
    return None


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
        # asset -> (monotonic timestamp, raw response dict). Rate-limited bodies are
        # cached too: re-fetching every cycle during a limited window burns quota
        # for nothing (and the tripwire warning re-fires on the next real fetch).
        # Single-threaded by contract (one refresh daemon); no lock. Cached dicts
        # are shared between fetch()/fetch_headlines() — consumers must NOT mutate.
        self._response_cache: dict[str, tuple[float, dict]] = {}

    # ── Shared fetch (TTL-cached) ───────────────────────────────────

    def _get_response(self, asset: str) -> dict:
        """Return the raw News v2 response for one asset, TTL-cached per asset.

        Raises on transport/HTTP errors (callers wrap in their fail-soft
        try/except). Rate-limited 200-bodies (Type=99) trip a LOUD warning at
        fetch time — once per TTL window per asset, not once per caller cycle.
        """
        key = asset.upper()
        now = time.monotonic()
        hit = self._response_cache.get(key)
        if hit is not None and now - hit[0] < self._config.ttl_seconds:
            return hit[1]
        params: dict[str, str] = {"lang": "EN", "categories": key}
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
        if not isinstance(data, dict):
            data = {}
        rl_msg = _rate_limit_message(data)
        if rl_msg:
            # The PR-A2b degeneration class in a new disguise: HTTP 200 + zero
            # articles. Without this warning the accrual silently fills with
            # all-zero rows while every health signal looks green.
            logger.warning(
                "CryptoCompare rate limited (HTTP 200 Type=99) for %s — news features "
                "will degrade to zero-article defaults until quota resets: %s",
                key,
                rl_msg,
            )
        elif data.get("Response") == "Error":
            # Non-rate-limit error body (e.g. invalid key): cached like any other
            # response (quota protection), so without this warning a config error
            # would look identical to "no news" for a full TTL window per asset.
            logger.warning(
                "CryptoCompare error body (HTTP 200) for %s: %s",
                key,
                data.get("Message", "(no message)"),
            )
        if self._config.ttl_seconds > 0:
            self._response_cache[key] = (now, data)
        return data

    def last_fetch_rate_limited(self, asset: str) -> bool | None:
        """Whether the most recent cached response for ``asset`` was a
        rate-limited body (HTTP 200 Type=99). ``None`` = no cached response
        yet (unknown), so callers can distinguish "fine" from "can't tell".

        Provenance hook for the LLM-signal accrual log (#1442 follow-through):
        rows written during a limited window carry degraded zero-article news
        signal, and the training join must be able to exclude them — this is
        the read side of that marker. Never raises; never triggers a fetch.
        """
        hit = self._response_cache.get(asset.upper())
        if hit is None:
            return None
        return _rate_limit_message(hit[1]) is not None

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
                return self._parse_response(self._get_response(asset))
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
        Shares the per-asset TTL response cache with :meth:`fetch`.
        """
        try:
            data = self._get_response(asset)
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
