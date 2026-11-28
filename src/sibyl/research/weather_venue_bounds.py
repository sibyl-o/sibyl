"""Bar v4's two lower bounds, on per-event net P&L in cents (ADR-026 Amendment 2026-10-19).

PURE: arrays in, numbers out. :mod:`sibyl.research.weather_venue_bar` builds the arrays.

THE TWO BOUNDS (§Multiplicity, δ, the look, and the floors). A θ passes only if BOTH are
strictly above δ = 0¢:

1. **The date-cluster bootstrap-t of the pooled per-event mean.** The resampling unit is
   the TARGET DATE: all of a date's events move together, because same-day weather moves
   nearby stations together. No code resampled by date before this (``bootstrap_indices``
   draws event indices); here the same seeded stream draws DATE indices. For θ k, date d
   has sum ``S_dk`` over ``n_d`` scored events, the pooled mean is
   ``m_k = Σ S_dk / Σ n_d``, and its cluster-robust standard error is the ratio
   estimator's linearisation ``se_k² = D/(D−1) · Σ_d (S_dk − m_k n_d)² / N²``. Each
   replicate draws D dates with replacement and recomputes both. The critical value is
   ``c = max(c_joint, z(1 − α/K_cum))``: ``c_joint`` is the 1 − α quantile of the
   max over the matrix's challengers of their studentized replicate means (the
   studentization and the zero-se rule are ``weather_paired_gate``'s), and the z floor
   keeps every registered trial counted, since the max sees only challengers with
   se > ``ZERO_SE_TOL``.
2. **The empirical-Bernstein range bound on date sums** (Maurer and Pontil 2009, Thm 4,
   rescaled to range R = 200¢). ``X_d = S_d / C`` with C the frozen registered city count,
   so ``X_d ∈ [−100, +100]`` whatever the dependence among a date's events.
   ``LB_EB = X̄ − √(2·V·L/n) − 7·R·L/(3·(n − 1))`` with ``L = ln(2/α′)``,
   ``α′ = α/K_cum``, V the sample variance (n − 1). The range term is charged whatever the
   sample shows, so a rare-trade favourite buyer that drew no loss cannot pass on it.

The range term is also the look's clock: the look fires at the first round whose range
term is at most the registered design Δ (:func:`dates_needed`).
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import NormalDist

import numpy as np

from sibyl.research.weather_paired_gate import (
    ZERO_SE_TOL,
    _quantile,
    _studentized,
    bootstrap_indices,
)
from sibyl.research.weather_venue_spec import VenuePnlGateSpec


def z_floor(alpha: float, k_cum: int) -> float:
    """``z`` at ``1 − α/K_cum``: the Bonferroni floor under the bootstrap-t's ``c``."""
    if k_cum < 1:
        raise ValueError(f"K_cum must be >= 1, got {k_cum}")
    return NormalDist().inv_cdf(1.0 - alpha / k_cum)


def log_term(alpha: float, k_cum: int) -> float:
    """``L = ln(2/α′)``, ``α′ = α/K_cum``."""
    if k_cum < 1:
        raise ValueError(f"K_cum must be >= 1, got {k_cum}")
    return math.log(2.0 / (alpha / k_cum))


def range_term_cents(n_dates: int, k_cum: int, spec: VenuePnlGateSpec) -> float | None:
    """The data-free range term ``7·R·L/(3·(n − 1))``; None below 2 dates."""
    if n_dates < 2:
        return None
    return 7.0 * spec.range_cents * log_term(spec.alpha, k_cum) / (3.0 * (n_dates - 1))


def dates_needed(design_delta_cents: float, k_cum: int, spec: VenuePnlGateSpec) -> int:
    """The first date count whose range term is at most ``design_delta_cents``.

    At the planning Δ = 20¢ this is 144 dates at K_cum = 11 and 146 at 12, the
    amendment's figures (§Multiplicity)."""
    if design_delta_cents <= 0:
        raise ValueError(f"design Δ must be > 0, got {design_delta_cents}")
    need = 7.0 * spec.range_cents * log_term(spec.alpha, k_cum) / (3.0 * design_delta_cents)
    n = math.ceil(need) + 1
    # Exact at the boundary: the smallest n with range_term(n) <= Δ.
    while n > 2 and (range_term_cents(n - 1, k_cum, spec) or math.inf) <= design_delta_cents:
        n -= 1
    while (range_term_cents(n, k_cum, spec) or math.inf) > design_delta_cents:
        n += 1
    return n


@dataclass(frozen=True)
class RangeBound:
    """The empirical-Bernstein bound on one θ's date sums."""

    n_dates: int
    xbar: float
    variance: float
    variance_term: float
    range_term: float
    lb: float


def eb_lower_bound(x: np.ndarray, k_cum: int, spec: VenuePnlGateSpec) -> RangeBound | None:
    """Maurer-Pontil's empirical-Bernstein lower bound on ``E[X_d]`` from the date values
    ``x`` (cents, each in [−R/2, R/2]); None below 2 dates. Raises if a value lies outside
    the range: the bound is valid only for a bounded variable, and a value outside it
    is a construction defect, never data."""
    n = int(x.shape[0])
    if n < 2:
        return None
    half = spec.range_cents / 2.0
    if not np.all(np.isfinite(x)) or float(np.max(np.abs(x))) > half + 1e-9:
        raise ValueError(f"a date value lies outside [-{half}, {half}]: the range bound is void")
    big_l = log_term(spec.alpha, k_cum)
    xbar = float(x.mean())
    var = float(x.var(ddof=1))
    var_term = math.sqrt(2.0 * var * big_l / n)
    rng = range_term_cents(n, k_cum, spec)
    assert rng is not None
    return RangeBound(n, xbar, var, var_term, rng, xbar - var_term - rng)


def lag1_autocorr(x: np.ndarray) -> float | None:
    """The lag-1 autocorrelation of the date values in date order:
    ``Σ (x_d − x̄)(x_{d+1} − x̄) / Σ (x_d − x̄)²``. None below 3 dates or at zero variance
    (unmeasurable: the cap then cannot be shown to hold)."""
    n = int(x.shape[0])
    if n < 3:
        return None
    dev = x - x.mean()
    den = float(np.dot(dev, dev))
    if den <= ZERO_SE_TOL:
        return None
    return float(np.dot(dev[:-1], dev[1:]) / den)


def cluster_se(sums: np.ndarray, sizes: np.ndarray) -> tuple[float, float]:
    """``(pooled mean, cluster-robust se)`` of one θ from its date sums and event counts."""
    d = int(sums.shape[0])
    total = float(sizes.sum())
    mean = float(sums.sum()) / total
    if d < 2:
        return mean, 0.0
    resid = sums - mean * sizes
    return mean, math.sqrt(d / (d - 1) * float(np.dot(resid, resid))) / total


def date_counts(idx: np.ndarray, n_dates: int) -> np.ndarray:
    """``n_boot x n_dates``: how many times each replicate drew each date."""
    counts = np.zeros((idx.shape[0], n_dates), dtype=np.float64)
    np.add.at(counts, (np.arange(idx.shape[0])[:, None], idx), 1.0)
    return counts


def _replicates(
    counts: np.ndarray, sums: np.ndarray, sizes: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Every replicate's pooled mean and cluster se for one θ (``n_boot`` each)."""
    d = sizes.shape[0]
    tot = counts @ sizes
    rep_mean = (counts @ sums) / tot
    resid = sums[None, :] - rep_mean[:, None] * sizes[None, :]
    q = (counts * resid * resid).sum(axis=1)
    rep_se = np.sqrt(d / (d - 1) * q) / tot
    return rep_mean, rep_se


@dataclass(frozen=True)
class ClusterBounds:
    """The date-cluster bootstrap-t over one matrix: per θ ``(mean, se, lb)``; ``lb`` is
    None for a θ with se <= ZERO_SE_TOL (it cannot pass)."""

    means: dict[str, float]
    ses: dict[str, float]
    lbs: dict[str, float | None]
    crit: dict[str, float]
    c_joint: float | None
    z: float
    n_live: int


def date_set_sha256(dates: Sequence[str]) -> str:
    return hashlib.sha256("\n".join(sorted(dates)).encode()).hexdigest()


def cluster_seed(
    matrix_tag: str, look_at: str, dates: Sequence[str], spec: VenuePnlGateSpec
) -> int:
    """The look's ONE seed, from the matrix, the look, its date set and the spec, never from
    a θ, so every θ of a matrix is judged on the same resample."""
    text = f"{matrix_tag}|{look_at}|{date_set_sha256(dates)}|{spec.digest()}"
    return int(hashlib.sha256(text.encode()).hexdigest()[:16], 16)


def cluster_bootstrap_bounds(
    sums: dict[str, np.ndarray],
    sizes: np.ndarray,
    idx: np.ndarray,
    *,
    joint: Sequence[str],
    alpha: float,
    k_cum: int,
) -> ClusterBounds:
    """The date-cluster bootstrap-t bound of every θ in ``sums`` on ONE resample ``idx``
    (``n_boot x n_dates`` date indices).

    ``joint`` names the challengers whose studentized replicates enter the max; a θ with
    se <= ``ZERO_SE_TOL`` is left out of it and gets no bound. Every θ NOT in ``joint``
    (a control) is judged on its own studentized replicates. Either way
    ``c = max(c_quantile, z(1 − α/K_cum))``, and ``lb = mean − c·se``."""
    n_dates = int(sizes.shape[0])
    z = z_floor(alpha, k_cum)
    counts = date_counts(idx, n_dates)
    means: dict[str, float] = {}
    ses: dict[str, float] = {}
    tstars: dict[str, np.ndarray] = {}
    for name, s in sums.items():
        m, se = cluster_se(s, sizes)
        means[name], ses[name] = m, se
        if se > ZERO_SE_TOL and idx.shape[0] > 0:
            rep_mean, rep_se = _replicates(counts, s, sizes)
            tstars[name] = _studentized(rep_mean, rep_se, m)
    live = [n for n in joint if n in tstars]
    c_joint: float | None = None
    if live:
        tmax = np.max(np.stack([tstars[n] for n in live], axis=1), axis=1)
        c_joint = max(_quantile(tmax, 1.0 - alpha), 0.0)
    lbs: dict[str, float | None] = {}
    crit: dict[str, float] = {}
    joint_set = set(joint)
    for name in sums:
        if name not in tstars:
            lbs[name] = None
            continue
        if name in joint_set:
            assert c_joint is not None
            c = max(c_joint, z)
        else:
            c = max(_quantile(tstars[name], 1.0 - alpha), 0.0, z)
        crit[name] = c
        lbs[name] = means[name] - c * ses[name]
    return ClusterBounds(means, ses, lbs, crit, c_joint, z, len(live))


def seeded_date_indices(seed: int, n_dates: int, n_boot: int) -> np.ndarray:
    """The production resample: ``weather_paired_gate.bootstrap_indices`` on DATE indices,
    so a re-run reproduces the bound exactly."""
    return bootstrap_indices(seed, n_dates, n_boot)


@dataclass(frozen=True)
class Clustering:
    """The run's reported clustering for one θ: the design effect of the date clusters,
    the effective sample size, and the implied within-date correlation."""

    design_effect: float | None
    n_effective: float | None
    within_date_corr: float | None


def clustering(gains: np.ndarray, sums: np.ndarray, sizes: np.ndarray) -> Clustering:
    """``deff = se_cluster² / se_iid²``, ``n_eff = N / deff`` and the within-date
    correlation ``(deff − 1)/(n̄_w − 1)`` with ``n̄_w = Σ n_d² / N`` (the size-weighted
    mean cluster size). None where a denominator is zero."""
    n = int(gains.shape[0])
    if n < 2:
        return Clustering(None, None, None)
    se_iid = float(gains.std(ddof=1)) / math.sqrt(n)
    _, se_cl = cluster_se(sums, sizes)
    if se_iid <= ZERO_SE_TOL:
        return Clustering(None, None, None)
    deff = (se_cl / se_iid) ** 2
    n_eff = n / deff if deff > 0 else None
    nbar_w = float(np.dot(sizes, sizes)) / float(sizes.sum())
    rho = (deff - 1.0) / (nbar_w - 1.0) if nbar_w > 1.0 else None
    return Clustering(deff, n_eff, rho)
