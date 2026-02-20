"""Economic event calendar for prediction features.

Static FOMC and CPI release dates for 2024-2027.  These are published
in advance by the Federal Reserve and BLS respectively.

Shared across domains (crypto, economics) that use event-proximity
features for prediction.

Usage:
    from sibyl.domains.shared.calendar import (
        days_until_next_fomc,
        hours_since_last_fomc,
        days_until_next_cpi,
        is_fomc_week,
    )
    dt = datetime(2025, 3, 18, 14, 0, tzinfo=UTC)
    days_until_next_fomc(dt)  # 0 (FOMC day)
"""

from __future__ import annotations

from datetime import UTC, datetime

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
    # 2026
    datetime(2026, 1, 28, 19, 0, tzinfo=UTC),
    datetime(2026, 3, 18, 18, 0, tzinfo=UTC),
    datetime(2026, 5, 6, 18, 0, tzinfo=UTC),
    datetime(2026, 6, 17, 18, 0, tzinfo=UTC),
    datetime(2026, 7, 29, 18, 0, tzinfo=UTC),
    datetime(2026, 9, 16, 18, 0, tzinfo=UTC),
    datetime(2026, 10, 28, 18, 0, tzinfo=UTC),
    datetime(2026, 12, 16, 19, 0, tzinfo=UTC),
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


def days_until_next_fomc(dt: datetime) -> int:
    """Days until the next FOMC announcement.  Capped at 30."""
    for fomc in _FOMC_DATES:
        if fomc > dt:
            delta = (fomc - dt).total_seconds() / 86400.0
            return min(int(delta), _MAX_DAYS)
    return _MAX_DAYS


def hours_since_last_fomc(dt: datetime) -> float:
    """Hours since the most recent FOMC announcement.  Capped at 720 (30 days)."""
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


def is_fomc_week(dt: datetime) -> bool:
    """True if dt falls in the same ISO week as an FOMC announcement."""
    dt_week = dt.isocalendar()[:2]  # (year, week)
    for fomc in _FOMC_DATES:
        if fomc.isocalendar()[:2] == dt_week:
            return True
    return False


def days_until_next_cpi(dt: datetime) -> int:
    """Days until the next CPI release.  Capped at 30."""
    for cpi in _CPI_DATES:
        if cpi > dt:
            delta = (cpi - dt).total_seconds() / 86400.0
            return min(int(delta), _MAX_DAYS)
    return _MAX_DAYS
