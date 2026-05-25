"""Moskowitz-Ooi-Pedersen (2012) multi-horizon time-series momentum.

FU1 PR-3 substrate. The existing single-lookback :class:`TSMOMStrategy`
in ``tsmom_strategy.py`` defaults to a 252d horizon — captures the
12-month momentum effect but misses the 1m/3m bands the MOP paper
demonstrates are independently profitable.

This module is a pure-function compute layer: given a price series and
the three canonical horizons (21d / 63d / 252d ≈ 1m / 3m / 12m), it
returns the per-horizon signed strength + an equal-weight blend. No IO,
no global state, no strategy-loop coupling — the strategy can call this
each cycle without re-coupling to data fetchers.

Signal convention (matches :class:`TSMOMStrategy` + ADR-003):

- ``signed_return / realized_vol`` → vol-scaled per-horizon strength
- ``sign(signed_return)`` is the direction (long if forward, short if back)
- Equal-weight blend across horizons is the MOP-paper default; the
  learned-weight variant lands in a future PR once we have validator
  outcomes to fit against

Scope:
- Computes signals for ONE family at a time. Caller iterates families.
- Does NOT size contracts — that's the strategy's job (TSMOM's existing
  ``_vol_target_leverage`` path is untouched).
- Does NOT decide which root to trade — assumes the family root is
  already chosen.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

# Canonical MOP horizons in trading-day observations. The paper uses
# calendar months; trading-day conversion at 21d/63d/252d is the
# standard practitioner mapping (Cliff Asness' implementations + AQR
# Capital's published replications).
HORIZONS: tuple[int, ...] = (21, 63, 252)


@dataclass(frozen=True)
class HorizonSignal:
    """Per-horizon momentum strength for a single family."""

    lookback_days: int
    signed_return: float
    realized_vol: float
    strength: float  # signed_return / realized_vol (vol-scaled)


@dataclass(frozen=True)
class MopSignal:
    """Multi-horizon TSMOM signal for one family.

    ``blended_strength`` is the equal-weight mean across the three
    horizon strengths. The strategy consumes ``blended_strength`` to
    decide direction + size; ``per_horizon`` is retained so the
    operator can audit which horizon is driving the signal.
    """

    family: str
    per_horizon: tuple[HorizonSignal, ...]
    blended_strength: float
    n_observations: int


def _annualized_vol(returns: Sequence[float]) -> float:
    """Standard daily-returns → annualized vol estimator.

    Returns ``0.0`` for degenerate inputs (≤ 1 sample, all-zero) so
    callers can detect 'no signal' without raising. ``sqrt(252)``
    annualization factor matches every other TSMOM consumer in this
    codebase (see ``tsmom_strategy.py`` + ``portfolio_orchestrator.py``).
    """
    if len(returns) < 2:
        return 0.0
    n = len(returns)
    mean = sum(returns) / n
    var = sum((r - mean) ** 2 for r in returns) / (n - 1)
    if var <= 0:
        return 0.0
    return math.sqrt(var) * math.sqrt(252)


def _signed_return_over(prices: Sequence[float], lookback_days: int) -> float:
    """Total return from ``-lookback_days`` to most-recent observation.

    Returns ``0.0`` on insufficient data — TSMOM convention 'no signal'
    rather than raising, matches ``parquet_series_fetcher`` policy.
    """
    if len(prices) <= lookback_days:
        return 0.0
    start = prices[-lookback_days - 1]
    end = prices[-1]
    if start <= 0:
        return 0.0
    return (end - start) / start


def _daily_returns(prices: Sequence[float]) -> list[float]:
    """Compute one-step daily returns. Skips zero-or-negative starts."""
    out: list[float] = []
    for prev, curr in zip(prices[:-1], prices[1:], strict=False):
        if prev <= 0:
            continue
        out.append((curr - prev) / prev)
    return out


def compute_horizon_signal(
    prices: Sequence[float],
    lookback_days: int,
) -> HorizonSignal:
    """Compute the vol-scaled signed strength at one horizon.

    ``prices`` is most-recent-last. ``lookback_days`` is the horizon
    length; the realized-vol estimator uses the same window so the
    numerator and denominator measure the same period.
    """
    signed = _signed_return_over(prices, lookback_days)
    # Realized vol over the same lookback window.
    if len(prices) > lookback_days:
        window = list(prices[-lookback_days - 1 :])
    else:
        window = list(prices)
    rets = _daily_returns(window)
    vol = _annualized_vol(rets)
    if vol <= 0:
        strength = 0.0
    else:
        # Annualize the signed return so numerator + denominator are
        # both in annual units. signed_return is over lookback_days;
        # scale by 252 / lookback_days to annualize.
        annualized_return = signed * 252.0 / lookback_days
        strength = annualized_return / vol
    return HorizonSignal(
        lookback_days=lookback_days,
        signed_return=signed,
        realized_vol=vol,
        strength=strength,
    )


def compute_mop_signal(
    family: str,
    prices: Sequence[float],
    horizons: Sequence[int] = HORIZONS,
) -> MopSignal:
    """Compute the multi-horizon blended MOP signal for one family.

    Args:
        family: futures root (e.g. ``"ES"``); informational only,
            propagates into the result for downstream logging.
        prices: most-recent-last sequence of settlement prices.
            Use the same series the TSMOM strategy consumes.
        horizons: lookback windows in trading days. Defaults to the
            canonical (21, 63, 252) MOP triple. Custom horizons
            (e.g. for an A/B vs single-horizon TSMOM) honored.

    Returns:
        :class:`MopSignal` with per-horizon strengths + equal-weight
        blended signal in ``blended_strength``.

    Invariants:
        - ``len(per_horizon) == len(horizons)``
        - ``blended_strength`` is the arithmetic mean of the per-horizon
          strengths (NaN-safe — zeros from degenerate horizons reduce
          the magnitude but never raise)
        - When ``len(prices) <= max(horizons)``, the long-horizon strength
          is ``0.0`` but shorter horizons may still produce signal
    """
    per_horizon = tuple(compute_horizon_signal(prices, h) for h in horizons)
    if not per_horizon:
        blended = 0.0
    else:
        blended = sum(h.strength for h in per_horizon) / len(per_horizon)
    return MopSignal(
        family=family,
        per_horizon=per_horizon,
        blended_strength=blended,
        n_observations=len(prices),
    )
