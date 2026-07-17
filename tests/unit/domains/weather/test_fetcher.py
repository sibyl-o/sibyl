"""Tests for weather data fetchers (Open-Meteo + NWS)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from sibyl.domains.weather.data.nws_fetcher import (
    CITY_STATIONS,
    NWSFetcher,
    ObservationData,
)
from sibyl.domains.weather.data.openmeteo_fetcher import (
    CITY_COORDS,
    ForecastData,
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
            cache_path.write_text(
                json.dumps(
                    {
                        "city": "CHI",
                        "target_date": "2026-01-15",
                        "forecast_high_f": 35.0,
                        "forecast_low_f": 20.0,
                        "forecast_date": "2026-01-14",
                    }
                )
            )

            result = await fetcher.fetch_forecast("CHI", "2026-01-15")
            assert result.forecast_high_f == 35.0
            assert result.forecast_low_f == 20.0
            await fetcher.close()


# -------------------------------------------------------------------
# TestForecastData
# -------------------------------------------------------------------


class TestForecastData:
    def test_defaults_are_none(self) -> None:
        """New fields default to None for backward compat."""
        fd = ForecastData(city="CHI", target_date="2026-01-15")
        assert fd.wind_speed_max_mph is None
        assert fd.precip_sum_in is None
        assert fd.snowfall_sum_in is None
        assert fd.precip_probability_max is None
        assert fd.apparent_temp_max_f is None

    def test_all_fields_settable(self) -> None:
        fd = ForecastData(
            city="CHI",
            target_date="2026-01-15",
            forecast_high_f=35.0,
            forecast_low_f=20.0,
            wind_speed_max_mph=25.0,
            wind_gusts_max_mph=40.0,
            wind_direction_dominant_deg=270.0,
            precip_probability_max=80.0,
            precip_sum_in=0.5,
            snowfall_sum_in=3.0,
            apparent_temp_max_f=30.0,
            apparent_temp_min_f=15.0,
            sunshine_duration_s=18000.0,
            shortwave_radiation_sum_mj=8.5,
        )
        assert fd.wind_speed_max_mph == 25.0
        assert fd.snowfall_sum_in == 3.0
        assert fd.sunshine_duration_s == 18000.0

    def test_old_cache_backward_compat(self) -> None:
        """Old cache entries (only city/date/high/low/forecast_date) still load."""
        old_cache = {
            "city": "CHI",
            "target_date": "2026-01-15",
            "forecast_high_f": 35.0,
            "forecast_low_f": 20.0,
            "forecast_date": "2026-01-14",
        }
        fd = ForecastData(**old_cache)
        assert fd.forecast_high_f == 35.0
        assert fd.wind_speed_max_mph is None  # Missing → None default

    @pytest.mark.asyncio
    async def test_cache_roundtrip_extended(self) -> None:
        """Extended fields survive JSON cache serialization."""
        from dataclasses import asdict

        with tempfile.TemporaryDirectory() as td:
            fetcher = OpenMeteoFetcher(cache_dir=td)

            full_data = ForecastData(
                city="NYC",
                target_date="2026-02-01",
                forecast_high_f=40.0,
                forecast_low_f=28.0,
                forecast_date="2026-01-31",
                wind_speed_max_mph=15.0,
                precip_sum_in=0.3,
                snowfall_sum_in=1.5,
            )
            cache_path = Path(td) / "NYC_2026-02-01.json"
            cache_path.write_text(json.dumps(asdict(full_data)))

            result = await fetcher.fetch_forecast("NYC", "2026-02-01")
            assert result.wind_speed_max_mph == 15.0
            assert result.precip_sum_in == 0.3
            assert result.snowfall_sum_in == 1.5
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
            "CHI",
            "2026-01-15",
            {"features": []},
        )
        assert result.observed_high_f is None

    def test_parse_observations_with_data(self) -> None:
        """Fake NWS response with temperature readings."""
        data = {
            "features": [
                {"properties": {"temperature": {"value": 5.0}}},  # 5°C
                {"properties": {"temperature": {"value": -2.0}}},  # -2°C
                {"properties": {"temperature": {"value": 3.0}}},  # 3°C
            ],
        }
        result = NWSFetcher._parse_observations("CHI", "2026-01-15", data)
        assert result.observed_high_f is not None
        assert result.observed_low_f is not None
        # 5°C = 41°F (max), -2°C = 28.4°F (min)
        assert abs(result.observed_high_f - 41.0) < 0.2
        assert abs(result.observed_low_f - 28.4) < 0.2


class TestIemArchiveFallback:
    """The NWS observations API retains ~1 week; the IEM ASOS daily archive
    (same stations, METAR basis) back-fills AGED empty observations so old
    open legs can still settle honestly (2026-07-17: ~296 NY legs aged out)."""

    @staticmethod
    def _empty(city: str, date: str) -> ObservationData:
        return ObservationData(
            city=city,
            target_date=date,
            observed_high_f=None,
            observed_low_f=None,
            precipitation_in=None,
            snowfall_in=None,
        )

    @staticmethod
    def _aged_date(days_back: int = 10) -> str:
        from datetime import UTC, datetime, timedelta

        return (datetime.now(UTC) - timedelta(days=days_back)).date().isoformat()

    @staticmethod
    def _recent_date() -> str:
        from datetime import UTC, datetime, timedelta

        return (datetime.now(UTC) - timedelta(days=1)).date().isoformat()

    @pytest.mark.asyncio
    async def test_aged_empty_falls_back_to_iem(self, monkeypatch) -> None:
        fetcher = NWSFetcher()
        date = self._aged_date()

        class _Resp:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "data": [
                        {
                            "date": date,
                            "max_tmpf": 93.0,
                            "min_tmpf": 75.0,
                            "precip": 0.0,
                            "snow": None,
                        }
                    ]
                }

        calls = {}

        async def _get(url, params=None):
            calls["url"] = url
            calls["params"] = params
            return _Resp()

        monkeypatch.setattr(fetcher._client, "get", _get)
        result = await fetcher._maybe_iem_fallback("KNYC", self._empty("NYC", date))
        assert result.observed_high_f == 93.0
        assert result.observed_low_f == 75.0
        assert calls["params"]["network"] == "NY_ASOS"
        assert calls["params"]["station"] == "NYC"
        await fetcher.close()

    @pytest.mark.asyncio
    async def test_recent_empty_does_not_fall_back(self, monkeypatch) -> None:
        fetcher = NWSFetcher()

        async def _get(url, params=None):
            raise AssertionError("IEM must not be queried for recent dates")

        monkeypatch.setattr(fetcher._client, "get", _get)
        result = await fetcher._maybe_iem_fallback("KNYC", self._empty("NYC", self._recent_date()))
        assert result.observed_high_f is None
        await fetcher.close()

    @pytest.mark.asyncio
    async def test_populated_result_passes_through(self, monkeypatch) -> None:
        fetcher = NWSFetcher()

        async def _get(url, params=None):
            raise AssertionError("IEM must not be queried when NWS had data")

        monkeypatch.setattr(fetcher._client, "get", _get)
        obs = ObservationData(
            city="NYC",
            target_date=self._aged_date(),
            observed_high_f=88.0,
            observed_low_f=70.0,
            precipitation_in=None,
            snowfall_in=None,
        )
        assert await fetcher._maybe_iem_fallback("KNYC", obs) is obs
        await fetcher.close()

    @pytest.mark.asyncio
    async def test_unmapped_station_holds(self, monkeypatch) -> None:
        # Fail-closed: no IEM mapping -> the empty result stands, never guess.
        fetcher = NWSFetcher()

        async def _get(url, params=None):
            raise AssertionError("no mapping, no query")

        monkeypatch.setattr(fetcher._client, "get", _get)
        result = await fetcher._maybe_iem_fallback("KZZZ", self._empty("ZZZ", self._aged_date()))
        assert result.observed_high_f is None
        await fetcher.close()

    def test_every_station_has_iem_mapping(self) -> None:
        # A CITY_STATIONS entry without an IEM mapping silently loses its
        # archive fallback (fail-closed hold) — lock full coverage so a new
        # city can't ship half-wired.
        from sibyl.domains.weather.data.nws_fetcher import _IEM_NETWORKS

        missing = [st for st in CITY_STATIONS.values() if st not in _IEM_NETWORKS]
        assert not missing, f"stations without IEM fallback mapping: {missing}"

    @pytest.mark.asyncio
    async def test_fallback_result_carries_provenance(self, monkeypatch) -> None:
        fetcher = NWSFetcher()
        date = self._aged_date()

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"data": [{"date": date, "max_tmpf": 90.0, "min_tmpf": 70.0}]}

        async def _get(url, params=None):
            return _Resp()

        monkeypatch.setattr(fetcher._client, "get", _get)
        result = await fetcher._maybe_iem_fallback("KNYC", self._empty("NYC", date))
        assert result.source == "iem_archive"
        await fetcher.close()

    @pytest.mark.asyncio
    async def test_iem_error_is_fail_soft(self, monkeypatch) -> None:
        fetcher = NWSFetcher()

        async def _get(url, params=None):
            raise RuntimeError("IEM down")

        monkeypatch.setattr(fetcher._client, "get", _get)
        result = await fetcher._maybe_iem_fallback("KNYC", self._empty("NYC", self._aged_date()))
        assert result.observed_high_f is None  # leg holds
        await fetcher.close()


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
            city="CHI",
            season="winter",
            bias_mean=3.0,
            bias_std=2.5,
            n_observations=100,
        )

        corrected, sigma = corrector.correct("CHI", 35.0, target_date="2026-01-15")
        assert corrected == 32.0  # 35 - 3
        assert sigma == 2.5

    def test_unknown_city_high_uncertainty(self) -> None:
        from sibyl.domains.weather.data.bias_correction import BiasCorrector

        corrector = BiasCorrector()
        corrected, sigma = corrector.correct("UNKNOWN", 50.0, target_date="2026-06-15")
        assert corrected == 50.0  # No correction
        assert sigma == 5.0  # High uncertainty

    def test_season_detection(self) -> None:
        from sibyl.domains.weather.data.bias_correction import _get_season

        # 4-season model: winter (Dec-Feb), spring (Mar-Apr), summer (May-Sep), fall (Oct-Nov)
        assert _get_season("2026-01-15") == "winter"
        assert _get_season("2026-02-28") == "winter"
        assert _get_season("2026-12-01") == "winter"
        assert _get_season("2026-03-15") == "spring"
        assert _get_season("2026-04-30") == "spring"
        assert _get_season("2026-05-01") == "summer"
        assert _get_season("2026-06-15") == "summer"
        assert _get_season("2026-09-30") == "summer"
        assert _get_season("2026-10-01") == "fall"
        assert _get_season("2026-11-30") == "fall"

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

    def test_backward_compat_2season_load(self) -> None:
        """Old 2-season JSON files (summer/winter only) should load and create spring/fall."""
        from sibyl.domains.weather.data.bias_correction import BiasCorrector

        old_data = {
            "CHI": {
                "winter": {
                    "city": "CHI",
                    "season": "winter",
                    "bias_mean": 2.0,
                    "bias_std": 3.0,
                    "n_observations": 50,
                },
                "summer": {
                    "city": "CHI",
                    "season": "summer",
                    "bias_mean": -1.0,
                    "bias_std": 2.5,
                    "n_observations": 80,
                },
            },
        }
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "old_bias.json"
            path.write_text(json.dumps(old_data))

            corrector = BiasCorrector()
            corrector.load(path)

            # Winter and summer should load directly
            c_w, s_w = corrector.correct("CHI", 35.0, season="winter")
            assert c_w == 33.0  # 35 - 2
            assert s_w == 3.0

            c_s, s_s = corrector.correct("CHI", 35.0, season="summer")
            assert c_s == 36.0  # 35 - (-1)
            assert s_s == 2.5

            # Spring and fall should be interpolated
            c_sp, s_sp = corrector.correct("CHI", 35.0, season="spring")
            assert c_sp == pytest.approx(35.0 - 0.5)  # avg of 2.0 and -1.0
            assert s_sp == pytest.approx(2.75)  # avg of 3.0 and 2.5

    def test_4season_train_and_correct(self) -> None:
        """Train bias for each season, verify correct routing."""
        from sibyl.domains.weather.data.bias_correction import BiasCorrector

        corrector = BiasCorrector()
        corrector.train("CHI", [35.0, 38.0, 40.0], [33.0, 36.0, 38.0], "spring")

        corrected, sigma = corrector.correct("CHI", 36.0, season="spring")
        assert abs(corrected - 34.0) < 0.1
        assert sigma > 0


# -------------------------------------------------------------------
# TestNewForecastDataFields
# -------------------------------------------------------------------


class TestNewForecastDataFields:
    def test_new_fields_default_none(self) -> None:
        fd = ForecastData(city="CHI", target_date="2026-01-15")
        assert fd.precip_probability_mean is None
        assert fd.precip_hours is None
        assert fd.daylight_duration_s is None
        assert fd.et0_evapotranspiration_mm is None

    def test_new_fields_settable(self) -> None:
        fd = ForecastData(
            city="CHI",
            target_date="2026-01-15",
            precip_probability_mean=25.0,
            precip_hours=4.0,
            daylight_duration_s=36000.0,
            et0_evapotranspiration_mm=2.5,
        )
        assert fd.precip_probability_mean == 25.0
        assert fd.precip_hours == 4.0
        assert fd.daylight_duration_s == 36000.0
        assert fd.et0_evapotranspiration_mm == 2.5
