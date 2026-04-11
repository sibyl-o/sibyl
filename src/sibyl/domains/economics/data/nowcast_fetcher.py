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
                raw = latest.get("forecast", latest.get("estimate"))
                if raw is None:
                    logger.warning("GDPNow: no forecast/estimate field in response")
                    return None
                estimate = float(raw)
                previous = None
                if len(data) >= 2:
                    prev = data[-2]
                    prev_raw = prev.get("forecast", prev.get("estimate"))
                    if prev_raw is not None:
                        previous = float(prev_raw)
                return NowcastData(
                    source="gdpnow",
                    estimate=estimate,
                    previous=previous,
                    as_of_date=str(latest.get("date", latest.get("forecastDate", ""))),
                )
            elif isinstance(data, dict):
                # Single-object response
                raw = data.get("forecast", data.get("estimate"))
                if raw is None:
                    logger.warning("GDPNow: no forecast/estimate field in response")
                    return None
                estimate = float(raw)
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
                    data.get("cpiInflation", data.get("headline", data.get("estimate", 0.0))) or 0.0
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

    # -- FRED-based fallbacks -------------------------------------------------
    # The Atlanta Fed GDPNow and Cleveland Fed CPI Nowcast APIs have been
    # unreliable since ~2025. These fallbacks derive equivalent signals from
    # locally-available FRED parquet data.

    def get_gdpnow_from_fred(
        self,
        macro: dict | None,
    ) -> NowcastData | None:
        """Derive a GDP momentum proxy from FRED data.

        Uses a weighted combination of:
        - Industrial Production: Manufacturing (IPMAN) month-over-month change
        - Initial Claims (ICSA) 4-week trend (inverted — rising claims = weaker GDP)
        - Yield curve (DGS10 − DGS2) as recession/growth signal

        This isn't as accurate as the Atlanta Fed's full factor model, but
        captures the major forces and is always available.
        """
        if macro is None:
            return None

        try:
            components: list[float] = []
            weights: list[float] = []

            # IPMAN: industrial production momentum
            ipman_df = macro.get("IPMAN")
            if ipman_df is not None and len(ipman_df) >= 3:
                vals = ipman_df["value"].dropna().values.astype(float)
                if len(vals) >= 3:
                    # MoM change, annualized as rough GDP contribution
                    mom = (vals[-1] / vals[-2] - 1.0) * 12 * 100
                    components.append(mom * 0.3)  # IP is ~30% of GDP proxy
                    weights.append(0.4)

            # ICSA: initial claims trend (inverted)
            icsa_df = macro.get("ICSA")
            if icsa_df is not None and len(icsa_df) >= 8:
                vals = icsa_df["value"].dropna().values.astype(float)
                if len(vals) >= 8:
                    recent_avg = float(vals[-4:].mean())
                    prior_avg = float(vals[-8:-4].mean())
                    if prior_avg > 0:
                        # Rising claims → negative GDP signal
                        claims_signal = -(recent_avg / prior_avg - 1.0) * 100
                        components.append(claims_signal)
                        weights.append(0.3)

            # Yield curve level
            dgs10 = macro.get("DGS10")
            dgs2 = macro.get("DGS2")
            if dgs10 is not None and dgs2 is not None:
                y10_vals = dgs10["value"].dropna().values.astype(float)
                y2_vals = dgs2["value"].dropna().values.astype(float)
                if len(y10_vals) > 0 and len(y2_vals) > 0:
                    curve = float(y10_vals[-1] - y2_vals[-1])
                    # Positive curve → growth; deeply negative → recession
                    components.append(curve * 0.8)
                    weights.append(0.3)

            if not components:
                return None

            # Weighted estimate
            total_w = sum(weights)
            estimate = sum(c * w for c, w in zip(components, weights)) / total_w
            # Anchor around 2% baseline
            estimate = 2.0 + estimate

            result = NowcastData(
                source="gdpnow_fred_proxy",
                estimate=round(estimate, 2),
                as_of_date="fred_derived",
            )
            self._set_cache("gdpnow", result)
            return result
        except Exception:
            logger.warning("FRED GDP nowcast proxy failed", exc_info=True)
            return None

    def get_cpinow_from_fred(
        self,
        macro: dict | None,
    ) -> NowcastData | None:
        """Derive a CPI nowcast from FRED CPIAUCSL data.

        Uses the formula:
            cpinow ≈ prior_cpi_yoy + 0.5 × (cpi_3m_annualized − cpi_12m_annualized)

        The 3m-12m spread captures acceleration/deceleration in inflation,
        and the 0.5 dampening prevents overshooting.
        """
        if macro is None:
            return None

        try:
            cpi_df = macro.get("CPIAUCSL")
            if cpi_df is None or len(cpi_df) < 13:
                return None

            vals = cpi_df["value"].dropna().values.astype(float)
            if len(vals) < 13:
                return None

            # 12-month YoY
            cpi_now = float(vals[-1])
            cpi_12m_ago = float(vals[-13]) if len(vals) >= 13 else cpi_now
            if cpi_12m_ago <= 0:
                return None
            cpi_yoy = (cpi_now / cpi_12m_ago - 1.0) * 100.0

            # 3-month annualized
            if len(vals) >= 4:
                cpi_3m_ago = float(vals[-4])
                if cpi_3m_ago > 0:
                    cpi_3m_ann = ((cpi_now / cpi_3m_ago) ** 4 - 1.0) * 100.0
                else:
                    cpi_3m_ann = cpi_yoy
            else:
                cpi_3m_ann = cpi_yoy

            # Nowcast = prior YoY + half of the 3m-12m acceleration
            estimate = cpi_yoy + 0.5 * (cpi_3m_ann - cpi_yoy)

            result = NowcastData(
                source="cpinow_fred_proxy",
                estimate=round(estimate, 2),
                previous=round(cpi_yoy, 2),
                as_of_date="fred_derived",
            )
            self._set_cache("cpinow", result)
            return result
        except Exception:
            logger.warning("FRED CPI nowcast proxy failed", exc_info=True)
            return None

    def get_all_with_fallback(
        self,
        macro: dict | None = None,
    ) -> dict[str, NowcastData]:
        """Fetch all nowcasts, falling back to FRED proxies if APIs fail."""
        results = self.get_all()

        # Fill in FRED fallbacks for missing sources
        if "gdpnow" not in results and macro is not None:
            gdp = self.get_gdpnow_from_fred(macro)
            if gdp is not None:
                results["gdpnow"] = gdp

        if "cpinow" not in results and macro is not None:
            cpi = self.get_cpinow_from_fred(macro)
            if cpi is not None:
                results["cpinow"] = cpi

        return results
