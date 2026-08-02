"""The forecast side must ask Open-Meteo for the STATION'S local day.

Open-Meteo buckets its ``daily`` aggregates in the REQUESTED ``timezone``, and
resolves ``start_date``/``end_date`` for ``hourly`` series in that same frame.
Settlement aggregates observations over the station's local calendar day
(``nws_fetcher._local_day_features`` via ``station_tz.city_timezone``), so a
forecast requested on a different boundary is paired against an observation of
a different 24 hours — ``bias_trainer`` then fits a pure day-misalignment term
on top of the real model bias, and the XGBoost features inherit it.

Every fetcher here used to hardcode ``America/New_York``, which is wrong by 1h
for CHI/DFW/MSP/STL, 2h for DEN, and 3h for LAX/SEA/SFO/PHX.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.weather.data.ecmwf_fetcher import ECMWFFetcher
from sibyl.domains.weather.data.ensemble_fetcher import EnsembleFetcher
from sibyl.domains.weather.data.gem_fetcher import GEMFetcher
from sibyl.domains.weather.data.hrrr_fetcher import HRRRFetcher
from sibyl.domains.weather.data.multi_model_ensemble import MultiSourceEnsembleAggregator
from sibyl.domains.weather.data.openmeteo_fetcher import (
    CITY_COORDS,
    OpenMeteoFetcher,
    request_timezone,
)

_DAILY_PAYLOAD = {
    "daily": {
        "time": ["2026-01-15"],
        "temperature_2m_max": [70.0],
        "temperature_2m_min": [50.0],
    }
}
_HOURLY_PAYLOAD = {"hourly": {"precipitation": [0.0] * 24}}

_DATE = "2026-01-15"


def _stub_client(payload: dict) -> AsyncMock:
    """An httpx.AsyncClient stand-in that records ``get`` kwargs."""
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = payload
    resp.raise_for_status = MagicMock()
    client = AsyncMock()
    client.get.return_value = resp
    return client


def _params(client: AsyncMock) -> dict:
    assert client.get.await_count == 1, "expected exactly one outgoing request"
    return client.get.call_args.kwargs["params"]


# ------------------------------------------------------------------
# One capture helper per outgoing request in the forecast data layer.
# Each issues exactly one stubbed request and returns its query params.
# ------------------------------------------------------------------


async def _cap_gfs_forecast(city: str) -> dict:
    f = OpenMeteoFetcher()
    f._client = _stub_client(_DAILY_PAYLOAD)
    await f.fetch_forecast(city, _DATE)
    return _params(f._client)


async def _cap_gfs_historical(city: str) -> dict:
    f = OpenMeteoFetcher()
    f._client = _stub_client(_DAILY_PAYLOAD)
    await f.fetch_historical_forecast(city, _DATE)
    return _params(f._client)


async def _cap_gfs_hourly_precip(city: str) -> dict:
    f = OpenMeteoFetcher()
    f._client = _stub_client(_HOURLY_PAYLOAD)
    await f.fetch_hourly_precip(city, _DATE)
    return _params(f._client)


async def _cap_hrrr_forecast(city: str) -> dict:
    f = HRRRFetcher()
    f._client = _stub_client(_DAILY_PAYLOAD)
    await f.fetch_forecast(city, _DATE)
    return _params(f._client)


async def _cap_hrrr_historical(city: str) -> dict:
    f = HRRRFetcher()
    f._client = _stub_client(_DAILY_PAYLOAD)
    await f.fetch_historical_forecast(city, _DATE)
    return _params(f._client)


async def _cap_ecmwf_forecast(city: str) -> dict:
    f = ECMWFFetcher()
    f._client = _stub_client(_DAILY_PAYLOAD)
    await f.fetch_forecast(city, _DATE)
    return _params(f._client)


async def _cap_ecmwf_historical(city: str) -> dict:
    f = ECMWFFetcher()
    f._client = _stub_client(_DAILY_PAYLOAD)
    await f.fetch_historical_forecast(city, _DATE)
    return _params(f._client)


async def _cap_gem_forecast(city: str) -> dict:
    f = GEMFetcher()
    f._client = _stub_client(_DAILY_PAYLOAD)
    await f.fetch_forecast(city, _DATE)
    return _params(f._client)


async def _cap_gem_historical(city: str) -> dict:
    f = GEMFetcher()
    f._client = _stub_client(_DAILY_PAYLOAD)
    await f.fetch_historical_forecast(city, _DATE)
    return _params(f._client)


async def _cap_ensemble(city: str) -> dict:
    f = EnsembleFetcher()
    f._client = _stub_client(_DAILY_PAYLOAD)
    await f.fetch(city, _DATE)
    return _params(f._client)


async def _cap_nam(city: str) -> dict:
    agg = MultiSourceEnsembleAggregator()
    await agg._gfs.close()
    await agg._ecmwf.close()
    await agg._direct.aclose()
    agg._direct = _stub_client(_DAILY_PAYLOAD)
    await agg._fetch_nam(city, _DATE)
    return _params(agg._direct)


# (label, capture) for every Open-Meteo request the forecast layer issues.
_CALL_SITES: list[tuple[str, Callable[[str], Awaitable[dict]]]] = [
    ("gfs.fetch_forecast", _cap_gfs_forecast),
    ("gfs.fetch_historical_forecast", _cap_gfs_historical),
    ("gfs.fetch_hourly_precip", _cap_gfs_hourly_precip),
    ("hrrr.fetch_forecast", _cap_hrrr_forecast),
    ("hrrr.fetch_historical_forecast", _cap_hrrr_historical),
    ("ecmwf.fetch_forecast", _cap_ecmwf_forecast),
    ("ecmwf.fetch_historical_forecast", _cap_ecmwf_historical),
    ("gem.fetch_forecast", _cap_gem_forecast),
    ("gem.fetch_historical_forecast", _cap_gem_historical),
    ("ensemble.fetch", _cap_ensemble),
    ("multi_model.nam", _cap_nam),
]

_IDS = [label for label, _ in _CALL_SITES]


class TestRequestTimezoneResolver:
    """``request_timezone`` is the single seam every call site goes through."""

    @pytest.mark.parametrize(
        ("city", "expected"),
        [
            ("NYC", "America/New_York"),
            ("LAX", "America/Los_Angeles"),
            ("SEA", "America/Los_Angeles"),
            ("SFO", "America/Los_Angeles"),
            ("DEN", "America/Denver"),
            ("PHX", "America/Phoenix"),  # no DST — a real per-city distinction
            ("CHI", "America/Chicago"),
            ("DFW", "America/Chicago"),
            ("MSP", "America/Chicago"),
            ("STL", "America/Chicago"),
            ("DTW", "America/Detroit"),
            ("MIA", "America/New_York"),
        ],
    )
    def test_resolves_the_station_zone(self, city: str, expected: str) -> None:
        assert request_timezone(city) == expected

    def test_lowercase_city_resolves(self) -> None:
        assert request_timezone("lax") == "America/Los_Angeles"

    def test_unknown_city_is_not_silently_eastern(self) -> None:
        """An unresolvable city must NOT inherit the old Eastern default."""
        tz = request_timezone("TOKYO")
        assert tz != "America/New_York"
        assert tz == "auto"

    def test_unknown_city_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        """'Not silently' is part of the contract — the fallback is loud."""
        with caplog.at_level(logging.WARNING):
            request_timezone("ZZZ")
        warned = [
            r.getMessage()
            for r in caplog.records
            if r.name == "sibyl.domains.weather.data.openmeteo_fetcher"
            and r.levelno >= logging.WARNING
        ]
        assert warned, "the auto fallback must not be silent"
        assert any("ZZZ" in m and "auto" in m for m in warned)

    def test_every_forecast_city_has_a_timezone(self) -> None:
        """A CITY_COORDS entry with no timezone would fall back to ``auto``,
        decoupling the forecast day boundary from the settlement map. Lock
        full coverage so a new forecast city cannot ship half-wired."""
        from sibyl.domains.weather.station_tz import CITY_TIMEZONES

        missing = [c for c in CITY_COORDS if c not in CITY_TIMEZONES]
        assert not missing, f"forecast cities without a station timezone: {missing}"


class TestOutgoingRequestTimezone:
    """Assert on the wire params of every Open-Meteo request we issue."""

    @pytest.mark.parametrize(("label", "capture"), _CALL_SITES, ids=_IDS)
    async def test_pacific_city_requests_pacific_day(
        self, label: str, capture: Callable[[str], Awaitable[dict]]
    ) -> None:
        params = await capture("LAX")
        assert params["timezone"] == "America/Los_Angeles", (
            f"{label} bucketed LAX on {params['timezone']!r}"
        )

    @pytest.mark.parametrize(("label", "capture"), _CALL_SITES, ids=_IDS)
    async def test_mountain_city_requests_mountain_day(
        self, label: str, capture: Callable[[str], Awaitable[dict]]
    ) -> None:
        params = await capture("DEN")
        assert params["timezone"] == "America/Denver", (
            f"{label} bucketed DEN on {params['timezone']!r}"
        )

    @pytest.mark.parametrize(("label", "capture"), _CALL_SITES, ids=_IDS)
    async def test_no_site_hardcodes_eastern_for_a_western_city(
        self, label: str, capture: Callable[[str], Awaitable[dict]]
    ) -> None:
        """The regression itself: Eastern for a non-Eastern station."""
        params = await capture("SEA")
        assert params["timezone"] != "America/New_York", f"{label} still hardcodes Eastern"

    @pytest.mark.parametrize(("label", "capture"), _CALL_SITES, ids=_IDS)
    async def test_eastern_city_still_requests_eastern(
        self, label: str, capture: Callable[[str], Awaitable[dict]]
    ) -> None:
        """Guard against over-correcting every site to ``auto``."""
        params = await capture("NYC")
        assert params["timezone"] == "America/New_York", (
            f"{label} bucketed NYC on {params['timezone']!r}"
        )

    @pytest.mark.parametrize(("label", "capture"), _CALL_SITES, ids=_IDS)
    async def test_unresolvable_timezone_does_not_become_eastern(
        self,
        label: str,
        capture: Callable[[str], Awaitable[dict]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Simulate CITY_TIMEZONES drift: coords exist, timezone does not.

        The old code sent Eastern (a fixed 3h error for LAX). The fix sends
        ``auto``, which Open-Meteo resolves from the lat/lon already in the
        request — geographically correct, never a fixed offset error.
        """
        monkeypatch.setattr(
            "sibyl.domains.weather.data.openmeteo_fetcher.city_timezone",
            lambda _city: None,
        )
        params = await capture("LAX")
        assert params["timezone"] != "America/New_York", f"{label} fell back to Eastern"
        assert params["timezone"] == "auto"
        # The coordinates ``auto`` resolves from must actually be present.
        assert params["latitude"] == CITY_COORDS["LAX"][0]
        assert params["longitude"] == CITY_COORDS["LAX"][1]
