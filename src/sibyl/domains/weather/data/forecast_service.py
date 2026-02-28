"""Sync-access forecast cache for weather domain production trading.

Pre-fetches GFS forecasts for all cities across a configurable horizon
so the synchronous get_prediction_context() can return forecast data.

Follows the CryptoPriceService pattern — async refresh, sync read.

Usage:
    service = WeatherForecastService(cache_dir="data/weather/forecast_cache")
    await service.refresh()  # Fetch all cities × next 7 days
    fc = service.get_forecast("CHI", "2026-01-15")
    # fc.forecast_high_f, fc.forecast_low_f
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.domains.weather.data.ensemble_fetcher import EnsembleFetcher, EnsembleForecast
from sibyl.domains.weather.data.openmeteo_fetcher import (
    CITY_COORDS,
    ForecastData,
    OpenMeteoFetcher,
)

logger = logging.getLogger(__name__)

# Exclude unreliable cities from bulk refresh (can still be fetched on demand)
_SKIP_CITIES: set[str] = {"SFO"}


class WeatherForecastService:
    """Sync-access forecast cache backed by OpenMeteoFetcher.

    Args:
        cache_dir: Directory for file-based forecast cache.
        horizon_days: Number of days ahead to fetch.
        rate_limit_delay: Seconds between API requests.
    """

    def __init__(
        self,
        cache_dir: str | Path = "data/weather/forecast_cache",
        horizon_days: int = 7,
        rate_limit_delay: float = 0.1,
        *,
        ensemble: bool = True,
    ) -> None:
        self._cache_dir = Path(cache_dir)
        self._horizon_days = horizon_days
        self._rate_limit_delay = rate_limit_delay
        self._forecasts: dict[str, ForecastData] = {}  # key: "CITY_YYYY-MM-DD"
        self._ensembles: dict[str, EnsembleForecast] = {}
        self._fetcher: OpenMeteoFetcher | None = None
        self._ensemble_fetcher: EnsembleFetcher | None = None
        self._fetch_ensemble = ensemble
        self._last_refresh: datetime | None = None

    def _cache_key(self, city: str, target_date: str) -> str:
        return f"{city.upper()}_{target_date}"

    async def refresh(self, cities: list[str] | None = None) -> int:
        """Fetch forecasts for all cities x next N days.

        Args:
            cities: City codes to refresh. None = all except unreliable.

        Returns:
            Number of successful forecasts fetched.
        """
        if self._fetcher is None:
            self._fetcher = OpenMeteoFetcher(cache_dir=self._cache_dir)
        if self._fetch_ensemble and self._ensemble_fetcher is None:
            ens_cache = self._cache_dir / "ensemble"
            self._ensemble_fetcher = EnsembleFetcher(cache_dir=ens_cache)

        target_cities = cities or [
            c for c in CITY_COORDS if c not in _SKIP_CITIES
        ]

        today = datetime.now(UTC).date()
        dates = [
            (today + timedelta(days=d)).isoformat()
            for d in range(self._horizon_days)
        ]

        count = 0
        for city in target_cities:
            for target_date in dates:
                try:
                    forecast = await self._fetcher.fetch_forecast(city, target_date)
                    if forecast.forecast_high_f is not None:
                        key = self._cache_key(city, target_date)
                        self._forecasts[key] = forecast
                        count += 1
                    # Fetch ensemble alongside deterministic
                    if self._ensemble_fetcher is not None:
                        try:
                            ens = await self._ensemble_fetcher.fetch(city, target_date)
                            if ens.n_members > 0:
                                self._ensembles[key] = ens
                        except Exception:
                            pass
                except Exception:
                    logger.warning(
                        "Failed to fetch forecast for %s/%s", city, target_date,
                        exc_info=True,
                    )
                if self._rate_limit_delay > 0:
                    await asyncio.sleep(self._rate_limit_delay)

        self._last_refresh = datetime.now(UTC)
        logger.info(
            "Weather forecast refresh: %d/%d successful (%d cities x %d days)",
            count, len(target_cities) * len(dates),
            len(target_cities), len(dates),
        )
        return count

    def get_forecast(self, city: str, target_date: str) -> ForecastData | None:
        """Sync lookup of a cached forecast.

        Args:
            city: Kalshi city code.
            target_date: ISO date string.

        Returns:
            ForecastData if available, None otherwise.
        """
        key = self._cache_key(city, target_date)
        return self._forecasts.get(key)

    def get_ensemble(self, city: str, target_date: str) -> EnsembleForecast | None:
        """Sync lookup of cached ensemble data."""
        key = self._cache_key(city, target_date)
        return self._ensembles.get(key)

    @property
    def last_refresh(self) -> datetime | None:
        """When the last refresh completed."""
        return self._last_refresh

    @property
    def forecast_count(self) -> int:
        """Number of forecasts currently cached."""
        return len(self._forecasts)

    async def close(self) -> None:
        """Release HTTP client resources."""
        if self._fetcher is not None:
            await self._fetcher.close()
            self._fetcher = None
        if self._ensemble_fetcher is not None:
            await self._ensemble_fetcher.close()
            self._ensemble_fetcher = None
