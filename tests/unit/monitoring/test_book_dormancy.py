"""Tests for the generalized paper-book dormancy detector."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sibyl.monitoring.book_dormancy import (
    assess_book_health,
    book_name_from_state_path,
)

NOW = datetime(2026, 6, 19, 12, 0, tzinfo=UTC)


def _hist(equities, *, now=NOW, spacing_min=5, end_offset_min=0):
    """pnl_history points (oldest→newest), ending end_offset_min before `now`."""
    pts = []
    k = len(equities)
    for i, eq in enumerate(equities):
        ts = now - timedelta(minutes=spacing_min * (k - i) + end_offset_min)
        pts.append({"ts": ts.isoformat(), "equity_cents": eq})
    return pts


class TestAssessBookHealth:
    def test_flat_equity_is_frozen(self):
        h = assess_book_health("futures_commodity", _hist([500000] * 20), now=NOW)
        assert h.frozen is True
        assert h.distinct_equity == 1
        assert h.points_in_window == 20
        assert "FROZEN" in h.reason

    def test_moving_equity_is_healthy(self):
        h = assess_book_health("crypto", _hist([500000 + i * 10 for i in range(20)]), now=NOW)
        assert h.frozen is False
        assert h.distinct_equity == 20

    def test_two_distinct_values_is_healthy(self):
        # min_distinct default 2 → exactly 2 distinct is "moving".
        h = assess_book_health("x", _hist([100, 100, 100, 200] * 5), now=NOW)
        assert h.frozen is False

    def test_insufficient_data_not_judged(self):
        h = assess_book_health("nfl", _hist([100000] * 5), now=NOW, min_points=10)
        assert h.frozen is False
        assert "insufficient" in h.reason

    def test_old_points_excluded_from_window(self):
        # 20 flat points but all 10 days old → none in the 3-day window → not judged.
        old = [
            {"ts": (NOW - timedelta(days=10, minutes=i)).isoformat(), "equity_cents": 500000}
            for i in range(20)
        ]
        h = assess_book_health("x", old, now=NOW, window_days=3.0, min_points=10)
        assert h.points_in_window == 0
        assert h.frozen is False

    def test_malformed_points_are_skipped(self):
        hist = [
            {"ts": "not-a-date", "equity_cents": 5},
            {"equity_cents": 5},  # no ts
            {"ts": NOW.isoformat()},  # no equity
            "not-a-dict",
            {"ts": NOW.isoformat(), "equity_cents": 100},  # the one valid point
        ]
        h = assess_book_health("x", hist, now=NOW, min_points=1)
        assert h.points_in_window == 1
        assert h.last_equity_cents == 100

    def test_naive_timestamps_treated_as_utc(self):
        hist = [
            {"ts": (NOW - timedelta(minutes=i)).replace(tzinfo=None).isoformat(), "equity_cents": 7}
            for i in range(15)
        ]
        h = assess_book_health("x", hist, now=NOW, min_points=10)
        assert h.points_in_window == 15
        assert h.frozen is True


def test_book_name_from_state_path():
    assert book_name_from_state_path("paper_futures_commodity_state.json") == "futures_commodity"
    assert book_name_from_state_path("paper_crypto_state.json") == "crypto"
    assert book_name_from_state_path("paper_equities_252d_state.json") == "equities_252d"
