"""Economic event calendar for prediction features.

Static FOMC, CPI, Jobs Report, and GDP release dates for 2024-2027.
These are published in advance by the Federal Reserve, BLS, and BEA
respectively.

Shared across domains (crypto, economics) that use event-proximity
features for prediction.

Usage:
    from sibyl.domains.shared.calendar import (
        days_until_next_fomc,
        hours_since_last_fomc,
        days_until_next_cpi,
        days_until_next_jobs,
        days_until_next_gdp,
        is_fomc_week,
        FOMC_DATES,
        CPI_DATES,
        JOBS_DATES,
        GDP_DATES,
    )
    dt = datetime(2025, 3, 18, 14, 0, tzinfo=UTC)
    days_until_next_fomc(dt, contract=CalendarContract.ET_CIVIL_DAY)  # 0 (FOMC day)
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from enum import Enum
from typing import Final

from sibyl.civil import Basis, civil_day

# FOMC announcement dates (statement release, typically ~2:00 PM ET).
# Two-day meetings end on these dates.  Only the announcement date matters.
# Source: https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
_FOMC_DATES: list[datetime] = [
    # 2024
    datetime(2024, 1, 31, 19, 0, tzinfo=UTC),  # 2:00 PM ET
    datetime(2024, 3, 20, 18, 0, tzinfo=UTC),
    datetime(2024, 5, 1, 18, 0, tzinfo=UTC),
    datetime(2024, 6, 12, 18, 0, tzinfo=UTC),
    datetime(2024, 7, 31, 18, 0, tzinfo=UTC),
    datetime(2024, 9, 18, 18, 0, tzinfo=UTC),
    datetime(2024, 11, 7, 19, 0, tzinfo=UTC),
    datetime(2024, 12, 18, 19, 0, tzinfo=UTC),
    # 2025
    datetime(2025, 1, 29, 19, 0, tzinfo=UTC),
    datetime(2025, 3, 19, 18, 0, tzinfo=UTC),
    datetime(2025, 5, 7, 18, 0, tzinfo=UTC),
    datetime(2025, 6, 18, 18, 0, tzinfo=UTC),
    datetime(2025, 7, 30, 18, 0, tzinfo=UTC),
    datetime(2025, 9, 17, 18, 0, tzinfo=UTC),
    datetime(2025, 10, 29, 18, 0, tzinfo=UTC),
    datetime(2025, 12, 17, 19, 0, tzinfo=UTC),
    # 2026 (8 meetings — official FOMC calendar)
    datetime(2026, 1, 28, 19, 0, tzinfo=UTC),  # Jan 27-28
    datetime(2026, 3, 18, 18, 0, tzinfo=UTC),  # Mar 17-18
    datetime(2026, 4, 29, 18, 0, tzinfo=UTC),  # Apr 28-29
    datetime(2026, 6, 17, 18, 0, tzinfo=UTC),  # Jun 16-17
    datetime(2026, 7, 29, 18, 0, tzinfo=UTC),  # Jul 28-29
    datetime(2026, 9, 16, 18, 0, tzinfo=UTC),  # Sep 15-16
    datetime(2026, 10, 28, 18, 0, tzinfo=UTC),  # Oct 27-28
    datetime(2026, 12, 9, 19, 0, tzinfo=UTC),  # Dec 8-9
    # 2027 (provisional — update when Fed publishes)
    datetime(2027, 1, 27, 19, 0, tzinfo=UTC),
    datetime(2027, 3, 17, 18, 0, tzinfo=UTC),
    datetime(2027, 5, 5, 18, 0, tzinfo=UTC),
    datetime(2027, 6, 16, 18, 0, tzinfo=UTC),
    datetime(2027, 7, 28, 18, 0, tzinfo=UTC),
    datetime(2027, 9, 15, 18, 0, tzinfo=UTC),
    datetime(2027, 10, 27, 18, 0, tzinfo=UTC),
    datetime(2027, 12, 15, 19, 0, tzinfo=UTC),
]

# CPI release dates (8:30 AM ET = 13:30 UTC in winter, 12:30 UTC in summer).
# Source: https://www.bls.gov/schedule/news_release/cpi.htm
_CPI_DATES: list[datetime] = [
    # 2024
    datetime(2024, 1, 11, 13, 30, tzinfo=UTC),
    datetime(2024, 2, 13, 13, 30, tzinfo=UTC),
    datetime(2024, 3, 12, 12, 30, tzinfo=UTC),
    datetime(2024, 4, 10, 12, 30, tzinfo=UTC),
    datetime(2024, 5, 15, 12, 30, tzinfo=UTC),
    datetime(2024, 6, 12, 12, 30, tzinfo=UTC),
    datetime(2024, 7, 11, 12, 30, tzinfo=UTC),
    datetime(2024, 8, 14, 12, 30, tzinfo=UTC),
    datetime(2024, 9, 11, 12, 30, tzinfo=UTC),
    datetime(2024, 10, 10, 12, 30, tzinfo=UTC),
    datetime(2024, 11, 13, 13, 30, tzinfo=UTC),
    datetime(2024, 12, 11, 13, 30, tzinfo=UTC),
    # 2025
    datetime(2025, 1, 15, 13, 30, tzinfo=UTC),
    datetime(2025, 2, 12, 13, 30, tzinfo=UTC),
    datetime(2025, 3, 12, 12, 30, tzinfo=UTC),
    datetime(2025, 4, 10, 12, 30, tzinfo=UTC),
    datetime(2025, 5, 13, 12, 30, tzinfo=UTC),
    datetime(2025, 6, 11, 12, 30, tzinfo=UTC),
    datetime(2025, 7, 15, 12, 30, tzinfo=UTC),
    datetime(2025, 8, 12, 12, 30, tzinfo=UTC),
    datetime(2025, 9, 10, 12, 30, tzinfo=UTC),
    datetime(2025, 10, 14, 12, 30, tzinfo=UTC),
    datetime(2025, 11, 12, 13, 30, tzinfo=UTC),
    datetime(2025, 12, 10, 13, 30, tzinfo=UTC),
    # 2026
    datetime(2026, 1, 13, 13, 30, tzinfo=UTC),
    datetime(2026, 2, 11, 13, 30, tzinfo=UTC),
    datetime(2026, 3, 11, 12, 30, tzinfo=UTC),
    datetime(2026, 4, 14, 12, 30, tzinfo=UTC),
    datetime(2026, 5, 12, 12, 30, tzinfo=UTC),
    datetime(2026, 6, 10, 12, 30, tzinfo=UTC),
    datetime(2026, 7, 14, 12, 30, tzinfo=UTC),
    datetime(2026, 8, 12, 12, 30, tzinfo=UTC),
    datetime(2026, 9, 15, 12, 30, tzinfo=UTC),
    datetime(2026, 10, 13, 12, 30, tzinfo=UTC),
    datetime(2026, 11, 12, 13, 30, tzinfo=UTC),
    datetime(2026, 12, 10, 13, 30, tzinfo=UTC),
    # 2027 (estimated — update when BLS publishes)
    datetime(2027, 1, 13, 13, 30, tzinfo=UTC),
    datetime(2027, 2, 10, 13, 30, tzinfo=UTC),
    datetime(2027, 3, 10, 12, 30, tzinfo=UTC),
    datetime(2027, 4, 13, 12, 30, tzinfo=UTC),
    datetime(2027, 5, 12, 12, 30, tzinfo=UTC),
    datetime(2027, 6, 10, 12, 30, tzinfo=UTC),
    datetime(2027, 7, 13, 12, 30, tzinfo=UTC),
    datetime(2027, 8, 11, 12, 30, tzinfo=UTC),
    datetime(2027, 9, 14, 12, 30, tzinfo=UTC),
    datetime(2027, 10, 13, 12, 30, tzinfo=UTC),
    datetime(2027, 11, 10, 13, 30, tzinfo=UTC),
    datetime(2027, 12, 10, 13, 30, tzinfo=UTC),
]

# Cap for "days until" features — events further away have negligible impact
_MAX_DAYS = 30

# The bare `_ET = ZoneInfo("America/New_York")` that used to sit here is gone
# with it: a loose zone constant is the shortest path to the next unnamed civil
# day, since `something.astimezone(_ET).date()` is then one line away and reads
# as correct. It is only the shortest path, not the only one — `Basis` exposes
# `.zone`, so the zone remains reachable by anyone who wants it. The enforcement
# is the ratchet; deleting the alias just removes the easy accident.


class CalendarContract(Enum):
    """Which model's trained contract a calendar feature is being computed for.

    These features are produced by TWO trainers that do not agree, and both
    products are deployed, so there is no single correct answer — only the answer
    each model was trained on. Passing the wrong one is a train/serve skew.

    ``INSTANT`` — elapsed time from the statement instant, with a strict ``>``.
    What ``domains/crypto`` trains on, because crypto's trainer builds features
    through this same Python extractor. Train and serve are consistent here, and
    "correcting" it would CREATE a skew rather than remove one.

    ``ET_CIVIL_DAY`` — the whole Eastern civil day, compared inclusively. What
    ``economics/bayesian/train_economics_v3.R`` trains on: it works in R ``Date``
    objects with no timezone anywhere, so the meeting day yields 0 for its entire
    civil day and the ISO week is the week of that date.

    The keyword is required and has no default. A default would silently hand one
    model the other's contract, which is exactly the defect this enum exists to
    make impossible to write by accident. For the same reason a value that is not
    a member of this enum — ``None``, the raw string ``"et_civil_day"``, a member
    added later — raises rather than falling through to one of the two branches.
    """

    INSTANT = "instant"
    ET_CIVIL_DAY = "et_civil_day"


def _is_civil_day(contract: CalendarContract) -> bool:
    """True for ``ET_CIVIL_DAY``, False for ``INSTANT``, raise for anything else.

    An implicit ``else`` would hand a stray value — a config string, ``None``, or
    a member added to the enum later — crypto's contract silently, returning
    plausible numbers computed for the wrong model. That is the exact defect this
    enum exists to prevent, so mis-specification fails closed the way omission
    already does.
    """
    if contract is CalendarContract.ET_CIVIL_DAY:
        return True
    if contract is CalendarContract.INSTANT:
        return False
    raise TypeError(f"contract must be a CalendarContract member, got {contract!r}")


#: The calendar these features belong to, named rather than assumed (ADR-029 R2).
#: R3 picks the basis by the SUBJECT of the decision: these values feed the
#: economics posterior serving Kalshi economics contracts, which settle on the US
#: Eastern civil day — not an NYSE trading session, which is what `NYSE_SESSION`
#: is for. The two share a rule, so no value distinguishes them and only the name
#: records which question was asked.
#:
#: Not `_FOMC_BASIS`: `_et_day` serves the CPI releases too, and a name narrower
#: than its users is how the next caller talks itself into a second constant.
_CALENDAR_BASIS: Final = Basis.KALSHI_ET


def _et_day(dt: datetime) -> date:
    """The Eastern civil day ``dt`` falls on, under :data:`_CALENDAR_BASIS`.

    The guard stays local because its message is domain-specific — a served
    feature must not depend on which host the daemon runs on — which makes
    ``civil_day``'s own naive check unreachable from here. For any plain
    ``datetime`` the two are the same predicate: ``dt.utcoffset()`` is defined as
    ``dt.tzinfo.utcoffset(dt)``, so each reduces to the other.

    They part company on ``datetime`` SUBCLASSES, which can override
    ``utcoffset()`` and so answer the first form while their ``tzinfo`` answers
    the second differently. Both directions are constructible and both are
    tested. An override that CLAIMS an offset its tzinfo denies passes this
    guard and is refused by ``civil_day`` — the safe direction, since the
    pre-change expression answered it with a date derived from the override
    rather than from any real zone. An override that DENIES one its tzinfo would
    give is refused here and would have been answered by ``civil_day`` — so this
    guard is the stricter of the two, which is the direction worth keeping.

    No call site in this tree passes a subclass: the economics extractor types
    ``as_of`` as ``datetime``, and equities — the domain that does work in
    pandas — is on the INSTANT contract and never reaches this function. A test
    measures ``pandas.Timestamp`` anyway, because it is the subclass a future
    caller would most plausibly hand in, and it is unaffected: its
    ``utcoffset()`` agrees with its ``tzinfo``.
    """
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(
            "calendar features require an aware datetime; a naive one would be read "
            "in the host's timezone, making the served feature depend on where the "
            "daemon runs. The INSTANT contract has always raised on naive input."
        )
    return civil_day(dt, _CALENDAR_BASIS)


def _meeting_days(instants: list[datetime]) -> list[date]:
    return sorted({_et_day(d) for d in instants})


def days_until_next_fomc(dt: datetime, *, contract: CalendarContract) -> int:
    """Days until the next FOMC announcement, capped at 30.

    See :class:`CalendarContract`. Under ``ET_CIVIL_DAY`` this reproduces
    ``train_economics_v3.R``'s ``min(30, min(FOMC_DATES[FOMC_DATES >= d]) - d)``
    exactly, so the meeting day reads 0 for its whole civil day.
    """
    if _is_civil_day(contract):
        day = _et_day(dt)
        future = [m for m in _meeting_days(_FOMC_DATES) if m >= day]
        return min((future[0] - day).days, _MAX_DAYS) if future else _MAX_DAYS
    for fomc in _FOMC_DATES:
        if fomc > dt:
            delta = (fomc - dt).total_seconds() / 86400.0
            return min(int(delta), _MAX_DAYS)
    return _MAX_DAYS


def hours_since_last_fomc(dt: datetime, *, contract: CalendarContract) -> float:
    """Hours since the most recent FOMC announcement, capped at 720.

    Under ``ET_CIVIL_DAY`` the value is a whole number of days times 24, because
    R's ``difftime`` between two ``Date`` objects always is. The meeting day
    therefore reads 0.0 for its whole civil day, not a rising count from 14:00 ET.
    """
    if _is_civil_day(contract):
        day = _et_day(dt)
        past = [m for m in _meeting_days(_FOMC_DATES) if m <= day]
        return min((day - past[-1]).days * 24.0, 720.0) if past else 720.0
    last = None
    for fomc in _FOMC_DATES:
        if fomc <= dt:
            last = fomc
        else:
            break
    if last is None:
        return 720.0
    hours = (dt - last).total_seconds() / 3600.0
    return min(hours, 720.0)


def is_fomc_week(dt: datetime, *, contract: CalendarContract) -> bool:
    """True if ``dt`` falls in the same ISO week as an FOMC announcement.

    Under ``INSTANT`` the week is the UTC instant's, which rolls into Monday at
    20:00 ET — so the flag turns on a week early on Sunday evenings. Under
    ``ET_CIVIL_DAY`` it is the week of the Eastern civil date, which is what
    ``format(d, "%G-%V")`` computes in training.
    """
    if _is_civil_day(contract):
        ref = _et_day(dt).isocalendar()[:2]
        return any(m.isocalendar()[:2] == ref for m in _meeting_days(_FOMC_DATES))
    ref = dt.isocalendar()[:2]
    for fomc in _FOMC_DATES:
        if fomc.isocalendar()[:2] == ref:
            return True
    return False


def days_until_next_cpi(dt: datetime, *, contract: CalendarContract) -> int:
    """Days until the next CPI release, capped at 30. See :class:`CalendarContract`."""
    if _is_civil_day(contract):
        day = _et_day(dt)
        future = [m for m in _meeting_days(_CPI_DATES) if m >= day]
        return min((future[0] - day).days, _MAX_DAYS) if future else _MAX_DAYS
    for cpi in _CPI_DATES:
        if cpi > dt:
            delta = (cpi - dt).total_seconds() / 86400.0
            return min(int(delta), _MAX_DAYS)
    return _MAX_DAYS


# Jobs Report / Non-Farm Payroll dates (first Friday of month, 8:30 AM ET).
# 8:30 AM ET = 13:30 UTC in winter (EST), 12:30 UTC in summer (EDT).
# Source: https://www.bls.gov/schedule/news_release/empsit.htm
_JOBS_DATES: list[datetime] = [
    # 2024
    datetime(2024, 1, 5, 13, 30, tzinfo=UTC),
    datetime(2024, 2, 2, 13, 30, tzinfo=UTC),
    datetime(2024, 3, 8, 13, 30, tzinfo=UTC),
    datetime(2024, 4, 5, 12, 30, tzinfo=UTC),
    datetime(2024, 5, 3, 12, 30, tzinfo=UTC),
    datetime(2024, 6, 7, 12, 30, tzinfo=UTC),
    datetime(2024, 7, 5, 12, 30, tzinfo=UTC),
    datetime(2024, 8, 2, 12, 30, tzinfo=UTC),
    datetime(2024, 9, 6, 12, 30, tzinfo=UTC),
    datetime(2024, 10, 4, 12, 30, tzinfo=UTC),
    datetime(2024, 11, 1, 12, 30, tzinfo=UTC),
    datetime(2024, 12, 6, 13, 30, tzinfo=UTC),
    # 2025
    datetime(2025, 1, 10, 13, 30, tzinfo=UTC),
    datetime(2025, 2, 7, 13, 30, tzinfo=UTC),
    datetime(2025, 3, 7, 13, 30, tzinfo=UTC),
    datetime(2025, 4, 4, 12, 30, tzinfo=UTC),
    datetime(2025, 5, 2, 12, 30, tzinfo=UTC),
    datetime(2025, 6, 6, 12, 30, tzinfo=UTC),
    datetime(2025, 7, 3, 12, 30, tzinfo=UTC),
    datetime(2025, 8, 1, 12, 30, tzinfo=UTC),
    datetime(2025, 9, 5, 12, 30, tzinfo=UTC),
    datetime(2025, 10, 3, 12, 30, tzinfo=UTC),
    datetime(2025, 11, 7, 13, 30, tzinfo=UTC),
    datetime(2025, 12, 5, 13, 30, tzinfo=UTC),
    # 2026
    datetime(2026, 1, 9, 13, 30, tzinfo=UTC),
    datetime(2026, 2, 6, 13, 30, tzinfo=UTC),
    datetime(2026, 3, 6, 13, 30, tzinfo=UTC),
    datetime(2026, 4, 3, 12, 30, tzinfo=UTC),
    datetime(2026, 5, 1, 12, 30, tzinfo=UTC),
    datetime(2026, 6, 5, 12, 30, tzinfo=UTC),
    datetime(2026, 7, 2, 12, 30, tzinfo=UTC),
    datetime(2026, 8, 7, 12, 30, tzinfo=UTC),
    datetime(2026, 9, 4, 12, 30, tzinfo=UTC),
    datetime(2026, 10, 2, 12, 30, tzinfo=UTC),
    datetime(2026, 11, 6, 13, 30, tzinfo=UTC),
    datetime(2026, 12, 4, 13, 30, tzinfo=UTC),
    # 2027 (estimated — update when BLS publishes)
    datetime(2027, 1, 8, 13, 30, tzinfo=UTC),
    datetime(2027, 2, 5, 13, 30, tzinfo=UTC),
    datetime(2027, 3, 5, 13, 30, tzinfo=UTC),
    datetime(2027, 4, 2, 12, 30, tzinfo=UTC),
    datetime(2027, 5, 7, 12, 30, tzinfo=UTC),
    datetime(2027, 6, 4, 12, 30, tzinfo=UTC),
    datetime(2027, 7, 2, 12, 30, tzinfo=UTC),
    datetime(2027, 8, 6, 12, 30, tzinfo=UTC),
    datetime(2027, 9, 3, 12, 30, tzinfo=UTC),
    datetime(2027, 10, 1, 12, 30, tzinfo=UTC),
    datetime(2027, 11, 5, 13, 30, tzinfo=UTC),
    datetime(2027, 12, 3, 13, 30, tzinfo=UTC),
]

# GDP Advance Estimate release dates (8:30 AM ET, ~last week of month
# following quarter end: Jan, Apr, Jul, Oct).
# 8:30 AM ET = 13:30 UTC in winter (EST), 12:30 UTC in summer (EDT).
# Source: https://www.bea.gov/news/schedule
_GDP_DATES: list[datetime] = [
    # 2024
    datetime(2024, 1, 25, 13, 30, tzinfo=UTC),  # Q4 2023 advance
    datetime(2024, 4, 25, 12, 30, tzinfo=UTC),  # Q1 2024 advance
    datetime(2024, 7, 25, 12, 30, tzinfo=UTC),  # Q2 2024 advance
    datetime(2024, 10, 30, 12, 30, tzinfo=UTC),  # Q3 2024 advance
    # 2025
    datetime(2025, 1, 30, 13, 30, tzinfo=UTC),  # Q4 2024 advance
    datetime(2025, 4, 30, 12, 30, tzinfo=UTC),  # Q1 2025 advance
    datetime(2025, 7, 30, 12, 30, tzinfo=UTC),  # Q2 2025 advance
    datetime(2025, 10, 29, 12, 30, tzinfo=UTC),  # Q3 2025 advance
    # 2026
    datetime(2026, 1, 29, 13, 30, tzinfo=UTC),  # Q4 2025 advance
    datetime(2026, 4, 29, 12, 30, tzinfo=UTC),  # Q1 2026 advance
    datetime(2026, 7, 29, 12, 30, tzinfo=UTC),  # Q2 2026 advance
    datetime(2026, 10, 28, 12, 30, tzinfo=UTC),  # Q3 2026 advance
    # 2027 (estimated — update when BEA publishes)
    datetime(2027, 1, 28, 13, 30, tzinfo=UTC),  # Q4 2026 advance
    datetime(2027, 4, 28, 12, 30, tzinfo=UTC),  # Q1 2027 advance
    datetime(2027, 7, 28, 12, 30, tzinfo=UTC),  # Q2 2027 advance
    datetime(2027, 10, 27, 12, 30, tzinfo=UTC),  # Q3 2027 advance
]

# Public aliases for use by EventCalendar and external consumers
FOMC_DATES: list[datetime] = _FOMC_DATES
CPI_DATES: list[datetime] = _CPI_DATES
JOBS_DATES: list[datetime] = _JOBS_DATES
GDP_DATES: list[datetime] = _GDP_DATES


def days_until_next_jobs(dt: datetime) -> int:
    """Days until the next Jobs Report (Non-Farm Payroll).  Capped at 30."""
    for jobs in _JOBS_DATES:
        if jobs > dt:
            delta = (jobs - dt).total_seconds() / 86400.0
            return min(int(delta), _MAX_DAYS)
    return _MAX_DAYS


def days_until_next_gdp(dt: datetime) -> int:
    """Days until the next GDP advance release.  Capped at 30."""
    for gdp in _GDP_DATES:
        if gdp > dt:
            delta = (gdp - dt).total_seconds() / 86400.0
            return min(int(delta), _MAX_DAYS)
    return _MAX_DAYS
