"""Fetch pre-computed technical indicators from FMP Premium API.

Provides ADX (trend strength) and CCI (overbought/oversold) which are
not computed in the base extractor. Also used as validation against
locally computed RSI/MACD.

Requires ``FMP_API_KEY`` env var.

Usage:
    fetcher = TechnicalFetcher()
    indicators = await fetcher.fetch_technical_indicators("AAPL")
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"


class TechnicalFetcher:
    """Fetch pre-computed technical indicators from FMP."""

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

    async def fetch_adx(self, ticker: str, period: int = 14) -> float | None:
        """Fetch Average Directional Index for a ticker.

        ADX measures trend strength (0-100), regardless of direction.
        >25 = strong trend, <20 = weak/no trend.
        """
        return await self._fetch_indicator(ticker, "adx", period)

    async def fetch_cci(self, ticker: str, period: int = 20) -> float | None:
        """Fetch Commodity Channel Index for a ticker.

        CCI measures overbought/oversold. >100 = overbought, <-100 = oversold.
        """
        return await self._fetch_indicator(ticker, "cci", period)

    async def _fetch_indicator(
        self,
        ticker: str,
        indicator: str,
        period: int,
    ) -> float | None:
        """Generic FMP technical indicator fetch."""
        if not self._api_key:
            return None

        ticker = ticker.upper()
        try:
            resp = await self._client.get(
                f"/technical_indicator/daily/{ticker}",
                params={
                    "apikey": self._api_key,
                    "type": indicator,
                    "period": str(period),
                },
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list) and data:
                # Latest value
                val = data[0].get(indicator)
                if val is not None:
                    return float(val)
        except Exception:
            logger.debug(
                "FMP %s fetch failed for %s",
                indicator.upper(),
                ticker,
                exc_info=True,
            )
        return None
