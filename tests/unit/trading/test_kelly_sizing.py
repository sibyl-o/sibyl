"""Tests for Category 4 Kelly sizing enhancements.

Task 4.1: Kelly subaccount method (DrawdownMonitor.subaccount_fraction)
Task 4.2: Prospect-theory / fat-tail Kelly (VolatilityTracker.tail_index, prospect_kelly_scale)
Task 4.4: Log-returns bounded Kelly audit (DirectionalStrategy._bounded_kelly)
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from datetime import UTC, datetime, timedelta

from sibyl.risk.drawdown_monitor import DrawdownMonitor
from sibyl.trading.directional import DirectionalStrategy
from sibyl.trading.volatility_tracker import VolatilityTracker


# ============================================================
# 4.1 — Kelly Subaccount Method
# ============================================================


class TestKellySubaccount:
    """DrawdownMonitor.subaccount_fraction tests."""

    def test_at_equity_high(self) -> None:
        """At peak equity, subaccount fraction equals full budget."""
        mon = DrawdownMonitor(initial_equity_cents=100_000)
        assert mon.subaccount_fraction() == pytest.approx(0.15)

    def test_in_drawdown(self) -> None:
        """20% drawdown -> 0.80 * 0.15 = 0.12."""
        mon = DrawdownMonitor(initial_equity_cents=100_000)
        mon.record_equity(80_000)
        assert mon.subaccount_fraction() == pytest.approx(0.80 * 0.15)

    def test_new_equity_high_resets(self) -> None:
        """Recovery to a new peak restores the full budget."""
        mon = DrawdownMonitor(initial_equity_cents=100_000)
        mon.record_equity(80_000)
        assert mon.subaccount_fraction() < 0.15
        mon.record_equity(110_000)
        assert mon.subaccount_fraction() == pytest.approx(0.15)

    def test_zero_equity(self) -> None:
        """Zero equity -> zero fraction (ratio = 0/peak)."""
        mon = DrawdownMonitor(initial_equity_cents=100_000)
        mon.record_equity(0)
        assert mon.subaccount_fraction() == pytest.approx(0.0)

    def test_default_budget(self) -> None:
        """Default max_dd_budget is 0.15."""
        mon = DrawdownMonitor(initial_equity_cents=100_000)
        # Explicitly passing default should match no-arg call
        assert mon.subaccount_fraction(0.15) == mon.subaccount_fraction()
        # Custom budget works
        assert mon.subaccount_fraction(0.10) == pytest.approx(0.10)


# ============================================================
# 4.2 — Prospect-Theory / Fat-Tail Kelly
# ============================================================


class TestProspectKelly:
    """VolatilityTracker.prospect_kelly_scale and tail_index tests."""

    def test_thin_tails_no_adjustment(self) -> None:
        """Gaussian returns have near-zero excess kurtosis -> scale ~1.0."""
        tracker = VolatilityTracker()
        rng = np.random.default_rng(42)
        for r in rng.normal(0, 0.01, 200):
            tracker.update_returns(float(r))
        scale = tracker.prospect_kelly_scale()
        # Gaussian kurtosis ~0, so tail_index returns None or very high nu
        assert scale >= 0.9

    def test_fat_tails_reduce_kelly(self) -> None:
        """Student-t(3) returns have heavy tails -> scale < 0.7."""
        tracker = VolatilityTracker()
        rng = np.random.default_rng(123)
        for r in rng.standard_t(df=3, size=500):
            tracker.update_returns(float(r))
        scale = tracker.prospect_kelly_scale()
        assert scale < 0.7

    def test_insufficient_data(self) -> None:
        """Fewer than 30 returns -> scale = 1.0 (no adjustment)."""
        tracker = VolatilityTracker()
        for i in range(20):
            tracker.update_returns(float(i) * 0.001)
        assert tracker.prospect_kelly_scale() == 1.0

    def test_tail_index_range(self) -> None:
        """Computed tail index is always > 2.0."""
        tracker = VolatilityTracker()
        rng = np.random.default_rng(77)
        for r in rng.standard_t(df=4, size=300):
            tracker.update_returns(float(r))
        nu = tracker.tail_index()
        assert nu is not None
        assert nu > 2.0


# ============================================================
# 4.4 — Log-Returns Bounded Kelly Audit
# ============================================================


class TestLogReturnsKelly:
    """DirectionalStrategy._bounded_kelly KL-divergence formula tests."""

    def test_bounded_kelly_is_kl_divergence(self) -> None:
        """Verify f* = D_KL(p||c) / -log(c) for known values."""
        p, c = 0.60, 0.50
        kl = p * math.log(p / c) + (1 - p) * math.log((1 - p) / (1 - c))
        normalizer = -math.log(c)
        expected = kl / normalizer
        actual = DirectionalStrategy._bounded_kelly(p, c)
        assert actual == pytest.approx(expected, rel=1e-6)

    def test_no_edge_returns_zero(self) -> None:
        """When p <= c, Kelly fraction is 0."""
        assert DirectionalStrategy._bounded_kelly(0.40, 0.50) == 0.0
        assert DirectionalStrategy._bounded_kelly(0.50, 0.50) == 0.0

    def test_kelly_bounded_by_one(self) -> None:
        """Even with extreme edge, f* <= 1.0."""
        f = DirectionalStrategy._bounded_kelly(0.99, 0.01)
        assert f <= 1.0

    def test_kelly_monotone_in_edge(self) -> None:
        """Higher p with same c -> higher Kelly fraction."""
        f1 = DirectionalStrategy._bounded_kelly(0.55, 0.50)
        f2 = DirectionalStrategy._bounded_kelly(0.65, 0.50)
        f3 = DirectionalStrategy._bounded_kelly(0.75, 0.50)
        assert f1 < f2 < f3
