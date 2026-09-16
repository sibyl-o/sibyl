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
    forecast_location_basis,
)
from sibyl.domains.weather.station_tz import TZ_BASIS_STATION_LOCAL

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
                        # #20: a valid cache FILE carries the basis marker —
                        # an unmarked file is legacy and correctly refused
                        # (covered by test_cache_tz_basis.py).
                        "tz_basis": TZ_BASIS_STATION_LOCAL,
                        "location_basis": forecast_location_basis("CHI"),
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
            full_data.location_basis = forecast_location_basis("NYC")
            payload = asdict(full_data)
            payload["tz_basis"] = TZ_BASIS_STATION_LOCAL  # #20: valid-file shape
            cache_path.write_text(json.dumps(payload))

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
        """Fake NWS response with temperature readings.

        Timestamps are REQUIRED — an observation that cannot be placed on a
        station-local calendar day is dropped (see
        ``TestLocalCalendarDayAggregation``). These three all land inside
        2026-01-15 local (America/Chicago, UTC-6 in January).
        """
        data = {
            "features": [
                _obs_feature("2026-01-15T18:00:00+00:00", 5.0),  # 12:00 CST, 5°C
                _obs_feature("2026-01-15T12:00:00+00:00", -2.0),  # 06:00 CST, -2°C
                _obs_feature("2026-01-15T21:00:00+00:00", 3.0),  # 15:00 CST, 3°C
            ],
        }
        result = NWSFetcher._parse_observations("CHI", "2026-01-15", data)
        assert result.observed_high_f is not None
        assert result.observed_low_f is not None
        # 5°C = 41°F (max), -2°C = 28.4°F (min)
        assert abs(result.observed_high_f - 41.0) < 0.2
        assert abs(result.observed_low_f - 28.4) < 0.2


# -------------------------------------------------------------------
# TestLocalCalendarDayAggregation
# -------------------------------------------------------------------


def _obs_feature(
    timestamp: str | None,
    temp_c: float | None = None,
    *,
    precip_mm: float | None = None,
    snow_mm: float | None = None,
) -> dict:
    """Build one NWS observation feature (``timestamp=None`` omits the field)."""
    props: dict = {}
    if timestamp is not None:
        props["timestamp"] = timestamp
    if temp_c is not None:
        props["temperature"] = {"unitCode": "wmoUnit:degC", "value": temp_c}
    if precip_mm is not None:
        props["precipitationLastHour"] = {"unitCode": "wmoUnit:mm", "value": precip_mm}
    if snow_mm is not None:
        props["snowfallLastHour"] = {"unitCode": "wmoUnit:mm", "value": snow_mm}
    return {"properties": props}


class TestLocalCalendarDayAggregation:
    """Observed high/low MUST be the max/min over the STATION-LOCAL calendar
    day, not over the wide UTC request window.

    The request window is deliberately ±12/+36h so it fully covers the local
    day in UTC; only the AGGREGATION is narrowed. Aggregating the whole window
    settles contracts against a temperature that happened on a different day
    (and stamps the same wrong number into the XGBoost training labels and the
    CRPS realized ``y``).
    """

    def test_prior_day_peak_is_excluded(self) -> None:
        """The audit's worked case: KXHIGHNY-26JAN15-T40.

        Jan 14 local peaks at 50F; Jan 15 (the contract's day) peaks at 35.6F.
        Truth is "high above 40" -> NO. The window max (50.0) would settle YES.
        """
        data = {
            "features": [
                # --- Jan 14 local (America/New_York, UTC-5 in January) ---
                _obs_feature("2026-01-14T19:00:00+00:00", 10.0),  # 14:00 EST -> 50.0F
                _obs_feature("2026-01-14T11:00:00+00:00", -10.0),  # 06:00 EST -> 14.0F
                # --- Jan 15 local: the target day ---
                _obs_feature("2026-01-15T19:00:00+00:00", 2.0),  # 14:00 EST -> 35.6F
                _obs_feature("2026-01-15T11:00:00+00:00", -5.0),  # 06:00 EST -> 23.0F
            ],
        }
        result = NWSFetcher._parse_observations("NYC", "2026-01-15", data)
        assert result.observed_high_f == 35.6, "high must be the TARGET day's peak"
        assert result.observed_low_f == 23.0, "low must be the TARGET day's trough"
        # The specific settlement bug: 50.0F never happened on Jan 15, but
        # `observed_high_f >= 40` would have settled KXHIGHNY-26JAN15-T40 YES.
        assert result.observed_high_f != 50.0

    def test_next_day_peak_is_excluded(self) -> None:
        """The +36h half of the request window leaks the NEXT local day too."""
        data = {
            "features": [
                _obs_feature("2026-01-15T19:00:00+00:00", 2.0),  # 14:00 EST Jan 15 -> 35.6F
                _obs_feature("2026-01-16T06:00:00+00:00", 15.0),  # 01:00 EST Jan 16 -> 59.0F
            ],
        }
        result = NWSFetcher._parse_observations("NYC", "2026-01-15", data)
        assert result.observed_high_f == 35.6
        assert result.observed_low_f == 35.6

    def test_local_midnight_boundaries(self) -> None:
        """Local 00:00 and 23:59 are IN; the neighbours' equivalents are OUT."""
        data = {
            "features": [
                # 23:59 EST on Jan 14 -> OUT
                _obs_feature("2026-01-15T04:59:00+00:00", 30.0),  # 86.0F
                # 00:00 EST on Jan 15 -> IN
                _obs_feature("2026-01-15T05:00:00+00:00", -5.0),  # 23.0F
                # 23:59 EST on Jan 15 -> IN
                _obs_feature("2026-01-16T04:59:00+00:00", 2.0),  # 35.6F
                # 00:00 EST on Jan 16 -> OUT
                _obs_feature("2026-01-16T05:00:00+00:00", 25.0),  # 77.0F
            ],
        }
        result = NWSFetcher._parse_observations("NYC", "2026-01-15", data)
        assert result.observed_high_f == 35.6
        assert result.observed_low_f == 23.0

    def test_no_observation_in_local_day_returns_none(self) -> None:
        """Station outage on the target day -> fail CLOSED.

        Every caller treats ``None`` as "hold / skip" (``factory.py``'s
        ``_resolve_outcome`` returns None, the trainers drop the row). Falling
        back to the wide window would fabricate a settlement, so absence must
        stay absent.
        """
        data = {
            "features": [
                _obs_feature("2026-01-14T19:00:00+00:00", 10.0, precip_mm=25.4, snow_mm=25.4),
                _obs_feature("2026-01-16T06:00:00+00:00", 15.0, precip_mm=25.4, snow_mm=25.4),
            ],
        }
        result = NWSFetcher._parse_observations("NYC", "2026-01-15", data)
        assert result.observed_high_f is None
        assert result.observed_low_f is None
        assert result.precipitation_in is None
        assert result.snowfall_in is None

    def test_observation_without_timestamp_is_dropped(self) -> None:
        """An observation with no parseable timestamp cannot be placed on a
        local day, so it is excluded rather than silently counted."""
        data = {
            "features": [
                _obs_feature(None, 30.0),  # no timestamp -> dropped
                _obs_feature("not-a-timestamp", 30.0),  # unparseable -> dropped
                _obs_feature("2026-01-15T19:00:00+00:00", 2.0),  # 35.6F
            ],
        }
        result = NWSFetcher._parse_observations("NYC", "2026-01-15", data)
        assert result.observed_high_f == 35.6

        only_untimestamped = {"features": [_obs_feature(None, 30.0)]}
        blank = NWSFetcher._parse_observations("NYC", "2026-01-15", only_untimestamped)
        assert blank.observed_high_f is None
        assert blank.observed_low_f is None

    def test_precip_and_snow_only_accrue_on_the_local_day(self) -> None:
        """The window-wide sum double-counts a neighbouring day's rain."""
        data = {
            "features": [
                _obs_feature("2026-01-14T19:00:00+00:00", 0.0, precip_mm=25.4, snow_mm=25.4),
                _obs_feature("2026-01-15T19:00:00+00:00", 0.0, precip_mm=25.4, snow_mm=25.4),
                _obs_feature("2026-01-16T06:00:00+00:00", 0.0, precip_mm=25.4, snow_mm=25.4),
            ],
        }
        result = NWSFetcher._parse_observations("NYC", "2026-01-15", data)
        # Exactly one inch / one inch — only the Jan 15 local observation counts.
        assert result.precipitation_in == 1.0
        assert result.snowfall_in == 1.0

    def test_station_timezone_is_per_city_not_eastern(self) -> None:
        """A Chicago station's day boundary is CST, not ET.

        2026-01-16T05:00Z is 23:00 CST on Jan 15 (IN for CHI) but 00:00 EST on
        Jan 16 (OUT for NYC). Hardcoding America/New_York gets CHI wrong.
        """
        data = {
            "features": [
                _obs_feature("2026-01-16T05:00:00+00:00", 10.0),  # 50.0F
                _obs_feature("2026-01-15T18:00:00+00:00", 2.0),  # 35.6F, in both
            ],
        }
        chi = NWSFetcher._parse_observations("CHI", "2026-01-15", data)
        assert chi.observed_high_f == 50.0, "23:00 CST on Jan 15 belongs to Jan 15"

        nyc = NWSFetcher._parse_observations("NYC", "2026-01-15", data)
        assert nyc.observed_high_f == 35.6, "00:00 EST on Jan 16 belongs to Jan 16"

    def test_dst_spring_forward_boundary(self) -> None:
        """2026-03-08 in America/New_York is a 23-HOUR local day.

        It ends at 2026-03-09T04:00Z (00:00 EDT), not 05:00Z. A fixed UTC-5
        offset would wrongly pull 04:30Z into Mar 8.
        """
        data = {
            "features": [
                _obs_feature("2026-03-09T03:30:00+00:00", 2.0),  # 23:30 EDT Mar 8 -> IN
                _obs_feature("2026-03-09T04:30:00+00:00", 30.0),  # 00:30 EDT Mar 9 -> OUT
                _obs_feature("2026-03-08T12:00:00+00:00", -5.0),  # 07:00 EST Mar 8 -> IN
            ],
        }
        result = NWSFetcher._parse_observations("NYC", "2026-03-08", data)
        assert result.observed_high_f == 35.6, "04:30Z belongs to Mar 9 under EDT"
        assert result.observed_low_f == 23.0

    def test_dst_fall_back_boundary(self) -> None:
        """2026-11-01 in America/New_York is a 25-HOUR local day.

        It ends at 2026-11-02T05:00Z (00:00 EST), not 04:00Z. A fixed UTC-4
        offset would wrongly push 04:30Z out of Nov 1.
        """
        data = {
            "features": [
                _obs_feature("2026-11-02T04:30:00+00:00", 10.0),  # 23:30 EST Nov 1 -> IN
                _obs_feature("2026-11-02T05:30:00+00:00", 30.0),  # 00:30 EST Nov 2 -> OUT
                _obs_feature("2026-11-01T12:00:00+00:00", -5.0),  # 08:00 EDT Nov 1 -> IN
            ],
        }
        result = NWSFetcher._parse_observations("NYC", "2026-11-01", data)
        assert result.observed_high_f == 50.0, "04:30Z on Nov 2 is still Nov 1 under EST"
        assert result.observed_low_f == 23.0

    def test_zulu_suffix_timestamps_parse(self) -> None:
        """NWS emits ``+00:00``; tolerate the ``Z`` spelling too."""
        data = {"features": [_obs_feature("2026-01-15T19:00:00Z", 2.0)]}
        result = NWSFetcher._parse_observations("NYC", "2026-01-15", data)
        assert result.observed_high_f == 35.6

    def test_unknown_city_timezone_fails_closed(self) -> None:
        """No timezone -> no way to know which observations belong to the day."""
        data = {"features": [_obs_feature("2026-01-15T19:00:00+00:00", 2.0)]}
        result = NWSFetcher._parse_observations("ZZZ", "2026-01-15", data)
        assert result.observed_high_f is None
        assert result.observed_low_f is None

    def test_unparseable_target_date_fails_closed(self) -> None:
        data = {"features": [_obs_feature("2026-01-15T19:00:00+00:00", 2.0)]}
        result = NWSFetcher._parse_observations("NYC", "not-a-date", data)
        assert result.observed_high_f is None

    def test_every_station_has_a_timezone(self) -> None:
        """A CITY_STATIONS entry with no timezone fails closed (never settles),
        so lock full coverage — a new city cannot ship half-wired."""
        from sibyl.domains.weather.station_tz import CITY_TIMEZONES, city_timezone

        missing = [c for c in CITY_STATIONS if c not in CITY_TIMEZONES]
        assert not missing, f"cities without a station timezone: {missing}"
        for city in CITY_STATIONS:
            assert city_timezone(city) is not None, city

    def test_phoenix_does_not_observe_dst(self) -> None:
        """America/Phoenix is a real per-city distinction, not a copy of Denver."""
        from datetime import UTC, datetime

        from sibyl.domains.weather.station_tz import city_timezone

        tz = city_timezone("PHX")
        assert tz is not None
        jan = datetime(2026, 1, 15, 20, tzinfo=UTC).astimezone(tz)
        jul = datetime(2026, 7, 15, 20, tzinfo=UTC).astimezone(tz)
        assert jan.utcoffset() == jul.utcoffset(), "Phoenix must not shift for DST"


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
