"""Heterogeneous Autoregressive (HAR) model with QLIKE loss.

HAR-RV model forecasts realized volatility using multi-horizon
lagged RV components. QLIKE loss (scale-invariant, penalizes
under-prediction) produces better RV forecasts than OLS/MSE.

Reference: SSRN #13 — QLIKE > OLS for RV forecasting.
"""

from __future__ import annotations

import logging

import numpy as np

logger = logging.getLogger(__name__)


class HARModel:
    """HAR-RV model with QLIKE loss optimization.

    RV_forecast = alpha + beta1 * RV_1d + beta2 * mean(RV_5d) + beta3 * mean(RV_22d)

    QLIKE loss: L = ln(forecast) + actual / forecast
    Minimized via scipy L-BFGS-B.
    """

    def __init__(self) -> None:
        self._params: np.ndarray | None = None  # [alpha, beta1, beta2, beta3]

    @property
    def is_fitted(self) -> bool:
        return self._params is not None

    def fit(self, rv_series: np.ndarray) -> None:
        """Fit HAR model to realized volatility series.

        Args:
            rv_series: (T,) daily realized volatility series.
                       Requires T >= 30 for meaningful estimation.
        """
        from scipy.optimize import minimize

        rv = np.asarray(rv_series, dtype=float)
        if len(rv) < 30:
            logger.warning("HAR fit: insufficient data (%d < 30)", len(rv))
            return

        # Build HAR regressors: RV_1d, mean(RV_5d), mean(RV_22d)
        X, y = self._build_features(rv)
        if len(y) < 10:
            return

        def qlike_loss(params: np.ndarray) -> float:
            forecast = X @ params
            forecast = np.clip(forecast, 1e-10, None)
            return float(np.mean(np.log(forecast) + y / forecast))

        # Initial guess: OLS solution
        try:
            params0 = np.linalg.lstsq(X, y, rcond=None)[0]
        except np.linalg.LinAlgError:
            params0 = np.array([0.01, 0.3, 0.3, 0.3])

        # Constrain ONLY the intercept to be non-negative (vol can't be
        # negative). Beta coefficients are free — forcing them positive
        # prevents the model from capturing mean-reversion dynamics in
        # realized vol components (audit finding H-C6).
        result = minimize(
            qlike_loss,
            params0,
            method="L-BFGS-B",
            bounds=[(1e-6, None), (None, None), (None, None), (None, None)],
        )
        self._params = result.x
        logger.info("HAR fit: params=%s, loss=%.6f", self._params, result.fun)

    def predict(
        self,
        rv_1d: float,
        rv_5d: float,
        rv_22d: float,
    ) -> float:
        """Forecast next-period realized volatility.

        Args:
            rv_1d: Yesterday's RV.
            rv_5d: Mean RV over last 5 days.
            rv_22d: Mean RV over last 22 days.
        """
        if self._params is None:
            return float("nan")
        x = np.array([1.0, rv_1d, rv_5d, rv_22d])
        return float(max(1e-10, x @ self._params))

    @staticmethod
    def _build_features(rv: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Build HAR regression features from RV series."""
        n = len(rv)
        start = 22  # Need 22 days of history

        rows = []
        targets = []
        for t in range(start, n):
            rv_1d = rv[t - 1]
            rv_5d = rv[t - 5 : t].mean()
            rv_22d = rv[t - 22 : t].mean()
            rows.append([1.0, rv_1d, rv_5d, rv_22d])
            targets.append(rv[t])

        return np.array(rows), np.array(targets)
