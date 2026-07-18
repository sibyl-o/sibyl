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

from sibyl.domains.crypto.models.distributional.calibration import tail_weighted_crps
from sibyl.domains.crypto.models.distributional.returns_target import ReturnSamples
from sibyl.domains.crypto.models.distributional.studentt import _NU_MIN, fit_vol_scaled_t


def purged_split(
    n: int, *, embargo: int, holdout_frac: float = 0.3
) -> tuple[np.ndarray, np.ndarray]:
    cut = int(n * (1.0 - holdout_frac))
    train = np.arange(0, cut - embargo)  # drop `embargo` bars before the holdout
    holdout = np.arange(cut, n)
    return train, holdout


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


def _ols(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    xd = np.column_stack([np.ones(len(x)), x])
    beta, *_ = np.linalg.lstsq(xd, y, rcond=None)
    return np.asarray(beta)


def conditional_headroom(
    s: ReturnSamples, features: np.ndarray, *, embargo: int, tail_moneyness: tuple[float, ...]
) -> HeadroomResult:
    tr, ho = purged_split(len(s.y), embargo=embargo)
    # unconditional baseline on train
    base = UnconditionalBaseline().fit(
        ReturnSamples(s.anchors[tr], s.y[tr], s.sigma_hat[tr], s.spot[tr])
    )
    base_params = [(base.loc, base.c, base.nu)] * len(ho)
    base_crps = tail_weighted_crps(s.y[ho], base_params, s.sigma_hat[ho], tail_moneyness)
    # minimal conditional model: loc = OLS(features); log(c) = OLS(features); nu fixed.
    b_loc = _ols(features[tr], s.y[tr])
    pred_loc = np.column_stack([np.ones(len(tr)), features[tr]]) @ b_loc
    resid_scale = np.log(np.abs(s.y[tr] - pred_loc) / s.sigma_hat[tr] + 1e-6)
    b_logc = _ols(features[tr], resid_scale)

    def _pred(i):
        f = np.concatenate([[1.0], features[i]])
        loc = float(f @ b_loc)
        c = float(math.exp(f @ b_logc))
        return (loc, max(c, 1e-4), max(base.nu, _NU_MIN))

    cond_params = [_pred(i) for i in ho]
    cond_crps = tail_weighted_crps(s.y[ho], cond_params, s.sigma_hat[ho], tail_moneyness)
    delta = base_crps - cond_crps  # >0 ⇒ conditional is better (lower CRPS)
    return HeadroomResult(
        beats_baseline=bool(delta > 0.0 and np.isfinite(delta)),
        baseline_tail_crps=base_crps,
        conditional_tail_crps=cond_crps,
        delta=delta,
    )
