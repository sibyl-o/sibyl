"""Fetch FMP forward calendars: dividends, stock splits, IPOs.

These are pre-event datasets used to:
- pre-stage value-portfolio tilt around dividend ex-dates (clientele effect,
  short-vol overlay opportunities)
- avoid order routing through stock-split dates (broker handling varies)
- screen new issuance for inclusion candidates and watchlist seeding

Endpoints (FMP /stable):
- GET /dividends-calendar?from=YYYY-MM-DD&to=YYYY-MM-DD
- GET /splits-calendar?from=YYYY-MM-DD&to=YYYY-MM-DD
- GET /ipos-calendar?from=YYYY-MM-DD&to=YYYY-MM-DD

Free tier: dividends + IPOs are available; splits requires Premium.
On 402 the fetcher returns []  and logs a one-shot warning.

Usage:
    fetcher = FMPForwardCalendarsFetcher()
    divs   = await fetcher.fetch_dividends_calendar(days_ahead=30)
    splits = await fetcher.fetch_splits_calendar(days_ahead=30)
    ipos   = await fetcher.fetch_ipo_calendar(days_ahead=30)
    await fetcher.close()
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, date, datetime, timedelta

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"


class FMPForwardCalendarsFetcher:
    def __init__(
        self,
        api_key: str = "",
        base_url: str = FMP_BASE,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("FMP_API_KEY", "")
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout)
        # Per-endpoint locks so a single 402 trips that endpoint only,
        # not the other two (dividends free, splits Premium-only).
        self._locked: dict[str, bool] = {
            "dividends": False,
            "splits": False,
            "ipos": False,
        }

    async def close(self) -> None:
        await self._client.aclose()

    def _require_key(self) -> str | None:
        if not self._api_key:
            logger.warning(
                "FMP_API_KEY missing — forward calendars unavailable; "
                "set FMP_API_KEY to enable",
            )
            return None
        return self._api_key

    async def _fetch_calendar(
        self,
        endpoint: str,
        kind: str,
        days_ahead: int,
        from_date: date | None,
    ) -> list[dict]:
        if self._locked[kind]:
            return []
        key = self._require_key()
        if key is None:
            return []

        start = from_date or datetime.now(UTC).date()
        end = start + timedelta(days=days_ahead)

        try:
            resp = await self._client.get(
                endpoint,
                params={
                    "from": start.isoformat(),
                    "to": end.isoformat(),
                    "apikey": key,
                },
            )
            if resp.status_code == 402:
                self._locked[kind] = True
                logger.warning(
                    "FMP %s returned 402 — calendar requires Premium tier; "
                    "future calls suppressed for this process.",
                    endpoint,
                )
                return []
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("FMP %s fetch failed: %s", endpoint, exc)
            return []

        if not isinstance(data, list):
            return []
        return data

    async def fetch_dividends_calendar(
        self,
        *,
        days_ahead: int = 30,
        from_date: date | None = None,
    ) -> list[dict]:
        """Upcoming dividend events.

        Returns list of dicts with: symbol, date (ex-dividend), dividend,
        recordDate, paymentDate, declarationDate, frequency, adjDividend,
        yield (when present).
        """
        rows = await self._fetch_calendar(
            "/dividends-calendar", "dividends", days_ahead, from_date
        )
        return [_normalize_dividend(r) for r in rows]

    async def fetch_splits_calendar(
        self,
        *,
        days_ahead: int = 30,
        from_date: date | None = None,
    ) -> list[dict]:
        """Upcoming stock splits.

        Returns list of dicts with: symbol, date, numerator, denominator
        (ratio = numerator/denominator).
        """
        rows = await self._fetch_calendar(
            "/splits-calendar", "splits", days_ahead, from_date
        )
        return [_normalize_split(r) for r in rows]

    async def fetch_ipo_calendar(
        self,
        *,
        days_ahead: int = 30,
        from_date: date | None = None,
    ) -> list[dict]:
        """Upcoming IPO events.

        Returns list of dicts with: symbol, date, company, exchange,
        priceRange, shares, marketCap.
        """
        rows = await self._fetch_calendar(
            "/ipos-calendar", "ipos", days_ahead, from_date
        )
        return [_normalize_ipo(r) for r in rows]


def _normalize_dividend(entry: dict) -> dict:
    return {
        "symbol": str(entry.get("symbol", "")).upper(),
        "date": entry.get("date", ""),
        "dividend": _safe_float(entry.get("dividend")),
        "adj_dividend": _safe_float(entry.get("adjDividend")),
        "record_date": entry.get("recordDate", ""),
        "payment_date": entry.get("paymentDate", ""),
        "declaration_date": entry.get("declarationDate", ""),
        "frequency": entry.get("frequency", ""),
        "yield": _safe_float(entry.get("yield")),
    }


def _normalize_split(entry: dict) -> dict:
    num = _safe_float(entry.get("numerator"))
    den = _safe_float(entry.get("denominator"))
    ratio = num / den if den and den != 0 else float("nan")
    return {
        "symbol": str(entry.get("symbol", "")).upper(),
        "date": entry.get("date", ""),
        "numerator": num,
        "denominator": den,
        "ratio": ratio,
    }


def _normalize_ipo(entry: dict) -> dict:
    return {
        "symbol": str(entry.get("symbol", "")).upper(),
        "date": entry.get("date", ""),
        "company": entry.get("company", ""),
        "exchange": entry.get("exchange", ""),
        "price_range": entry.get("priceRange", ""),
        "shares": _safe_float(entry.get("shares")),
        "market_cap": _safe_float(entry.get("marketCap")),
    }


def _safe_float(val) -> float:
    if val is None:
        return float("nan")
    try:
        return float(val)
    except (ValueError, TypeError):
        return float("nan")
