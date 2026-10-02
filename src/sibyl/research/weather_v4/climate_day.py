"""The v4 clocks (FALSIFIER_PREREG rev 3 §1): the LST climate day and the 10:00-local cutoff.

THE CLIMATE DAY is 00:00-24:00 local STANDARD time, the zone's fixed standard offset, so
under DST it displays as 01:00-01:00 wall (the prereg's worked example: CHI 2026-07-15 is
06:00Z-06:00Z). It is NOT ``domains/weather/station_tz.py``'s day, which is the CIVIL (wall
clock) local day that weather_v2's frozen paths use. Phase 1 implements the LST day here as a
provisional R3, because the falsifier's floor needs it before D2.

THE CUTOFF is 10:00 WALL time in the station's zone. It is the same instant as v3's
``research.weather_fitness.forecast_cutoff_utc`` on every city that function knows (a test
pins the equality); this one takes the zone itself, because 19 of the 24 series' cities are
unknown to v3's city map.

Both take the station's IANA zone as a string (R1's ``VENUE_STATIONS`` row), never a city.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

#: FALSIFIER_PREREG rev 3 §1; equal to weather_fitness.FORECAST_CUTOFF_LOCAL (pinned by test).
CUTOFF_LOCAL = time(10, 0)


def _zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"unknown IANA zone {tz_name!r}") from None


def climate_day_utc(tz_name: str, day: date) -> tuple[datetime, datetime]:
    """``[start, end)`` of ``day``'s climate day in UTC: 24 h of local STANDARD time."""
    zone = _zone(tz_name)
    noon = datetime.combine(day, time(12), tzinfo=zone)
    standard = noon.utcoffset() - noon.dst()  # type: ignore[operator]
    start = datetime.combine(day, time(0), tzinfo=UTC) - standard
    return start, start + timedelta(hours=24)


def cutoff_utc(tz_name: str, day: date) -> datetime:
    """The UTC instant of 10:00 wall time in the zone on ``day``."""
    return datetime.combine(day, CUTOFF_LOCAL, tzinfo=_zone(tz_name)).astimezone(UTC)
