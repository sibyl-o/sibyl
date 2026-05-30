"""Canonical return-series statistics for paper-trading reporting.

Three separate surfaces — the dashboard P&L card (``ops_dashboard``), the
risk page (``portal_routes``), and the Grafana scrape (``metrics``) — each
computed Sortino from the same ``pnl_history`` equity series, but with two
*different* formulas:

* card + metrics: ``mean / sqrt(mean(neg²))`` — denominator averaged over the
  negatives ONLY, not annualized, no minimum sample size.
* risk page: ``mean / sqrt(sum(neg²)/N_total) * sqrt(252)`` — denominator over
  ALL observations (the textbook target-downside-deviation), annualized,
  requires N≥30.

So the risk page reported a Sortino roughly an order of magnitude larger than
the card for the same book, and disagreed on whether there was enough data to
show a number at all (audit 2026-05-30 MEDIUM-2). This module is the single
implementation all three delegate to; the only knobs are ``periods_per_year``
(annualization) and ``min_obs`` (sample-size floor), passed explicitly so any
intentional per-surface difference is visible rather than accidental.

The denominator is the **target downside deviation** with the full-N
denominator — the standard Sortino form — not the negatives-only mean.
"""

from __future__ import annotations

import math

__all__ = ["downside_deviation", "sortino_ratio", "returns_from_equity"]


def returns_from_equity(equity_series: list[float | int]) -> list[float]:
    """Period (fractional) returns from a cents equity series.

    Skips steps where the prior equity is ``<= 0`` (can't form a return).
    """
    returns: list[float] = []
    for prev, cur in zip(equity_series, equity_series[1:], strict=False):
        if prev > 0:
            returns.append((cur - prev) / prev)
    return returns


def downside_deviation(returns: list[float]) -> float:
    """Target downside deviation: ``sqrt(Σ min(0, r)² / N_total)``.

    Denominator is the count of ALL observations, not just the negatives —
    this is the standard Sortino denominator. Returns 0.0 when there are no
    observations or no downside.
    """
    if not returns:
        return 0.0
    downside_sq_sum = sum(r * r for r in returns if r < 0)
    if downside_sq_sum <= 0:
        return 0.0
    return math.sqrt(downside_sq_sum / len(returns))


def sortino_ratio(
    returns: list[float],
    *,
    periods_per_year: float = 1.0,
    min_obs: int = 2,
) -> float | None:
    """Sortino ratio over a list of period returns.

    ``mean(returns) / downside_deviation(returns) * sqrt(periods_per_year)``.

    * ``periods_per_year=1.0`` (default) → per-period (un-annualized).
      Pass ``252.0`` for daily→annual.
    * ``min_obs`` → minimum observations before a number is returned; below
      it, returns ``None`` (the small-N blow-up guard).

    Returns ``None`` (never ``inf``/``nan``) when undefined — too few
    observations, no downside, or zero deviation — so callers render an
    em-dash and JSON stays RFC-8259-valid.
    """
    if len(returns) < max(2, min_obs):
        return None
    mean_r = sum(returns) / len(returns)
    dd = downside_deviation(returns)
    if dd <= 0:
        return None
    return float(mean_r / dd * math.sqrt(periods_per_year))
