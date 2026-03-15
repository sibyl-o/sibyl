"""Fetch DeFi metrics from the DeFi Llama API.

No authentication required.
https://defillama.com/docs/api

Data tracked:
    Stablecoin supply — aggregate USDT + USDC circulating supply over time
    TVL               — Total Value Locked by chain (default: Ethereum)

Usage:
    fetcher = DeFiFetcher()
    supply = await fetcher.fetch_stablecoin_supply()
    tvl = await fetcher.fetch_tvl("Ethereum")
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import httpx

from sibyl.domains.crypto.data.rate_limiter import RateLimiter
from sibyl.domains.crypto.data.schema import StablecoinSupplyPoint, TVLPoint

logger = logging.getLogger(__name__)

STABLECOINS_BASE = "https://stablecoins.llama.fi"
LLAMA_BASE = "https://api.llama.fi"

# DeFi Llama stablecoin IDs for USDT and USDC
_USDT_ID = 1
_USDC_ID = 2


class DeFiFetcher:
    """Fetch DeFi metrics from DeFi Llama."""

    def __init__(self, *, timeout: float = 30.0) -> None:
        self._stablecoins_client = httpx.AsyncClient(
            base_url=STABLECOINS_BASE,
            timeout=timeout,
        )
        self._llama_client = httpx.AsyncClient(
            base_url=LLAMA_BASE,
            timeout=timeout,
        )
        self._limiter = RateLimiter(requests_per_second=10, burst=5)

    async def close(self) -> None:
        await self._stablecoins_client.aclose()
        await self._llama_client.aclose()

    async def _fetch_stablecoin_history(
        self,
        stablecoin_id: int,
    ) -> dict[int, float]:
        """Fetch historical circulating supply for a single stablecoin.

        Returns:
            Dict mapping unix timestamp (int) to circulating peggedUSD value.
        """
        try:
            await self._limiter.acquire()
            resp = await self._stablecoins_client.get(
                f"/stablecoincharts/all?stablecoin={stablecoin_id}",
            )
            if await self._limiter.handle_response(resp):
                await self._limiter.acquire()
                resp = await self._stablecoins_client.get(
                    f"/stablecoincharts/all?stablecoin={stablecoin_id}",
                )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning(
                "DeFi Llama stablecoin fetch failed for id=%d: %s",
                stablecoin_id,
                exc,
            )
            return {}

        result: dict[int, float] = {}
        for entry in data:
            try:
                ts = int(entry["date"])
                pegged = entry.get("totalCirculatingUSD", {}).get("peggedUSD", 0.0)
                result[ts] = float(pegged)
            except (ValueError, KeyError, TypeError):
                continue

        return result

    async def fetch_stablecoin_supply(self) -> list[StablecoinSupplyPoint]:
        """Fetch aggregate USDT + USDC circulating supply over time.

        Returns:
            List of :class:`StablecoinSupplyPoint` sorted by time ascending.
        """
        usdt_data = await self._fetch_stablecoin_history(_USDT_ID)
        usdc_data = await self._fetch_stablecoin_history(_USDC_ID)

        # Merge: for each timestamp present in either series, sum the values
        all_timestamps = sorted(set(usdt_data) | set(usdc_data))

        points: list[StablecoinSupplyPoint] = []
        for ts in all_timestamps:
            total = usdt_data.get(ts, 0.0) + usdc_data.get(ts, 0.0)
            if total <= 0.0:
                continue
            try:
                dt = datetime.fromtimestamp(ts, tz=UTC)
                points.append(StablecoinSupplyPoint(timestamp=dt, total_supply_usd=total))
            except (ValueError, OSError):
                continue

        points.sort(key=lambda p: p.timestamp)
        logger.info(
            "DeFi Llama: fetched %d stablecoin supply points (USDT+USDC)",
            len(points),
        )
        return points

    async def fetch_tvl(self, chain: str = "Ethereum") -> list[TVLPoint]:
        """Fetch historical Total Value Locked for a chain.

        Args:
            chain: Chain name (e.g. ``"Ethereum"``, ``"BSC"``, ``"Polygon"``).

        Returns:
            List of :class:`TVLPoint` sorted by time ascending.
        """
        try:
            await self._limiter.acquire()
            resp = await self._llama_client.get(
                f"/v2/historicalChainTvl/{chain}",
            )
            if await self._limiter.handle_response(resp):
                await self._limiter.acquire()
                resp = await self._llama_client.get(
                    f"/v2/historicalChainTvl/{chain}",
                )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("DeFi Llama TVL fetch failed for %s: %s", chain, exc)
            return []

        points: list[TVLPoint] = []
        for entry in data:
            try:
                ts = datetime.fromtimestamp(int(entry["date"]), tz=UTC)
                tvl = float(entry["tvl"])
                points.append(TVLPoint(timestamp=ts, tvl_usd=tvl))
            except (ValueError, KeyError, TypeError):
                continue

        points.sort(key=lambda p: p.timestamp)
        logger.info("DeFi Llama: fetched %d TVL points for %s", len(points), chain)
        return points
