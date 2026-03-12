"""Tests for GEMFetcher — Canadian GEM data via Open-Meteo."""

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


def _make_gem_response() -> dict:
    """Fake Open-Meteo daily response for GEM."""
    return {
        "daily": {
            "temperature_2m_max": [78.0],
            "temperature_2m_min": [58.5],
            "wind_speed_10m_max": [15.0],
            "wind_gusts_10m_max": [28.0],
            "wind_direction_10m_dominant": [180.0],
            "precipitation_sum": [0.25],
            "snowfall_sum": [0.0],
            "apparent_temperature_max": [80.0],
            "apparent_temperature_min": [56.0],
        },
    }


# -------------------------------------------------------------------
# Tests
# -------------------------------------------------------------------


class TestGEMFetcher:
    def test_unknown_city_returns_empty(self) -> None:
        from sibyl.domains.weather.data.gem_fetcher import GEMFetcher

        fetcher = GEMFetcher()
        result = asyncio.run(fetcher.fetch_forecast("UNKNOWN", "2026-01-15"))
        assert result.forecast_high_f is None
        assert result.city == "UNKNOWN"
        asyncio.run(fetcher.close())

    def test_parse_response(self) -> None:
        from sibyl.domains.weather.data.gem_fetcher import GEMFetcher

        mock_resp = MagicMock()
        mock_resp.json.return_value = _make_gem_response()
        mock_resp.raise_for_status = MagicMock()

        with patch.object(
            httpx.AsyncClient,
            "get",
            new_callable=AsyncMock,
            return_value=mock_resp,
        ):
            fetcher = GEMFetcher()
            result = asyncio.run(fetcher.fetch_forecast("CHI", "2026-01-15"))
            assert result.forecast_high_f == pytest.approx(78.0)
            assert result.forecast_low_f == pytest.approx(58.5)
            assert result.wind_speed_max_mph == pytest.approx(15.0)
            assert result.precip_sum_in == pytest.approx(0.25)
            asyncio.run(fetcher.close())

    def test_cache_roundtrip(self) -> None:
        from sibyl.domains.weather.data.gem_fetcher import GEMFetcher

        mock_resp = MagicMock()
        mock_resp.json.return_value = _make_gem_response()
        mock_resp.raise_for_status = MagicMock()

        with tempfile.TemporaryDirectory() as td:
            with patch.object(
                httpx.AsyncClient,
                "get",
                new_callable=AsyncMock,
                return_value=mock_resp,
            ) as mock_get:
                fetcher = GEMFetcher(cache_dir=td)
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
        from sibyl.domains.weather.data.gem_fetcher import GEMFetcher

        with tempfile.TemporaryDirectory() as td:
            fetcher = GEMFetcher(cache_dir=td)
            path = fetcher._cache_key("chi", "2026-01-15")
            assert path is not None
            assert "gem_CHI_2026-01-15.json" in str(path)
            asyncio.run(fetcher.close())

    def test_historical_forecast_unknown_city(self) -> None:
        from sibyl.domains.weather.data.gem_fetcher import GEMFetcher

        fetcher = GEMFetcher()
        result = asyncio.run(fetcher.fetch_historical_forecast("UNKNOWN", "2026-01-15"))
        assert result.forecast_high_f is None
        asyncio.run(fetcher.close())

    def test_historical_forecast_parse(self) -> None:
        from sibyl.domains.weather.data.gem_fetcher import GEMFetcher

        mock_resp = MagicMock()
        mock_resp.json.return_value = _make_gem_response()
        mock_resp.raise_for_status = MagicMock()

        with patch.object(
            httpx.AsyncClient,
            "get",
            new_callable=AsyncMock,
            return_value=mock_resp,
        ):
            fetcher = GEMFetcher()
            result = asyncio.run(
                fetcher.fetch_historical_forecast("NYC", "2025-12-01"),
            )
            assert result.forecast_high_f == pytest.approx(78.0)
            assert result.forecast_date == "2025-12-01"
            asyncio.run(fetcher.close())

    def test_api_failure_returns_empty(self) -> None:
        from sibyl.domains.weather.data.gem_fetcher import GEMFetcher

        with patch.object(
            httpx.AsyncClient,
            "get",
            new_callable=AsyncMock,
            side_effect=httpx.ConnectError("timeout"),
        ):
            fetcher = GEMFetcher()
            result = asyncio.run(fetcher.fetch_forecast("CHI", "2026-01-15"))
            assert result.forecast_high_f is None
            asyncio.run(fetcher.close())

    def test_cache_ttl_expiry(self) -> None:
        from sibyl.domains.weather.data.gem_fetcher import GEMFetcher

        with tempfile.TemporaryDirectory() as td:
            fetcher = GEMFetcher(cache_dir=td, cache_ttl_hours=0)  # Instant expiry
            # Write a cache file
            cache_path = Path(td) / "gem_CHI_2026-01-15.json"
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

    def test_gem_uses_gem_seamless_model(self) -> None:
        """Verify gem_seamless is passed as the model parameter."""
        from sibyl.domains.weather.data.gem_fetcher import GEMFetcher

        mock_resp = MagicMock()
        mock_resp.json.return_value = _make_gem_response()
        mock_resp.raise_for_status = MagicMock()

        with patch.object(
            httpx.AsyncClient,
            "get",
            new_callable=AsyncMock,
            return_value=mock_resp,
        ) as mock_get:
            fetcher = GEMFetcher()
            asyncio.run(fetcher.fetch_forecast("CHI", "2026-01-15"))
            call_args = mock_get.call_args
            assert call_args.kwargs["params"]["models"] == "gem_seamless"
            asyncio.run(fetcher.close())

    def test_no_cache_dir_skips_cache(self) -> None:
        from sibyl.domains.weather.data.gem_fetcher import GEMFetcher

        fetcher = GEMFetcher()  # No cache_dir
        assert fetcher._cache_key("CHI", "2026-01-15") is None
        assert fetcher._load_cache("CHI", "2026-01-15") is None
        asyncio.run(fetcher.close())
