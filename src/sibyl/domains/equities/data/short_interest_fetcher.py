"""Fetch historical short interest from FMP API.

Requires ``FMP_API_KEY`` env var.  Uses the ``/v4/historical/short-interest``
endpoint which may require a paid FMP plan.

Usage:
    fetcher = ShortInterestFetcher()
    history = await fetcher.fetch_short_interest("AAPL", limit=24)
    signals = ShortInterestFetcher.compute_short_signals(history)
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

# Short interest is on the v4 base path.
FMP_BASE_V4 = "https://financialmodelingprep.com/api"


class ShortInterestFetcher:
    """Fetch semi-monthly short interest reports from FMP."""

    def __init__(
        self,
        api_key: str = "",
        base_url: str = FMP_BASE_V4,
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

    async def fetch_short_interest(
        self,
        ticker: str,
        limit: int = 24,
    ) -> list[dict]:
        """Fetch historical short interest data.

        Args:
            ticker: Stock ticker symbol.
            limit: Number of semi-monthly reports to fetch.

        Returns:
            List of dicts with keys: date, short_interest,
            short_pct_float, days_to_cover, short_change_pct.
            Most recent first.
        """
        key = self._require_key()
        ticker = ticker.upper()

        try:
            resp = await self._client.get(
                f"/v4/historical/short-interest/{ticker}",
                params={"apikey": key, "limit": str(limit)},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("FMP short interest fetch failed for %s: %s", ticker, exc)
            return []

        if not isinstance(data, list):
            return []

        results = []
        for i, entry in enumerate(data[:limit]):
            short_interest = entry.get("shortInterest", 0)
            float_shares = entry.get("floatShares", 0)
            avg_volume = entry.get("averageDailyVolume", 0)

            short_pct = 0.0
            if float_shares and float_shares > 0:
                short_pct = short_interest / float_shares * 100

            dtc = 0.0
            if avg_volume and avg_volume > 0:
                dtc = short_interest / avg_volume

            # Change % vs previous report.
            change_pct = 0.0
            if i + 1 < len(data):
                prev_si = data[i + 1].get("shortInterest", 0)
                if prev_si and prev_si > 0:
                    change_pct = (short_interest - prev_si) / prev_si * 100

            results.append({
                "date": entry.get("date", ""),
                "short_interest": short_interest,
                "short_pct_float": short_pct,
                "days_to_cover": dtc,
                "short_change_pct": change_pct,
            })

        logger.info(
            "Fetched %d short interest reports for %s", len(results), ticker,
        )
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
