"""Tests for point-in-time availability dating of fundamentals.

Regression guard for the FMP look-ahead leak: fundamentals were keyed on fiscal
period-end, but a filing's numbers aren't public until the SEC accepts it
(~30-90 days later). ``compute_available_date`` maps a filing to the first NYSE
session it could actually be traded on.
"""

from __future__ import annotations

from datetime import date

from sibyl.domains.equities.data.pit_availability import (
    compute_available_date,
    next_trading_day,
)


class TestNextTradingDay:
    def test_rolls_over_weekend(self):
        # 2025-10-31 is a Friday → next session is Monday 2025-11-03.
        assert next_trading_day(date(2025, 10, 31)) == date(2025, 11, 3)

    def test_rolls_past_weekend_and_holiday(self):
        # Fri 2025-05-23 → skips Sat/Sun and Memorial Day (Mon 26th) → Tue 27th.
        assert next_trading_day(date(2025, 5, 23)) == date(2025, 5, 27)

    def test_rolls_past_single_holiday(self):
        # Wed 2025-12-24 (half-day) → skips Christmas (Thu 25th) → Fri 26th.
        assert next_trading_day(date(2025, 12, 24)) == date(2025, 12, 26)

    def test_strictly_after(self):
        # A plain weekday returns the NEXT session, never the same day.
        assert next_trading_day(date(2025, 11, 3)) == date(2025, 11, 4)


class TestComputeAvailableDate:
    def test_accepted_date_takes_priority(self):
        # AAPL FY2025: period-end 2025-09-27, accepted 2025-10-31 (Fri).
        # Available the next session: Monday 2025-11-03.
        assert compute_available_date("2025-09-27", "2025-10-31") == date(2025, 11, 3)

    def test_accepted_datetime_string_parsed(self):
        # FMP acceptedDate is a full timestamp "YYYY-MM-DD HH:MM:SS".
        assert compute_available_date("2025-09-27", "2025-10-31 06:01:26") == date(2025, 11, 3)

    def test_fallback_annual_lag_when_no_accepted_date(self):
        # No acceptedDate → period_end + 90d (conservative 10-K bound), rolled
        # to next session. 2024-12-31 + 90d = 2025-03-31 (Mon) → next: 2025-04-01.
        got = compute_available_date("2024-12-31", None, period_type="annual")
        assert got == date(2025, 4, 1)

    def test_fallback_quarter_shorter_lag(self):
        annual = compute_available_date("2024-12-31", None, period_type="annual")
        quarter = compute_available_date("2024-12-31", None, period_type="quarter")
        # Quarterly filings are public sooner than annual.
        assert quarter < annual

    def test_missing_everything_returns_none(self):
        assert compute_available_date(None, None) is None
        assert compute_available_date("", "") is None

    def test_available_date_never_before_period_end(self):
        # The core invariant: availability is always at/after the period it
        # describes, whether from acceptedDate or the fallback.
        for pe, ad in [("2024-12-31", "2025-02-14"), ("2024-12-31", None)]:
            got = compute_available_date(pe, ad, period_type="annual")
            assert got is not None and got > date(2024, 12, 31)
