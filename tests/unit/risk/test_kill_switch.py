"""Tests for kill switch — Layer 6 (nuclear option) of risk hierarchy."""

from __future__ import annotations

import pytest

from sibyl.risk.kill_switch import (
    KillSwitch,
    KillSwitchConfig,
    KillSwitchEvent,
    format_trigger_metric,
)

from ..pg_seal import seal_database


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    """Every test here is sealed off the database (#2373 round 3). A trip consults
    ``LessonsStore`` through ``sibyl.db`` (fail-soft); unsealed, this file's tests made 32
    real connection attempts (the round-2 verify's count). Measured: no test may reach
    libpq."""
    seal = seal_database(monkeypatch)
    yield seal
    assert seal.reached_libpq == 0, "a connection attempt got past the seal to libpq"


def test_every_test_in_this_module_is_sealed(request):
    """The seal must be AUTOUSE: a test that forgot to ask for it would reach a database."""
    assert "no_database" in request.fixturenames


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

    def test_a_success_while_tripped_keeps_the_trip_count(self):
        """#2373: while triggered, a success leaves the error count alone, as an error does.
        The per-contract loop now runs under a trip and records a success per contract, so
        without this a consecutive_errors trip's count would be zeroed in the checkpoint."""
        ks = KillSwitch(
            initial_equity_cents=100_000, config=KillSwitchConfig(max_consecutive_errors=3)
        )
        for _ in range(3):
            ks.record_error()
        assert ks.is_triggered
        ks.record_success()
        assert ks.snapshot_state()["consecutive_errors"] == 3
        ks.reset()
        ks.record_error()
        ks.record_success()
        assert ks.snapshot_state()["consecutive_errors"] == 0, "untripped, a success still resets"

    def test_a_success_under_a_restored_trip_keeps_the_count(self):
        """#2373 round 2 (M3): the guard keys on the TRIP, not on its event. A trip restored
        from a checkpoint carries no event, and a guard keyed on the event let a success
        zero its count."""
        config = KillSwitchConfig(max_consecutive_errors=3)
        before = KillSwitch(initial_equity_cents=100_000, config=config)
        for _ in range(3):
            before.record_error()
        ks = KillSwitch(initial_equity_cents=100_000, config=config)
        ks.restore_state(before.snapshot_state())
        assert ks.is_triggered and ks.trigger_event is None, "not the restored-trip shape"
        assert ks.snapshot_state()["consecutive_errors"] == 3
        ks.record_success()
        assert ks.snapshot_state()["consecutive_errors"] == 3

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

    def test_last_trigger_reason(self):
        """last_trigger_reason is None when armed, the reason when tripped, and
        None again after reset — the reconciliation auto-clear branches on it."""
        ks = KillSwitch(initial_equity_cents=100_000)
        assert ks.last_trigger_reason is None

        ks.update_equity(90_000)  # daily-loss trip
        assert ks.is_triggered
        assert ks.last_trigger_reason == "daily_loss"

        ks.reset()
        assert ks.last_trigger_reason is None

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


class TestTriggerMetricRendering:
    """``format_trigger_metric`` honors each reason's metric semantics.

    Regression for the recurring "300%/300%" misread: a
    ``reconciliation_escalation`` trip carries value==threshold==3 — a
    consecutive-round COUNT, not a fraction. The old blanket ``:.2%`` rendered
    that structural identity as a bogus 300% breach in logs and the gmk
    anomaly-triage lessons, confounding triage of this benign cluster
    (OPS_TICKET #1460 and siblings). Counts must render as plain integers;
    genuine fraction reasons (daily_loss/drawdown) must keep the percent form.
    """

    def test_count_reasons_render_as_integers(self):
        for reason in (
            "reconciliation_escalation",
            "consecutive_errors",
            "velocity_losing_streak",
        ):
            assert format_trigger_metric(reason, 3.0) == "3"
            assert format_trigger_metric(reason, 10.0) == "10"

    def test_fraction_reasons_keep_percent(self):
        assert format_trigger_metric("daily_loss", 0.05) == "5.00%"
        assert format_trigger_metric("drawdown", 0.123) == "12.30%"
        assert format_trigger_metric("rolling_realized_loss", 0.08) == "8.00%"

    def test_ratio_reason_renders_as_decimal(self):
        assert format_trigger_metric("velocity_low_sharpe", 0.42) == "0.42"
        assert format_trigger_metric("velocity_low_sharpe", -0.5) == "-0.50"

    def test_unknown_reason_defaults_to_percent(self):
        # Manual halts (value==threshold==0) and any future reason fall through
        # to the percent form — preserves pre-existing behavior.
        assert format_trigger_metric("manual: operator", 0.0) == "0.00%"

    def test_reconciliation_escalation_repr_is_not_300_percent(self):
        # The exact shape that recurred on gmk (anomaly 5833: equity $9,352.59,
        # 6 open positions, value==threshold==3).
        event = KillSwitchEvent(
            reason="reconciliation_escalation",
            trigger_value=3.0,
            threshold=3.0,
            equity_at_trigger_cents=935_259,
            peak_equity_cents=1_000_000,
            positions_open=6,
            orders_open=0,
        )
        repr_str = repr(event)
        assert "value=3, threshold=3" in repr_str
        assert "300.00%" not in repr_str
        assert "equity=$9352.59" in repr_str

    def test_daily_loss_repr_still_percent(self):
        event = KillSwitchEvent(
            reason="daily_loss",
            trigger_value=0.05,
            threshold=0.04,
            equity_at_trigger_cents=90_000,
            peak_equity_cents=100_000,
            positions_open=0,
            orders_open=0,
        )
        assert "value=5.00%, threshold=4.00%" in repr(event)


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

    def test_snapshot_captures_trigger_reason(self):
        """#806: the trip reason is in the snapshot. Without it, a restarted
        trader reads last_trigger_reason=None and the reconciliation
        auto-clear gate can never match its latch — the 19h NHL/Weather
        recon-latch outage class (postmortem 2026-05-13 action P1-6)."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.update_equity(90_000)  # daily-loss trip
        snap = ks.snapshot_state()
        assert snap["triggered"] is True
        assert snap["trigger_reason"] == "daily_loss"

    def test_restore_preserves_trigger_reason(self):
        """#806 round-trip: a fresh KillSwitch restored from a tripped
        snapshot reports the SAME last_trigger_reason (via the recovered
        reason, since the in-memory event is not rebuilt on restore), so the
        recon auto-clear branch survives a process restart."""
        src = KillSwitch(initial_equity_cents=100_000)
        src.update_equity(90_000)
        snap = src.snapshot_state()

        restored = KillSwitch(initial_equity_cents=100_000)
        restored.restore_state(snap)
        assert restored.is_triggered is True
        assert restored.last_trigger_reason == "daily_loss"

    def test_restore_without_reason_is_none_not_crash(self):
        """A legacy checkpoint written before #806 (no trigger_reason key)
        restores cleanly: still halted, reason just None — the degraded
        pre-fix behavior, never an exception."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.restore_state({"triggered": True, "peak_equity_cents": 85_000})
        assert ks.is_triggered is True
        assert ks.last_trigger_reason is None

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


class TestTriggerReasonSurvivesRestart:
    """The trip *reason* must survive the checkpoint round-trip.

    Root cause of the 2026-06-05 stuck NHL/Weather ``reconciliation_escalation``
    halts: ``snapshot_state`` persisted ``triggered=True`` but NOT the trigger
    reason, and ``restore_state`` set ``_triggered=True`` without rebuilding the
    event — so ``last_trigger_reason`` returned ``None`` after any restart. The
    reconciliation auto-clear (``live_trader._reconciliation_loop``) is gated on
    ``last_trigger_reason == "reconciliation_escalation"``, so once a daemon
    restarted (e.g. the post-merge stale-daemon restart hook) the self-heal was
    dead and the latch stuck forever even after reconciliation went clean.
    """

    def test_snapshot_captures_trigger_reason(self) -> None:
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.trigger("reconciliation_escalation")
        snap = ks.snapshot_state()
        assert snap["trigger_reason"] == "reconciliation_escalation"

    def test_snapshot_reason_is_none_when_untriggered(self) -> None:
        ks = KillSwitch(initial_equity_cents=100_000)
        snap = ks.snapshot_state()
        assert snap["trigger_reason"] is None

    def test_restore_recovers_last_trigger_reason(self) -> None:
        """The fix: after restore, last_trigger_reason is the persisted reason."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.restore_state({"triggered": True, "trigger_reason": "reconciliation_escalation"})
        assert ks.is_triggered is True
        assert ks.last_trigger_reason == "reconciliation_escalation"

    def test_round_trip_preserves_reason_for_autoclear(self) -> None:
        """The exact stuck-latch scenario: trip → snapshot → restart → restore.

        The restored KillSwitch must report the recon reason so the auto-clear
        gate (``last_trigger_reason == "reconciliation_escalation"``) passes and
        the latch can self-heal once reconciliation is clean again.
        """
        pre = KillSwitch(initial_equity_cents=100_000)
        pre.trigger("reconciliation_escalation")
        snap = pre.snapshot_state()

        post = KillSwitch(initial_equity_cents=100_000)
        post.restore_state(snap)
        assert post.is_triggered is True
        assert post.last_trigger_reason == "reconciliation_escalation"

    def test_restored_reason_does_not_mask_a_real_event(self) -> None:
        """A live trip after restore takes precedence over the restored reason."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.restore_state({"triggered": True, "trigger_reason": "reconciliation_escalation"})
        # Operator resets, then a genuine drawdown trips later.
        ks.reset()
        assert ks.last_trigger_reason is None
        event = ks.update_equity(80_000)
        assert event is not None
        assert ks.last_trigger_reason == event.reason

    def test_reset_clears_restored_reason(self) -> None:
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.restore_state({"triggered": True, "trigger_reason": "reconciliation_escalation"})
        ks.reset()
        assert ks.last_trigger_reason is None

    def test_rebase_clears_restored_reason(self) -> None:
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.restore_state({"triggered": True, "trigger_reason": "reconciliation_escalation"})
        ks.rebase_for_paper_reset(100_000, basis_day="2026-06-06@INTERNAL_UTC")
        assert ks.last_trigger_reason is None

    def test_restore_old_checkpoint_without_reason_is_safe(self) -> None:
        """Old checkpoints lack trigger_reason — restore must not crash."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.restore_state({"triggered": True, "peak_equity_cents": 90_000})
        assert ks.is_triggered is True
        assert ks.last_trigger_reason is None


# ============================================================
# PM #6 — paper-reset re-trip loop regression
# ============================================================


class TestRebaseForPaperReset:
    """Postmortem 2026-05-13 PM #6 — defensive hardening for the daily-reset path.

    The reported symptom (paper traders re-tripping the kill switch
    every 00:05 UTC) was traced in the postmortem (§Component 1, line 71)
    to **zombie processes** from a defunct ``/opt/sibyl/current/``
    deployment writing ``triggered=true`` back to the checkpoint files
    that the new code was writing ``triggered=false`` to. PR #83's
    ``zombie_check.sh`` hourly timer addresses that root cause directly.

    The ``rebase_for_paper_reset`` method shipped here is **defensive
    hardening** for the reset script. The old sequence
    (``restore_state`` → ``update_equity`` → ``reset``) works correctly
    today only because :meth:`update_equity` short-circuits at
    ``kill_switch.py:265-266`` when ``_triggered=True``. That implicit
    dependency is fragile — anyone "fixing" the early-return (e.g. to
    re-evaluate drawdown on a more conservative threshold) would
    immediately reintroduce the persistence bug. The atomic rebase
    method removes the dependency.

    Tests below pin the contract that the new method is fully atomic:
    no trigger callback fires, full state lands in one transition,
    post-rebase equity updates don't trip on the rebased peak.
    """

    def _make_tripped_ks(self) -> KillSwitch:
        """Build a KillSwitch in the post-trip state the reset path sees.

        peak=$100, current=$80 → 20% drawdown, past the 10% default
        ``max_daily_loss_pct``. Triggered=True, ready to demonstrate
        the rebase API on the same starting state the reset script reads
        from disk.
        """
        ks = KillSwitch(initial_equity_cents=10_000)  # $100 in cents
        ks.update_equity(8_000)  # 20% daily loss — trips on default thresholds
        assert ks.is_triggered, "fixture precondition: ks must be tripped"
        return ks

    def test_rebase_for_paper_reset_does_not_fire_trigger(self) -> None:
        """The fix: rebase_for_paper_reset is atomic — no callback.

        Same starting state, but using the new method: zero on_trigger
        callbacks fire because _triggered is cleared BEFORE any equity
        comparison. The trigger path is never entered. Mirrors the audit
        contract: paper-mode reset must not produce phantom trip events
        in sibyl_events."""
        tripped = self._make_tripped_ks()
        snap = tripped.snapshot_state()

        on_trigger_calls: list[KillSwitchEvent] = []
        new_ks = KillSwitch(
            initial_equity_cents=8_000,
            on_trigger=lambda evt: on_trigger_calls.append(evt),
        )
        new_ks.restore_state(snap)
        # The fix: single atomic call replaces update_equity + reset.
        new_ks.rebase_for_paper_reset(8_000, basis_day="2026-05-15@INTERNAL_UTC")

        assert len(on_trigger_calls) == 0, "rebase_for_paper_reset must not enter the trigger path"
        assert new_ks.is_triggered is False

    def test_rebase_clears_state_atomically(self) -> None:
        """All five state fields land on the post-rebase values in one shot."""
        ks = self._make_tripped_ks()
        ks.rebase_for_paper_reset(12_345, basis_day="2026-05-15@INTERNAL_UTC")
        snap = ks.snapshot_state()

        assert snap["triggered"] is False
        assert snap["peak_equity_cents"] == 12_345
        assert snap["current_equity_cents"] == 12_345
        assert snap["day_start_equity_cents"] == 12_345
        assert snap["current_day"] == "2026-05-15@INTERNAL_UTC"
        assert snap["consecutive_errors"] == 0
        # Velocity history must be cleared so slow-bleed detector doesn't
        # fire on stale data after rebase.
        assert ks._daily_pnl_history == []  # type: ignore[attr-defined]

    def test_rebase_then_normal_update_does_not_trip(self) -> None:
        """Post-rebase, a same-equity update_equity must NOT re-trip.

        The end-to-end flywheel test: rebase → trader restarts → first
        poll cycle calls update_equity with the current equity. With the
        old ordering bug, update_equity from the reset script would have
        already tripped; with the fix, peak == current → drawdown 0%,
        no trip from this path either."""
        ks = self._make_tripped_ks()
        ks.rebase_for_paper_reset(8_000, basis_day="2026-05-15@INTERNAL_UTC")
        # Simulate the trader's first post-restart poll cycle.
        event = ks.update_equity(8_000)
        assert event is None
        assert ks.is_triggered is False

    def test_rebase_rejects_non_positive_equity(self) -> None:
        """Don't silently rebase to zero — operator should investigate."""
        ks = self._make_tripped_ks()
        with pytest.raises(ValueError, match="non-positive equity"):
            ks.rebase_for_paper_reset(0)
        with pytest.raises(ValueError, match="non-positive equity"):
            ks.rebase_for_paper_reset(-1)

    def test_rebase_default_day_uses_this_books_own_key(self) -> None:
        """No explicit day → this book's own key, tagged with its basis.

        These switches are built without a domain, so their basis is
        ``INTERNAL_UTC`` and the date part is still the UTC date this test
        originally asserted. What changed is that the key now carries the
        calendar that produced it. That tag is the whole point: a bare
        ``"2026-09-08"`` is a valid day under both the old UTC rule and the
        Eastern one a sports book now runs on, and it means different days.
        """
        from datetime import UTC, datetime

        # Bracketed by a read before and after: the rebase reads its own clock, so
        # a midnight landing between the two would fail a correct implementation.
        before = datetime.now(UTC).strftime("%Y-%m-%d")
        ks = self._make_tripped_ks()
        ks.rebase_for_paper_reset(8_000)
        after = datetime.now(UTC).strftime("%Y-%m-%d")
        assert ks.snapshot_state()["current_day"] in {
            f"{before}@INTERNAL_UTC",
            f"{after}@INTERNAL_UTC",
        }


# ============================================================
# Rolling-realized-loss trigger
# ============================================================


def _roll_day(ks: KillSwitch, new_equity_cents: int) -> None:
    """Force a day-boundary crossing then update equity.

    Mirrors the pattern used by TestImplicitDayResetZeroEquity: rewind
    `_current_day` to a known-past sentinel so the next `update_equity`
    call records yesterday's PnL into `_daily_pnl_history` and resets
    the day-start equity. This avoids depending on real wallclock.
    """
    ks._current_day = "1999-01-01"
    ks.update_equity(new_equity_cents)


class TestRollingRealizedLoss:
    """Rolling sum of last N days' PnL% triggers kill on cumulative loss."""

    def _config(self, **overrides) -> KillSwitchConfig:
        # Use a 3-day window for compactness; raise daily and drawdown
        # ceilings so individual days don't trip those layers.
        defaults: dict = {
            "max_daily_loss_pct": 0.5,
            "max_drawdown_pct": 0.5,
            "rolling_realized_loss_enabled": True,
            "rolling_realized_loss_window_days": 3,
            "max_rolling_realized_loss_pct": 0.05,
        }
        defaults.update(overrides)
        return KillSwitchConfig(**defaults)

    def test_disabled_by_default(self):
        """Stock config: rolling check is off, no trigger from cumulative loss."""
        ks = KillSwitch(initial_equity_cents=100_000)
        # Drift down 4% per day for 3 days; without rolling check, no halt.
        for new_eq in (96_000, 92_000, 88_000):
            _roll_day(ks, new_eq)
        assert not ks.is_triggered

    def test_window_not_full_no_trigger(self):
        """Need ≥ window_days observations before the check fires."""
        ks = KillSwitch(initial_equity_cents=100_000, config=self._config())
        # Only 2 days of history (window is 3).
        _roll_day(ks, 95_000)  # -5%
        _roll_day(ks, 90_000)  # -5.3%
        assert not ks.is_triggered
        assert len(ks._daily_pnl_history) == 2

    def test_net_loss_below_threshold_no_trigger(self):
        """3 days totalling -3% is below 5% threshold → no halt."""
        ks = KillSwitch(initial_equity_cents=100_000, config=self._config())
        _roll_day(ks, 99_000)  # -1%
        _roll_day(ks, 98_010)  # -1%
        _roll_day(ks, 97_030)  # -1%
        assert not ks.is_triggered

    def test_net_loss_meets_threshold_triggers(self):
        """3 days summing to -6% trips the 5% threshold."""
        ks = KillSwitch(initial_equity_cents=100_000, config=self._config())
        _roll_day(ks, 98_000)  # -2%
        _roll_day(ks, 96_040)  # -2%
        _roll_day(ks, 94_120)  # -2% → cumulative ≈ -6%
        assert ks.is_triggered
        assert ks.trigger_event is not None
        assert ks.trigger_event.reason == "rolling_realized_loss"

    def test_short_streak_with_rolling_loss_triggers(self):
        """Velocity (5-day streak) misses a 2-day loss; rolling catches it.

        +1%, -3%, -3% over a 3-day window with 4% threshold: only 2
        losing days (no streak hit) yet cumulative -5% trips rolling.
        """
        cfg = self._config(
            velocity_enabled=True,
            max_consecutive_losing_days=5,
            min_rolling_7d_sharpe=-10.0,  # effectively disable Sharpe path
            max_rolling_realized_loss_pct=0.04,
        )
        ks = KillSwitch(initial_equity_cents=100_000, config=cfg)
        _roll_day(ks, 101_000)  # +1%
        _roll_day(ks, 97_970)  # -3% (1-day streak)
        assert not ks.is_triggered
        _roll_day(ks, 95_032)  # -3% — sum of last 3 ≈ -5%, trips
        assert ks.is_triggered
        assert ks.trigger_event.reason == "rolling_realized_loss"

    def test_recovery_clears_window_loss(self):
        """A profitable day pushes the rolling sum back above threshold."""
        ks = KillSwitch(initial_equity_cents=100_000, config=self._config())
        _roll_day(ks, 97_000)  # -3%
        _roll_day(ks, 94_090)  # -3%
        # Sum so far ≈ -6%, but we only have 2 obs (window is 3).
        _roll_day(ks, 99_000)  # +5.2% recovery — sum ≈ -0.8%, no trip
        assert not ks.is_triggered

    def test_history_capped_at_window_or_seven(self):
        """History deque is bounded by max(7, window_days)."""
        cfg = self._config(rolling_realized_loss_window_days=10)
        ks = KillSwitch(initial_equity_cents=1_000_000, config=cfg)
        # Append 15 small days; cap should be 10.
        for i in range(15):
            ks._current_day = f"1999-01-{i + 1:02d}"
            ks.update_equity(1_000_000)  # 0% PnL — won't trigger
        assert len(ks._daily_pnl_history) == 10

    def test_invalid_threshold_rejected(self):
        with pytest.raises(ValueError, match="max_rolling_realized_loss_pct"):
            KillSwitchConfig(max_rolling_realized_loss_pct=1.5)
        with pytest.raises(ValueError, match="max_rolling_realized_loss_pct"):
            KillSwitchConfig(max_rolling_realized_loss_pct=0)

    def test_invalid_window_rejected(self):
        with pytest.raises(ValueError, match="rolling_realized_loss_window_days"):
            KillSwitchConfig(rolling_realized_loss_window_days=1)

    def test_on_trigger_callback_fires_on_rolling_loss(self):
        """The on_trigger hook is invoked exactly once on a rolling-loss trip.

        Wiring path: factory builds an audit/Telegram closure → passes via
        RiskManager → KillSwitch.on_trigger. A failure inside the callback
        is logged but does not propagate (best-effort observability).
        """
        captured: list = []

        def _hook(event):
            captured.append(event)

        ks = KillSwitch(
            initial_equity_cents=100_000,
            config=self._config(),
            on_trigger=_hook,
        )
        _roll_day(ks, 98_000)  # -2%
        _roll_day(ks, 96_040)  # -2%
        assert captured == []
        _roll_day(ks, 94_120)  # -2%, cumulative -6% trips
        assert len(captured) == 1
        assert captured[0].reason == "rolling_realized_loss"

    def test_on_trigger_callback_failure_is_swallowed(self):
        """A raising callback must not block the halt path."""

        def _broken(event):
            raise RuntimeError("audit pipe closed")

        ks = KillSwitch(
            initial_equity_cents=100_000,
            config=self._config(),
            on_trigger=_broken,
        )
        _roll_day(ks, 98_000)
        _roll_day(ks, 96_040)
        # Should not raise even though the callback throws.
        _roll_day(ks, 94_120)
        assert ks.is_triggered


class TestLessonsConsultOnTrip:
    """Audit 2026-05-21 L1: kill-switch trip consults the lessons table."""

    def test_consult_called_with_reason(self, caplog):
        """On trigger, lookup_by_topic is called with the reason; any
        matching lessons logged at info level."""
        import logging
        from unittest.mock import patch

        ks = KillSwitch(initial_equity_cents=100_000)

        with patch(
            "sibyl.learning.lessons.lookup_by_topic",
            return_value=[
                {
                    "id": 42,
                    "created_at": "2026-05-11T04:02:00Z",
                    "summary": "prior reconciliation_escalation incident",
                }
            ],
        ) as mock_lookup:
            caplog.set_level(logging.INFO, logger="sibyl.risk.kill_switch")
            ks.manual_trigger(reason="reconciliation_escalation")

        # manual_trigger prefixes reason with "manual: "; the consult
        # passes the prefixed reason through verbatim.
        mock_lookup.assert_called_once_with(topic="manual: reconciliation_escalation", limit=5)
        msgs = [r.getMessage() for r in caplog.records]
        assert any("KILL SWITCH consult: 1 prior lessons" in m for m in msgs)
        assert any("prior reconciliation_escalation incident" in m for m in msgs)

    def test_consult_silent_on_lookup_failure(self):
        """lookup_by_topic failure must not propagate; trip still fires."""
        from unittest.mock import patch

        ks = KillSwitch(initial_equity_cents=100_000)

        with patch(
            "sibyl.learning.lessons.lookup_by_topic",
            side_effect=RuntimeError("no db"),
        ):
            ks.manual_trigger(reason="daily_loss")  # must not raise
        assert ks.is_triggered

    def test_no_consult_log_when_no_matches(self, caplog):
        """Empty lookup result emits no consult log lines."""
        import logging
        from unittest.mock import patch

        ks = KillSwitch(initial_equity_cents=100_000)

        with patch(
            "sibyl.learning.lessons.lookup_by_topic",
            return_value=[],
        ):
            caplog.set_level(logging.INFO, logger="sibyl.risk.kill_switch")
            ks.manual_trigger(reason="novel_failure_mode")

        msgs = [r.getMessage() for r in caplog.records]
        assert not any("KILL SWITCH consult" in m for m in msgs)


# ============================================================
# Ruin: equity measured against the bankroll, not a movable anchor
# ============================================================


class TestRuin:
    """The MLB paper book sat at 5c of equity against a 100,000c bankroll with the kill
    switch untriggered (gmk checkpoint, 2026-11-28): every rebase sets peak = current,
    so drawdown read 0%. Ruin is measured against the bankroll the switch was built
    with, which nothing moves."""

    #: Daily and drawdown ceilings out of the way, so only ruin can trip.
    _WIDE = {"max_daily_loss_pct": 1.0, "max_drawdown_pct": 1.0}

    def _ks(self, **overrides) -> KillSwitch:
        return KillSwitch(
            initial_equity_cents=100_000, config=KillSwitchConfig(**{**self._WIDE, **overrides})
        )

    def _ruined(self) -> KillSwitch:
        ks = self._ks()
        event = ks.update_equity(5)
        assert event is not None and event.reason == "ruin", "fixture precondition"
        return ks

    def test_default_is_half_the_bankroll_as_a_fraction(self):
        assert KillSwitchConfig().max_ruin_loss_pct == 0.50
        assert KillSwitch(initial_equity_cents=100_000).ruin_floor_cents == 50_000

    @pytest.mark.parametrize("bad", [0.0, -0.1, 1.5, 50.0])
    def test_a_ruin_fraction_outside_zero_to_one_is_refused(self, bad):
        with pytest.raises(ValueError, match="max_ruin_loss_pct"):
            KillSwitchConfig(max_ruin_loss_pct=bad)

    def test_equity_at_the_floor_trips_ruin(self):
        ks = self._ks()
        event = ks.update_equity(50_000)
        assert event is not None
        assert event.reason == "ruin"
        assert event.trigger_value == pytest.approx(0.5)
        assert event.threshold == 0.5
        assert event.equity_at_trigger_cents == 50_000
        assert ks.last_trigger_reason == "ruin"

    def test_one_cent_above_the_floor_does_not(self):
        ks = self._ks()
        assert ks.update_equity(50_001) is None
        assert not ks.is_triggered

    def test_ruin_is_reported_before_the_daily_loss_a_new_day_would_clear(self):
        """Default ceilings: a 60% day is also a daily_loss, which the daily reset
        clears. Ruin is checked first, so the trip names the reason that sticks."""
        ks = KillSwitch(initial_equity_cents=100_000)
        event = ks.update_equity(40_000)
        assert event is not None and event.reason == "ruin"

    def test_a_rebase_laundered_bleed_still_trips(self):
        """The MLB path: each day a fresh peak at the reduced equity, so drawdown and
        daily loss both read zero. Ruin does not care where the peak is."""
        ks = KillSwitch(
            initial_equity_cents=100_000,
            config=KillSwitchConfig(max_daily_loss_pct=0.05, max_drawdown_pct=0.10),
        )
        equity = 100_000
        while True:
            equity = equity * 96 // 100  # 4%: under both the daily and drawdown limits
            event = ks.update_equity(equity)
            if event is not None:
                break
            ks.rebase_for_paper_reset(equity)
        assert event.reason == "ruin"
        assert equity <= 50_000
        assert ks.drawdown_pct < 0.10  # what the old ladder saw

    def test_the_restored_mlb_checkpoint_trips_on_its_first_update(self):
        """The checkpoint as it stood on gmk: peak = current = day start = 5c."""
        ks = KillSwitch(initial_equity_cents=100_000)
        ks.restore_state(
            {
                "triggered": False,
                "trigger_reason": None,
                "peak_equity_cents": 5,
                "current_equity_cents": 5,
                "day_start_equity_cents": 5,
                "current_day": ks.snapshot_state()["current_day"],
                "consecutive_errors": 0,
            }
        )
        assert ks.drawdown_pct == 0.0
        event = ks.update_equity(5)
        assert event is not None and event.reason == "ruin"

    def test_check_ruin_alone_trips_without_the_day_checks(self):
        ks = self._ks()
        event = ks.check_ruin(1_000, positions_open=2)
        assert event is not None and event.reason == "ruin"
        assert event.positions_open == 2
        assert ks.status()["current_equity_cents"] == 1_000

    def test_check_ruin_above_the_floor_changes_nothing(self):
        ks = self._ks()
        before = ks.snapshot_state()
        assert ks.check_ruin(60_000) is None
        assert ks.snapshot_state() == before

    def test_a_rebase_refuses_to_clear_ruin_and_mutates_nothing(self):
        from sibyl.risk.kill_switch import RuinLatchedError

        ks = self._ruined()
        before = ks.snapshot_state()
        with pytest.raises(RuinLatchedError):
            ks.rebase_for_paper_reset(100_000)
        assert ks.snapshot_state() == before
        assert ks.is_triggered

    def test_a_ruin_latch_restored_from_a_checkpoint_is_refused_too(self):
        from sibyl.risk.kill_switch import RuinLatchedError

        snap = self._ruined().snapshot_state()
        assert snap["trigger_reason"] == "ruin"
        restored = KillSwitch(initial_equity_cents=5)  # the reset script's construction
        restored.restore_state(snap)
        with pytest.raises(RuinLatchedError):
            restored.rebase_for_paper_reset(5)
        assert restored.is_triggered

    def test_a_baseline_rebase_cannot_clear_it_either(self):
        ks = self._ruined()
        assert (
            ks.rebase_baseline_scale(current_equity_cents=100_000, peak_equity_cents=100_000)
            is False
        )
        assert ks.is_triggered

    def test_the_operator_reset_clears_it_and_the_next_update_rechecks(self, caplog):
        import logging

        ks = self._ruined()
        caplog.set_level(logging.WARNING, logger="sibyl.risk.kill_switch")
        ks.reset()
        assert not ks.is_triggered
        assert any("ruin floor" in r.getMessage() for r in caplog.records)
        event = ks.update_equity(5)
        assert event is not None and event.reason == "ruin"

    def test_after_an_operator_reset_a_recapitalized_book_trades(self):
        ks = self._ruined()
        ks.reset()
        assert ks.update_equity(80_000) is None
        assert not ks.is_triggered

    def test_the_anchor_is_not_checkpointed_or_moved_by_a_restore(self):
        ks = self._ks()
        snap = ks.snapshot_state()
        assert "ruin_floor_cents" not in snap
        ks.restore_state({**snap, "peak_equity_cents": 5, "current_equity_cents": 5})
        assert ks.ruin_floor_cents == 50_000

    def test_a_switch_built_with_no_bankroll_has_no_ruin_check(self):
        ks = KillSwitch(initial_equity_cents=0)
        assert ks.ruin_floor_cents is None
        assert ks.check_ruin(0) is None

    def test_the_ruin_metric_renders_as_a_percent(self):
        assert format_trigger_metric("ruin", 0.5) == "50.00%"
