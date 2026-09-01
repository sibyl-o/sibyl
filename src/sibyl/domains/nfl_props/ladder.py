"""Exceedance-ladder math for prop markets (spec §6).

A prop ladder is P(Y > t_i) at ascending floor strikes t_i. Both the market
(from quotes) and any model are reduced to this shape, PAVA-monotone, and
scored the same way: mean-threshold Brier (gate, ≡ normalised RPS on the bin
partition) and CRPS (diagnostic, width-correct, via the weather prototype).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from sibyl.domains.crypto.event_ladder import pav_non_increasing
from sibyl.monitoring.weather_crps import weather_crps


@dataclass(frozen=True)
class Ladder:
    thresholds: np.ndarray
    exceedance: np.ndarray

    def __post_init__(self) -> None:
        # frozen dataclass: coerce via object.__setattr__ so callers may pass lists
        object.__setattr__(self, "thresholds", np.asarray(self.thresholds, dtype=float))
        object.__setattr__(self, "exceedance", np.asarray(self.exceedance, dtype=float))
        if self.thresholds.shape != self.exceedance.shape or self.thresholds.size < 2:
            raise ValueError("ladder needs ≥2 rungs with matching shapes")
        if not np.all(np.diff(self.thresholds) > 0):
            raise ValueError("thresholds must be strictly ascending")


def _two_sided(bid: int, ask: int) -> bool:
    return 0 < bid < 100 and 0 < ask < 100 and ask >= bid


def eligible(
    rungs: list[tuple[float, int, int]], *, max_spread_cents: int = 20, min_rungs: int = 4
) -> bool:
    ok = [r for r in rungs if _two_sided(r[1], r[2]) and (r[2] - r[1]) <= max_spread_cents]
    return len(ok) >= min_rungs


def ladder_from_probs(pairs: list[tuple[float, float]]) -> Ladder | None:
    """(threshold, P(Y > threshold)) pairs → PAVA-monotone Ladder; None if <2 distinct thresholds.
    Dedupes a repeated threshold by the mean probability. Used for the sportsbook-implied
    ladder (de-vigged alternate lines) where there is no bid/ask."""
    by_t: dict[float, list[float]] = {}
    for thr, prob in pairs:
        if 0.0 <= prob <= 1.0:
            by_t.setdefault(float(thr), []).append(float(prob))
    pts = sorted((thr, sum(v) / len(v)) for thr, v in by_t.items())
    if len(pts) < 2:
        return None
    thresholds = np.array([q[0] for q in pts], dtype=float)
    exceedance = np.array(pav_non_increasing([q[1] for q in pts]), dtype=float)
    return Ladder(thresholds, np.clip(exceedance, 0.0, 1.0))


def market_ladder_from_quotes(rungs: list[tuple[float, int, int]]) -> Ladder | None:
    """Kalshi rungs (floor_strike, yes_bid, yes_ask) in cents → Ladder via the two-sided mids."""
    return ladder_from_probs([(t, (b + a) / 200.0) for t, b, a in rungs if _two_sided(b, a)])


def to_masses(ladder: Ladder) -> np.ndarray:
    s = np.concatenate([[1.0], ladder.exceedance, [0.0]])
    return np.asarray(s[:-1] - s[1:], dtype=float)


def mean_threshold_brier(ladder: Ladder, realized: float) -> float:
    obs = (realized > ladder.thresholds).astype(float)
    return float(np.mean((ladder.exceedance - obs) ** 2))


def ladder_crps(ladder: Ladder, realized: float, *, floor: float | None = None) -> float:
    """CRPS in stat units. ``floor=None`` for yardage (net yards can be negative);
    ``floor=0.0`` for counts. ``weather_crps`` only clamps the bottom sentinel, so a
    realized value below the ladder is scored literally, never raised on."""
    return weather_crps(ladder.thresholds, ladder.exceedance, float(realized), floor=floor)
