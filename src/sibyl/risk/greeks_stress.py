"""Greeks-aware stress for the options / hedger book (Phase 4 prerequisite, WS-D §9).

``risk/stress_scenarios.py`` stresses *returns* (price paths). An options book
also breaks in **vol space** — an IV spike, a smile rotation, a term-structure
shift, or a correlation break can blow up a position whose price-path stress
looks fine. The deep-hedger D4 gate (NN goes *active*) needs an **out-of-sample
hedging-efficiency-under-stress** check on top of the ADR-012 CVaR gate
(``hedger_gate.py``): does the hedge actually neutralize these shocks?

This module defines the four named shocks and a framework that revalues a book
under each, measures how much of the naked loss the hedge removes, and gates on a
worst-case loss tolerance. Revaluation is **pluggable**: the default is a
first-order Greeks–Taylor expansion (self-contained + testable using the
canonical book's Greeks seam, #796); a caller can inject OCaml full revaluation
for the production gate. Greeks come from one place — never a second ledger.

Unit conventions (the Taylor default):
* ``delta`` — cents P&L per **+1 cent** move in the underlying spot (position-scaled).
* ``gamma`` — change in ``delta`` per +1 cent move in spot.
* ``vega``  — cents P&L per **+1.00** (i.e. +100 vol-point) move in IV.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from sibyl.ipc.book_state import BookPosition, GreeksPricer


@dataclass(frozen=True)
class VolShock:
    """A vol-surface + underlying perturbation for an options book.

    ``adverse`` applies the spot move in each leg's **loss** direction (a
    correlation break — diversification vanishes, everything moves against you).
    ``put_skew`` rotates the smile (puts' IV up, calls' down). ``term_slope``
    shifts the term structure (short-dated IV up, long-dated down).
    """

    name: str
    spot_shock_frac: float = 0.0  # fractional underlying move (−0.10 = −10%)
    iv_shock: float = 0.0  # uniform absolute IV change (0.10 = +10 vol points)
    put_skew: float = 0.0  # +to puts' IV, −to calls' (smile rotation)
    term_slope: float = 0.0  # +to short-dated IV, −to long-dated (term shift)
    adverse: bool = False  # spot move in each leg's loss direction (corr break)
    front_tenor_days: float = 45.0  # tenor pivot for term_slope


#: The four shocks the plan names (WS-D §9). Calibrated to sharp-but-plausible
#: single-day moves; an operator tunes them per book.
CANONICAL_VOL_SHOCKS: tuple[VolShock, ...] = (
    VolShock("iv_spike", iv_shock=0.10),  # ~+30% on a 33-vol book
    VolShock("vol_smile_rotation", put_skew=0.05),
    VolShock("term_structure_shift", term_slope=0.04),
    VolShock("corr_break_gap", spot_shock_frac=0.10, iv_shock=0.05, adverse=True),
)


def _tenor_days(leg: BookPosition, as_of: date | None) -> float | None:
    if as_of is None or not leg.expiry:
        return None
    try:
        return (date.fromisoformat(leg.expiry) - as_of).days
    except (ValueError, TypeError):
        return None


def _leg_iv_shock(leg: BookPosition, shock: VolShock, as_of: date | None) -> float:
    """Per-leg IV change: uniform + smile-rotation (by type) + term (by tenor)."""
    div = shock.iv_shock
    if leg.option_type == "put":
        div += shock.put_skew
    elif leg.option_type == "call":
        div -= shock.put_skew
    if shock.term_slope:
        days = _tenor_days(leg, as_of)
        if days is not None:
            div += shock.term_slope if days <= shock.front_tenor_days else -shock.term_slope
    return div


def taylor_revalue(
    positions: list[BookPosition],
    shock: VolShock,
    *,
    pricer: GreeksPricer,
    spot_by_underlying: dict[str, int],
    as_of: date | None = None,
) -> int:
    """First-order Greeks–Taylor book P&L (cents) under *shock*.

    ``P&L = Σ_legs [ δ·dS + ½·Γ·dS² + ν·dIV ]``. For an ``adverse`` shock the
    spot move is chosen **per underlying** in the direction that hurts that
    underlying's **net** delta (``-sign(Σδ)``) — so legs on the same underlying
    move together (a same-underlying hedge still offsets), while *different*
    underlyings each move adversely (the correlation break).
    """
    greeks = [
        pricer(leg, spot_by_underlying.get(leg.underlying) if leg.underlying else None)
        for leg in positions
    ]

    net_delta: dict[str, float] = defaultdict(float)
    for leg, g in zip(positions, greeks, strict=True):
        net_delta[leg.underlying] += g.delta

    total = 0.0
    for leg, g in zip(positions, greeks, strict=True):
        spot = spot_by_underlying.get(leg.underlying, 0)
        base_ds = spot * shock.spot_shock_frac
        if shock.adverse:
            nd = net_delta[leg.underlying]
            ds = -math.copysign(abs(base_ds), nd) if nd != 0.0 else base_ds
        else:
            ds = base_ds
        div = _leg_iv_shock(leg, shock, as_of)
        total += g.delta * ds + 0.5 * g.gamma * ds * ds + g.vega * div
    return int(total)


#: Revalue a book under one shock → P&L cents (negative = loss). Inject OCaml
#: full revaluation here for the production gate; :func:`taylor_revalue` is the
#: self-contained default.
RevalueFn = Callable[[list[BookPosition], VolShock], int]


@dataclass(frozen=True)
class StressResult:
    shock: str
    pnl_cents: int  # signed; negative = loss


@dataclass(frozen=True)
class StressGateResult:
    passed: bool
    worst_loss_cents: int  # most-negative P&L across shocks (≤ 0)
    binding_shock: str
    max_loss_cents: int
    results: tuple[StressResult, ...] = field(default_factory=tuple)

    @property
    def reason(self) -> str:
        if self.passed:
            return ""
        return (
            f"stressed loss {self.worst_loss_cents}¢ under '{self.binding_shock}' "
            f"exceeds tolerance {-self.max_loss_cents}¢"
        )


class GreeksStressEvaluator:
    """Revalues a book under the vol shocks; measures efficiency + gates."""

    def __init__(
        self,
        *,
        pricer: GreeksPricer | None = None,
        spot_by_underlying: dict[str, int] | None = None,
        revalue: RevalueFn | None = None,
        as_of: date | None = None,
        shocks: tuple[VolShock, ...] = CANONICAL_VOL_SHOCKS,
    ) -> None:
        if revalue is None and pricer is None:
            raise ValueError("GreeksStressEvaluator needs either a pricer or a revalue function")
        self._shocks = shocks
        if revalue is not None:
            self._revalue = revalue
        else:
            assert pricer is not None  # guaranteed: the guard above raised if both None
            spot = spot_by_underlying or {}
            _pricer = pricer

            def _default(positions: list[BookPosition], shock: VolShock) -> int:
                return taylor_revalue(
                    positions, shock, pricer=_pricer, spot_by_underlying=spot, as_of=as_of
                )

            self._revalue = _default

    def evaluate(self, positions: list[BookPosition]) -> list[StressResult]:
        return [StressResult(s.name, self._revalue(positions, s)) for s in self._shocks]

    def worst_loss_cents(self, positions: list[BookPosition]) -> StressResult:
        """The most-negative P&L across all shocks (the binding scenario)."""
        results = self.evaluate(positions)
        return min(results, key=lambda r: r.pnl_cents)

    def hedging_efficiency(self, hedged: list[BookPosition], naked: list[BookPosition]) -> float:
        """Fraction of the naked worst-case loss the hedge removes, in ``[0, 1]``.

        ``1`` = the hedge fully neutralizes the worst shock; ``0`` = no help (or
        worse). ``1.0`` when the naked book has no stressed loss to hedge.
        """
        naked_loss = -min(self.worst_loss_cents(naked).pnl_cents, 0)
        if naked_loss == 0:
            return 1.0
        hedged_loss = -min(self.worst_loss_cents(hedged).pnl_cents, 0)
        return max(0.0, min(1.0, 1.0 - hedged_loss / naked_loss))

    def passes_stress_gate(
        self, positions: list[BookPosition], *, max_loss_cents: int
    ) -> StressGateResult:
        """Pass iff the book's worst stressed loss is within ``max_loss_cents``.

        The OOS hedging-efficiency-under-stress gate the deep-hedger D4 step needs
        (complements ``hedger_gate.evaluate_hedger_deploy_gate``'s CVaR check).
        """
        if max_loss_cents < 0:
            raise ValueError(f"max_loss_cents must be ≥ 0, got {max_loss_cents}")
        results = self.evaluate(positions)
        worst = min(results, key=lambda r: r.pnl_cents)
        return StressGateResult(
            passed=worst.pnl_cents >= -max_loss_cents,
            worst_loss_cents=min(worst.pnl_cents, 0),
            binding_shock=worst.shock,
            max_loss_cents=max_loss_cents,
            results=tuple(results),
        )
