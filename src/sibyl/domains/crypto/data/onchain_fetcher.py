"""Fetch on-chain metrics from the Blockchain.com Charts API.

No authentication required.
https://www.blockchain.com/explorer/api/charts_api

Metrics tracked:
    market-cap      -- Total BTC market capitalization (USD)
    n-transactions  -- Daily confirmed transactions
    hash-rate       -- Network hash rate (TH/s)
    mempool-size    -- Mempool size (bytes)

MVRV Z-score is derived from market-cap data downstream (not a raw API metric).

Usage:
    fetcher = OnChainFetcher()
    points = await fetcher.fetch_metric("hash-rate", timespan="1year")
    all_data = await fetcher.fetch_all()
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import httpx

from sibyl.domains.crypto.data.rate_limiter import RateLimiter
from sibyl.domains.crypto.data.schema import OnChainPoint

logger = logging.getLogger(__name__)

BLOCKCHAIN_BASE = "https://api.blockchain.info"

ONCHAIN_METRICS = ["market-cap", "n-transactions", "hash-rate", "mempool-size"]


class OnChainFetcher:
    """Fetch on-chain metrics from Blockchain.com."""

    def __init__(self, *, timeout: float = 30.0) -> None:
        self._client = httpx.AsyncClient(base_url=BLOCKCHAIN_BASE, timeout=timeout)
        self._limiter = RateLimiter(requests_per_second=10, burst=5)

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_metric(
        self,
        metric: str,
        timespan: str = "1year",
    ) -> list[OnChainPoint]:
        """Fetch a single on-chain metric.

        Args:
            metric: One of the ONCHAIN_METRICS (e.g. ``"hash-rate"``).
            timespan: How far back to look (e.g. ``"1year"``, ``"6months"``).

        Returns:
            List of :class:`OnChainPoint` sorted by time ascending.
        """
        params: dict[str, str] = {
            "timespan": timespan,
            "format": "json",
        }

        try:
            await self._limiter.acquire()
            resp = await self._client.get(
                f"/charts/{metric}",
                params=params,
            )
            if await self._limiter.handle_response(resp):
                await self._limiter.acquire()
                resp = await self._client.get(
                    f"/charts/{metric}",
                    params=params,
                )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Blockchain.com fetch failed for %s: %s", metric, exc)
            return []

        values = data.get("values", [])

        points: list[OnChainPoint] = []
        for entry in values:
            try:
                ts = datetime.fromtimestamp(entry["x"], tz=UTC)
                points.append(OnChainPoint(timestamp=ts, value=float(entry["y"])))
            except (ValueError, KeyError, TypeError):
                continue

        points.sort(key=lambda p: p.timestamp)
        logger.info("Blockchain.com: fetched %d observations for %s", len(points), metric)
        return points

    async def fetch_all(
        self,
        timespan: str = "1year",
    ) -> dict[str, list[OnChainPoint]]:
        """Fetch all tracked on-chain metrics.

        Returns:
            Dict of metric name to list of :class:`OnChainPoint`.
        """
        result: dict[str, list[OnChainPoint]] = {}
        for metric in ONCHAIN_METRICS:
            result[metric] = await self.fetch_metric(metric, timespan)
        return result
