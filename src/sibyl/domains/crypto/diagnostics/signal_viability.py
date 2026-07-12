"""Pure signal-viability computations (no I/O).

Answers "is there any extractable signal to preserve?" before any
decorrelation/retraining work. Every function is deterministic and
unit-tested with synthetic arrays; the impure driver
(scripts/diagnose_crypto_cohort_signal.py) feeds these from the
settlement logs.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

DEAD_ZONE = (0.45, 0.55)
NEAR_CONSTANT_STD = 0.02
NEAR_CONSTANT_DEAD_FRAC = 0.9


@dataclass(frozen=True)
class DistributionStats:
    n: int
    std: float
    iqr: float
    frac_in_dead_zone: float
    near_constant: bool


def prediction_distribution(probs: list[float]) -> DistributionStats:
    arr = np.asarray(probs, dtype=np.float64)
    n = int(arr.size)
    if n == 0:
        return DistributionStats(0, 0.0, 0.0, 0.0, True)
    std = float(arr.std())
    q75, q25 = np.percentile(arr, [75, 25])
    iqr = float(q75 - q25)
    in_zone = np.logical_and(arr >= DEAD_ZONE[0], arr <= DEAD_ZONE[1])
    frac = float(in_zone.mean())
    near_constant = std < NEAR_CONSTANT_STD or frac > NEAR_CONSTANT_DEAD_FRAC
    return DistributionStats(n, std, iqr, frac, near_constant)


def brier(probs: list[float], outcomes: list[int]) -> float:
    p = np.asarray(probs, dtype=np.float64)
    y = np.asarray(outcomes, dtype=np.float64)
    if p.size == 0:
        return float("nan")
    return float(np.mean((p - y) ** 2))


def brier_skill(probs: list[float], outcomes: list[int]) -> float:
    """Brier skill vs the constant base-rate predictor. >0 beats trivial."""
    y = np.asarray(outcomes, dtype=np.float64)
    if y.size == 0:
        return float("nan")
    base_rate = float(y.mean())
    ref = float(np.mean((base_rate - y) ** 2))
    if ref == 0.0:  # single-class window: skill undefined, call it 0
        return 0.0
    return 1.0 - brier(probs, outcomes) / ref


def block_bootstrap_ci(
    probs: list[float],
    outcomes: list[int],
    *,
    block: int,
    n_boot: int,
    seed: int,
    stat: Callable[[list[float], list[int]], float],
) -> tuple[float, float]:
    """95% CI of `stat` via contiguous-block resampling (autocorrelation-safe)."""
    p = np.asarray(probs, dtype=np.float64)
    y = np.asarray(outcomes, dtype=np.int64)
    n = p.size
    if n == 0 or block <= 0:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    n_blocks = int(np.ceil(n / block))
    vals: list[float] = []
    for _ in range(n_boot):
        starts = rng.integers(0, n, size=n_blocks)
        idx = np.concatenate([np.arange(s, s + block) % n for s in starts])[:n]
        vals.append(stat(p[idx].tolist(), y[idx].tolist()))
    lo, hi = np.percentile(vals, [2.5, 97.5])
    return (float(lo), float(hi))


def reliability_curve(
    probs: list[float], outcomes: list[int], *, bins: int = 10
) -> list[tuple[float, float, int]]:
    p = np.asarray(probs, dtype=np.float64)
    y = np.asarray(outcomes, dtype=np.float64)
    edges = np.linspace(0.0, 1.0, bins + 1)
    out: list[tuple[float, float, int]] = []
    for i in range(bins):
        lo, hi = edges[i], edges[i + 1]
        mask = (p >= lo) & (p < hi) if i < bins - 1 else (p >= lo) & (p <= hi)
        if not mask.any():
            continue
        out.append((float(p[mask].mean()), float(y[mask].mean()), int(mask.sum())))
    return out


def flip_test(probs: list[float], outcomes: list[int]) -> dict[str, object]:
    raw = brier(probs, outcomes)
    flipped = brier([1.0 - x for x in probs], outcomes)
    return {
        "brier_raw": raw,
        "brier_flipped": flipped,
        "polarity_inverted": bool(flipped < raw - 1e-9),
    }
