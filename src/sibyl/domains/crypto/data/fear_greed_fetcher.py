"""Fetch the Crypto Fear & Greed Index from alternative.me.

Free API, no authentication required.
https://alternative.me/crypto/fear-and-greed-index/

Response format:
    {"data": [{"value": "25", "value_classification": "Extreme Fear",
               "timestamp": "1234567890"}, ...]}

Usage:
    fetcher = FearGreedFetcher()
    points = await fetcher.fetch()
    await fetcher.close()
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import httpx

from sibyl.domains.crypto.data.rate_limiter import RateLimiter
from sibyl.domains.crypto.data.schema import FearGreedPoint
from sibyl.domains.crypto.data.validation import FearGreedEntry, validate_rows

logger = logging.getLogger(__name__)

FEAR_GREED_URL = "https://api.alternative.me/fng/"


class FearGreedFetcher:
    """Fetch the Crypto Fear & Greed Index."""

    def __init__(self, *, timeout: float = 30.0) -> None:
        self._client = httpx.AsyncClient(timeout=timeout)
        self._limiter = RateLimiter(requests_per_second=10, burst=5)

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch(self, limit: int = 0) -> list[FearGreedPoint]:
        """Fetch Fear & Greed history.

        Args:
            limit: Number of days to fetch (0 = full history).

        Returns:
            List of FearGreedPoint sorted by timestamp ascending.
        """
        params: dict[str, str] = {
            "limit": str(limit),
            "format": "json",
        }

        try:
            await self._limiter.acquire()
            resp = await self._client.get(FEAR_GREED_URL, params=params)
            if await self._limiter.handle_response(resp):
                await self._limiter.acquire()
                resp = await self._client.get(FEAR_GREED_URL, params=params)
            resp.raise_for_status()
            data = resp.json().get("data", [])
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Fear & Greed fetch failed: %s", exc)
            return []
        except Exception:
            logger.exception("Unexpected error fetching Fear & Greed")
            return []

        validated, stats = validate_rows(
            data,
            FearGreedEntry,
            source="fear_greed",
        )
        self._last_validation_stats = stats

        points: list[FearGreedPoint] = []
        for entry in validated:
            ts = datetime.fromtimestamp(int(entry.timestamp), tz=UTC)
            points.append(
                FearGreedPoint(
                    timestamp=ts,
                    value=int(entry.value),
                    classification=entry.value_classification,
                )
            )

        points.sort(key=lambda p: p.timestamp)
        logger.info(
            "Fear & Greed: fetched %d observations [validated: %d/%d, invalid: %d]",
            len(points),
            stats.valid_rows,
            stats.total_rows,
            stats.invalid_rows,
        )
        return points
