"""ADR-023 Phase-3 pre-build ECE gate — the codified recheck.

History: the gate first ran pre-#1217 and found the production bracket layer
DEGENERATE (ECE 0.27, Brier 0.267 vs base-rate uncertainty 0.133 — negative
skill), which killed the crypto Bayesian recalibration-layer build ("you can't
recalibrate a signal-less base") and exposed the IV percent-vs-fraction bug.
Re-run 2026-07-09 on post-vol-fix settlements: kill stood — v16b bracket layer
still negative-skill (−0.114); the shadow (crypto_20260704_1900) improved to
ECE 0.043 / skill +0.027. The pre-registered recheck is ~Jul 20 at n≈150
settled events; this module codifies that ad-hoc procedure so the recheck (and
every later one) runs the SAME computation.

Semantics — pinned by reproducing the recorded 07-09 numbers against the
ledger (v16b skill −0.1175 ≈ the recorded −0.114 under this definition):

- rows: settled, non-backtest crypto per-bracket ``alpha_event_ledger`` rows
  with ``predicted_at`` on/after the vol-fix deploy (#1217, 2026-07-07T18:00Z)
- skill := climatology variance − Brier  ( p̄(1−p̄) − mean (p−y)² );
  positive = beats the base-rate forecaster on this window
- ECE: 10-bin equal-width (``sibyl.learning.calibration_metrics``)
- n: DISTINCT settled ``event_ticker``s (bracket rows of one event are one
  exposure unit and heavily correlated — row counts overstate evidence)

Verdict logic mirrors the recorded decisions exactly: the recal layer stays
KILLED while the production bracket layer shows non-positive skill; a
positive-skill production layer re-opens the question (REVISIT) — whether a
recal layer is then WORTH building (vs the base already being well-calibrated,
or the shadow superseding) is the operator's call, so the report carries ECE
and shadow context rather than inventing an unregistered threshold.

Driven by ``scripts/recheck_crypto_ece_regate.py``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass

import numpy as np

from sibyl.learning.calibration_metrics import expected_calibration_error

__all__ = [
    "ModelRegateStats",
    "RegateReport",
    "compute_model_stats",
    "evaluate_ece_regate",
]

#: predicted_at floor — the #1217 vol-fix deploy; earlier bracket probs are
#: known-degenerate and would poison the window.
DEFAULT_SINCE = "2026-07-07T18:00:00+00:00"
#: pre-registered recheck floor (distinct settled events).
DEFAULT_N_FLOOR = 150


@dataclass(frozen=True)
class ModelRegateStats:
    model_id: str
    n_rows: int
    n_events: int
    brier: float | None
    clim_var: float | None
    skill: float | None  # clim_var - brier; positive = beats base rate
    ece: float | None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class RegateReport:
    verdict: str  # "KILL_STANDS" | "REVISIT" | "INSUFFICIENT_N"
    reason: str
    production: ModelRegateStats
    shadow: ModelRegateStats | None
    n_floor: int

    def to_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "reason": self.reason,
            "production": self.production.to_dict(),
            "shadow": self.shadow.to_dict() if self.shadow else None,
            "n_floor": self.n_floor,
        }


def compute_model_stats(
    model_id: str,
    rows: Sequence[tuple[float, bool, str]],
) -> ModelRegateStats:
    """Stats over (predicted_prob, outcome, event_ticker) bracket rows."""
    if not rows:
        return ModelRegateStats(model_id, 0, 0, None, None, None, None)
    probs = np.asarray([r[0] for r in rows], dtype=float)
    ys = np.asarray([1.0 if r[1] else 0.0 for r in rows], dtype=float)
    events = {r[2] for r in rows}
    brier = float(np.mean((probs - ys) ** 2))
    base = float(np.mean(ys))
    clim_var = base * (1.0 - base)
    return ModelRegateStats(
        model_id=model_id,
        n_rows=len(rows),
        n_events=len(events),
        brier=brier,
        clim_var=clim_var,
        skill=clim_var - brier,
        ece=float(expected_calibration_error(ys, probs)),
    )


def evaluate_ece_regate(
    production: ModelRegateStats,
    shadow: ModelRegateStats | None,
    *,
    n_floor: int = DEFAULT_N_FLOOR,
) -> RegateReport:
    """Render the recheck verdict from production (+ optional shadow) stats."""
    shadow_note = ""
    if shadow is not None and shadow.skill is not None and shadow.ece is not None:
        shadow_note = (
            f"; shadow {shadow.model_id}: skill {shadow.skill:+.4f}, "
            f"ECE {shadow.ece:.4f} over {shadow.n_events} events"
        )

    if production.n_events < n_floor:
        verdict = "INSUFFICIENT_N"
        reason = (
            f"{production.n_events} settled events < pre-registered floor "
            f"{n_floor} — verdict deferred{shadow_note}"
        )
    elif production.skill is None or production.skill <= 0.0:
        verdict = "KILL_STANDS"
        if production.skill is None:
            detail = "no settled rows in window"
        else:
            detail = (
                f"{production.skill:+.4f}, Brier {production.brier:.4f} vs "
                f"climatology variance {production.clim_var:.4f}, "
                f"ECE {production.ece:.4f}, {production.n_events} events"
            )
        reason = (
            f"production bracket layer non-positive skill ({detail}) — "
            f"a recalibration layer cannot restore signal to a signal-less "
            f"base{shadow_note}"
        )
    else:
        verdict = "REVISIT"
        reason = (
            f"production bracket layer shows POSITIVE skill "
            f"({production.skill:+.4f}, ECE {production.ece:.4f}, "
            f"{production.n_events} events) — the recal-layer question "
            f"re-opens; operator decides whether calibration error justifies "
            f"the build{shadow_note}"
        )

    return RegateReport(
        verdict=verdict,
        reason=reason,
        production=production,
        shadow=shadow,
        n_floor=n_floor,
    )
