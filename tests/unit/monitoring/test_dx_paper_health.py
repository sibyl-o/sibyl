"""Tests for the dx-paper degenerate-output detector."""

from __future__ import annotations

from sibyl.monitoring.dx_paper_health import (
    DxPaperSnapshot,
    assess_dx_paper,
    snapshot_from_checkpoint,
)


class TestSnapshot:
    def test_extracts_counters(self):
        snap = snapshot_from_checkpoint(
            {"cycle_count": 14, "total_orders": 0, "total_equity_cents": 9858443, "positions": []}
        )
        assert snap == DxPaperSnapshot(cycle_count=14, total_orders=0, equity_cents=9858443)

    def test_missing_keys_default_to_zero(self):
        snap = snapshot_from_checkpoint({})
        assert snap == DxPaperSnapshot(0, 0, None)


def _snap(cycle, orders):
    return DxPaperSnapshot(cycle_count=cycle, total_orders=orders, equity_cents=None)


class TestAssess:
    def test_bootstrap_never_alarms(self):
        h = assess_dx_paper(_snap(14, 0), prior_cycle=None, prior_orders=None, prior_idle=0)
        assert h.bootstrap is True
        assert h.degenerate is False

    def test_cycles_and_orders_advancing_is_ok(self):
        h = assess_dx_paper(_snap(20, 3), prior_cycle=14, prior_orders=0, prior_idle=0)
        assert h.degenerate is False
        assert h.consecutive_idle == 0
        assert h.orders_advanced == 3

    def test_one_idle_check_not_yet_degenerate(self):
        # +6 cycles, 0 new orders, first idle check → below window=2.
        h = assess_dx_paper(_snap(20, 0), prior_cycle=14, prior_orders=0, prior_idle=0, window=2)
        assert h.degenerate is False
        assert h.consecutive_idle == 1

    def test_idle_for_window_is_degenerate(self):
        # Second consecutive cycles-but-no-orders check → degenerate.
        h = assess_dx_paper(_snap(26, 0), prior_cycle=20, prior_orders=0, prior_idle=1, window=2)
        assert h.degenerate is True
        assert h.consecutive_idle == 2
        assert "DEGENERATE" in h.reason

    def test_new_order_resets_the_idle_streak(self):
        h = assess_dx_paper(_snap(26, 1), prior_cycle=20, prior_orders=0, prior_idle=1, window=2)
        assert h.degenerate is False
        assert h.consecutive_idle == 0

    def test_no_cycle_advance_is_not_idle_degenerate(self):
        # Engine stuck (cycles flat) is the CLI's freshness concern, not "idle output".
        h = assess_dx_paper(_snap(14, 0), prior_cycle=14, prior_orders=0, prior_idle=1, window=2)
        assert h.degenerate is False
        assert h.consecutive_idle == 0
