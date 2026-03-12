"""Tests for WeatherForecastService."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.weather.data.forecast_service import WeatherForecastService
from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData


@pytest.fixture
def mock_forecast():
    """Create a ForecastData for testing."""
    return ForecastData(
        city="CHI",
        target_date="2026-01-15",
        forecast_high_f=35.2,
        forecast_low_f=22.1,
        forecast_date="2026-01-14",
    )


@pytest.fixture
def service(tmp_path):
    """Create a WeatherForecastService with tmp cache dir."""
    svc = WeatherForecastService(
        cache_dir=tmp_path / "forecast_cache",
        horizon_days=2,
        rate_limit_delay=0,  # No delay in tests
        ensemble=False,
    )
    # Pre-set to prevent real HTTP fetcher creation during refresh()
    mock_ecmwf = MagicMock()
    mock_ecmwf.fetch_forecast = AsyncMock(side_effect=Exception("mock"))
    mock_ecmwf.close = AsyncMock()
    svc._ecmwf_fetcher = mock_ecmwf
    mock_hrrr = MagicMock()
    mock_hrrr.is_supported = MagicMock(return_value=False)
    mock_hrrr.close = AsyncMock()
    svc._hrrr_fetcher = mock_hrrr
    return svc


class TestWeatherForecastService:
    def test_init_defaults(self, service):
        assert service.forecast_count == 0
        assert service.last_refresh is None

    def test_get_forecast_empty_cache(self, service):
        assert service.get_forecast("CHI", "2026-01-15") is None

    @pytest.mark.asyncio
    async def test_refresh_fetches_forecasts(self, service, mock_forecast):
        """Refresh should populate the in-memory cache."""
        mock_fetcher = MagicMock()
        mock_fetcher.fetch_forecast = AsyncMock(return_value=mock_forecast)
        mock_fetcher.close = AsyncMock()
        service._fetcher = mock_fetcher

        count = await service.refresh(cities=["CHI"])
        assert count == 2  # 2 days horizon
        assert service.forecast_count == 2
        assert service.last_refresh is not None

    @pytest.mark.asyncio
    async def test_refresh_skips_none_forecasts(self, service):
        """Forecasts with None high should not be cached."""
        none_forecast = ForecastData(
            city="CHI",
            target_date="2026-01-15",
            forecast_high_f=None,
            forecast_low_f=None,
            forecast_date="",
        )
        mock_fetcher = MagicMock()
        mock_fetcher.fetch_forecast = AsyncMock(return_value=none_forecast)
        mock_fetcher.close = AsyncMock()
        service._fetcher = mock_fetcher

        count = await service.refresh(cities=["CHI"])
        assert count == 0
        assert service.forecast_count == 0

    @pytest.mark.asyncio
    async def test_refresh_handles_fetch_error(self, service):
        """Errors in individual fetches should not stop the refresh."""
        mock_fetcher = MagicMock()
        mock_fetcher.fetch_forecast = AsyncMock(side_effect=Exception("network error"))
        mock_fetcher.close = AsyncMock()
        service._fetcher = mock_fetcher

        count = await service.refresh(cities=["CHI"])
        assert count == 0

    def test_get_forecast_case_insensitive(self, service, mock_forecast):
        """City lookup should be case-insensitive."""
        service._forecasts["CHI_2026-01-15"] = mock_forecast
        assert service.get_forecast("chi", "2026-01-15") is not None
        assert service.get_forecast("Chi", "2026-01-15") is not None

    @pytest.mark.asyncio
    async def test_close_releases_fetcher(self, service):
        """Close should release the HTTP client."""
        mock_fetcher = MagicMock()
        mock_fetcher.close = AsyncMock()
        service._fetcher = mock_fetcher

        await service.close()
        mock_fetcher.close.assert_called_once()
        assert service._fetcher is None

    @pytest.mark.asyncio
    async def test_refresh_excludes_sfo_by_default(self, service, mock_forecast):
        """SFO should be excluded from default refresh (unreliable)."""
        calls = []

        async def track_fetch(city, target_date):
            calls.append(city)
            return mock_forecast

        mock_fetcher = MagicMock()
        mock_fetcher.fetch_forecast = AsyncMock(side_effect=track_fetch)
        mock_fetcher.close = AsyncMock()
        service._fetcher = mock_fetcher

        await service.refresh()  # No cities arg = use defaults
        assert "SFO" not in calls

    @pytest.mark.asyncio
    async def test_refresh_explicit_cities_overrides_skip(self, service, mock_forecast):
        """Passing cities explicitly should allow SFO."""
        calls = []

        async def track_fetch(city, target_date):
            calls.append(city)
            return mock_forecast

        mock_fetcher = MagicMock()
        mock_fetcher.fetch_forecast = AsyncMock(side_effect=track_fetch)
        mock_fetcher.close = AsyncMock()
        service._fetcher = mock_fetcher

        await service.refresh(cities=["SFO"])
        assert "SFO" in calls
