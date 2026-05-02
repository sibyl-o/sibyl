"""Tests for the hand-rolled NYSE calendar (festina/nyse_calendar.py)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from sibyl.trading.festina.nyse_calendar import (
    is_trading_day,
    normalize_to_session_close_utc,
    previous_trading_day,
    session_close_hour_et,
)

_NY = ZoneInfo("America/New_York")


class TestTradingDayDetection:
    def test_weekday_is_trading_day(self) -> None:
        # Tue 2026-04-14 (an arbitrary weekday with no holiday)
        assert is_trading_day(date(2026, 4, 14))

    def test_saturday_is_not_trading_day(self) -> None:
        assert not is_trading_day(date(2026, 5, 2))  # Saturday

    def test_sunday_is_not_trading_day(self) -> None:
        assert not is_trading_day(date(2026, 5, 3))  # Sunday

    def test_full_holiday_is_not_trading_day(self) -> None:
        # Independence Day observed 2026-07-03 (Jul 4 falls on Saturday)
        assert not is_trading_day(date(2026, 7, 3))
        # Christmas
        assert not is_trading_day(date(2026, 12, 25))

    def test_good_friday_is_not_trading_day(self) -> None:
        # 2026 Good Friday
        assert not is_trading_day(date(2026, 4, 3))


class TestSessionCloseHour:
    def test_default_close_hour_is_16(self) -> None:
        assert session_close_hour_et(date(2026, 4, 14)) == 16

    def test_thanksgiving_friday_is_half_day(self) -> None:
        # 2026 Thanksgiving = Nov 26, half-day = Nov 27
        assert session_close_hour_et(date(2026, 11, 27)) == 13

    def test_christmas_eve_is_half_day(self) -> None:
        assert session_close_hour_et(date(2026, 12, 24)) == 13


class TestPreviousTradingDay:
    def test_already_trading_day_returns_self(self) -> None:
        d = date(2026, 4, 14)  # Tuesday
        assert previous_trading_day(d) == d

    def test_saturday_walks_to_friday(self) -> None:
        # 2026-05-02 is Saturday → 2026-05-01 Friday
        assert previous_trading_day(date(2026, 5, 2)) == date(2026, 5, 1)

    def test_monday_holiday_walks_back_through_weekend(self) -> None:
        # MLK Day 2026 = Mon Jan 19. Sun Jan 18 is weekend, Sat Jan 17 weekend
        # → Fri Jan 16
        assert previous_trading_day(date(2026, 1, 19)) == date(2026, 1, 16)


class TestNormalizeToSessionClose:
    def test_pre_close_intraday_anchors_to_prior_session(self) -> None:
        # Tuesday 2026-04-14 09:30 ET (market just opened, before close)
        # should anchor to MONDAY 2026-04-13 close (the most recent close)
        dt = datetime(2026, 4, 14, 9, 30, tzinfo=_NY)
        result = normalize_to_session_close_utc(dt)
        assert result == datetime(2026, 4, 13, tzinfo=UTC)

    def test_post_close_anchors_to_today(self) -> None:
        # Tuesday 2026-04-14 17:00 ET → after 16:00 ET close → today
        dt = datetime(2026, 4, 14, 17, 0, tzinfo=_NY)
        result = normalize_to_session_close_utc(dt)
        assert result == datetime(2026, 4, 14, tzinfo=UTC)

    def test_weekend_anchors_to_friday(self) -> None:
        # Saturday 2026-05-02 noon ET → Friday 2026-05-01 close
        dt = datetime(2026, 5, 2, 12, 0, tzinfo=_NY)
        result = normalize_to_session_close_utc(dt)
        assert result == datetime(2026, 5, 1, tzinfo=UTC)

    def test_holiday_anchors_to_prior_trading_day(self) -> None:
        # Mon 2026-01-19 (MLK Day) 17:00 ET → Fri 2026-01-16 (no Mon session)
        dt = datetime(2026, 1, 19, 17, 0, tzinfo=_NY)
        result = normalize_to_session_close_utc(dt)
        assert result == datetime(2026, 1, 16, tzinfo=UTC)

    def test_half_day_pre_1pm_anchors_to_prior(self) -> None:
        # Day after Thanksgiving 2026-11-27 11:30 ET (before 13:00 half-day
        # close) → Wed 2026-11-25 (Thu was Thanksgiving, closed)
        dt = datetime(2026, 11, 27, 11, 30, tzinfo=_NY)
        result = normalize_to_session_close_utc(dt)
        assert result == datetime(2026, 11, 25, tzinfo=UTC)

    def test_half_day_post_1pm_anchors_to_today(self) -> None:
        # Day after Thanksgiving 2026-11-27 14:00 ET (after 13:00 close)
        # → Friday's close = today
        dt = datetime(2026, 11, 27, 14, 0, tzinfo=_NY)
        result = normalize_to_session_close_utc(dt)
        assert result == datetime(2026, 11, 27, tzinfo=UTC)

    def test_idempotent_on_already_normalized_utc_midnight(self) -> None:
        # A trading-day UTC-midnight should pass through unchanged
        dt = datetime(2026, 4, 14, tzinfo=UTC)
        assert normalize_to_session_close_utc(dt) == dt

    def test_non_trading_day_utc_midnight_normalizes(self) -> None:
        # Saturday UTC midnight is NOT a trading day → must walk back to
        # Friday
        dt = datetime(2026, 5, 2, tzinfo=UTC)
        result = normalize_to_session_close_utc(dt)
        assert result == datetime(2026, 5, 1, tzinfo=UTC)

    def test_naive_datetime_raises(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            normalize_to_session_close_utc(datetime(2026, 4, 14, 9, 30))


class TestForwardLeakRegression:
    """The original bug: pre-close intraday observation snaps to a future
    bar (UTC midnight of the SAME day = NYC end-of-day bar)."""

    def test_morning_observation_does_not_match_today_close(self) -> None:
        # 9:25 ET Tue 2026-04-14 — the original UTC-midnight snap would
        # have returned 2026-04-14 UTC midnight = the close that hadn't
        # happened yet. The fix snaps to Mon 2026-04-13.
        dt = datetime(2026, 4, 14, 9, 25, tzinfo=_NY)
        result = normalize_to_session_close_utc(dt)
        assert result.date() < dt.astimezone(_NY).date()
