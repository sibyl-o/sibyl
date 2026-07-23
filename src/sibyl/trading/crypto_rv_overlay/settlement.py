"""Phase-C position tracking + settlement PnL.

ONE exposure unit per event = the independent observation (mirrors
BracketExposure, exchanges/kalshi/dedup.py) — legs within one event are
negatively correlated by construction, so paired_stats.py (Task 8) aggregates
to event_pnl and never scores legs individually.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

Side = Literal["yes", "no"]
DensityVariant = Literal["v18", "lognormal"]


@dataclass(frozen=True)
class OpenLeg:
    contract_id: str
    event_ticker: str
    side: Side
    entry_price_cents: int
    n_contracts: int
    fee_cents: int
    density_variant: DensityVariant
    opened_at: datetime
    expiry: datetime
    # MUST keep the `= False` default: open_leg_store reconstructs legs via
    # `OpenLeg(**kwargs)` from a JSON sidecar, and a sidecar written before
    # this field existed lacks the key -- a non-default field would raise
    # TypeError there and (via that module's fail-soft path) silently wipe
    # the recovered book on the first restart after this field ships.
    picked_off: bool = False


@dataclass(frozen=True)
class SettledLeg:
    leg: OpenLeg
    outcome_yes: bool  # did the contract settle YES?
    pnl_cents: int
    settled_at: datetime


def settle_leg(leg: OpenLeg, *, outcome_yes: bool, settled_at: datetime) -> SettledLeg:
    """leg_pnl = (payoff - entry) * n_contracts - fees. A YES leg pays 100c on
    outcome_yes; a NO leg pays 100c on NOT outcome_yes; otherwise 0."""
    paid_out = outcome_yes if leg.side == "yes" else (not outcome_yes)
    payoff_cents = 100 if paid_out else 0
    pnl = (payoff_cents - leg.entry_price_cents) * leg.n_contracts - leg.fee_cents
    return SettledLeg(leg=leg, outcome_yes=outcome_yes, pnl_cents=pnl, settled_at=settled_at)


def event_pnl_cents(legs: list[SettledLeg]) -> int:
    """Sum legs within ONE event — the independent observation unit for the
    paired soak stats. The MVP taker only ever holds one leg per event per
    density variant (rule 7: one exposure unit per event, no pyramiding), so
    this is normally a 1-element sum, but stays general."""
    return sum(leg.pnl_cents for leg in legs)
