"""Fetch stock peers and relationship data from FMP API.

Uses the ``/stock_peers`` endpoint (Premium tier) to identify competitors
and related tickers for building a relationship graph.

Requires ``FMP_API_KEY`` env var.
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"


class FmpPeerFetcher:
    """Fetch stock peers from FMP."""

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
        """Fetch list of peer tickers for a given symbol.

        Uses ``/stock_peers?symbol={ticker}``.

        Args:
            ticker: Stock ticker symbol.

        Returns:
            List of peer ticker strings.
        """
        key = self._require_key()
        ticker = ticker.upper()

        try:
            resp = await self._client.get(
                "/stock_peers",
                params={"symbol": ticker, "apikey": key},
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            logger.debug("FMP peers fetch failed for %s: %s", ticker, exc)
            return []

        if not isinstance(data, list) or not data:
            return []

        # FMP returns [{"symbol": "AAPL", "peersList": ["MSFT", "GOOG", ...]}]
        peers = data[0].get("peersList", [])
        logger.info("Fetched %d peers for %s", len(peers), ticker)
        return peers
