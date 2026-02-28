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
from datetime import datetime
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

GFS_BASE = "https://api.open-meteo.com/v1/gfs"
HISTORICAL_BASE = "https://historical-forecast-api.open-meteo.com/v1/forecast"


# -------------------------------------------------------------------
# City coordinate mapping (Kalshi weather city codes)
# -------------------------------------------------------------------

CITY_COORDS: dict[str, tuple[float, float]] = {
    "NYC": (40.71, -74.01),
    "CHI": (41.88, -87.63),
    "LAX": (33.94, -118.41),
    "DFW": (32.90, -97.04),
    "DEN": (39.74, -104.99),
    "MIA": (25.76, -80.19),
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
    forecast_high_f: float | None = None    # GFS predicted daily high (Fahrenheit)
    forecast_low_f: float | None = None     # GFS predicted daily low (Fahrenheit)
    forecast_date: str = ""                 # Date the forecast was issued

    # Wind
    wind_speed_max_mph: float | None = None
    wind_gusts_max_mph: float | None = None
    wind_direction_dominant_deg: float | None = None

    # Precipitation
    precip_probability_max: float | None = None  # 0-100%
    precip_sum_in: float | None = None           # inches
    snowfall_sum_in: float | None = None         # inches

    # Comfort / apparent temperature
    apparent_temp_max_f: float | None = None
    apparent_temp_min_f: float | None = None

    # Sunshine / radiation
    sunshine_duration_s: float | None = None
    shortwave_radiation_sum_mj: float | None = None


class OpenMeteoFetcher:
    """Fetch GFS forecast data from Open-Meteo API.

    Features:
    - Free, no API key required
    - Simple file-based cache (one JSON per city-date)
    - Async via httpx
    """

    def __init__(
        self,
        *,
        cache_dir: str | Path | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._client = httpx.AsyncClient(timeout=timeout)
        self._cache_dir = Path(cache_dir) if cache_dir else None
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

        daily_vars = ",".join([
            "temperature_2m_max", "temperature_2m_min",
            "wind_speed_10m_max", "wind_gusts_10m_max",
            "wind_direction_10m_dominant",
            "precipitation_probability_max",
            "precipitation_sum", "snowfall_sum",
            "apparent_temperature_max", "apparent_temperature_min",
            "sunshine_duration", "shortwave_radiation_sum",
        ])

        try:
            resp = await self._client.get(GFS_BASE, params={
                "latitude": lat,
                "longitude": lon,
                "daily": daily_vars,
                "temperature_unit": "fahrenheit",
                "wind_speed_unit": "mph",
                "precipitation_unit": "inch",
                "start_date": target_date,
                "end_date": target_date,
                "timezone": "America/New_York",
            })
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Open-Meteo fetch failed for %s/%s: %s", city, target_date, exc)
            return ForecastData(city=city, target_date=target_date)

        daily = data.get("daily", {})

        def _first(key: str) -> float | None:
            vals = daily.get(key, [])
            return vals[0] if vals else None

        result = ForecastData(
            city=city,
            target_date=target_date,
            forecast_high_f=_first("temperature_2m_max"),
            forecast_low_f=_first("temperature_2m_min"),
            forecast_date=datetime.now().strftime("%Y-%m-%d"),
            wind_speed_max_mph=_first("wind_speed_10m_max"),
            wind_gusts_max_mph=_first("wind_gusts_10m_max"),
            wind_direction_dominant_deg=_first("wind_direction_10m_dominant"),
            precip_probability_max=_first("precipitation_probability_max"),
            precip_sum_in=_first("precipitation_sum"),
            snowfall_sum_in=_first("snowfall_sum"),
            apparent_temp_max_f=_first("apparent_temperature_max"),
            apparent_temp_min_f=_first("apparent_temperature_min"),
            sunshine_duration_s=_first("sunshine_duration"),
            shortwave_radiation_sum_mj=_first("shortwave_radiation_sum"),
        )

        self._save_cache(result)
        return result

    async def fetch_historical_forecast(
        self,
        city: str,
        target_date: str,
    ) -> ForecastData:
        """Fetch what GFS predicted for a past date (for bias correction).

        Uses the Historical Forecast API to get what the model predicted
        at the time, not what actually happened.
        """
        coords = CITY_COORDS.get(city.upper())
        if coords is None:
            return ForecastData(city=city, target_date=target_date)

        lat, lon = coords

        try:
            resp = await self._client.get(HISTORICAL_BASE, params={
                "latitude": lat,
                "longitude": lon,
                "daily": "temperature_2m_max,temperature_2m_min",
                "temperature_unit": "fahrenheit",
                "start_date": target_date,
                "end_date": target_date,
                "timezone": "America/New_York",
            })
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Open-Meteo historical fetch failed: %s", exc)
            return ForecastData(city=city, target_date=target_date)

        daily = data.get("daily", {})
        highs = daily.get("temperature_2m_max", [])
        lows = daily.get("temperature_2m_min", [])

        return ForecastData(
            city=city,
            target_date=target_date,
            forecast_high_f=highs[0] if highs else None,
            forecast_low_f=lows[0] if lows else None,
            forecast_date=target_date,
        )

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
            raw = json.loads(path.read_text())
            return ForecastData(**raw)
        except (json.JSONDecodeError, TypeError, KeyError):
            return None

    def _save_cache(self, data: ForecastData) -> None:
        path = self._cache_key(data.city, data.target_date)
        if path is None:
            return
        from dataclasses import asdict

        path.write_text(json.dumps(asdict(data)))
