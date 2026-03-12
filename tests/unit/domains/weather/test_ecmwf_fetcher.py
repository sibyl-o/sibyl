"""Tests for ECMWFFetcher — ECMWF IFS data via Open-Meteo."""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest


# -------------------------------------------------------------------
# Fixtures
# -------------------------------------------------------------------


def _make_ecmwf_response() -> dict:
    """Fake Open-Meteo daily response for ECMWF."""
    return {
        "daily": {
            "temperature_2m_max": [82.5],
            "temperature_2m_min": [61.3],
            "wind_speed_10m_max": [18.0],
            "wind_gusts_10m_max": [32.0],
            "wind_direction_10m_dominant": [225.0],
            "precipitation_sum": [0.15],
            "snowfall_sum": [0.0],
            "apparent_temperature_max": [84.0],
            "apparent_temperature_min": [59.0],
            "sunshine_duration": [36000.0],
            "daylight_duration": [48000.0],
            "shortwave_radiation_sum": [22.5],
            "et0_fao_evapotranspiration": [4.5],
        },
    }


# -------------------------------------------------------------------
# Tests
# -------------------------------------------------------------------


class TestECMWFFetcher:
    def test_unknown_city_returns_empty(self) -> None:
        from sibyl.domains.weather.data.ecmwf_fetcher import ECMWFFetcher

        fetcher = ECMWFFetcher()
        result = asyncio.run(fetcher.fetch_forecast("UNKNOWN", "2026-01-15"))
        assert result.forecast_high_f is None
        assert result.city == "UNKNOWN"
        asyncio.run(fetcher.close())

    def test_parse_response(self) -> None:
        from sibyl.domains.weather.data.ecmwf_fetcher import ECMWFFetcher

        mock_resp = MagicMock()
        mock_resp.json.return_value = _make_ecmwf_response()
        mock_resp.raise_for_status = MagicMock()

        with patch.object(
            httpx.AsyncClient,
            "get",
            new_callable=AsyncMock,
            return_value=mock_resp,
        ):
            fetcher = ECMWFFetcher()
            result = asyncio.run(fetcher.fetch_forecast("CHI", "2026-01-15"))
            assert result.forecast_high_f == pytest.approx(82.5)
            assert result.forecast_low_f == pytest.approx(61.3)
            assert result.wind_speed_max_mph == pytest.approx(18.0)
            assert result.precip_sum_in == pytest.approx(0.15)
            asyncio.run(fetcher.close())

    def test_cache_roundtrip(self) -> None:
        from sibyl.domains.weather.data.ecmwf_fetcher import ECMWFFetcher

        mock_resp = MagicMock()
        mock_resp.json.return_value = _make_ecmwf_response()
        mock_resp.raise_for_status = MagicMock()

        with tempfile.TemporaryDirectory() as td:
            with patch.object(
                httpx.AsyncClient,
                "get",
                new_callable=AsyncMock,
                return_value=mock_resp,
            ) as mock_get:
                fetcher = ECMWFFetcher(cache_dir=td)
                # First call: hits API
                result1 = asyncio.run(fetcher.fetch_forecast("CHI", "2026-01-15"))
                assert result1.forecast_high_f is not None
                assert mock_get.call_count == 1

                # Second call: from cache
                result2 = asyncio.run(fetcher.fetch_forecast("CHI", "2026-01-15"))
                assert result2.forecast_high_f == result1.forecast_high_f
                assert mock_get.call_count == 1  # No new API call

                asyncio.run(fetcher.close())

    def test_cache_file_naming(self) -> None:
        from sibyl.domains.weather.data.ecmwf_fetcher import ECMWFFetcher

        with tempfile.TemporaryDirectory() as td:
            fetcher = ECMWFFetcher(cache_dir=td)
            path = fetcher._cache_key("chi", "2026-01-15")
            assert path is not None
            assert "ecmwf_CHI_2026-01-15.json" in str(path)
            asyncio.run(fetcher.close())

    def test_historical_forecast_unknown_city(self) -> None:
        from sibyl.domains.weather.data.ecmwf_fetcher import ECMWFFetcher

        fetcher = ECMWFFetcher()
        result = asyncio.run(fetcher.fetch_historical_forecast("UNKNOWN", "2026-01-15"))
        assert result.forecast_high_f is None
        asyncio.run(fetcher.close())

    def test_historical_forecast_parse(self) -> None:
        from sibyl.domains.weather.data.ecmwf_fetcher import ECMWFFetcher

        mock_resp = MagicMock()
        mock_resp.json.return_value = _make_ecmwf_response()
        mock_resp.raise_for_status = MagicMock()

        with patch.object(
            httpx.AsyncClient,
            "get",
            new_callable=AsyncMock,
            return_value=mock_resp,
        ):
            fetcher = ECMWFFetcher()
            result = asyncio.run(
                fetcher.fetch_historical_forecast("NYC", "2025-12-01"),
            )
            assert result.forecast_high_f == pytest.approx(82.5)
            assert result.forecast_date == "2025-12-01"
            asyncio.run(fetcher.close())

    def test_api_failure_returns_empty(self) -> None:
        from sibyl.domains.weather.data.ecmwf_fetcher import ECMWFFetcher

        with patch.object(
            httpx.AsyncClient,
            "get",
            new_callable=AsyncMock,
            side_effect=httpx.ConnectError("timeout"),
        ):
            fetcher = ECMWFFetcher()
            result = asyncio.run(fetcher.fetch_forecast("CHI", "2026-01-15"))
            assert result.forecast_high_f is None
            asyncio.run(fetcher.close())

    def test_cache_ttl_expiry(self) -> None:
        from sibyl.domains.weather.data.ecmwf_fetcher import ECMWFFetcher

        with tempfile.TemporaryDirectory() as td:
            fetcher = ECMWFFetcher(cache_dir=td, cache_ttl_hours=0)  # Instant expiry
            # Write a cache file
            cache_path = Path(td) / "ecmwf_CHI_2026-01-15.json"
            cache_path.write_text(
                json.dumps(
                    {
                        "city": "CHI",
                        "target_date": "2026-01-15",
                        "forecast_high_f": 80.0,
                        "forecast_low_f": 60.0,
                    }
                )
            )
            # Should return None due to TTL=0
            result = fetcher._load_cache("CHI", "2026-01-15")
            assert result is None
            asyncio.run(fetcher.close())
