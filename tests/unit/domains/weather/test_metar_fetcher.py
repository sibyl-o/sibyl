"""Tests for METARFetcher — real-time surface observation nowcasting."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from sibyl.domains.weather.data.metar_fetcher import (
    CITY_STATIONS,
    METARFetcher,
    METARObservation,
)

pytestmark = pytest.mark.anyio

# Sample NWS observation API response
_SAMPLE_RESPONSE = {
    "properties": {
        "timestamp": "2026-01-15T14:53:00+00:00",
        "temperature": {"value": 2.2, "unitCode": "wmoUnit:degC"},
        "dewpoint": {"value": -5.0, "unitCode": "wmoUnit:degC"},
        "windSpeed": {"value": 24.0, "unitCode": "wmoUnit:km_h-1"},
        "windGust": {"value": 40.0, "unitCode": "wmoUnit:km_h-1"},
        "windDirection": {"value": 270, "unitCode": "wmoUnit:degree_(angle)"},
        "relativeHumidity": {"value": 55.0},
        "barometricPressure": {"value": 101325, "unitCode": "wmoUnit:Pa"},
        "visibility": {"value": 16093, "unitCode": "wmoUnit:m"},
    },
}


class TestCityStations:
    """Station mapping coverage."""

    def test_all_15_cities(self) -> None:
        expected = {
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
        assert set(CITY_STATIONS.keys()) == expected

    def test_all_stations_are_icao(self) -> None:
        """All station IDs should be 4-char ICAO codes starting with K."""
        for station in CITY_STATIONS.values():
            assert len(station) == 4
            assert station.startswith("K")


class TestMETARFetch:
    """Fetch and parse tests."""

    async def test_parse_response(self) -> None:
        """Valid NWS response is parsed correctly."""
        fetcher = METARFetcher()

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = _SAMPLE_RESPONSE
        mock_response.raise_for_status = MagicMock()

        fetcher._client = AsyncMock()
        fetcher._client.get.return_value = mock_response

        result = await fetcher.fetch_latest("CHI")
        assert result is not None
        assert result.city == "CHI"
        assert result.station_id == "KORD"
        # 2.2°C = 35.96°F ≈ 36.0
        assert result.temp_f == pytest.approx(36.0, abs=0.1)
        # 24 km/h ≈ 14.9 mph
        assert result.wind_speed_mph == pytest.approx(14.9, abs=0.1)
        assert result.timestamp == "2026-01-15T14:53:00+00:00"

    async def test_dewpoint_conversion(self) -> None:
        """Dewpoint is converted from C to F."""
        fetcher = METARFetcher()

        mock_response = MagicMock()
        mock_response.json.return_value = _SAMPLE_RESPONSE
        mock_response.raise_for_status = MagicMock()

        fetcher._client = AsyncMock()
        fetcher._client.get.return_value = mock_response

        result = await fetcher.fetch_latest("CHI")
        assert result is not None
        # -5°C = 23°F
        assert result.dewpoint_f == pytest.approx(23.0, abs=0.1)

    async def test_wind_gust_conversion(self) -> None:
        """Wind gust is converted from km/h to mph."""
        fetcher = METARFetcher()

        mock_response = MagicMock()
        mock_response.json.return_value = _SAMPLE_RESPONSE
        mock_response.raise_for_status = MagicMock()

        fetcher._client = AsyncMock()
        fetcher._client.get.return_value = mock_response

        result = await fetcher.fetch_latest("CHI")
        assert result is not None
        # 40 km/h ≈ 24.9 mph
        assert result.wind_gust_mph == pytest.approx(24.9, abs=0.1)

    async def test_pressure_conversion(self) -> None:
        """Pressure is converted from Pa to mb."""
        fetcher = METARFetcher()

        mock_response = MagicMock()
        mock_response.json.return_value = _SAMPLE_RESPONSE
        mock_response.raise_for_status = MagicMock()

        fetcher._client = AsyncMock()
        fetcher._client.get.return_value = mock_response

        result = await fetcher.fetch_latest("CHI")
        assert result is not None
        # 101325 Pa = 1013.25 mb
        assert result.pressure_mb == pytest.approx(1013.2, abs=0.1)

    async def test_unknown_city_returns_none(self) -> None:
        """City not in station map returns None without API call."""
        fetcher = METARFetcher()
        result = await fetcher.fetch_latest("TOKYO")
        assert result is None

    async def test_api_failure_returns_none(self) -> None:
        """Connection failure returns None."""
        fetcher = METARFetcher()
        fetcher._client = AsyncMock()
        fetcher._client.get.side_effect = httpx.ConnectError("connection failed")
        result = await fetcher.fetch_latest("CHI")
        assert result is None

    async def test_empty_properties_returns_none(self) -> None:
        """Response with empty properties returns None."""
        fetcher = METARFetcher()

        mock_response = MagicMock()
        mock_response.json.return_value = {"properties": {}}
        mock_response.raise_for_status = MagicMock()

        fetcher._client = AsyncMock()
        fetcher._client.get.return_value = mock_response

        result = await fetcher.fetch_latest("CHI")
        assert result is None

    async def test_null_values_handled(self) -> None:
        """Null temperature/wind values → None fields."""
        fetcher = METARFetcher()

        response = {
            "properties": {
                "timestamp": "2026-01-15T14:53:00+00:00",
                "temperature": {"value": None},
                "windSpeed": None,
            },
        }
        mock_response = MagicMock()
        mock_response.json.return_value = response
        mock_response.raise_for_status = MagicMock()

        fetcher._client = AsyncMock()
        fetcher._client.get.return_value = mock_response

        result = await fetcher.fetch_latest("CHI")
        assert result is not None
        assert result.temp_f is None
        assert result.wind_speed_mph is None

    async def test_visibility_conversion(self) -> None:
        """Visibility converted from meters to miles."""
        fetcher = METARFetcher()

        mock_response = MagicMock()
        mock_response.json.return_value = _SAMPLE_RESPONSE
        mock_response.raise_for_status = MagicMock()

        fetcher._client = AsyncMock()
        fetcher._client.get.return_value = mock_response

        result = await fetcher.fetch_latest("CHI")
        assert result is not None
        # 16093m ≈ 10.0 miles
        assert result.visibility_miles == pytest.approx(10.0, abs=0.1)
