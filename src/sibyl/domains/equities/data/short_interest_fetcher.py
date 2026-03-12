"""Fetch short interest data from FMP API.

Uses the ``/shares-float`` endpoint to retrieve short interest,
shares float, and days-to-cover metrics.

Requires ``FMP_API_KEY`` env var (Premium tier).

Usage:
    fetcher = ShortInterestFetcher()
    history = await fetcher.fetch_short_interest("AAPL")
    signals = ShortInterestFetcher.compute_short_signals(history)
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"


class ShortInterestFetcher:
    """Fetch short interest data from FMP."""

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

    async def fetch_short_interest(
        self,
        ticker: str,
        limit: int = 24,
    ) -> list[dict]:
        """Fetch short interest data from /shares-float.

        The FMP shares-float endpoint returns short interest data including
        short percentage of float and outstanding shares.

        Args:
            ticker: Stock ticker symbol.
            limit: Ignored — FMP returns latest snapshot only.

        Returns:
            List of dicts with keys: date, short_interest, short_pct_float,
            days_to_cover, short_change_pct, float_shares, outstanding_shares.
            Empty list if endpoint unavailable.
        """
        key = self._require_key()
        ticker = ticker.upper()

        try:
            resp = await self._client.get(
                "/shares-float",
                params={"symbol": ticker, "apikey": key},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.debug(
                "FMP shares-float fetch failed for %s: %s",
                ticker,
                exc,
            )
            return []

        if not isinstance(data, list) or not data:
            return []

        results = []
        for entry in data:
            float_shares = entry.get("floatShares", 0) or 0
            outstanding = entry.get("outstandingShares", 0) or 0

            # FMP may not provide short interest directly — compute from
            # available fields or use zero as fallback.
            short_pct = 0.0
            if "shortPercentFloat" in entry and entry["shortPercentFloat"]:
                short_pct = float(entry["shortPercentFloat"])
            elif "shortInterest" in entry and float_shares > 0:
                si = entry.get("shortInterest", 0) or 0
                short_pct = si / float_shares * 100 if float_shares > 0 else 0.0

            results.append(
                {
                    "date": entry.get("date", ""),
                    "short_interest": entry.get("shortInterest", 0) or 0,
                    "short_pct_float": round(short_pct, 4),
                    "days_to_cover": float(entry.get("daysToCover", 0) or 0),
                    "short_change_pct": 0.0,  # Single snapshot — no change data
                    "float_shares": float_shares,
                    "outstanding_shares": outstanding,
                }
            )

        logger.info("Fetched %d short interest records for %s", len(results), ticker)
        return results

    @staticmethod
    def compute_short_signals(history: list[dict]) -> dict:
        """Compute aggregate short interest signals.

        Args:
            history: List of dicts from fetch_short_interest().

        Returns:
            Dict with keys:
                short_pct_float: Latest short interest as % of float.
                short_change_30d: Approximate 30-day change in short interest %.
                days_to_cover: Current days to cover ratio.
        """
        if not history:
            return {
                "short_pct_float": 0.0,
                "short_change_30d": 0.0,
                "days_to_cover": 0.0,
            }

        latest = history[0]

        # 30-day change: compare latest to ~2 reports back (semi-monthly).
        change_30d = 0.0
        if len(history) >= 2:
            prev = history[1]
            prev_si = prev.get("short_interest", 0)
            curr_si = latest.get("short_interest", 0)
            if prev_si and prev_si > 0:
                change_30d = (curr_si - prev_si) / prev_si * 100

        return {
            "short_pct_float": latest.get("short_pct_float", 0.0),
            "short_change_30d": change_30d,
            "days_to_cover": latest.get("days_to_cover", 0.0),
        }
