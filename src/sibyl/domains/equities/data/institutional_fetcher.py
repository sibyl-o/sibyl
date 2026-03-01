"""Fetch institutional holdings (13-F) from FMP API.

Requires ``FMP_API_KEY`` env var.

Usage:
    fetcher = InstitutionalFetcher()
    holdings = await fetcher.fetch_institutional_holdings("AAPL", limit=4)
    signals = InstitutionalFetcher.compute_institutional_signals(holdings)
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/api/v3"


class InstitutionalFetcher:
    """Fetch quarterly 13-F institutional holding aggregates from FMP."""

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

    async def fetch_institutional_holdings(
        self,
        ticker: str,
        limit: int = 4,
    ) -> list[dict]:
        """Fetch institutional holder data for a ticker.

        Args:
            ticker: Stock ticker symbol.
            limit: Number of quarterly periods to return.

        Returns:
            List of dicts with keys: date, institution_count,
            shares_held_total, shares_change_pct, top10_concentration.
            Most recent first.
        """
        key = self._require_key()
        ticker = ticker.upper()

        try:
            resp = await self._client.get(
                f"/institutional-holder/{ticker}",
                params={"apikey": key},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("FMP institutional fetch failed for %s: %s", ticker, exc)
            return []

        if not isinstance(data, list):
            return []

        # FMP returns individual holder rows; aggregate by date/quarter.
        by_date: dict[str, list[dict]] = {}
        for entry in data:
            d = entry.get("dateReported", "")
            if d:
                by_date.setdefault(d, []).append(entry)

        results = []
        for d in sorted(by_date.keys(), reverse=True)[:limit]:
            holders = by_date[d]
            total_shares = sum(
                h.get("shares", 0) or 0 for h in holders
            )
            changes = [h.get("change", 0) or 0 for h in holders]
            total_change = sum(changes)

            change_pct = 0.0
            prev_total = total_shares - total_change
            if prev_total > 0:
                change_pct = total_change / prev_total * 100

            # Top-10 concentration (Herfindahl-style).
            sorted_holders = sorted(
                holders, key=lambda h: h.get("shares", 0) or 0, reverse=True,
            )
            top10_shares = sum(
                h.get("shares", 0) or 0 for h in sorted_holders[:10]
            )
            concentration = top10_shares / total_shares if total_shares > 0 else 0.0

            results.append({
                "date": d,
                "institution_count": len(holders),
                "shares_held_total": total_shares,
                "shares_change_pct": change_pct,
                "top10_concentration": concentration,
            })

        logger.info(
            "Fetched %d institutional periods for %s", len(results), ticker,
        )
        return results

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
            holders_change = (
                latest.get("institution_count", 0)
                - previous.get("institution_count", 0)
            )

        return {
            "institutional_ownership_pct": latest.get("top10_concentration", 0.0),
            "institutional_holders_change": holders_change,
            "institutional_shares_change": latest.get("shares_change_pct", 0.0),
            "institutional_concentration": latest.get("top10_concentration", 0.0),
        }
