"""Tests for LiveLineTracker — post-bet line movement quality."""

from __future__ import annotations

import pytest

from sibyl.monitoring.live_line_tracker import BetQuality, LiveLineTracker

# ---------------------------------------------------------------------------
# BetQuality properties
# ---------------------------------------------------------------------------


class TestBetQuality:
    def test_adverse_move_yes_side(self) -> None:
        """YES bet: adverse = price drops below entry."""
        bq = BetQuality(
            contract_id="c1",
            entry_price=60,
            min_price_after=50,
            max_price_after=65,
            current_price=55,
            n_updates=5,
            side="yes",
        )
        # (60 - 50) / 60 * 100 = 16.67 bps
        assert bq.adverse_move_bps == pytest.approx(1000.0 / 60.0, rel=1e-3)

    def test_favorable_move_yes_side(self) -> None:
        """YES bet: favorable = price rises above entry."""
        bq = BetQuality(
            contract_id="c1",
            entry_price=60,
            min_price_after=50,
            max_price_after=65,
            current_price=55,
            n_updates=5,
            side="yes",
        )
        # (65 - 60) / 60 * 100 = 8.33 bps
        assert bq.favorable_move_bps == pytest.approx(500.0 / 60.0, rel=1e-3)

    def test_adverse_move_no_side(self) -> None:
        """NO bet: adverse = price rises (NO value drops)."""
        bq = BetQuality(
            contract_id="c2",
            entry_price=30,
            min_price_after=25,
            max_price_after=40,
            current_price=35,
            n_updates=3,
            side="no",
        )
        # adverse for NO: (max - entry) / (100 - entry) * 100 = (40-30)/(70)*100
        assert bq.adverse_move_bps == pytest.approx(1000.0 / 70.0, rel=1e-3)

    def test_favorable_move_no_side(self) -> None:
        """NO bet: favorable = price drops (NO value rises)."""
        bq = BetQuality(
            contract_id="c2",
            entry_price=30,
            min_price_after=25,
            max_price_after=40,
            current_price=35,
            n_updates=3,
            side="no",
        )
        # favorable for NO: (entry - min) / (100 - entry) * 100 = (30-25)/(70)*100
        assert bq.favorable_move_bps == pytest.approx(500.0 / 70.0, rel=1e-3)

    def test_no_movement_zero_bps(self) -> None:
        """No price change → 0 BPS both directions."""
        bq = BetQuality(
            contract_id="c3",
            entry_price=50,
            min_price_after=50,
            max_price_after=50,
            current_price=50,
            n_updates=0,
            side="yes",
        )
        assert bq.adverse_move_bps == 0.0
        assert bq.favorable_move_bps == 0.0

    def test_only_adverse_no_favorable(self) -> None:
        """Price only dropped — favorable should be 0."""
        bq = BetQuality(
            contract_id="c4",
            entry_price=50,
            min_price_after=40,
            max_price_after=50,
            current_price=42,
            n_updates=3,
            side="yes",
        )
        assert bq.adverse_move_bps > 0.0
        assert bq.favorable_move_bps == 0.0


# ---------------------------------------------------------------------------
# LiveLineTracker
# ---------------------------------------------------------------------------


class TestLiveLineTracker:
    def test_register_and_get(self) -> None:
        tracker = LiveLineTracker()
        tracker.register_bet("c1", entry_price=55, side="yes")
        bq = tracker.get_quality("c1")
        assert bq is not None
        assert bq.entry_price == 55
        assert bq.side == "yes"
        assert bq.n_updates == 0

    def test_update_price_tracks_min_max(self) -> None:
        tracker = LiveLineTracker()
        tracker.register_bet("c1", entry_price=50, side="yes")
        tracker.update_price("c1", 45)
        tracker.update_price("c1", 60)
        tracker.update_price("c1", 52)

        bq = tracker.get_quality("c1")
        assert bq is not None
        assert bq.min_price_after == 45
        assert bq.max_price_after == 60
        assert bq.current_price == 52
        assert bq.n_updates == 3

    def test_update_untracked_ignored(self) -> None:
        """Updating an untracked contract should be a no-op."""
        tracker = LiveLineTracker()
        tracker.update_price("nonexistent", 50)  # no error

    def test_get_untracked_returns_none(self) -> None:
        tracker = LiveLineTracker()
        assert tracker.get_quality("nonexistent") is None

    def test_invalid_side_raises(self) -> None:
        tracker = LiveLineTracker()
        with pytest.raises(ValueError, match="side must be"):
            tracker.register_bet("c1", entry_price=50, side="buy")

    def test_max_tracked_eviction(self) -> None:
        """When max_tracked is exceeded, oldest bet is evicted (LRU)."""
        tracker = LiveLineTracker(max_tracked=3)
        tracker.register_bet("c1", entry_price=50, side="yes")
        tracker.register_bet("c2", entry_price=55, side="no")
        tracker.register_bet("c3", entry_price=60, side="yes")
        # c1 should still be present
        assert tracker.get_quality("c1") is not None

        # Adding a 4th should evict c1
        tracker.register_bet("c4", entry_price=65, side="no")
        assert tracker.get_quality("c1") is None
        assert tracker.get_quality("c4") is not None

    def test_summary_empty(self) -> None:
        tracker = LiveLineTracker()
        s = tracker.summary()
        assert s["mean_adverse_bps"] == 0.0
        assert s["mean_favorable_bps"] == 0.0
        assert s["count"] == 0

    def test_summary_aggregation(self) -> None:
        tracker = LiveLineTracker()
        tracker.register_bet("c1", entry_price=50, side="yes")
        tracker.update_price("c1", 40)  # adverse 10/50*100 = 20bps
        tracker.update_price("c1", 55)  # favorable 5/50*100 = 10bps

        tracker.register_bet("c2", entry_price=50, side="yes")
        tracker.update_price("c2", 45)  # adverse 5/50*100 = 10bps
        tracker.update_price("c2", 60)  # favorable 10/50*100 = 20bps

        s = tracker.summary()
        assert s["count"] == 2
        # Mean adverse: (20 + 10) / 2 = 15
        assert s["mean_adverse_bps"] == pytest.approx(15.0, rel=1e-3)
        # Mean favorable: (10 + 20) / 2 = 15
        assert s["mean_favorable_bps"] == pytest.approx(15.0, rel=1e-3)

    def test_re_register_overwrites(self) -> None:
        """Re-registering the same contract should reset tracking."""
        tracker = LiveLineTracker()
        tracker.register_bet("c1", entry_price=50, side="yes")
        tracker.update_price("c1", 40)  # adverse

        tracker.register_bet("c1", entry_price=60, side="no")
        bq = tracker.get_quality("c1")
        assert bq is not None
        assert bq.entry_price == 60
        assert bq.side == "no"
        assert bq.n_updates == 0
