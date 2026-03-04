"""Fetch stock peers and relationship data from FMP API.

Uses the ``/company-screener`` endpoint (Stable API) to identify competitors
within the same industry/sector.

Requires ``FMP_API_KEY`` env var.
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"


class FmpPeerFetcher:
    """Fetch stock peers from FMP using industry/sector screening."""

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
            raise ValueError("FMP_API_KEY is required.")
        return self._api_key

    async def fetch_peers(self, ticker: str) -> list[str]:
        """Fetch list of peer tickers using industry screening.

        Args:
            ticker: Stock ticker symbol.

        Returns:
            List of peer ticker strings (top 10 by market cap in same industry).
        """
        key = self._require_key()
        ticker = ticker.upper()

        # 1. Get the stock's profile to find its industry and sector
        try:
            resp = await self._client.get(
                "/profile",
                params={"symbol": ticker, "apikey": key},
            )
            resp.raise_for_status()
            profile = resp.json()
            if not profile:
                return []
            
            industry = profile[0].get("industry")
            sector = profile[0].get("sector")
            if not industry:
                return []
                
        except Exception as exc:
            logger.debug("FMP profile fetch failed for %s: %s", ticker, exc)
            return []

        # 2. Use screener to find top 10 stocks in same industry by market cap
        try:
            resp = await self._client.get(
                "/company-screener",
                params={
                    "industry": industry,
                    "sector": sector,
                    "limit": 11, # Target + 10 peers
                    "apikey": key,
                },
            )
            resp.raise_for_status()
            screen_results = resp.json()
            
            peers = [
                s.get("symbol") for s in screen_results 
                if s.get("symbol") != ticker
            ]
            
            logger.info("Found %d industry peers for %s (%s)", len(peers), ticker, industry)
            return peers[:10]
            
        except Exception as exc:
            logger.debug("FMP screener fetch failed for %s: %s", ticker, exc)
            return []
