"""tests/unit/trading/basis/test_margin.py

TDD suite for the basis_harvest margin model (Task 4).

Covers:
  - im_fraction: floor binds at low vol, scales above floor, rejects negative sigma
  - apply_vm_sweep: cash and cumulative updated; gain/loss symmetry
  - stressed_headroom_cents: negative when IM doubles thin buffer; locked_until
    in future excludes locked_cents; expired lock restores full cash
  - RHAFZ rounding: verify round-half-away-from-zero, not banker's rounding
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pytest

from sibyl.trading.basis.margin import (
    MarginState,
    apply_vm_sweep,
    im_fraction,
    stressed_headroom_cents,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_NOW = datetime(2026, 7, 3, 12, 0, 0, tzinfo=UTC)
_FUTURE = _NOW + timedelta(hours=12)  # lock not yet expired
_PAST = _NOW - timedelta(hours=1)  # lock already expired


def _state(
    cash_cents: int = 500_000,
    im_reserved_cents: int = 0,
    vm_net_cumulative_cents: int = 0,
    locked_until: datetime | None = None,
    locked_cents: int = 0,
) -> MarginState:
    return MarginState(
        cash_cents=cash_cents,
        im_reserved_cents=im_reserved_cents,
        vm_net_cumulative_cents=vm_net_cumulative_cents,
        locked_until=locked_until,
        locked_cents=locked_cents,
    )


# ---------------------------------------------------------------------------
# im_fraction
# ---------------------------------------------------------------------------


class TestImFraction:
    def test_floor_binds_at_low_vol(self) -> None:
        """σ=1% → max(0.25, 4·0.01·√5≈0.089) = 0.25 (floor binds)."""
        result = im_fraction(0.01)
        assert result == pytest.approx(0.25)

    def test_zero_vol_returns_floor(self) -> None:
        """σ=0 → max(0.25, 0) = 0.25."""
        assert im_fraction(0.0) == pytest.approx(0.25)

    def test_vol_scales_above_floor(self) -> None:
        """σ=3.5% → 4·0.035·√5 ≈ 0.3130 > 0.25 (vol drives IM)."""
        expected = 4.0 * 0.035 * math.sqrt(5)
        result = im_fraction(0.035)
        assert result == pytest.approx(expected, rel=1e-9)
        assert result > 0.25

    def test_floor_override(self) -> None:
        """Custom floor=0.30 binds when vol-driven fraction is smaller."""
        result = im_fraction(0.01, floor=0.30, k=4.0)
        assert result == pytest.approx(0.30)

    def test_k_override_raises_fraction(self) -> None:
        """Custom k=8.0 doubles the vol-driven fraction."""
        base = im_fraction(0.035, floor=0.0, k=4.0)
        doubled = im_fraction(0.035, floor=0.0, k=8.0)
        assert doubled == pytest.approx(2 * base, rel=1e-9)

    def test_negative_sigma_raises(self) -> None:
        """Negative daily volatility is nonsensical — ValueError required."""
        with pytest.raises(ValueError, match="sigma_daily"):
            im_fraction(-0.01)


# ---------------------------------------------------------------------------
# apply_vm_sweep
# ---------------------------------------------------------------------------


class TestApplyVmSweep:
    def test_adverse_move_debits_cash(self) -> None:
        """10% adverse move on $10k notional debits exactly 100_000¢ from cash."""
        notional_cents = 1_000_000  # 0.1 BTC @ $100k = $10,000
        delta = -round(0.10 * notional_cents)  # -100_000 (exact, no rounding needed)
        assert delta == -100_000

        initial = _state(cash_cents=500_000)
        swept = apply_vm_sweep(initial, futures_pnl_delta_cents=delta, now=_NOW)

        assert swept.cash_cents == 500_000 + delta  # 400_000
        assert swept.vm_net_cumulative_cents == delta  # -100_000

    def test_gain_credits_cash(self) -> None:
        """A futures gain credits cash (short basis pos gains when spot falls)."""
        initial = _state(cash_cents=500_000, vm_net_cumulative_cents=-100_000)
        swept = apply_vm_sweep(initial, futures_pnl_delta_cents=50_000, now=_NOW)

        assert swept.cash_cents == 550_000
        assert swept.vm_net_cumulative_cents == -50_000

    def test_cumulative_accumulates_across_sweeps(self) -> None:
        """Two successive sweeps accumulate in vm_net_cumulative_cents."""
        s0 = _state(cash_cents=1_000_000)
        s1 = apply_vm_sweep(s0, futures_pnl_delta_cents=-30_000, now=_NOW)
        s2 = apply_vm_sweep(s1, futures_pnl_delta_cents=-20_000, now=_NOW)

        assert s2.cash_cents == 950_000
        assert s2.vm_net_cumulative_cents == -50_000

    def test_sweep_preserves_lock_fields(self) -> None:
        """locked_until and locked_cents are not touched by VM sweep."""
        initial = _state(
            cash_cents=500_000,
            locked_until=_FUTURE,
            locked_cents=200_000,
        )
        swept = apply_vm_sweep(initial, futures_pnl_delta_cents=-10_000, now=_NOW)

        assert swept.locked_until == _FUTURE
        assert swept.locked_cents == 200_000

    def test_negative_cash_allowed(self) -> None:
        """Debit accrual happens in the ledger; negative cash is legal here."""
        initial = _state(cash_cents=5_000)
        swept = apply_vm_sweep(initial, futures_pnl_delta_cents=-50_000, now=_NOW)
        assert swept.cash_cents == -45_000

    def test_frozen_original_unchanged(self) -> None:
        """MarginState is frozen — apply_vm_sweep returns a new object."""
        initial = _state(cash_cents=500_000)
        swept = apply_vm_sweep(initial, futures_pnl_delta_cents=-10_000, now=_NOW)
        assert initial.cash_cents == 500_000
        assert swept is not initial


# ---------------------------------------------------------------------------
# stressed_headroom_cents
# ---------------------------------------------------------------------------


class TestStressedHeadroom:
    def test_headroom_negative_when_im_doubles_thin_buffer(self) -> None:
        """IM × 2 > cash ⇒ negative headroom → planner must partial-unwind."""
        # cash=1_000, stressed_im=600*2=1_200 → headroom=-200
        state = _state(cash_cents=1_000)
        h = stressed_headroom_cents(state, im_now_cents=600, stress_multiplier=2.0, now=_NOW)
        assert h == -200

    def test_headroom_positive_when_buffer_sufficient(self) -> None:
        """Ample cash covers stressed IM comfortably."""
        state = _state(cash_cents=10_000)
        h = stressed_headroom_cents(state, im_now_cents=600, stress_multiplier=2.0, now=_NOW)
        assert h == 10_000 - 1_200  # 8_800

    def test_locked_until_future_excludes_locked_cents(self) -> None:
        """Transfer-lag lock still active: locked_cents excluded from usable cash."""
        state = _state(
            cash_cents=1_000,
            locked_until=_FUTURE,  # lock not yet expired
            locked_cents=500,
        )
        # usable = 1_000 − 500 = 500; stressed_im = 200*2 = 400; headroom = 100
        h = stressed_headroom_cents(state, im_now_cents=200, stress_multiplier=2.0, now=_NOW)
        assert h == 100

    def test_locked_until_past_includes_full_cash(self) -> None:
        """Expired lock: locked_cents no longer excluded — full cash is usable."""
        state = _state(
            cash_cents=1_000,
            locked_until=_PAST,  # already expired at _NOW
            locked_cents=500,
        )
        # lock expired → usable = 1_000; stressed_im = 200*2 = 400; headroom = 600
        h = stressed_headroom_cents(state, im_now_cents=200, stress_multiplier=2.0, now=_NOW)
        assert h == 600

    def test_locked_until_exactly_now_is_expired(self) -> None:
        """Boundary: lock expires at equality (not >); full cash usable."""
        state = _state(
            cash_cents=1_000,
            locked_until=_NOW,  # lock expires exactly at _NOW
            locked_cents=500,
        )
        # lock_active condition is (locked_until > now); equality means NOT active
        # usable = 1_000; stressed_im = 200*2 = 400; headroom = 600
        h = stressed_headroom_cents(state, im_now_cents=200, stress_multiplier=2.0, now=_NOW)
        assert h == 600

    def test_no_lock_uses_full_cash(self) -> None:
        """No locked_until ⇒ full cash usable regardless of locked_cents value."""
        state = _state(cash_cents=1_000, locked_until=None, locked_cents=0)
        h = stressed_headroom_cents(state, im_now_cents=200, stress_multiplier=2.0, now=_NOW)
        assert h == 1_000 - 400  # 600

    def test_rounding_is_half_away_from_zero_not_bankers(self) -> None:
        """Verify RHAFZ: 99 * 1.5 = 148.5 → 149 (RHAFZ), not 148 (banker's even)."""
        # Python's round(148.5) = 148 (banker's, rounds to even=148).
        # Our _round_half_away(148.5) must return 149.
        state = _state(cash_cents=10_000)
        h = stressed_headroom_cents(state, im_now_cents=99, stress_multiplier=1.5, now=_NOW)
        # stressed_im = RHAFZ(148.5) = 149; headroom = 10_000 − 149 = 9_851
        assert h == 9_851  # would be 9_852 with banker's rounding

    def test_exactly_at_boundary_is_zero_headroom(self) -> None:
        """cash == stressed_im → headroom exactly 0."""
        state = _state(cash_cents=1_200)
        h = stressed_headroom_cents(state, im_now_cents=600, stress_multiplier=2.0, now=_NOW)
        assert h == 0
