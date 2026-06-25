"""Fetch earnings data from Financial Modeling Prep (FMP) API.

Requires ``FMP_API_KEY`` env var.

Usage:
    fetcher = EarningsFetcher()
    history = await fetcher.fetch_earnings_history("AAPL")
    signals = EarningsFetcher.compute_earnings_signals(history)
    event_signals = EarningsFetcher.compute_earnings_event_signals(history, prices_df, as_of)
"""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta

import httpx
import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"


def naive_dates(df: pd.DataFrame, col: str = "date") -> pd.DataFrame:
    """Return a copy of ``df`` with ``col`` coerced to tz-NAIVE datetime.

    ``EquityDataStore._load_df`` loads every date column as tz-AWARE UTC, but the
    earnings-event producer compares dates across the earnings + price frames and
    the ``as_of`` scalar. The live score paths must normalize all of them to a
    single tz flavor or a naive-vs-aware comparison raises (silently NaN-ing the
    features). Stripping to naive (UTC wall time) preserves ordering, so the
    feature *values* are identical to the tz-aware train path. Idempotent on
    already-naive frames.
    """
    out = df.copy()
    s = pd.to_datetime(out[col])
    out[col] = s.dt.tz_localize(None) if s.dt.tz is not None else s
    return out


def naive_ts(value: object) -> pd.Timestamp:
    """Coerce any datetime-like to a tz-NAIVE, day-granularity pandas Timestamp."""
    ts = pd.Timestamp(value)  # type: ignore[arg-type]
    ts = ts.tz_localize(None) if ts.tzinfo is not None else ts
    return ts.normalize()


class EarningsFetcher:
    """Fetch earnings data from FMP."""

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

    async def fetch_earnings_history(
        self,
        ticker: str,
        limit: int = 8,
    ) -> list[dict]:
        """Fetch historical earnings (actual vs estimated).

        Args:
            ticker: Stock ticker symbol.
            limit: Number of quarters to fetch.

        Returns:
            List of dicts with keys: date, eps_estimated, eps_actual,
            surprise_pct, revenue_estimated, revenue_actual.
            Most recent first.
        """
        key = self._require_key()
        ticker = ticker.upper()

        try:
            resp = await self._client.get(
                "/earnings",
                params={"symbol": ticker, "limit": str(limit), "apikey": key},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("FMP earnings history fetch failed for %s: %s", ticker, exc)
            return []

        if not isinstance(data, list):
            return []

        results = []
        for entry in data:
            eps_est = entry.get("epsEstimated")
            eps_act = entry.get("epsActual")
            rev_est = entry.get("revenueEstimated")
            rev_act = entry.get("revenueActual")

            # Compute surprise percentage.
            surprise_pct = 0.0
            if eps_est and eps_est != 0:
                try:
                    surprise_pct = ((eps_act or 0) - eps_est) / abs(eps_est) * 100
                except (TypeError, ZeroDivisionError):
                    surprise_pct = 0.0

            results.append(
                {
                    "date": entry.get("date", ""),
                    "eps_estimated": eps_est,
                    "eps_actual": eps_act,
                    "surprise_pct": surprise_pct,
                    "revenue_estimated": rev_est,
                    "revenue_actual": rev_act,
                }
            )

        logger.info("Fetched %d earnings records for %s", len(results), ticker)
        return results

    async def fetch_earnings_calendar(
        self,
        days_ahead: int = 30,
    ) -> list[dict]:
        """Fetch upcoming earnings dates for all companies.

        Args:
            days_ahead: Number of days to look ahead.

        Returns:
            List of dicts with keys: date, symbol, eps_estimated,
            revenue_estimated.
        """
        key = self._require_key()
        today = date.today()
        end = today + timedelta(days=days_ahead)

        try:
            resp = await self._client.get(
                "/earnings-calendar",
                params={
                    "from": today.isoformat(),
                    "to": end.isoformat(),
                    "apikey": key,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("FMP earnings calendar fetch failed: %s", exc)
            return []

        if not isinstance(data, list):
            return []

        results = []
        for entry in data:
            results.append(
                {
                    "date": entry.get("date", ""),
                    "symbol": entry.get("symbol", ""),
                    "eps_estimated": entry.get("epsEstimated"),
                    "revenue_estimated": entry.get("revenueEstimated"),
                }
            )

        logger.info(
            "Fetched %d upcoming earnings events (%s to %s)",
            len(results),
            today,
            end,
        )
        return results

    @staticmethod
    def compute_earnings_signals(history: list[dict]) -> dict:
        """Compute aggregate earnings signals from historical data.

        Args:
            history: List of earnings dicts from fetch_earnings_history().

        Returns:
            Dict with keys:
                avg_surprise_pct: Mean EPS surprise percentage.
                surprise_streak: Consecutive beats (positive = beats,
                                 negative = misses).
                revenue_beat_rate: Fraction of quarters beating revenue est.
                last_surprise_magnitude: Absolute surprise % of most recent.
        """
        if not history:
            return {
                "avg_surprise_pct": 0.0,
                "surprise_streak": 0,
                "revenue_beat_rate": 0.0,
                "last_surprise_magnitude": 0.0,
            }

        surprises = []
        revenue_beats = 0
        revenue_total = 0

        for entry in history:
            sp = entry.get("surprise_pct", 0.0)
            if sp is not None:
                surprises.append(sp)

            rev_est = entry.get("revenue_estimated")
            rev_act = entry.get("revenue_actual")
            if rev_est is not None and rev_act is not None:
                revenue_total += 1
                if rev_act > rev_est:
                    revenue_beats += 1

        avg_surprise = sum(surprises) / len(surprises) if surprises else 0.0

        # Compute streak: count consecutive positive (beat) or negative (miss)
        # from most recent.
        streak = 0
        if surprises:
            direction = 1 if surprises[0] >= 0 else -1
            for sp in surprises:
                if (sp >= 0 and direction > 0) or (sp < 0 and direction < 0):
                    streak += direction
                else:
                    break

        revenue_beat_rate = revenue_beats / revenue_total if revenue_total > 0 else 0.0
        last_magnitude = abs(surprises[0]) if surprises else 0.0

        return {
            "avg_surprise_pct": avg_surprise,
            "surprise_streak": streak,
            "revenue_beat_rate": revenue_beat_rate,
            "last_surprise_magnitude": last_magnitude,
        }

    @staticmethod
    def compute_earnings_event_signals(
        history: list[dict],
        prices: pd.DataFrame,
        as_of: date | pd.Timestamp | None = None,
    ) -> dict[str, float]:
        """Compute event-driven earnings features using prices around earnings dates.

        Args:
            history: Earnings records (most-recent first) with 'date' and 'surprise_pct'.
            prices: OHLCV DataFrame with 'date' and 'close' columns.
            as_of: Point-in-time date for computing days_since_earnings.

        Returns:
            Dict with keys: days_since_earnings, earnings_drift_5d,
            earnings_drift_20d, surprise_vs_history.
        """
        nan = float("nan")
        defaults = {
            "days_since_earnings": nan,
            "earnings_drift_5d": nan,
            "earnings_drift_20d": nan,
            "surprise_vs_history": nan,
        }

        if not history or prices.empty:
            return defaults

        # Build date-indexed close series
        p = prices.copy()
        p["date"] = pd.to_datetime(p["date"])
        p = p.sort_values("date").set_index("date")["close"]

        # Parse earnings dates
        earn_dates = []
        for e in history:
            d = e.get("date")
            if d:
                try:
                    earn_dates.append(pd.Timestamp(d))
                except (ValueError, TypeError):
                    continue
        if not earn_dates:
            return defaults

        earn_dates.sort(reverse=True)  # most recent first
        last_earn = earn_dates[0]

        out = dict(defaults)

        # days_since_earnings: count trading days between last earnings and as_of
        if as_of is not None:
            as_of_ts = pd.Timestamp(as_of)
            trading_days = p.index[(p.index > last_earn) & (p.index <= as_of_ts)]
            out["days_since_earnings"] = float(len(trading_days))

        # earnings_drift_Nd: N-day return after the most recent earnings date
        post_prices = p[p.index >= last_earn]
        if len(post_prices) >= 2:
            base_price = post_prices.iloc[0]
            if len(post_prices) > 5:
                out["earnings_drift_5d"] = float(post_prices.iloc[5] / base_price - 1.0)
            if len(post_prices) > 20:
                out["earnings_drift_20d"] = float(post_prices.iloc[20] / base_price - 1.0)

        # surprise_vs_history: z-score of latest surprise vs trailing quarters
        surprises = [
            e.get("surprise_pct", 0.0) for e in history if e.get("surprise_pct") is not None
        ]
        if len(surprises) >= 2:
            latest = surprises[0]
            trailing = surprises[1:]
            trail_mean = float(np.mean(trailing))
            trail_std = float(np.std(trailing, ddof=1)) if len(trailing) > 1 else 1.0
            if trail_std > 0:
                out["surprise_vs_history"] = (latest - trail_mean) / trail_std

        return out
