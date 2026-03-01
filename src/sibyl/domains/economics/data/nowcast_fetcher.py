"""Nowcast data fetchers — Atlanta Fed GDPNow and Cleveland Fed CPI Nowcast.

These are free public model outputs that update roughly weekly. Most retail
Kalshi traders don't systematically consume them, so they're a source of edge.

- GDPNow: https://www.atlantafed.org/cktool/gdpnow (JSON)
- CPI Nowcast: https://www.clevelandfed.org/indicators-and-data/inflation-nowcasting

Both are cached with a configurable TTL (default 6 hours) since nowcasts
update infrequently but we want freshness at prediction time.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

try:
    import httpx

    _HAS_HTTPX = True
except ImportError:
    httpx = None  # type: ignore[assignment]
    _HAS_HTTPX = False


@dataclass(frozen=True)
class NowcastData:
    """A single nowcast reading."""

    source: str  # "gdpnow" or "cpinow"
    estimate: float  # Point estimate (GDP QoQ%, CPI YoY%)
    previous: float | None = None  # Prior estimate for computing change
    as_of_date: str = ""  # Date the nowcast was last updated
    model_version: str = ""


_GDPNOW_URL = "https://www.atlantafed.org/cktool/public/api/gdpnow"
_CPINOW_URL = "https://www.clevelandfed.org/api/inflnow/current"


class NowcastFetcher:
    """Fetches GDPNow and Cleveland Fed CPI Nowcast estimates.

    Results are cached with a configurable TTL to avoid hammering the
    Fed websites on every prediction call.

    Parameters
    ----------
    cache_ttl_seconds:
        How long to cache results (default 6 hours = 21600s).
    """

    def __init__(self, cache_ttl_seconds: int = 21600) -> None:
        self._cache_ttl = cache_ttl_seconds
        self._cache: dict[str, tuple[float, NowcastData]] = {}

    def get_gdpnow(self) -> NowcastData | None:
        """Fetch the latest Atlanta Fed GDPNow estimate.

        Returns None if the fetch fails or httpx is unavailable.
        """
        cached = self._check_cache("gdpnow")
        if cached is not None:
            return cached

        if not _HAS_HTTPX:
            return None

        try:
            resp = httpx.get(_GDPNOW_URL, timeout=10.0, follow_redirects=True)
            resp.raise_for_status()
            data = resp.json()
            result = self._parse_gdpnow(data)
            if result is not None:
                self._set_cache("gdpnow", result)
            return result
        except Exception:
            logger.warning("GDPNow fetch failed", exc_info=True)
            return None

    def get_cpinow(self) -> NowcastData | None:
        """Fetch the latest Cleveland Fed CPI Nowcast estimate.

        Returns None if the fetch fails or httpx is unavailable.
        """
        cached = self._check_cache("cpinow")
        if cached is not None:
            return cached

        if not _HAS_HTTPX:
            return None

        try:
            resp = httpx.get(_CPINOW_URL, timeout=10.0, follow_redirects=True)
            resp.raise_for_status()
            data = resp.json()
            result = self._parse_cpinow(data)
            if result is not None:
                self._set_cache("cpinow", result)
            return result
        except Exception:
            logger.warning("CPI Nowcast fetch failed", exc_info=True)
            return None

    def get_all(self) -> dict[str, NowcastData]:
        """Fetch all available nowcasts. Returns dict keyed by source."""
        results: dict[str, NowcastData] = {}
        gdp = self.get_gdpnow()
        if gdp is not None:
            results["gdpnow"] = gdp
        cpi = self.get_cpinow()
        if cpi is not None:
            results["cpinow"] = cpi
        return results

    # -- Parsing ----------------------------------------------------------

    @staticmethod
    def _parse_gdpnow(data: Any) -> NowcastData | None:
        """Parse Atlanta Fed GDPNow JSON response.

        The API returns a list of forecast snapshots. We want the latest.
        Format varies but typically contains forecast estimates.
        """
        try:
            # The GDPNow API returns forecast data — extract latest estimate.
            # Handle both list-of-dicts and nested formats.
            if isinstance(data, list) and data:
                latest = data[-1]
                estimate = float(latest.get("forecast", latest.get("estimate", 0.0)))
                previous = None
                if len(data) >= 2:
                    prev = data[-2]
                    previous = float(prev.get("forecast", prev.get("estimate", 0.0)))
                return NowcastData(
                    source="gdpnow",
                    estimate=estimate,
                    previous=previous,
                    as_of_date=str(latest.get("date", latest.get("forecastDate", ""))),
                )
            elif isinstance(data, dict):
                # Single-object response
                estimate = float(data.get("forecast", data.get("estimate", 0.0)))
                return NowcastData(
                    source="gdpnow",
                    estimate=estimate,
                    as_of_date=str(data.get("date", data.get("forecastDate", ""))),
                )
        except (KeyError, TypeError, ValueError):
            logger.warning("Failed to parse GDPNow response", exc_info=True)
        return None

    @staticmethod
    def _parse_cpinow(data: Any) -> NowcastData | None:
        """Parse Cleveland Fed inflation nowcast response."""
        try:
            if isinstance(data, dict):
                # Cleveland Fed returns nested structure with CPI forecasts
                estimate = float(
                    data.get("cpiInflation", data.get("headline", data.get("estimate", 0.0)))
                )
                return NowcastData(
                    source="cpinow",
                    estimate=estimate,
                    as_of_date=str(data.get("date", data.get("asOf", ""))),
                )
            elif isinstance(data, list) and data:
                latest = data[-1]
                estimate = float(
                    latest.get("cpiInflation", latest.get("headline", latest.get("estimate", 0.0)))
                )
                previous = None
                if len(data) >= 2:
                    prev = data[-2]
                    previous = float(
                        prev.get("cpiInflation", prev.get("headline", prev.get("estimate", 0.0)))
                    )
                return NowcastData(
                    source="cpinow",
                    estimate=estimate,
                    previous=previous,
                    as_of_date=str(latest.get("date", latest.get("asOf", ""))),
                )
        except (KeyError, TypeError, ValueError):
            logger.warning("Failed to parse CPI Nowcast response", exc_info=True)
        return None

    # -- Caching ----------------------------------------------------------

    def _check_cache(self, key: str) -> NowcastData | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        ts, data = entry
        if time.monotonic() - ts > self._cache_ttl:
            del self._cache[key]
            return None
        return data

    def _set_cache(self, key: str, data: NowcastData) -> None:
        self._cache[key] = (time.monotonic(), data)

    def clear_cache(self) -> None:
        """Clear all cached nowcast data."""
        self._cache.clear()
