"""Empirical weight-refit loop for the Festina conviction composite.

Implements the methodology proposed in
`docs/festina/weight-tuning-methodology.md`: weights should be
proportional to each source's realized information ratio against a
common held-out target (90-day excess vs SPY), shrinking toward the
hand-picked prior until enough observations accumulate.

This module provides:

- `FestinaSourcePerformanceTracker`: in-memory accumulator of
  (source, ticker, observed_at, magnitude, realized_target) pairs with
  rolling Rank IC / IC IR statistics per source.
- `autofit_weights`: Bayesian-shrinkage blend of prior weights and
  measured IC IR.

Intentionally no DB layer yet. A companion backfill job (separate
follow-up) will populate the tracker from historical festina_shadow_
positions joined to realized forward returns. Stretch goal: persist
tracker state to a `festina_source_stats` table on each update.
"""

from __future__ import annotations

import logging
import math
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SourceObservation:
    """One (source, ticker, observed_at, magnitude, realized_target) tuple.

    `realized_target` is the held-out ground truth — by convention a
    90-day excess-return vs SPY computed at T+90 after `observed_at`.
    Callers are responsible for computing the target correctly;
    windowing is a backfill concern, not the tracker's.
    """

    source: str
    ticker: str
    observed_at: datetime
    magnitude: float
    realized_target: float


@dataclass(frozen=True)
class SourceStats:
    """Aggregated performance statistics for one source."""

    source: str
    n_observations: int
    mean_ic: float
    std_ic: float
    ic_ir: float  # mean / (std or 1.0 if sigma=0) — capped at 0 when negative
    n_periods: int  # number of distinct observed_at dates contributing


class FestinaSourcePerformanceTracker:
    """Accumulate per-source (magnitude, realized_target) pairs; compute IC.

    Usage:

        tracker = FestinaSourcePerformanceTracker()
        for obs in historical_observations:
            tracker.add(obs)
        stats = tracker.stats()
        weights = autofit_weights(stats, prior=DEFAULT_WEIGHTS)

    Rank IC is computed per (source, observed_at) cohort by pearson-
    correlating the cross-sectional rank of source magnitudes with the
    rank of realized targets. IC IR is mean(IC) / std(IC) across periods.
    Negative IC IR is clipped to 0 in the weight formula (a persistently-
    wrong source gets zero weight, not negative weight that would flip
    the signal).
    """

    def __init__(self) -> None:
        # {source: {observed_at: [(ticker, magnitude, target), ...]}}
        self._by_source_period: dict[str, dict[datetime, list[tuple[str, float, float]]]] = (
            defaultdict(lambda: defaultdict(list))
        )

    def add(self, obs: SourceObservation) -> None:
        self._by_source_period[obs.source][obs.observed_at].append(
            (obs.ticker, obs.magnitude, obs.realized_target)
        )

    def add_many(self, observations) -> None:
        for obs in observations:
            self.add(obs)

    def n_observations(self, source: str) -> int:
        return sum(len(rows) for rows in self._by_source_period.get(source, {}).values())

    def stats(self, source: str | None = None) -> dict[str, SourceStats]:
        """Return per-source aggregated stats.

        If `source` is given, returns a single-entry dict for that
        source (empty if no data). If None, returns stats for every
        source that has any observations.
        """
        targets = [source] if source else list(self._by_source_period)
        result: dict[str, SourceStats] = {}
        for src in targets:
            by_period = self._by_source_period.get(src, {})
            if not by_period:
                continue
            period_ics: list[float] = []
            for _period, rows in by_period.items():
                if len(rows) < 2:
                    # Cross-sectional rank IC needs at least 2 tickers in the
                    # cohort. Single-ticker periods contribute no information.
                    continue
                mags = [r[1] for r in rows]
                tgts = [r[2] for r in rows]
                ic = _rank_correlation(mags, tgts)
                if ic is not None:
                    period_ics.append(ic)
            if not period_ics:
                continue
            mean_ic = statistics.fmean(period_ics)
            # Sample std (Bessel-corrected: divides by N-1). Population std
            # `pstdev` biases IR up ~1.41x at N=2 and ~5% at N=10, which would
            # over-weight low-observation sources in autofit. `stdev` needs
            # n>=2; fall back to 0 at n=1 (handled by the epsilon branch below).
            std_ic = statistics.stdev(period_ics) if len(period_ics) >= 2 else 0.0
            # IR is mean / std. Near-zero variance (either floating-point noise
            # at ~1e-16 or a genuinely constant IC across periods) used to map
            # to a hard-coded ir=1.0, which treated a 0.3-IC source and a
            # 0.001-IC source identically. Fall back to `mean_ic` itself so
            # relative ranking survives: constant-IC sources rank in proportion
            # to their mean, clipped to 0 for persistently-wrong sources.
            std_threshold = max(1e-9, abs(mean_ic) * 1e-6)
            if std_ic > std_threshold:
                ir = mean_ic / std_ic
            else:
                # Near-zero variance: IR would divide by ~0. Use mean_ic
                # as the signal proxy so ordering survives (0.3 beats 0.03).
                ir = mean_ic
            # Cap negative IR to 0. Applies to both branches: a
            # persistently-wrong source should get zero weight, not a
            # negative weight that flips the signal into a contrarian bet.
            if mean_ic < 0:
                ir = 0.0
            result[src] = SourceStats(
                source=src,
                n_observations=sum(len(rows) for rows in by_period.values()),
                mean_ic=mean_ic,
                std_ic=std_ic,
                ic_ir=ir,
                n_periods=len(period_ics),
            )
        return result


def autofit_weights(
    stats: dict[str, SourceStats],
    prior: dict[str, float],
    *,
    min_periods: int = 52,
    shrinkage: float = 0.3,
) -> dict[str, float]:
    """Bayesian-shrinkage blend of prior weights and measured IC IR.

    Rule from `docs/festina/weight-tuning-methodology.md`:

        - If n_periods < min_periods, bias toward prior with
          shrinkage-weighted blend. The shrinkage ramps linearly with
          observation count so a source with 26 weeks of data is
          weighted 50/50 and one with 0 weeks is 100% prior.
        - If n_periods >= min_periods, use the measured IC IR directly.
        - Clip negative IR to 0 before normalization so a persistently-
          wrong source gets zero weight (not a negative weight that
          would flip the signal's sign as an implicit contrarian bet).
        - Return dict normalized to sum to 1.0 across all prior sources.
          Sources missing from `stats` fall back to the prior entirely.

    Args:
        stats: Per-source stats from `FestinaSourcePerformanceTracker.stats()`.
        prior: Hand-picked fallback weights (usually DEFAULT_WEIGHTS).
        min_periods: Observation count at which measured IR fully
            replaces the prior. Default 52 (~1 year of weekly runs).
        shrinkage: Ceiling on the prior's share when
            n_periods < min_periods. Default 0.3 — even with zero data,
            the measured-portion blend cap is 30%.

    Returns:
        dict {source: weight}, summing to 1.0. Keys exactly match
        `prior.keys()`.
    """
    if not prior:
        raise ValueError("prior must not be empty")
    if min_periods < 1:
        raise ValueError(f"min_periods must be >= 1, got {min_periods}")
    if not 0.0 <= shrinkage <= 1.0:
        raise ValueError(f"shrinkage must be in [0, 1], got {shrinkage}")

    posterior: dict[str, float] = {}
    for source, prior_weight in prior.items():
        s = stats.get(source)
        if s is None:
            posterior[source] = prior_weight
            continue
        measured_ir = max(0.0, s.ic_ir)
        if s.n_periods < min_periods:
            # Linear ramp: at 0 periods, blend = shrinkage (mostly prior).
            # At min_periods, blend = 0 (fully measured).
            effective_shrinkage = shrinkage * (1.0 - s.n_periods / min_periods)
            posterior[source] = (
                effective_shrinkage * prior_weight + (1.0 - effective_shrinkage) * measured_ir
            )
        else:
            posterior[source] = measured_ir

    # Normalize. If every source collapsed to 0 (catastrophic: all IRs
    # negative and no prior mass), fall back to the prior to avoid
    # dividing by zero. Log a warning so the operator sees it.
    total = sum(posterior.values())
    if total <= 0:
        logger.warning(
            "autofit produced all-zero posterior (all sources measured negative IR); "
            "falling back to prior"
        )
        prior_total = sum(prior.values())
        return {k: v / prior_total for k, v in prior.items()}
    return {k: v / total for k, v in posterior.items()}


def _rank_correlation(a: list[float], b: list[float]) -> float | None:
    """Spearman rank correlation of two equal-length sequences.

    Returns None if inputs are degenerate (n<2, all-equal ranks).
    Pure-Python to avoid a scipy dependency at the Festina layer.
    """
    if len(a) != len(b):
        raise ValueError(f"length mismatch: {len(a)} vs {len(b)}")
    if len(a) < 2:
        return None
    ranks_a = _average_ranks(a)
    ranks_b = _average_ranks(b)
    mean_a = statistics.fmean(ranks_a)
    mean_b = statistics.fmean(ranks_b)
    cov = sum((x - mean_a) * (y - mean_b) for x, y in zip(ranks_a, ranks_b, strict=True))
    var_a = sum((x - mean_a) ** 2 for x in ranks_a)
    var_b = sum((y - mean_b) ** 2 for y in ranks_b)
    denom = math.sqrt(var_a * var_b)
    if denom == 0:
        return None
    return cov / denom


def _average_ranks(xs: list[float]) -> list[float]:
    """Mean-rank-on-ties ranking so IC is tie-robust (1.5 instead of 2/2)."""
    indexed = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(indexed):
        j = i
        while j + 1 < len(indexed) and xs[indexed[j + 1]] == xs[indexed[i]]:
            j += 1
        mean_rank = (i + j) / 2 + 1  # +1 so ranks are 1-indexed
        for k in range(i, j + 1):
            ranks[indexed[k]] = mean_rank
        i = j + 1
    return ranks
