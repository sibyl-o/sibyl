"""What day is it? — the one place that question is answered.

A civil day is a function of two things: an instant, and a calendar. Python's
``date`` carries the result and discards the calendar. So
``datetime.now(UTC).date()`` and ``datetime.now(ET).date()`` both produce a
``date``, they compare equal with ``==``, and nothing at the type level, the lint
level, or the review level notices that they answer different questions.

Measured on this deployment, 2026-09-07 — "today" is currently three days:

===================================  ==========================================
ask                                  answer
===================================  ==========================================
Python, ``date.today()``             ``America/New_York`` (the host zone)
Postgres, ``::date`` / CURRENT_DATE  ``UTC`` (``SHOW TimeZone``)
CI, ``date.today()``                 ``UTC`` (no workflow sets ``TZ``)
===================================  ==========================================

One process asking what day it is gets one answer from Python and a different one
from its own database, for four to five hours out of every twenty-four. That is
not hypothetical: ``execution/live_trader.py`` compares a Python-derived ET ticker
date against a Postgres ``::date`` and pads the comparison with
``BETWEEN %s::date - 1 AND %s::date + 1``. The padding is not defensive breadth —
it is exactly the width of the UTC-versus-ET gap, applied because the code has no
way to say which day it means.

A timezone is not a trading calendar
------------------------------------

The correction that matters most, and the one a naive "just name the zone" design
gets wrong. CME trade dates roll at 17:00 America/Chicago on the **previous**
calendar day, so a Sunday 22:30 UTC instant is civil Sunday in Chicago and belongs
to Monday's trade date. Both values would carry the same zone, so a type that
merely carried a ``ZoneInfo`` could not tell them apart.

A :class:`Basis` therefore names *the rule*, not the zone: a zone **and** the
offset at which its day begins. ``KALSHI_ET`` and ``CME_TRADE_DATE`` are different
bases even though the second is not even in the first's zone.

The rule
--------

Instants are UTC. Every civil day names its basis at the point of decision, and
the basis is chosen by the *subject* of the decision — never by the host, never by
what the storage layer happens to use, never by convenience. There is no default
and no ambient basis; that is the whole point.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Final
from zoneinfo import ZoneInfo

if TYPE_CHECKING:  # pragma: no cover - typing only
    import pandas as pd

__all__ = [
    "Basis",
    "DayCount",
    "business_days_between",
    "civil_day",
    "civil_day_index",
    "day_bounds",
    "day_has_closed",
    "minus_business_days",
    "today",
]

_ET: Final = ZoneInfo("America/New_York")
_CT: Final = ZoneInfo("America/Chicago")
_UTC: Final = _dt.UTC


@dataclass(frozen=True, eq=False)
class _Rule:
    """A zone plus the local wall-clock offset at which its day begins.

    ``day_start`` is a ``timedelta`` from local midnight. Zero for an ordinary
    civil day; negative for a session day that opens the previous evening.

    ``eq=False`` is load-bearing, not style. With value equality, ``Enum``
    ALIASES any member whose value compares equal to an earlier one — and
    ``ZoneInfo`` caches instances, so ``_Rule(_ET)`` written twice is the same
    value. The first version of this file declared five bases and produced three:
    ``NYSE_SESSION`` silently became ``KALSHI_ET`` and ``INTERNAL_UTC.name``
    returned ``"VENUE_UTC"``. In a contract whose entire purpose is NAMING the
    calendar, two of the five names did not exist. Identity semantics keep each
    declared basis a distinct member.
    """

    zone: ZoneInfo
    day_start: _dt.timedelta = _dt.timedelta(0)


class Basis(Enum):
    """Which calendar a day belongs to.

    Chosen by the subject of the decision. The three non-Eastern members exist
    because a single-zone rule would be wrong for them, which is exactly why this
    is an enumeration of rules rather than a default plus exceptions.
    """

    #: Kalshi contract days, US sports game days, OCC option expiries, and any
    #: other decision whose venue settles on the US Eastern civil day.
    KALSHI_ET = _Rule(_ET)
    #: An NYSE session, for a decision about a trading day rather than a contract.
    NYSE_SESSION = _Rule(_ET)
    #: CME trade date. The session opens 17:00 CT the PREVIOUS calendar day, so a
    #: Sunday-evening instant belongs to Monday. This is why a basis is a rule and
    #: not a zone: `CME_TRADE_DATE` and a plain Chicago civil day share a zone and
    #: disagree about the day for seven hours out of every twenty-four.
    CME_TRADE_DATE = _Rule(_CT, -_dt.timedelta(hours=7))
    #: A venue that publishes on UTC — Bybit funding, on-chain data.
    VENUE_UTC = _Rule(ZoneInfo("UTC"))
    #: An internal accounting window with no venue behind it: an LLM spend cap, a
    #: log-rotation age. UTC is a *choice* here, declared rather than inherited.
    INTERNAL_UTC = _Rule(ZoneInfo("UTC"))

    @property
    def zone(self) -> ZoneInfo:
        return self.value.zone


def civil_day(instant: _dt.datetime, basis: Basis) -> _dt.date:
    """The day ``instant`` belongs to under ``basis``.

    Raises on a naive datetime. A naive instant has no position on any timeline,
    so every answer would be a guess, and guessing is the failure this module
    exists to remove.
    """
    if instant.tzinfo is None or instant.tzinfo.utcoffset(instant) is None:
        raise ValueError(
            f"civil_day needs an aware instant; got naive {instant!r}. A naive "
            "datetime carries no zone, so the day it belongs to is unknowable."
        )
    local = instant.astimezone(basis.value.zone)
    return (local - basis.value.day_start).date()


def civil_day_index(index: pd.DatetimeIndex, basis: Basis) -> pd.DatetimeIndex:
    """:func:`civil_day` for a pandas index: which day each entry belongs to.

    Returns a tz-AWARE ``DatetimeIndex`` carrying one distinct label per civil
    day — midnight, in ``basis``'s zone, of the day each entry belongs to. Two
    indexes derived on the same basis therefore compare, intersect and join by
    day whatever instants they were built from.

    Aware rather than the naive midnights a "date" suggests, because stripping
    the zone is how this repo got here. ``tz_localize(None)`` leaves a value
    that looks comparable to anything and carries no calendar, so two values
    labelling the SAME day silently fail to compare equal when they were
    stripped from different clocks. That is issue #2108 exactly: an NYSE daily
    bar stripped to ``2024-07-18 04:00:00`` and the Kenneth French factor row
    for the same session at ``2024-07-18 00:00:00`` intersect to nothing, with
    no error and no warning. Keeping the zone on the value keeps ADR-029's R2
    attached to an index the way it is already attached to a scalar.

    A NAIVE index is localized into ``basis`` rather than refused, which is not
    the guess :func:`civil_day` declines to make. A naive *instant* has no
    position on any timeline; a naive *daily* index is a published contract in
    its own right — the French factor files are distributed exactly that way,
    and so is every ``bdate_range``. It is normalized first so that a stray
    time-of-day cannot survive as a second, invisible basis.

    ``normalize()`` is the one operation here the ADR-029 ratchet cannot check
    (it is correct if and only if the index's zone is right, a runtime
    property). It is correct here because the line above it is what makes the
    zone right, and it is named.
    """
    import pandas as pd  # noqa: PLC0415 - deliberately local: the scalar contract
    # above is imported by the kill switch and by scripts that have no other use
    # for pandas, and this module is otherwise stdlib-only.

    if not isinstance(index, pd.DatetimeIndex):
        raise TypeError(
            f"civil_day_index needs a DatetimeIndex; got {type(index).__name__} "
            f"with dtype {getattr(index, 'dtype', '?')}. An object-dtype index of "
            "date-like values has no zone to read, so the day it names would be a "
            "guess — parse it first."
        )
    zone = basis.value.zone
    local = index.normalize().tz_localize(zone) if index.tz is None else index.tz_convert(zone)
    return (local - basis.value.day_start).normalize()


def today(basis: Basis, *, now: _dt.datetime | None = None) -> _dt.date:
    """Today under ``basis``. ``now`` is the clock seam for tests."""
    return civil_day(now or _dt.datetime.now(_UTC), basis)


def day_bounds(day: _dt.date, basis: Basis) -> tuple[_dt.datetime, _dt.datetime]:
    """``[start, end)`` as UTC instants.

    DST-correct through tzdata rather than a fixed offset, so a spring-forward day
    is 23 hours and a fall-back day 25. This is what replaces the two hardcoded
    ``_NY_MIDNIGHT_UTC_HOUR = 4`` constants, which are right in EDT and an hour
    wrong in EST.

    It is also the only sanctioned way to compare a civil day against instants:
    widen the day into an interval rather than narrowing the instant into a day.
    Narrowing is where a basis gets dropped.
    """
    zone = basis.value.zone
    offset = basis.value.day_start
    start_local = _dt.datetime.combine(day, _dt.time(0, 0), tzinfo=zone) + offset
    end_local = _dt.datetime.combine(day + _dt.timedelta(days=1), _dt.time(0, 0), tzinfo=zone)
    end_local += offset
    return start_local.astimezone(_UTC), end_local.astimezone(_UTC)


def day_has_closed(
    day: _dt.date,
    basis: Basis,
    *,
    now: _dt.datetime,
    margin: _dt.timedelta = _dt.timedelta(0),
) -> bool:
    """Has ``day`` finished under ``basis``, as of ``now``?

    ``margin`` delays the answer past the boundary, for a source whose last
    observation of a day is published after that day ends.

    Callers that also need "the instrument cannot answer" — a station with no
    known zone, say — must model that themselves and must not collapse it into
    ``False``. Settling early and settling on an unanswerable question are
    different mistakes, and only one of them is recoverable.
    """
    _, end = day_bounds(day, basis)
    return now >= end + margin


class DayCount(Enum):
    """Which days count as business days.

    ``WEEKDAY`` is Mon-Fri and models no holidays. ``NYSE`` uses the exchange
    calendar. There is no default anywhere this is accepted, because the six
    existing copies of this arithmetic in the tree all silently mean ``WEEKDAY``
    and callers should have to say so — today is Labor Day and all six count it as
    a business day.
    """

    WEEKDAY = "weekday"
    NYSE = "nyse"


def _nyse_table_span() -> tuple[int, int]:
    from sibyl.trading.festina.nyse_calendar import _FULL_HOLIDAYS

    years = {d.year for d in _FULL_HOLIDAYS}
    return min(years), max(years)


def _is_business_day(d: _dt.date, count: DayCount) -> bool:
    # A pandas Timestamp or a datetime is not equal to — and does not hash like —
    # a date, so it would miss every holiday-set membership test and silently
    # answer weekends-only. With 45 `.dt.date` sites in this tree that is not
    # hypothetical.
    if isinstance(d, _dt.datetime):
        d = d.date()
    if d.weekday() >= 5:
        return False
    if count is DayCount.WEEKDAY:
        return True
    lo, hi = _nyse_table_span()
    if not (lo <= d.year <= hi):
        # Refusing is the whole point. The holiday table is hardcoded, and
        # answering outside it means every holiday in the range reads as a
        # trading day — Christmas 2019 included. A backtest would get day counts
        # inflated by exactly the holiday count, with no error anywhere. That is
        # the silencing direction, and it ranks above the noise of a raise.
        raise ValueError(
            f"DayCount.NYSE has no holiday data for {d.year}; the table covers "
            f"{lo}-{hi}. Answering here would count {d.year}'s market holidays as "
            "trading days. Extend the table or pass DayCount.WEEKDAY explicitly."
        )
    from sibyl.trading.festina.nyse_calendar import is_trading_day

    return bool(is_trading_day(d))


def business_days_between(a: _dt.date, b: _dt.date, *, count: DayCount) -> int:
    """Business days in ``[a, b)``, negative if ``b`` precedes ``a``.

    ``count`` is required and has no default. See :class:`DayCount`.
    """
    if a == b:
        return 0
    sign = 1 if b > a else -1
    lo, hi = (a, b) if b > a else (b, a)
    n = 0
    d = lo
    while d < hi:
        if _is_business_day(d, count):
            n += 1
        d += _dt.timedelta(days=1)
    return sign * n


def minus_business_days(d: _dt.date, n: int, *, count: DayCount) -> _dt.date:
    """The date ``n`` business days before ``d``. ``count`` is required."""
    if n < 0:
        raise ValueError(f"n must be non-negative; got {n}")
    out = d
    remaining = n
    while remaining > 0:
        out -= _dt.timedelta(days=1)
        if _is_business_day(out, count):
            remaining -= 1
    return out
