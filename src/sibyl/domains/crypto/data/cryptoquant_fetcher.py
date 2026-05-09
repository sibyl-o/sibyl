"""Fetch exchange flow metrics from the CryptoQuant API.

Requires API key (free tier available at https://cryptoquant.com).
https://docs.cryptoquant.com

Metrics tracked:
    exchange_reserve      -- Total BTC/ETH held on exchanges
    exchange_inflow       -- Tokens deposited to exchanges (24h sum)
    exchange_outflow      -- Tokens withdrawn from exchanges (24h sum)
    exchange_netflow      -- Inflow minus outflow (positive = selling pressure)
    miner_outflow         -- BTC leaving miner wallets (selling signal)

Usage:
    fetcher = CryptoQuantFetcher()
    points = await fetcher.fetch_metric("exchange-reserve", asset="btc")
    all_data = await fetcher.fetch_all()
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime

import httpx

from sibyl.domains.crypto.data.rate_limiter import RateLimiter
from sibyl.domains.crypto.data.schema import ExchangeFlowPoint
from sibyl.log_config import log_timing

logger = logging.getLogger(__name__)

CRYPTOQUANT_BASE = "https://api.cryptoquant.com/v1"

# Metric path fragments for the CryptoQuant API
EXCHANGE_FLOW_METRICS: dict[str, str] = {
    "exchange_reserve": "exchange-flows/reserve",
    "exchange_inflow": "exchange-flows/inflow",
    "exchange_outflow": "exchange-flows/outflow",
    "exchange_netflow": "exchange-flows/netflow",
    "miner_outflow": "miner-flows/outflow",
}

DEFAULT_ASSETS = ["btc", "eth"]


class CryptoQuantFetcher:
    """Fetch exchange flow metrics from CryptoQuant."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("CRYPTOQUANT_API_KEY", "")
        headers: dict[str, str] = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        self._client = httpx.AsyncClient(
            base_url=CRYPTOQUANT_BASE,
            timeout=timeout,
            headers=headers,
        )
        self._limiter = RateLimiter(requests_per_second=10, burst=5)
        # Short-circuit flag: if the API returns 403 (authenticated but
        # plan doesn't cover this endpoint), all subsequent calls within
        # the same fetch_all run will skip the network. Set per-instance.
        self._tier_locked: bool = False

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_metric(
        self,
        metric: str,
        asset: str = "btc",
        *,
        window: str = "day",
        limit: int = 365,
    ) -> list[ExchangeFlowPoint]:
        """Fetch a single exchange flow metric.

        Args:
            metric: One of the EXCHANGE_FLOW_METRICS keys
                (e.g. ``"exchange_reserve"``).
            asset: Asset ticker (e.g. ``"btc"``, ``"eth"``).
            window: Aggregation window (``"day"``, ``"hour"``).
            limit: Maximum number of data points.

        Returns:
            List of :class:`ExchangeFlowPoint` sorted by time ascending.
        """
        path = EXCHANGE_FLOW_METRICS.get(metric)
        if path is None:
            logger.warning("Unknown CryptoQuant metric: %s", metric)
            return []

        params: dict[str, str] = {
            "window": window,
            "limit": str(limit),
        }

        if self._tier_locked:
            return []

        with log_timing(logger, "cryptoquant_fetch", asset=asset, metric=metric):
            try:
                await self._limiter.acquire()
                resp = await self._client.get(
                    f"/{asset.lower()}/{path}",
                    params=params,
                )
                if await self._limiter.handle_response(resp):
                    await self._limiter.acquire()
                    resp = await self._client.get(
                        f"/{asset.lower()}/{path}",
                        params=params,
                    )
                resp.raise_for_status()
                data = resp.json()
            except httpx.HTTPStatusError as exc:
                # 403 = authenticated but plan doesn't include this endpoint.
                # CryptoQuant's free tier covers only btc/market-data/price-ohlcv;
                # everything else is paid. Lock the fetcher for this run so we
                # don't spam the journal with one 403 per metric.
                if exc.response.status_code == 403:
                    self._tier_locked = True
                    logger.warning(
                        "CryptoQuant 403 on %s/%s — your API key's plan does not "
                        "cover this endpoint. Skipping remaining metrics this run. "
                        "Upgrade tier to unlock exchange-flow / miner-flow data.",
                        asset,
                        metric,
                    )
                else:
                    logger.warning(
                        "CryptoQuant fetch failed for %s/%s: %s",
                        asset,
                        metric,
                        exc,
                    )
                return []
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                logger.warning(
                    "CryptoQuant fetch failed for %s/%s: %s",
                    asset,
                    metric,
                    exc,
                )
                return []

            # CryptoQuant response: {"status": {...}, "result": {"data": [...]}}
            result = data.get("result", {})
            rows = result.get("data", [])

            points: list[ExchangeFlowPoint] = []
            for row in rows:
                try:
                    ts_raw = row.get("date") or row.get("datetime")
                    if ts_raw is None:
                        continue
                    if isinstance(ts_raw, (int, float)):
                        ts = datetime.fromtimestamp(ts_raw / 1000, tz=UTC)
                    else:
                        ts = datetime.fromisoformat(
                            str(ts_raw).replace("Z", "+00:00"),
                        )
                    val = row.get("value")
                    if val is None:
                        continue
                    points.append(ExchangeFlowPoint(timestamp=ts, value=float(val)))
                except (ValueError, KeyError, TypeError):
                    continue

            points.sort(key=lambda p: p.timestamp)
            logger.info(
                "CryptoQuant: fetched %d observations for %s/%s",
                len(points),
                asset,
                metric,
            )
            return points

    async def fetch_all(
        self,
        assets: list[str] | None = None,
        *,
        window: str = "day",
        limit: int = 365,
    ) -> dict[str, dict[str, list[ExchangeFlowPoint]]]:
        """Fetch all tracked metrics for all assets.

        Returns:
            Nested dict: ``{asset: {metric: [ExchangeFlowPoint, ...]}}``
        """
        if assets is None:
            assets = list(DEFAULT_ASSETS)

        # CryptoQuant has no free tier — every endpoint returns 401 without
        # a key. Audit (2026-05-09) showed the daily ingest spamming ~10
        # 401s per run. Skip the entire fetch when no key is configured;
        # log a single INFO so an operator can see why the data is empty.
        if not self._api_key:
            logger.info(
                "CRYPTOQUANT_API_KEY not set — skipping CryptoQuant ingest "
                "(every endpoint returns 401 without a key). Set the env var "
                "to enable exchange-flow / miner-outflow metrics."
            )
            return {asset: {} for asset in assets}

        result: dict[str, dict[str, list[ExchangeFlowPoint]]] = {}
        for asset in assets:
            result[asset] = {}
            for metric in EXCHANGE_FLOW_METRICS:
                # miner_outflow only applies to BTC
                if metric == "miner_outflow" and asset.lower() != "btc":
                    continue
                result[asset][metric] = await self.fetch_metric(
                    metric,
                    asset,
                    window=window,
                    limit=limit,
                )
        return result
