"""Tests for the event-driven calendar engine.

Covers EventType, Event, EventCalendar, MacroSurpriseDetector,
and the new calendar.py JOBS/GDP date lists + accessors.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from sibyl.domains.shared.calendar import (
    CPI_DATES,
    FOMC_DATES,
    GDP_DATES,
    JOBS_DATES,
    days_until_next_gdp,
    days_until_next_jobs,
)
from sibyl.domains.shared.event_engine import (
    Event,
    EventCalendar,
    EventType,
    MacroSurpriseDetector,
)

# ===================================================================
# EventType
# ===================================================================


class TestEventType:
    """EventType StrEnum tests."""

    def test_all_values(self) -> None:
        assert EventType.FOMC == "fomc"
        assert EventType.CPI == "cpi"
        assert EventType.JOBS == "jobs"
        assert EventType.GDP == "gdp"
        assert EventType.OPTIONS_EXPIRY == "options_expiry"
        assert EventType.CRYPTO_SETTLEMENT == "crypto_settlement"

    def test_member_count(self) -> None:
        assert len(EventType) == 6

    def test_string_identity(self) -> None:
        """StrEnum values can be compared directly to strings."""
        assert EventType.FOMC == "fomc"
        assert isinstance(EventType.FOMC, str)

    def test_from_string(self) -> None:
        assert EventType("fomc") is EventType.FOMC
        assert EventType("gdp") is EventType.GDP


# ===================================================================
# Event
# ===================================================================


class TestEvent:
    """Event dataclass tests."""

    @pytest.fixture()
    def fomc_event(self) -> Event:
        return Event(
            event_type=EventType.FOMC,
            scheduled_at=datetime(2025, 3, 19, 18, 0, tzinfo=UTC),
        )

    def test_default_windows(self, fomc_event: Event) -> None:
        assert fomc_event.window_hours_before == 4.0
        assert fomc_event.window_hours_after == 2.0

    def test_window_start(self, fomc_event: Event) -> None:
        expected = datetime(2025, 3, 19, 14, 0, tzinfo=UTC)
        assert fomc_event.window_start == expected

    def test_window_end(self, fomc_event: Event) -> None:
        expected = datetime(2025, 3, 19, 20, 0, tzinfo=UTC)
        assert fomc_event.window_end == expected

    def test_is_in_window_before(self, fomc_event: Event) -> None:
        """Inside the pre-event window."""
        now = datetime(2025, 3, 19, 15, 0, tzinfo=UTC)
        assert fomc_event.is_in_window(now) is True

    def test_is_in_window_after(self, fomc_event: Event) -> None:
        """Inside the post-event window."""
        now = datetime(2025, 3, 19, 19, 0, tzinfo=UTC)
        assert fomc_event.is_in_window(now) is True

    def test_not_in_window_too_early(self, fomc_event: Event) -> None:
        now = datetime(2025, 3, 19, 13, 0, tzinfo=UTC)
        assert fomc_event.is_in_window(now) is False

    def test_not_in_window_too_late(self, fomc_event: Event) -> None:
        now = datetime(2025, 3, 19, 21, 0, tzinfo=UTC)
        assert fomc_event.is_in_window(now) is False

    def test_is_in_window_exact_boundaries(self, fomc_event: Event) -> None:
        """Window boundaries are inclusive."""
        assert fomc_event.is_in_window(fomc_event.window_start) is True
        assert fomc_event.is_in_window(fomc_event.window_end) is True

    def test_hours_until_future(self, fomc_event: Event) -> None:
        now = datetime(2025, 3, 19, 16, 0, tzinfo=UTC)
        assert fomc_event.hours_until(now) == pytest.approx(2.0)

    def test_hours_until_past(self, fomc_event: Event) -> None:
        now = datetime(2025, 3, 19, 20, 0, tzinfo=UTC)
        assert fomc_event.hours_until(now) == pytest.approx(-2.0)

    def test_hours_until_exact(self, fomc_event: Event) -> None:
        assert fomc_event.hours_until(fomc_event.scheduled_at) == pytest.approx(0.0)

    def test_custom_windows(self) -> None:
        event = Event(
            event_type=EventType.CPI,
            scheduled_at=datetime(2025, 6, 11, 12, 30, tzinfo=UTC),
            window_hours_before=8.0,
            window_hours_after=4.0,
        )
        assert event.window_start == datetime(2025, 6, 11, 4, 30, tzinfo=UTC)
        assert event.window_end == datetime(2025, 6, 11, 16, 30, tzinfo=UTC)

    def test_frozen(self, fomc_event: Event) -> None:
        with pytest.raises(AttributeError):
            fomc_event.event_type = EventType.CPI  # type: ignore[misc]

    def test_metadata(self) -> None:
        event = Event(
            event_type=EventType.GDP,
            scheduled_at=datetime(2025, 4, 30, 12, 30, tzinfo=UTC),
            metadata={"quarter": "Q1", "consensus": 2.5},
        )
        assert event.metadata["quarter"] == "Q1"
        assert event.metadata["consensus"] == 2.5


# ===================================================================
# EventCalendar
# ===================================================================


class TestEventCalendar:
    """EventCalendar tests."""

    def test_default_load_has_events(self) -> None:
        cal = EventCalendar()
        assert len(cal.events) > 0

    def test_default_load_includes_all_types(self) -> None:
        cal = EventCalendar()
        types_present = {e.event_type for e in cal.events}
        assert EventType.FOMC in types_present
        assert EventType.CPI in types_present
        assert EventType.JOBS in types_present
        assert EventType.GDP in types_present

    def test_default_events_sorted(self) -> None:
        cal = EventCalendar()
        times = [e.scheduled_at for e in cal.events]
        assert times == sorted(times)

    def test_custom_events(self) -> None:
        events = [
            Event(EventType.FOMC, datetime(2025, 3, 19, 18, 0, tzinfo=UTC)),
            Event(EventType.CPI, datetime(2025, 3, 12, 12, 30, tzinfo=UTC)),
        ]
        cal = EventCalendar(events=events)
        assert len(cal.events) == 2
        # Should be sorted by scheduled_at
        assert cal.events[0].event_type == EventType.CPI
        assert cal.events[1].event_type == EventType.FOMC

    def test_empty_custom_events(self) -> None:
        cal = EventCalendar(events=[])
        assert len(cal.events) == 0

    def test_add_event(self) -> None:
        cal = EventCalendar(events=[])
        event = Event(EventType.FOMC, datetime(2025, 6, 18, 18, 0, tzinfo=UTC))
        cal.add_event(event)
        assert len(cal.events) == 1
        assert cal.events[0] is event

    def test_add_event_maintains_sort_order(self) -> None:
        e1 = Event(EventType.CPI, datetime(2025, 1, 15, 13, 30, tzinfo=UTC))
        e3 = Event(EventType.FOMC, datetime(2025, 3, 19, 18, 0, tzinfo=UTC))
        cal = EventCalendar(events=[e1, e3])

        e2 = Event(EventType.JOBS, datetime(2025, 2, 7, 13, 30, tzinfo=UTC))
        cal.add_event(e2)

        assert [e.event_type for e in cal.events] == [
            EventType.CPI,
            EventType.JOBS,
            EventType.FOMC,
        ]

    def test_add_event_insert_at_head(self) -> None:
        """Event earlier than all existing events inserts at index 0."""
        e_later = Event(EventType.FOMC, datetime(2025, 6, 1, tzinfo=UTC))
        cal = EventCalendar(events=[e_later])
        e_early = Event(EventType.CPI, datetime(2025, 1, 1, tzinfo=UTC))
        cal.add_event(e_early)
        assert cal.events[0].event_type == EventType.CPI
        assert cal.events[1].event_type == EventType.FOMC

    def test_get_upcoming_events(self) -> None:
        now = datetime(2025, 3, 19, 10, 0, tzinfo=UTC)
        events = [
            Event(EventType.FOMC, datetime(2025, 3, 19, 18, 0, tzinfo=UTC)),
            Event(EventType.CPI, datetime(2025, 3, 20, 12, 30, tzinfo=UTC)),
            Event(EventType.JOBS, datetime(2025, 4, 4, 12, 30, tzinfo=UTC)),
        ]
        cal = EventCalendar(events=events)

        upcoming = cal.get_upcoming_events(now, hours_ahead=24.0)
        assert len(upcoming) == 1
        assert upcoming[0].event_type == EventType.FOMC

    def test_get_upcoming_events_multiple(self) -> None:
        now = datetime(2025, 3, 19, 10, 0, tzinfo=UTC)
        events = [
            Event(EventType.FOMC, datetime(2025, 3, 19, 18, 0, tzinfo=UTC)),
            Event(EventType.CPI, datetime(2025, 3, 20, 8, 0, tzinfo=UTC)),
        ]
        cal = EventCalendar(events=events)

        upcoming = cal.get_upcoming_events(now, hours_ahead=48.0)
        assert len(upcoming) == 2

    def test_get_upcoming_events_none(self) -> None:
        now = datetime(2030, 1, 1, 0, 0, tzinfo=UTC)
        events = [
            Event(EventType.FOMC, datetime(2025, 3, 19, 18, 0, tzinfo=UTC)),
        ]
        cal = EventCalendar(events=events)

        upcoming = cal.get_upcoming_events(now, hours_ahead=24.0)
        assert len(upcoming) == 0

    def test_get_upcoming_excludes_now(self) -> None:
        """Events at exactly 'now' are not upcoming."""
        t = datetime(2025, 3, 19, 18, 0, tzinfo=UTC)
        cal = EventCalendar(events=[Event(EventType.FOMC, t)])
        assert len(cal.get_upcoming_events(t, hours_ahead=24.0)) == 0

    def test_get_recent_events(self) -> None:
        events = [
            Event(EventType.FOMC, datetime(2025, 3, 19, 18, 0, tzinfo=UTC)),
            Event(EventType.CPI, datetime(2025, 3, 12, 12, 30, tzinfo=UTC)),
        ]
        cal = EventCalendar(events=events)

        now = datetime(2025, 3, 19, 19, 0, tzinfo=UTC)
        recent = cal.get_recent_events(now, hours_behind=4.0)
        assert len(recent) == 1
        assert recent[0].event_type == EventType.FOMC

    def test_get_recent_events_none(self) -> None:
        cal = EventCalendar(
            events=[
                Event(EventType.FOMC, datetime(2025, 3, 19, 18, 0, tzinfo=UTC)),
            ]
        )
        now = datetime(2025, 3, 20, 12, 0, tzinfo=UTC)
        assert len(cal.get_recent_events(now, hours_behind=4.0)) == 0

    def test_get_recent_includes_now(self) -> None:
        """Events at exactly 'now' are recent."""
        t = datetime(2025, 3, 19, 18, 0, tzinfo=UTC)
        cal = EventCalendar(events=[Event(EventType.FOMC, t)])
        assert len(cal.get_recent_events(t, hours_behind=4.0)) == 1

    def test_is_in_event_window_any_type(self) -> None:
        events = [
            Event(EventType.FOMC, datetime(2025, 3, 19, 18, 0, tzinfo=UTC)),
        ]
        cal = EventCalendar(events=events)

        now_inside = datetime(2025, 3, 19, 17, 0, tzinfo=UTC)
        assert cal.is_in_event_window(now_inside) is True

        now_outside = datetime(2025, 3, 19, 12, 0, tzinfo=UTC)
        assert cal.is_in_event_window(now_outside) is False

    def test_is_in_event_window_filtered(self) -> None:
        events = [
            Event(EventType.FOMC, datetime(2025, 3, 19, 18, 0, tzinfo=UTC)),
            Event(EventType.CPI, datetime(2025, 3, 19, 18, 0, tzinfo=UTC)),
        ]
        cal = EventCalendar(events=events)

        now = datetime(2025, 3, 19, 17, 0, tzinfo=UTC)
        assert cal.is_in_event_window(now, EventType.FOMC) is True
        assert cal.is_in_event_window(now, EventType.CPI) is True
        assert cal.is_in_event_window(now, EventType.GDP) is False

    def test_is_in_event_window_empty_calendar(self) -> None:
        cal = EventCalendar(events=[])
        assert cal.is_in_event_window(datetime(2025, 1, 1, tzinfo=UTC)) is False

    def test_next_event(self) -> None:
        events = [
            Event(EventType.CPI, datetime(2025, 3, 12, 12, 30, tzinfo=UTC)),
            Event(EventType.FOMC, datetime(2025, 3, 19, 18, 0, tzinfo=UTC)),
        ]
        cal = EventCalendar(events=events)

        now = datetime(2025, 3, 15, 0, 0, tzinfo=UTC)
        nxt = cal.next_event(now)
        assert nxt is not None
        assert nxt.event_type == EventType.FOMC

    def test_next_event_filtered(self) -> None:
        events = [
            Event(EventType.CPI, datetime(2025, 3, 12, 12, 30, tzinfo=UTC)),
            Event(EventType.FOMC, datetime(2025, 3, 19, 18, 0, tzinfo=UTC)),
            Event(EventType.CPI, datetime(2025, 4, 10, 12, 30, tzinfo=UTC)),
        ]
        cal = EventCalendar(events=events)

        now = datetime(2025, 3, 15, 0, 0, tzinfo=UTC)
        nxt = cal.next_event(now, EventType.CPI)
        assert nxt is not None
        assert nxt.event_type == EventType.CPI
        assert nxt.scheduled_at.month == 4

    def test_next_event_none(self) -> None:
        cal = EventCalendar(
            events=[
                Event(EventType.FOMC, datetime(2025, 3, 19, 18, 0, tzinfo=UTC)),
            ]
        )
        now = datetime(2030, 1, 1, 0, 0, tzinfo=UTC)
        assert cal.next_event(now) is None

    def test_hours_until_next(self) -> None:
        events = [
            Event(EventType.FOMC, datetime(2025, 3, 19, 18, 0, tzinfo=UTC)),
        ]
        cal = EventCalendar(events=events)

        now = datetime(2025, 3, 19, 16, 0, tzinfo=UTC)
        hours = cal.hours_until_next(now)
        assert hours == pytest.approx(2.0)

    def test_hours_until_next_none(self) -> None:
        cal = EventCalendar(events=[])
        assert cal.hours_until_next(datetime(2025, 1, 1, tzinfo=UTC)) is None

    def test_hours_until_next_filtered(self) -> None:
        events = [
            Event(EventType.FOMC, datetime(2025, 3, 19, 18, 0, tzinfo=UTC)),
            Event(EventType.GDP, datetime(2025, 4, 30, 12, 30, tzinfo=UTC)),
        ]
        cal = EventCalendar(events=events)

        now = datetime(2025, 3, 15, 0, 0, tzinfo=UTC)
        hours = cal.hours_until_next(now, EventType.GDP)
        assert hours is not None
        assert hours > 0

    def test_default_event_count(self) -> None:
        """Default calendar should have all FOMC + CPI + JOBS + GDP dates."""
        cal = EventCalendar()
        expected = len(FOMC_DATES) + len(CPI_DATES) + len(JOBS_DATES) + len(GDP_DATES)
        assert len(cal.events) == expected


# ===================================================================
# MacroSurpriseDetector
# ===================================================================


class TestMacroSurpriseDetector:
    """MacroSurpriseDetector tests with mocked PriceHistoryTracker."""

    @pytest.fixture()
    def event(self) -> Event:
        return Event(
            event_type=EventType.FOMC,
            scheduled_at=datetime(2025, 3, 19, 18, 0, tzinfo=UTC),
        )

    def _make_obs(self, ts: datetime, price: int) -> SimpleNamespace:
        """Create a mock price observation."""
        return SimpleNamespace(timestamp=ts, price_cents=price, volume=100)

    def test_surprise_basic(self, event: Event) -> None:
        tracker = MagicMock()
        tracker.get_stats.return_value = SimpleNamespace(std=2.0)
        tracker.get_history.return_value = [
            self._make_obs(datetime(2025, 3, 19, 17, 0, tzinfo=UTC), 50),
            self._make_obs(datetime(2025, 3, 19, 18, 30, tzinfo=UTC), 56),
        ]

        detector = MacroSurpriseDetector(tracker, surprise_threshold_std=2.0)
        now = datetime(2025, 3, 19, 19, 0, tzinfo=UTC)
        result = detector.detect_surprise("BTC-FOMC", event, now)
        assert result == pytest.approx(3.0)  # |56 - 50| / 2.0 = 3.0

    def test_surprise_no_stats(self, event: Event) -> None:
        tracker = MagicMock()
        tracker.get_stats.return_value = None

        detector = MacroSurpriseDetector(tracker)
        assert detector.detect_surprise("BTC", event, datetime.now(UTC)) is None

    def test_surprise_zero_std(self, event: Event) -> None:
        tracker = MagicMock()
        tracker.get_stats.return_value = SimpleNamespace(std=0.0)

        detector = MacroSurpriseDetector(tracker)
        assert detector.detect_surprise("BTC", event, datetime.now(UTC)) is None

    def test_surprise_no_history(self, event: Event) -> None:
        tracker = MagicMock()
        tracker.get_stats.return_value = SimpleNamespace(std=5.0)
        tracker.get_history.return_value = []

        detector = MacroSurpriseDetector(tracker)
        assert detector.detect_surprise("BTC", event, datetime.now(UTC)) is None

    def test_surprise_no_pre_event_price(self, event: Event) -> None:
        """All observations are after the event."""
        tracker = MagicMock()
        tracker.get_stats.return_value = SimpleNamespace(std=5.0)
        tracker.get_history.return_value = [
            self._make_obs(datetime(2025, 3, 19, 19, 0, tzinfo=UTC), 60),
        ]

        detector = MacroSurpriseDetector(tracker)
        now = datetime(2025, 3, 19, 20, 0, tzinfo=UTC)
        assert detector.detect_surprise("BTC", event, now) is None

    def test_surprise_no_post_event_price(self, event: Event) -> None:
        """All observations are before the event."""
        tracker = MagicMock()
        tracker.get_stats.return_value = SimpleNamespace(std=5.0)
        tracker.get_history.return_value = [
            self._make_obs(datetime(2025, 3, 19, 17, 0, tzinfo=UTC), 50),
        ]

        detector = MacroSurpriseDetector(tracker)
        now = datetime(2025, 3, 19, 20, 0, tzinfo=UTC)
        assert detector.detect_surprise("BTC", event, now) is None

    def test_surprise_threshold_property(self) -> None:
        tracker = MagicMock()
        detector = MacroSurpriseDetector(tracker, surprise_threshold_std=3.0)
        assert detector.surprise_threshold_std == 3.0

    def test_surprise_uses_closest_pre_price(self, event: Event) -> None:
        """When multiple pre-event observations exist, use the last one."""
        tracker = MagicMock()
        tracker.get_stats.return_value = SimpleNamespace(std=5.0)
        tracker.get_history.return_value = [
            self._make_obs(datetime(2025, 3, 19, 15, 0, tzinfo=UTC), 40),
            self._make_obs(datetime(2025, 3, 19, 17, 30, tzinfo=UTC), 50),
            self._make_obs(datetime(2025, 3, 19, 18, 30, tzinfo=UTC), 55),
        ]

        detector = MacroSurpriseDetector(tracker)
        now = datetime(2025, 3, 19, 19, 0, tzinfo=UTC)
        result = detector.detect_surprise("BTC", event, now)
        # pre_price=50 (last before 18:00), post_price=55 (first after)
        assert result == pytest.approx(1.0)  # |55 - 50| / 5.0


# ===================================================================
# Calendar JOBS/GDP extension tests
# ===================================================================


class TestCalendarJobsGdp:
    """Tests for the new JOBS and GDP date lists and accessors."""

    def test_jobs_dates_not_empty(self) -> None:
        assert len(JOBS_DATES) > 0

    def test_gdp_dates_not_empty(self) -> None:
        assert len(GDP_DATES) > 0

    def test_jobs_dates_sorted(self) -> None:
        assert JOBS_DATES == sorted(JOBS_DATES)

    def test_gdp_dates_sorted(self) -> None:
        assert GDP_DATES == sorted(GDP_DATES)

    def test_jobs_dates_have_timezone(self) -> None:
        for dt in JOBS_DATES:
            assert dt.tzinfo is not None

    def test_gdp_dates_have_timezone(self) -> None:
        for dt in GDP_DATES:
            assert dt.tzinfo is not None

    def test_days_until_next_jobs_known_date(self) -> None:
        """Day before a known jobs report."""
        dt = datetime(2025, 2, 6, 0, 0, tzinfo=UTC)
        days = days_until_next_jobs(dt)
        assert days == 1  # Feb 7 jobs report

    def test_days_until_next_jobs_capped(self) -> None:
        dt = datetime(2020, 1, 1, 0, 0, tzinfo=UTC)
        # All dates are 2024+, so returns cap
        assert days_until_next_jobs(dt) <= 30

    def test_days_until_next_jobs_past_all(self) -> None:
        dt = datetime(2030, 1, 1, 0, 0, tzinfo=UTC)
        assert days_until_next_jobs(dt) == 30

    def test_days_until_next_gdp_known_date(self) -> None:
        dt = datetime(2025, 4, 29, 0, 0, tzinfo=UTC)
        days = days_until_next_gdp(dt)
        assert days == 1  # Apr 30 GDP release

    def test_days_until_next_gdp_past_all(self) -> None:
        dt = datetime(2030, 1, 1, 0, 0, tzinfo=UTC)
        assert days_until_next_gdp(dt) == 30

    def test_fomc_dates_alias(self) -> None:
        """Public alias is the same list."""
        from sibyl.domains.shared.calendar import _FOMC_DATES

        assert FOMC_DATES is _FOMC_DATES

    def test_cpi_dates_alias(self) -> None:
        from sibyl.domains.shared.calendar import _CPI_DATES

        assert CPI_DATES is _CPI_DATES

    def test_jobs_has_2025_and_2026(self) -> None:
        years = {dt.year for dt in JOBS_DATES}
        assert 2025 in years
        assert 2026 in years

    def test_gdp_has_2025_and_2026(self) -> None:
        years = {dt.year for dt in GDP_DATES}
        assert 2025 in years
        assert 2026 in years
