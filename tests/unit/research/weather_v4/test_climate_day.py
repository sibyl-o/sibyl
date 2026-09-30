"""The v4 clocks (FALSIFIER_PREREG rev 3 §1): the LST climate day and the 10:00-local cutoff.

The climate day is 00:00-24:00 local STANDARD time: under DST it displays as 01:00-01:00
wall. It is NOT ``station_tz``'s civil day, which follows the wall clock. Both clocks take
the station's IANA zone (R1's), never a city name.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from sibyl.research.weather_v4 import climate_day as cd


def _z(y, m, d, h=0):
    return datetime(y, m, d, h, tzinfo=UTC)


@pytest.mark.parametrize(
    ("tz", "day", "start"),
    [
        # The prereg's worked example: CHI on a DST day.
        ("America/Chicago", date(2026, 7, 15), _z(2026, 7, 15, 6)),
        ("America/Chicago", date(2026, 1, 15), _z(2026, 1, 15, 6)),  # standard time: the same
        ("America/Phoenix", date(2026, 7, 15), _z(2026, 7, 15, 7)),  # no DST at all
        ("America/New_York", date(2026, 7, 15), _z(2026, 7, 15, 5)),
        ("America/Denver", date(2026, 7, 15), _z(2026, 7, 15, 7)),
        ("America/Los_Angeles", date(2026, 7, 15), _z(2026, 7, 15, 8)),
        # The transition days are still exactly 24 h of standard time.
        ("America/Chicago", date(2026, 3, 8), _z(2026, 3, 8, 6)),
        ("America/Chicago", date(2026, 11, 1), _z(2026, 11, 1, 6)),
    ],
)
def test_the_climate_day_is_local_standard_midnight_to_midnight(tz, day, start):
    assert cd.climate_day_utc(tz, day) == (start, start + timedelta(hours=24))


def test_under_dst_the_climate_day_displays_as_one_am_to_one_am():
    start, end = cd.climate_day_utc("America/Chicago", date(2026, 7, 15))
    wall = ZoneInfo("America/Chicago")
    assert (start.astimezone(wall).hour, end.astimezone(wall).hour) == (1, 1)


@pytest.mark.parametrize(
    ("tz", "day", "cutoff"),
    [
        ("America/Chicago", date(2026, 7, 15), _z(2026, 7, 15, 15)),  # the prereg's example
        ("America/Chicago", date(2026, 1, 15), _z(2026, 1, 15, 16)),  # wall clock, not LST
        ("America/Phoenix", date(2026, 7, 15), _z(2026, 7, 15, 17)),
        ("America/New_York", date(2026, 7, 15), _z(2026, 7, 15, 14)),
    ],
)
def test_the_cutoff_is_ten_oclock_wall_time(tz, day, cutoff):
    assert cd.cutoff_utc(tz, day) == cutoff


@pytest.mark.parametrize(
    "day", [date(2026, 7, 15), date(2026, 1, 15), date(2026, 3, 8), date(2026, 11, 1)]
)
def test_the_cutoff_is_the_v3_scorers_cutoff_wherever_both_are_defined(day):
    # ONE definition of the 10:00-local cutoff: v3's forecast_cutoff_utc is keyed by city
    # (and knows 15), this one by the station's zone; on every city both know, they agree.
    from sibyl.domains.weather.station_tz import CITY_TIMEZONES
    from sibyl.research.weather_fitness import forecast_cutoff_utc

    for code, tz in CITY_TIMEZONES.items():
        assert cd.cutoff_utc(tz, day) == forecast_cutoff_utc(day, code), code


def test_an_unknown_zone_is_refused():
    with pytest.raises(ValueError, match="Mars/Olympus"):
        cd.climate_day_utc("Mars/Olympus", date(2026, 7, 15))
