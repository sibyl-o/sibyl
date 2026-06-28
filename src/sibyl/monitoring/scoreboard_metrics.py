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
    "ranked_probability_score",
    "top1_hit",
    "bootstrap_mean_ci",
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


# ── Scalar-bracket (crypto/weather) event-level scoring (ADR-021 PR-3) ──────
#
# A scalar-bracket EVENT (e.g. "BTC price at 1pm") is a mutually-exclusive,
# ORDERED partition of brackets: exactly one settles YES. Per-bracket binary
# Brier is MISLEADING here (panel review 2026-06-28): most brackets settle NO so
# a "predict ~0 everywhere" model scores a deceptively low Brier with zero skill,
# it gives no ordinal credit (a near-miss scores the same as a far-miss), and
# per-bracket bootstrap CIs are falsely tight (rows within an event are NOT
# independent — they sum to ~1). The proper score for an ordered partition is the
# Ranked Probability Score (RPS, Epstein 1969 — discrete CRPS), computed PER
# EVENT, so N = #events and the CI is honest. Per-bracket Brier/ECE survive only
# as a calibration DIAGNOSTIC, never the headline.


def ranked_probability_score(probs_ordered: np.ndarray, realized_idx: int) -> float | None:
    """Normalized Ranked Probability Score for one ordered-bracket event.

    ``probs_ordered`` is the model's probability for each bracket, in ASCENDING
    price order (``less`` tail first … ``greater`` tail last). ``realized_idx`` is
    the 0-based index of the bracket that actually settled YES.

    RPS = (1 / (M-1)) · Σ_{k=0}^{M-2} (CDF_pred(k) − CDF_obs(k))²  where CDF_obs
    steps from 0 to 1 at ``realized_idx``. Bounded ``[0, 1]``, **lower is better**
    (0 = all mass on the realized bracket). It rewards putting probability mass
    NEAR the realized bracket — a forecast 1 bracket off scores far better than
    one 10 brackets off, which per-bracket Brier cannot see.

    The probabilities are normalized to sum to 1 defensively (the caller should
    pre-normalize + gate, but a partition with Σp slightly off rounding must not
    silently corrupt the score). Returns ``None`` on a degenerate event: fewer
    than 2 brackets (no ordinal information), a non-finite / non-positive mass, or
    a ``realized_idx`` out of range.
    """
    p = np.asarray(probs_ordered, dtype=float)
    m = p.size
    if m < 2 or realized_idx < 0 or realized_idx >= m:
        return None
    total = p.sum()
    if not np.isfinite(total) or total <= 0:
        return None
    p = p / total
    cdf_pred = np.cumsum(p)
    cdf_obs = (np.arange(m) >= realized_idx).astype(float)
    # The k=M-1 term is always (1-1)²=0 after normalization; sum the first M-1.
    return float(np.sum((cdf_pred[:-1] - cdf_obs[:-1]) ** 2) / (m - 1))


def top1_hit(probs_ordered: np.ndarray, realized_idx: int) -> float | None:
    """1.0 if the argmax-probability bracket is the one that settled, else 0.0.

    The honest directional-skill metric for a scalar partition (cross-bracket
    rank-IC is degenerate — most outcomes are 0 and the 1s scatter across price
    regions). MUST be read against its base-rate baseline ``1/M`` (a uniform/
    no-skill forecast hits 1/M of the time), so the scoreboard reports the mean
    baseline alongside. Returns ``None`` on a degenerate event (M < 2 or
    out-of-range ``realized_idx``).
    """
    p = np.asarray(probs_ordered, dtype=float)
    m = p.size
    if m < 2 or realized_idx < 0 or realized_idx >= m:
        return None
    return 1.0 if int(np.argmax(p)) == realized_idx else 0.0


def bootstrap_mean_ci(
    values: np.ndarray,
    *,
    bootstrap_n: int = DEFAULT_BOOTSTRAP_N,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
    confidence: float = DEFAULT_CONFIDENCE,
) -> tuple[float | None, float | None]:
    """Bootstrap CI on the MEAN of per-event scores (e.g. per-event RPS).

    Resamples the event-level score vector with replacement ``bootstrap_n`` times
    and takes the ``confidence`` percentile interval of the resampled means. The
    resampling unit is the EVENT (panel order: bracket rows within an event are
    not independent, so CIs must bootstrap over events, never bracket rows).
    Deterministic via ``seed``. ``< 2`` finite values → ``(None, None)``.
    """
    v = np.asarray(values, dtype=float)
    v = v[np.isfinite(v)]
    n = v.size
    if n < 2:
        return None, None
    rng = np.random.RandomState(seed)
    means = np.array([v[rng.randint(0, n, size=n)].mean() for _ in range(bootstrap_n)])
    alpha = 1 - confidence
    return (
        float(np.percentile(means, 100 * alpha / 2)),
        float(np.percentile(means, 100 * (1 - alpha / 2))),
    )
