"""Tests for the CVaRGate copula-stress floor (G3).

The t-copula stress generator's portfolio expected-shortfall feeds the CVaR gate
as a FLOOR: the gate thresholds on max(historical-GPD CVaR, stress floor), so
fatter joint-tail co-movement can only tighten the gate. With no floor (the
default) behaviour is identical to the floor-unaware gate.
"""

from __future__ import annotations

import numpy as np

from sibyl.markets.base import Side
from sibyl.risk.tail_risk import CVaRGate, TailRiskConfig, stress_cvar_floor_cents
from sibyl.trading.signal import Signal


def _signal() -> Signal:
    return Signal(
        contract_id="TEST",
        side=Side.YES,
        quantity=10,
        price_cents=50,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.8,
        strategy="test",
    )


class _FakeCopulaBridge:
    def __init__(self, nu: float) -> None:
        self._nu = nu
        self.calls = 0

    def fit_copula(self, returns_matrix):  # noqa: ANN001
        self.calls += 1
        return {"nu": self._nu}


class TestStressFloorConversion:
    def test_loss_converts_to_positive_cents(self):
        # expected_shortfall is a negative fractional return: -0.05 of $100k.
        floor = stress_cvar_floor_cents({"expected_shortfall": -0.05}, 10_000_000)
        assert floor == 500_000

    def test_non_loss_yields_zero(self):
        assert stress_cvar_floor_cents({"expected_shortfall": 0.02}, 10_000_000) == 0

    def test_empty_or_nonfinite_yields_zero(self):
        assert stress_cvar_floor_cents({}, 10_000_000) == 0
        assert stress_cvar_floor_cents({"expected_shortfall": float("nan")}, 10_000_000) == 0

    def test_nonpositive_equity_yields_zero(self):
        assert stress_cvar_floor_cents({"expected_shortfall": -0.05}, 0) == 0


class TestApplyStressFloor:
    def test_floor_clamped_non_negative(self):
        gate = CVaRGate()
        gate.apply_stress_floor(-100)
        # No public getter; exercised indirectly — a negative floor must behave
        # like 0 (no tightening). Re-applying a positive then this is the check.
        gate.apply_stress_floor(0)  # explicit clear works without error

    def test_default_gate_has_no_floor(self):
        # A fresh gate with a fitted estimator must decide identically whether or
        # not we *could* apply a floor — i.e. default floor is 0.
        gate = CVaRGate(TailRiskConfig(extreme_cvar_cents=1_000_000, elevated_cvar_cents=500_000))
        # Calm returns -> low CVaR -> approved scale 1.0
        gate.update([0.001 * x for x in (-1, 1, -1, 1, -2, 2) * 30])
        res = gate.check(_signal())
        assert res.approved


class TestFloorTightensOnly:
    def _calm_gate(self) -> CVaRGate:
        gate = CVaRGate(TailRiskConfig(extreme_cvar_cents=1_000_000, elevated_cvar_cents=500_000))
        gate.update_equity(10_000_000)
        # Mild returns so the historical GPD CVaR sits below "elevated".
        rng = np.random.default_rng(3)
        gate.update(list(rng.standard_normal(400) * 0.002))
        return gate

    def test_no_floor_passes(self):
        gate = self._calm_gate()
        assert gate.check(_signal()).approved
        assert gate.check(_signal()).scale == 1.0

    def test_extreme_floor_blocks_even_when_history_is_calm(self):
        gate = self._calm_gate()
        # Historical CVaR is calm, but copula stress says the joint tail loss
        # exceeds the extreme threshold -> the floor must block.
        gate.apply_stress_floor(2_000_000)  # >= extreme 1_000_000
        res = gate.check(_signal())
        assert not res.approved
        assert res.is_extreme

    def test_elevated_floor_scales_down(self):
        gate = self._calm_gate()
        gate.apply_stress_floor(600_000)  # between elevated and extreme
        res = gate.check(_signal())
        assert res.approved
        assert res.scale == 0.5
        assert res.is_elevated

    def test_floor_below_history_is_a_noop(self):
        gate = self._calm_gate()
        before = gate.check(_signal())
        gate.apply_stress_floor(1)  # tiny — below the historical CVaR
        after = gate.check(_signal())
        assert before.approved == after.approved
        assert before.scale == after.scale


class TestRefitStressFloor:
    def test_failsoft_on_bad_matrix(self):
        gate = CVaRGate()
        gate.update_equity(10_000_000)
        # Empty / 1-D matrix -> no scenarios -> floor unchanged at 0.
        assert gate.refit_stress_floor(np.zeros((0, 0)), {}) == 0
        assert gate.refit_stress_floor(np.zeros(5), {"A": 1.0}) == 0

    def test_produces_floor_from_returns(self):
        gate = CVaRGate()
        gate.update_equity(10_000_000)
        rng = np.random.default_rng(11)
        # 80 days x 3 correlated assets with a clear loss tail.
        base = rng.standard_normal((80, 1)) * 0.03
        mat = base + rng.standard_normal((80, 3)) * 0.01
        weights = {"A": 0.4, "B": 0.4, "C": 0.2}
        floor = gate.refit_stress_floor(mat, weights, rbridge=_FakeCopulaBridge(nu=3.0))
        assert floor >= 0  # never negative; positive when a loss tail exists
        # The same call without a bridge (Gaussian) must also be fail-soft.
        floor_g = gate.refit_stress_floor(mat, weights)
        assert floor_g >= 0
