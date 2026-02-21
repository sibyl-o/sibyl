"""Tests for weather data fetchers (Open-Meteo + NWS)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from sibyl.domains.weather.data.nws_fetcher import (
    CITY_STATIONS,
    NWSFetcher,
)
from sibyl.domains.weather.data.openmeteo_fetcher import (
    CITY_COORDS,
    OpenMeteoFetcher,
)

# -------------------------------------------------------------------
# TestOpenMeteoFetcher
# -------------------------------------------------------------------


class TestOpenMeteoFetcher:
    def test_city_coords_populated(self) -> None:
        """All major cities should have coordinates."""
        assert len(CITY_COORDS) >= 10
        assert "NYC" in CITY_COORDS
        assert "CHI" in CITY_COORDS
        assert "PHX" in CITY_COORDS

    def test_coords_valid_ranges(self) -> None:
        """All coordinates should be valid lat/lon."""
        for city, (lat, lon) in CITY_COORDS.items():
            assert -90 <= lat <= 90, f"{city} lat out of range"
            assert -180 <= lon <= 180, f"{city} lon out of range"

    @pytest.mark.asyncio
    async def test_unknown_city_returns_none(self) -> None:
        fetcher = OpenMeteoFetcher()
        result = await fetcher.fetch_forecast("UNKNOWN_CITY", "2026-01-15")
        assert result.forecast_high_f is None
        assert result.forecast_low_f is None
        await fetcher.close()

    @pytest.mark.asyncio
    async def test_cache_roundtrip(self) -> None:
        """Cached result should be returned on second call."""
        with tempfile.TemporaryDirectory() as td:
            fetcher = OpenMeteoFetcher(cache_dir=td)

            # Manually save a cache entry
            cache_path = Path(td) / "CHI_2026-01-15.json"
            cache_path.write_text(json.dumps({
                "city": "CHI",
                "target_date": "2026-01-15",
                "forecast_high_f": 35.0,
                "forecast_low_f": 20.0,
                "forecast_date": "2026-01-14",
            }))

            result = await fetcher.fetch_forecast("CHI", "2026-01-15")
            assert result.forecast_high_f == 35.0
            assert result.forecast_low_f == 20.0
            await fetcher.close()


# -------------------------------------------------------------------
# TestNWSFetcher
# -------------------------------------------------------------------


class TestNWSFetcher:
    def test_city_stations_populated(self) -> None:
        assert len(CITY_STATIONS) >= 10
        assert "NYC" in CITY_STATIONS
        assert "CHI" in CITY_STATIONS

    @pytest.mark.asyncio
    async def test_unknown_city(self) -> None:
        fetcher = NWSFetcher()
        result = await fetcher.fetch_observation("UNKNOWN", "2026-01-15")
        assert result.observed_high_f is None
        await fetcher.close()

    def test_parse_observations_empty(self) -> None:
        """Empty features list → None temperatures."""
        result = NWSFetcher._parse_observations(
            "CHI", "2026-01-15", {"features": []},
        )
        assert result.observed_high_f is None

    def test_parse_observations_with_data(self) -> None:
        """Fake NWS response with temperature readings."""
        data = {
            "features": [
                {"properties": {"temperature": {"value": 5.0}}},  # 5°C
                {"properties": {"temperature": {"value": -2.0}}},  # -2°C
                {"properties": {"temperature": {"value": 3.0}}},   # 3°C
            ],
        }
        result = NWSFetcher._parse_observations("CHI", "2026-01-15", data)
        assert result.observed_high_f is not None
        assert result.observed_low_f is not None
        # 5°C = 41°F (max), -2°C = 28.4°F (min)
        assert abs(result.observed_high_f - 41.0) < 0.2
        assert abs(result.observed_low_f - 28.4) < 0.2


# -------------------------------------------------------------------
# TestBiasCorrector
# -------------------------------------------------------------------


class TestBiasCorrector:
    def test_default_correction_is_zero(self) -> None:
        from sibyl.domains.weather.data.bias_correction import BiasCorrector

        corrector = BiasCorrector()
        corrected, sigma = corrector.correct("CHI", 35.0, target_date="2026-01-15")
        # Default bias_mean = 0 → no correction
        assert corrected == 35.0
        assert sigma > 0

    def test_custom_bias_applied(self) -> None:
        from sibyl.domains.weather.data.bias_correction import (
            BiasCorrector,
            CityBias,
        )

        corrector = BiasCorrector()
        corrector._biases["CHI"]["winter"] = CityBias(
            city="CHI", season="winter",
            bias_mean=3.0, bias_std=2.5, n_observations=100,
        )

        corrected, sigma = corrector.correct("CHI", 35.0, target_date="2026-01-15")
        assert corrected == 32.0  # 35 - 3
        assert sigma == 2.5

    def test_unknown_city_high_uncertainty(self) -> None:
        from sibyl.domains.weather.data.bias_correction import BiasCorrector

        corrector = BiasCorrector()
        corrected, sigma = corrector.correct("UNKNOWN", 50.0, target_date="2026-06-15")
        assert corrected == 50.0  # No correction
        assert sigma == 5.0       # High uncertainty

    def test_season_detection(self) -> None:
        from sibyl.domains.weather.data.bias_correction import _get_season

        assert _get_season("2026-01-15") == "winter"
        assert _get_season("2026-06-15") == "summer"
        assert _get_season("2026-05-01") == "summer"
        assert _get_season("2026-10-01") == "winter"

    def test_train_and_correct(self) -> None:
        from sibyl.domains.weather.data.bias_correction import BiasCorrector

        corrector = BiasCorrector()
        # Train with forecast=obs+2 pattern (consistent +2 bias)
        forecasts = [32.0, 35.0, 40.0, 28.0, 38.0]
        observed = [30.0, 33.0, 38.0, 26.0, 36.0]
        corrector.train("CHI", forecasts, observed, "winter")

        corrected, sigma = corrector.correct("CHI", 36.0, season="winter")
        assert abs(corrected - 34.0) < 0.1  # Should correct ~2°F
        assert sigma > 0

    def test_save_load_roundtrip(self) -> None:
        from sibyl.domains.weather.data.bias_correction import BiasCorrector

        corrector = BiasCorrector()
        corrector.train(
            "CHI",
            [35.0, 38.0, 40.0, 30.0],
            [33.0, 36.0, 38.0, 28.0],
            "winter",
        )

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "bias.json"
            corrector.save(path)

            loaded = BiasCorrector()
            loaded.load(path)

            c1, s1 = corrector.correct("CHI", 35.0, season="winter")
            c2, s2 = loaded.correct("CHI", 35.0, season="winter")
            assert c1 == c2
            assert s1 == s2
