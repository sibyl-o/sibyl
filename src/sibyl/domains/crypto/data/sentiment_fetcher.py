"""Crypto sentiment data fetcher.

Fetches social/sentiment metrics from free APIs:
- CryptoCompare Social Stats (social volume, Reddit/Twitter mentions)

All data is returned as a SentimentSnapshot for strategy-level filtering.
The fetcher uses synchronous httpx (not async) for simplicity — it's called
once per trading cycle and cached, so latency is acceptable.

Usage:
    fetcher = CryptoSentimentFetcher(api_key="...")
    snapshot = fetcher.fetch("BTC")
    print(snapshot.social_volume, snapshot.reddit_engagement_ratio)
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

import httpx

from sibyl.domains.crypto.data.rate_limiter import SyncRateLimiter
from sibyl.log_config import log_timing

logger = logging.getLogger(__name__)

CRYPTOCOMPARE_SOCIAL_URL = "https://min-api.cryptocompare.com/data/social/coin/latest"


@dataclass
class SentimentSnapshot:
    """Normalized sentiment metrics for strategy-level filtering.

    All fields default to 0.0/0 so that a failed fetch returns a "neutral"
    snapshot rather than crashing the strategy.
    """

    social_volume: float = 0.0  # Normalized social mentions [0, 1]
    social_volume_change_pct: float = 0.0  # 24h change in social volume
    reddit_subscribers: int = 0
    reddit_active_users: int = 0
    twitter_followers: int = 0
    # Reddit active/subscribers ratio, normalized [-1, 1].
    # Measures engagement, NOT directional sentiment.
    reddit_engagement_ratio: float = 0.0

    @property
    def is_default(self) -> bool:
        """True if this snapshot contains only default/zero values."""
        return (
            self.social_volume == 0.0
            and self.social_volume_change_pct == 0.0
            and self.reddit_subscribers == 0
            and self.reddit_active_users == 0
            and self.twitter_followers == 0
            and self.reddit_engagement_ratio == 0.0
        )


# Mapping from common asset symbols to CryptoCompare coin IDs.
# These are stable numeric IDs used by the CryptoCompare social API.
ASSET_COIN_IDS: dict[str, int] = {
    "BTC": 1182,
    "ETH": 7605,
}


class CryptoSentimentFetcher:
    """Fetch crypto social/sentiment data from CryptoCompare.

    Uses the free CryptoCompare Social Stats endpoint.  An API key is
    optional but recommended for higher rate limits.

    The fetcher is designed for graceful degradation: if the API is
    unreachable, an unknown asset is requested, or parsing fails, it
    returns a default SentimentSnapshot (all zeros) rather than raising.
    """

    def __init__(self, api_key: str = "", timeout: float = 10.0) -> None:
        self._api_key = api_key
        self._timeout = timeout
        self._limiter = SyncRateLimiter(requests_per_second=10)

    def fetch(self, asset: str = "BTC") -> SentimentSnapshot:
        """Fetch sentiment data for an asset.

        Args:
            asset: Ticker symbol (e.g. "BTC", "ETH").

        Returns:
            SentimentSnapshot with defaults if fetch fails (graceful degradation).
        """
        coin_id = ASSET_COIN_IDS.get(asset.upper())
        if coin_id is None:
            logger.debug("No CryptoCompare coin ID for %s", asset)
            return SentimentSnapshot()

        with log_timing(logger, "sentiment_fetch", asset=asset):
            try:
                params: dict[str, int] = {"coinId": coin_id}
                headers: dict[str, str] = {}
                if self._api_key:
                    headers["authorization"] = f"Apikey {self._api_key}"

                with httpx.Client(timeout=self._timeout) as client:
                    self._limiter.acquire()
                    resp = client.get(
                        CRYPTOCOMPARE_SOCIAL_URL,
                        params=params,
                        headers=headers,
                    )
                    if self._limiter.handle_response(resp):
                        self._limiter.acquire()
                        resp = client.get(
                            CRYPTOCOMPARE_SOCIAL_URL,
                            params=params,
                            headers=headers,
                        )
                    resp.raise_for_status()
                    data = resp.json()

                return self._parse_response(data)
            except Exception:
                logger.warning("Sentiment fetch failed for %s", asset, exc_info=True)
                return SentimentSnapshot()

    def _parse_response(self, data: dict) -> SentimentSnapshot:
        """Parse CryptoCompare social stats response into a SentimentSnapshot.

        Extracts Reddit, Twitter, and general social data from the nested
        response structure.  Missing fields default to zero.
        """
        social = data.get("Data", {})

        # Reddit stats
        reddit = social.get("Reddit", {})
        reddit_subs = int(reddit.get("subscribers", 0))
        reddit_active = int(reddit.get("active_users", 0))

        # Twitter stats
        twitter = social.get("Twitter", {})
        twitter_followers = int(twitter.get("followers", 0))

        # General social volume (CryptoCompare Points = aggregate social score)
        general = social.get("General", {})
        points = int(general.get("Points", 0))

        # Normalize social volume to [0, 1] using log scale.
        # log1p(points) / 15.0 maps ~3.3M points to 1.0 (saturation).
        social_volume = min(1.0, math.log1p(points) / 15.0) if points > 0 else 0.0

        # Derive sentiment from Reddit activity ratio as a simple proxy.
        # High active_users / subscribers ratio suggests positive engagement.
        reddit_engagement_ratio = 0.0
        if reddit_subs > 0 and reddit_active > 0:
            ratio = reddit_active / reddit_subs
            # Typical ratio ~0.01-0.05; map to [-1, 1]
            # Neutral at 0.02, bullish above, bearish below
            reddit_engagement_ratio = max(-1.0, min(1.0, (ratio - 0.02) * 50.0))

        return SentimentSnapshot(
            social_volume=social_volume,
            social_volume_change_pct=0.0,  # Would need historical data
            reddit_subscribers=reddit_subs,
            reddit_active_users=reddit_active,
            twitter_followers=twitter_followers,
            reddit_engagement_ratio=reddit_engagement_ratio,
        )
