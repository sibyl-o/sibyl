"""Phase-0 baseline + conditional-headroom gate.

UnconditionalBaseline: the no-conditional-skill reference — one (loc, c, nu) fit to
all training returns, the scale riding each sample's sigma_hat. conditional_headroom:
a MINIMAL conditional model (OLS of loc and log(c) on a few causal features) — if it
cannot beat the unconditional baseline's TAIL-weighted CRPS on a purged holdout, the
signal is information-theoretic-absent → Phase 1 (a neural head) will not help."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from sibyl.domains.crypto.models.distributional.calibration import (
    per_sample_tail_brier,
    tail_weighted_crps,
)
from sibyl.domains.crypto.models.distributional.returns_target import ReturnSamples
from sibyl.domains.crypto.models.distributional.studentt import _NU_MIN, fit_vol_scaled_t


def purged_split(
    n: int, *, embargo: int, holdout_frac: float = 0.3
) -> tuple[np.ndarray, np.ndarray]:
    cut = int(n * (1.0 - holdout_frac))
    train = np.arange(0, cut - embargo)  # drop `embargo` bars before the holdout
    holdout = np.arange(cut, n)
    return train, holdout


def _block_bootstrap_ci(
    paired: np.ndarray, *, block: int, n_boot: int = 2000, alpha: float = 0.05, seed: int = 0
) -> tuple[float, float]:
    """Circular-moving-block bootstrap CI for the MEAN of a paired series.

    `paired` = per-sample (base_brier - cond_brier); resampling BLOCKS of length >= the
    label horizon preserves the overlapping-label autocorrelation, so the CI reflects the
    true (much smaller) effective sample size — a point delta on overlapping h-bar labels
    massively understates its own variance. Returns (lo, hi) percentile CI on mean(paired).
    """
    x = paired[np.isfinite(paired)]
    m = x.size
    if m < 2:
        return (float("nan"), float("nan"))
    block = max(1, min(block, m))
    n_blocks = int(np.ceil(m / block))
    rng = np.random.default_rng(seed)
    means = np.empty(n_boot)
    for b in range(n_boot):
        starts = rng.integers(0, m, size=n_blocks)
        idx = (starts[:, None] + np.arange(block)[None, :]).ravel() % m  # circular blocks
        means[b] = x[idx[:m]].mean()
    lo, hi = np.percentile(means, [100 * alpha / 2, 100 * (1 - alpha / 2)])
    return (float(lo), float(hi))


class UnconditionalBaseline:
    def __init__(self) -> None:
        self.loc = 0.0
        self.c = 1.0
        self.nu = 6.0

    def fit(self, s: ReturnSamples) -> UnconditionalBaseline:
        self.loc, self.c, self.nu = fit_vol_scaled_t(s.y, s.sigma_hat)
        return self

    def params_for(self, sigma_hat: float) -> tuple[float, float, float]:
        return self.loc, self.c, self.nu


@dataclass(frozen=True)
class HeadroomResult:
    beats_baseline: bool
    baseline_tail_crps: float
    conditional_tail_crps: float
    delta: float
    delta_ci_lo: float
    delta_ci_hi: float


def _ols(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    xd = np.column_stack([np.ones(len(x)), x])
    beta, *_ = np.linalg.lstsq(xd, y, rcond=None)
    return np.asarray(beta)


def conditional_headroom(
    s: ReturnSamples,
    features: np.ndarray,
    *,
    embargo: int,
    tail_moneyness: tuple[float, ...],
    horizon_bars: int | None = None,
    bootstrap_seed: int = 0,
) -> HeadroomResult:
    # Leak guard: the embargo must purge at least the label horizon or overlapping
    # h-bar labels leak train→holdout (a false GO). embargo defaults to horizon_bars in
    # the runner; assert it when the caller passes the horizon explicitly.
    if horizon_bars is not None and embargo < horizon_bars:
        raise ValueError(f"embargo ({embargo}) must be >= horizon_bars ({horizon_bars})")
    tr, ho = purged_split(len(s.y), embargo=embargo)
    # unconditional baseline on train
    base = UnconditionalBaseline().fit(
        ReturnSamples(s.anchors[tr], s.y[tr], s.sigma_hat[tr], s.spot[tr])
    )
    base_params = [(base.loc, base.c, base.nu)] * len(ho)
    # minimal conditional model: loc = OLS(features); log(c) = OLS(features); nu fixed.
    b_loc = _ols(features[tr], s.y[tr])
    pred_loc = np.column_stack([np.ones(len(tr)), features[tr]]) @ b_loc
    resid_scale = np.log(np.abs(s.y[tr] - pred_loc) / s.sigma_hat[tr] + 1e-6)
    b_logc = _ols(features[tr], resid_scale)
    # DEBIAS the conditional scale: OLS on log(|resid|/sigma) absorbs the constant
    # E[log|T_nu|] (~ -0.6) into the intercept, so exp(.) shrinks the conditional scale
    # to ~0.5x — an unfair handicap that under-prices the tails and biases toward STOP.
    # Re-anchor so the conditional scale's TRAIN mean equals the baseline's (MLE, unbiased)
    # scale coefficient, removing the constant bias while keeping the feature-driven variation.
    raw_c_train = np.exp(np.column_stack([np.ones(len(tr)), features[tr]]) @ b_logc)
    mean_raw = float(np.mean(raw_c_train))
    scale_correction = (base.c / mean_raw) if mean_raw > 0 else 1.0

    def _pred(i):
        f = np.concatenate([[1.0], features[i]])
        loc = float(f @ b_loc)
        c = float(math.exp(f @ b_logc)) * scale_correction
        return (loc, max(c, 1e-4), max(base.nu, _NU_MIN))

    cond_params = [_pred(i) for i in ho]
    base_crps = tail_weighted_crps(s.y[ho], base_params, s.sigma_hat[ho], tail_moneyness)
    cond_crps = tail_weighted_crps(s.y[ho], cond_params, s.sigma_hat[ho], tail_moneyness)
    delta = base_crps - cond_crps  # >0 ⇒ conditional is better (lower Brier)
    # Paired per-sample deltas → block-bootstrap CI (block >= horizon to preserve the
    # overlapping-label autocorrelation). A GO requires the LOWER CI bound to clear 0,
    # not just the point estimate — a point delta on overlapping labels is nearly noise.
    paired = per_sample_tail_brier(s.y[ho], base_params, s.sigma_hat[ho], tail_moneyness) - (
        per_sample_tail_brier(s.y[ho], cond_params, s.sigma_hat[ho], tail_moneyness)
    )
    block = max(int(horizon_bars or embargo), 1)
    ci_lo, ci_hi = _block_bootstrap_ci(paired, block=block, seed=bootstrap_seed)
    return HeadroomResult(
        beats_baseline=bool(np.isfinite(ci_lo) and ci_lo > 0.0),
        baseline_tail_crps=base_crps,
        conditional_tail_crps=cond_crps,
        delta=delta,
        delta_ci_lo=ci_lo,
        delta_ci_hi=ci_hi,
    )
