"""Fetch weather forecast data from Open-Meteo GFS API.

Open-Meteo provides free, no-key-required access to GFS forecasts:
    - Current forecast: https://api.open-meteo.com/v1/gfs
    - Historical forecast: https://historical-forecast-api.open-meteo.com/v1/forecast

Uses httpx (already a core dep) for async HTTP.

Usage:
    fetcher = OpenMeteoFetcher()
    forecast = await fetcher.fetch_forecast("CHI", "2026-01-15")
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from sibyl.domains.weather.station_tz import TZ_BASIS_STATION_LOCAL, city_timezone

logger = logging.getLogger(__name__)

GFS_BASE = "https://api.open-meteo.com/v1/gfs"
HISTORICAL_BASE = "https://historical-forecast-api.open-meteo.com/v1/forecast"

# Open-Meteo's "resolve the timezone from the submitted coordinates" sentinel.
AUTO_TIMEZONE = "auto"


def request_timezone(city: str) -> str:
    """Open-Meteo ``timezone`` parameter for a city's settlement station.

    Open-Meteo buckets its ``daily`` aggregates in the REQUESTED timezone, and
    resolves ``start_date``/``end_date`` for ``hourly`` series in that same
    frame. Kalshi settles on the observing station's local calendar day, and
    ``nws_fetcher._local_day_features`` now aggregates observations on exactly
    that boundary — so the forecast side has to ask for the same one. Requesting
    a different day means ``bias_trainer`` pairs ``forecast_high_f`` against an
    ``observed_high_f`` covering a different 24 hours, and fits a pure
    day-misalignment term on top of the real model bias; the XGBoost features
    inherit it. Every Open-Meteo request in this package routes through here.

    Resolves via ``station_tz.city_timezone`` — the SAME map settlement uses —
    so there is exactly one definition of "the day" across the two halves.

    Falls back to ``AUTO_TIMEZONE`` when the city has no mapping. That is not a
    guess: every call site submits the station's own lat/lon, so ``auto`` yields
    that station's real zone and can never be the fixed 1-3h error the old
    hardcoded ``America/New_York`` was. It is the fallback rather than the
    default because ``auto`` couples our day boundary to Open-Meteo's geocoder
    instead of to ``CITY_TIMEZONES``, and the two could drift apart silently.
    ``test_forecast_timezone.py::test_every_forecast_city_has_a_timezone`` locks
    ``CITY_COORDS`` to that map, so this branch should never fire in production.
    """
    tz = city_timezone(city)
    if tz is None:
        logger.warning(
            "No station timezone for forecast city %r — requesting Open-Meteo "
            "timezone=%s (resolved from the submitted coordinates). Add %r to "
            "station_tz.CITY_TIMEZONES to keep forecast and settlement on one map.",
            city,
            AUTO_TIMEZONE,
            city,
        )
        return AUTO_TIMEZONE
    return tz.key


# -------------------------------------------------------------------
# City coordinate mapping (Kalshi weather city codes)
# -------------------------------------------------------------------

# Rule-bound station coordinates: official api.weather.gov/stations fixtures
# captured 2026-09-16. These select a forecast grid, not settlement truth.
CITY_COORDS: dict[str, tuple[float, float]] = {
    "NYC": (40.78333, -73.96667),
    "CHI": (41.78417, -87.75528),
    "LAX": (33.93806, -118.38889),
    "DFW": (32.90, -97.04),
    "DEN": (39.84658, -104.65622),
    "MIA": (25.79056, -80.31639),
    "PHX": (33.45, -112.07),
    "SEA": (47.61, -122.33),
    "ATL": (33.75, -84.39),
    "BOS": (42.36, -71.06),
    "MSP": (44.98, -93.27),
    "DTW": (42.33, -83.05),
    "STL": (38.63, -90.20),
    "SFO": (37.62, -122.38),
    "DCA": (38.85, -77.04),
}


def forecast_location_basis(city: str) -> str:
    """Version the requested grid coordinates; changing locations invalidates cache."""
    coords = CITY_COORDS.get(city.upper())
    return "" if coords is None else f"station_grid_v1:{coords[0]:.5f}:{coords[1]:.5f}"


@dataclass
class ForecastData:
    """Forecast result for a city and date.

    Core fields (always populated for valid forecasts):
        forecast_high_f, forecast_low_f, forecast_date

    Extended fields (populated when available from Open-Meteo):
        wind, precipitation, apparent temp, sunshine, radiation
    """

    city: str
    target_date: str
    forecast_high_f: float | None = None  # GFS predicted daily high (Fahrenheit)
    forecast_low_f: float | None = None  # GFS predicted daily low (Fahrenheit)
    forecast_date: str = ""  # Date the forecast was issued

    # Wind
    wind_speed_max_mph: float | None = None
    wind_gusts_max_mph: float | None = None
    wind_direction_dominant_deg: float | None = None

    # Precipitation
    precip_probability_max: float | None = None  # 0-100%
    precip_probability_mean: float | None = None  # 0-100% (mean across day)
    precip_sum_in: float | None = None  # inches
    snowfall_sum_in: float | None = None  # inches
    precip_hours: float | None = None  # hours with precip

    # Comfort / apparent temperature
    apparent_temp_max_f: float | None = None
    apparent_temp_min_f: float | None = None

    # Sunshine / radiation
    sunshine_duration_s: float | None = None
    daylight_duration_s: float | None = None
    shortwave_radiation_sum_mj: float | None = None

    # Evapotranspiration
    et0_evapotranspiration_mm: float | None = None
    # Timezone-basis marker (#20): stamped by _save_cache, REQUIRED by
    # _load_cache. Default "" = a legacy pre-2026-08-01 (UTC-day) cache file —
    # refused on read. Live-fetched objects carry "" harmlessly (the marker is
    # a property of the cache FILE, not the in-memory forecast).
    tz_basis: str = ""
    # Immutable requested grid basis; old city-center caches remain unlabelled.
    location_basis: str = ""


# Common daily variable list for both forecast and historical endpoints
_DAILY_VARS = ",".join(
    [
        "temperature_2m_max",
        "temperature_2m_min",
        "wind_speed_10m_max",
        "wind_gusts_10m_max",
        "wind_direction_10m_dominant",
        "precipitation_probability_max",
        "precipitation_probability_mean",
        "precipitation_sum",
        "snowfall_sum",
        "precipitation_hours",
        "apparent_temperature_max",
        "apparent_temperature_min",
        "sunshine_duration",
        "daylight_duration",
        "shortwave_radiation_sum",
        "et0_fao_evapotranspiration",
    ]
)


class OpenMeteoFetcher:
    """Fetch GFS forecast data from Open-Meteo API.

    Features:
    - Free, no API key required
    - Simple file-based cache (one JSON per city-date) with TTL
    - Async via httpx with retry
    """

    def __init__(
        self,
        *,
        cache_dir: str | Path | None = None,
        timeout: float = 15.0,
        cache_ttl_hours: int = 6,
    ) -> None:
        transport = httpx.AsyncHTTPTransport(retries=3)
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport)
        self._cache_dir = Path(cache_dir) if cache_dir else None
        self._cache_ttl_hours = cache_ttl_hours
        if self._cache_dir:
            self._cache_dir.mkdir(parents=True, exist_ok=True)

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_forecast(
        self,
        city: str,
        target_date: str,
    ) -> ForecastData:
        """Fetch GFS forecast for a city and target date.

        Args:
            city: Kalshi city code (e.g., "CHI", "NYC").
            target_date: ISO date string (e.g., "2026-01-15").

        Returns:
            ForecastData with predicted high/low in Fahrenheit.
        """
        # Check cache
        cached = self._load_cache(city, target_date)
        if cached is not None:
            return cached

        coords = CITY_COORDS.get(city.upper())
        if coords is None:
            logger.warning("Unknown city code: %s", city)
            return ForecastData(city=city, target_date=target_date)

        lat, lon = coords

        try:
            resp = await self._client.get(
                GFS_BASE,
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "daily": _DAILY_VARS,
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
            logger.warning("Open-Meteo fetch failed for %s/%s: %s", city, target_date, exc)
            return ForecastData(city=city, target_date=target_date)

        result = _parse_daily_response(city, target_date, data)
        result.forecast_date = datetime.now(UTC).strftime("%Y-%m-%d")

        self._save_cache(result)
        return result

    async def fetch_historical_forecast(
        self,
        city: str,
        target_date: str,
    ) -> ForecastData:
        """Fetch what GFS predicted for a past date (for bias correction).

        Uses the Historical Forecast API to get what the model predicted
        at the time, not what actually happened. Requests all daily variables
        so training data includes wind, precip, comfort, and sunshine features.
        """
        coords = CITY_COORDS.get(city.upper())
        if coords is None:
            return ForecastData(city=city, target_date=target_date)

        lat, lon = coords

        try:
            resp = await self._client.get(
                HISTORICAL_BASE,
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "daily": _DAILY_VARS,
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
            logger.warning("Open-Meteo historical fetch failed: %s", exc)
            return ForecastData(city=city, target_date=target_date)

        result = _parse_daily_response(city, target_date, data)
        result.forecast_date = target_date
        return result

    async def fetch_hourly_precip(
        self,
        city: str,
        target_date: str,
    ) -> list[float]:
        """Fetch 24 hourly precipitation values (inches) for a city/date.

        Hourly values are instants, so the ``timezone`` parameter does not
        re-bucket them the way it re-buckets a ``daily`` aggregate — but it
        still decides WHICH 24 instants ``start_date=end_date=target_date``
        denotes, and how ``hourly.time`` is labelled. ``precip_timing`` reads
        index 0..23 as hours 0..23 of the contract's local day and sums them
        for the daily total, so the window has to be the station's local day:
        under the old Eastern hardcode, LAX's "hour 0" was 21:00 the previous
        local day and the 24-value vector straddled two contract days.

        Returns list of up to 24 floats (precip per hour in inches).
        Returns empty list on failure or unknown city.
        """
        coords = CITY_COORDS.get(city.upper())
        if coords is None:
            return []
        lat, lon = coords
        try:
            resp = await self._client.get(
                GFS_BASE,
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "hourly": "precipitation",
                    "precipitation_unit": "inch",
                    "start_date": target_date,
                    "end_date": target_date,
                    "timezone": request_timezone(city),
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException):
            return []
        hourly = data.get("hourly", {})
        values = hourly.get("precipitation", [])
        return [v if v is not None else 0.0 for v in values[:24]]

    # ------------------------------------------------------------------
    # Cache helpers
    # ------------------------------------------------------------------

    def _cache_key(self, city: str, target_date: str) -> Path | None:
        if self._cache_dir is None:
            return None
        return self._cache_dir / f"{city.upper()}_{target_date}.json"

    def _load_cache(self, city: str, target_date: str) -> ForecastData | None:
        path = self._cache_key(city, target_date)
        if path is None or not path.exists():
            return None
        try:
            # Check TTL: if cache file is older than TTL, treat as miss
            if self._cache_ttl_hours > 0:
                import time

                mtime = path.stat().st_mtime
                age_hours = (time.time() - mtime) / 3600.0
                if age_hours > self._cache_ttl_hours:
                    return None

            raw = json.loads(path.read_text())
            parsed = ForecastData(**raw)
            # #20 fail-closed basis gate: a file without the station-local
            # marker is a pre-2026-08-01 UTC-day aggregate — refuse (= miss).
            if parsed.tz_basis != TZ_BASIS_STATION_LOCAL:
                return None
            from sibyl.domains.weather.data.openmeteo_fetcher import forecast_location_basis

            if parsed.location_basis != forecast_location_basis(city):
                return None
            parsed.tz_basis = ""  # normalize: marker is a FILE property, so a
            # loaded object equals its live-fetched twin (panel: consumers that
            # diff forecasts must not see a phantom change).
            return parsed
        except (json.JSONDecodeError, TypeError, KeyError):
            return None

    def _save_cache(self, data: ForecastData) -> None:
        path = self._cache_key(data.city, data.target_date)
        if path is None:
            return
        from dataclasses import asdict

        payload = asdict(data)
        payload["tz_basis"] = TZ_BASIS_STATION_LOCAL  # #20 basis marker
        path.write_text(json.dumps(payload))


def _parse_daily_response(
    city: str,
    target_date: str,
    data: dict,
) -> ForecastData:
    """Parse Open-Meteo daily API response into ForecastData.

    Shared between fetch_forecast() and fetch_historical_forecast()
    to ensure both endpoints produce identical field coverage.
    """
    daily = data.get("daily", {})

    def _first(key: str) -> float | None:
        vals = daily.get(key, [])
        return vals[0] if vals else None

    return ForecastData(
        city=city,
        target_date=target_date,
        location_basis=forecast_location_basis(city),
        forecast_high_f=_first("temperature_2m_max"),
        forecast_low_f=_first("temperature_2m_min"),
        wind_speed_max_mph=_first("wind_speed_10m_max"),
        wind_gusts_max_mph=_first("wind_gusts_10m_max"),
        wind_direction_dominant_deg=_first("wind_direction_10m_dominant"),
        precip_probability_max=_first("precipitation_probability_max"),
        precip_probability_mean=_first("precipitation_probability_mean"),
        precip_sum_in=_first("precipitation_sum"),
        snowfall_sum_in=_first("snowfall_sum"),
        precip_hours=_first("precipitation_hours"),
        apparent_temp_max_f=_first("apparent_temperature_max"),
        apparent_temp_min_f=_first("apparent_temperature_min"),
        sunshine_duration_s=_first("sunshine_duration"),
        daylight_duration_s=_first("daylight_duration"),
        shortwave_radiation_sum_mj=_first("shortwave_radiation_sum"),
        et0_evapotranspiration_mm=_first("et0_fao_evapotranspiration"),
    )
