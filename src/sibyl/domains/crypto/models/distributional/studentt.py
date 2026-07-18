"""Vol-scaled Student-t forward-return model math (candidate_4).

r ~ loc + c*sigma_hat*T(nu): a Student-t over the forward log-return whose scale is
the (per-sample) volatility estimate sigma_hat times a fitted coefficient c. Heavy
(algebraic) tails via nu handle the 13-45% far-tail brackets that a Gaussian cannot.
p_above(K) = P(price_{t+h} > K) = survival at log(K/spot). Reused by Phase 1's head.
"""

from __future__ import annotations

from typing import cast

import numpy as np
from scipy import optimize
from scipy.stats import t as _student_t

_NU_MIN = 2.05  # finite variance; keeps tails heavy but the mean/var defined


def p_above(loc: float, c: float, nu: float, sigma_hat: float, log_moneyness: float) -> float:
    scale = c * sigma_hat
    if scale <= 0.0:
        return float("nan")
    z = (log_moneyness - loc) / scale
    return float(_student_t.sf(z, nu))


def nll(returns: np.ndarray, sigma_hat: np.ndarray, loc: float, c: float, nu: float) -> float:
    scale = c * sigma_hat
    if c <= 0.0 or nu <= 2.0 or np.any(scale <= 0.0):
        return float("inf")
    z = (returns - loc) / scale
    logpdf = _student_t.logpdf(z, nu) - np.log(scale)
    return float(-np.mean(logpdf))


def fit_vol_scaled_t(returns: np.ndarray, sigma_hat: np.ndarray) -> tuple[float, float, float]:
    returns = np.asarray(returns, float)
    sigma_hat = np.asarray(sigma_hat, float)
    finite = np.isfinite(returns) & np.isfinite(sigma_hat) & (sigma_hat > 0)
    returns, sigma_hat = returns[finite], sigma_hat[finite]
    if returns.size < 10:
        raise ValueError("fit_vol_scaled_t needs >=10 finite samples")

    # Parameterize c=exp(logc) (>0), nu=_NU_MIN+softplus(raw) (>2) for unconstrained opt.
    def _unpack(theta):
        loc, logc, raw_nu = theta
        c = float(np.exp(logc))
        nu = _NU_MIN + float(np.log1p(np.exp(-abs(raw_nu))) + max(raw_nu, 0.0))  # softplus
        return loc, c, nu

    def _obj(theta):
        loc, c, nu = _unpack(theta)
        return nll(returns, sigma_hat, loc, c, nu)

    # init: loc=median return, c=1 (scale≈sigma_hat), nu≈6
    theta0 = np.array([float(np.median(returns)), 0.0, 6.0])
    res = optimize.minimize(
        _obj,
        theta0,
        method="Nelder-Mead",
        options={"xatol": 1e-6, "fatol": 1e-8, "maxiter": 2000},
    )
    return cast(
        tuple[float, float, float], _unpack(res.x)
    )  # res.x is Any from scipy, but _unpack returns tuple[float, float, float]
