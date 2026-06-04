"""CVaRGate live-equity tracking (AD-16, #577).

Focused coverage for :meth:`CVaRGate.update_equity` under *repeated* calls:
the cents-denominated CVaR thresholds must keep tracking the live bankroll
across a sequence of updates (rescale up, down, round-trip), and any
non-positive equity must be rejected (value left unchanged). Complements the
single-update D8 tests in ``test_tail_risk.py``.
"""

from __future__ import annotations

import logging

import numpy as np

from sibyl.markets.base import Side
from sibyl.risk.tail_risk import CVaRGate, TailRiskConfig
from sibyl.trading.signal import Signal


def _signal() -> Signal:
    return Signal(
        contract_id="TEST-01",
        side=Side.YES,
        quantity=10,
        price_cents=50,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.8,
        strategy="test",
    )


def _extreme_loss_returns(n: int = 200, seed: int = 42) -> list[float]:
    """Negative-biased returns with injected drawdowns so the GPD fits a
    non-trivial (positive) CVaR fraction."""
    rng = np.random.default_rng(seed)
    returns = rng.normal(loc=-0.02, scale=0.04, size=n)
    for i in range(0, n, n // 10):
        returns[i] = -0.15
    return returns.tolist()


def _fitted_gate() -> CVaRGate:
    """A gate with a fitted estimator and both thresholds parked far away so
    check() reports the raw cvar_cents without scaling/blocking."""
    config = TailRiskConfig(
        elevated_cvar_cents=999_999_998,
        extreme_cvar_cents=999_999_999,
        equity_cents=100_000,
    )
    gate = CVaRGate(config=config)
    gate.update(_extreme_loss_returns())
    assert gate.estimator.fitted
    return gate


# ============================================================
# Repeated update_equity rescaling
# ============================================================


class TestRepeatedUpdateEquityRescales:
    """Each update_equity() call re-pegs cvar_cents to the new bankroll."""

    def test_repeated_updates_track_latest_equity(self):
        """A sequence of updates leaves _equity_cents at the final value and
        cvar_cents proportional to it, not to any earlier value."""
        gate = _fitted_gate()
        base = gate.check(_signal()).cvar_cents
        assert base is not None and base > 0

        prev_cents = base
        prev_equity = 100_000
        for equity in (200_000, 1_000_000, 350_000, 5_000_000):
            gate.update_equity(equity)
            assert gate._equity_cents == equity
            cents = gate.check(_signal()).cvar_cents
            assert cents is not None and cents > 0
            # cvar_cents = round(fraction * equity); the fitted fraction is
            # unchanged between calls, so cents tracks equity monotonically.
            if equity > prev_equity:
                assert cents > prev_cents
            else:
                assert cents < prev_cents
            prev_cents = cents
            prev_equity = equity

    def test_rescale_is_proportional(self):
        """Doubling the live equity (relative to the prior update) ~doubles the
        reported cvar_cents across repeated updates — the fraction is fixed."""
        gate = _fitted_gate()
        gate.update_equity(100_000)
        small = gate.check(_signal()).cvar_cents
        gate.update_equity(200_000)
        doubled = gate.check(_signal()).cvar_cents
        assert small is not None and doubled is not None
        # Allow rounding slack but require it to clearly scale with equity.
        assert abs(doubled - 2 * small) <= 2

    def test_round_trip_restores_cents(self):
        """Updating away and back to the original equity restores cvar_cents —
        update_equity is stateless w.r.t. the prior bankroll."""
        gate = _fitted_gate()
        gate.update_equity(100_000)
        original = gate.check(_signal()).cvar_cents
        gate.update_equity(9_000_000)  # rescale up
        assert gate.check(_signal()).cvar_cents != original
        gate.update_equity(100_000)  # back to start
        assert gate.check(_signal()).cvar_cents == original

    def test_repeated_growth_eventually_crosses_extreme(self):
        """Repeatedly growing the bankroll pushes the (fixed-fraction) cvar_cents
        across extreme_cvar_cents and flips the gate from approved to blocked."""
        config = TailRiskConfig(
            elevated_cvar_cents=9_999_999,
            extreme_cvar_cents=10_000_000,
            equity_cents=100_000,
        )
        gate = CVaRGate(config=config)
        gate.update(_extreme_loss_returns())

        assert gate.check(_signal()).approved is True  # small bankroll
        blocked = False
        for equity in (1_000_000, 10_000_000, 100_000_000, 1_000_000_000):
            gate.update_equity(equity)
            result = gate.check(_signal())
            if not result.approved:
                assert result.is_extreme is True
                blocked = True
                break
        assert blocked, "growing equity should eventually trip extreme_cvar_cents"


# ============================================================
# Rejection of non-positive equity
# ============================================================


class TestUpdateEquityRejectsNonPositive:
    """update_equity ignores values <= 0 and leaves the prior equity in place."""

    def test_rejects_zero_leaves_value_unchanged(self, caplog):
        gate = CVaRGate(TailRiskConfig(equity_cents=420_000))
        with caplog.at_level(logging.WARNING, logger="sibyl.risk.tail_risk"):
            gate.update_equity(0)
        assert gate._equity_cents == 420_000
        assert any("non-positive" in r.message for r in caplog.records)

    def test_rejects_negative_leaves_value_unchanged(self):
        gate = CVaRGate(TailRiskConfig(equity_cents=420_000))
        gate.update_equity(-1)
        gate.update_equity(-1_000_000)
        assert gate._equity_cents == 420_000

    def test_rejection_preserves_last_valid_equity(self):
        """A valid update followed by rejected ones keeps the last valid value."""
        gate = CVaRGate(TailRiskConfig(equity_cents=100_000))
        gate.update_equity(750_000)  # valid
        gate.update_equity(0)  # rejected
        gate.update_equity(-5)  # rejected
        assert gate._equity_cents == 750_000

    def test_rejection_does_not_disturb_cvar_cents(self):
        """A rejected update must not perturb the cents thresholds at check()."""
        gate = _fitted_gate()
        gate.update_equity(1_000_000)
        before = gate.check(_signal()).cvar_cents
        gate.update_equity(0)
        gate.update_equity(-42)
        after = gate.check(_signal()).cvar_cents
        assert before == after
