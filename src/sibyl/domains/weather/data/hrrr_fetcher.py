"""Fetch HRRR (High-Resolution Rapid Refresh) forecast data from Open-Meteo.

HRRR is 3km resolution (vs GFS 25km), updated hourly, max 18h lead time.
Best for convective events (thunderstorms, wind gusts, precipitation).
US CONUS only — not available for international cities.

Available via Open-Meteo: models=ncep_hrrr_conus (historical) or
https://api.open-meteo.com/v1/forecast with models=ncep_hrrr_conus.

Usage:
    fetcher = HRRRFetcher()
    forecast = await fetcher.fetch_forecast("CHI", "2026-01-15")
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import UTC
from pathlib import Path

import httpx

from sibyl.domains.weather.data.openmeteo_fetcher import (
    CITY_COORDS,
    ForecastData,
    _parse_daily_response,
    request_timezone,
)
from sibyl.domains.weather.station_tz import TZ_BASIS_STATION_LOCAL

logger = logging.getLogger(__name__)

HRRR_BASE = "https://api.open-meteo.com/v1/forecast"
HRRR_HISTORICAL_BASE = "https://historical-forecast-api.open-meteo.com/v1/forecast"

# HRRR daily variables — same structure as GFS/ECMWF
_HRRR_DAILY_VARS = ",".join(
    [
        "temperature_2m_max",
        "temperature_2m_min",
        "wind_speed_10m_max",
        "wind_gusts_10m_max",
        "wind_direction_10m_dominant",
        "precipitation_sum",
        "snowfall_sum",
        "apparent_temperature_max",
        "apparent_temperature_min",
    ]
)

# HRRR is US CONUS only — these cities are supported
_HRRR_CITIES = {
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


class HRRRFetcher:
    """Fetch HRRR forecast data from Open-Meteo API.

    HRRR provides 3km resolution forecasts for the contiguous US,
    updated hourly with max 18h lead time. Superior to GFS for
    convective events, wind gusts, and short-range precipitation.

    Features:
    - Free, no API key required
    - File-based cache (separate dir from GFS/ECMWF)
    - Async via httpx with retry
    - US cities only (returns empty ForecastData for non-US)
    """

    def __init__(
        self,
        *,
        cache_dir: str | Path | None = None,
        timeout: float = 15.0,
        cache_ttl_hours: int = 1,  # Short TTL — HRRR updates hourly
    ) -> None:
        transport = httpx.AsyncHTTPTransport(retries=3)
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport)
        self._cache_dir = Path(cache_dir) if cache_dir else None
        self._cache_ttl_hours = cache_ttl_hours
        if self._cache_dir:
            self._cache_dir.mkdir(parents=True, exist_ok=True)

    async def close(self) -> None:
        await self._client.aclose()

    def is_supported(self, city: str) -> bool:
        """Check if a city is supported by HRRR (US CONUS only)."""
        return city.upper() in _HRRR_CITIES

    async def fetch_forecast(
        self,
        city: str,
        target_date: str,
    ) -> ForecastData:
        """Fetch HRRR forecast for a city and target date.

        Args:
            city: Kalshi city code (e.g., "CHI", "NYC").
            target_date: ISO date string (e.g., "2026-01-15").

        Returns:
            ForecastData with predicted high/low in Fahrenheit.
            Returns empty ForecastData for non-US cities.
        """
        if not self.is_supported(city):
            logger.debug("HRRR not available for %s (US CONUS only)", city)
            return ForecastData(city=city, target_date=target_date)

        cached = self._load_cache(city, target_date)
        if cached is not None:
            return cached

        coords = CITY_COORDS.get(city.upper())
        if coords is None:
            return ForecastData(city=city, target_date=target_date)

        lat, lon = coords

        try:
            resp = await self._client.get(
                HRRR_BASE,
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "daily": _HRRR_DAILY_VARS,
                    "models": "ncep_hrrr_conus",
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
            logger.warning("HRRR fetch failed for %s/%s: %s", city, target_date, exc)
            return ForecastData(city=city, target_date=target_date)

        from datetime import datetime

        result = _parse_daily_response(city, target_date, data)
        result.forecast_date = datetime.now(tz=UTC).strftime("%Y-%m-%d")

        self._save_cache(result)
        return result

    async def fetch_historical_forecast(
        self,
        city: str,
        target_date: str,
    ) -> ForecastData:
        """Fetch what HRRR predicted for a past date.

        Uses the Historical Forecast API with models=hrrr_conus.
        """
        if not self.is_supported(city):
            return ForecastData(city=city, target_date=target_date)

        coords = CITY_COORDS.get(city.upper())
        if coords is None:
            return ForecastData(city=city, target_date=target_date)

        lat, lon = coords

        try:
            resp = await self._client.get(
                HRRR_HISTORICAL_BASE,
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "daily": _HRRR_DAILY_VARS,
                    "models": "ncep_hrrr_conus",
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
            logger.warning("HRRR historical fetch failed: %s", exc)
            return ForecastData(city=city, target_date=target_date)

        result = _parse_daily_response(city, target_date, data)
        result.forecast_date = target_date
        return result

    # ------------------------------------------------------------------
    # Cache helpers
    # ------------------------------------------------------------------

    def _cache_key(self, city: str, target_date: str) -> Path | None:
        if self._cache_dir is None:
            return None
        return self._cache_dir / f"hrrr_{city.upper()}_{target_date}.json"

    def _load_cache(self, city: str, target_date: str) -> ForecastData | None:
        path = self._cache_key(city, target_date)
        if path is None or not path.exists():
            return None
        try:
            if self._cache_ttl_hours >= 0:
                import time

                mtime = path.stat().st_mtime
                age_hours = (time.time() - mtime) / 3600.0
                if age_hours > self._cache_ttl_hours:
                    return None

            raw = json.loads(path.read_text())
            parsed = ForecastData(**raw)
            # #20 fail-closed basis gate (see station_tz.TZ_BASIS_STATION_LOCAL).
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
        payload = asdict(data)
        payload["tz_basis"] = TZ_BASIS_STATION_LOCAL  # #20 basis marker
        path.write_text(json.dumps(payload))
