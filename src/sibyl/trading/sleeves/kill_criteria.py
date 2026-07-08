"""Observe-only structured kill-criteria evaluator (Phase-5 W1-F).

Turns the manifest's typed kill fields into a per-sleeve RECOMMENDATION record
— never an action. ADR-005 asymmetry: disabling a unit / flipping a row to
``excluded`` is the OPERATOR's move; this module only makes the tripped
criterion impossible to miss (WARNING log + data/research/kill_recommendations.json
via the sleeves oneshot).

Prose interpretation, implemented exactly (see the manifest rows):

* "PSR < <psr_floor> after <kill_min_obs> daily obs" — the floor applies ONLY
  once ``n_obs >= kill_min_obs`` (a young sleeve's PSR is noise, not a verdict).
* "sleeve drawdown > <max_drawdown_pct>% of the $10k base" — peak-to-trough
  drawdown over the NAV history with the running peak SEEDED at
  ``CAPITAL_BASE_CENTS`` (a sleeve that only ever fell from its $10k start
  still shows its true drawdown), and the THRESHOLD denominated in the base
  (``max_drawdown_pct/100 × CAPITAL_BASE_CENTS``), not in the peak. For a
  flat-start sleeve this is exactly "floor NAV < $8k"; after gains it is
  peak-adjusted. Integer-cents comparison throughout.

A row whose typed field is None simply skips that clause — prose-only rows
(and the excluded rows) evaluate to "no recommendation", never a guess.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sibyl.trading.sleeves.manifest import ManifestRow
from sibyl.trading.sleeves.options_sleeve import CAPITAL_BASE_CENTS


@dataclass(frozen=True)
class KillVerdict:
    """One sleeve's evaluation — a record, never an action."""

    strategy: str
    kill_recommended: bool
    reasons: list[str] = field(default_factory=list)
    psr: float | None = None
    n_obs: int = 0
    drawdown_cents: int = 0
    drawdown_pct_of_base: float = 0.0


def evaluate_kill(
    row: ManifestRow,
    nav_history_cents: list[int],
    *,
    psr: float | None,
    n_obs: int,
) -> KillVerdict:
    """Evaluate one sleeve's typed kill criteria. Pure; integer cents in."""
    reasons: list[str] = []
    peak = CAPITAL_BASE_CENTS
    max_dd = 0
    for nav in nav_history_cents:
        peak = max(peak, nav)
        max_dd = max(max_dd, peak - nav)
    dd_pct = 100.0 * max_dd / CAPITAL_BASE_CENTS
    if row.max_drawdown_pct is not None:
        # round(), not int(): truncation would lower the threshold by up to a
        # cent for non-round percentages (early-trip bias). Exact for 20.0%.
        threshold_cents = round(row.max_drawdown_pct / 100.0 * CAPITAL_BASE_CENTS)
        if max_dd > threshold_cents:
            reasons.append(
                f"drawdown {max_dd}c ({dd_pct:.1f}% of the $10k base) "
                f"> {row.max_drawdown_pct:.1f}% floor"
            )
    if (
        row.psr_floor is not None
        and row.kill_min_obs is not None
        and n_obs >= row.kill_min_obs
        and psr is not None
        and psr < row.psr_floor
    ):
        reasons.append(
            f"PSR {psr:.3f} < {row.psr_floor} floor after {n_obs} obs "
            f"(>= kill_min_obs {row.kill_min_obs})"
        )
    return KillVerdict(
        strategy=row.name,
        kill_recommended=bool(reasons),
        reasons=reasons,
        psr=psr,
        n_obs=n_obs,
        drawdown_cents=max_dd,
        drawdown_pct_of_base=dd_pct,
    )
