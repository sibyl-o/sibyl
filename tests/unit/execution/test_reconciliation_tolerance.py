"""Unit tests for ``Reconciler._effective_balance_tolerance`` (AD-9, #584).

The effective balance tolerance is the larger of an absolute floor (default
100¢ = $1) and a portfolio-relative leg (``rel_pct * |balance|``). These tests
pin the three load-bearing properties directly, without exercising the full
async ``run()`` path:

    1. 100¢ floor dominates for small books.
    2. The relative leg scales linearly with ``|balance|`` for large books.
    3. Zero / negative equity is handled without crashing (abs guard).
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from sibyl.execution.reconciliation import Reconciler
from sibyl.markets.base import MarketClient


def _reconciler(
    *,
    balance_tolerance_cents: int = 100,
    balance_tolerance_rel_pct: float = 0.0001,
) -> Reconciler:
    """A Reconciler with a stub client — only the tolerance knobs matter here."""
    client = AsyncMock(spec=MarketClient)
    return Reconciler(
        client,
        local_positions=[],
        balance_tolerance_cents=balance_tolerance_cents,
        balance_tolerance_rel_pct=balance_tolerance_rel_pct,
    )


class TestAbsoluteFloor:
    """The 100¢ floor dominates until the relative leg overtakes it."""

    @pytest.mark.parametrize("balance_cents", [0, 1, 1_000, 500_000, 999_999])
    def test_floor_holds_below_crossover(self, balance_cents: int):
        # With defaults the crossover is at 0.0001 * X == 100 -> X == 1,000,000¢.
        recon = _reconciler()
        assert recon._effective_balance_tolerance(balance_cents) == 100

    def test_floor_exactly_at_crossover(self):
        # 0.0001 * 1,000,000 == 100, equal to the floor -> still 100.
        recon = _reconciler()
        assert recon._effective_balance_tolerance(1_000_000) == 100

    def test_custom_floor_is_respected(self):
        recon = _reconciler(balance_tolerance_cents=250)
        assert recon._effective_balance_tolerance(0) == 250
        assert recon._effective_balance_tolerance(1_000_000) == 250


class TestRelativeLeg:
    """Above the crossover the relative leg scales with ``|balance|``."""

    def test_relative_leg_dominates_for_large_book(self):
        # 0.0001 * 10,000,000 == 1000 > 100 floor.
        recon = _reconciler()
        assert recon._effective_balance_tolerance(10_000_000) == 1_000

    def test_relative_leg_scales_linearly(self):
        recon = _reconciler()
        t1 = recon._effective_balance_tolerance(10_000_000)
        t2 = recon._effective_balance_tolerance(20_000_000)
        assert t2 == 2 * t1

    def test_relative_leg_rounds(self):
        # 0.0001 * 1,234,567 == 123.4567 -> round() -> 123.
        recon = _reconciler()
        assert recon._effective_balance_tolerance(1_234_567) == 123

    def test_wider_rel_pct_widens_tolerance(self):
        # 1% of 50,000¢ == 500 > 100 floor.
        recon = _reconciler(balance_tolerance_rel_pct=0.01)
        assert recon._effective_balance_tolerance(50_000) == 500


class TestEdgeCases:
    """Zero-equity guard and negative balances (abs)."""

    def test_zero_equity_returns_floor(self):
        recon = _reconciler()
        assert recon._effective_balance_tolerance(0) == 100

    def test_negative_balance_uses_absolute_value(self):
        # A negative (debit) balance must not flip the sign of the rel leg.
        recon = _reconciler()
        assert recon._effective_balance_tolerance(-10_000_000) == 1_000

    def test_negative_and_positive_balance_match(self):
        recon = _reconciler()
        assert recon._effective_balance_tolerance(-7_500_000) == recon._effective_balance_tolerance(
            7_500_000
        )

    def test_zero_rel_pct_pins_to_floor(self):
        recon = _reconciler(balance_tolerance_rel_pct=0.0)
        assert recon._effective_balance_tolerance(999_999_999) == 100

    def test_return_type_is_int(self):
        recon = _reconciler()
        assert isinstance(recon._effective_balance_tolerance(10_000_000), int)
