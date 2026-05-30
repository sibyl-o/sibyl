"""Pure-numpy GARCH(1,1) volatility direction predictor.

Fits a GARCH(1,1) model via Maximum Likelihood Estimation using
scipy.optimize.minimize.  Used as a gate for VRP harvesting — blocks
entry when the model predicts realized vol will increase.

GARCH(1,1) model:
    σ²_t = ω + α × ε²_{t-1} + β × σ²_{t-1}

where:
    ω = long-run variance weight (omega)
    α = ARCH coefficient (news impact)
    β = GARCH coefficient (persistence)
    ε_t = r_t / σ_t (standardized residual)

Constraints: ω > 0, α ≥ 0, β ≥ 0, α + β < 1 (stationarity).

Academic basis:
    Bollerslev (1986) — "Generalized Autoregressive Conditional
        Heteroskedasticity."
    Engle (2001) — "GARCH 101: The Use of ARCH/GARCH Models in
        Applied Econometrics."

Usage:
    predictor = GARCHVolPredictor()
    predictor.fit(returns)  # array of log returns
    if predictor.predict_vol_increase():
        # block VRP entry — vol is predicted to rise
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GARCHParams:
    """Fitted GARCH(1,1) parameters."""

    omega: float  # Long-run variance weight
    alpha: float  # ARCH coefficient (news impact)
    beta: float  # GARCH persistence
    log_likelihood: float
    converged: bool


class GARCHVolPredictor:
    """GARCH(1,1) volatility direction predictor.

    Fits the model to a return series and predicts whether the next
    period's conditional variance will be higher than the current.

    Parameters:
        min_observations: Minimum number of returns needed to fit.
    """

    def __init__(self, min_observations: int = 50) -> None:
        self._min_obs = min_observations
        self._params: GARCHParams | None = None
        self._conditional_var: np.ndarray | None = None
        self._returns: np.ndarray | None = None

    @property
    def params(self) -> GARCHParams | None:
        return self._params

    @property
    def is_fitted(self) -> bool:
        return self._params is not None and self._params.converged

    def fit(self, returns: np.ndarray, *, rbridge: Any | None = None) -> GARCHParams:
        """Fit GARCH(1,1) to return series via MLE.

        Args:
            returns: Array of log returns (or simple returns).
            rbridge: Optional :class:`sibyl.ipc.r_bridge.RBridge`. When supplied,
                the fit is attempted via rugarch (a more robust quasi-ML solver)
                through the warm R worker; on ANY failure — worker absent,
                rugarch not installed, non-convergence, malformed response — this
                falls through to the scipy path below, unchanged (ADR-008
                fallback guarantee). The downstream conditional-variance /
                forecast machinery is identical either way.

        Returns:
            GARCHParams with fitted coefficients.
        """
        r = np.asarray(returns, dtype=float)
        r = r[np.isfinite(r)]

        if len(r) < self._min_obs:
            logger.debug(
                "Insufficient data for GARCH fit: %d < %d",
                len(r),
                self._min_obs,
            )
            self._params = GARCHParams(
                omega=0.0,
                alpha=0.0,
                beta=0.0,
                log_likelihood=float("-inf"),
                converged=False,
            )
            return self._params

        self._returns = r

        # roadmap Thread C: prefer rugarch when an R worker is supplied; fall
        # through to the scipy MLE on any failure.
        if rbridge is not None and self._fit_via_rbridge(r, rbridge):
            assert self._params is not None
            return self._params

        var_r = float(np.var(r))
        if var_r <= 0:
            var_r = 1e-8

        # Initial guess: omega = var * (1 - alpha - beta), alpha=0.1, beta=0.85
        x0 = np.array([var_r * 0.05, 0.10, 0.85])

        try:
            from scipy.optimize import minimize

            result = minimize(
                self._neg_log_likelihood,
                x0,
                args=(r,),
                method="L-BFGS-B",
                bounds=[
                    (1e-10, None),  # omega > 0
                    (0.0, 0.999),  # 0 ≤ alpha < 1
                    (0.0, 0.999),  # 0 ≤ beta < 1
                ],
                options={"maxiter": 500, "ftol": 1e-10},
            )

            omega, alpha, beta = result.x
            # Enforce stationarity: alpha + beta < 1
            if alpha + beta >= 1.0:
                total = alpha + beta
                alpha = alpha / total * 0.999
                beta = beta / total * 0.999

            self._params = GARCHParams(
                omega=float(omega),
                alpha=float(alpha),
                beta=float(beta),
                log_likelihood=float(-result.fun),
                converged=bool(result.success),
            )

            # Compute conditional variance series for prediction
            self._conditional_var = self._compute_cond_var(
                r,
                omega,
                alpha,
                beta,
            )

        except Exception:
            logger.debug("GARCH optimization failed, using fallback", exc_info=True)
            self._params = GARCHParams(
                omega=var_r * 0.05,
                alpha=0.10,
                beta=0.85,
                log_likelihood=float("-inf"),
                converged=False,
            )
            self._conditional_var = None

        return self._params

    def _fit_via_rbridge(self, r: np.ndarray, rbridge: Any) -> bool:
        """Fit GARCH(1,1) via rugarch through the R worker.

        Returns True on a clean, converged, stationary fit (and sets
        ``_params``/``_conditional_var``); returns False on ANY problem so
        :meth:`fit` falls through to the scipy path (ADR-008 fallback).
        """
        try:
            res = rbridge.fit_garch(r.tolist())
        except Exception:
            logger.warning("R GARCH fit failed; falling back to scipy", exc_info=True)
            return False
        try:
            omega = float(res["omega"])
            alpha = float(res["alpha"])
            beta = float(res["beta"])
            ll = float(res.get("log_likelihood", float("nan")))
            converged = bool(res["converged"])
        except (KeyError, TypeError, ValueError):
            logger.warning("R GARCH result malformed (%r); falling back to scipy", res)
            return False

        # Reject anything not a valid, converged, stationary GARCH(1,1).
        if not converged or not (omega > 0.0 and 0.0 <= alpha < 1.0 and 0.0 <= beta < 1.0):
            return False
        if alpha + beta >= 1.0:  # enforce stationarity, as the scipy path does
            total = alpha + beta
            alpha = alpha / total * 0.999
            beta = beta / total * 0.999

        self._params = GARCHParams(
            omega=omega,
            alpha=alpha,
            beta=beta,
            log_likelihood=ll,
            converged=True,
        )
        self._conditional_var = self._compute_cond_var(r, omega, alpha, beta)
        return True

    def predict_vol_increase(self) -> bool:
        """Predict whether next-period vol will be higher than current.

        Returns True if GARCH forecasts σ²_{t+1} > σ²_t.
        Returns False when model is not fitted or convergence failed.
        """
        if self._params is None or self._conditional_var is None:
            return False
        if not self._params.converged:
            return False
        if len(self._conditional_var) < 2:
            return False

        p = self._params
        current_var = self._conditional_var[-1]
        last_return = self._returns[-1] if self._returns is not None else 0.0

        # One-step forecast: σ²_{t+1} = ω + α × r²_t + β × σ²_t
        next_var = p.omega + p.alpha * last_return**2 + p.beta * current_var
        return bool(next_var > current_var)

    def forecast_vol(self) -> float:
        """Forecast next-period annualized volatility.

        Returns 0.0 if model is not fitted.
        """
        if self._params is None or self._conditional_var is None:
            return 0.0
        if not self._params.converged or len(self._conditional_var) < 1:
            return 0.0

        p = self._params
        current_var = self._conditional_var[-1]
        last_return = self._returns[-1] if self._returns is not None else 0.0

        next_var = p.omega + p.alpha * last_return**2 + p.beta * current_var
        return float(np.sqrt(max(next_var, 0.0)) * np.sqrt(252))

    @staticmethod
    def _neg_log_likelihood(
        params: np.ndarray,
        returns: np.ndarray,
    ) -> float:
        """Negative log-likelihood for GARCH(1,1).

        Gaussian log-likelihood:
            LL = -0.5 × Σ [log(σ²_t) + r²_t / σ²_t]
        """
        omega, alpha, beta = params

        if omega <= 0 or alpha < 0 or beta < 0 or alpha + beta >= 1.0:
            return 1e10

        sigma2 = GARCHVolPredictor._compute_cond_var(
            returns,
            omega,
            alpha,
            beta,
        )

        # Avoid log(0) and division by zero
        sigma2 = np.maximum(sigma2, 1e-12)

        ll = -0.5 * np.sum(np.log(sigma2) + returns**2 / sigma2)

        if not np.isfinite(ll):
            return 1e10
        return -ll  # type: ignore[no-any-return]  # Minimize negative log-likelihood

    @staticmethod
    def _compute_cond_var(
        returns: np.ndarray,
        omega: float,
        alpha: float,
        beta: float,
    ) -> np.ndarray:
        """Compute conditional variance series from GARCH(1,1) parameters."""
        T = len(returns)
        sigma2 = np.empty(T, dtype=float)

        # Initialize with unconditional variance
        unconditional = omega / max(1.0 - alpha - beta, 1e-6)
        sigma2[0] = unconditional

        for t in range(1, T):
            sigma2[t] = omega + alpha * returns[t - 1] ** 2 + beta * sigma2[t - 1]

        return sigma2
