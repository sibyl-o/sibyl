"""Tests for CalendarOverlay — calendar anomaly composite tilt."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.trading.calendar_overlay import CalendarOverlay


@pytest.fixture()
def overlay() -> CalendarOverlay:
    return CalendarOverlay()


# ------------------------------------------------------------------
# 1. FOMC pre-drift active at 12h before meeting
# ------------------------------------------------------------------
def test_fomc_pre_drift_active_12h_before(overlay: CalendarOverlay) -> None:
    # 2026-01-28 19:00 UTC is an FOMC date.  12h before = 07:00 UTC.
    as_of = datetime(2026, 1, 28, 7, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of)
    fomc = next(e for e in effects if e.name == "fomc_pre_drift")
    assert fomc.active is True
    assert fomc.tilt > 0


# ------------------------------------------------------------------
# 2. FOMC pre-drift NOT active at 48h before
# ------------------------------------------------------------------
def test_fomc_pre_drift_not_active_48h_before(overlay: CalendarOverlay) -> None:
    # 48h before 2026-01-28 19:00 = 2026-01-26 19:00
    as_of = datetime(2026, 1, 26, 19, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of)
    fomc = next(e for e in effects if e.name == "fomc_pre_drift")
    assert fomc.active is False


# ------------------------------------------------------------------
# 3. TOM active on last day of month
# ------------------------------------------------------------------
def test_tom_active_last_day_of_month(overlay: CalendarOverlay) -> None:
    # Jan 31 is the last day of January — within TOM window (start=-1).
    as_of = datetime(2026, 1, 31, 12, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of)
    tom = next(e for e in effects if e.name == "turn_of_month")
    assert tom.active is True


# ------------------------------------------------------------------
# 4. TOM active on 2nd day of month
# ------------------------------------------------------------------
def test_tom_active_2nd_day_of_month(overlay: CalendarOverlay) -> None:
    # Feb 2 is within TOM window (end=3).
    as_of = datetime(2026, 2, 2, 12, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of)
    tom = next(e for e in effects if e.name == "turn_of_month")
    assert tom.active is True


# ------------------------------------------------------------------
# 5. TOM NOT active mid-month (day 15)
# ------------------------------------------------------------------
def test_tom_not_active_mid_month(overlay: CalendarOverlay) -> None:
    as_of = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of)
    tom = next(e for e in effects if e.name == "turn_of_month")
    assert tom.active is False


# ------------------------------------------------------------------
# 6. OpEx week detection
# ------------------------------------------------------------------
def test_opex_week_detection(overlay: CalendarOverlay) -> None:
    # January 2026: 1st is Thursday.  First Friday = Jan 2.
    # Third Friday = Jan 2 + 14 = Jan 16.
    # ISO week of Jan 16, 2026 (Fri) — Mon Jan 12 through Sun Jan 18.
    as_of = datetime(2026, 1, 14, 12, 0, tzinfo=UTC)  # Wednesday of OpEx week
    effects = overlay.get_effects(as_of)
    opex = next(e for e in effects if e.name == "opex_week")
    assert opex.active is True


# ------------------------------------------------------------------
# 7. Pre-holiday with btc_at_5d_high=True active
# ------------------------------------------------------------------
def test_pre_holiday_active_with_btc_high(overlay: CalendarOverlay) -> None:
    # Day before July 4 holiday = July 3.
    as_of = datetime(2026, 7, 3, 12, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of, btc_at_5d_high=True)
    hol = next(e for e in effects if e.name == "pre_holiday")
    assert hol.active is True
    assert hol.tilt > 0


# ------------------------------------------------------------------
# 8. Pre-holiday with btc_at_5d_high=False NOT active
# ------------------------------------------------------------------
def test_pre_holiday_not_active_without_btc_high(overlay: CalendarOverlay) -> None:
    # Same day, but btc_at_5d_high=False gates it off.
    as_of = datetime(2026, 7, 3, 12, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of, btc_at_5d_high=False)
    hol = next(e for e in effects if e.name == "pre_holiday")
    assert hol.active is False


# ------------------------------------------------------------------
# 9. Nov-Apr seasonal active in January
# ------------------------------------------------------------------
def test_seasonal_active_in_january(overlay: CalendarOverlay) -> None:
    as_of = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of)
    seasonal = next(e for e in effects if e.name == "seasonal_nov_apr")
    assert seasonal.active is True


# ------------------------------------------------------------------
# 10. Nov-Apr seasonal NOT active in July
# ------------------------------------------------------------------
def test_seasonal_not_active_in_july(overlay: CalendarOverlay) -> None:
    as_of = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of)
    seasonal = next(e for e in effects if e.name == "seasonal_nov_apr")
    assert seasonal.active is False


# ------------------------------------------------------------------
# 11. Asia open active Sunday 23:30 UTC
# ------------------------------------------------------------------
def test_asia_open_active_sunday_2330(overlay: CalendarOverlay) -> None:
    # Sunday 23:30 UTC — within 23:00-07:00 window
    as_of = datetime(2026, 1, 25, 23, 30, tzinfo=UTC)  # Sunday
    effects = overlay.get_effects(as_of)
    asia = next(e for e in effects if e.name == "btc_asia_open")
    assert asia.active is True


# ------------------------------------------------------------------
# 12. Asia open active Monday 02:00 UTC
# ------------------------------------------------------------------
def test_asia_open_active_monday_0200(overlay: CalendarOverlay) -> None:
    as_of = datetime(2026, 1, 26, 2, 0, tzinfo=UTC)  # Monday 02:00
    effects = overlay.get_effects(as_of)
    asia = next(e for e in effects if e.name == "btc_asia_open")
    assert asia.active is True


# ------------------------------------------------------------------
# 13. Asia open NOT active Monday 12:00 UTC
# ------------------------------------------------------------------
def test_asia_open_not_active_monday_1200(overlay: CalendarOverlay) -> None:
    as_of = datetime(2026, 1, 26, 12, 0, tzinfo=UTC)  # Monday noon
    effects = overlay.get_effects(as_of)
    asia = next(e for e in effects if e.name == "btc_asia_open")
    assert asia.active is False


# ------------------------------------------------------------------
# 14. composite_tilt in [-1, 1] range
# ------------------------------------------------------------------
def test_composite_tilt_in_range(overlay: CalendarOverlay) -> None:
    # Test across several dates — tilt must always be in [-1, 1]
    dates = [
        datetime(2026, 1, 28, 18, 0, tzinfo=UTC),  # near FOMC
        datetime(2026, 1, 1, 0, 0, tzinfo=UTC),  # New Year's Day
        datetime(2026, 7, 15, 12, 0, tzinfo=UTC),  # mid-summer
        datetime(2026, 12, 24, 23, 30, tzinfo=UTC),  # pre-Christmas, Asia open
    ]
    for dt in dates:
        tilt = overlay.composite_tilt(dt, btc_at_5d_high=True)
        assert -1.0 <= tilt <= 1.0, f"Tilt {tilt} out of range at {dt}"


# ------------------------------------------------------------------
# 15. composite_tilt = 0.0 mid-month/mid-week/no FOMC
# ------------------------------------------------------------------
def test_composite_tilt_zero_when_nothing_active(overlay: CalendarOverlay) -> None:
    # July 8 2026 12:00 UTC (Wednesday): no FOMC nearby (Jul 29 is 21d away),
    # not TOM (day 8), not OpEx (3rd Friday = Jul 17, different ISO week),
    # no holiday tomorrow, not in seasonal months, not Asia open, no blackout,
    # no expiry cluster (default 0), no settlement drift (None), not weekend.
    as_of = datetime(2026, 7, 8, 12, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of)
    active_names = [e.name for e in effects if e.active]
    assert active_names == [], f"Unexpected active effects: {active_names}"
    tilt = overlay.composite_tilt(as_of)
    assert tilt == 0.0


# ------------------------------------------------------------------
# 16. Expiry cluster active when >= threshold contracts expire
# ------------------------------------------------------------------
def test_expiry_cluster_active(overlay: CalendarOverlay) -> None:
    as_of = datetime(2026, 7, 8, 12, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of, expiring_contracts=10)
    expiry = next(e for e in effects if e.name == "expiry_cluster")
    assert expiry.active is True
    assert expiry.tilt < 0  # negative: reduce exposure


# ------------------------------------------------------------------
# 17. Expiry cluster NOT active below threshold
# ------------------------------------------------------------------
def test_expiry_cluster_not_active_below_threshold(overlay: CalendarOverlay) -> None:
    as_of = datetime(2026, 7, 8, 12, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of, expiring_contracts=3)
    expiry = next(e for e in effects if e.name == "expiry_cluster")
    assert expiry.active is False


# ------------------------------------------------------------------
# 18. Settlement drift active within 48h of expiry
# ------------------------------------------------------------------
def test_settlement_drift_active(overlay: CalendarOverlay) -> None:
    as_of = datetime(2026, 7, 8, 12, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of, hours_to_expiry=12.0)
    drift = next(e for e in effects if e.name == "settlement_drift")
    assert drift.active is True
    assert drift.tilt > 0  # positive: momentum toward settlement


# ------------------------------------------------------------------
# 19. Settlement drift NOT active when expiry far away
# ------------------------------------------------------------------
def test_settlement_drift_not_active_far_expiry(overlay: CalendarOverlay) -> None:
    as_of = datetime(2026, 7, 8, 12, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of, hours_to_expiry=100.0)
    drift = next(e for e in effects if e.name == "settlement_drift")
    assert drift.active is False


# ------------------------------------------------------------------
# 20. Settlement drift NOT active when None
# ------------------------------------------------------------------
def test_settlement_drift_not_active_none(overlay: CalendarOverlay) -> None:
    as_of = datetime(2026, 7, 8, 12, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of, hours_to_expiry=None)
    drift = next(e for e in effects if e.name == "settlement_drift")
    assert drift.active is False


# ------------------------------------------------------------------
# 21. Settlement drift tilt scales with proximity
# ------------------------------------------------------------------
def test_settlement_drift_tilt_scaling(overlay: CalendarOverlay) -> None:
    as_of = datetime(2026, 7, 8, 12, 0, tzinfo=UTC)
    # Close to expiry → stronger tilt
    effects_close = overlay.get_effects(as_of, hours_to_expiry=1.0)
    drift_close = next(e for e in effects_close if e.name == "settlement_drift")
    # Far from expiry (but within window) → weaker tilt
    effects_far = overlay.get_effects(as_of, hours_to_expiry=40.0)
    drift_far = next(e for e in effects_far if e.name == "settlement_drift")
    assert drift_close.tilt > drift_far.tilt


# ------------------------------------------------------------------
# 22. Weekend liquidity active on Saturday
# ------------------------------------------------------------------
def test_weekend_liquidity_active_saturday(overlay: CalendarOverlay) -> None:
    # 2026-01-10 is a Saturday
    as_of = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    assert as_of.weekday() == 5  # Saturday
    effects = overlay.get_effects(as_of)
    wknd = next(e for e in effects if e.name == "weekend_liquidity")
    assert wknd.active is True
    assert wknd.tilt < 0  # negative: wider spreads


# ------------------------------------------------------------------
# 23. Weekend liquidity active on Sunday
# ------------------------------------------------------------------
def test_weekend_liquidity_active_sunday(overlay: CalendarOverlay) -> None:
    # 2026-01-11 is a Sunday
    as_of = datetime(2026, 1, 11, 12, 0, tzinfo=UTC)
    assert as_of.weekday() == 6  # Sunday
    effects = overlay.get_effects(as_of)
    wknd = next(e for e in effects if e.name == "weekend_liquidity")
    assert wknd.active is True


# ------------------------------------------------------------------
# 24. Weekend liquidity NOT active on Wednesday
# ------------------------------------------------------------------
def test_weekend_liquidity_not_active_weekday(overlay: CalendarOverlay) -> None:
    as_of = datetime(2026, 7, 8, 12, 0, tzinfo=UTC)  # Wednesday
    effects = overlay.get_effects(as_of)
    wknd = next(e for e in effects if e.name == "weekend_liquidity")
    assert wknd.active is False


# ------------------------------------------------------------------
# 25. All 10 effects returned
# ------------------------------------------------------------------
def test_ten_effects_returned(overlay: CalendarOverlay) -> None:
    as_of = datetime(2026, 7, 8, 12, 0, tzinfo=UTC)
    effects = overlay.get_effects(as_of)
    assert len(effects) == 10
    names = {e.name for e in effects}
    expected = {
        "fomc_pre_drift",
        "turn_of_month",
        "opex_week",
        "pre_holiday",
        "seasonal_nov_apr",
        "btc_asia_open",
        "fomc_blackout",
        "expiry_cluster",
        "settlement_drift",
        "weekend_liquidity",
    }
    assert names == expected


# ------------------------------------------------------------------
# 26. composite_tilt includes new effects
# ------------------------------------------------------------------
def test_composite_tilt_includes_new_effects(overlay: CalendarOverlay) -> None:
    # Saturday + heavy expiry cluster → both negative effects active
    as_of = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)  # Saturday
    tilt = overlay.composite_tilt(
        as_of,
        expiring_contracts=10,
        hours_to_expiry=12.0,
    )
    # At least weekend_liquidity and expiry_cluster are active (negative tilt)
    # settlement_drift is also active (positive tilt)
    # The composite should be non-zero
    assert tilt != 0.0
