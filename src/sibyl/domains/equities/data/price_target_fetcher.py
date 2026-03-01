"""Fetch analyst price target consensus from FMP Stable API.

Requires ``FMP_API_KEY`` env var.

Only ``/stable/price-target-summary`` works on Premium tier.
Other analyst endpoints (upgrades-downgrades, score, rating) require
Ultimate ($149/mo) and return empty on Premium.

Usage:
    fetcher = PriceTargetFetcher()
    summary = await fetcher.fetch_price_target_summary("AAPL")
    await fetcher.close()
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"


class PriceTargetFetcher:
    """Fetch analyst price target consensus from FMP."""

    def __init__(
        self,
        api_key: str = "",
        base_url: str = FMP_BASE,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("FMP_API_KEY", "")
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout)

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    def _require_key(self) -> str:
        if not self._api_key:
            raise ValueError(
                "FMP_API_KEY is required. "
                "Get a key at https://financialmodelingprep.com"
            )
        return self._api_key

    async def fetch_price_target_summary(self, ticker: str) -> dict:
        """Fetch analyst price target consensus summary.

        Args:
            ticker: Stock ticker symbol.

        Returns:
            Dict with keys: lastMonthAvgPriceTarget, lastQuarterAvgPriceTarget,
            lastYearAvgPriceTarget, lastQuarterCount, lastYearCount,
            lastYearHighEstimate, lastYearLowEstimate, etc.
            Empty dict if not found.
        """
        key = self._require_key()
        ticker = ticker.upper()

        try:
            resp = await self._client.get(
                "/price-target-summary",
                params={"symbol": ticker, "apikey": key},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("FMP price target fetch failed for %s: %s", ticker, exc)
            return {}

        if isinstance(data, list) and data:
            logger.info("Fetched price target summary for %s", ticker)
            return data[0]  # type: ignore[no-any-return]
        if isinstance(data, dict) and data:
            logger.info("Fetched price target summary for %s", ticker)
            return data
        return {}
