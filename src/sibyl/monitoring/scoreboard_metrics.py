"""Shared scoring primitives for the ADR-021 measurement scoreboard.

Promotes the bootstrap-CI + reliability-diagram machinery that was previously
NFL-namespaced (``domains/nfl/calibration_benchmark.py``) up to the monitoring
layer so the cross-domain :mod:`sibyl.monitoring.scoreboard` can reuse it
without a backwards ``monitoring -> domains/nfl`` import. ``calibration_benchmark``
now *delegates* to these functions (single source of truth — the spec's
"reuse, don't re-implement").

Why a new module and not ``monitoring/metrics.py``: that name is already the
Prometheus ``/metrics`` exposition module (a different concern — gauges scraped
by Prometheus). These are pure numeric helpers for the scoreboard, kept apart.

All functions are pure, NumPy-only (no scipy — the festina layer made the same
"don't pull scipy in for a Spearman" call), and the bootstrap ``n`` / ``seed`` /
``confidence`` are caller-supplied so the scoreboard can drive them from config
(the old code hard-coded ``RandomState(42)`` / ``bootstrap_n=1000``). Defaults
reproduce the historical NFL behaviour exactly so the delegation is
byte-identical.

Reuses ``brier_score`` / ``expected_calibration_error`` from
``learning/calibration_metrics.py`` (re-exported here for one import site).
"""

from __future__ import annotations

from collections.abc import Callable

import numpy as np

from sibyl.learning.calibration_metrics import brier_score, expected_calibration_error

__all__ = [
    "brier_score",
    "expected_calibration_error",
    "log_loss",
    "reliability_diagram_data",
    "bootstrap_metric_ci",
    "bootstrap_brier_ci",
    "rank_ic",
    "bootstrap_rank_ic_ci",
    "DEFAULT_BOOTSTRAP_N",
    "DEFAULT_BOOTSTRAP_SEED",
    "DEFAULT_CONFIDENCE",
]

# Historical NFL defaults (calibration_benchmark.BenchmarkConfig) — preserved so
# the promoted helpers are a drop-in for the old fixed RandomState(42)/n=1000.
DEFAULT_BOOTSTRAP_N = 1000
DEFAULT_BOOTSTRAP_SEED = 42
DEFAULT_CONFIDENCE = 0.95


def log_loss(y_true: np.ndarray, y_prob: np.ndarray, *, eps: float = 1e-7) -> float:
    """Binary log-loss (cross-entropy), clipped to avoid ``log(0)``.

    Lower is better. ``eps`` clips probabilities into ``[eps, 1-eps]`` so a
    confident-and-correct 0/1 prediction yields a small finite loss rather than
    ``inf``. Empty input → ``0.0`` (matches the NFL convention).
    """
    yt = np.asarray(y_true, dtype=float)
    yp = np.asarray(y_prob, dtype=float)
    if yt.size == 0:
        return 0.0
    clipped = np.clip(yp, eps, 1 - eps)
    loss = -(yt * np.log(clipped) + (1 - yt) * np.log(1 - clipped))
    return float(np.mean(loss))


def reliability_diagram_data(
    y_true: np.ndarray,
    y_prob: np.ndarray,
    *,
    n_bins: int = 10,
) -> list[tuple[float, float, int]]:
    """Bin predictions and return per-bin ``(mean_pred, mean_actual, count)``.

    Only non-empty bins are returned. The last bin is closed on the right so a
    prediction of exactly ``1.0`` lands in it. Mirrors the historical NFL
    ``reliability_diagram_data`` exactly.
    """
    yt = np.asarray(y_true, dtype=float)
    yp = np.asarray(y_prob, dtype=float)
    boundaries = np.linspace(0, 1, n_bins + 1)
    bins: list[tuple[float, float, int]] = []
    for i in range(n_bins):
        lo, hi = boundaries[i], boundaries[i + 1]
        if i == n_bins - 1:
            mask = (yp >= lo) & (yp <= hi)
        else:
            mask = (yp >= lo) & (yp < hi)
        count = int(mask.sum())
        if count > 0:
            bins.append((float(yp[mask].mean()), float(yt[mask].mean()), count))
    return bins


def bootstrap_metric_ci(
    y_true: np.ndarray,
    y_prob: np.ndarray,
    metric: Callable[[np.ndarray, np.ndarray], float | None],
    *,
    bootstrap_n: int = DEFAULT_BOOTSTRAP_N,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
    confidence: float = DEFAULT_CONFIDENCE,
) -> tuple[float | None, float | None]:
    """Non-parametric paired bootstrap CI for an arbitrary ``metric``.

    Resamples ``(y_true, y_prob)`` index-paired (so the prediction↔outcome
    correspondence is preserved) ``bootstrap_n`` times and takes the
    ``confidence`` percentile interval of the metric. ``metric`` may return
    ``None`` on a degenerate resample (e.g. a rank IC with all-equal ranks);
    those draws are dropped. Returns ``(None, None)`` when fewer than 2 valid
    draws survive (the CI is undefined). Empty input → ``(None, None)``.

    The ``seed`` makes the interval reproducible — a measurement instrument's
    CI must be deterministic so "the new model's CI clears the incumbent's" is a
    decidable test, not a coin flip.
    """
    yt = np.asarray(y_true, dtype=float)
    yp = np.asarray(y_prob, dtype=float)
    n = yt.size
    if n == 0:
        return None, None
    rng = np.random.RandomState(seed)
    draws: list[float] = []
    for _ in range(bootstrap_n):
        idx = rng.randint(0, n, size=n)
        val = metric(yt[idx], yp[idx])
        if val is not None and np.isfinite(val):
            draws.append(float(val))
    if len(draws) < 2:
        return None, None
    alpha = 1 - confidence
    arr = np.asarray(draws, dtype=float)
    return (
        float(np.percentile(arr, 100 * alpha / 2)),
        float(np.percentile(arr, 100 * (1 - alpha / 2))),
    )


def bootstrap_brier_ci(
    y_true: np.ndarray,
    y_prob: np.ndarray,
    *,
    bootstrap_n: int = DEFAULT_BOOTSTRAP_N,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
    confidence: float = DEFAULT_CONFIDENCE,
) -> tuple[float, float]:
    """Bootstrap CI on the Brier score.

    Returns ``(0.0, 0.0)`` for empty input (the historical NFL convention — a
    Brier of 0 with a zero-width CI). For non-empty input the Brier is always
    finite so the generic ``(None, None)`` degenerate path never triggers; we
    coerce to ``0.0`` defensively to keep the float return type.
    """
    yt = np.asarray(y_true, dtype=float)
    if yt.size == 0:
        return 0.0, 0.0
    lo, hi = bootstrap_metric_ci(
        yt,
        np.asarray(y_prob, dtype=float),
        lambda t, p: brier_score(t, p),
        bootstrap_n=bootstrap_n,
        seed=seed,
        confidence=confidence,
    )
    return (lo if lo is not None else 0.0, hi if hi is not None else 0.0)


def _average_ranks(xs: np.ndarray) -> np.ndarray:
    """Mean-rank-on-ties ranking (1-indexed), matching festina ``average_ranks``.

    Ties get the average of the ranks they span (1.5 for two-way), so the rank
    IC is tie-robust — important here because binary outcomes are 50/50 ties.
    """
    n = xs.size
    order = np.argsort(xs, kind="mergesort")
    ranks = np.empty(n, dtype=float)
    sorted_xs = xs[order]
    i = 0
    while i < n:
        j = i
        while j + 1 < n and sorted_xs[j + 1] == sorted_xs[i]:
            j += 1
        ranks[order[i : j + 1]] = (i + j) / 2.0 + 1.0
        i = j + 1
    return ranks


def rank_ic(y_prob: np.ndarray, y_true: np.ndarray) -> float | None:
    """Spearman rank IC between a forecast and a (binary or continuous) outcome.

    For a binary domain this is the genuine signal IC: the rank correlation
    between the model's P(YES) and the realized 0/1 outcome over the settled
    cohort — higher is better, in ``[-1, 1]``, the same orientation as the
    equities composite Rank IC. Returns ``None`` on a degenerate input (n < 2,
    or either side all-tied → zero variance), mirroring festina
    ``rank_correlation``.
    """
    a = np.asarray(y_prob, dtype=float)
    b = np.asarray(y_true, dtype=float)
    if a.size != b.size:
        raise ValueError(f"length mismatch: {a.size} vs {b.size}")
    if a.size < 2:
        return None
    ra = _average_ranks(a)
    rb = _average_ranks(b)
    if ra.std() == 0 or rb.std() == 0:
        return None
    return float(np.corrcoef(ra, rb)[0, 1])


def bootstrap_rank_ic_ci(
    y_prob: np.ndarray,
    y_true: np.ndarray,
    *,
    bootstrap_n: int = DEFAULT_BOOTSTRAP_N,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
    confidence: float = DEFAULT_CONFIDENCE,
) -> tuple[float | None, float | None]:
    """Bootstrap CI on the rank IC (note arg order: ``y_prob`` first)."""
    return bootstrap_metric_ci(
        np.asarray(y_true, dtype=float),
        np.asarray(y_prob, dtype=float),
        lambda t, p: rank_ic(p, t),  # metric receives (y_true_sample, y_prob_sample)
        bootstrap_n=bootstrap_n,
        seed=seed,
        confidence=confidence,
    )
