"""Greeks-aware stress for the options/hedger book (Phase 4 prerequisite)."""

from __future__ import annotations

from datetime import date

import pytest

from sibyl.ipc.book_state import BookPosition, LegGreeks
from sibyl.risk.greeks_stress import (
    CANONICAL_VOL_SHOCKS,
    GreeksStressEvaluator,
    VolShock,
    taylor_revalue,
)


def _opt(
    instrument_id: str = "option:SPY-P",
    *,
    option_type: str = "put",
    underlying: str = "SPY",
    group: str = "g1",
    expiry: str = "",
) -> BookPosition:
    return BookPosition(
        instrument_id=instrument_id,
        quantity=1,
        avg_price_cents=800,
        kind="option",
        leg_group_id=group,
        underlying=underlying,
        option_type=option_type,
        expiry=expiry,
    )


def _pricer(table: dict[str, LegGreeks]):
    return lambda pos, spot: table.get(pos.instrument_id, LegGreeks())


_SPOT = {"SPY": 45_000}


class TestScenarios:
    def test_four_named_shocks(self) -> None:
        names = {s.name for s in CANONICAL_VOL_SHOCKS}
        assert names == {
            "iv_spike",
            "vol_smile_rotation",
            "term_structure_shift",
            "corr_break_gap",
        }


class TestTaylorRevalue:
    def test_iv_spike_hits_vega(self) -> None:
        # vega 1000¢ per +1.00 IV; iv_shock +0.10 → +100¢ (a long-vega book gains
        # on an IV spike).
        pos = [_opt()]
        pnl = taylor_revalue(
            [pos[0]],
            VolShock("iv", iv_shock=0.10),
            pricer=_pricer({"option:SPY-P": LegGreeks(vega=1000)}),
            spot_by_underlying=_SPOT,
        )
        assert pnl == 100

    def test_delta_and_gamma_under_spot_move(self) -> None:
        # delta 2¢/¢, gamma 0 ; spot −10% of 45000 = −4500¢ → 2·(−4500) = −9000¢
        pnl = taylor_revalue(
            [_opt()],
            VolShock("gap", spot_shock_frac=-0.10),
            pricer=_pricer({"option:SPY-P": LegGreeks(delta=2.0)}),
            spot_by_underlying=_SPOT,
        )
        assert pnl == -9000

    def test_adverse_flips_spot_into_loss_direction(self) -> None:
        # A long call (positive delta) under an adverse 10% shock must LOSE:
        # spot move flips to −, so delta·dS < 0.
        pnl = taylor_revalue(
            [_opt(option_type="call")],
            VolShock("corr", spot_shock_frac=0.10, adverse=True),
            pricer=_pricer({"option:SPY-P": LegGreeks(delta=3.0)}),
            spot_by_underlying=_SPOT,
        )
        assert pnl < 0

    def test_smile_rotation_raises_put_iv_lowers_call_iv(self) -> None:
        shock = VolShock("smile", put_skew=0.05)
        pricer = _pricer({"option:SPY-P": LegGreeks(vega=1000)})
        put_pnl = taylor_revalue(
            [_opt(option_type="put")], shock, pricer=pricer, spot_by_underlying=_SPOT
        )
        call_pnl = taylor_revalue(
            [_opt(option_type="call")], shock, pricer=pricer, spot_by_underlying=_SPOT
        )
        assert put_pnl == 50  # +0.05 IV × 1000 vega
        assert call_pnl == -50  # −0.05 IV × 1000 vega

    def test_term_structure_shocks_short_dated_more(self) -> None:
        as_of = date(2026, 6, 5)
        shock = VolShock("term", term_slope=0.04, front_tenor_days=45)
        pricer = _pricer({"option:SPY-P": LegGreeks(vega=1000)})
        short = _opt(expiry="2026-06-20")  # ~15d < 45 → +term
        long = _opt(expiry="2026-12-20")  # ~198d > 45 → −term
        assert (
            taylor_revalue([short], shock, pricer=pricer, spot_by_underlying=_SPOT, as_of=as_of)
            == 40
        )
        assert (
            taylor_revalue([long], shock, pricer=pricer, spot_by_underlying=_SPOT, as_of=as_of)
            == -40
        )


class TestEvaluatorAndGate:
    def _evaluator(self, table: dict[str, LegGreeks]) -> GreeksStressEvaluator:
        return GreeksStressEvaluator(pricer=_pricer(table), spot_by_underlying=_SPOT)

    def test_evaluate_runs_all_shocks(self) -> None:
        ev = self._evaluator({"option:SPY-P": LegGreeks(delta=1.0, vega=100)})
        results = ev.evaluate([_opt()])
        assert {r.shock for r in results} == {s.name for s in CANONICAL_VOL_SHOCKS}

    def test_gate_passes_within_tolerance(self) -> None:
        ev = self._evaluator({"option:SPY-P": LegGreeks(vega=100)})  # tiny exposure
        res = ev.passes_stress_gate([_opt()], max_loss_cents=10_000)
        assert res.passed and res.worst_loss_cents >= -10_000

    def test_gate_fails_and_names_binding_shock(self) -> None:
        # Huge negative delta → corr_break_gap (adverse spot) is the worst loss.
        ev = self._evaluator({"option:SPY-P": LegGreeks(delta=10.0)})
        res = ev.passes_stress_gate([_opt(option_type="call")], max_loss_cents=1_000)
        assert not res.passed
        assert res.binding_shock == "corr_break_gap"
        assert "exceeds tolerance" in res.reason

    def test_negative_tolerance_rejected(self) -> None:
        ev = self._evaluator({"option:SPY-P": LegGreeks()})
        with pytest.raises(ValueError, match="max_loss_cents"):
            ev.passes_stress_gate([_opt()], max_loss_cents=-1)

    def test_evaluator_requires_pricer_or_revalue(self) -> None:
        with pytest.raises(ValueError, match="pricer or a revalue"):
            GreeksStressEvaluator()

    def test_injected_revalue_used(self) -> None:
        ev = GreeksStressEvaluator(revalue=lambda pos, shock: -777)
        assert ev.worst_loss_cents([_opt()]).pnl_cents == -777


class TestHedgingEfficiency:
    def test_hedge_neutralizes_high_efficiency(self) -> None:
        # Naked long call loses badly under adverse spot; add a short-underlying
        # hedge (opposite delta) → the hedged book's worst loss is far smaller.
        naked = [_opt(option_type="call")]
        hedge = BookPosition(
            "equity:SPY", -1, 45_000, kind="equity", underlying="SPY", leg_group_id="g1"
        )
        hedged = [naked[0], hedge]
        table = {
            "option:SPY-P": LegGreeks(delta=10.0),  # the call
            "equity:SPY": LegGreeks(delta=-9.5),  # the hedge offsets most of it
        }
        ev = GreeksStressEvaluator(pricer=_pricer(table), spot_by_underlying=_SPOT)
        eff = ev.hedging_efficiency(hedged, naked)
        assert eff > 0.9

    def test_no_hedge_zero_efficiency(self) -> None:
        naked = [_opt(option_type="call")]
        ev = GreeksStressEvaluator(
            pricer=_pricer({"option:SPY-P": LegGreeks(delta=10.0)}), spot_by_underlying=_SPOT
        )
        assert ev.hedging_efficiency(naked, naked) == 0.0  # identical → no help

    def test_no_naked_loss_full_efficiency(self) -> None:
        flat = [_opt()]
        ev = GreeksStressEvaluator(
            pricer=_pricer({"option:SPY-P": LegGreeks()}), spot_by_underlying=_SPOT
        )
        assert ev.hedging_efficiency(flat, flat) == 1.0  # nothing to hedge
