"""Fetch on-chain metrics from the Coin Metrics Community API.

Free-tier access (no key required for community endpoints).
https://docs.coinmetrics.io/api/v4

Free-tier metrics (verified against the live API on 2026-05-09):
    AdrActCnt   -- Active addresses (unique senders + receivers)
    CapMVRVCur  -- MVRV ratio (market-cap / realized-cap)
    PriceUSD    -- Reference price USD
    TxCnt       -- Transaction count

Metrics moved to paid tier (returned 403/400 in 2026-05 audit, removed
from default fetch list to silence daily error noise):
    NVTAdj      -- 403 paid-only
    SplyActPct  -- 400 deprecated/renamed
    CapRealUSD  -- 403 paid-only

Set ``COINMETRICS_API_KEY`` to a paid key to access the deprecated/paid
metrics — the fetcher still attaches ``Authorization: Bearer ...`` if
the key is set.

Usage:
    fetcher = CoinMetricsFetcher()
    points = await fetcher.fetch_metric("AdrActCnt", asset="BTC")
    all_data = await fetcher.fetch_all()
"""

from __future__ import annotations

import logging
import os
from datetime import datetime

import httpx

from sibyl.domains.crypto.data.rate_limiter import RateLimiter
from sibyl.domains.crypto.data.schema import CoinMetricsPoint
from sibyl.domains.crypto.data.validation import CoinMetricsRow, validate_rows
from sibyl.log_config import log_timing

logger = logging.getLogger(__name__)

COINMETRICS_BASE = "https://community-api.coinmetrics.io/v4"

# Coin Metrics community-tier metric codes — only metrics that are STILL
# free as of 2026-05-09. NVTAdj/SplyActPct/CapRealUSD moved to paid tier.
COINMETRICS_METRICS = [
    "AdrActCnt",  # Active addresses
    "CapMVRVCur",  # MVRV ratio
    "PriceUSD",   # Reference price (added 2026-05; useful sanity-check vs OHLCV)
    "TxCnt",      # Transaction count (added 2026-05)
]

# Assets to fetch by default
DEFAULT_ASSETS = ["btc", "eth"]


class CoinMetricsFetcher:
    """Fetch on-chain metrics from Coin Metrics community API."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("COINMETRICS_API_KEY", "")
        headers: dict[str, str] = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        self._client = httpx.AsyncClient(
            base_url=COINMETRICS_BASE,
            timeout=timeout,
            headers=headers,
        )
        self._limiter = RateLimiter(requests_per_second=10, burst=5)

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_metric(
        self,
        metric: str,
        asset: str = "btc",
        *,
        start_time: str = "2020-01-01",
        frequency: str = "1d",
    ) -> list[CoinMetricsPoint]:
        """Fetch a single on-chain metric for an asset.

        Args:
            metric: Coin Metrics metric code (e.g. ``"AdrActCnt"``).
            asset: Asset ticker (e.g. ``"btc"``, ``"eth"``).
            start_time: ISO date for start of range.
            frequency: Data frequency (``"1d"``, ``"1h"``).

        Returns:
            List of :class:`CoinMetricsPoint` sorted by time ascending.
        """
        params: dict[str, str] = {
            "assets": asset.lower(),
            "metrics": metric,
            "start_time": start_time,
            "frequency": frequency,
            "page_size": "10000",
        }

        with log_timing(logger, "coinmetrics_fetch", asset=asset, metric=metric):
            try:
                await self._limiter.acquire()
                resp = await self._client.get(
                    "/timeseries/asset-metrics",
                    params=params,
                )
                if await self._limiter.handle_response(resp):
                    await self._limiter.acquire()
                    resp = await self._client.get(
                        "/timeseries/asset-metrics",
                        params=params,
                    )
                resp.raise_for_status()
                data = resp.json()
            except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
                logger.warning("Coin Metrics fetch failed for %s/%s: %s", asset, metric, exc)
                return []

            rows = data.get("data", [])

            validated, stats = validate_rows(
                rows,
                CoinMetricsRow,
                source=f"coinmetrics_{asset}_{metric}",
                from_raw=True,
                from_raw_kwargs={"metric_key": metric},
            )
            self._last_validation_stats = stats

            points: list[CoinMetricsPoint] = []
            for row in validated:
                if row.metric_value is None:
                    continue
                try:
                    ts = datetime.fromisoformat(
                        row.time.replace("Z", "+00:00"),
                    )
                    points.append(
                        CoinMetricsPoint(timestamp=ts, value=float(row.metric_value)),
                    )
                except (ValueError, TypeError):
                    continue

            points.sort(key=lambda p: p.timestamp)
            logger.info(
                "Coin Metrics: fetched %d observations for %s/%s [validated: %d/%d, invalid: %d]",
                len(points),
                asset,
                metric,
                stats.valid_rows,
                stats.total_rows,
                stats.invalid_rows,
            )
            return points

    async def fetch_all(
        self,
        assets: list[str] | None = None,
        *,
        start_time: str = "2020-01-01",
        frequency: str = "1d",
    ) -> dict[str, dict[str, list[CoinMetricsPoint]]]:
        """Fetch all tracked metrics for all assets.

        Returns:
            Nested dict: ``{asset: {metric: [CoinMetricsPoint, ...]}}``
        """
        if assets is None:
            assets = list(DEFAULT_ASSETS)

        result: dict[str, dict[str, list[CoinMetricsPoint]]] = {}
        for asset in assets:
            result[asset] = {}
            for metric in COINMETRICS_METRICS:
                result[asset][metric] = await self.fetch_metric(
                    metric,
                    asset,
                    start_time=start_time,
                    frequency=frequency,
                )
        return result
