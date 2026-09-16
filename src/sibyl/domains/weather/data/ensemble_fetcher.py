"""Fetch GFS ensemble forecast data from Open-Meteo Ensemble API.

Open-Meteo provides free access to GFS Ensemble (31 members):
    https://ensemble-api.open-meteo.com/v1/ensemble

Each member provides a different plausible forecast scenario.
Statistics (mean, std, percentiles, skew) quantify forecast uncertainty.

Usage:
    fetcher = EnsembleFetcher()
    ensemble = await fetcher.fetch("CHI", "2026-01-15")
    print(f"temp_high_std={ensemble.temp_high_std}")
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx

from sibyl.domains.weather.station_tz import TZ_BASIS_STATION_LOCAL

logger = logging.getLogger(__name__)

ENSEMBLE_BASE = "https://ensemble-api.open-meteo.com/v1/ensemble"


@dataclass
class EnsembleForecast:
    """Ensemble statistics for a city and date from 31 GFS members."""

    city: str
    target_date: str
    n_members: int = 0

    # Temperature high
    temp_high_mean: float | None = None
    temp_high_std: float | None = None
    temp_high_p10: float | None = None
    temp_high_p25: float | None = None
    temp_high_p50: float | None = None
    temp_high_p75: float | None = None
    temp_high_p90: float | None = None
    temp_high_skew: float | None = None

    # Temperature low
    temp_low_mean: float | None = None
    temp_low_std: float | None = None

    # Precipitation
    precip_mean: float | None = None
    precip_std: float | None = None
    precip_frac_nonzero: float | None = None  # fraction of members with precip > 0

    # Snowfall
    snow_mean: float | None = None
    snow_std: float | None = None
    # Timezone-basis marker (#20): stamped by _save_cache, REQUIRED by
    # _load_cache; "" = legacy pre-2026-08-01 UTC-day cache file (refused).
    tz_basis: str = ""
    location_basis: str = ""


class EnsembleFetcher:
    """Fetch GFS ensemble statistics from Open-Meteo.

    Features:
    - Free, no API key required
    - 31 GFS ensemble members
    - File-based cache with TTL
    - Retry via httpx transport
    """

    def __init__(
        self,
        *,
        cache_dir: str | Path | None = None,
        timeout: float = 20.0,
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

    async def fetch(
        self,
        city: str,
        target_date: str,
    ) -> EnsembleForecast:
        """Fetch ensemble statistics for a city and date.

        Args:
            city: Kalshi city code.
            target_date: ISO date string.

        Returns:
            EnsembleForecast with ensemble statistics.
        """
        cached = self._load_cache(city, target_date)
        if cached is not None:
            return cached

        from sibyl.domains.weather.data.openmeteo_fetcher import (
            CITY_COORDS,
            request_timezone,
        )

        coords = CITY_COORDS.get(city.upper())
        if coords is None:
            return EnsembleForecast(city=city, target_date=target_date)

        lat, lon = coords

        try:
            resp = await self._client.get(
                ENSEMBLE_BASE,
                params={
                    "latitude": lat,
                    "longitude": lon,
                    "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum,snowfall_sum",
                    "temperature_unit": "fahrenheit",
                    "wind_speed_unit": "mph",
                    "precipitation_unit": "inch",
                    "start_date": target_date,
                    "end_date": target_date,
                    "timezone": request_timezone(city),
                    "models": "gfs_seamless",
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Ensemble fetch failed for %s/%s: %s", city, target_date, exc)
            return EnsembleForecast(city=city, target_date=target_date)

        result = self._parse_response(city, target_date, data)
        self._save_cache(result)
        return result

    @staticmethod
    def _parse_response(
        city: str,
        target_date: str,
        data: dict,
    ) -> EnsembleForecast:
        """Parse ensemble API response into statistics."""
        daily = data.get("daily", {})

        def _get_members(key: str) -> list[float]:
            """Collect all member values for a variable."""
            vals = []
            # Open-Meteo ensemble returns member_0, member_1, ... or arrays
            if key in daily:
                raw = daily[key]
                if isinstance(raw, list):
                    vals = [v for v in raw if v is not None]
            # Also check for indexed member keys
            for i in range(31):
                member_key = f"{key}_member{i:02d}"
                if member_key in daily:
                    raw = daily[member_key]
                    if isinstance(raw, list) and raw:
                        v = raw[0]
                        if v is not None:
                            vals.append(v)
            return vals

        from sibyl.domains.weather.data.openmeteo_fetcher import forecast_location_basis

        result = EnsembleForecast(
            city=city, target_date=target_date, location_basis=forecast_location_basis(city)
        )

        # Temperature high
        highs = _get_members("temperature_2m_max")
        if highs:
            result.n_members = len(highs)
            result.temp_high_mean = _mean(highs)
            result.temp_high_std = _std(highs)
            sorted_h = sorted(highs)
            result.temp_high_p10 = _percentile(sorted_h, 0.10)
            result.temp_high_p25 = _percentile(sorted_h, 0.25)
            result.temp_high_p50 = _percentile(sorted_h, 0.50)
            result.temp_high_p75 = _percentile(sorted_h, 0.75)
            result.temp_high_p90 = _percentile(sorted_h, 0.90)
            result.temp_high_skew = _skewness(highs)

        # Temperature low
        lows = _get_members("temperature_2m_min")
        if lows:
            result.temp_low_mean = _mean(lows)
            result.temp_low_std = _std(lows)

        # Precipitation
        precips = _get_members("precipitation_sum")
        if precips:
            result.precip_mean = _mean(precips)
            result.precip_std = _std(precips)
            result.precip_frac_nonzero = sum(1 for p in precips if p > 0) / len(precips)

        # Snowfall
        snows = _get_members("snowfall_sum")
        if snows:
            result.snow_mean = _mean(snows)
            result.snow_std = _std(snows)

        return result

    # ------------------------------------------------------------------
    # Cache helpers
    # ------------------------------------------------------------------

    def _cache_key(self, city: str, target_date: str) -> Path | None:
        if self._cache_dir is None:
            return None
        return self._cache_dir / f"ensemble_{city.upper()}_{target_date}.json"

    def _load_cache(self, city: str, target_date: str) -> EnsembleForecast | None:
        path = self._cache_key(city, target_date)
        if path is None or not path.exists():
            return None
        try:
            if self._cache_ttl_hours > 0:
                import time

                mtime = path.stat().st_mtime
                age_hours = (time.time() - mtime) / 3600.0
                if age_hours > self._cache_ttl_hours:
                    return None

            raw = json.loads(path.read_text())
            parsed = EnsembleForecast(**raw)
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

    def _save_cache(self, data: EnsembleForecast) -> None:
        path = self._cache_key(data.city, data.target_date)
        if path is None:
            return
        payload = asdict(data)
        payload["tz_basis"] = TZ_BASIS_STATION_LOCAL  # #20 basis marker
        path.write_text(json.dumps(payload))


# ------------------------------------------------------------------
# Statistics helpers (no numpy dependency for this module)
# ------------------------------------------------------------------


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _percentile(sorted_values: list[float], q: float) -> float:
    """Linear-interpolated percentile of an already-sorted list.

    q is a fraction in [0, 1]. Avoids the int(n*q) truncation bias (e.g.
    n=31, q=0.10 -> index 3 = ~12.9th pctile) by interpolating between the
    two bracketing order statistics.
    """
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_values[0]
    rank = q * (n - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return sorted_values[lo]
    frac = rank - lo
    return sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac


def _std(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mu = _mean(values)
    variance = sum((v - mu) ** 2 for v in values) / (len(values) - 1)
    return math.sqrt(variance)


def _skewness(values: list[float]) -> float:
    """Sample skewness (Fisher's definition)."""
    n = len(values)
    if n < 3:
        return 0.0
    mu = _mean(values)
    s = _std(values)
    if s < 1e-10:
        return 0.0
    m3 = sum((v - mu) ** 3 for v in values) / n
    return m3 / (s**3)
