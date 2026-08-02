"""Multi-source weather forecast aggregator (WX1 substrate, PR-1).

Fans out parallel forecast fetches across four free-tier sources, then
equal-weight-blends the daily-high / daily-low temperatures across whichever
sources succeed. The output is the `MultiSourceEnsemble` dataclass — a
JSON-serializable summary an IPC writer publishes to
`/tmp/sibyl-dx/weather_ensemble.json` for the OCaml + Python consumers.

Sources (all free):
- **GFS** via Open-Meteo `OpenMeteoFetcher` (already in tree)
- **ECMWF IFS** via Open-Meteo `ECMWFFetcher` (already in tree)
- **NDFD** via NWS `gridpoints/{office}/{x},{y}/forecast` — same `api.weather.gov`
  base the `NWSFetcher` already uses for settlement observations
- **NAM** via Open-Meteo `models=ncep_nam_conus` — same pattern as the
  existing `HRRRFetcher` (`models=ncep_hrrr_conus`)

Substrate equal-weight blend is intentionally simple — the learned per-city
per-source weights are PR-2 once enough training data accumulates from the
IPC artifact + matched NWS observations.

The original 2026-05-22 scoping doc deferred WX1 as an "operator cost
decision" (paid ECMWF/NAM/NDFD subscriptions). That framing was wrong —
every source above is free-tier.

Usage:
    aggregator = MultiSourceEnsembleAggregator()
    ensemble = await aggregator.fetch("SEA", "2026-05-25")
    print(ensemble.ensemble_mean_high_f, ensemble.n_sources_available)
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from sibyl.domains.weather.data.ecmwf_fetcher import ECMWFFetcher
from sibyl.domains.weather.data.openmeteo_fetcher import (
    CITY_COORDS,
    ForecastData,
    OpenMeteoFetcher,
    _parse_daily_response,
    request_timezone,
)

logger = logging.getLogger(__name__)

NWS_BASE = "https://api.weather.gov"
NAM_BASE = "https://api.open-meteo.com/v1/forecast"

# Same daily-variable subset HRRR uses — NAM's variable set is a close match.
_NAM_DAILY_VARS = ",".join(
    [
        "temperature_2m_max",
        "temperature_2m_min",
        "wind_speed_10m_max",
        "precipitation_sum",
        "snowfall_sum",
    ]
)

# NDFD is US-only; matches the HRRR support list. Cities outside the CONUS
# silently report `n_sources_available - 1` rather than failing the run.
_US_CITIES = {
    "ATL",
    "BOS",
    "CHI",
    "DCA",
    "DEN",
    "DFW",
    "DTW",
    "LAX",
    "MIA",
    "MSP",
    "NYC",
    "PHX",
    "SEA",
    "SFO",
    "STL",
}


@dataclass
class SourceForecast:
    """Per-source forecast snapshot. None fields = source missing this value."""

    high_f: float | None = None
    low_f: float | None = None
    precip_in: float | None = None
    error: str | None = None  # populated on fetch failure for ops visibility


@dataclass
class MultiSourceEnsemble:
    """Equal-weight blend of free-tier forecast sources for one (city, date).

    The downstream `WeatherPredictionModel.predict_full(..., ensemble_forecast=...)`
    extension consumes `ensemble_mean_high_f` / `ensemble_mean_low_f` as the
    forecast input; the per-source dict is preserved for forensic analysis
    + the learned-combiner training data PR-2 will produce.
    """

    city: str
    target_date: str
    as_of: str
    sources: dict[str, SourceForecast] = field(default_factory=dict)
    ensemble_mean_high_f: float | None = None
    ensemble_mean_low_f: float | None = None
    ensemble_std_high_f: float | None = None
    ensemble_std_low_f: float | None = None
    n_sources_available: int = 0

    def to_json(self) -> dict[str, Any]:
        """JSON-serializable shape for the IPC writer."""
        payload = asdict(self)
        # asdict recurses, so sources values are already nested dicts.
        return payload


def _mean_std(values: list[float]) -> tuple[float | None, float | None]:
    """Population mean + std over non-None values; (None, None) if empty."""
    if not values:
        return None, None
    mean = sum(values) / len(values)
    if len(values) == 1:
        return mean, 0.0
    var = sum((v - mean) ** 2 for v in values) / len(values)
    return mean, math.sqrt(var)


def _to_source(forecast: ForecastData) -> SourceForecast:
    """Project a ForecastData onto our slimmer per-source schema.

    GFS / ECMWF fetchers swallow HTTP errors internally and return an empty
    `ForecastData(city=..., target_date=..., forecast_high_f=None, ...)`. The
    aggregator can't see the underlying exception, but it CAN detect the
    empty-payload signature and surface a synthetic error tag — otherwise
    the source silently degrades `n_sources_available` with no breadcrumb
    for the operator dashboard.
    """
    high = forecast.forecast_high_f
    low = forecast.forecast_low_f
    error: str | None = None
    if high is None and low is None:
        error = "no forecast data (upstream fetcher returned empty)"
    return SourceForecast(
        high_f=high,
        low_f=low,
        precip_in=forecast.precip_sum_in,
        error=error,
    )


class MultiSourceEnsembleAggregator:
    """Fan out 4 fetches in parallel, equal-weight blend the survivors.

    Composes existing fetchers for GFS + ECMWF (already cached locally) and
    pulls NDFD + NAM inline via httpx. Each per-source fetch is wrapped so
    one source's rate-limit / 5xx / connect-error doesn't take down the
    others — `n_sources_available` reflects only survivors.
    """

    def __init__(
        self,
        *,
        timeout: float = 20.0,
        gfs_fetcher: OpenMeteoFetcher | None = None,
        ecmwf_fetcher: ECMWFFetcher | None = None,
        nws_user_agent: str = "(sibyl, contact@example.com)",
    ) -> None:
        self._gfs = gfs_fetcher or OpenMeteoFetcher()
        self._ecmwf = ecmwf_fetcher or ECMWFFetcher()
        transport = httpx.AsyncHTTPTransport(retries=3)
        self._direct = httpx.AsyncClient(timeout=timeout, transport=transport)
        self._nws_user_agent = nws_user_agent

    async def close(self) -> None:
        await self._gfs.close()
        await self._ecmwf.close()
        await self._direct.aclose()

    async def _fetch_gfs(self, city: str, target_date: str) -> SourceForecast:
        try:
            f = await self._gfs.fetch_forecast(city, target_date)
            return _to_source(f)
        except Exception as exc:  # noqa: BLE001 — per-source isolation
            logger.warning("GFS fetch failed for %s/%s: %s", city, target_date, exc)
            return SourceForecast(error=f"{type(exc).__name__}: {exc}")

    async def _fetch_ecmwf(self, city: str, target_date: str) -> SourceForecast:
        try:
            f = await self._ecmwf.fetch_forecast(city, target_date)
            return _to_source(f)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ECMWF fetch failed for %s/%s: %s", city, target_date, exc)
            return SourceForecast(error=f"{type(exc).__name__}: {exc}")

    async def _fetch_nam(self, city: str, target_date: str) -> SourceForecast:
        """NAM via Open-Meteo `models=ncep_nam_conus` — US CONUS only."""
        if city.upper() not in _US_CITIES:
            return SourceForecast(error="non-CONUS — NAM unavailable")
        coords = CITY_COORDS.get(city.upper())
        if coords is None:
            return SourceForecast(error=f"unknown city {city}")
        lat, lon = coords
        try:
            resp = await self._direct.get(
                NAM_BASE,
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "daily": _NAM_DAILY_VARS,
                    "models": "ncep_nam_conus",
                    "temperature_unit": "fahrenheit",
                    "wind_speed_unit": "mph",
                    "precipitation_unit": "inch",
                    "start_date": target_date,
                    "end_date": target_date,
                    "timezone": request_timezone(city),
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("NAM fetch failed for %s/%s: %s", city, target_date, exc)
            return SourceForecast(error=f"{type(exc).__name__}: {exc}")
        parsed = _parse_daily_response(city, target_date, data)
        return _to_source(parsed)

    async def _fetch_ndfd(self, city: str, target_date: str) -> SourceForecast:
        """NDFD via NWS `gridpoints/{office}/{x},{y}/forecast`. US CONUS only.

        NWS forecast endpoint returns per-period temps in Fahrenheit. We pick
        the period spanning the target date's daytime ("isDaytime: true") for
        high and the adjacent night for low. The mapping isn't 1:1 with GFS
        daily aggregates — but for the substrate, the daytime-period temp is
        a defensible high proxy that the learned combiner can re-weight later.
        """
        if city.upper() not in _US_CITIES:
            return SourceForecast(error="non-CONUS — NDFD unavailable")
        coords = CITY_COORDS.get(city.upper())
        if coords is None:
            return SourceForecast(error=f"unknown city {city}")
        lat, lon = coords
        headers = {"User-Agent": self._nws_user_agent}
        try:
            # Step 1: gridpoints metadata to discover the local forecast office + grid
            meta_resp = await self._direct.get(
                f"{NWS_BASE}/points/{lat},{lon}",
                headers=headers,
            )
            meta_resp.raise_for_status()
            forecast_url = meta_resp.json()["properties"]["forecast"]
            # Step 2: the forecast endpoint itself
            fcst_resp = await self._direct.get(forecast_url, headers=headers)
            fcst_resp.raise_for_status()
            periods = fcst_resp.json()["properties"]["periods"]
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException, KeyError) as exc:
            logger.warning("NDFD fetch failed for %s/%s: %s", city, target_date, exc)
            return SourceForecast(error=f"{type(exc).__name__}: {exc}")

        high, low = _extract_ndfd_high_low(periods, target_date)
        return SourceForecast(high_f=high, low_f=low)

    async def fetch(self, city: str, target_date: str) -> MultiSourceEnsemble:
        """Run all four sources in parallel, blend the survivors."""
        gfs_t, ecmwf_t, ndfd_t, nam_t = await asyncio.gather(
            self._fetch_gfs(city, target_date),
            self._fetch_ecmwf(city, target_date),
            self._fetch_ndfd(city, target_date),
            self._fetch_nam(city, target_date),
            return_exceptions=False,  # per-method already isolates
        )
        sources = {"gfs": gfs_t, "ecmwf": ecmwf_t, "ndfd": ndfd_t, "nam": nam_t}

        highs = [s.high_f for s in sources.values() if s.high_f is not None]
        lows = [s.low_f for s in sources.values() if s.low_f is not None]

        mean_high, std_high = _mean_std(highs)
        mean_low, std_low = _mean_std(lows)

        return MultiSourceEnsemble(
            city=city,
            target_date=target_date,
            as_of=datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
            sources=sources,
            ensemble_mean_high_f=mean_high,
            ensemble_mean_low_f=mean_low,
            ensemble_std_high_f=std_high,
            ensemble_std_low_f=std_low,
            n_sources_available=sum(1 for s in sources.values() if s.high_f is not None),
        )


def _extract_ndfd_high_low(
    periods: list[dict[str, Any]],
    target_date: str,
) -> tuple[float | None, float | None]:
    """Walk NDFD `periods` for daytime/nighttime spans of `target_date`.

    The forecast endpoint returns 12-hour periods alternating daytime/night.
    We take the highest daytime temp on the target date as the high, lowest
    nighttime temp adjacent to the target date as the low. Returns (None,
    None) if the target date isn't in the forecast horizon.

    Note the day boundary: NWS stamps ``startTime`` in the station's LOCAL time
    with an offset (e.g. ``2026-05-25T06:00:00-07:00`` for SEA), so the
    ``startswith(target_date)`` filter buckets NDFD on the local calendar day.
    The three Open-Meteo sources used to bucket on a hardcoded Eastern day,
    which meant ``fetch()`` was averaging four numbers describing two different
    24-hour windows for the 9 non-Eastern cities — a mean of incommensurable
    quantities, and an ``ensemble_std_high_f`` that read the misalignment as
    model disagreement. Now that every source resolves via ``request_timezone``,
    all four agree on the station-local day. Keep them aligned.
    """
    daytime_temps: list[float] = []
    nighttime_temps: list[float] = []
    for p in periods:
        start = p.get("startTime", "")
        if not start.startswith(target_date):
            continue
        temp = p.get("temperature")
        if temp is None:
            continue
        if p.get("isDaytime"):
            daytime_temps.append(float(temp))
        else:
            nighttime_temps.append(float(temp))
    high = max(daytime_temps) if daytime_temps else None
    low = min(nighttime_temps) if nighttime_temps else None
    return high, low


async def fetch_multi_model_ensemble(city: str, target_date: str) -> MultiSourceEnsemble:
    """One-shot helper: build aggregator, fetch, close. Useful for CLI/tests."""
    agg = MultiSourceEnsembleAggregator()
    try:
        return await agg.fetch(city, target_date)
    finally:
        await agg.close()
