"""Tests for forecast staleness detection — GFS model run freshness tracking."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sibyl.domains.weather.data.staleness import (
    forecast_cycle_advantage,
    hours_since_fetch,
    is_stale,
    latest_available_run,
)


# -------------------------------------------------------------------
# TestLatestAvailableRun
# -------------------------------------------------------------------


class TestLatestAvailableRun:
    def test_after_00z_availability(self) -> None:
        """At 05:00 UTC, the 00Z run is available (4h delay passed)."""
        ref = datetime(2026, 1, 15, 5, 0, tzinfo=UTC)
        run = latest_available_run(ref)
        assert run.hour == 0

    def test_after_06z_availability(self) -> None:
        """At 11:00 UTC, the 06Z run should be available."""
        ref = datetime(2026, 1, 15, 11, 0, tzinfo=UTC)
        run = latest_available_run(ref)
        assert run.hour == 6

    def test_during_delay_window(self) -> None:
        """At 08:00 UTC, 06Z run is too new (only 2h old), use 00Z."""
        ref = datetime(2026, 1, 15, 8, 0, tzinfo=UTC)
        # Adjusted = 08:00 - 4h = 04:00 → most recent run at/before 04:00 = 00Z
        run = latest_available_run(ref)
        assert run.hour == 0

    def test_late_evening(self) -> None:
        """At 23:00 UTC, 18Z run should be available (5h since 18Z)."""
        ref = datetime(2026, 1, 15, 23, 0, tzinfo=UTC)
        run = latest_available_run(ref)
        assert run.hour == 18

    def test_midnight(self) -> None:
        """At 00:00 UTC, adjusted is 20:00 previous day → 18Z."""
        ref = datetime(2026, 1, 15, 0, 0, tzinfo=UTC)
        # Adjusted = 00:00 - 4h = 20:00 (but same date in this impl)
        # adjusted.hour = 20, max(h for h in [0,6,12,18] if h <= 20) = 18
        run = latest_available_run(ref)
        # This depends on the implementation: adjusted goes back by 4h
        # datetime(2026, 1, 14, 20, 0) → hour 20 → 18
        assert run.hour == 18


# -------------------------------------------------------------------
# TestIsStale
# -------------------------------------------------------------------


class TestIsStale:
    def test_fresh_forecast(self) -> None:
        """Fetched 1 hour ago → not stale (max_age 6h)."""
        now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
        fetched = now - timedelta(hours=1)
        assert not is_stale(fetched, reference_time=now)

    def test_stale_forecast(self) -> None:
        """Fetched 8 hours ago → stale (max_age 6h)."""
        now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
        fetched = now - timedelta(hours=8)
        assert is_stale(fetched, reference_time=now)

    def test_exactly_at_boundary(self) -> None:
        """At exactly max_age → not stale (needs to exceed)."""
        now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
        fetched = now - timedelta(hours=6)
        assert not is_stale(fetched, reference_time=now)

    def test_custom_max_age(self) -> None:
        """Custom max_age_hours=2 → stale after 2 hours."""
        now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
        fetched = now - timedelta(hours=3)
        assert is_stale(fetched, reference_time=now, max_age_hours=2.0)

    def test_naive_datetime_handled(self) -> None:
        """Naive datetimes are treated as UTC."""
        now = datetime(2026, 1, 15, 12, 0)  # No tzinfo
        fetched = datetime(2026, 1, 15, 5, 0)  # 7h ago
        assert is_stale(fetched, reference_time=now)


# -------------------------------------------------------------------
# TestHoursSinceFetch
# -------------------------------------------------------------------


class TestHoursSinceFetch:
    def test_exact_hours(self) -> None:
        now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
        fetched = now - timedelta(hours=3)
        assert hours_since_fetch(fetched, reference_time=now) == pytest.approx(3.0)

    def test_fractional_hours(self) -> None:
        now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
        fetched = now - timedelta(minutes=90)
        assert hours_since_fetch(fetched, reference_time=now) == pytest.approx(1.5)

    def test_zero_hours(self) -> None:
        now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
        assert hours_since_fetch(now, reference_time=now) == pytest.approx(0.0)


# -------------------------------------------------------------------
# TestForecastCycleAdvantage
# -------------------------------------------------------------------


class TestForecastCycleAdvantage:
    """Tests for GFS cycle exploitation (Phase 2C)."""

    def test_no_advantage_when_fresh_and_no_shift(self) -> None:
        """No edge when forecast is fresh and no temp shift."""
        now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
        result = forecast_cycle_advantage(
            forecast_fetched_at=now - timedelta(hours=1),
            current_forecast_high_f=35.0,
            previous_forecast_high_f=35.0,
            reference_time=now,
        )
        assert result["edge_bonus_cents"] == 0.0

    def test_advantage_with_large_shift(self) -> None:
        """Edge bonus when we're a cycle ahead and temp shifted."""
        # Fetch at 11:00 UTC (06Z run available), market still on 00Z
        fetched = datetime(2026, 1, 15, 11, 0, tzinfo=UTC)
        now = datetime(2026, 1, 15, 11, 30, tzinfo=UTC)
        result = forecast_cycle_advantage(
            forecast_fetched_at=fetched,
            current_forecast_high_f=40.0,
            previous_forecast_high_f=35.0,  # 5F shift
            reference_time=now,
        )
        assert result["temp_shift_f"] == pytest.approx(5.0)
        assert result["edge_bonus_cents"] > 0

    def test_no_prior_forecast_no_shift(self) -> None:
        """No prior forecast → temp_shift_f is 0, no edge bonus."""
        now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
        result = forecast_cycle_advantage(
            forecast_fetched_at=now,
            current_forecast_high_f=35.0,
            previous_forecast_high_f=None,
            reference_time=now,
        )
        assert result["temp_shift_f"] == 0.0
        assert result["edge_bonus_cents"] == 0.0

    def test_small_shift_below_threshold(self) -> None:
        """Shift of 1F below min_temp_shift_f=2 → no edge bonus."""
        fetched = datetime(2026, 1, 15, 11, 0, tzinfo=UTC)
        now = datetime(2026, 1, 15, 11, 30, tzinfo=UTC)
        result = forecast_cycle_advantage(
            forecast_fetched_at=fetched,
            current_forecast_high_f=36.0,
            previous_forecast_high_f=35.0,
            reference_time=now,
        )
        assert result["temp_shift_f"] == pytest.approx(1.0)
        assert result["edge_bonus_cents"] == 0.0

    def test_edge_bonus_capped_at_3(self) -> None:
        """Edge bonus never exceeds 3 cents."""
        fetched = datetime(2026, 1, 15, 11, 0, tzinfo=UTC)
        now = datetime(2026, 1, 15, 11, 30, tzinfo=UTC)
        result = forecast_cycle_advantage(
            forecast_fetched_at=fetched,
            current_forecast_high_f=50.0,
            previous_forecast_high_f=35.0,  # Massive 15F shift
            reference_time=now,
        )
        assert result["edge_bonus_cents"] <= 3.0

    def test_cycles_ahead_non_negative(self) -> None:
        """Cycles ahead is always >= 0 even for stale fetches."""
        stale = datetime(2026, 1, 14, 0, 0, tzinfo=UTC)
        now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
        result = forecast_cycle_advantage(
            forecast_fetched_at=stale,
            current_forecast_high_f=35.0,
            reference_time=now,
        )
        assert result["cycles_ahead"] >= 0.0

    def test_custom_min_temp_shift(self) -> None:
        """Custom min_temp_shift_f threshold respected."""
        fetched = datetime(2026, 1, 15, 11, 0, tzinfo=UTC)
        now = datetime(2026, 1, 15, 11, 30, tzinfo=UTC)
        result = forecast_cycle_advantage(
            forecast_fetched_at=fetched,
            current_forecast_high_f=37.0,
            previous_forecast_high_f=35.0,
            reference_time=now,
            min_temp_shift_f=3.0,  # 2F shift < 3F threshold
        )
        assert result["edge_bonus_cents"] == 0.0

    def test_naive_datetime_handled(self) -> None:
        """Naive datetimes treated as UTC (no crash)."""
        now = datetime(2026, 1, 15, 12, 0)  # No tzinfo
        fetched = datetime(2026, 1, 15, 11, 0)
        result = forecast_cycle_advantage(
            forecast_fetched_at=fetched,
            current_forecast_high_f=35.0,
            reference_time=now,
        )
        assert "cycles_ahead" in result
        assert "edge_bonus_cents" in result
