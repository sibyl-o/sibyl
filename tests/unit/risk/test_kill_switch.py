"""Tests for kill switch — Layer 6 (nuclear option) of risk hierarchy."""

from __future__ import annotations

import pytest

from sibyl.risk.kill_switch import KillSwitch, KillSwitchConfig


class TestKillSwitchInit:
    """Kill switch initialization and defaults."""

    def test_initial_state(self):
        ks = KillSwitch(initial_equity_cents=100_000)
        assert not ks.is_triggered
        assert ks.trigger_event is None
        assert ks.events == []
        assert ks.daily_pnl_pct == 0.0
        assert ks.drawdown_pct == 0.0

    def test_custom_config(self):
        config = KillSwitchConfig(max_daily_loss_pct=0.05, max_drawdown_pct=0.15)
        ks = KillSwitch(initial_equity_cents=100_000, config=config)
        assert ks.config.max_daily_loss_pct == 0.05
        assert ks.config.max_drawdown_pct == 0.15

    def test_status_dict(self):
        ks = KillSwitch(initial_equity_cents=100_000)
        status = ks.status()
        assert status["triggered"] is False
        assert status["current_equity_cents"] == 100_000
        assert status["peak_equity_cents"] == 100_000
        assert status["consecutive_errors"] == 0


# ============================================================
# Daily loss trigger
# ============================================================


class TestDailyLoss:
    """Kill switch triggers on daily loss exceeding threshold."""

    def test_small_loss_no_trigger(self):
        """5% loss should not trigger at 10% threshold."""
        ks = KillSwitch(initial_equity_cents=100_000)
        event = ks.update_equity(95_000)
        assert event is None
        assert not ks.is_triggered
        assert ks.daily_pnl_pct == pytest.approx(-0.05)

    def test_exact_threshold_triggers(self):
        """Exactly 10% loss triggers the kill switch."""
        ks = KillSwitch(initial_equity_cents=100_000)
        event = ks.update_equity(90_000)
        assert event is not None
        assert ks.is_triggered
        assert event.reason == "daily_loss"
        assert event.equity_at_trigger_cents == 90_000

    def test_beyond_threshold_triggers(self):
        """15% loss triggers kill switch."""
        ks = KillSwitch(initial_equity_cents=100_000)
        event = ks.update_equity(85_000)
        assert event is not None
        assert ks.is_triggered

    def test_no_double_fire(self):
        """Once triggered, subsequent updates don't fire again."""
        ks = KillSwitch(initial_equity_cents=100_000)
        event1 = ks.update_equity(90_000)
        event2 = ks.update_equity(80_000)
        assert event1 is not None
        assert event2 is None  # Already triggered
        assert len(ks.events) == 1

    def test_profit_no_trigger(self):
        """Positive equity movement doesn't trigger."""
        ks = KillSwitch(initial_equity_cents=100_000)
        event = ks.update_equity(110_000)
        assert event is None
        assert not ks.is_triggered
        assert ks.daily_pnl_pct == pytest.approx(0.10)


# ============================================================
# Drawdown trigger
# ============================================================


class TestDrawdown:
    """Kill switch triggers on peak-to-trough drawdown."""

    def test_no_drawdown_from_start(self):
        """No drawdown when equity stays flat."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.update_equity(100_000)
        assert ks.drawdown_pct == 0.0

    def test_drawdown_below_threshold(self):
        """15% drawdown from peak doesn't trigger at 20% threshold."""
        ks = KillSwitch(initial_equity_cents=100_000)
        # Run up to peak
        ks.update_equity(120_000)  # New peak
        # Drop 15%: 120,000 → 102,000
        event = ks.update_equity(102_000)
        assert event is None
        assert not ks.is_triggered
        assert ks.drawdown_pct == pytest.approx(0.15)

    def test_drawdown_triggers(self):
        """20% drawdown from peak triggers kill switch."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.update_equity(120_000)  # Peak
        # Drop 20%: 120,000 → 96,000
        event = ks.update_equity(96_000)
        assert event is not None
        assert ks.is_triggered
        assert event.reason == "drawdown"
        assert event.peak_equity_cents == 120_000

    def test_peak_updates_correctly(self):
        """Peak equity tracks the highest observed value."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.update_equity(110_000)
        ks.update_equity(105_000)  # Dip
        ks.update_equity(115_000)  # New peak
        status = ks.status()
        assert status["peak_equity_cents"] == 115_000


# ============================================================
# Consecutive error trigger
# ============================================================


class TestConsecutiveErrors:
    """Kill switch triggers after N consecutive API errors."""

    def test_single_error_no_trigger(self):
        """One error is not a problem."""
        ks = KillSwitch(initial_equity_cents=100_000)
        event = ks.record_error()
        assert event is None
        assert not ks.is_triggered

    def test_errors_reset_on_success(self):
        """A successful call resets the error counter."""
        ks = KillSwitch(initial_equity_cents=100_000)
        for _ in range(9):
            ks.record_error()
        ks.record_success()  # Resets counter
        event = ks.record_error()  # Back to 1
        assert event is None

    def test_consecutive_errors_trigger(self):
        """10 consecutive errors triggers kill switch."""
        ks = KillSwitch(initial_equity_cents=100_000)
        for i in range(9):
            event = ks.record_error()
            assert event is None
        event = ks.record_error()  # 10th error
        assert event is not None
        assert ks.is_triggered
        assert event.reason == "consecutive_errors"

    def test_custom_error_threshold(self):
        """Custom error threshold is respected."""
        config = KillSwitchConfig(max_consecutive_errors=3)
        ks = KillSwitch(initial_equity_cents=100_000, config=config)
        ks.record_error()
        ks.record_error()
        event = ks.record_error()
        assert event is not None
        assert ks.is_triggered

    def test_record_error_no_double_fire(self):
        """record_error returns existing event without creating duplicates."""
        config = KillSwitchConfig(max_consecutive_errors=3)
        ks = KillSwitch(initial_equity_cents=100_000, config=config)
        ks.record_error()
        ks.record_error()
        first_event = ks.record_error()  # 3rd error triggers
        assert first_event is not None
        assert ks.is_triggered
        assert len(ks.events) == 1

        # Further calls return None — already triggered, no new action needed
        second_event = ks.record_error()
        assert second_event is None
        assert len(ks.events) == 1  # No duplicate

    def test_record_error_after_equity_trigger(self):
        """record_error after equity-based trigger returns None (already halted)."""
        ks = KillSwitch(initial_equity_cents=100_000)
        equity_event = ks.update_equity(90_000)  # Daily loss trigger
        assert equity_event is not None
        assert ks.is_triggered

        error_event = ks.record_error()
        assert error_event is None
        assert len(ks.events) == 1


# ============================================================
# Implicit day-reset with zero equity
# ============================================================


class TestImplicitDayResetZeroEquity:
    """Zero/negative equity on day-reset falls through to kill switch checks."""

    def test_zero_equity_triggers_kill_switch(self):
        """Zero equity on implicit day-reset triggers kill switch gracefully."""
        ks = KillSwitch(initial_equity_cents=100_000)
        # Force a new day by setting _current_day to yesterday
        ks._current_day = "1999-01-01"
        event = ks.update_equity(0)
        # Should trigger kill switch (not raise ValueError)
        assert event is not None

    def test_negative_equity_triggers_kill_switch(self):
        """Negative equity on implicit day-reset triggers kill switch gracefully."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks._current_day = "1999-01-01"
        event = ks.update_equity(-500)
        assert event is not None

    def test_positive_equity_succeeds(self):
        """Positive equity on implicit day-reset works normally."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks._current_day = "1999-01-01"
        # Should not raise — equity is valid.
        # Use 95_000 to stay within drawdown/daily-loss thresholds.
        event = ks.update_equity(95_000)
        assert event is None


# ============================================================
# Manual trigger and reset
# ============================================================


class TestManualTriggerReset:
    """Manual kill switch operations."""

    def test_manual_trigger(self):
        """Manual trigger activates kill switch."""
        ks = KillSwitch(initial_equity_cents=100_000)
        event = ks.manual_trigger("suspicious activity")
        assert ks.is_triggered
        assert "manual" in event.reason
        assert "suspicious activity" in event.reason

    def test_reset_after_trigger(self):
        """Reset re-arms the kill switch."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.update_equity(90_000)  # Trigger on daily loss
        assert ks.is_triggered

        ks.reset()
        assert not ks.is_triggered
        assert ks.trigger_event is None

    def test_reset_preserves_history(self):
        """Reset keeps event history for audit trail."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.update_equity(90_000)
        ks.reset()
        assert len(ks.events) == 1  # History preserved

    def test_reset_when_not_triggered(self):
        """Reset when not triggered is a no-op (warning logged)."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.reset()  # Should not raise
        assert not ks.is_triggered

    def test_new_trading_day_resets_daily(self):
        """New trading day resets daily P&L tracking."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.update_equity(95_000)  # 5% loss
        assert ks.daily_pnl_pct == pytest.approx(-0.05)

        ks.new_trading_day()
        assert ks.daily_pnl_pct == 0.0  # Reset


# ============================================================
# Event history
# ============================================================


class TestEventHistory:
    """Kill switch event tracking."""

    def test_event_fields(self):
        """KillSwitchEvent captures full context."""
        ks = KillSwitch(initial_equity_cents=100_000)
        event = ks.update_equity(90_000, positions_open=3, orders_open=5)
        assert event.positions_open == 3
        assert event.orders_open == 5
        assert event.triggered_at is not None

    def test_event_repr(self):
        """Events have a useful repr."""
        ks = KillSwitch(initial_equity_cents=100_000)
        event = ks.update_equity(90_000)
        repr_str = repr(event)
        assert "daily_loss" in repr_str
        assert "equity=$900.00" in repr_str


# ============================================================
# Crash recovery: snapshot / restore
# ============================================================


class TestKillSwitchCrashRecovery:
    """Kill switch state must survive process restarts."""

    def test_snapshot_captures_all_fields(self):
        """snapshot_state() returns all critical fields."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.update_equity(105_000)  # New peak
        ks.update_equity(98_000)  # Drawdown
        snap = ks.snapshot_state()
        assert snap["triggered"] is False
        assert snap["peak_equity_cents"] == 105_000
        assert snap["current_equity_cents"] == 98_000
        assert snap["consecutive_errors"] == 0
        assert "current_day" in snap
        assert "day_start_equity_cents" in snap

    def test_snapshot_triggered_state(self):
        """Triggered flag is captured in snapshot."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.update_equity(90_000)  # Triggers daily loss
        snap = ks.snapshot_state()
        assert snap["triggered"] is True

    def test_restore_peak_equity(self):
        """Restored peak equity prevents the killer bug (doubled daily loss)."""
        ks = KillSwitch(initial_equity_cents=100_000)
        # Simulate pre-crash state: peak was 105k, current is 98k
        ks.restore_state(
            {
                "triggered": False,
                "peak_equity_cents": 105_000,
                "current_equity_cents": 98_000,
                "day_start_equity_cents": 100_000,
                "current_day": "2026-02-20",
                "consecutive_errors": 0,
            }
        )
        assert ks._peak_equity_cents == 105_000
        assert ks._current_equity_cents == 98_000
        # Drawdown should be (105000-98000)/105000 ≈ 6.67%
        assert ks.drawdown_pct == pytest.approx(7000 / 105000, rel=1e-4)

    def test_restore_triggered_stays_halted(self):
        """If checkpoint says triggered=True, system stays halted."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.restore_state({"triggered": True, "peak_equity_cents": 85_000})
        assert ks.is_triggered is True
        # New equity updates should be no-ops (already triggered)
        assert ks.update_equity(80_000) is None

    def test_restore_day_start_equity(self):
        """Restored day_start_equity preserves daily loss tracking."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.restore_state(
            {
                "day_start_equity_cents": 95_000,
                "current_equity_cents": 90_000,
                "current_day": "2026-02-20",
            }
        )
        # Daily loss = (90000-95000)/95000 ≈ -5.26%
        assert ks.daily_pnl_pct == pytest.approx(-5000 / 95000, rel=1e-4)

    def test_round_trip_snapshot_restore(self):
        """snapshot → restore should preserve all kill switch semantics."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.update_equity(110_000)  # New peak
        ks.update_equity(102_000)  # Below peak
        ks.record_error()
        ks.record_error()
        snap = ks.snapshot_state()

        # Simulate restart with new KillSwitch
        ks2 = KillSwitch(initial_equity_cents=100_000)
        ks2.restore_state(snap)

        assert ks2._peak_equity_cents == 110_000
        assert ks2._current_equity_cents == 102_000
        assert ks2._consecutive_errors == 2
        assert ks2.drawdown_pct == pytest.approx(8000 / 110000, rel=1e-4)
        assert ks2.is_triggered is False

    def test_restore_empty_dict_is_noop(self):
        """Restoring from empty dict should not crash."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.restore_state({})
        assert ks._peak_equity_cents == 100_000  # Unchanged

    def test_restore_none_is_noop(self):
        """Restoring from None should not crash."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.restore_state(None)
        assert ks._peak_equity_cents == 100_000

    def test_restore_partial_state(self):
        """Old checkpoint with fewer fields should restore what's available."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.restore_state({"peak_equity_cents": 120_000})
        assert ks._peak_equity_cents == 120_000
        assert ks._triggered is False  # Unchanged default

    def test_killer_bug_scenario(self):
        """The exact scenario from the plan: crash after -8% daily loss.

        Pre-crash: peak was 100k, current is 92k (day-start was 100k).
        Without restore: KillSwitch thinks peak=100k, day_start=100k → OK.
        But after crash, bankroll resets to 100k, so KillSwitch._peak=100k
        and _day_start=100k → system can lose another 10% before kill!

        With restore: peak=100k, day_start=100k, current=92k → daily_loss
        is correctly -8%, only 2% more before the kill switch fires.
        """
        # Build pre-crash state
        pre_crash = KillSwitch(initial_equity_cents=100_000)
        pre_crash.update_equity(92_000)
        snap = pre_crash.snapshot_state()

        # Simulate restart: new KillSwitch with bankroll=100k
        post_crash = KillSwitch(initial_equity_cents=100_000)
        # Without restore, daily_pnl_pct would be 0% (dangerous!)
        assert post_crash.daily_pnl_pct == 0.0

        # With restore, daily loss is correctly -8%
        post_crash.restore_state(snap)
        assert post_crash.daily_pnl_pct == pytest.approx(-0.08)

        # Now another 3% loss (to 89k) should trigger the kill switch
        event = post_crash.update_equity(89_000)
        assert event is not None
        assert event.reason == "daily_loss"
