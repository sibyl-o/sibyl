"""Tests for HRRRFetcher — 3km resolution short-range forecasts."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from sibyl.domains.weather.data.hrrr_fetcher import HRRRFetcher
from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData

pytestmark = pytest.mark.anyio

# Sample HRRR API response
_SAMPLE_RESPONSE = {
    "daily": {
        "time": ["2026-01-15"],
        "temperature_2m_max": [38.5],
        "temperature_2m_min": [22.1],
        "wind_speed_10m_max": [25.3],
        "wind_gusts_10m_max": [42.7],
        "wind_direction_10m_dominant": [270],
        "precipitation_sum": [0.12],
        "snowfall_sum": [0.5],
        "apparent_temperature_max": [30.2],
        "apparent_temperature_min": [10.5],
    },
}


class TestHRRRCitySupport:
    """HRRR only supports US CONUS cities."""

    def test_us_city_supported(self) -> None:
        fetcher = HRRRFetcher()
        assert fetcher.is_supported("CHI")
        assert fetcher.is_supported("NYC")
        assert fetcher.is_supported("DEN")

    def test_lowercase_supported(self) -> None:
        fetcher = HRRRFetcher()
        assert fetcher.is_supported("chi")

    def test_unknown_city_not_supported(self) -> None:
        fetcher = HRRRFetcher()
        assert not fetcher.is_supported("TOKYO")
        assert not fetcher.is_supported("LDN")


class TestHRRRFetch:
    """Fetch forecast tests."""

    async def test_unsupported_city_returns_empty(self) -> None:
        """Non-US city returns empty ForecastData without API call."""
        fetcher = HRRRFetcher()
        result = await fetcher.fetch_forecast("TOKYO", "2026-01-15")
        assert result.city == "TOKYO"
        assert result.forecast_high_f is None

    async def test_parse_response(self) -> None:
        """Valid API response is parsed into ForecastData."""
        fetcher = HRRRFetcher()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = _SAMPLE_RESPONSE
        mock_response.raise_for_status = MagicMock()

        fetcher._client = AsyncMock()
        fetcher._client.get.return_value = mock_response

        result = await fetcher.fetch_forecast("CHI", "2026-01-15")
        assert result.city == "CHI"
        assert result.forecast_high_f == pytest.approx(38.5)
        assert result.forecast_low_f == pytest.approx(22.1)
        assert result.wind_speed_max_mph == pytest.approx(25.3)

    async def test_api_failure_returns_empty(self) -> None:
        """API failure returns empty ForecastData."""
        fetcher = HRRRFetcher()
        fetcher._client = AsyncMock()
        fetcher._client.get.side_effect = httpx.ConnectError("connection failed")

        result = await fetcher.fetch_forecast("CHI", "2026-01-15")
        assert result.city == "CHI"
        assert result.forecast_high_f is None

    async def test_unknown_city_code(self) -> None:
        """City not in CITY_COORDS returns empty (even if HRRR-supported)."""
        fetcher = HRRRFetcher()
        # Remove from supported set for this test
        result = await fetcher.fetch_forecast("UNKNOWN_CITY", "2026-01-15")
        assert result.forecast_high_f is None


class TestHRRRCache:
    """Cache roundtrip tests."""

    async def test_cache_roundtrip(self) -> None:
        """Forecast is cached and loaded from disk."""
        with tempfile.TemporaryDirectory() as tmpdir:
            fetcher = HRRRFetcher(cache_dir=tmpdir)

            mock_response = MagicMock()
            mock_response.json.return_value = _SAMPLE_RESPONSE
            mock_response.raise_for_status = MagicMock()

            fetcher._client = AsyncMock()
            fetcher._client.get.return_value = mock_response

            # First call: API
            result1 = await fetcher.fetch_forecast("CHI", "2026-01-15")
            assert result1.forecast_high_f == pytest.approx(38.5)

            # Second call: cached (no API)
            fetcher._client.get.reset_mock()
            result2 = await fetcher.fetch_forecast("CHI", "2026-01-15")
            assert result2.forecast_high_f == pytest.approx(38.5)
            fetcher._client.get.assert_not_called()

    def test_cache_file_naming(self) -> None:
        """Cache files use hrrr_ prefix to avoid GFS/ECMWF collisions."""
        with tempfile.TemporaryDirectory() as tmpdir:
            fetcher = HRRRFetcher(cache_dir=tmpdir)
            key = fetcher._cache_key("CHI", "2026-01-15")
            assert key is not None
            assert key.name == "hrrr_CHI_2026-01-15.json"

    def test_no_cache_dir(self) -> None:
        """No cache dir → cache operations are no-ops."""
        fetcher = HRRRFetcher(cache_dir=None)
        assert fetcher._cache_key("CHI", "2026-01-15") is None
        assert fetcher._load_cache("CHI", "2026-01-15") is None

    async def test_cache_ttl_expiry(self) -> None:
        """Expired cache entries are not returned."""
        with tempfile.TemporaryDirectory() as tmpdir:
            fetcher = HRRRFetcher(cache_dir=tmpdir, cache_ttl_hours=0)
            # Write stale cache
            cache_path = Path(tmpdir) / "hrrr_CHI_2026-01-15.json"
            from dataclasses import asdict

            data = ForecastData(city="CHI", target_date="2026-01-15", forecast_high_f=99.9)
            cache_path.write_text(json.dumps(asdict(data)))

            # TTL=0 → always expired
            result = fetcher._load_cache("CHI", "2026-01-15")
            assert result is None


class TestHRRRHistorical:
    """Historical forecast tests."""

    async def test_historical_unsupported_city(self) -> None:
        fetcher = HRRRFetcher()
        result = await fetcher.fetch_historical_forecast("TOKYO", "2025-12-01")
        assert result.forecast_high_f is None

    async def test_historical_success(self) -> None:
        fetcher = HRRRFetcher()

        mock_response = MagicMock()
        mock_response.json.return_value = _SAMPLE_RESPONSE
        mock_response.raise_for_status = MagicMock()

        fetcher._client = AsyncMock()
        fetcher._client.get.return_value = mock_response

        result = await fetcher.fetch_historical_forecast("CHI", "2025-12-01")
        assert result.forecast_high_f == pytest.approx(38.5)
        assert result.forecast_date == "2025-12-01"
