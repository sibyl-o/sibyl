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

import logging
import os
import time
from typing import Any

logger = logging.getLogger(__name__)

try:
    import httpx

    _HAS_HTTPX = True
except ImportError:
    httpx = None  # type: ignore[assignment]
    _HAS_HTTPX = False


_FMP_SECTOR_URL = "https://financialmodelingprep.com/stable/sector-performance"
_FMP_RISK_PREMIUM_URL = (
    "https://financialmodelingprep.com/stable/market-risk-premium"
)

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
            resp = httpx.get(
                _FMP_SECTOR_URL,
                params={"apikey": api_key},
                timeout=10.0,
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, list):
                return None

            result: dict[str, float] = {}
            for item in data:
                sector = item.get("sector", "")
                pct = item.get("changesPercentage")
                if sector and pct is not None:
                    # FMP returns percentage strings like "1.23%"
                    try:
                        val = float(str(pct).rstrip("%")) / 100.0
                        result[sector] = val
                    except (ValueError, TypeError):
                        continue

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
        self, sectors: dict[str, float] | None,
    ) -> float | None:
        """Compute sector rotation score from sector performance.

        Hawkish template: Energy/Financials outperform, Tech/REIT underperform.
        Returns correlation with hawkish template (-1 to +1).
        """
        if sectors is None or len(sectors) < 4:
            return None

        # Hawkish/dovish sector weights (positive = benefits from hawkish)
        hawkish_weights: dict[str, float] = {
            "Energy": 1.0,
            "Financials": 0.8,
            "Industrials": 0.3,
            "Materials": 0.2,
            "Healthcare": 0.0,
            "Consumer Defensive": -0.1,
            "Consumer Staples": -0.1,
            "Utilities": -0.5,
            "Real Estate": -0.7,
            "Communication Services": -0.3,
            "Technology": -0.6,
        }

        numerator = 0.0
        count = 0
        for sector, ret in sectors.items():
            w = hawkish_weights.get(sector)
            if w is not None:
                numerator += w * ret
                count += 1

        return numerator / max(count, 1)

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
