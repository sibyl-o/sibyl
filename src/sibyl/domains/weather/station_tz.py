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
from datetime import date, datetime, time, timedelta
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


#: How long after local midnight the settlement gate waits.
#:
#: The last routine METAR of a local civil day is typically stamped :53 and is
#: published after it, so opening the gate at exactly local midnight races the
#: final observation of the day being settled. An hour is generous against that
#: without materially delaying settlement, and it errs toward WAITING — which is
#: the safe direction, because a day settled early writes an irreversible wrong
#: `realized_value` while a day settled late writes the right one.
LOCAL_DAY_CLOSE_MARGIN_MINUTES = 60


def local_day_has_closed(
    city: str,
    target_date: date,
    *,
    now: datetime,
    margin_minutes: int = LOCAL_DAY_CLOSE_MARGIN_MINUTES,
) -> bool | None:
    """Has ``city``'s local civil day for ``target_date`` finished?

    ``True`` yes, ``False`` still running, ``None`` the station's timezone could
    not be resolved. Those are three different claims and the caller must not
    collapse them: ``False`` says the day is live, ``None`` says the instrument
    cannot answer, and settling on either is wrong for different reasons.

    This exists because the settlement sweep asked ``datetime.now(UTC).date()``
    instead. Kalshi weather settles on the OBSERVING STATION's local civil day —
    this module's opening docstring says exactly that — so a UTC rule opens the
    gate |station offset| hours early: 4h Eastern under EDT, 6h Central, 7h
    Pacific, 7h year-round for Phoenix. `_local_day_features` then aggregates a
    truncated day, and truncation can only shrink an observed range and a
    precipitation SUM, so a late-evening storm records as not-having-happened.
    That value becomes CRPS ground truth in `alpha_event_ledger`, and the write
    is irreversible.

    The end of ``target_date`` is midnight at the START of the following local
    day, resolved through the tz database rather than a fixed offset — so a
    spring-forward day correctly ends an hour earlier in UTC and a fall-back day
    an hour later, and Phoenix never shifts at all. A fixed-offset table gets
    each of those wrong.

    Why this is not ``sibyl.civil.day_has_closed(day, Basis.X, ...)``
    ----------------------------------------------------------------
    ADR-029 settles it explicitly, and in this module's favour. Its R3 table
    routes "a weather station's settlement day" to "that station's zone, via
    ``weather/station_tz.py``", and says the row is deliberately **not** a
    ``Basis`` member: a station's zone is DATA — fifteen cities across five
    zones, growing whenever a city ships — while ``Basis`` is a closed
    enumeration of RULES that a test pins at five members. Adding a member per
    station would break that test on every new city and would model a zone as a
    rule, which is the mistake R4 exists to prevent.

    ``civil.day_bounds`` (hence ``civil.day_has_closed``) only accepts a
    ``Basis``, so it cannot be handed ``America/Phoenix`` at all. This function
    is therefore the zone-parameterised TWIN of ``civil.day_has_closed`` for the
    one row ADR-029 assigns here, and the two must not drift:
    ``tests/unit/domains/weather/test_local_day_closed.py::TestAgreesWithCivilDayHasClosed``
    pins that they return the same answer for a station whose zone is a
    ``Basis`` zone. The tri-state return is the part ``civil`` cannot supply and
    its own docstring says so — "callers that also need 'the instrument cannot
    answer' ... must model that themselves and must not collapse it into
    ``False``" names this caller.
    """
    if now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
        raise ValueError(
            "local_day_has_closed requires a tz-aware `now`; a naive timestamp has "
            "no basis, and guessing one is how this class of defect begins"
        )

    tz = city_timezone(city)
    if tz is None:
        return None

    # Midnight starting the NEXT local day == the instant this one ends. US DST
    # transitions occur at 02:00 local, so local midnight is never the ambiguous
    # or non-existent wall time; `.astimezone` resolves it against the tz db.
    closes_at = datetime.combine(target_date + timedelta(days=1), time.min, tzinfo=tz)
    # Both sides are tz-AWARE, so this compares INSTANTS rather than wall clocks
    # — the comparison the old gate could not make, having reduced both sides to
    # a bare civil date first.
    return now >= closes_at + timedelta(minutes=margin_minutes)
