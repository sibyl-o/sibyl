"""Phase-C paired statistics + STOP/GO evaluation.

Implements the exact thresholds from docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md
Phase C "Shadow-proof soak": gate on STRATEGY P&L, not calibration.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, cast

import numpy as np

from sibyl.monitoring.scoreboard_metrics import bootstrap_mean_ci
from sibyl.trading.crypto_rv_overlay.ledger import SoakEvent

Verdict = Literal["CONTINUE", "STOP", "GO"]

_STOP_MIN_N = 100
_STOP_AS_RATE = 0.60
_STOP_MEAN_PNL_CENTS = -300  # -$3
_GO_MIN_N = 440
_GO_MAX_N = 1000
_GO_AS_RATE = 0.55
_GO_PICKED_OFF_RATE = 0.15


@dataclass(frozen=True)
class PairedSoakResult:
    n_v18: int
    v18_mean_pnl_cents: float
    v18_ci_low: float | None
    v18_ci_high: float | None
    n_paired: int
    paired_mean_delta_cents: float | None
    paired_ci_low: float | None
    paired_ci_high: float | None
    # GATE-DRIVING rates are V18-SCOPED (panel-review fix): the STOP/GO decision
    # is about promoting v18, so its adverse-selection / pickoff guardrails must
    # reflect v18's own trades, not a v18+lognormal pool where lognormal's trades
    # could dilute a bad v18 AS-rate into a false GO (or inflate it into a false
    # STOP). The *_pooled fields are kept as operator diagnostics only.
    as_rate: float  # v18-scoped — fed to evaluate_stop_go
    picked_off_rate: float  # v18-scoped — fed to evaluate_stop_go
    as_rate_pooled: float  # diagnostic: over both variants
    picked_off_rate_pooled: float  # diagnostic: over both variants


def _traded_settled(events: list[SoakEvent], variant: str | None = None) -> list[SoakEvent]:
    return [
        e
        for e in events
        if (
            e.traded
            and e.event_pnl_cents is not None
            and (variant is None or e.density_variant == variant)
        )
    ]


def _is_adverse(e: SoakEvent) -> bool:
    if e.side is None or e.outcome_yes is None:
        return False
    return (e.side == "yes" and not e.outcome_yes) or (e.side == "no" and e.outcome_yes)


def compute_paired_comparison(events: list[SoakEvent]) -> PairedSoakResult:
    v18_events = _traded_settled(events, "v18")
    n_v18 = len(v18_events)
    v18_pnls = np.array([e.event_pnl_cents for e in v18_events], dtype=float)
    v18_mean = float(np.mean(v18_pnls)) if n_v18 else 0.0
    v18_ci_low, v18_ci_high = bootstrap_mean_ci(v18_pnls) if n_v18 >= 2 else (None, None)

    lognormal_by_key = {
        (e.event_ticker, e.cycle_id): e.event_pnl_cents
        for e in _traded_settled(events, "lognormal")
    }
    deltas: list[float] = []
    for e in v18_events:
        key = (e.event_ticker, e.cycle_id)
        if key in lognormal_by_key and e.event_pnl_cents is not None:
            lognormal_pnl = cast(float, lognormal_by_key[key])
            deltas.append(e.event_pnl_cents - lognormal_pnl)
    n_paired = len(deltas)
    delta_arr = np.array(deltas, dtype=float)
    paired_mean = float(np.mean(delta_arr)) if n_paired else None
    paired_ci_low, paired_ci_high = bootstrap_mean_ci(delta_arr) if n_paired >= 2 else (None, None)

    def _rate(subset: list[SoakEvent], pred: Callable[[SoakEvent], bool]) -> float:
        return (sum(1 for e in subset if pred(e)) / len(subset)) if subset else 0.0

    all_traded = _traded_settled(events)
    # v18-scoped (gate-driving) + pooled (diagnostic)
    as_rate = _rate(v18_events, _is_adverse)
    picked_off_rate = _rate(v18_events, lambda e: e.picked_off)
    as_rate_pooled = _rate(all_traded, _is_adverse)
    picked_off_rate_pooled = _rate(all_traded, lambda e: e.picked_off)

    return PairedSoakResult(
        n_v18=n_v18,
        v18_mean_pnl_cents=v18_mean,
        v18_ci_low=v18_ci_low,
        v18_ci_high=v18_ci_high,
        n_paired=n_paired,
        paired_mean_delta_cents=paired_mean,
        paired_ci_low=paired_ci_low,
        paired_ci_high=paired_ci_high,
        as_rate=as_rate,
        picked_off_rate=picked_off_rate,
        as_rate_pooled=as_rate_pooled,
        picked_off_rate_pooled=picked_off_rate_pooled,
    )


def evaluate_stop_go(result: PairedSoakResult, *, n: int) -> Verdict:
    """n is the operator-supplied observed count (normally result.n_v18) --
    kept as an explicit param so a caller can evaluate "as of N events" from a
    growing ledger without recomputing result at every N."""
    if n >= _STOP_MIN_N and (
        result.as_rate > _STOP_AS_RATE or result.v18_mean_pnl_cents < _STOP_MEAN_PNL_CENTS
    ):
        return "STOP"

    if _GO_MIN_N <= n <= _GO_MAX_N:
        v18_beats_no_trade = result.v18_ci_low is not None and result.v18_ci_low > 0
        calibration_converts = result.paired_ci_low is not None and result.paired_ci_low > 0
        if (
            v18_beats_no_trade
            and calibration_converts
            and result.as_rate <= _GO_AS_RATE
            and result.picked_off_rate <= _GO_PICKED_OFF_RATE
        ):
            return "GO"

    return "CONTINUE"
