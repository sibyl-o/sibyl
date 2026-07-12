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
    if ref == 0.0:  # single-class window: skill is UNDEFINED, not zero.
        # Returning 0.0 here would (a) read as "no skill" when it's actually
        # undefined and (b) bias the block bootstrap — every all-one-class
        # resample would be pinned to 0.0, artificially narrowing the CI. NaN
        # lets block_bootstrap_ci drop the replicate instead.
        return float("nan")
    return 1.0 - brier(probs, outcomes) / ref


def block_bootstrap_ci(
    probs: list[float],
    outcomes: list[int],
    *,
    block: int,
    n_boot: int,
    seed: int,
    stat: Callable[[list[float], list[int]], float],
    alpha: float = 0.05,
) -> tuple[float, float]:
    """(1-alpha) CI of `stat` via a NON-circular moving-block bootstrap.

    ``alpha`` is the two-sided miss rate — the CI is the
    ``[100*alpha/2, 100*(1-alpha/2)]`` percentile band. The caller passes a
    family-wise-adjusted alpha (Bonferroni) when the CI feeds a
    multiple-comparison decision.

    NON-circular by design: block starts are drawn from ``[0, n-block]`` so a
    block never wraps the series end onto its start. Wrapping would splice
    temporally-distant (and, in crypto, different-regime) observations into one
    "contiguous" block, breaking the dependence structure the block bootstrap
    exists to preserve and understating the CI (→ false positives on a gate).
    NaN replicates (e.g. all-one-class resamples where the skill is undefined)
    are dropped; if too few survive, the CI is reported as undefined.
    """
    p = np.asarray(probs, dtype=np.float64)
    y = np.asarray(outcomes, dtype=np.int64)
    n = p.size
    if n == 0 or block <= 0 or block > n:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    n_blocks = int(np.ceil(n / block))
    max_start = n - block  # inclusive upper bound; non-circular
    vals: list[float] = []
    for _ in range(n_boot):
        starts = rng.integers(0, max_start + 1, size=n_blocks)
        idx = np.concatenate([np.arange(s, s + block) for s in starts])[:n]
        v = stat(p[idx].tolist(), y[idx].tolist())
        if not np.isnan(v):
            vals.append(v)
    if len(vals) < max(1, n_boot // 2):
        return (float("nan"), float("nan"))
    lo, hi = np.percentile(vals, [100.0 * alpha / 2.0, 100.0 * (1.0 - alpha / 2.0)])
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


def rank_ic(probs: list[float], outcomes: list[int]) -> float:
    """Spearman rank-IC of predictions vs outcomes — a CALIBRATION-FREE skill
    measure.

    Brier-skill conflates *ranking* skill with *calibration*: a model that
    orders contracts perfectly but on the wrong probability scale scores a
    NEGATIVE Brier-skill despite having real, recoverable signal (recalibration
    fixes it). rank-IC ignores the scale and measures only whether higher
    predictions correspond to more YES outcomes. Positive rank-IC with negative
    Brier-skill is the signature of a *miscalibrated-but-skillful* model —
    which is exactly the crypto v17 cohort as measured 2026-07-12.

    Returns NaN when either series has no variance (undefined correlation).
    """
    from scipy.stats import spearmanr

    p = np.asarray(probs, dtype=np.float64)
    y = np.asarray(outcomes, dtype=np.float64)
    if p.size < 2 or float(p.std()) == 0.0 or float(y.std()) == 0.0:
        return float("nan")
    rho = spearmanr(p, y).statistic
    return float(rho) if rho is not None else float("nan")
