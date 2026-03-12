"""Fetch daily OHLCV data from Alpaca IEX and reference data from Polygon.

Primary price source is Alpaca IEX (free, no rate limit, 6+ year history,
split+dividend adjusted).  Polygon is retained for corporate actions
(splits, dividends) which Alpaca does not expose.

Requires ``ALPACA_API_KEY`` + ``ALPACA_API_SECRET`` env vars for prices.
Requires ``POLYGON_API_KEY`` env var for splits/dividends (optional).

Usage:
    fetcher = EquityPriceFetcher()
    df = await fetcher.fetch_daily("AAPL", date(2020, 1, 1), date(2026, 3, 1))
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, date, datetime

import httpx
import pandas as pd

logger = logging.getLogger(__name__)

ALPACA_DATA_URL = "https://data.alpaca.markets"
POLYGON_BASE = "https://api.polygon.io"

# Alpaca returns max 10,000 bars per page; we paginate automatically.
_ALPACA_PAGE_LIMIT = 10_000


class EquityPriceFetcher:
    """Fetch daily OHLCV candles from Alpaca IEX, reference data from Polygon."""

    def __init__(
        self,
        api_key: str = "",
        api_secret: str = "",
        polygon_api_key: str = "",
        *,
        alpaca_base_url: str = ALPACA_DATA_URL,
        polygon_base_url: str = POLYGON_BASE,
        timeout: float = 30.0,
    ) -> None:
        self._alpaca_key = api_key or os.environ.get("ALPACA_API_KEY", "")
        self._alpaca_secret = api_secret or os.environ.get("ALPACA_API_SECRET", "")
        self._polygon_key = polygon_api_key or os.environ.get("POLYGON_API_KEY", "")

        self._alpaca_client = httpx.AsyncClient(
            base_url=alpaca_base_url,
            timeout=timeout,
        )
        self._polygon_client = httpx.AsyncClient(
            base_url=polygon_base_url,
            timeout=timeout,
        )

    async def close(self) -> None:
        """Close all underlying HTTP clients."""
        await self._alpaca_client.aclose()
        await self._polygon_client.aclose()

    def _require_alpaca(self) -> tuple[str, str]:
        if not self._alpaca_key or not self._alpaca_secret:
            raise ValueError(
                "ALPACA_API_KEY and ALPACA_API_SECRET are required. "
                "Get free keys at https://alpaca.markets"
            )
        return self._alpaca_key, self._alpaca_secret

    def _require_polygon(self) -> str:
        if not self._polygon_key:
            raise ValueError(
                "POLYGON_API_KEY is required for splits/dividends. "
                "Get a free key at https://polygon.io"
            )
        return self._polygon_key

    # ── Price data (Alpaca IEX) ───────────────────────────────

    async def fetch_daily(
        self,
        ticker: str,
        start: date,
        end: date,
    ) -> pd.DataFrame:
        """Fetch daily OHLCV bars for a ticker from Alpaca IEX feed.

        Uses the free IEX feed with split+dividend adjustment.  Automatically
        paginates if the date range contains >10,000 bars.

        Args:
            ticker: Stock ticker symbol (e.g. "AAPL").
            start: Start date (inclusive).
            end: End date (inclusive).

        Returns:
            DataFrame with columns: date, open, high, low, close, volume, vwap.
        """
        api_key, api_secret = self._require_alpaca()
        ticker = ticker.upper()
        empty = pd.DataFrame(
            columns=["date", "open", "high", "low", "close", "volume", "vwap"],
        )

        headers = {
            "APCA-API-KEY-ID": api_key,
            "APCA-API-SECRET-KEY": api_secret,
        }
        params: dict[str, str | int] = {
            "timeframe": "1Day",
            "start": start.isoformat(),
            "end": end.isoformat(),
            "limit": _ALPACA_PAGE_LIMIT,
            "feed": "iex",
            "adjustment": "all",
        }

        all_bars: list[dict] = []
        page_token: str | None = None

        while True:
            if page_token:
                params["page_token"] = page_token
            elif "page_token" in params:
                del params["page_token"]

            try:
                resp = await self._alpaca_client.get(
                    f"/v2/stocks/{ticker}/bars",
                    headers=headers,
                    params=params,
                )
                resp.raise_for_status()
                data = resp.json()
            except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
                logger.warning("Alpaca IEX fetch failed for %s: %s", ticker, exc)
                return empty

            bars = data.get("bars") or []
            all_bars.extend(bars)

            page_token = data.get("next_page_token")
            if not page_token:
                break

        if not all_bars:
            logger.info("No price data for %s (%s to %s)", ticker, start, end)
            return empty

        rows = []
        for bar in all_bars:
            ts = bar["t"]
            if isinstance(ts, str):
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            else:
                dt = datetime.fromtimestamp(ts / 1000, tz=UTC)
            rows.append(
                {
                    "date": dt,
                    "open": float(bar["o"]),
                    "high": float(bar["h"]),
                    "low": float(bar["l"]),
                    "close": float(bar["c"]),
                    "volume": float(bar["v"]),
                    "vwap": float(bar.get("vw", 0.0)),
                }
            )

        df = pd.DataFrame(rows)
        logger.info(
            "Fetched %d daily bars for %s (%s to %s) via Alpaca IEX",
            len(df),
            ticker,
            start,
            end,
        )
        return df

    # ── Corporate actions (Polygon — still useful on free tier) ──

    async def fetch_splits(self, ticker: str) -> list[dict]:
        """Fetch stock split history from Polygon.

        Returns:
            List of dicts with keys: execution_date, split_from, split_to.
        """
        key = self._require_polygon()
        ticker = ticker.upper()

        try:
            resp = await self._polygon_client.get(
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
            splits.append(
                {
                    "execution_date": r.get("execution_date", ""),
                    "split_from": r.get("split_from", 0),
                    "split_to": r.get("split_to", 0),
                }
            )

        logger.info("Fetched %d splits for %s", len(splits), ticker)
        return splits

    async def fetch_dividends(self, ticker: str) -> list[dict]:
        """Fetch dividend history from Polygon.

        Returns:
            List of dicts with keys: ex_dividend_date, cash_amount,
            declaration_date, pay_date, frequency.
        """
        key = self._require_polygon()
        ticker = ticker.upper()

        try:
            resp = await self._polygon_client.get(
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
            dividends.append(
                {
                    "ex_dividend_date": r.get("ex_dividend_date", ""),
                    "cash_amount": float(r.get("cash_amount", 0.0)),
                    "declaration_date": r.get("declaration_date", ""),
                    "pay_date": r.get("pay_date", ""),
                    "frequency": int(r.get("frequency", 0)),
                }
            )

        logger.info("Fetched %d dividends for %s", len(dividends), ticker)
        return dividends
