"""When an economics contract's outcome is determined.

One source for two readers:

* the settler (``cli/factory._make_economics_settler``) waits for
  :func:`expected_release_date` before it attempts a cpi/payrolls/gdp settle, and
  uses :data:`FOMC_MEETINGS` for fed decisions;
* the live trader's universe filter (``LiveTrader._contract_event_date``) drops a
  contract whose outcome is already determined. Before 2026-10-10 that filter
  read only ``target_date``/``game_date``, which no economics contract carries. So
  the economics book's curated list, frozen since 07-16, kept pricing July–September
  events that had already been decided (2026-10-10 Live-page triage).

The two readers need different dates. :func:`expected_release_date` is the
settler's EARLIEST attempt, and that is safe there only because the settler then
checks that the data was actually published. Used to drop contracts, it is too
early: BLS printed December 2025 payrolls on 2026-01-09, not on the "first Friday"
of 01-02, and the BEA's Q2 2026 advance GDP lands on 07-30, not the 28th. A
contract dropped before its release loses its most informative trading days.
:func:`resolution_date` therefore returns a date by which the outcome is CERTAINLY
known (PR #2530 review).
"""

from __future__ import annotations

import calendar
from datetime import date, timedelta
from typing import Any

#: FOMC announcement days (the second day of each two-day meeting). Source:
#: federalreserve.gov/monetarypolicy/fomccalendars.htm. Update yearly; the
#: settler warns once per year past the last year here.
FOMC_MEETINGS: dict[int, tuple[date, ...]] = {
    2026: (
        date(2026, 1, 28), date(2026, 3, 18), date(2026, 4, 29), date(2026, 6, 17),
        date(2026, 7, 29), date(2026, 9, 16), date(2026, 10, 28), date(2026, 12, 9),
    ),
    2027: (
        date(2027, 1, 27), date(2027, 3, 17), date(2027, 4, 28), date(2027, 6, 16),
        date(2027, 7, 28), date(2027, 9, 22), date(2027, 11, 3), date(2027, 12, 15),
    ),
    2028: (
        date(2028, 1, 26), date(2028, 3, 22), date(2028, 5, 3), date(2028, 6, 14),
        date(2028, 7, 26), date(2028, 9, 20), date(2028, 11, 1), date(2028, 12, 13),
    ),
}  # fmt: skip


def expected_release_date(contract_type: str, year: int, month: int) -> date | None:
    """The settler's EARLIEST settle attempt for an economics contract.

    Conservative-early dates; the settler's data-presence check is the real gate:
      cpi      → 13th of month-after the data month
      payrolls → first Friday of month-after the data month
      gdp      → 28th of month-after the quarter-end month

    Returns None if the contract type is unsupported. NOT a drop date: see
    :func:`resolution_date`.
    """
    next_month = month + 1
    next_year = year
    if next_month > 12:
        next_month = 1
        next_year += 1

    if contract_type == "cpi":
        return date(next_year, next_month, 13)
    if contract_type == "payrolls":
        first = date(next_year, next_month, 1)
        # weekday(): Mon=0 .. Fri=4 .. Sun=6
        offset = (4 - first.weekday()) % 7
        return first + timedelta(days=offset)
    if contract_type == "gdp":
        # BEA advance estimate lands ~the 30th of the month after quarter end
        # (Q2 -> late Jul). 28th is a cheap earliest-attempt pre-filter; the
        # real gate is the GDPC1 data-presence guard (parquet only has the
        # quarter's row once BEA publishes and the FRED ingest lands it).
        return date(next_year, next_month, 28)
    return None


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def resolution_date(contract_type: str | None, extra: dict[str, Any]) -> date | None:
    """A date by which the contract's outcome is CERTAINLY determined, or None.

    It errs late, never early:

    * cpi / payrolls / gdp: the last day of the month after the data month (or the
      quarter-end month for gdp). The scheduled release falls inside that month.
      A government shutdown can push a release past it, and that is the one
      known early case.
    * fed_decision / fed_combo: that month's FOMC announcement day from
      :data:`FOMC_MEETINGS`. A month with no listed meeting falls back to its last
      day.
    * rate_cuts (``…-26DEC31``): the last day of its month.

    Anything else returns None, and the caller keeps the contract (fail-open).
    """
    year, month = extra.get("year"), extra.get("month")
    if not isinstance(year, int) or not isinstance(month, int) or not 1 <= month <= 12:
        return None
    if contract_type in ("cpi", "payrolls", "gdp"):
        ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
        return _month_end(ny, nm)
    if contract_type in ("fed_decision", "fed_combo"):
        meetings = [d for d in FOMC_MEETINGS.get(year, ()) if d.month == month]
        return meetings[0] if meetings else _month_end(year, month)
    if contract_type == "rate_cuts":
        return _month_end(year, month)
    return None
