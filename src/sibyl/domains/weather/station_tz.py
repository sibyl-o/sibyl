"""Station-local timezones for the Kalshi weather cities.

Kalshi weather contracts settle on the observing station's **local calendar
day** (the same basis as the IEM ASOS daily archive rows that
``nws_fetcher._maybe_iem_fallback`` joins on by date string). Any code that
turns a stream of UTC-stamped observations into a "daily high/low" therefore
has to know which timezone draws the day boundary — and it is NOT one shared
timezone: our 15 stations span five distinct zones, one of which
(America/Phoenix) does not observe DST at all.

Uses the stdlib ``zoneinfo`` (already the repo's convention — see
``trading/festina/nyse_calendar.py``, ``positions/regime.py``); no new
dependency. DST transitions are handled by the tz database, so a
spring-forward day is correctly 23 hours long and a fall-back day 25.

Fail-closed: an unknown city returns ``None`` rather than a guess. A caller
that cannot resolve a timezone must not aggregate a day at all — the wrong
day boundary silently settles contracts and mislabels training rows.

Usage:
    tz = city_timezone("CHI")          # ZoneInfo("America/Chicago")
    local_day = ts_utc.astimezone(tz).date()
"""

from __future__ import annotations

import logging
from functools import cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

# Kalshi city code -> IANA timezone of that city's settlement station.
# Keys mirror ``nws_fetcher.CITY_STATIONS`` exactly; the pairing is locked by
# ``tests/unit/domains/weather/test_fetcher.py::test_every_station_has_a_timezone``
# so a new city cannot ship with a station but no day boundary.
# Cache-file timezone-basis marker (#20, 2026-08-06). The 2026-08-01 forecast-
# timezone fix moved every fetcher request onto the STATION-LOCAL day (this
# module's map); cache files written before it hold UTC-day aggregates and are
# structurally indistinguishable from clean ones — no field records the basis,
# so a reader "fails open" and would serve them if its TTL were ever disabled.
# New cache writes stamp this marker; loaders REFUSE files without it
# (fail-closed — a refusal is only a cache miss, the fetcher refetches on the
# correct basis). ~1,230 legacy files on gmk become inert without any sweep.
TZ_BASIS_STATION_LOCAL = "station_local"

CITY_TIMEZONES: dict[str, str] = {
    "NYC": "America/New_York",  # KNYC — Central Park
    "CHI": "America/Chicago",  # KORD — O'Hare
    "LAX": "America/Los_Angeles",  # KLAX
    "DFW": "America/Chicago",  # KDFW — Dallas/Fort Worth
    "DEN": "America/Denver",  # KDEN
    "MIA": "America/New_York",  # KMIA — Florida is Eastern, not Central
    "PHX": "America/Phoenix",  # KPHX — Arizona does NOT observe DST
    "SEA": "America/Los_Angeles",  # KSEA
    "ATL": "America/New_York",  # KATL
    "BOS": "America/New_York",  # KBOS
    "MSP": "America/Chicago",  # KMSP
    "DTW": "America/Detroit",  # KDTW — Eastern rules, own IANA zone
    "STL": "America/Chicago",  # KSTL
    "SFO": "America/Los_Angeles",  # KSFO
    "DCA": "America/New_York",  # KDCA — Washington Reagan National
}


@cache
def city_timezone(city: str) -> ZoneInfo | None:
    """Return the observing station's timezone, or ``None`` if unknown.

    ``None`` is returned for a city with no mapping AND for a mapped city
    whose zone is missing from the host tz database (a stripped container
    without ``tzdata``). Both are fail-closed: the caller must decline to
    aggregate a local day rather than fall back to UTC.
    """
    if not city:
        return None
    name = CITY_TIMEZONES.get(city.upper())
    if name is None:
        logger.warning("No station timezone for weather city %r", city)
        return None
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:  # pragma: no cover — host tzdata missing
        logger.warning("Timezone %s unavailable on this host (city %s)", name, city)
        return None
