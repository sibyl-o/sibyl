"""Multi-horizon prediction alignment scoring.

Given a per-horizon rank dict (output of ``HorizonEnsemble.predict_all``),
classify the *shape* of the prediction across horizons. This is the
analysis layer Festina + the conviction composite consume in Phase 2C:
when 1-week and 52-week heads disagree, the position is qualitatively
different from when they agree.

The MU thesis (operator request 2026-05-24): 52-week lead-time on HBM3e
parts means revenue is locked in 52w out, but in any given week the
short-horizon momentum head may say SELL. The system needs a way to
score:

  - 1w  rank = 0.30 (sell)
  - 4w  rank = 0.40 (mildly bearish)
  - 13w rank = 0.65 (mildly bullish)
  - 52w rank = 0.85 (strong buy)

That shape (monotonically increasing across horizons, long-end strong)
is the MU pattern. The opposite (long-end weak, short-end strong)
is a momentum-fade trap.

Pure functions. No I/O, no model loading — that's `HorizonEnsemble`'s job.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

# ---------------------------------------------------------------------- presets


# Standard horizon preset matching the operator's mental model of the
# MU lead-time thesis. 1w / 4w / 13w / 52w in trading days.
HORIZON_PRESET_LEAD_TIME: tuple[int, ...] = (5, 21, 63, 252)

# Buy / sell rank cutoffs. Ranks are cross-sectional percentiles in [0, 1].
# 0.5 is exactly median (= no signal). 0.7 / 0.3 are deliberately
# conservative — most names cluster around 0.5 in any given week.
BUY_RANK_CUTOFF = 0.6
SELL_RANK_CUTOFF = 0.4


class AlignmentState(StrEnum):
    """Coarse classification of the per-horizon prediction shape."""

    ALIGNED_LONG = "aligned_long"
    """All horizons say BUY (rank > BUY_RANK_CUTOFF). Highest conviction."""

    ALIGNED_SHORT = "aligned_short"
    """All horizons say SELL (rank < SELL_RANK_CUTOFF). Highest short conviction."""

    LEAD_TIME_LONG = "lead_time_long"
    """Long-horizon BUY (52w > BUY), short-horizon weak (1w < 0.5).
    The MU pattern: revenue locked in but short-term ugly. Festina should
    WATCH or accumulate, not EXIT."""

    MOMENTUM_FADE = "momentum_fade"
    """Short-horizon BUY (1w > BUY), long-horizon weak (52w < 0.5).
    Inverse MU — short-term hot, fundamentals deteriorating. Festina
    should TRIM or EXIT, not chase."""

    MIXED = "mixed"
    """No clean signal. Default if no other class matches."""


@dataclass(frozen=True)
class HorizonAlignment:
    """Result of scoring a per-horizon prediction dict."""

    state: AlignmentState
    mean_rank: float
    monotonic_score: float
    """Spearman-like measure of monotonic shape: +1 = ranks strictly
    increase with horizon (lead-time long), -1 = strictly decrease
    (momentum fade), 0 = no monotonic relationship."""

    disagreement: float
    """Standard deviation of per-horizon ranks. ≥ 0; 0.15+ is meaningful
    disagreement (across a [0,1] domain)."""

    per_horizon_ranks: dict[int, float]


# ---------------------------------------------------------------------- core


def _validate_ranks(per_horizon: dict[int, float]) -> dict[int, float]:
    """Coerce inputs to a sane shape: int horizons, float ranks in [0,1]."""
    out: dict[int, float] = {}
    for h, r in per_horizon.items():
        try:
            hi = int(h)
            ri = float(r)
        except (TypeError, ValueError):
            continue
        if math.isnan(ri):
            continue
        out[hi] = max(0.0, min(1.0, ri))
    return out


def _stddev(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    mu = sum(values) / len(values)
    return math.sqrt(sum((v - mu) ** 2 for v in values) / len(values))


def _monotonic_score(per_horizon: dict[int, float]) -> float:
    """Spearman correlation between horizon (ordered ascending) and rank.

    +1 = strictly increasing with horizon, -1 = strictly decreasing.
    Uses Pearson-on-ranks since the horizons are already integers; pure
    Python, no scipy.
    """
    if len(per_horizon) < 2:
        return 0.0

    horizons_sorted = sorted(per_horizon.keys())
    xs = list(range(len(horizons_sorted)))
    ys = [per_horizon[h] for h in horizons_sorted]

    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    num = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    denom_x = math.sqrt(sum((x - mean_x) ** 2 for x in xs))
    denom_y = math.sqrt(sum((y - mean_y) ** 2 for y in ys))
    if denom_x == 0 or denom_y == 0:
        return 0.0
    return num / (denom_x * denom_y)


def _classify(
    per_horizon: dict[int, float],
    *,
    short_horizon: int | None = None,
    long_horizon: int | None = None,
) -> AlignmentState:
    """Map per-horizon ranks to one of five states."""
    if not per_horizon:
        return AlignmentState.MIXED

    horizons_sorted = sorted(per_horizon.keys())
    if short_horizon is None:
        short_horizon = horizons_sorted[0]
    if long_horizon is None:
        long_horizon = horizons_sorted[-1]

    ranks = list(per_horizon.values())
    all_buy = all(r > BUY_RANK_CUTOFF for r in ranks)
    all_sell = all(r < SELL_RANK_CUTOFF for r in ranks)
    if all_buy:
        return AlignmentState.ALIGNED_LONG
    if all_sell:
        return AlignmentState.ALIGNED_SHORT

    short_rank = per_horizon.get(short_horizon)
    long_rank = per_horizon.get(long_horizon)
    if short_rank is None or long_rank is None:
        return AlignmentState.MIXED

    if long_rank > BUY_RANK_CUTOFF and short_rank < 0.5:
        return AlignmentState.LEAD_TIME_LONG
    if short_rank > BUY_RANK_CUTOFF and long_rank < 0.5:
        return AlignmentState.MOMENTUM_FADE

    return AlignmentState.MIXED


def score_alignment(
    per_horizon: dict[int, float],
    *,
    short_horizon: int | None = None,
    long_horizon: int | None = None,
) -> HorizonAlignment:
    """Pure-function scorer: per-horizon rank dict → HorizonAlignment.

    Args:
        per_horizon: ``{horizon_days: rank}`` where rank is a
            cross-sectional percentile in [0, 1].
        short_horizon: which key is "short" for LEAD_TIME_LONG /
            MOMENTUM_FADE classification. Default = min(keys).
        long_horizon: which key is "long". Default = max(keys).
    """
    cleaned = _validate_ranks(per_horizon)
    state = _classify(cleaned, short_horizon=short_horizon, long_horizon=long_horizon)
    values = list(cleaned.values())
    mean_rank = sum(values) / len(values) if values else 0.5
    return HorizonAlignment(
        state=state,
        mean_rank=mean_rank,
        monotonic_score=_monotonic_score(cleaned),
        disagreement=_stddev(values),
        per_horizon_ranks=cleaned,
    )


def is_lead_time_pattern(alignment: HorizonAlignment) -> bool:
    """Convenience for Festina: the MU pattern qualifies for WATCH over EXIT."""
    return alignment.state == AlignmentState.LEAD_TIME_LONG and alignment.monotonic_score > 0.5
