"""Shared FMP macro data fetcher for cross-domain use.

Fetches sector performance and market risk premium from FMP Premium API.
Consumed by both economics (sector rotation as regime signal) and
equities (sector relative strength).

Usage:
    fetcher = FMPMacroFetcher()
    sectors = fetcher.fetch_sector_performance()
    risk_premium = fetcher.fetch_market_risk_premium()
"""

from __future__ import annotations

import datetime as _dt
import logging
import os
import time
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

try:
    import httpx

    _HAS_HTTPX = True
except ImportError:
    httpx = None  # type: ignore[assignment]
    _HAS_HTTPX = False


# US market holidays (NYSE/NASDAQ). Updated annually.
_US_MARKET_HOLIDAYS_2026 = {
    _dt.date(2026, 1, 1),   # New Year's Day
    _dt.date(2026, 1, 19),  # MLK Day
    _dt.date(2026, 2, 16),  # Presidents Day
    _dt.date(2026, 4, 3),   # Good Friday
    _dt.date(2026, 5, 25),  # Memorial Day
    _dt.date(2026, 7, 3),   # Independence Day (observed)
    _dt.date(2026, 9, 7),   # Labor Day
    _dt.date(2026, 11, 26), # Thanksgiving
    _dt.date(2026, 12, 25), # Christmas
}
_US_MARKET_HOLIDAYS_2027 = {
    _dt.date(2027, 1, 1),   # New Year's Day
    _dt.date(2027, 1, 18),  # MLK Day
    _dt.date(2027, 2, 15),  # Presidents Day
    _dt.date(2027, 3, 26),  # Good Friday
    _dt.date(2027, 5, 31),  # Memorial Day
    _dt.date(2027, 7, 5),   # Independence Day (observed)
    _dt.date(2027, 9, 6),   # Labor Day
    _dt.date(2027, 11, 25), # Thanksgiving
    _dt.date(2027, 12, 24), # Christmas (observed)
}
_US_HOLIDAYS = _US_MARKET_HOLIDAYS_2026 | _US_MARKET_HOLIDAYS_2027


def _prev_trading_day(today: _dt.date) -> _dt.date:
    """Return the most recent US market trading day before *today*."""
    d = today - _dt.timedelta(days=1)
    for _ in range(10):  # Max 10 days back (covers long weekends)
        if d.weekday() < 5 and d not in _US_HOLIDAYS:
            return d
        d -= _dt.timedelta(days=1)
    return d  # Fallback


_FMP_SECTOR_URL = "https://financialmodelingprep.com/stable/sector-performance-snapshot"
_FMP_RISK_PREMIUM_URL = "https://financialmodelingprep.com/stable/market-risk-premium"

# Cache TTL: 1 hour (sector performance changes intraday)
_CACHE_TTL = 3600


class FMPMacroFetcher:
    """FMP Premium macro data fetcher (sector perf + risk premium).

    All methods return None on failure (API key missing, network error).
    """

    def __init__(self, cache_ttl: int = _CACHE_TTL) -> None:
        self._cache: dict[str, tuple[float, Any]] = {}
        self._cache_ttl = cache_ttl

    def fetch_sector_performance(self) -> dict[str, float] | None:
        """Fetch daily sector performance (11 GICS sectors).

        Returns dict like ``{"Technology": 0.012, "Healthcare": -0.003, ...}``.
        """
        cached = self._get_cache("sector_perf")
        if cached is not None:
            return cached  # type: ignore[no-any-return]

        if not _HAS_HTTPX:
            return None
        api_key = os.environ.get("FMP_API_KEY", "")
        if not api_key:
            return None

        try:
            # Endpoint requires a date param; use previous trading day
            today = _dt.date.today()
            query_date = _prev_trading_day(today)


            resp = httpx.get(
                _FMP_SECTOR_URL,
                params={"apikey": api_key, "date": query_date.isoformat()},
                timeout=10.0,
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, list):
                return None

            # Aggregate across exchanges (NASDAQ + NYSE entries per sector)
            aggregated: dict[str, list[float]] = {}
            for item in data:
                sector = item.get("sector", "")
                # New API uses averageChange; legacy used changesPercentage
                pct = item.get("averageChange") or item.get("changesPercentage")
                if sector and pct is not None:
                    try:
                        aggregated.setdefault(sector, []).append(
                            float(str(pct).rstrip("%")) / 100.0
                        )
                    except (ValueError, TypeError):
                        continue
            result: dict[str, float] = {s: float(np.mean(vs)) for s, vs in aggregated.items()}

            if result:
                self._set_cache("sector_perf", result)
            return result if result else None

        except Exception:
            logger.warning("FMP sector performance fetch failed", exc_info=True)
            return None

    def fetch_market_risk_premium(self) -> float | None:
        """Fetch current market risk premium (US equity).

        Returns the equity risk premium as a decimal (e.g. 0.05 = 5%).
        """
        cached = self._get_cache("risk_premium")
        if cached is not None:
            return cached  # type: ignore[no-any-return]

        if not _HAS_HTTPX:
            return None
        api_key = os.environ.get("FMP_API_KEY", "")
        if not api_key:
            return None

        try:
            resp = httpx.get(
                _FMP_RISK_PREMIUM_URL,
                params={"apikey": api_key},
                timeout=10.0,
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, list):
                return None

            # Find US entry
            for item in data:
                if item.get("country", "").lower() in ("united states", "us"):
                    mrp = item.get("totalEquityRiskPremium")
                    if mrp is not None:
                        val = float(mrp) / 100.0  # Convert % to decimal
                        self._set_cache("risk_premium", val)
                        return val
            return None

        except Exception:
            logger.warning("FMP market risk premium fetch failed", exc_info=True)
            return None

    def compute_sector_rotation_score(
        self,
        sectors: dict[str, float] | None,
    ) -> float | None:
        """Compute sector rotation score via Spearman rank correlation.

        Correlates sector return ranks with hawkish template ranks.
        Returns value in [-1, +1]: positive = hawkish rotation pattern.
        """
        if sectors is None or len(sectors) < 4:
            return None

        # Hawkish template: higher = more hawkish-benefiting
        # Handles both legacy ("Financials") and new ("Financial Services") names
        hawkish_weights: dict[str, float] = {
            "Energy": 1.0,
            "Financials": 0.8,
            "Financial Services": 0.8,
            "Industrials": 0.3,
            "Materials": 0.2,
            "Basic Materials": 0.2,
            "Healthcare": 0.0,
            "Consumer Defensive": -0.1,
            "Consumer Staples": -0.1,
            "Consumer Cyclical": -0.2,
            "Utilities": -0.5,
            "Real Estate": -0.7,
            "Communication Services": -0.3,
            "Technology": -0.6,
        }

        # Collect paired values for sectors present in both dicts
        returns_list: list[float] = []
        weights_list: list[float] = []
        for sector, ret in sectors.items():
            w = hawkish_weights.get(sector)
            if w is not None:
                returns_list.append(ret)
                weights_list.append(w)

        n = len(returns_list)
        if n < 4:
            return None

        # Compute Spearman rank correlation
        from scipy.stats import rankdata

        ret_ranks = rankdata(returns_list)
        wt_ranks = rankdata(weights_list)
        d = ret_ranks - wt_ranks
        rho = 1.0 - 6.0 * float(np.sum(d**2)) / (n * (n**2 - 1))
        return float(np.clip(rho, -1.0, 1.0))

    def compute_defensive_rotation(
        self,
        sectors: dict[str, float] | None,
    ) -> float | None:
        """Ratio of defensive to cyclical sector returns.

        Defensive = Utilities + Consumer Staples + Healthcare.
        Cyclical = Energy + Financials + Technology.
        Returns positive when defensive sectors outperform (risk-off).
        """
        if sectors is None:
            return None

        defensive_names = ["Utilities", "Consumer Staples", "Consumer Defensive", "Healthcare"]
        cyclical_names = ["Energy", "Financials", "Technology"]

        def _avg(names: list[str]) -> float | None:
            vals = [sectors[n] for n in names if n in sectors]
            return float(np.mean(vals)) if vals else None

        d = _avg(defensive_names)
        c = _avg(cyclical_names)
        if d is None or c is None:
            return None

        return d - c

    def compute_sector_dispersion(
        self,
        sectors: dict[str, float] | None,
    ) -> float | None:
        """Standard deviation of sector daily returns.

        High dispersion = macro uncertainty / regime transition.
        Uses data already fetched by fetch_sector_performance().
        """
        if sectors is None or len(sectors) < 4:
            return None
        vals = list(sectors.values())
        return float(np.std(vals))

    # -- Cache helpers ------------------------------------------------

    def _get_cache(self, key: str) -> Any:
        entry = self._cache.get(key)
        if entry is None:
            return None
        ts, data = entry
        if time.monotonic() - ts > self._cache_ttl:
            del self._cache[key]
            return None
        return data

    def _set_cache(self, key: str, data: Any) -> None:
        self._cache[key] = (time.monotonic(), data)
