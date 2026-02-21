"""Tests for Stoikov volume-weighted microprice estimator."""

from __future__ import annotations

from sibyl.execution.microprice import compute_microprice


class TestMicroprice:
    """Microprice calculation from top-of-book data."""

    def test_balanced_book_equals_mid(self):
        """Equal bid/ask sizes → microprice == midpoint."""
        result = compute_microprice(bid_cents=45, ask_cents=55, bid_size=100, ask_size=100)
        assert result == 50.0

    def test_bid_heavy_shifts_up(self):
        """More bid size → microprice above midpoint (buy pressure)."""
        result = compute_microprice(bid_cents=45, ask_cents=55, bid_size=300, ask_size=100)
        mid = 50.0
        assert result > mid

    def test_ask_heavy_shifts_down(self):
        """More ask size → microprice below midpoint (sell pressure)."""
        result = compute_microprice(bid_cents=45, ask_cents=55, bid_size=100, ask_size=300)
        mid = 50.0
        assert result < mid

    def test_zero_sizes_returns_mid(self):
        """Zero sizes on both sides → fallback to midpoint."""
        result = compute_microprice(bid_cents=40, ask_cents=60, bid_size=0, ask_size=0)
        assert result == 50.0

    def test_tight_spread_minimal_impact(self):
        """1-cent spread → imbalance shifts by < 1 cent."""
        result = compute_microprice(bid_cents=50, ask_cents=51, bid_size=1000, ask_size=1)
        mid = 50.5
        assert mid < result < mid + 1.0

    def test_wide_spread_significant_shift(self):
        """20-cent spread with heavy imbalance → large shift."""
        result = compute_microprice(bid_cents=40, ask_cents=60, bid_size=1000, ask_size=1)
        mid = 50.0
        # With extreme imbalance (~0.5), shift ≈ half_spread * 2 * 0.5 = 10
        assert result > mid + 5
