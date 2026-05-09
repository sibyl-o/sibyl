"""Fetch upcoming earnings calendar from Finnhub.

Endpoint: GET /calendar/earnings?from=YYYY-MM-DD&to=YYYY-MM-DD

Two complementary uses inside Sibyl:

- forward awareness: pre-stage Festina recommendations and pause
  flow-driven signals on names with earnings in the gate window
  (intraday vol blows out 24-48h pre-print; pre-event positioning
  ≠ same-day positioning)
- watchlist signal: BMO vs AMC routing, est-EPS rank, est-revenue
  growth — all are tradable cross-section features

Free tier: 60 calls/min. Endpoint covers ALL listed names per request,
so a single weekly call returns the whole earnings calendar for the
window — no per-ticker fan-out needed.

Usage:
    fetcher = FinnhubEarningsCalendarFetcher()
    rows = await fetcher.fetch_calendar(days_ahead=14)
    by_ticker = FinnhubEarningsCalendarFetcher.index_by_ticker(rows)
    sig = FinnhubEarningsCalendarFetcher.compute_signals(by_ticker.get("AAPL", []))
"""

from __future__ import annotations

import logging
import math
import os
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta

import httpx

logger = logging.getLogger(__name__)

FINNHUB_BASE = "https://finnhub.io/api/v1"

NAN = float("nan")


class FinnhubEarningsCalendarFetcher:
    def __init__(
        self,
        api_key: str = "",
        base_url: str = FINNHUB_BASE,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("FINNHUB_API_KEY", "")
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout)
        self._tier_locked = False

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_calendar(
        self,
        *,
        days_ahead: int = 14,
        from_date: date | None = None,
    ) -> list[dict]:
        """Fetch the earnings calendar for [from_date, from_date + days_ahead].

        Returns rows with normalized keys: symbol, date, hour ("bmo"/"amc"/""),
        eps_estimate, eps_actual, revenue_estimate, revenue_actual, year, quarter.
        """
        if self._tier_locked or not self._api_key:
            if not self._api_key:
                logger.warning(
                    "FINNHUB_API_KEY missing — earnings calendar unavailable",
                )
            return []

        start = from_date or datetime.now(UTC).date()
        end = start + timedelta(days=days_ahead)

        try:
            resp = await self._client.get(
                "/calendar/earnings",
                params={
                    "from": start.isoformat(),
                    "to": end.isoformat(),
                    "token": self._api_key,
                },
            )
            if resp.status_code in (401, 403):
                self._tier_locked = True
                logger.warning(
                    "Finnhub /calendar/earnings returned %d — locking endpoint "
                    "for this process",
                    resp.status_code,
                )
                return []
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Finnhub earnings calendar fetch failed: %s", exc)
            return []

        if not isinstance(data, dict):
            return []
        raw = data.get("earningsCalendar") or []
        if not isinstance(raw, list):
            return []

        return [_normalize(entry) for entry in raw]

    @staticmethod
    def index_by_ticker(rows: list[dict]) -> dict[str, list[dict]]:
        """Group calendar rows by ticker — most callers want per-name lookup."""
        out: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            sym = r.get("symbol", "")
            if sym:
                out[sym].append(r)
        return dict(out)

    @staticmethod
    def compute_signals(
        ticker_rows: list[dict],
        *,
        as_of: date | None = None,
    ) -> dict[str, float]:
        """Compute 5 forward-looking earnings features for a single ticker.

        Features:
            finnhub_earn_days_until_next: Trading-day count to next print
                (NaN if no print in the calendar window).
            finnhub_earn_eps_estimate: Most-imminent EPS estimate.
            finnhub_earn_revenue_estimate: Most-imminent revenue estimate.
            finnhub_earn_is_bmo: 1 if BMO, 0 if AMC, 0.5 unknown.
            finnhub_earn_in_window_count: Count of prints inside the window
                (rare double-print quarters get flagged).
        """
        keys = [
            "finnhub_earn_days_until_next",
            "finnhub_earn_eps_estimate",
            "finnhub_earn_revenue_estimate",
            "finnhub_earn_is_bmo",
            "finnhub_earn_in_window_count",
        ]
        out: dict[str, float] = dict.fromkeys(keys, NAN)
        if not ticker_rows:
            return out

        today = as_of or datetime.now(UTC).date()

        upcoming: list[dict] = []
        for r in ticker_rows:
            d = _parse_iso(r.get("date", ""))
            if d and d >= today:
                upcoming.append({**r, "_date": d})

        out["finnhub_earn_in_window_count"] = float(len(upcoming))
        if not upcoming:
            return out

        upcoming.sort(key=lambda r: r["_date"])
        nxt = upcoming[0]
        out["finnhub_earn_days_until_next"] = float((nxt["_date"] - today).days)
        out["finnhub_earn_eps_estimate"] = nxt["eps_estimate"]
        out["finnhub_earn_revenue_estimate"] = nxt["revenue_estimate"]

        hour = (nxt.get("hour") or "").lower()
        if hour == "bmo":
            out["finnhub_earn_is_bmo"] = 1.0
        elif hour == "amc":
            out["finnhub_earn_is_bmo"] = 0.0
        else:
            out["finnhub_earn_is_bmo"] = 0.5
        return out


def _normalize(entry: dict) -> dict:
    return {
        "symbol": str(entry.get("symbol", "")).upper(),
        "date": entry.get("date", ""),
        "hour": str(entry.get("hour", "")).lower(),
        "eps_estimate": _safe_float(entry.get("epsEstimate")),
        "eps_actual": _safe_float(entry.get("epsActual")),
        "revenue_estimate": _safe_float(entry.get("revenueEstimate")),
        "revenue_actual": _safe_float(entry.get("revenueActual")),
        "year": _safe_int(entry.get("year")),
        "quarter": _safe_int(entry.get("quarter")),
    }


def _safe_float(val) -> float:
    if val is None:
        return NAN
    try:
        f = float(val)
        return f if not math.isnan(f) else NAN
    except (ValueError, TypeError):
        return NAN


def _safe_int(val) -> int:
    if val is None:
        return 0
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return 0


def _parse_iso(s: str):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None
