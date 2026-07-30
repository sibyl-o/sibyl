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


class TestDxPaperPageCooldown:
    """dx-paper health runs HOURLY and a dead engine is a STICKY fault, so a
    critical (dedup-bypassing) alert every tick would page ~24x/day for one
    condition (panel review, 2026-07-30). Page on the transition, then at most
    once per re-alert window; clear on recovery so the next fault is loud."""

    @staticmethod
    def _state(tmp_path, **fields):
        import json

        p = tmp_path / "dx_health.json"
        p.write_text(json.dumps(fields))
        return p

    def test_first_detection_pages(self, tmp_path):
        from sibyl.cli import _dx_paper_should_page

        # No stamp (fresh, or cleared by a healthy tick) -> transition -> page.
        assert _dx_paper_should_page(self._state(tmp_path)) is True

    def test_missing_state_file_pages(self, tmp_path):
        from sibyl.cli import _dx_paper_should_page

        assert _dx_paper_should_page(tmp_path / "nope.json") is True

    def test_repeat_inside_window_is_suppressed(self, tmp_path):
        from datetime import UTC, datetime

        from sibyl.cli import _dx_paper_should_page

        recent = datetime.now(UTC).isoformat()
        assert _dx_paper_should_page(self._state(tmp_path, last_paged_at=recent)) is False

    def test_repeat_after_window_pages_again(self, tmp_path):
        from datetime import UTC, datetime, timedelta

        from sibyl.cli import _DX_PAPER_REALERT_SECONDS, _dx_paper_should_page

        old = (datetime.now(UTC) - timedelta(seconds=_DX_PAPER_REALERT_SECONDS + 60)).isoformat()
        assert _dx_paper_should_page(self._state(tmp_path, last_paged_at=old)) is True

    def test_corrupt_state_fails_open_and_pages(self, tmp_path):
        """A cooldown that suppresses because its OWN bookkeeping broke is
        worse than a duplicate page."""
        from sibyl.cli import _dx_paper_should_page

        p = tmp_path / "corrupt.json"
        p.write_text("{not json")
        assert _dx_paper_should_page(p) is True

    def test_stamp_roundtrip_and_recovery_clear(self, tmp_path):
        import json

        from sibyl.cli import _dx_paper_should_page, _dx_paper_stamp

        p = self._state(tmp_path, cycle_count=7)
        _dx_paper_stamp(p, paged=True)
        assert "last_paged_at" in json.loads(p.read_text())
        assert json.loads(p.read_text())["cycle_count"] == 7  # merges, not clobbers
        assert _dx_paper_should_page(p) is False

        _dx_paper_stamp(p, paged=False)  # recovered
        assert "last_paged_at" not in json.loads(p.read_text())
        assert _dx_paper_should_page(p) is True  # next fault is a fresh transition
