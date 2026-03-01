"""Fetch daily OHLCV data from Polygon.io REST API.

Requires ``POLYGON_API_KEY`` env var (free tier: 5 calls/min, 2 years history).

Usage:
    fetcher = EquityPriceFetcher()
    df = await fetcher.fetch_daily("AAPL", date(2024, 1, 1), date(2024, 12, 31))
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, date, datetime

import httpx
import pandas as pd

logger = logging.getLogger(__name__)

POLYGON_BASE = "https://api.polygon.io"

# Max results per page (Polygon limit for aggs endpoint).
_MAX_RESULTS = 50_000


class EquityPriceFetcher:
    """Fetch daily OHLCV candles from Polygon.io."""

    def __init__(
        self,
        api_key: str = "",
        base_url: str = POLYGON_BASE,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("POLYGON_API_KEY", "")
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout)

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    def _require_key(self) -> str:
        if not self._api_key:
            raise ValueError(
                "POLYGON_API_KEY is required. "
                "Get a free key at https://polygon.io"
            )
        return self._api_key

    async def fetch_daily(
        self,
        ticker: str,
        start: date,
        end: date,
    ) -> pd.DataFrame:
        """Fetch daily OHLCV bars for a ticker.

        Args:
            ticker: Stock ticker symbol (e.g. "AAPL").
            start: Start date (inclusive).
            end: End date (inclusive).

        Returns:
            DataFrame with columns: date, open, high, low, close, volume, vwap.
        """
        key = self._require_key()
        ticker = ticker.upper()

        url = f"/v2/aggs/ticker/{ticker}/range/1/day/{start.isoformat()}/{end.isoformat()}"
        params: dict[str, str | int] = {
            "adjusted": "true",
            "sort": "asc",
            "limit": _MAX_RESULTS,
            "apiKey": key,
        }

        try:
            resp = await self._client.get(url, params=params)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Polygon fetch failed for %s: %s", ticker, exc)
            return pd.DataFrame(
                columns=["date", "open", "high", "low", "close", "volume", "vwap"],
            )

        results = data.get("results", [])
        if not results:
            logger.info("No price data for %s (%s to %s)", ticker, start, end)
            return pd.DataFrame(
                columns=["date", "open", "high", "low", "close", "volume", "vwap"],
            )

        rows = []
        for bar in results:
            rows.append({
                "date": datetime.fromtimestamp(bar["t"] / 1000, tz=UTC),
                "open": float(bar["o"]),
                "high": float(bar["h"]),
                "low": float(bar["l"]),
                "close": float(bar["c"]),
                "volume": float(bar["v"]),
                "vwap": float(bar.get("vw", 0.0)),
            })

        df = pd.DataFrame(rows)
        logger.info(
            "Fetched %d daily bars for %s (%s to %s)",
            len(df), ticker, start, end,
        )
        return df

    async def fetch_splits(self, ticker: str) -> list[dict]:
        """Fetch stock split history.

        Returns:
            List of dicts with keys: execution_date, split_from, split_to.
        """
        key = self._require_key()
        ticker = ticker.upper()

        try:
            resp = await self._client.get(
                "/v3/reference/splits",
                params={"ticker": ticker, "apiKey": key},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Polygon splits fetch failed for %s: %s", ticker, exc)
            return []

        results = data.get("results", [])
        splits = []
        for r in results:
            splits.append({
                "execution_date": r.get("execution_date", ""),
                "split_from": r.get("split_from", 0),
                "split_to": r.get("split_to", 0),
            })

        logger.info("Fetched %d splits for %s", len(splits), ticker)
        return splits

    async def fetch_dividends(self, ticker: str) -> list[dict]:
        """Fetch dividend history.

        Returns:
            List of dicts with keys: ex_dividend_date, cash_amount,
            declaration_date, pay_date, frequency.
        """
        key = self._require_key()
        ticker = ticker.upper()

        try:
            resp = await self._client.get(
                "/v3/reference/dividends",
                params={"ticker": ticker, "apiKey": key},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Polygon dividends fetch failed for %s: %s", ticker, exc)
            return []

        results = data.get("results", [])
        dividends = []
        for r in results:
            dividends.append({
                "ex_dividend_date": r.get("ex_dividend_date", ""),
                "cash_amount": float(r.get("cash_amount", 0.0)),
                "declaration_date": r.get("declaration_date", ""),
                "pay_date": r.get("pay_date", ""),
                "frequency": int(r.get("frequency", 0)),
            })

        logger.info("Fetched %d dividends for %s", len(dividends), ticker)
        return dividends
