"""Cross-cohort statistics shared across the Festina layer.

`rank_correlation` and `average_ranks` were previously private to
`autofit.py`. They're now consumed by the composite-IC backtest too, so
they live in their own tiny module with the public name (no leading
underscore). Pure-Python by design — pulling scipy into the Festina
layer would be a much larger dependency commitment.
"""

from __future__ import annotations

import math
import statistics


def rank_correlation(a: list[float], b: list[float]) -> float | None:
    """Spearman rank correlation of two equal-length sequences.

    Returns None if inputs are degenerate (n<2, all-equal ranks).
    Tie-robust via mean-rank-on-ties (`average_ranks`).
    """
    if len(a) != len(b):
        raise ValueError(f"length mismatch: {len(a)} vs {len(b)}")
    if len(a) < 2:
        return None
    ranks_a = average_ranks(a)
    ranks_b = average_ranks(b)
    mean_a = statistics.fmean(ranks_a)
    mean_b = statistics.fmean(ranks_b)
    cov = sum((x - mean_a) * (y - mean_b) for x, y in zip(ranks_a, ranks_b, strict=True))
    var_a = sum((x - mean_a) ** 2 for x in ranks_a)
    var_b = sum((y - mean_b) ** 2 for y in ranks_b)
    denom = math.sqrt(var_a * var_b)
    if denom == 0:
        return None
    return cov / denom


def average_ranks(xs: list[float]) -> list[float]:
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
