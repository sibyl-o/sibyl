"""When an economics contract's outcome is determined.

One source for two readers:

* the settler (``cli/factory._make_economics_settler``) waits for
  :func:`expected_release_date` before it settles a cpi/payrolls/gdp contract;
* the live trader's universe filter (``LiveTrader._contract_event_date``) drops a
  contract whose outcome is already determined. Before 2026-10-10 that filter
  read only ``target_date``/``game_date``, which no economics contract carries. So
  the economics book's curated list, frozen since 07-16, kept pricing July–September
  events that had already been decided (2026-10-10 Live-page triage).
"""

from __future__ import annotations

import calendar
from datetime import date, timedelta
from typing import Any


def expected_release_date(contract_type: str, year: int, month: int) -> date | None:
    """Hardcoded release-date schedule for economics contracts.

    Conservative dates ("definitely-released-by"):
      cpi      → 13th of month-after the data month
      payrolls → first Friday of month-after the data month
      gdp      → 28th of month-after the quarter-end month

    Returns None if the contract type is unsupported.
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


def resolution_date(contract_type: str | None, extra: dict[str, Any]) -> date | None:
    """The date by which the contract's outcome is determined, or None if unknown.

    * cpi / payrolls / gdp: :func:`expected_release_date`.
    * fed_decision / fed_combo: the last day of the meeting month. The meeting falls
      inside that month, so this errs late, never early.
    * rate_cuts (``…-26DEC31``): the last day of its month.

    Anything else returns None, and the caller keeps the contract (fail-open).
    """
    year, month = extra.get("year"), extra.get("month")
    if not isinstance(year, int) or not isinstance(month, int) or not 1 <= month <= 12:
        return None
    if contract_type in ("cpi", "payrolls", "gdp"):
        return expected_release_date(contract_type, year, month)
    if contract_type in ("fed_decision", "fed_combo", "rate_cuts"):
        return date(year, month, calendar.monthrange(year, month)[1])
    return None
