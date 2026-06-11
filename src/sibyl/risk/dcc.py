"""Engle (2002) DCC dynamic conditional correlation — pure NumPy/scipy.

Sibyl's CVaR stress floor (``CVaRGate.refit_stress_floor`` →
``StressScenarioGenerator``) builds its scenario correlation from a STATIC
Spearman matrix. A DCC model gives a TIME-VARYING conditional correlation that
captures assets co-moving more tightly under stress — strictly richer, and
monotone-safe for the floor (a higher joint co-movement can only raise CVaR,
which the gate takes as ``max(historical, floor)``). It composes orthogonally
with the t-copula tail-heaviness (ν): DCC = correlation *dynamics*, ν = joint
*tail* heaviness.

The canonical R DCC package (``rmgarch``) is absent from every Sibyl manifest,
so this is implemented WITHOUT R: STAGE 1 devol is EWMA (RiskMetrics — a
degenerate GARCH(1,1)); STAGE 2 is the DCC correlation recursion with the
``(a, b)`` parameters by quasi-MLE. Everything is NumPy/scipy and fully testable
off-gmk. Degenerate fits (too few obs, no estimable dynamics, non-PSD) return
``None`` so the caller falls back to the static Spearman matrix.
"""

from __future__ import annotations

import logging

import numpy as np

logger = logging.getLogger(__name__)

EWMA_LAMBDA = 0.94  # RiskMetrics daily decay
_MIN_OBS = 30  # minimum aligned return days
_AB_FLOOR = 0.02  # a+b below this ⇒ no estimable dynamics ⇒ degenerate
_EPS = 1e-12


def ewma_standardize(returns: np.ndarray, lam: float = EWMA_LAMBDA) -> np.ndarray:
    """Devol each column by its one-step-ahead EWMA volatility.

    Returns the standardized residuals ``z`` (same shape), approximately unit
    variance per column, which the DCC recursion needs. A zero-vol column
    (constant series) maps to zeros rather than inf/nan.
    """
    r = np.asarray(returns, dtype=float)
    n, d = r.shape
    z = np.zeros_like(r)
    for j in range(d):
        h = float(np.var(r[:, j]))  # seed conditional var with the sample var
        if not np.isfinite(h) or h <= 0:
            continue  # constant/degenerate column → leave z[:, j] = 0
        for t in range(n):
            sigma = np.sqrt(h)
            if sigma > 0:
                z[t, j] = r[t, j] / sigma
            # one-step-ahead update: h_{t+1} uses r_t
            h = (1.0 - lam) * r[t, j] ** 2 + lam * h
    return z


def _correlation_from_q(q: np.ndarray) -> np.ndarray:
    """Normalize a quasi-covariance Q into a correlation matrix (unit diagonal)."""
    d_inv = 1.0 / np.sqrt(np.clip(np.diag(q), _EPS, None))
    r = q * np.outer(d_inv, d_inv)
    r = 0.5 * (r + r.T)
    np.fill_diagonal(r, 1.0)
    return np.asarray(r, dtype=np.float64)


def _dcc_neg_loglik(params: np.ndarray, z: np.ndarray, qbar: np.ndarray) -> float:
    """Negative DCC quasi-log-likelihood (correlation part, Engle 2002)."""
    a, b = float(params[0]), float(params[1])
    if a < 0 or b < 0 or a + b >= 1.0:
        return 1e10
    n = z.shape[0]
    q = qbar.copy()
    total = 0.0
    for t in range(n):
        zt = z[t]
        r = _correlation_from_q(q)
        sign, logdet = np.linalg.slogdet(r)
        if sign <= 0 or not np.isfinite(logdet):
            return 1e10
        try:
            rinv = np.linalg.inv(r)
        except np.linalg.LinAlgError:
            return 1e10
        total += logdet + float(zt @ rinv @ zt) - float(zt @ zt)
        q = (1.0 - a - b) * qbar + a * np.outer(zt, zt) + b * q
    return 0.5 * total


def dcc_correlation(
    returns: np.ndarray,
    *,
    lam: float = EWMA_LAMBDA,
    min_obs: int = _MIN_OBS,
    ab_floor: float = _AB_FLOOR,
) -> np.ndarray | None:
    """Latest DCC conditional correlation matrix ``R_T`` (d×d), or ``None``.

    ``returns`` is an ``(n_days, n_assets)`` matrix. Returns ``None`` (so the
    caller falls back to static Spearman) when there are too few observations,
    fewer than 2 assets, non-finite inputs, no estimable dynamics (``a+b`` below
    ``ab_floor``), or a non-PSD result.
    """
    r = np.asarray(returns, dtype=float)
    if r.ndim != 2 or r.shape[0] < min_obs or r.shape[1] < 2 or not np.all(np.isfinite(r)):
        return None

    z = ewma_standardize(r, lam)
    if not np.all(np.isfinite(z)):
        return None
    qbar = np.corrcoef(z, rowvar=False)
    if not np.all(np.isfinite(qbar)):
        return None

    try:
        from scipy.optimize import minimize

        res = minimize(
            _dcc_neg_loglik,
            x0=np.array([0.02, 0.95]),
            args=(z, qbar),
            method="L-BFGS-B",
            bounds=[(1e-4, 0.3), (0.5, 0.999)],
        )
    except Exception:  # noqa: BLE001 — scipy/optimizer fault ⇒ degrade to Spearman
        logger.debug("DCC QMLE failed", exc_info=True)
        return None
    if not res.success:
        return None
    a, b = float(res.x[0]), float(res.x[1])
    if a + b < ab_floor or a + b >= 0.9999:
        return None  # no estimable dynamics ⇒ static Spearman is the honest answer

    # Run the recursion through all observations → forward conditional correlation.
    q = qbar.copy()
    for t in range(z.shape[0]):
        zt = z[t]
        q = (1.0 - a - b) * qbar + a * np.outer(zt, zt) + b * q
    corr = _correlation_from_q(q)
    if not np.all(np.isfinite(corr)):
        return None
    try:
        if float(np.min(np.linalg.eigvalsh(corr))) < -1e-8:
            return None  # not PSD
    except np.linalg.LinAlgError:
        return None
    return corr
