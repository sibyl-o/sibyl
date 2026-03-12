"""Fetch institutional holdings data from FMP API.

Uses the ``/institutional-holder`` endpoint (Premium tier) to retrieve
top institutional holders and compute ownership signals.

Requires ``FMP_API_KEY`` env var.

Usage:
    fetcher = InstitutionalFetcher()
    holdings = await fetcher.fetch_institutional_holdings("AAPL")
    signals = InstitutionalFetcher.compute_institutional_signals(holdings)
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"


class InstitutionalFetcher:
    """Fetch institutional holdings from FMP."""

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
                "FMP_API_KEY is required. Get a key at https://financialmodelingprep.com"
            )
        return self._api_key

    async def fetch_institutional_holdings(
        self,
        ticker: str,
        limit: int = 4,
    ) -> list[dict]:
        """Fetch institutional holders for a ticker.

        Uses ``/institutional-holder/{symbol}`` which returns the top
        institutional holders with share counts and dates.

        Args:
            ticker: Stock ticker symbol.
            limit: Number of quarterly snapshots (unused — FMP returns latest).

        Returns:
            List of dicts with keys: date, institution_count,
            shares_held_total, shares_change_pct, top10_concentration.
            Empty list if endpoint unavailable or API key insufficient.
        """
        key = self._require_key()
        ticker = ticker.upper()

        try:
            resp = await self._client.get(
                "/institutional-holder",
                params={"symbol": ticker, "apikey": key},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.debug(
                "FMP institutional-holder fetch failed for %s: %s",
                ticker,
                exc,
            )
            return []

        if not isinstance(data, list) or not data:
            return []

        # FMP returns a flat list of holders for the latest quarter.
        # Aggregate into a single snapshot row.
        total_shares = 0
        holder_count = len(data)
        top10_shares = 0

        for i, entry in enumerate(data):
            shares = entry.get("shares", 0) or 0
            total_shares += shares
            if i < 10:
                top10_shares += shares

        top10_conc = top10_shares / total_shares if total_shares > 0 else 0.0

        # Use the first holder's dateReported as the snapshot date.
        report_date = data[0].get("dateReported", "") if data else ""

        result = {
            "date": report_date,
            "institution_count": holder_count,
            "shares_held_total": total_shares,
            "shares_change_pct": 0.0,  # Single snapshot — no QoQ available
            "top10_concentration": round(top10_conc, 6),
        }

        logger.info(
            "Fetched %d institutional holders for %s (total shares: %d)",
            holder_count,
            ticker,
            total_shares,
        )
        return [result]

    @staticmethod
    def compute_institutional_signals(holdings: list[dict]) -> dict:
        """Compute aggregate institutional signals.

        Args:
            holdings: List of holding dicts from fetch_institutional_holdings().

        Returns:
            Dict with keys:
                institutional_ownership_pct: Estimated ownership (top10_concentration).
                institutional_holders_change: QoQ change in holder count.
                institutional_shares_change: QoQ change in shares held %.
                institutional_concentration: Herfindahl of top 10.
        """
        if not holdings:
            return {
                "institutional_ownership_pct": 0.0,
                "institutional_holders_change": 0,
                "institutional_shares_change": 0.0,
                "institutional_concentration": 0.0,
            }

        latest = holdings[0]
        previous = holdings[1] if len(holdings) > 1 else None

        holders_change = 0
        if previous:
            holders_change = latest.get("institution_count", 0) - previous.get(
                "institution_count", 0
            )

        return {
            "institutional_ownership_pct": latest.get("top10_concentration", 0.0),
            "institutional_holders_change": holders_change,
            "institutional_shares_change": latest.get("shares_change_pct", 0.0),
            "institutional_concentration": latest.get("top10_concentration", 0.0),
        }
