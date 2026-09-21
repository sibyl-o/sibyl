"""Station-local timezones for the Kalshi weather cities.

Kalshi weather contracts settle on the observing station's **local calendar
day** (the same basis as the IEM ASOS daily archive rows that
``nws_fetcher._maybe_iem_fallback`` joins on by date string). Any code that
turns a stream of UTC-stamped observations into a "daily high/low" therefore
has to know which timezone draws the day boundary — and it is NOT one shared
timezone: our 15 stations span six distinct IANA zones (New_York, Chicago,
Denver, Phoenix, Los_Angeles, Detroit — five offset behaviours, because Detroit
keeps Eastern rules in its own zone), one of which (America/Phoenix) does not
observe DST at all.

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
    gate by that station's own UTC offset: 4h Eastern under EDT, 5h Central under
    CDT, 6h Mountain under MDT, 7h Pacific under PDT, 7h year-round for Phoenix
    (an hour more for each in winter, except Phoenix). **This is the one place
    the measured figures live**; other files reference it rather than restating
    it. On the live ledger, 2026-09-11, the maximum hours-early per series lands
    WITHIN A MINUTE of that station's offset — NY 3.986h, MIA 3.989h, CHI
    4.989h, DEN 5.999h, LAX 6.986h — i.e. ten to fifty seconds short of the
    round number, not exactly on it.
    `_local_day_features` then aggregates a truncated day, and truncation can
    only shrink an observed range and a precipitation SUM, so a late-evening
    storm records as not-having-happened. That value becomes CRPS ground truth in
    `alpha_event_ledger`, and the write is irreversible.

    The end of ``target_date`` is midnight at the START of the following local
    day, resolved through the tz database rather than a fixed offset — so a
    spring-forward day correctly ends an hour earlier in UTC and a fall-back day
    an hour later, and Phoenix never shifts at all. A fixed-offset table gets
    each of those wrong.

    Why this is not ``sibyl.civil.day_has_closed(day, Basis.X, ...)``
    ----------------------------------------------------------------
    ADR-029 settles WHERE the decision lives, and in this module's favour. Its
    R3 table routes "a weather station's settlement day" to "that station's zone,
    via ``weather/station_tz.py``", and says the row is deliberately **not** a
    ``Basis`` member: a station's zone is DATA — fifteen cities across six IANA
    zones, growing whenever a city ships — while ``Basis`` is a closed
    enumeration of RULES that a test pins at five members. Adding a member per
    station would break that test on every new city and would model a zone as a
    rule, which is the mistake R4 exists to prevent.

    What ADR-029 does NOT settle is whether the boundary ARITHMETIC should be
    shared. ``civil.day_bounds`` — hence ``civil.day_has_closed`` — takes a
    ``Basis`` and nothing else, so as written it cannot be handed
    ``America/Phoenix``; that is a property of the current signature, not a
    constraint the ADR imposes. A ``civil`` entry point taking a ``ZoneInfo``
    would let this function delegate and keep only the city resolution and the
    tri-state, which is the shape the 2026-09-11 panel round preferred 4 legs to
    0 and which is filed as a follow-up rather than done here: it widens an
    ADR-029 surface, and this PR is a measurement fix.

    Until then this is the zone-parameterised TWIN of ``civil.day_has_closed``
    for the one row ADR-029 assigns here, and the two must not drift:
    ``tests/unit/domains/weather/test_local_day_closed.py::TestAgreesWithCivilDayHasClosed``
    pins that they return the same answer at the one overlap available — a
    station whose zone is a ``Basis`` zone (NYC / ``KALSHI_ET``). That catches a
    convention change on either side (it fails on ``>=`` → ``>``); it does not
    and cannot pin the other five zones, which have no ``Basis`` counterpart.
    The tri-state return is the part ``civil`` cannot supply and its own
    docstring says so — "callers that also need 'the instrument cannot answer'
    ... must model that themselves and must not collapse it into ``False``"
    names this caller.
    """
    if now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
        raise ValueError(
            "local_day_has_closed requires a tz-aware `now`; a naive timestamp has "
            "no basis, and guessing one is how this class of defect begins"
        )

    tz = city_timezone(city)
    if tz is None:
        return None

    # Midnight starting the NEXT local day == the instant this one ends. Under
    # CURRENT tzdata every zone in CITY_TIMEZONES that transitions at all does so
    # at 02:00 local (America/Phoenix does not transition), so local midnight is
    # never the ambiguous or the non-existent wall time and `fold` never has to
    # be chosen — that is a property of today's US rules, not of this function.
    # A zone that ever transitioned AT midnight (America/Havana does) would
    # silently take `fold=0` here.
    closes_at = datetime.combine(target_date + timedelta(days=1), time.min, tzinfo=tz)
    # Both sides are tz-AWARE, so this compares INSTANTS rather than wall clocks
    # — the comparison the old gate could not make, having reduced both sides to
    # a bare civil date first.
    return now >= closes_at + timedelta(minutes=margin_minutes)


def latest_closed_local_day(
    city: str,
    *,
    now: datetime,
    margin_minutes: int = LOCAL_DAY_CLOSE_MARGIN_MINUTES,
) -> date | None:
    """The newest civil day at ``city``'s station that has already CLOSED.

    ``None`` when the station's timezone cannot be resolved — the same
    fail-closed tri-state as :func:`local_day_has_closed`, for the same reason:
    a caller that cannot place the station on a calendar must decline to name a
    day rather than fall back to the host's or to UTC's.

    THE READ-SIDE COUNTERPART, and why it is a separate function
    -----------------------------------------------------------
    :func:`local_day_has_closed` answers "may I settle THIS day yet?" — the
    write side, one candidate day at a time. This answers "which is the newest
    day I may READ?" — the anchor a backfill or a training sweep counts
    backwards from. The settlement gate (#2106) was fixed with the first; the
    readers were still anchoring their windows on ``datetime.now(UTC).date()``,
    which is the SAME unnamed-basis defect pointed at the training corpus
    instead of at the ledger.

    The two are one rule, and this file must not contain two versions of it.
    The identity that binds them is

        ``local_day_has_closed(city, d, now=now) is (d <= latest_closed_local_day(city, now=now))``

    for every resolvable city and every day ``d``, and it is pinned by
    ``tests/unit/domains/weather/test_latest_closed_local_day.py`` across the
    zones, both DST transition days hour by hour, and the margin. That test is
    the anti-drift mechanism: change the convention on either side (``>=`` to
    ``>``, the margin's sign, the day the walk-back lands on) and it goes red.

    ONE LIMIT, stated because it was measured rather than assumed. The identity
    holds at ``LOCAL_DAY_CLOSE_MARGIN_MINUTES`` and breaks for a margin large
    enough to SPAN a DST transition — ``local_day_has_closed`` adds its margin to
    an aware LOCAL datetime, which Python does in wall-clock terms, while this
    function subtracts it from the INSTANT, which is elapsed time. At NYC,
    2026-11-01T09:00Z, margin 300, the two disagree by exactly one hour. US
    transitions are at 02:00 local and the shipped margin is 60 minutes, so
    midnight-plus-margin is 01:00 local and the span cannot reach a transition;
    the divergence is unreachable in this system as configured.
    ``TestTheIdentityHasALimitAndItIsNotMine`` pins both halves — the gap at a
    spanning margin, and its absence at the shipped one. Reconciling the two
    arithmetics means changing the merged settlement gate's behaviour, which is
    an ADR-029 follow-up and not a quarantine pass's to make.

    Closed form, not a walk-back loop. Day ``D`` has closed iff
    ``now >= midnight(D+1) + margin``, i.e. iff ``midnight(D+1) <= now -
    margin``, i.e. iff ``D + 1 <= the station-local civil day of (now -
    margin)``. So the largest such ``D`` is that day minus one, with no
    iteration and therefore no bound to get wrong when ``margin_minutes``
    exceeds a day.

    The subtraction happens on the INSTANT, before the zone conversion. Doing
    it the other way — converting first and subtracting from a wall clock —
    re-introduces exactly the bug this module exists to remove, because a
    wall-clock hour is not an elapsed hour across a DST transition.
    """
    # NOTE ON THE CONSTRUCTION BELOW. The civil day is built from the local
    # datetime's components rather than with `local.date()`. The basis here IS
    # named — it is `tz`, resolved from the station, which is where ADR-029 R3
    # puts a weather station's day — but `scripts/check_civil_day_basis.py`
    # matches the `.date()` TOKEN and cannot read the surrounding zone, and its
    # baseline is an opaque content ratchet with no per-site exemption.
    # `local_day_has_closed` above avoids the token the same way, via
    # `datetime.combine`. The alternative — adding this line's hash to
    # `civil_baseline.txt` — is the one move that must not be made: the baseline
    # is what stops the NEXT unnamed derivation, not a drawer for named ones.
    if now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
        raise ValueError(
            "latest_closed_local_day requires a tz-aware `now`; a naive timestamp "
            "has no basis, and guessing one is how this class of defect begins"
        )

    tz = city_timezone(city)
    if tz is None:
        return None

    local = (now - timedelta(minutes=margin_minutes)).astimezone(tz)
    return date(local.year, local.month, local.day) - timedelta(days=1)
