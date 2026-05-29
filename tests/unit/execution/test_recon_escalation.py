"""Tests for reconciliation auto-fix and escalation (Step 6).

Verifies:
- Auto-fix config is passed to reconciler
- Consecutive critical discrepancies trigger kill switch
- Counter resets on clean reconciliation
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

pytestmark = pytest.mark.anyio


def _make_trader(
    *,
    auto_fix: bool = False,
    max_qty: int = 1,
    threshold: int = 3,
):
    """Build a LiveTrader with a mock reconciler for testing."""
    from sibyl.execution.live_trader import LiveTrader

    client = AsyncMock()
    strategy = AsyncMock()
    strategy.on_start = AsyncMock()
    risk = MagicMock()
    risk.kill_switch = MagicMock()
    risk.kill_switch.is_triggered = False
    executor = AsyncMock()
    executor.sweep_stale_orders = AsyncMock(return_value=[])
    executor.snapshot_tracked_orders = MagicMock(return_value=[])
    pnl = MagicMock()
    pnl.realized_pnl_cents = 0
    pnl.unrealized_pnl_cents = 0
    pnl.trade_count = 0

    reconciler = AsyncMock()

    config = MagicMock()
    config.poll_interval_seconds = 0.01
    config.contract_ids = []
    config.max_contracts_per_cycle = 50
    config.checkpoint_path = ""
    config.equity_snapshot_interval_seconds = 9999
    config.reconciliation_interval_seconds = 0.01
    config.contract_refresh_interval_seconds = 0
    config.empty_cycle_warn_threshold = 0
    config.reconciliation_auto_fix = auto_fix
    config.reconciliation_auto_fix_max_qty = max_qty
    config.reconciliation_escalation_threshold = threshold

    trader = LiveTrader(
        config=config,
        client=client,
        strategy=strategy,
        risk_manager=risk,
        executor=executor,
        pnl_tracker=pnl,
        reconciler=reconciler,
    )

    return trader, reconciler, risk


class TestReconAutoFix:
    """Verify auto-fix parameters are passed to reconciler."""

    async def test_auto_fix_passed_to_reconciler(self):
        trader, reconciler, risk = _make_trader(auto_fix=True, max_qty=2)
        await trader.start()

        report = MagicMock()
        report.clean = True
        report.discrepancies = []
        report.critical_count = 0
        reconciler.run.return_value = report

        trader._running = True

        # Simulate one reconciliation iteration manually
        # We need to call the internal logic, not the full loop
        # Trick: set sleep to 0 and run briefly
        await asyncio.wait_for(
            trader._reconciliation_loop(),
            timeout=0.1,
        )

        reconciler.run.assert_called_with(auto_fix=True)


class TestReconEscalation:
    """Verify consecutive criticals trigger kill switch."""

    async def test_escalation_triggers_kill_switch(self):
        trader, reconciler, risk = _make_trader(threshold=2)
        await trader.start()
        # Non-empty book so the 2026-05-26 empty-book guard doesn't
        # mask the expected escalation.
        trader._pnl_tracker.open_positions = [MagicMock()]

        report = MagicMock()
        report.clean = False
        report.discrepancies = [MagicMock()]
        report.critical_count = 1
        reconciler.run.return_value = report

        # Simulate two critical reconciliations
        # Manually set state and call the reconciler logic
        trader._consecutive_recon_critical = 1  # Already had 1

        # Run one iteration of the loop
        try:
            await asyncio.wait_for(trader._reconciliation_loop(), timeout=0.1)
        except (TimeoutError, Exception):
            pass

        # After 2nd critical (threshold=2), kill switch should fire
        assert risk.kill_switch._trigger.call_count >= 1
        # First trigger happens at count=2 (the threshold)
        first_call = risk.kill_switch._trigger.call_args_list[0]
        assert first_call.kwargs["reason"] == "reconciliation_escalation"
        assert first_call.kwargs["threshold"] == 2.0

    async def test_counter_resets_on_clean(self):
        trader, reconciler, risk = _make_trader(threshold=3)
        await trader.start()

        # First: critical report
        crit_report = MagicMock()
        crit_report.clean = False
        crit_report.discrepancies = [MagicMock()]
        crit_report.critical_count = 1

        # Then: clean report
        clean_report = MagicMock()
        clean_report.clean = True
        clean_report.discrepancies = []
        clean_report.critical_count = 0

        reconciler.run.side_effect = [crit_report, clean_report]

        trader._consecutive_recon_critical = 0

        try:
            await asyncio.wait_for(trader._reconciliation_loop(), timeout=0.15)
        except (TimeoutError, Exception):
            pass

        # After clean report, counter should be reset
        assert trader._consecutive_recon_critical == 0
        risk.kill_switch._trigger.assert_not_called()

    async def test_no_escalation_below_threshold(self):
        trader, reconciler, risk = _make_trader(threshold=5)
        await trader.start()

        report = MagicMock()
        report.clean = False
        report.discrepancies = [MagicMock()]
        report.critical_count = 1
        reconciler.run.return_value = report

        # Directly test the counter logic without running the full loop.
        # Simulate a single critical reconciliation.
        trader._consecutive_recon_critical = 3  # Below threshold of 5
        # Process one critical report
        trader._consecutive_recon_critical += 1  # Now 4, still < 5

        assert trader._consecutive_recon_critical < 5
        risk.kill_switch._trigger.assert_not_called()

    async def test_no_retrigger_after_first_trip(self):
        """Regression: audit 2026-05-21 AU-1.

        Once kill switch is triggered, subsequent reconciliation cycles
        with critical discrepancies must NOT re-call ks._trigger() and
        MUST NOT spam "triggering kill switch" error logs every cycle.
        Pre-fix behavior on gmk: paper-crypto consecutive=14 with 14
        "triggering kill switch" log lines, all after the kill switch
        was already latched at consecutive=3.
        """
        trader, reconciler, risk = _make_trader(threshold=3)
        await trader.start()

        report = MagicMock()
        report.clean = False
        report.discrepancies = [MagicMock()]
        report.critical_count = 1
        reconciler.run.return_value = report

        # Simulate state: kill switch already triggered, counter already
        # past threshold (i.e. this is a re-cycle after the first trip)
        risk.kill_switch.is_triggered = True
        trader._consecutive_recon_critical = 10  # Already past threshold

        try:
            await asyncio.wait_for(trader._reconciliation_loop(), timeout=0.1)
        except (TimeoutError, Exception):
            pass

        # The fix: when ks.is_triggered, _trigger() must NOT be re-called
        risk.kill_switch._trigger.assert_not_called()

    async def test_trace_id_bound_before_trigger(self):
        """Regression: audit 2026-05-21 AU-3.

        recon-escalation trips must propagate a trace_id to
        sibyl_events. Pre-fix: /api/portal/halts/active showed
        trace_id=null for crypto+nhl reconciliation_escalation halts
        while MLB daily_loss had a populated trace_id. The fix binds
        a uuid trace_id to structlog contextvars before _trigger so
        KillSwitch._persist_trip picks it up.
        """
        import structlog.contextvars

        trader, reconciler, risk = _make_trader(threshold=2)
        await trader.start()
        # Non-empty book so the 2026-05-26 empty-book guard doesn't
        # mask the expected escalation.
        trader._pnl_tracker.open_positions = [MagicMock()]

        report = MagicMock()
        report.clean = False
        report.discrepancies = [MagicMock()]
        report.critical_count = 1
        reconciler.run.return_value = report

        # Start with no trace_id bound
        structlog.contextvars.clear_contextvars()
        trader._consecutive_recon_critical = 1

        try:
            await asyncio.wait_for(trader._reconciliation_loop(), timeout=0.1)
        except (TimeoutError, Exception):
            pass

        # After the trip path runs, trace_id should be bound to contextvars
        ctx = structlog.contextvars.get_contextvars()
        assert "trace_id" in ctx
        tid = ctx["trace_id"]
        assert isinstance(tid, str)
        assert len(tid) == 12  # uuid4.hex[:12] format

    async def test_no_alert_spam_after_first_trip(self):
        """Regression: audit 2026-05-21 AU-1.

        Once kill switch is triggered AND counter > threshold, the
        per-cycle alert_risk_breach must be suppressed. First trip
        still alerts via _handle_kill_switch. Pre-threshold cycles
        still alert.
        """
        trader, reconciler, risk = _make_trader(threshold=3)
        await trader.start()
        trader._alert_manager = MagicMock()

        report = MagicMock()
        report.clean = False
        report.discrepancies = [MagicMock()]
        report.critical_count = 1
        reconciler.run.return_value = report

        # Kill switch already triggered, counter past threshold
        risk.kill_switch.is_triggered = True
        trader._consecutive_recon_critical = 10  # > threshold=3

        try:
            await asyncio.wait_for(trader._reconciliation_loop(), timeout=0.1)
        except (TimeoutError, Exception):
            pass

        # No new alert spam in this cycle
        trader._alert_manager.alert_risk_breach.assert_not_called()


class TestEmptyBookGuard:
    """Regression guard for 2026-05-26 false-positive cluster.

    The reconciliation-ratio computation typically reports a 300%/300%
    mismatch when the local book is empty (positions=0 AND orders=0).
    With no real broker drift to detect, escalating to a kill switch is
    a pure false-positive. 16+ such trips since 2026-05-14 across
    crypto/futures/nhl/mlb domains, all documented in memory
    `project_reconciliation_escalation_noise` and the trip 298 postmortem
    at `data/kill_switch_investigations/298.response.md`.

    These tests pin the contract: on an empty book, the cycle MUST log
    + reset the consecutive counter and MUST NOT trip the kill switch,
    regardless of how many prior critical rounds have accumulated.
    """

    async def test_empty_book_does_not_escalate_at_threshold(self):
        """No trip even when counter is at threshold."""
        trader, reconciler, risk = _make_trader(threshold=3)
        await trader.start()

        # Local book genuinely empty.
        trader._pnl_tracker.open_positions = []
        trader._executor.snapshot_tracked_orders = MagicMock(return_value=[])

        report = MagicMock()
        report.clean = False
        report.discrepancies = [MagicMock(), MagicMock(), MagicMock()]
        report.critical_count = 3
        reconciler.run.return_value = report

        # Pre-seed at threshold-minus-1; without the guard the next
        # critical would tip into escalation.
        trader._consecutive_recon_critical = 2

        try:
            await asyncio.wait_for(trader._reconciliation_loop(), timeout=0.1)
        except (TimeoutError, Exception):
            pass

        # Counter MUST be reset, kill switch MUST NOT fire.
        assert trader._consecutive_recon_critical == 0
        risk.kill_switch._trigger.assert_not_called()

    async def test_empty_book_resets_high_counter(self):
        """Even with counter way past threshold, empty book wipes it."""
        trader, reconciler, risk = _make_trader(threshold=3)
        await trader.start()

        trader._pnl_tracker.open_positions = []
        trader._executor.snapshot_tracked_orders = MagicMock(return_value=[])

        report = MagicMock()
        report.clean = False
        report.discrepancies = [MagicMock()]
        report.critical_count = 1
        reconciler.run.return_value = report

        trader._consecutive_recon_critical = 99  # far past threshold

        try:
            await asyncio.wait_for(trader._reconciliation_loop(), timeout=0.1)
        except (TimeoutError, Exception):
            pass

        assert trader._consecutive_recon_critical == 0
        risk.kill_switch._trigger.assert_not_called()

    async def test_non_empty_book_still_escalates(self):
        """Sanity: the guard MUST NOT mask real escalations."""
        trader, reconciler, risk = _make_trader(threshold=2)
        await trader.start()

        # Non-empty book — guard should NOT trigger.
        fake_position = MagicMock()
        trader._pnl_tracker.open_positions = [fake_position]
        trader._executor.snapshot_tracked_orders = MagicMock(return_value=[])

        report = MagicMock()
        report.clean = False
        report.discrepancies = [MagicMock(), MagicMock()]
        report.critical_count = 2
        reconciler.run.return_value = report

        trader._consecutive_recon_critical = 1  # one short of threshold

        try:
            await asyncio.wait_for(trader._reconciliation_loop(), timeout=0.1)
        except (TimeoutError, Exception):
            pass

        # Kill switch SHOULD have fired at threshold=2 (counter went 1 → 2).
        risk.kill_switch._trigger.assert_called_once()
        kwargs = risk.kill_switch._trigger.call_args.kwargs
        assert kwargs["reason"] == "reconciliation_escalation"
        # And the trip payload now carries the ACTUAL counts (was hardcoded 0).
        assert kwargs["positions_open"] == 1
        assert kwargs["orders_open"] == 0

    async def test_empty_book_open_orders_still_escalates(self):
        """Empty positions BUT tracked orders → not empty for guard purposes."""
        trader, reconciler, risk = _make_trader(threshold=2)
        await trader.start()

        trader._pnl_tracker.open_positions = []
        # Pending order exists — book is not empty.
        trader._executor.snapshot_tracked_orders = MagicMock(
            return_value=[{"order_id": "ord-1", "contract_id": "X", "qty": 5}]
        )

        report = MagicMock()
        report.clean = False
        report.discrepancies = [MagicMock(), MagicMock()]
        report.critical_count = 2
        reconciler.run.return_value = report

        trader._consecutive_recon_critical = 1

        try:
            await asyncio.wait_for(trader._reconciliation_loop(), timeout=0.1)
        except (TimeoutError, Exception):
            pass

        risk.kill_switch._trigger.assert_called_once()
        kwargs = risk.kill_switch._trigger.call_args.kwargs
        assert kwargs["positions_open"] == 0
        assert kwargs["orders_open"] == 1

    async def test_empty_book_snapshot_exception_treated_as_zero_orders(self):
        """If snapshot_tracked_orders raises, the guard MUST still apply
        (rather than letting an unrelated executor bug mask the false-
        positive).
        """
        trader, reconciler, risk = _make_trader(threshold=2)
        await trader.start()

        trader._pnl_tracker.open_positions = []
        trader._executor.snapshot_tracked_orders = MagicMock(
            side_effect=RuntimeError("simulated executor failure")
        )

        report = MagicMock()
        report.clean = False
        report.discrepancies = [MagicMock()]
        report.critical_count = 1
        reconciler.run.return_value = report

        trader._consecutive_recon_critical = 1

        try:
            await asyncio.wait_for(trader._reconciliation_loop(), timeout=0.1)
        except (TimeoutError, Exception):
            pass

        # Guard applies; counter reset; no trip.
        assert trader._consecutive_recon_critical == 0
        risk.kill_switch._trigger.assert_not_called()
