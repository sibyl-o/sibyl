"""Minimal NYSE calendar — closed days + half-day closes (2024-2027).

Used by ``forward_returns._normalize`` to anchor observations to the
correct prior trading session close, avoiding the forward-looking leak
that the May 2 audit flagged on UTC-midnight snapping.

We hand-roll instead of pulling ``pandas_market_calendars`` because:
  1. We only need 4 years of dates (historical training 2022-2024 +
     production 2025-2026 + buffer 2027).
  2. The dep adds ~5MB and a new uv-lock regen for deploy.
  3. The list is short and stable — NYSE publishes years in advance.

Update by appending to the constants below when 2028+ is needed.
Source: NYSE official 2024-2027 calendar
(https://www.nyse.com/markets/hours-calendars).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo

# Eastern timezone (handles EST/EDT automatically when used with .astimezone).
# We rely on the standard library's zoneinfo to avoid extra deps.
try:
    from zoneinfo import ZoneInfo

    _NY: tzinfo = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover — only on systems without tzdata
    # Fallback to a fixed UTC-5 offset (incorrect during DST but never
    # produces a worse result than the pre-fix UTC-midnight snap).
    _NY = timezone(timedelta(hours=-5))

#: The last date whose holidays and half days are listed below. Past it,
#: ``is_trading_day`` knows weekends only and would silently treat a holiday as a
#: session. Extend the tables, then move this date, before it lapses:
#: ``tests/unit/trading/festina/test_nyse_calendar_coverage.py`` fails from
#: ``COVERAGE_WARN_DAYS`` before it, and equities ingestion logs a WARNING.
COVERAGE_END = date(2027, 12, 31)
COVERAGE_WARN_DAYS = 90


def coverage_days_left(today: date) -> int:
    """Days from ``today`` (an ET civil day) to ``COVERAGE_END``; negative once past."""
    return (COVERAGE_END - today).days


# NYSE-closed days (full holidays). All dates are in ET.
_FULL_HOLIDAYS: frozenset[date] = frozenset(
    {
        # 2024
        date(2024, 1, 1),  # New Year's Day
        date(2024, 1, 15),  # MLK Day
        date(2024, 2, 19),  # Presidents' Day
        date(2024, 3, 29),  # Good Friday
        date(2024, 5, 27),  # Memorial Day
        date(2024, 6, 19),  # Juneteenth
        date(2024, 7, 4),  # Independence Day
        date(2024, 9, 2),  # Labor Day
        date(2024, 11, 28),  # Thanksgiving
        date(2024, 12, 25),  # Christmas
        # 2025
        date(2025, 1, 1),
        date(2025, 1, 9),  # Carter funeral national day of mourning
        date(2025, 1, 20),  # MLK Day
        date(2025, 2, 17),  # Presidents' Day
        date(2025, 4, 18),  # Good Friday
        date(2025, 5, 26),  # Memorial Day
        date(2025, 6, 19),  # Juneteenth
        date(2025, 7, 4),  # Independence Day
        date(2025, 9, 1),  # Labor Day
        date(2025, 11, 27),  # Thanksgiving
        date(2025, 12, 25),  # Christmas
        # 2026
        date(2026, 1, 1),
        date(2026, 1, 19),  # MLK Day
        date(2026, 2, 16),  # Presidents' Day
        date(2026, 4, 3),  # Good Friday
        date(2026, 5, 25),  # Memorial Day
        date(2026, 6, 19),  # Juneteenth
        date(2026, 7, 3),  # Independence Day (observed; Jul 4 is Sat)
        date(2026, 9, 7),  # Labor Day
        date(2026, 11, 26),  # Thanksgiving
        date(2026, 12, 25),  # Christmas
        # 2027
        date(2027, 1, 1),
        date(2027, 1, 18),  # MLK Day
        date(2027, 2, 15),  # Presidents' Day
        date(2027, 3, 26),  # Good Friday
        date(2027, 5, 31),  # Memorial Day
        date(2027, 7, 5),  # Independence Day (observed)
        date(2027, 9, 6),  # Labor Day
        date(2027, 11, 25),  # Thanksgiving
        date(2027, 12, 24),  # Christmas (observed; Dec 25 is Sat)
    }
)

# Half-days (early close at 13:00 ET). NYSE early-closes the day after
# Thanksgiving + Christmas Eve + sometimes the day before Independence Day.
_HALF_DAYS: frozenset[date] = frozenset(
    {
        date(2024, 7, 3),  # Day before July 4
        date(2024, 11, 29),  # Day after Thanksgiving
        date(2024, 12, 24),  # Christmas Eve
        date(2025, 7, 3),
        date(2025, 11, 28),
        date(2025, 12, 24),
        date(2026, 11, 27),  # Day after Thanksgiving (Jul 3 is closed in 2026)
        date(2026, 12, 24),
        date(2027, 7, 2),  # Friday before Independence Day weekend
        date(2027, 11, 26),
        # 2027 Christmas Eve falls on Friday; full close (already in holidays)
    }
)

_DEFAULT_CLOSE_HOUR_ET = 16  # 4pm ET regular close
_HALF_DAY_CLOSE_HOUR_ET = 13  # 1pm ET half-day close


def is_trading_day(d: date) -> bool:
    """True if NYSE has a session (full or half) on this date."""
    if d.weekday() >= 5:  # Saturday/Sunday
        return False
    return d not in _FULL_HOLIDAYS


def session_close_hour_et(d: date) -> int:
    """Hour-of-day ET when the NYSE session closes on `d`.

    Caller must verify ``is_trading_day(d)`` first; passing a closed
    date here returns the regular-close hour (the function does not
    detect non-trading days; it only knows half-days).
    """
    if d in _HALF_DAYS:
        return _HALF_DAY_CLOSE_HOUR_ET
    return _DEFAULT_CLOSE_HOUR_ET


def previous_trading_day(d: date) -> date:
    """Walk backward from `d` (inclusive) to the most recent trading day."""
    while not is_trading_day(d):
        d = d - timedelta(days=1)
    return d


def normalize_to_session_close_utc(dt: datetime) -> datetime:
    """Anchor a tz-aware datetime to the most recent completed NYSE close.

    Returns a UTC datetime keyed at midnight of the trading day whose
    close most recently elapsed at or before `dt`. This matches the
    price-store convention used elsewhere in
    ``forward_returns.py`` and replaces the simpler UTC-midnight snap
    that didn't model half-days or holidays.

    Behaviour vs the pre-existing _normalize:
      * Weekend → snap back to Friday's close.
      * Pre-market / intraday-before-close → snap to PRIOR trading day's
        close (avoids future-leak).
      * Post-close → snap to TODAY's close.
      * Full holiday → walk back to the most recent trading day.
      * Half-day → close at 13:00 ET (not 16:00 ET).

    Idempotent: a UTC-midnight datetime that already references a
    trading day is returned unchanged.
    """
    if dt.tzinfo is None:
        raise ValueError(f"observed_at must be timezone-aware, got {dt!r}")

    # Idempotency guard for already-normalized values.
    utc = UTC
    if (
        dt.tzinfo == utc
        and dt.hour == 0
        and dt.minute == 0
        and dt.second == 0
        and is_trading_day(dt.date())
    ):
        return dt

    et = dt.astimezone(_NY)
    today = et.date()

    if is_trading_day(today):
        close_hour = session_close_hour_et(today)
        if et.time() >= time(close_hour, 0):
            return _utc_midnight(today)
        # Intraday — fall through to "use prior trading day's close".

    prior = previous_trading_day(today - timedelta(days=1))
    return _utc_midnight(prior)


def _utc_midnight(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=UTC)
