"""Nowcast data fetchers — Atlanta Fed GDPNow and Cleveland Fed CPI Nowcast.

These are free public model outputs that update roughly weekly. Most retail
Kalshi traders don't systematically consume them, so they're a source of edge.

- GDPNow: https://www.atlantafed.org/rss/GDPNow (RSS/XML — the old
  /cktool/public/api/gdpnow JSON API now 404s; 2026-06-04)
- CPI Nowcast: https://www.clevelandfed.org/-/media/files/webcharts/inflationnowcasting/nowcast_year.json
  (the old /api/inflnow/current now 404s; the webchart JSON is Akamai
  bot-protected → requires a browser User-Agent; 2026-06-04)

Both are cached with a configurable TTL (default 6 hours) since nowcasts
update infrequently but we want freshness at prediction time.
"""

from __future__ import annotations

import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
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
    # Required for a monthly adapter; the existing yearly endpoint stays untyped
    # for KXCPI and continues to serve the annual CPI consumers.
    target_contract: str = ""
    reference_year: int | None = None
    reference_month: int | None = None
    observed_at: datetime | None = None


# GDPNow moved off the old JSON API to an RSS feed (XML, regex-parsed).
_GDPNOW_URL = "https://www.atlantafed.org/rss/GDPNow"
# Cleveland Fed inflation-nowcasting webchart JSON (YoY%). nowcast_month.json /
# nowcast_quarter.json are the MoM / quarterly-annualized companions.
_CPINOW_URL = (
    "https://www.clevelandfed.org/-/media/files/webcharts/"
    "inflationnowcasting/nowcast_year.json?sc_lang=en"
)
# Both Fed CDNs (Atlanta=Sitecore/Akamai, Cleveland=Akamai) 403/blackhole the
# default httpx UA — send a browser UA.
_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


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
            resp = httpx.get(
                _GDPNOW_URL,
                timeout=10.0,
                follow_redirects=True,
                headers={"User-Agent": _BROWSER_UA},
            )
            resp.raise_for_status()
            # RSS feed → XML text, NOT JSON.
            result = self._parse_gdpnow(resp.text)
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
            # Akamai-protected webchart JSON: needs a browser UA; ~7MB file so
            # a generous timeout (the 6h cache means we fetch rarely).
            resp = httpx.get(
                _CPINOW_URL,
                timeout=30.0,
                follow_redirects=True,
                headers={"User-Agent": _BROWSER_UA},
            )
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

    # Atlanta Fed RSS phrasing: "...is 3.8 percent on May 28, down from 4.3
    # percent on May 21." (stable wording for years). Allows a leading "-"
    # since GDPNow can nowcast negative growth.
    _GDPNOW_RE = re.compile(r"is\s+(-?\d+(?:\.\d+)?)\s*percent\s+on\s+([A-Z][a-z]+\s+\d{1,2})")
    _GDPNOW_PREV_RE = re.compile(r"from\s+(-?\d+(?:\.\d+)?)\s*percent\s+on")

    @staticmethod
    def _parse_gdpnow(text: Any) -> NowcastData | None:
        """Parse the Atlanta Fed GDPNow RSS feed (XML).

        The latest estimate, prior estimate, and as-of date live in the first
        <item>'s free-text <description>; we regex them out. Fail-soft → None.
        """
        if not isinstance(text, str):
            return None
        try:
            root = ET.fromstring(text)
            items = root.findall(".//item")
            if not items:
                logger.warning("GDPNow: no <item> in RSS feed")
                return None
            latest = items[0]
            desc = (latest.findtext("description") or "").strip()
            m = NowcastFetcher._GDPNOW_RE.search(desc)
            if not m:
                logger.warning("GDPNow: estimate regex did not match RSS description")
                return None
            estimate = float(m.group(1))

            previous: float | None = None
            mp = NowcastFetcher._GDPNOW_PREV_RE.search(desc)
            if mp:
                previous = float(mp.group(1))
            elif len(items) >= 2:
                desc2 = items[1].findtext("description") or ""
                mp2 = NowcastFetcher._GDPNOW_RE.search(desc2)
                if mp2:
                    previous = float(mp2.group(1))

            # Prefer the RFC-822 pubDate → ISO; fall back to the in-text date.
            as_of = m.group(2)
            pub = (latest.findtext("pubDate") or "").strip()
            if pub:
                try:
                    as_of = parsedate_to_datetime(pub).date().isoformat()
                except (TypeError, ValueError):
                    pass
            return NowcastData(
                source="gdpnow",
                estimate=estimate,
                previous=previous,
                as_of_date=as_of,
            )
        except (ET.ParseError, ValueError, TypeError):
            logger.warning("Failed to parse GDPNow RSS", exc_info=True)
            return None

    @staticmethod
    def _parse_cpinow(data: Any) -> NowcastData | None:
        """Parse the Cleveland Fed inflation-nowcasting webchart JSON.

        Shape: a JSON array of per-target-month chart objects (oldest first).
        The last element is the current target month; its ``dataset`` holds
        series ("CPI Inflation", "Core CPI Inflation", "PCE Inflation", ...),
        each a per-business-day array of {value: "<str>", ...}. We take the
        last non-empty value of "CPI Inflation" as the headline YoY nowcast.
        """
        try:
            if not isinstance(data, list) or not data:
                logger.warning("CPI Nowcast: expected non-empty JSON array")
                return None
            latest = data[-1]  # current target month
            as_of = str(latest.get("chart", {}).get("_comment", "")).split(" ")[0]

            def _series_values(name: str) -> list[float]:
                for s in latest.get("dataset", []):
                    if s.get("seriesname") == name:
                        out: list[float] = []
                        for p in s.get("data", []):
                            v = p.get("value")
                            if v not in (None, ""):
                                try:
                                    out.append(float(v))
                                except (TypeError, ValueError):
                                    continue
                        return out
                return []

            cpi = _series_values("CPI Inflation")
            if not cpi:
                logger.warning("CPI Nowcast: no non-empty 'CPI Inflation' series values")
                return None
            estimate = round(cpi[-1], 3)
            previous = round(cpi[-2], 3) if len(cpi) >= 2 else None
            return NowcastData(
                source="cpinow",
                estimate=estimate,
                previous=previous,
                as_of_date=as_of,
                model_version="clev_nowcast_year",
            )
        except (KeyError, TypeError, ValueError, IndexError):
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
